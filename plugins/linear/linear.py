"""Linear OAuth app transport and authoritative issue/session lookups."""

import datetime
import json
from collections.abc import Callable
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

IDENTITY = "organization { id } viewer { id app }"
ISSUE = "id identifier title archivedAt team { id } delegate { id app }"
VERIFY_ISSUE = f"""
query VerifyIssue($issue: String!) {{
  {IDENTITY}
  issue(id: $issue) {{ {ISSUE} }}
}}
"""
VERIFY_EVENT = """
query VerifyEvent($session: String!) {
  IDENTITY_FIELDS
  agentSession(id: $session) {
    id createdAt archivedAt dismissedAt sourceMetadata
    sourceComment { id }
    appUser { id app }
    creator { id app }
    issue {
      ISSUE_FIELDS
      history(first: 50) {
        nodes {
          createdAt
          actor { id app }
          botActor { id }
          fromDelegate { id }
          toDelegate { id }
        }
      }
    }
  }

}
""".replace("IDENTITY_FIELDS", IDENTITY).replace("ISSUE_FIELDS", ISSUE)
VERIFY_PROMPT = """
query VerifyPrompt($session: String!, $activity: String!) {
  IDENTITY_FIELDS
  agentSession(id: $session) {
    id archivedAt dismissedAt
    appUser { id app }
    issue { ISSUE_FIELDS }
  }
  agentActivity(id: $activity) {
    id archivedAt signal
    agentSession { id }
    promptAuthor { id app }
    user { id app }
    content { __typename ... on AgentActivityPromptContent { body } }
  }
}
""".replace("IDENTITY_FIELDS", IDENTITY).replace("ISSUE_FIELDS", ISSUE)


class LinearError(RuntimeError):
    """Linear transport or authoritative lookup failed."""


