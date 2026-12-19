"""Minimal asynchronous client for Linear agent sessions."""

import time
from math import ceil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout

RETRY = "Retry the action"
OUTCOMES = ("It finished with the change", "It finished without the change", "Not sure")

VERIFY = """
query Verify($issue: String!) {
  viewer { id app active organization { id } }
  issue(id: $issue) { id archivedAt team { id } }
}
"""

START = """
mutation Start($input: AgentSessionCreateOnIssue!) {
  agentSessionCreateOnIssue(input: $input) { success agentSession { id } }
}
"""
PLAN = """
mutation Plan($session: String!, $input: AgentSessionUpdateInput!) {
  agentSessionUpdate(id: $session, input: $input) { success }
}
"""
PUBLISH = """
mutation Publish($input: AgentActivityCreateInput!) {
  agentActivityCreate(input: $input) { success }
}
"""


CHECK_PLAN = """
query CheckPlan($session: String!) {
  agentSession(id: $session) {
    id issue { id } appUser { id organization { id } }
    dismissedAt archivedAt summary plan
  }
}
"""
CHECK_ACTIVITY = """
query CheckActivity($session: String!, $id: ID!) {
  agentSession(id: $session) {
    id issue { id } appUser { id organization { id } }
    activities(first: 1, includeArchived: true, filter: {id: {eq: $id}}) {
      nodes {
        id archivedAt ephemeral signal user { id }
        content {
          __typename
          ... on AgentActivityResponseContent { body }
          ... on AgentActivityThoughtContent { body }
          ... on AgentActivityElicitationContent { body }
        }
      }
    }
  }
}
"""

