"""Issue work initiated from a granted Hermes session."""

import fcntl
import hashlib
import json
import logging
from time import monotonic
import unicodedata
from collections.abc import Callable
from uuid import uuid4
from threading import Event, Lock
from contextvars import Context, ContextVar
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import aiohttp

from .client import AccessDenied, Linear, ProtocolError, SessionClosed

if TYPE_CHECKING:
    from hermes_cli.plugins_context import PluginContext
    from .steering import OperatorControl


# One gateway per profile. A new process cannot inherit an origin turn.
GATEWAY_RUN = str(uuid4())


def try_lock(fd: int) -> bool:
    """Never wait on a file lock from the gateway event loop."""
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def digest(value: object) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def text(value: object, limit: int = 10000) -> str:
    if (
        not isinstance(value, str)
        or not any(unicodedata.category(c)[0] not in "CMZ" for c in value)
        or "\x00" in value
        or len(value) > limit
    ):
        raise ValueError("Invalid text")
    return value


@dataclass(frozen=True)
class Change:
    issue: str
    revision: int
    title: str | None
    steps: list[tuple[str, str]]
    body: str
    final: bool
    asking: bool = False
    recovery: str = ""

    @classmethod
    def parse(cls, operation: str, args: dict[str, Any]) -> "Change":
        issue = text(args.get("issue"), 128)
        if operation == "ask":
            revision = args.get("revision")
            if type(revision) is not int or revision < 1:
                raise ValueError("Missing revision")
            return cls(
                issue, revision, None, [], text(args.get("question")), False, True
            )
        plan = args.get("plan")
        if not isinstance(plan, list) or not 1 <= len(plan) <= 100:
            raise ValueError("Invalid checklist")
        steps = []
        for step in plan:
            if not isinstance(step, dict) or set(step) != {"content", "status"}:
                raise ValueError("Invalid step")
            status = text(step["status"])
            if status not in ("pending", "inProgress", "completed", "canceled"):
                raise ValueError("Unknown step status")
            if operation == "complete" and status not in ("completed", "canceled"):
                raise ValueError("Unfinished step")
            steps.append((text(step["content"]), status))
        if operation == "start":
            title = text(args.get("title"), 255)
            if len(title.splitlines()) != 1 or "\r" in title or "\n" in title:
                raise ValueError("Invalid title")
            return cls(issue, 0, title, steps, text(args.get("finding")), False)
        revision = args.get("revision")
        if type(revision) is not int or revision < 1:
            raise ValueError("Missing revision")
        if operation == "complete":
            if not any(status == "completed" for _, status in steps):
                raise ValueError("No completed work")
            body = text(args.get("result")) + "\n\n" + text(args.get("evidence"))
        else:
            body = text(args.get("progress"))
        return cls(issue, revision, None, steps, body, operation == "complete")


def granted(grants: object, platform: str, actor: str) -> bool:
    allowed = grants.get(platform) if isinstance(grants, dict) else None
    return isinstance(allowed, list) and actor in allowed


def origin(ctx: "PluginContext", session_id: object) -> str:
    from gateway.session_context import get_session_env

    grants = ctx.get_config("origins")
    if (
        not isinstance(grants, dict)
        or ctx.in_delegated_child(include_subprocesses=True)
        or ctx.fork_origin()
    ):
        raise ValueError("Ungrantable turn")
    cron = ctx.current_cron_execution()
    if cron is not None:
        platform, actor, route = "cron", text(cron.job_id), text(cron.execution_id)
    else:
        platform = text(get_session_env("HERMES_SESSION_PLATFORM"))
        actor = text(get_session_env("HERMES_SESSION_USER_ID"))
        if actor != get_session_env("HERMES_SESSION_ACTOR_ID"):
            raise ValueError("Different or mixed actor")
        route = text(get_session_env("HERMES_SESSION_CHAT_ID"))
        mid = text(get_session_env("HERMES_SESSION_MESSAGE_ID"))
        # The host mirrors its session ID into process defaults. An unbound
        # message must not acquire authority from those same defaults.
        if platform == "cron" or mid == Context().run(
            get_session_env, "HERMES_SESSION_MESSAGE_ID"
        ):
            raise ValueError("Unbound turn")
        if text(session_id) != get_session_env("HERMES_SESSION_ID"):
            raise ValueError("Different session")
        if platform == "linearsessions":
            from .steering import admission

            mark = admission.get()
            if (
                not mark
                or not mark.started
                or not mark.live
                or (route, actor, mid) != (mark.session, mark.operator, mark.message)
            ):
                raise ValueError("No authorized instruction")
            return mark.owner
    if not granted(grants, platform, actor):
        raise ValueError("Origin not granted")
    return digest([platform, actor, route, text(session_id)])


