"""Translate session references and public activities. Hermes owns the run."""

import asyncio
import logging
from inspect import Parameter, signature
from uuid import uuid4
from threading import Lock
from requests.exceptions import RequestException
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hermes_cli.plugins_context import PluginContext
from importlib.metadata import entry_points
from gateway.platforms._shared import get_scoped_secret
from .runs import runs
from .flow import Issue, UPDATE, Json
from .linear import Linear, LinearError, Rejected
from .entry import return_to_slack


log = logging.getLogger(__name__)


def refused(error: str) -> Json:
    return {"success": False, "error": error}


class Service:
    def __init__(self, ctx: "PluginContext") -> None:
        self.ctx = ctx
        self._provider = ctx.get_config("credential_provider")
        self._credential_lock = Lock()
        self._last_token: str | None = None
        self._rejected = False
        self.pickup_lock = Lock()
        self.scope = tuple(
            ctx.get_config(k) for k in ("workspace", "app", "team", "operator")
        )
        self.task: asyncio.Task[None] | None = None

    def token(self) -> str:
        name = self._provider
        if not name:
            return str(get_scoped_secret("LINEAR_AGENT_TOKEN") or "")
        (provider,) = entry_points(group="hermes_plus.linear_credentials", name=name)
        get_token = provider.load()
        with self._credential_lock:
            options = {}
            if self._rejected:
                try:
                    option = signature(get_token).parameters.get("rejected")
                except (TypeError, ValueError):
                    option = None
                if option and option.kind in (
                    Parameter.KEYWORD_ONLY,
                    Parameter.POSITIONAL_OR_KEYWORD,
                ):
                    options["rejected"] = self._last_token
            self._last_token = str(get_token(**options))
            self._rejected = False
            return self._last_token

    def _unauthorized(self, token: str) -> None:
        with self._credential_lock:
            if token == self._last_token:
                self._rejected = True

    def client(self) -> Linear:
        return Linear(
            self.token,
            self.ctx.get_config("linear_endpoint", "https://api.linear.app/graphql"),
            self._unauthorized if self._provider else None,
        )

    def slack_allowed(self, origin: Json) -> bool:
        allowed = get_scoped_secret("SLACK_ALLOWED_USERS", "")
        return (
            origin["user_id"] in {user.strip() for user in allowed.split(",")}
            and origin["user_id"] in self.ctx.get_config("origins", {}).get("slack", [])
            and self.ctx.get_config("slack_dm")
            == dict(workspace=origin["workspace"], channel=origin["chat_id"])
        )

    async def submit(
        self, issue_id: str, finding: str, title: str, plan: list[str], origin: Json
    ) -> Json:
        if not all(self.scope):
            return refused("Linear identity settings are incomplete.")
        if origin["platform"] == "slack":
            if not self.slack_allowed(origin):
                return refused("This Slack conversation cannot start issue work.")
        elif origin["platform"] != "cron" or origin.get(
            "job_id"
        ) not in self.ctx.get_config("jobs", []):
            return refused("This job cannot start issue work.")
        try:
            return await asyncio.to_thread(
                self.pickup, issue_id, finding, title, plan, origin
            )
        except Rejected:
            return refused("This issue is outside the approved scope.")
        except (LinearError, RequestException):
            return refused("Pickup was not confirmed. Check the issue before retrying.")

    def pickup(
        self,
        identifier: str,
        finding: str,
        title: str,
        plan: list[str],
        origin: Json,
        existing: str | None = None,
    ) -> Json:
        client = self.client()
        identifier = client.verify_issue(identifier, *self.scope[:3])["identifier"]
        issue = Issue(runs, client)
        with self.pickup_lock:
            row = self.ctx.state.get("bindings", {}).get(identifier)
            retry = bool(row)
            if row:
                if (
                    row.get("rid")
                    or row["origin"] != origin
                    or (existing and existing != row["sid"])
                ):
                    return refused("This issue is already linked.")
            else:
                row = dict(
                    sid=existing or issue.open(identifier),
                    origin=origin,
                    stopped=False,
                    finding=finding,
                    title=title,
                    plan=plan,
                )
                self.save(identifier, row)
            issue.sid = row["sid"]
            if not row.get("announced"):
                issue.announce(row["finding"], row["title"], row["plan"], retry=retry)
                row["announced"] = True
                self.save(identifier, row)
            issue.start(identifier, row["finding"])
            self.save(
                identifier,
                dict(
                    sid=issue.sid,
                    session=issue.session,
                    rid=issue.rid,
                    stopped=False,
                    origin=origin,
                ),
            )
        return {"success": True, "session": issue.sid}

    def save(self, identifier: str, row: Json) -> None:
        rows = self.ctx.state.get("bindings", {})
        rows[identifier] = row
        self.ctx.state.set("bindings", rows)

    def restore(self, row: Json) -> Issue:
        issue = Issue(runs, self.client())
        issue.sid, issue.rid, issue.session = row["sid"], row["rid"], row["session"]
        issue.path = "runs/" + issue.rid
        issue.stopped = row["stopped"]
        return issue

    def progress(self, session: str, args: Json) -> Json:
        rows = self.ctx.state.get("bindings", {})
        for row in rows.values():
            if session and row.get("session") == session and not row["stopped"]:
                issue = self.restore(row)
                update = {"plan": args["plan"]}
                if args.get("title"):
                    update["summary"] = args["title"]
                issue.linear(UPDATE, {"id": issue.sid, "input": update})
                issue.post("thought", args["summary"])
                return {"success": True}
        return {"success": False}

    def waiting_for_answer(self, row: Json) -> bool:
        return bool(
            row.get("asked") and self.ctx.get_config("read_only_recovery") is True
        )

    async def event(self, payload: Json) -> bool:
        if not all(self.scope):
            return False
        if (
            payload.get("action") == "created"
            and self.ctx.get_config("delegation") is not True
        ):
            return True
        try:
            event = await asyncio.to_thread(self.client().event, payload, *self.scope)
            return await self.deliver(event)
        except Rejected:
            return True
        except (LinearError, RequestException):
            return False

    async def deliver(self, event: Json) -> bool:
        if event["action"] == "created":
            await asyncio.to_thread(
                self.pickup,
                event["issue"],
                event["text"],
                event["text"],
                ["Review the issue", "Complete and verify the work"],
                {},
                event["sid"],
            )
            return True
        rows = self.ctx.state.get("bindings", {})
        row = rows.get(event["issue"])
        if (
            not row
            or row["sid"] != event["sid"]
            or event["activity_id"] in row.get("handled", [])
        ):
            return True
        if not row.get("rid"):
            return False
        issue = self.restore(row)
        if event["stop"]:
            await asyncio.to_thread(issue.stop)
        else:
            await asyncio.to_thread(
                issue.direction,
                event["text"],
                event["activity_id"],
                self.waiting_for_answer(row),
            )
        row.pop("asked", None)
        row.pop("delivery_id", None)
        row.setdefault("handled", []).append(event["activity_id"])
        row.update(stopped=issue.stopped, rid=issue.rid)
        self.save(event["issue"], row)
        return True

    async def start(self) -> None:
        self.task = self.ctx.spawn_task(self.watch())

    async def close(self) -> None:
        if self.task:
            self.task.cancel()

    async def watch(self) -> None:
        while True:
            for key, row in self.ctx.state.get("bindings", {}).items():
                if (
                    not row.get("rid")
                    or row["stopped"]
                    or row.get("finished") == row["rid"]
                ):
                    continue
                try:
                    await self.relay(key, row)
                except Exception as exc:
                    # An unavailable provider for one issue must not end the platform task.
                    log.warning(
                        "Issue relay interrupted for %s (%s)", key, type(exc).__name__
                    )
            await asyncio.sleep(1)

    async def relay(self, key: str, row: Json) -> None:
        issue = self.restore(row)
        status = await asyncio.to_thread(issue.status)
        if status["status"] in ("unknown", "cancelled") and self.waiting_for_answer(
            row
        ):
            return
        controls = status.get("pending_controls", [])
        latest = self.ctx.state.get("bindings", {})[key]
        if latest != row:
            return
        summary = None
        if (
            controls
            and controls[0]["kind"] == "clarify"
            and row.get("asked") != controls[0]["prompt_id"]
        ):
            change = {"asked": controls[0]["prompt_id"]}
        elif status["status"] in ("completed", "failed", "unknown", "cancelled"):
            change = {"finished": row["rid"]}
        else:
            return
        if "delivery_id" not in row:
            row["delivery_id"] = str(uuid4())
            self.save(key, row)
        issue.activity_id = row["delivery_id"]
        if "asked" in change:
            await asyncio.to_thread(issue.post, "elicitation", controls[0]["question"])
        else:
            summary = await asyncio.to_thread(issue.finish, status)
        current = self.ctx.state.get("bindings", {})[key]
        if current != row:
            return
        row.pop("delivery_id", None)
        self.save(key, {**row, **change})
        if (
            summary
            and row["origin"].get("platform") == "slack"
            and self.slack_allowed(row["origin"])
        ):
            try:
                await asyncio.to_thread(return_to_slack, row["origin"], summary)
            except Exception as exc:
                # Linear already has the result. Never replay it for a Slack error.
                log.warning(
                    "Slack return unconfirmed for %s (%s)", key, type(exc).__name__
                )
