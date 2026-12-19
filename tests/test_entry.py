"""Observable issue-tool schemas and native Slack delivery results."""

from __future__ import annotations

import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from linear.entry import register_entry, register_progress, return_to_slack


class EntryTools(unittest.TestCase):
    def test_schemas_identify_the_linear_public_boundary(self) -> None:
        ctx = Mock()
        register_entry(ctx, AsyncMock())
        schema = ctx.register_tool.call_args.kwargs["schema"]
        self.assertIn("published to Linear", schema["description"])
        self.assertIn(
            "secrets", schema["parameters"]["properties"]["finding"]["description"]
        )

        register_progress(ctx, Mock())
        schema = ctx.register_tool.call_args.kwargs["schema"]
        self.assertIn("published to Linear", schema["description"])
        self.assertIn("private context", schema["description"])


class SlackReturn(unittest.TestCase):
    def setUp(self) -> None:
        self.origin = {
            "platform": "slack",
            "chat_id": "D123456789",
            "thread_id": "1730001100.000100",
        }

    def test_success_keeps_the_original_thread_target(self) -> None:
        receipt = json.dumps({"success": True, "message_id": "1730001101.000100"})
        with patch(
            "gateway.outbound.send.send_message_tool", return_value=receipt
        ) as send:
            self.assertEqual(return_to_slack(self.origin, "Public summary"), receipt)
        send.assert_called_once_with(
            {
                "target": "slack:D123456789:1730001100.000100",
                "message": "Public summary",
            }
        )

    def test_native_failures_and_unconfirmed_delivery_raise_safely(self) -> None:
        for receipt in (
            '{"error": "synthetic internal details"}',
            '{"success": false, "error": "synthetic internal details", "partial_success": true}',
            '{"success": 1}',
            '["synthetic internal details"]',
            "synthetic internal details",
        ):
            with (
                self.subTest(receipt=receipt),
                patch("gateway.outbound.send.send_message_tool", return_value=receipt),
                self.assertRaisesRegex(
                    ValueError, "^Slack did not confirm delivery\\.$"
                ),
            ):
                return_to_slack(self.origin, "Public summary")