def reject(reason: str) -> str:
    return json.dumps({"accepted": False, "error": reason})


def confirm(saved: dict[str, Any], change: Change) -> None:
    """Advance exactly once after a positive provider receipt."""
    stamp = digest(vars(change))
    if (
        saved["stamp"] != stamp
        or saved["revision"] != change.revision
        or saved["issue"] != change.issue
    ):
        raise ProtocolError("Mismatched pending change")
    saved.pop("pending", None)
    saved.pop("missed_control", None)
    if not change.asking:
        saved["checklist"] = digest([content for content, _ in change.steps])
        saved["plan"] = [{"content": c, "status": s} for c, s in change.steps]
    if change.final or change.recovery == "resolved":
        saved.pop("interrupted", None)
        saved.pop("retry", None)
    if change.final:
        saved["history"].append({"result": change.body})
    elif not change.title:
        kind = "question" if change.asking else "progress"
        saved["history"].append({kind: change.body})
    saved["accepted_stamp"] = stamp
    saved["revision"] = change.revision + 1
    saved["phase"] = "done" if change.final else "waiting" if change.asking else "open"


@dataclass(frozen=True)
class Pickup:
    issue: str
    owner: str


@dataclass
class Turn:
    id: str
    key: str
    pickup: Pickup | None = None
    stopped: bool = False


