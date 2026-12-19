"""Issue pickup at turn completion and signed Linear input on a private Hermes platform."""

import asyncio
import hmac
import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aiohttp import ClientSession, web
from gateway.config import Platform, PlatformConfig
from gateway.platforms._shared import get_scoped_secret
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent
from gateway.session_context import get_session_env, bound_session_env

from . import PLATFORM
from .client import AccessDenied, Linear, Prompt, ProtocolError, SessionClosed
from .credentials import Credentials
from .work import Change, granted, origin, register_tool, reject, text

if TYPE_CHECKING:
    from hermes_cli.plugins_context import PluginContext

log = logging.getLogger(__name__)
PRIVATE = "Use the issue tools for public updates. Do not forward private output."


class Callback(BasePlatformAdapter):
    def __init__(
        self, config: PlatformConfig, ctx: "PluginContext", credentials: Credentials
    ):
        super().__init__(config, Platform(PLATFORM))
        self.ctx = ctx
        self.credentials = credentials
        self.runner: web.AppRunner | None = None
        self.http: ClientSession
        self.api: Linear
        self.loop: asyncio.AbstractEventLoop
        self.slack: Any = None
        self.active: dict[str, MessageEvent] = {}
        self.processing: dict[str, asyncio.Task[Any]] = {}
        self.issues: dict[str, dict[str, Any]] = {}
        self.locks: dict[str, asyncio.Lock] = {}

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if not self.credentials.available() or not get_scoped_secret(
            "LINEAR_SESSION_WEBHOOK_SECRET"
        ):
            return False
        self.operator = text(self.ctx.get_config("operator"))
        self.app = text(self.ctx.get_config("app"))
        self.team = text(self.ctx.get_config("team"))
        self.workspace = text(self.ctx.get_config("workspace"))
        if (
            get_scoped_secret("LINEARSESSIONS_ALLOWED_USERS")
            != f"{self.operator},{self.app}"
        ):
            return False
        self.loop = asyncio.get_running_loop()
        self.connected_at = int(time.time() * 1000)
        self.issues = self.ctx.state.get("released", {})
        app = web.Application()
        app.router.add_post("/webhooks/linear-session", self.receive)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        await web.TCPSite(
            self.runner,
            self.ctx.get_config("callback_host") or "127.0.0.1",
            int(self.ctx.get_config("callback_port")),
        ).start()
        self.http = ClientSession()
        self.api = Linear(self.http, reject=self.credentials.reject)
        self._mark_connected()
        for issue, row in self.issues.items():
            if row.get("pending"):
                self.ctx.spawn_task(self.deliver(issue, row["pending"][0]))
        return True

    async def disconnect(self) -> None:
        self.active.clear()
        if self.runner:
            await self.runner.cleanup()
            self.runner = None
        if hasattr(self, "http"):
            await self.http.close()
        self._mark_disconnected()

    def save(self, issue: str, row: dict[str, Any]) -> None:
        updated = {**self.issues, issue: row}
        self.ctx.state.set("released", updated)
        self.issues = updated

    def lock(self, issue: str) -> asyncio.Lock:
        return self.locks.setdefault(issue, asyncio.Lock())

    def slack_allowed(self, actor: str) -> bool:
        users = get_scoped_secret("SLACK_ALLOWED_USERS", "")
        return granted(self.ctx.get_config("origins"), "slack", actor) and actor in {
            user.strip() for user in users.split(",")
        }

    def slack_origin(self) -> dict[str, str] | None:
        if bound_session_env("HERMES_SESSION_PLATFORM") != "slack":
            return None
        actor = text(bound_session_env("HERMES_SESSION_ACTOR_ID"))
        route = dict(
            workspace=text(bound_session_env("HERMES_SESSION_SCOPE_ID")),
            channel=text(bound_session_env("HERMES_SESSION_CHAT_ID")),
        )
        if (
            bound_session_env("HERMES_SESSION_CHAT_TYPE") != "dm"
            or not route["channel"].startswith("D")
            or route != self.ctx.get_config("slack_dm")
            or self.slack is None
            or not self.slack_allowed(actor)
        ):
            raise ValueError("Private Slack route required")
        return dict(
            **route,
            actor=actor,
            thread=text(
                bound_session_env("HERMES_SESSION_THREAD_ID")
                or bound_session_env("HERMES_SESSION_MESSAGE_ID")
            ),
        )

    async def return_result(self, row: dict[str, Any], body: str) -> None:
        target = row["slack"]
        if (
            self.slack is None
            or self.ctx.get_config("slack_dm")
            != dict(workspace=target["workspace"], channel=target["channel"])
            or not self.slack_allowed(target["actor"])
        ):
            log.warning("Slack return grant removed. Result remains in Linear.")
            return
        # Hermes can fall back to a different workspace for an unknown team.
        # Use its connected Bolt client only after confirming the workspace.
        client = self.slack
        try:
            if (await client.auth_test()).get("team_id") == target["workspace"]:
                receipt = await client.chat_postMessage(
                    channel=target["channel"],
                    thread_ts=target["thread"],
                    text=body,
                    mrkdwn=False,
                    unfurl_links=False,
                    unfurl_media=False,
                )
                if receipt.get("ok"):
                    return
        except Exception:
            # SDK errors can include the outgoing payload.
            pass
        log.warning(
            "Slack return unconfirmed. Inspect the original thread and Linear result."
        )

    async def pickup(self, change: Change, slack: dict[str, str] | None) -> None:
        issue = change.issue
        try:
            async with self.lock(issue):
                if issue in self.issues:
                    return
                token = await self.credentials.token()
                if not await self.api.verify(
                    token, self.workspace, self.app, issue, team=self.team
                ):
                    raise ProtocolError("Wrong scope")
                self.save(issue, {"phase": "creating"})
                sid = await self.api.start(token, issue)
                row: dict[str, Any] = dict(
                    slack=slack,
                    session=sid,
                    revision=1,
                    phase="opening",
                    plan=change.steps,
                    title=change.title,
                    finding=change.body,
                    pending=[],
                    seen=[],
                )
                self.save(issue, row)
                await self.api.plan(token, sid, change.steps, title=change.title)
                await self.api.publish(token, sid, "thought", change.body)
                self.save(issue, dict(row, phase="working", pending=["pickup"]))
        except (ProtocolError, OSError):
            log.error("Linear pickup unconfirmed. Inspect the issue before retrying.")
            return
        await self.deliver(issue, "pickup")

    async def lookup(self, token: str, issue: str, sid: str, key: str) -> Prompt | None:
        if key == "delegation":
            if self.ctx.get_config("delegation") is not True:
                return None
            return await self.api.delegation(
                token,
                workspace=self.workspace,
                app=self.app,
                team=self.team,
                operator=self.operator,
                issue=issue,
                session=sid,
                admitted=self.issues.get(issue, {}).get("session") == sid,
            )
        return await self.api.released(
            token,
            workspace=self.workspace,
            app=self.app,
            team=self.team,
            operator=self.operator,
            issue=issue,
            session=sid,
            activity=key,
        )

    async def stop(self, issue: str, row: dict[str, Any], token: str, key: str) -> None:
        sid = row["session"]
        self.active.pop(sid, None)
        self.save(issue, dict(row, phase="stopped", pending=[], asked_at=None))
        await self.handle_message(
            self.event(sid, key, self.operator, "/stop", control=True)
        )
        await self.api.publish(
            token,
            sid,
            "response",
            "Further steps are blocked. I requested interruption of the current turn. A read already underway may finish. Send Resume by itself to continue.",
        )

    async def delegated(self, issue: str, sid: str, stamp: int) -> web.Response:
        if abs(int(time.time() * 1000) - stamp) > 60000:
            raise web.HTTPForbidden()
        try:
            async with asyncio.timeout(4), self.lock(issue):
                if issue in self.issues:
                    return web.Response()
                task = await self.lookup(
                    await self.credentials.token(), issue, sid, "delegation"
                )
                if task:
                    self.save(
                        issue,
                        dict(
                            session=sid,
                            revision=0,
                            phase="admitted",
                            plan=[],
                            title=task.body,
                            finding="",
                            pending=["delegation"],
                            seen=[],
                        ),
                    )
                    self.ctx.spawn_task(self.deliver(issue, "delegation", task))
                else:
                    log.info("Delegation did not meet current authorization checks.")
        except (TimeoutError, ProtocolError):
            log.warning("Could not verify delegation. Requesting webhook retry.")
            raise web.HTTPServiceUnavailable() from None
        return web.Response()

    async def receive(self, request: web.Request) -> web.Response:
        raw = await request.read()
        secret = get_scoped_secret("LINEAR_SESSION_WEBHOOK_SECRET")
        if not secret or not hmac.compare_digest(
            hmac.digest(secret.encode(), raw, "sha256").hex().encode(),
            request.headers.get("Linear-Signature", "").encode(),
        ):
            raise web.HTTPForbidden()
        try:
            data = json.loads(raw)
            stamp = int(data["webhookTimestamp"])
            if data["type"] != "AgentSessionEvent" or data["action"] not in (
                "created",
                "prompted",
            ):
                return web.Response()
            s = data["agentSession"]
            if (
                data["organizationId"],
                data["appUserId"],
                s["organizationId"],
                s["appUserId"],
            ) != (self.workspace, self.app, self.workspace, self.app):
                return web.Response()
            if data["action"] == "created":
                if (
                    not s.get("issueId")
                    or s.get("creatorId") != self.operator
                    or s.get("sourceCommentId") is not None
                    or s.get("sourceMetadata") is not None
                    or self.ctx.get_config("delegation") is not True
                ):
                    return web.Response()
                return await self.delegated(text(s["issueId"]), text(s["id"]), stamp)
            a = data["agentActivity"]
            issue, sid, key = text(s["issueId"]), text(s["id"]), text(a["id"])
            if (
                a["agentSessionId"] != sid
                or a["userId"] != self.operator
                or key in ("pickup", "delegation")
            ):
                return web.Response()
        except (ValueError, KeyError, TypeError, OverflowError):
            raise web.HTTPBadRequest() from None
        # A signed Stop can arrive while the created event checks Linear.
        # Observe the session only after that admission has finished.
        async with self.lock(issue):
            row = self.issues.get(issue, {})
            if row.get("session") != sid:
                return web.Response()
            age = int(time.time() * 1000) - stamp
            # Multiple releases can share an outage. Keep the signed retry
            # interval independent of turn progress. Stop closes it.
            asked_at = row.get("asked_at")
            if abs(age) > 60000 and not (
                asked_at is not None
                and asked_at <= stamp <= self.connected_at
                and 0 < age <= 8 * 3600000
            ):
                raise web.HTTPForbidden()
            if key in row["seen"]:
                return web.Response()
            token = await self.credentials.token()
            prompt = await self.lookup(token, issue, sid, key)
            if not prompt:
                return web.Response()
            row = dict(row, seen=[*row["seen"], key])
            if prompt.stop:
                await self.stop(issue, row, token, key)
                return web.Response()
            # Linear preserves bold formatting when a user pastes the command.
            # Match the whole message. Never strip arbitrary Markdown.
            if row["phase"] == "stopped" and prompt.body.strip().casefold() not in (
                "resume",
                "**resume**",
            ):
                await self.api.publish(
                    token,
                    sid,
                    "response",
                    "Work remains stopped. Send Resume by itself to continue.",
                )
                self.save(issue, row)
                return web.Response()
            self.save(
                issue,
                dict(
                    row,
                    phase=row["phase"] if row["pending"] else "working",
                    pending=[*row["pending"], key],
                ),
            )
            if not row["pending"]:
                self.ctx.spawn_task(self.deliver(issue, key, prompt))
        return web.Response()

    def advance(
        self, issue: str, row: dict[str, Any], phase: str = "incomplete"
    ) -> None:
        pending = row["pending"][1:]
        self.save(
            issue, dict(row, phase="working" if pending else phase, pending=pending)
        )
        if pending:
            self.ctx.spawn_task(self.deliver(issue, pending[0]))

    def event(
        self, sid: str, key: str, actor: str, body: str, *, control: bool = False
    ) -> MessageEvent:
        source = self.build_source(
            chat_id=sid,
            chat_type="dm",
            user_id=actor,
            is_bot=actor == self.app,
            message_id=key,
        )
        return MessageEvent(
            source=source,
            message_id=key,
            text=body,
            allow_gateway_control=control,
            channel_prompt="Continue the issue. Use the supplied revision. Keep a short checklist of current outcomes. Update steps in place and drop superseded steps. Keep routine reads and tool names out of the plan. Ask only if blocked, then end this turn. Otherwise complete with evidence. "
            + PRIVATE,
        )

    async def deliver(
        self, issue: str, key: str, prompt: Prompt | None = None, *, retry: bool = True
    ) -> None:
        # Linear can release a correction before Hermes retires the previous
        # reply. Wait outside the lock so Stop can still preempt the handoff.
        previous = self.processing.get(self.issues[issue]["session"])
        if previous and not previous.done():
            await asyncio.wait({previous})
        async with self.lock(issue):
            row = self.issues[issue]
            if row["pending"][:1] != [key]:
                return
            sid = row["session"]
            instruction = "Carry out this plan."
            if key != "pickup":
                try:
                    token = await self.credentials.token()
                    prompt = prompt or await self.lookup(token, issue, sid, key)
                except ProtocolError as exc:
                    if retry:
                        self.ctx.spawn_task(
                            self.retry_read(
                                issue, key, exc.retry_delay() if exc.retry_after else 1
                            )
                        )
                        return
                    log.error("Could not recheck Linear release. No turn started.")
                    self.advance(issue, row)
                    await self.api.publish(
                        await self.credentials.token(),
                        sid,
                        "error",
                        "Could not confirm this reply. Send a follow-up to continue.",
                    )
                    return
                if not prompt:
                    log.warning("Release no longer authorized. Skipping it.")
                    self.advance(issue, row)
                    return
                if prompt.stop:
                    await self.stop(issue, row, token, key)
                    return
                if key == "delegation" and row["phase"] != "admitted":
                    self.save(issue, dict(row, phase="stopped", pending=[]))
                    await self.api.publish(
                        token,
                        sid,
                        "error",
                        "The gateway restarted after admitting work. Check the issue and session for unfinished steps before sending Resume.",
                    )
                    return
                instruction = prompt.body
                try:
                    if key == "delegation":
                        instruction = "Read the delegated issue. Use linear_session_start to name this existing session, explain the finding and set a plan. Continue the work in this turn."
                        await self.api.acknowledge(
                            token, sid, "I received the delegated issue."
                        )
                    else:
                        await self.api.acknowledge(token, sid)
                except ProtocolError:
                    log.warning(
                        "Temporary receipt unconfirmed. Continuing the authorized turn."
                    )
            if key == "delegation":
                self.save(issue, dict(row, phase="working"))
            context = json.dumps(
                dict(
                    issue=issue,
                    title=row["title"],
                    finding=row["finding"],
                    plan=row["plan"],
                    revision=row["revision"],
                    instruction=instruction,
                )
            )
            event = self.event(
                sid, key, self.app if key == "pickup" else self.operator, context
            )
            self.active[sid] = event
            await self.handle_message(event)

    async def retry_read(self, issue: str, key: str, delay: int) -> None:
        await asyncio.sleep(delay)
        await self.deliver(issue, key, retry=False)

    async def on_processing_start(self, event: MessageEvent) -> None:
        sid = event.source.chat_id
        worker = asyncio.current_task()
        if worker and self.active.get(sid) is event:
            self.processing[sid] = worker

            def finished(task: asyncio.Task[Any]) -> None:
                if self.processing.get(sid) is task:
                    self.processing.pop(sid)

            worker.add_done_callback(finished)

    async def retire(self, event: MessageEvent) -> None:
        # A model may finish in private prose. Never relay it or leave the
        # session running after Hermes has retired the only owner.
        sid = event.source.chat_id
        if self.active.get(sid) is not event:
            return
        issue = next(
            key for key, row in self.issues.items() if row.get("session") == sid
        )
        async with self.lock(issue):
            if self.active.get(sid) is not event:
                return
            self.active.pop(sid)
            self.advance(issue, self.issues[issue])
            await self.api.publish(
                await self.credentials.token(),
                sid,
                "error",
                "The turn ended without a public result. Send a follow-up here to continue.",
            )

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: str | None = None,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> SendResult:
        return SendResult(
            success=False, error=PRIVATE, raw_response={"code": "egress_declined"}
        )

    async def get_chat_info(self, chat_id: str) -> dict[str, str]:
        return {"name": "Linear issue", "type": "dm"}

    async def publish(self, change: Change, event: MessageEvent) -> str:
        issue = change.issue
        async with self.lock(issue):
            row = self.issues.get(issue, {})
            sid = event.source.chat_id
            if (
                row.get("session") != sid
                or self.active.get(sid) is not event
                or change.revision != row["revision"]
                or row["phase"] != "working"
            ):
                return reject("Stale or unauthorized issue turn")
            token = await self.credentials.token()
            if change.steps:
                await self.api.plan(token, sid, change.steps, title=change.title)
                if change.title:
                    row = dict(row, title=change.title, finding=change.body)
            kind = (
                "response"
                if change.final
                else "elicitation"
                if change.asking
                else "thought"
            )
            if change.asking:
                row = dict(row, asked_at=int(time.time() * 1000))
            await self.api.publish(token, sid, kind, change.body)
            revision = change.revision + 1
            phase = (
                "complete"
                if change.final
                else "waiting"
                if change.asking
                else "working"
            )
            row = dict(row, revision=revision, plan=change.steps or row["plan"])
            if phase == "working":
                self.save(issue, row)
            else:
                self.active.pop(sid, None)
                self.advance(issue, row, phase)
                # Each confirmed Linear result belongs to its own release.
                # A later prompt can disappear before its turn.
                if change.final and row.get("slack"):
                    self.ctx.spawn_task(self.return_result(row, change.body))
            return json.dumps(dict(accepted=True, revision=revision))