READ = """
query Read($session: String!, $after: String) {
  viewer { id app active organization { id } }
  agentSession(id: $session) {
    id issue { id archivedAt } appUser { id organization { id } } dismissedAt archivedAt
    activities(first: 25, after: $after, orderBy: createdAt, filter: {type: {eq: "prompt"}}) {
      nodes { id createdAt signal user { id active app } content { __typename ... on AgentActivityPromptContent { body } } }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""


@dataclass(frozen=True)
class Prompt:
    id: str
    stop: bool
    body: str = field(repr=False)


class ProtocolError(Exception):
    """The remote outcome may be ambiguous. Reconcile before retrying writes."""

    def __init__(self, message: str, retry_after: str | None = None):
        super().__init__(message)
        self.retry_after = retry_after

    def retry_delay(self) -> int:
        """Respect a provider delay in seconds, with a one-minute minimum."""
        value = self.retry_after or ""
        if len(value) < 10 and value.isascii() and value.isdigit():
            return max(60, int(value))
        return 60


class AccessDenied(ProtocolError):
    """A read was explicitly refused. Revalidate before resuming."""


class SessionClosed(ProtocolError):
    """The verified session was dismissed or archived."""


def _closed(record: dict[str, Any], issue_archived: Any = None) -> bool:
    closed = False
    for stamp in (record["dismissedAt"], record["archivedAt"], issue_archived):
        if stamp is None:
            continue
        try:
            parsed = datetime.fromisoformat(stamp)
        except (TypeError, ValueError) as error:
            raise ProtocolError("Invalid session timestamp") from error
        if parsed.tzinfo is None:
            raise ProtocolError("Missing session time zone")
        closed = True
    return closed


@dataclass
class RateLimit:
    """One app user shares a budget across the listener and issue tools."""

    until: float = 0

    def throttle(self, headers: Mapping[str, str]) -> ProtocolError:
        error = ProtocolError("Linear rate limit", headers.get("Retry-After"))
        minimum = error.retry_delay()
        seconds = minimum
        for resource in ("Requests", "Endpoint-Requests", "Complexity"):
            prefix = "X-RateLimit-" + resource
            reset = headers.get(prefix + "-Reset", "")
            if (
                headers.get(prefix + "-Remaining") == "0"
                and reset.isascii()
                and reset.isdigit()
                and len(reset) <= 14
            ):
                seconds = max(seconds, ceil(int(reset) / 1000 - time.time()))
        if not error.retry_after or seconds > minimum:
            error.retry_after = str(seconds)
        self.until = max(self.until, time.monotonic() + seconds)
        return error


class Linear:
    def __init__(
        self,
        session: ClientSession,
        budget: RateLimit | None = None,
        reject: Callable[[str], None] | None = None,
    ):
        self.reject = reject
        self.session = session
        self.requests = 0
        self.budget = budget or RateLimit()

    async def _request(
        self, token: str, query: str, variables: dict[str, object], field: str | None
    ) -> dict[str, Any]:
        remaining = self.budget.until - time.monotonic()
        if remaining > 0:
            raise ProtocolError("Linear rate limit", str(ceil(remaining)))
        try:
            self.requests += 1
            async with self.session.post(
                "https://api.linear.app/graphql",
                headers={"Authorization": f"Bearer {token}"},
                json={"query": query, "variables": variables},
                allow_redirects=False,
                timeout=ClientTimeout(total=10),
            ) as response:
                if response.status == 401 and self.reject:
                    self.reject(token)
                if response.status == 429:
                    raise self.budget.throttle(response.headers)
                if response.status in (401, 403) and query in (READ, VERIFY):
                    raise AccessDenied(
                        "Linear refused access", response.headers.get("Retry-After")
                    )
                if response.status != 200:
                    raise ProtocolError(
                        f"Linear HTTP {response.status}",
                        response.headers.get("Retry-After"),
                    )
                payload = await response.json()
        except (TimeoutError, ClientError, ValueError):
            raise ProtocolError("No usable Linear response") from None
        if not isinstance(payload, dict) or payload.get("errors"):
            raise ProtocolError("Linear returned an invalid or partial response")
        data = payload.get("data")
        if field is None and isinstance(data, dict):
            return data
        result = data.get(field) if isinstance(data, dict) else None
        if not isinstance(result, dict) or (
            field not in ("agentSession", "agentActivity")
            and result.get("success") is not True
        ):
            raise ProtocolError("Linear did not confirm the operation")
        return result

    async def verify(
        self,
        token: str,
        workspace: str,
        app: str,
        issue: str,
        *,
        team: str | None = None,
    ) -> bool:
        data = await self._request(token, VERIFY, {"issue": issue}, None)
        return (
            self.in_scope(data, data.get("issue"), workspace, app, issue)
            and data["issue"]["archivedAt"] is None
            and (team is None or data["issue"]["team"]["id"] == team)
        )

    @staticmethod
    def in_scope(
        data: dict[str, Any], target: Any, workspace: str, app: str, issue: str
    ) -> bool:
        try:
            viewer = data["viewer"]
            ids = (viewer["organization"]["id"], viewer["id"], target["id"])
            flags = (viewer["app"], viewer["active"])
            archived = target["archivedAt"]
        except (KeyError, TypeError):
            raise ProtocolError("Incomplete verification response") from None
        if (
            not all(isinstance(value, str) and value.strip() for value in ids)
            or not all(type(value) is bool for value in flags)
            or (archived is not None and not isinstance(archived, str))
        ):
            raise ProtocolError("Invalid verification response")
        return ids == (workspace, app, issue) and all(flags)

    async def start(self, token: str, issue: str) -> str:
        result = await self._request(
            token, START, {"input": {"issueId": issue}}, "agentSessionCreateOnIssue"
        )
        session = result.get("agentSession")
        sid = session.get("id") if isinstance(session, dict) else None
        if not isinstance(sid, str) or not sid.strip():
            raise ProtocolError("Linear returned no session ID")
        return sid

    async def plan(
        self,
        token: str,
        session: str,
        steps: Sequence[tuple[str, str]],
        *,
        title: str | None = None,
    ) -> None:
        plan = [{"content": text, "status": status} for text, status in steps]
        await self._request(
            token,
            PLAN,
            {
                "session": session,
                "input": {"plan": plan, **({"summary": title} if title else {})},
            },
            "agentSessionUpdate",
        )

    async def acknowledge(
        self, token: str, session: str, body: str = "I received your reply."
    ) -> None:
        activity = {
            "agentSessionId": session,
            "ephemeral": True,
            "content": {"type": "thought", "body": body},
        }
        await self._request(token, PUBLISH, {"input": activity}, "agentActivityCreate")

    async def publish(
        self,
        token: str,
        session: str,
        kind: str,
        body: str,
        *,
        activity_id: str | None = None,
        recovery: str = "",
    ) -> None:
        if kind not in {"thought", "elicitation", "response", "error"}:
            raise ValueError("Unsupported public activity")
        if not isinstance(body, str) or not body.strip():
            raise ValueError("Expected a public text update")
        activity: dict[str, Any] = {
            "agentSessionId": session,
            "content": {"type": kind, "body": body},
        }
        if recovery:
            choices = (RETRY, "Not sure") if recovery == "retry" else OUTCOMES
            activity["signal"] = "select"
            activity["signalMetadata"] = {
                "options": [{"label": value, "value": value} for value in choices]
            }
        if activity_id is not None:
            activity["id"] = activity_id
        await self._request(token, PUBLISH, {"input": activity}, "agentActivityCreate")

    async def check_plan(
        self,
        token: str,
        session: str,
        steps: list[tuple[str, str]],
        title: str | None,
        *,
        workspace: str,
        app: str,
        issue: str,
    ) -> bool:
        record = await self._request(
            token, CHECK_PLAN, {"session": session}, "agentSession"
        )
        if (
            record.get("id") != session
            or _closed(record)
            or record["issue"]["id"] != issue
            or record["appUser"]["id"] != app
            or record["appUser"]["organization"]["id"] != workspace
        ):
            return False
        plan = record.get("plan")
        return (
            isinstance(plan, dict)
            and plan.get("entries") == [{"content": c, "status": s} for c, s in steps]
            and (title is None or record.get("summary") == title)
        )

    async def check_activity(
        self,
        token: str,
        activity_id: str,
        *,
        session: str,
        workspace: str,
        app: str,
        issue: str,
        body: str,
        final: bool,
        asking: bool,
        recovery: bool = False,
    ) -> bool | None:
        """Return None only when the scoped session has no such activity."""
        target = await self._request(
            token,
            CHECK_ACTIVITY,
            {"id": activity_id, "session": session},
            "agentSession",
        )
        try:
            if (
                target["id"] != session
                or target["issue"]["id"] != issue
                or target["appUser"]["id"] != app
                or target["appUser"]["organization"]["id"] != workspace
            ):
                raise ProtocolError("Unexpected activity session")
            nodes = target["activities"]["nodes"]
            if nodes == []:
                return None
            if not isinstance(nodes, list) or len(nodes) != 1:
                raise ProtocolError("Invalid activity evidence")
            row = nodes[0]
            return bool(
                row["id"] == activity_id
                and row["archivedAt"] is None
                and row["ephemeral"] is False
                and row["signal"] == ("select" if recovery else None)
                and row["user"]["id"] == app
                and row["content"]["__typename"]
                == (
                    "AgentActivityResponseContent"
                    if final
                    else "AgentActivityElicitationContent"
                    if asking
                    else "AgentActivityThoughtContent"
                )
                and row["content"]["body"] == body
            )
        except (KeyError, TypeError):
            raise ProtocolError("Incomplete activity evidence") from None

    async def prompts(
        self,
        token: str,
        *,
        workspace: str,
        app: str,
        session: str,
        issue: str,
        actor: str,
        reconciled: str | None = None,
        page_limit: int = 20,
    ) -> list[Prompt]:
        """Return authorized prompts in order, starting at the latest Stop, if present."""
        if not all(
            isinstance(x, str) and x.strip()
            for x in (workspace, app, session, issue, actor)
        ):
            raise ValueError("Missing conversation identity")
        prompts: list[Prompt] = []
        cursors = set()
        seen = set()
        after = None
        previous = None
        if type(page_limit) is not int or page_limit < 1:
            raise ValueError("Expected a positive page budget")
        for _ in range(page_limit):
            data = await self._request(
                token, READ, {"session": session, "after": after}, None
            )
            try:
                record = data["agentSession"]
                if not self.in_scope(data, record["issue"], workspace, app, issue):
                    raise ProtocolError("Account mismatch")
                owner = record["appUser"]
                if (
                    record["id"] != session
                    or owner["id"] != app
                    or owner["organization"]["id"] != workspace
                ):
                    raise ProtocolError("Conversation is no longer active or in scope")
                if _closed(record, record["issue"]["archivedAt"]):
                    raise SessionClosed("Linear session closed")
                activities = record["activities"]
                nodes = activities["nodes"]
                if not isinstance(nodes, list):
                    raise ProtocolError("Missing activities")
                # Validate the whole page before trusting a Stop or a checkpoint.
                for node in nodes:
                    created = datetime.fromisoformat(node["createdAt"])
                    if created.tzinfo is None or (
                        previous is not None and created > previous
                    ):
                        raise ProtocolError("Expected newest-first activity pages")
                    previous = created
                for node in nodes:
                    content = node["content"]
                    if (
                        content["__typename"] != "AgentActivityPromptContent"
                        or node["user"]["id"] != actor
                        or node["user"]["active"] is not True
                        or node["user"]["app"] is not False
                    ):
                        continue
                    key = node["id"]
                    if key in seen:
                        continue
                    if (
                        not isinstance(key, str)
                        or not key
                        or not isinstance(content["body"], str)
                    ):
                        raise ProtocolError("Incomplete prompt")
                    if key == reconciled:
                        return prompts[::-1]
                    seen.add(key)
                    stop = node["signal"] == "stop"
                    if node["signal"] is not None and not stop:
                        raise ProtocolError("Unsupported prompt signal")
                    prompts.append(Prompt(key, stop, content["body"]))
                    if stop:
                        return prompts[::-1]
                page = activities["pageInfo"]
                if page["hasNextPage"] is False:
                    return prompts[::-1]
                if page["hasNextPage"] is not True:
                    raise ProtocolError("Missing pagination state")
                after = page["endCursor"]
                if not isinstance(after, str) or not after or after in cursors:
                    raise ProtocolError("Invalid pagination cursor")
                cursors.add(after)
            except (TypeError, KeyError, ValueError):
                raise ProtocolError("Incomplete conversation response") from None
        raise ProtocolError("Conversation exceeds the polling limit")

    async def delegation(
        self,
        token: str,
        *,
        workspace: str,
        app: str,
        team: str,
        issue: str,
        session: str,
        operator: str,
        admitted: bool,
    ) -> Prompt | None:
        """Check a new human delegation against current Linear authority."""
        query = """
        query Delegation($session: String!) {
          viewer { id active app organization { id } }
          agentSession(id: $session) {
            id archivedAt dismissedAt status createdAt sourceMetadata sourceComment { id } appUser { id }
            creator { id active app }
            issue {
              id archivedAt team { id } delegate { id } title
              history(first: 1) {
                nodes { createdAt updatedAt actorId botActor { id } toDelegate { id } }
              }
            }
          }
        }
        """
        data = await self._request(token, query, {"session": session}, None)
        try:
            parent = data["agentSession"]
            target = parent["issue"]
            creator = parent["creator"]
            if creator is None or target["delegate"] is None:
                return None
            # Only the signed first event needs history. After admission
            # an unrelated edit can replace the latest change. Recheck
            # the same session and its current permissions on every load.
            if not admitted:
                history = target["history"]["nodes"]
                if history == []:
                    return None
                (change,) = history
                opened = datetime.fromisoformat(parent["createdAt"])
                if (
                    change["botActor"] is not None
                    or change["actorId"] != operator
                    or change["toDelegate"] is None
                    or change["toDelegate"]["id"] != app
                    or not datetime.fromisoformat(change["createdAt"])
                    <= opened
                    <= datetime.fromisoformat(change["updatedAt"])
                ):
                    return None
            if (
                not self.in_scope(data, target, workspace, app, issue)
                or target["team"]["id"] != team
                or target["delegate"]["id"] != app
                or parent["sourceComment"] is not None
                or parent["sourceMetadata"] is not None
                or parent["id"] != session
                or parent["appUser"]["id"] != app
                or not (
                    parent["status"] == "pending"
                    or (admitted and parent["status"] == "active")
                )
                or _closed(parent, target["archivedAt"])
                or creator["id"] != operator
                or creator["app"] is not False
                or creator["active"] is not True
                or not isinstance(target["title"], str)
            ):
                return None
            return Prompt("delegation", False, target["title"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ProtocolError("Incomplete delegation response") from exc

    async def released(
        self,
        token: str,
        *,
        workspace: str,
        app: str,
        team: str,
        issue: str,
        session: str,
        activity: str,
        operator: str,
    ) -> Prompt | None:
        """Read exactly the released activity, never a neighboring queued prompt."""
        query = """
        query Released($session: String!, $activity: ID!) {
          viewer { id active app organization { id } }
          agentActivities(first: 2, filter: {
            agentSessionId: {eq: $session}, id: {eq: $activity}
          }) {
            nodes {
              id archivedAt signal user { id active app } promptAuthor { id }
              agentSession {
                id archivedAt dismissedAt appUser { id }
                issue { id archivedAt team { id } }
              }
              content { __typename ... on AgentActivityPromptContent { body } }
            }
          }
        }
        """
        data = await self._request(
            token, query, {"session": session, "activity": activity}, None
        )
        try:
            nodes = data["agentActivities"]["nodes"]
            if not isinstance(nodes, list) or len(nodes) != 1:
                return None
            row = nodes[0]
            parent = row["agentSession"]
            target = parent["issue"]
            user = row["user"]
            if (
                not self.in_scope(data, target, workspace, app, issue)
                or target["team"]["id"] != team
                or parent["id"] != session
                or parent["appUser"]["id"] != app
                or _closed(parent, target["archivedAt"])
                or row["id"] != activity
                or row["archivedAt"] is not None
                or user["app"] is not False
                or user["active"] is not True
                or user["id"] != operator
                or row["promptAuthor"]["id"] != operator
                or row["content"]["__typename"] != "AgentActivityPromptContent"
            ):
                return None
            body = row["content"]["body"]
            if (
                not isinstance(body, str)
                or not body.strip()
                and row["signal"] != "stop"
            ):
                return None
            return Prompt(activity, row["signal"] == "stop", body)
        except (TypeError, KeyError):
            raise ProtocolError("Incomplete released activity") from None