async def submit(
    ctx: "PluginContext",
    owner: str,
    change: Change,
    active: Callable[[], bool],
    bind: Callable[[Pickup], bool],
    listening: "OperatorControl",
) -> str:
    from agent.secret_scope import serves_routed_profile

    if serves_routed_profile():
        return reject("Use a dedicated profile")
    from .steering import admission, outstanding

    mark = admission.get()
    if mark and mark.mode != "work":
        if change.asking:
            if mark.mode == "retry":
                change = replace(change, recovery="retry")
            elif mark.mode == "verify":
                change = replace(
                    change,
                    recovery="outcome",
                    body=change.body
                    + "\n\nWhich outcome can you confirm at the source? If still running, choose Not sure.",
                )
        elif change.final and mark.mode != "report":
            return reject("Check the source first or ask about the interrupted action")
        elif not change.final and mark.mode == "report":
            change = replace(change, recovery="resolved")
    if mark and (mark.issue != change.issue or not mark.live):
        return reject("Different issue")
    store = ctx.state
    workspace, app, operator = (
        text(ctx.get_config(k)) for k in ("workspace", "app", "operator")
    )
    account = digest([workspace, app, operator, owner])
    key = "issue:" + digest(change.issue)
    stamp = digest(vars(change))
    store.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (store.data_dir / key).open("ab") as lock:
        if not try_lock(lock.fileno()):
            return reject("Issue busy. Retry the same change.")
        saved = store.get(key)
        if saved is None:
            if change.revision:
                return reject("Start the issue first")
            saved = {
                "owner": account,
                "origin": owner,
                "issue": change.issue,
                "revision": 0,
                "phase": "new",
                "seen": [],
                "title": change.title,
                "plan": [{"content": c, "status": s} for c, s in change.steps],
                "history": [{"finding": change.body}],
            }
        if not isinstance(saved, dict) or saved.get("owner") != account:
            return reject("Different owner or unreadable issue")
        if saved.get("phase") == "closed":
            return reject("Linear session closed or issue archived")
        if saved.get("phase") == "done" and not change.revision:
            return reject(
                "This profile already completed the issue. Starting it again is unsupported."
            )
        if saved.get("finalizing") and (
            not change.final
            or saved["plan"] != [{"content": c, "status": s} for c, s in change.steps]
        ):
            return reject(
                "Use linear_session_complete with the original checklist unchanged. "
                "Report the correction or explain which new work is still needed."
            )
        if saved.get("reserved") or saved.get("message") != (
            mark.message if mark else None
        ):
            return reject("Continue in the authorized Linear turn")
        if not mark and not bind(Pickup(change.issue, owner)):
            return reject("Continue the current issue in this turn")
        phase = saved.get("phase")
        if (
            phase in ("open", "done", "waiting")
            and saved.get("accepted_stamp") == stamp
        ):
            return json.dumps(
                {"accepted": True, "revision": saved["revision"], "replayed": True}
            )
        if phase not in ("new", "open") and saved.get("stamp") != stamp:
            return reject("Resolve the outstanding change first")
        if (
            phase not in ("new", "open", "opened", "planning", "planned", "publishing")
            or saved.get("revision") != change.revision
        ):
            return reject("Check issue state before continuing")
        checklist = digest([content for content, _ in change.steps])
        if change.final and saved.get("checklist") != checklist:
            return reject("Revise the checklist in a progress update before completing")
        token = text(await listening.credentials.token())
        async with aiohttp.ClientSession() as http:
            api = Linear(http, listening.budget, listening.credentials.reject)
            listening.invalidate(key)
            if not await api.verify(token, workspace, app, change.issue):
                return reject("Linear account or issue unavailable")

            def checkpoint(state: str) -> None:
                saved["phase"] = state
                store.set(key, saved)

            if not active() or listening.credentials.current != token:
                return reject("Credential changed during verification")
            if not mark:
                saved["pickup"] = GATEWAY_RUN
            saved["pending"] = vars(change)
            saved["stamp"] = stamp
            if phase == "new":
                checkpoint("opening")
                saved["session"] = await api.start(token, change.issue)
                checkpoint("opened")
            sid = text(saved["session"])

            started = monotonic()

            async def allow_write() -> bool:
                nonlocal started
                if not active() or listening.credentials.current != token:
                    return False
                started = monotonic()
                replies = await api.prompts(
                    token,
                    workspace=workspace,
                    app=app,
                    session=sid,
                    issue=change.issue,
                    actor=operator,
                )
                replies = outstanding(saved, replies)
                if replies:
                    checkpoint("stopped" if any(p.stop for p in replies) else "input")
                    return False
                return active() and bool(listening.credentials.current == token)

            if phase == "publishing":
                if not await api.check_activity(
                    token,
                    text(saved["activity"]),
                    session=sid,
                    workspace=workspace,
                    app=app,
                    issue=change.issue,
                    body=change.body,
                    final=change.final,
                    asking=change.asking,
                    recovery=change.recovery in ("outcome", "retry"),
                ):
                    return reject("Activity unconfirmed. Do not repeat it.")
            else:
                if (
                    phase != "planned"
                    and not change.asking
                    and not saved.get("finalizing")
                ):
                    if not await allow_write():
                        return reject("Review Linear input or changed access")
                    if phase == "planning":
                        if not await api.check_plan(
                            token,
                            sid,
                            change.steps,
                            change.title,
                            workspace=workspace,
                            app=app,
                            issue=change.issue,
                        ):
                            return reject("Plan unconfirmed. Do not repeat it.")
                    else:
                        checkpoint("planning")
                        await api.plan(token, sid, change.steps, title=change.title)
                    checkpoint("planned")
                if not await allow_write():
                    return reject("Review Linear input or changed access")
                saved["activity"] = str(uuid4())
                if change.final:
                    # Even an ambiguous response must not reopen tool access.
                    saved["finalizing"] = True
                    # The plan was confirmed separately, even if the result is lost.
                    saved["plan"] = [
                        {"content": c, "status": s} for c, s in change.steps
                    ]
                checkpoint("publishing")
                await api.publish(
                    token,
                    sid,
                    "response"
                    if change.final
                    else "elicitation"
                    if change.asking
                    else "thought",
                    change.body,
                    activity_id=saved["activity"],
                    recovery=change.recovery if change.asking else "",
                )
            confirm(saved, change)
            store.set(key, saved)
            if not change.final and phase != "publishing":
                listening.record_read(key, started, token)
            if mark and change.recovery == "resolved":
                mark.mode = "work"
            return json.dumps({"accepted": True, "revision": saved["revision"]})


