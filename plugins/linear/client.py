"""Minimal asynchronous client for Linear agent sessions."""

from collections.abc import Sequence
from dataclasses import dataclass, field

from aiohttp import ClientError, ClientSession, ClientTimeout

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


READ = """
query Read($session: String!, $after: String) {
  agentSession(id: $session) {
    id issue { id } appUser { id organization { id } } dismissedAt archivedAt
    activities(first: 25, after: $after, orderBy: createdAt) {
      nodes { id signal user { id active app } content { __typename ... on AgentActivityPromptContent { body } } }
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


class Linear:
    def __init__(self, session: ClientSession):
        self.session = session

    async def _request(self, token, query, variables, field):
        try:
            async with self.session.post(
                "https://api.linear.app/graphql",
                headers={"Authorization": f"Bearer {token}"},
                json={"query": query, "variables": variables},
                allow_redirects=False,
                timeout=ClientTimeout(total=10),
            ) as response:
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
        result = data.get(field) if isinstance(data, dict) else None
        if not isinstance(result, dict) or (
            field != "agentSession" and result.get("success") is not True
        ):
            raise ProtocolError("Linear did not confirm the operation")
        return result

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
        self, token: str, session: str, steps: Sequence[tuple[str, str]]
    ) -> None:
        plan = [{"content": text, "status": status} for text, status in steps]
        await self._request(
            token,
            PLAN,
            {"session": session, "input": {"plan": plan}},
            "agentSessionUpdate",
        )

    async def publish(self, token: str, session: str, kind: str, body: str) -> None:
        if kind not in {"thought", "elicitation", "response", "error"}:
            raise ValueError("Unsupported public activity")
        if not isinstance(body, str) or not body.strip():
            raise ValueError("Expected a public text update")
        activity = {"agentSessionId": session, "content": {"type": kind, "body": body}}
        await self._request(token, PUBLISH, {"input": activity}, "agentActivityCreate")

    async def prompts(
        self,
        token: str,
        *,
        workspace: str,
        app: str,
        session: str,
        issue: str,
        actor: str,
    ) -> list[Prompt]:
        """Return authorized prompts in order, starting at the latest Stop, if present."""
        if not all(
            isinstance(x, str) and x.strip()
            for x in (workspace, app, session, issue, actor)
        ):
            raise ValueError("Missing conversation identity")
        prompts = []
        cursors = set()
        seen = set()
        after = None
        for _ in range(20):
            record = await self._request(
                token, READ, {"session": session, "after": after}, "agentSession"
            )
            try:
                owner = record["appUser"]
                if (
                    record["id"] != session
                    or record["issue"]["id"] != issue
                    or owner["id"] != app
                    or owner["organization"]["id"] != workspace
                    or record["dismissedAt"] is not None
                    or record["archivedAt"] is not None
                ):
                    raise ProtocolError("Conversation is no longer active or in scope")
                activities = record["activities"]
                for node in activities["nodes"]:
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
            except (TypeError, KeyError):
                raise ProtocolError("Incomplete conversation response") from None
        raise ProtocolError("Conversation exceeds the polling limit")