class Rejected(LinearError):
    """The event or returned authority evidence disallows an action."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> None:
        return None


def _object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _id(value: object) -> Any:
    return _object(value).get("id")


def _instant(value: object) -> datetime.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return timestamp if timestamp.tzinfo else None


class Linear:
    def __init__(
        self,
        token_callable: Callable[[], str],
        endpoint: str = "https://api.linear.app/graphql",
        unauthorized: Callable[[str], None] | None = None,
    ) -> None:
        self._unauthorized = unauthorized
        target = urlsplit(endpoint)
        local = target.hostname in ("127.0.0.1", "::1", "localhost")
        if endpoint != "https://api.linear.app/graphql" and not (
            local
            and target.scheme in ("http", "https")
            and not target.username
            and not target.password
        ):
            raise ValueError("Use the Linear API endpoint or a loopback fixture.")
        self._token = token_callable
        self._endpoint = endpoint
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def __call__(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        token = self._token()
        if (
            not isinstance(token, str)
            or not token
            or any(char.isspace() for char in token)
        ):
            raise LinearError("A Linear OAuth app access token is required.")
        request = Request(
            self._endpoint,
            data=json.dumps({"query": query, "variables": variables}).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=10) as response:
                payload = json.load(response)
        except (URLError, OSError, ValueError) as exc:
            if isinstance(exc, HTTPError):
                exc.close()
                if exc.code == 401 and self._unauthorized:
                    self._unauthorized(token)
            raise LinearError("The Linear API request failed.") from None
        data = _object(payload).get("data")
        if _object(payload).get("errors") or not isinstance(data, dict) or not data:
            raise LinearError("The Linear GraphQL operation failed.")
        is_mutation = query.lstrip().startswith("mutation")
        if is_mutation and any(
            _object(result).get("success") is not True for result in data.values()
        ):
            raise LinearError("Linear did not confirm the mutation.")
        return data

    @staticmethod
    def _check_identity(data: dict[str, Any], workspace: str, app: str) -> None:
        viewer = _object(data.get("viewer"))
        organization = _object(data.get("organization"))
        if not viewer or not organization:
            raise LinearError("Linear did not return the app and workspace.")
        if (
            not workspace
            or not app
            or organization.get("id") != workspace
            or viewer.get("id") != app
            or viewer.get("app") is not True
        ):
            raise Rejected("The Linear OAuth app or workspace does not match.")

    @staticmethod
    def _check_issue(issue: dict[str, Any], team: str) -> None:
        if not issue:
            raise LinearError("Linear did not return the issue.")
        if (
            not team
            or _id(issue.get("team")) != team
            or not issue.get("id")
            or not issue.get("identifier")
            or issue.get("archivedAt") is not None
        ):
            raise Rejected("The issue is outside the configured team or is archived.")

    def verify_issue(
        self, issue_id: str, workspace: str, app: str, team: str
    ) -> dict[str, Any]:
        data = self(VERIFY_ISSUE, {"issue": issue_id})
        self._check_identity(data, workspace, app)
        issue = _object(data.get("issue"))
        self._check_issue(issue, team)
        if issue_id not in (issue["id"], issue["identifier"]):
            raise Rejected("The returned issue does not match the requested issue.")
        return issue

    def event(
        self,
        payload: dict[str, Any],
        workspace: str,
        app: str,
        team: str,
        operator: str,
    ) -> dict[str, Any]:
        """Verify an event from the caller's authenticated Linear webhook."""
        webhook_session = _object(payload.get("agentSession"))
        action, sid = payload.get("action"), webhook_session.get("id")
        activity_id = _id(payload.get("agentActivity"))
        if (
            payload.get("type") != "AgentSessionEvent"
            or action not in ("created", "prompted")
            or not operator
            or not sid
            or (action == "prompted" and not activity_id)
            or payload.get("organizationId") != workspace
            or payload.get("appUserId") != app
        ):
            raise Rejected("The Linear event does not match this app and workspace.")

        query = VERIFY_EVENT if action == "created" else VERIFY_PROMPT
        data = self(
            query,
            {"session": sid}
            if action == "created"
            else {"session": sid, "activity": activity_id},
        )
        self._check_identity(data, workspace, app)
        session = _object(data.get("agentSession"))
        if not session:
            raise LinearError("Linear did not return the issue session.")
        issue = _object(session.get("issue"))
        activity = _object(data.get("agentActivity"))
        app_user = _object(session.get("appUser"))
        self._check_issue(issue, team)
        if (
            session.get("id") != sid
            or webhook_session.get("issueId") != issue["id"]
            or app_user.get("id") != app
            or app_user.get("app") is not True
            or session.get("archivedAt") is not None
        ):
            raise Rejected("Wrong issue session.")
        if action == "created":
            if session.get("dismissedAt") or not self._delegated_by_operator(
                session, issue, app, operator
            ):
                raise Rejected("No verified operator delegation.")
            return dict(
                action=action,
                sid=sid,
                issue=issue["identifier"],
                text=issue["title"],
                activity_id=sid,
                stop=False,
            )
        if not activity:
            raise LinearError("Linear did not return the prompt activity.")
        if (
            activity.get("id") != activity_id
            or _id(activity.get("agentSession")) != sid
            or activity.get("archivedAt") is not None
        ):
            raise Rejected("Wrong prompt.")

        author, user = (_object(activity.get(key)) for key in ("promptAuthor", "user"))
        content = _object(activity.get("content"))
        signal = activity.get("signal")
        if (
            author.get("id") != operator
            or author.get("app") is not False
            or user.get("id") != operator
            or user.get("app") is not False
            or content.get("__typename") != "AgentActivityPromptContent"
            or signal not in (None, "stop")
        ):
            raise Rejected("The activity is not an authorized human prompt.")
        stop = signal == "stop"
        if session.get("dismissedAt") is not None and not stop:
            raise Rejected("The Linear session is dismissed.")
        text = content.get("body")
        if not isinstance(text, str) or (not stop and not text.strip()):
            raise Rejected("The Linear prompt has no usable text.")
        return dict(
            action=action,
            sid=sid,
            issue=issue["identifier"],
            text=text,
            activity_id=activity_id,
            stop=stop,
        )

    @staticmethod
    def _delegated_by_operator(
        session: dict[str, Any], issue: dict[str, Any], app: str, operator: str
    ) -> bool:
        creator = _object(session.get("creator"))
        delegate = _object(issue.get("delegate"))
        if (
            creator.get("id") != operator
            or creator.get("app") is not False
            or delegate.get("id") != app
            or delegate.get("app") is not True
            or session.get("sourceComment") is not None
            or session.get("sourceMetadata") is not None
        ):
            return False

        started = _instant(session.get("createdAt"))
        history = _object(issue.get("history")).get("nodes")
        if started is None or not isinstance(history, list):
            return False
        # Session creator can be an assignee for automated delegation. Require
        # the latest related issue-history entry to identify the human actor.
        changes = []
        for change in history:
            if app not in (
                _id(change.get("fromDelegate")),
                _id(change.get("toDelegate")),
            ):
                continue
            changed = _instant(change.get("createdAt"))
            if changed is None:
                return False
            changes.append((changed, change))
        if not changes:
            return False
        changed, latest = max(changes, key=lambda change: change[0])
        actor = _object(latest.get("actor"))
        return (
            abs((changed - started).total_seconds()) <= 30
            and _id(latest.get("toDelegate")) == app
            and _id(latest.get("fromDelegate")) != app
            and actor.get("id") == operator
            and actor.get("app") is False
            and latest.get("botActor") is None
        )