def register_work(ctx: "PluginContext", listening: "OperatorControl") -> None:
    from gateway.session_context import get_session_env

    # Only retain live turn identifiers. A tool can outlive its caller.
    turns: dict[str, Turn] = {}
    guard = Lock()

    def pickup_active(issue: str) -> bool:
        with guard:
            return any(
                t.pickup is not None and t.pickup.issue == issue for t in turns.values()
            )

    listening.pickup_active = pickup_active

    def begin(session_id: str, turn_id: str, **_: Any) -> None:
        if session_id and turn_id:
            from .steering import admit_turn

            admit_turn(ctx)
            with guard:
                if session_id not in turns or turns[session_id].id != turn_id:
                    turns[session_id] = Turn(
                        turn_id, get_session_env("HERMES_SESSION_KEY")
                    )

    def finish(session_id: str, turn_id: str, **_: Any) -> None:
        with guard:
            if session_id in turns and turns[session_id].id == turn_id:
                del turns[session_id]

    def interrupt(session_key: str, **_: Any) -> None:
        with guard:
            for turn in turns.values():
                if turn.key == session_key:
                    turn.stopped = True

    ctx.register_hook("pre_llm_call", begin)
    ctx.register_hook("post_llm_call", finish)
    ctx.register_hook("on_session_end", finish)
    ctx.register_hook("agent_loop_stopped", interrupt)

    # A copied session context alone outlives its turn. Only a matching
    # invocation from Hermes can consume this one-use authorization.
    invocation: ContextVar[
        tuple[str, Callable[[], bool], Callable[[Pickup], bool]] | None
    ] = ContextVar("linear_call", default=None)

    def execute(
        tool_name: str,
        args: dict[str, Any],
        next_call: Callable[[], Any],
        session_id: str = "",
        tool_call_id: str = "",
        turn_id: str = "",
        **_: Any,
    ) -> Any:
        from .steering import ControlBlocked, admission, authorize_tool, tool_returned

        from gateway.session_context import get_session_env
        from . import PLATFORM

        receipt = None
        issue_tool = tool_name in {
            "linear_session_start",
            "linear_session_update",
            "linear_session_complete",
            "linear_session_ask",
        }
        # Hermes falls through to the tool if a middleware callback raises.
        # Keep the decision inside this boundary and execution outside it.
        try:
            mark = admission.get()
            with guard:
                turn = turns.get(session_id)
                key = turn.key if turn else ""
                pickup = turn.pickup if turn else None
                if pickup and turn and (turn.stopped or turn.id != turn_id):
                    return reject("Linear issue stopped")
            private = (
                get_session_env("HERMES_SESSION_PLATFORM") == PLATFORM
                or f":{PLATFORM}:" in key
            )
            if private and not mark:
                return reject("Missing Linear authorization")
            if mark and (not mark.live or not mark.started):
                return reject("Linear issue stopped")
            work = mark or pickup
            if work and not issue_tool:
                if tool_name == "delegate_task":
                    return reject(
                        "Keep this issue in the current turn. Delegation can outlive Stop."
                    )
                receipt = authorize_tool(ctx, work, tool_name, listening)
                if receipt is None:
                    return reject(
                        "Only configured read-only checks are available"
                        if mark and mark.mode != "work"
                        else "Issue work is paused"
                    )
        except ControlBlocked as exc:
            return reject(str(exc))
        except Exception:
            return reject("Cannot verify issue work. Check the saved record.")
        if not issue_tool:
            result = next_call()
            if mark and mark.mode == "verify" and receipt == "":
                # A read permits reporting. Publishing progress restores work.
                try:
                    data = json.loads(result) if isinstance(result, str) else result
                    if (
                        isinstance(data, dict)
                        and not data.get("error")
                        and data.get("success") is True
                    ):
                        mark.mode = "report"
                except Exception:
                    # Never propagate after next_call: Hermes may retry middleware.
                    pass
            if work and receipt:
                try:
                    tool_returned(ctx, work.issue, receipt)
                except Exception:
                    # Hermes retries a broken middleware callback. Never let a
                    # failed receipt write repeat a call that already ran.
                    logging.getLogger(__name__).error(
                        "Could not record an issue tool return. Verify at source."
                    )
            return result
        if not tool_call_id:
            return reject("Use a current Hermes tool call")
        ended = Event()

        def current() -> bool:
            with guard:
                return (
                    not ended.is_set()
                    and turn is not None
                    and not turn.stopped
                    and turn.id == turn_id
                    and turns.get(session_id) is turn
                )

        def bind(issue: Pickup) -> bool:
            with guard:
                if (
                    not turn
                    or turn.stopped
                    or turns.get(session_id) is not turn
                    or ended.is_set()
                ):
                    return False
                if turn.pickup is None:
                    turn.pickup = issue
                return turn.pickup == issue

        token = invocation.set((digest([session_id, tool_name, args]), current, bind))
        try:
            return next_call()
        finally:
            ended.set()
            invocation.reset(token)

    ctx.register_middleware("tool_execution", execute)

    def add(operation: str, description: str, fields: list[str]) -> None:
        name = "linear_session_" + operation

        async def handler(args: dict[str, Any], session_id: str = "") -> str:
            try:
                permit = invocation.get()
                invocation.set(None)
                if (
                    not permit
                    or not permit[1]()
                    or permit[0] != digest([session_id, name, args])
                ):
                    return reject("Use a current Hermes tool call")
                if operation == "ask" and not listening.connected():
                    return reject("Connect the Linear reply platform before asking")
                owner = origin(ctx, session_id)
                change = Change.parse(operation, args)
                return await submit(
                    ctx,
                    owner,
                    change,
                    lambda: (
                        permit[1]()
                        and (not change.asking or listening.connected())
                        and origin(ctx, session_id) == owner
                    ),
                    permit[2],
                    listening,
                )
            except (ValueError, KeyError, TypeError):
                return reject("Check the current turn, grants and work fields")
            except SessionClosed:
                return reject("Linear session closed or issue archived")
            except AccessDenied:
                return reject("Linear refused access. Check the account grant.")
            except (RuntimeError, OSError, ProtocolError):
                return reject("Unconfirmed. Inspect the issue before retrying.")

        register_tool(ctx, operation, description, fields, handler)

    add(
        "start",
        "Open a session on an existing issue with your title, finding and plan.",
        ["title", "finding"],
    )
    add(
        "ask",
        "Ask only when input is necessary, then wait for an authorized reply.",
        ["revision", "question"],
    )
    add(
        "update",
        "Report meaningful progress using the last accepted revision.",
        ["revision", "progress"],
    )
    add(
        "complete",
        "After verifying the result at its source, publish the outcome and evidence using the last accepted revision.",
        ["revision", "result", "evidence"],
    )


