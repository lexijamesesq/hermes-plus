"""Translate session references and public activities. Hermes owns the run."""

import asyncio
from requests.exceptions import ConnectionError as ApiUnavailable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hermes_cli.plugins_context import PluginContext
from importlib.metadata import entry_points
from gateway.platforms._shared import get_scoped_secret
from .runs import runs
from .flow import Issue, UPDATE, Json
from .linear import Linear
from .entry import return_to_slack


class Service:
    def __init__(self, ctx: "PluginContext") -> None:
        self.ctx = ctx
        self.scope = tuple(
            ctx.get_config(k) for k in ("workspace", "app", "team", "operator")
        )
        self.task: asyncio.Task[None] | None = None

    def token(self) -> str:
        name = self.ctx.get_config("credential_provider")
        if not name:
            return str(get_scoped_secret("LINEAR_AGENT_TOKEN") or "")
        (provider,) = entry_points(group="hermes_plus.linear_credentials", name=name)
        return str(provider.load()())

    def client(self) -> Linear:

        return Linear(
            self.token,
            self.ctx.get_config("linear_endpoint", "https://api.linear.app/graphql"),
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
            return {"success": False}
        if origin["platform"] == "slack" and not self.slack_allowed(origin):
            return {"success": False}
        if origin["platform"] == "cron" and origin.get(
            "job_id"
        ) not in self.ctx.get_config("jobs", []):
            return {"success": False}
        return await asyncio.to_thread(
            self.pickup, issue_id, finding, title, plan, origin
        )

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
        rows = self.ctx.state.get("bindings", {})
        if identifier in rows:
            return {"success": False, "reason": "Already linked"}
        issue = Issue(runs, client)
        issue.start(identifier, finding, title, plan, existing)
        rows[identifier] = dict(
            sid=issue.sid,
            session=issue.session,
            rid=issue.rid,
            stopped=False,
            origin=origin,
        )
        self.ctx.state.set("bindings", rows)
        return {"success": True, "session": issue.sid}

    def restore(self, row: Json) -> Issue:
        issue = Issue(runs, self.client())
        issue.sid, issue.rid, issue.session = row["sid"], row["rid"], row["session"]
        issue.path = "runs/" + issue.rid
        issue.stopped = row["stopped"]
        return issue

    def progress(self, session: str, args: Json) -> Json:
        rows = self.ctx.state.get("bindings", {})
        for row in rows.values():
            if session and row["session"] == session and not row["stopped"]:
                issue = self.restore(row)
                update = {"plan": args["plan"]}
                if args.get("title"):
                    update["title"] = args["title"]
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
        event = await asyncio.to_thread(self.client().event, payload, *self.scope)
        if not event:
            return True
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
        row.setdefault("handled", []).append(event["activity_id"])
        row.update(stopped=issue.stopped, rid=issue.rid)
        self.ctx.state.set("bindings", rows)
        return True

    async def start(self) -> None:
        self.task = self.ctx.spawn_task(self.watch())

    async def close(self) -> None:
        if self.task:
            self.task.cancel()

    async def watch(self) -> None:
        while True:
            for key, row in self.ctx.state.get("bindings", {}).items():
                if row["stopped"] or row.get("finished") == row["rid"]:
                    continue
                issue = self.restore(row)
                try:
                    status = await asyncio.to_thread(issue.status)
                except ApiUnavailable:
                    # The local Runs server can start after platform adapters.
                    continue
                if status["status"] in (
                    "unknown",
                    "cancelled",
                ) and self.waiting_for_answer(row):
                    continue
                controls = status.get("pending_controls", [])
                if (
                    controls
                    and controls[0]["kind"] == "clarify"
                    and row.get("asked") != controls[0]["prompt_id"]
                ):
                    await asyncio.to_thread(
                        issue.post, "elicitation", controls[0]["question"]
                    )
                    row.update(asked=controls[0]["prompt_id"])
                elif status["status"] in (
                    "completed",
                    "failed",
                    "unknown",
                    "cancelled",
                ):
                    summary = await asyncio.to_thread(issue.finish, status)
                    if (
                        summary
                        and row["origin"].get("platform") == "slack"
                        and self.slack_allowed(row["origin"])
                    ):
                        await asyncio.to_thread(return_to_slack, row["origin"], summary)
                    row.update(finished=row["rid"])
                else:
                    continue
                rows = self.ctx.state.get("bindings", {})
                if rows[key]["rid"] == row["rid"]:
                    rows[key].update(
                        {k: row[k] for k in ("finished", "asked") if k in row}
                    )
                self.ctx.state.set("bindings", rows)
            await asyncio.sleep(1)
