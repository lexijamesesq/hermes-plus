"""Verify that Linear authority comes from the retrieved session and activity."""

import io
from email.message import Message
import json
import unittest
from typing import Any
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from linear.service import Service

from linear.linear import Linear, LinearError, Rejected


class Authority(unittest.TestCase):
    def setUp(self) -> None:
        operator = {"id": "operator", "app": False}
        app = {"id": "app", "app": True}
        self.change: dict[str, Any] = {
            "createdAt": "2026-12-18T18:00:00Z",
            "actor": operator,
            "botActor": None,
            "fromDelegate": None,
            "toDelegate": app,
        }
        self.activity: dict[str, Any] = {
            "id": "activity",
            "agentSession": {"id": "session"},
            "promptAuthor": operator,
            "user": operator,
            "content": {
                "__typename": "AgentActivityPromptContent",
                "body": "Write for operators.",
            },
        }
        self.data: dict[str, Any] = {
            "viewer": app,
            "organization": {"id": "workspace"},
            "agentSession": {
                "id": "session",
                "createdAt": self.change["createdAt"],
                "appUser": app,
                "creator": operator,
                "issue": {
                    "id": "issue",
                    "identifier": "SYN-107",
                    "title": "Verify the release note",
                    "team": {"id": "team"},
                    "delegate": app,
                    "history": {"nodes": [self.change]},
                },
            },
            "agentActivity": self.activity,
        }
        self.payload = {
            "type": "AgentSessionEvent",
            "organizationId": "workspace",
            "appUserId": "app",
            "agentSession": {"id": "session", "issueId": "issue"},
            "agentActivity": {"id": "activity"},
        }
        self.client = Linear(lambda: "synthetic")

    def event(self, action: str) -> dict[str, Any]:
        response = io.BytesIO(json.dumps({"data": self.data}).encode())
        with patch("urllib.request.OpenerDirector.open", return_value=response):
            return self.client.event(
                dict(self.payload, action=action),
                "workspace",
                "app",
                "team",
                "operator",
            )

    def test_operator_delegation_and_direction(self) -> None:
        self.assertEqual(self.event("created")["issue"], "SYN-107")
        direction = self.event("prompted")
        self.assertEqual(direction["text"], "Write for operators.")
        self.assertEqual(direction["activity_id"], "activity")
        self.assertIs(direction["stop"], False)

    def test_foreign_event_or_graphql_scope_is_rejected(self) -> None:
        session = self.data["agentSession"]
        for source, record, field in (
            ("webhook workspace", self.payload, "organizationId"),
            ("webhook app", self.payload, "appUserId"),
            ("API workspace", self.data["organization"], "id"),
            ("API viewer", self.data, "viewer"),
            ("session app", session, "appUser"),
            ("issue team", session["issue"]["team"], "id"),
        ):
            other = (
                {"id": "foreign", "app": True}
                if field in ("viewer", "appUser")
                else "foreign"
            )
            with patch.dict(record, {field: other}):
                for action in ("created", "prompted"):
                    with (
                        self.subTest(source=source, action=action),
                        self.assertRaises(Rejected),
                    ):
                        self.event(action)

    def test_latest_automated_delegation_is_rejected(self) -> None:
        self.data["agentSession"]["issue"]["history"]["nodes"].append(
            dict(self.change, createdAt="2026-12-18T18:00:01Z", botActor={"id": "bot"})
        )
        with self.assertRaises(Rejected):
            self.event("created")

    def test_direction_and_stop_require_the_authoritative_operator(self) -> None:
        self.activity["promptAuthor"] = {"id": "other-user", "app": False}
        for signal in (None, "stop"):
            with self.subTest(signal=signal), self.assertRaises(Rejected):
                self.activity["signal"] = signal
                self.event("prompted")

    def test_missing_prompt_lookup_stays_retryable(self) -> None:
        self.data["agentActivity"] = None
        with self.assertRaises(LinearError) as failure:
            self.event("prompted")
        self.assertNotIsInstance(failure.exception, Rejected)

    def test_transport_failure_stays_retryable(self) -> None:
        self.payload["action"] = "created"
        with (
            patch(
                "urllib.request.OpenerDirector.open", side_effect=URLError("offline")
            ),
            self.assertRaises(LinearError) as failure,
        ):
            self.client.event(self.payload, "workspace", "app", "team", "operator")
        self.assertNotIsInstance(failure.exception, Rejected)


class Credentials(unittest.TestCase):
    def test_rejection_informs_next_lookup_without_replaying_write(self) -> None:
        def token(rejected: str | None = None) -> str:
            return "new" if rejected == "old" else "old"

        def legacy(**kwargs: object) -> str:
            self.assertFalse(kwargs)
            return "old"

        def positional(rejected: str | None = None, /) -> str:
            return "old"

        opaque = Mock(side_effect=legacy)
        opaque.__signature__ = "unavailable"
        for status, provider, expected in (
            (401, token, "new"),
            (403, token, "old"),
            (401, lambda: "old", "old"),
            (401, legacy, "old"),
            (401, positional, "old"),
            (401, opaque, "old"),
        ):
            with self.subTest(status=status, provider=provider):
                ctx = Mock()
                ctx.get_config.side_effect = {"credential_provider": "app"}.get
                service = Service(ctx)
                entry = Mock()
                entry.load.return_value = provider
                failure = HTTPError(
                    "https://api.linear.app", status, "", Message(), None
                )
                response = io.BytesIO(b'{"data":{"ok":true}}')
                with (
                    patch("linear.service.entry_points", return_value=(entry,)),
                    patch(
                        "urllib.request.OpenerDirector.open",
                        side_effect=[failure, response],
                    ) as send,
                ):
                    with self.assertRaises(LinearError):
                        service.client()("mutation { publish }", {})
                    self.assertEqual(send.call_count, 1)
                    service.client()("query { viewer }", {})
                    self.assertEqual(
                        send.call_args.args[0].get_header("Authorization"),
                        f"Bearer {expected}",
                    )

    def test_late_401_does_not_hide_rejection_of_new_token(self) -> None:
        self.check_late_rejection(False, "second")
        self.check_late_rejection(True, "fresh")

    def check_late_rejection(self, also_rejected: bool, expected: str) -> None:
        ctx = Mock()
        ctx.get_config.side_effect = {"credential_provider": "app"}.get
        service = Service(ctx)
        entry = Mock()
        current = "first"

        def token(rejected: str | None = None) -> str:
            nonlocal current
            if rejected == current:
                current = "fresh"
            return current

        entry.load.return_value = token

        def delayed(*args: object, **kwargs: object) -> None:
            nonlocal current
            if current == "first":
                current = "second"
                if also_rejected:
                    with self.assertRaises(LinearError):
                        service.client()("query { viewer }", {})
                else:
                    self.assertEqual(service.token(), "second")
            raise HTTPError("https://api.linear.app", 401, "", Message(), None)

        with (
            patch("linear.service.entry_points", return_value=(entry,)),
            patch("urllib.request.OpenerDirector.open", side_effect=delayed),
        ):
            with self.assertRaises(LinearError):
                service.client()("query { viewer }", {})
            self.assertEqual(service.token(), expected)