def register_tool(
    ctx: "PluginContext",
    operation: str,
    description: str,
    fields: list[str],
    handler: Callable[..., Any],
) -> None:
    schema: dict[str, Any] = {
        "issue": {"type": "string", "description": "Linear issue UUID"},
        "plan": {
            "type": "array",
            "description": "Replace the current checklist. Group work by outcome, update statuses in place, and remove obsolete steps. Omit routine checks and tool names.",
            "items": {
                "type": "object",
                "properties": {
                    "content": {"type": "string"},
                    "status": {
                        "type": "string",
                        "enum": ["pending", "inProgress", "completed", "canceled"],
                    },
                },
                "required": ["content", "status"],
                "additionalProperties": False,
            },
        },
    }
    if operation == "ask":
        del schema["plan"]
    for name in fields:
        schema[name] = {"type": "integer" if name == "revision" else "string"}
    name = "linear_session_" + operation
    ctx.register_tool(
        name=name,
        toolset="linear-work",
        is_async=True,
        handler=handler,
        schema={
            "name": name,
            "description": description
            + " Publish only issue-safe content."
            + ("" if operation == "ask" else " Supply the full checklist."),
            "parameters": {
                "type": "object",
                "properties": schema,
                "required": list(schema),
                "additionalProperties": False,
            },
        },
    )