def register_callback(ctx: "PluginContext") -> None:
    ctx.register_skill(
        "issue-pickup",
        Path(__file__).parent / "skills" / "issue-pickup" / "SKILL.md",
        "Hand an existing Linear issue to its own session when you take responsibility for the work.",
    )
    credentials = Credentials(ctx.get_config("credential_provider"))
    adapter: Callback | None = None
    nominations: dict[tuple[str, str], tuple[Change, dict[str, str] | None]] = {}

    slack: Any = None

    def connected(native: Any, _transport: BasePlatformAdapter) -> None:
        nonlocal slack
        slack = native.client
        if adapter:
            adapter.slack = native.client

    if ctx.get_config("slack_dm"):
        ctx.register_platform_handler("slack", connected)

    def make(config: PlatformConfig) -> Callback:
        nonlocal adapter
        adapter = Callback(config, ctx, credentials)
        adapter.slack = slack
        return adapter

    # Adapter processing can finish when the gateway defers an event on
    # startup. Only a real model turn can retire its release.
    turns: dict[str, MessageEvent] = {}

    def begin(turn_id: str, **_: Any) -> None:
        event = authorized_event()
        if event and turn_id:
            turns[turn_id] = event

    def finish(
        turn_id: str,
        session_id: str,
        task_id: str,
        completed: bool,
        failed: bool,
        interrupted: bool,
        **_: Any,
    ) -> None:
        event = turns.pop(turn_id, None)
        if event and adapter and adapter.runner:
            adapter.loop.call_soon_threadsafe(ctx.spawn_task, adapter.retire(event))
        change = nominations.pop((session_id, task_id), None)
        if (
            adapter
            and adapter.runner
            and change
            and completed
            and not failed
            and not interrupted
        ):
            adapter.loop.call_soon_threadsafe(ctx.spawn_task, adapter.pickup(*change))

    ctx.register_hook("pre_llm_call", begin)
    ctx.register_hook("on_session_end", finish)
    ctx.register_platform(
        name=PLATFORM,
        label="Linear sessions",
        adapter_factory=make,
        check_fn=lambda: True,
        allowed_users_env="LINEARSESSIONS_ALLOWED_USERS",
        allowlist_suppresses_pairing=True,
        is_connected=lambda config: credentials.available(),
        validate_target_ref_fn=lambda _: PRIVATE,
    )

    def authorized_event() -> MessageEvent | None:
        # Hermes can restore an admitted message in another task. Resolve
        # authority from the current bound turn, never process defaults.
        if not adapter or bound_session_env("HERMES_SESSION_PLATFORM") != PLATFORM:
            return None
        event = adapter.active.get(bound_session_env("HERMES_SESSION_CHAT_ID"))
        if (
            event
            and event.message_id == bound_session_env("HERMES_SESSION_MESSAGE_ID")
            and event.source.user_id == bound_session_env("HERMES_SESSION_ACTOR_ID")
        ):
            return event
        return None

    def execute(
        tool_name: str, args: dict[str, Any], next_call: Callable[[], Any], **_: Any
    ) -> Any:
        if get_session_env("HERMES_SESSION_PLATFORM") == PLATFORM:
            if not authorized_event():
                return reject("No active issue")
            if tool_name not in (
                "linear_session_start",
                "linear_session_ask",
                "linear_session_update",
                "linear_session_complete",
                "tool_search",
                "tool_describe",
                "tool_call",
            ) and tool_name not in (ctx.get_config("verification_tools") or []):
                return reject("Only configured reads are available")
        return next_call()

    ctx.register_middleware("tool_execution", execute)

    def add(op: str, description: str, fields: list[str]) -> None:
        async def handler(
            args: dict[str, Any], session_id: str = "", task_id: str = "", **_: Any
        ) -> str:
            try:
                if (
                    adapter is None
                    or adapter.runner is None
                    or ctx.in_delegated_child(include_subprocesses=True)
                    or ctx.fork_origin()
                ):
                    return reject("No dedicated gateway")
                change = Change.parse(op, args)
                event = authorized_event()
                if (
                    op == "start"
                    and get_session_env("HERMES_SESSION_PLATFORM") != PLATFORM
                ):
                    origin(ctx, session_id)
                    key = (text(session_id), text(task_id))
                    phase = adapter.issues.get(change.issue, {}).get("phase")
                    if phase == "creating":
                        return reject(
                            "Session creation unconfirmed. Reconcile the issue before another pickup."
                        )
                    if phase == "opening":
                        return reject(
                            "Session opened. Continue on the existing Linear session."
                        )
                    if key in nominations or change.issue in adapter.issues:
                        return reject("Issue already nominated")
                    nominations[key] = change, adapter.slack_origin()
                    return json.dumps(
                        {
                            "nominated": True,
                            "instruction": "End the turn. Issue work begins after this turn succeeds.",
                        }
                    )
                if not event:
                    return reject("Use the private issue turn")
                future = asyncio.run_coroutine_threadsafe(
                    adapter.publish(change, event), adapter.loop
                )
                return await asyncio.wrap_future(future)
            except (ValueError, KeyError, TypeError):
                return reject("Check the current turn, grants and work fields")
            except SessionClosed:
                return reject("Linear session closed or issue archived")
            except AccessDenied:
                return reject("Linear refused access. Check the account grant.")
            except (RuntimeError, OSError, ProtocolError):
                return reject(
                    "Cannot confirm this request. Check Linear before retrying."
                )

        register_tool(ctx, op, description, fields, handler)

    add(
        "start",
        "Nominate one issue and end the originating turn. Inside a new delegated session, publish the initial plan and keep working.",
        ["title", "finding"],
    )
    add("ask", "Ask a necessary question and end this turn.", ["revision", "question"])
    add("update", "Report material progress.", ["revision", "progress"])
    add(
        "complete",
        "Publish the verified outcome and evidence.",
        ["revision", "result", "evidence"],
    )
