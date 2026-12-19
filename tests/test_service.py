"""Recovery at the Hermes and Linear request boundaries."""

import asyncio
import json
import unittest
from unittest.mock import Mock, patch
from typing import Any

from requests import Timeout
from linear.service import Service
from linear.entry import register_entry
from linear.linear import LinearError
from linear.flow import CREATE, POST, UPDATE


class Relay(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.ctx = Mock()
        self.ctx.state = Mock()
        self.state: dict[str, Any] = {}
        self.ctx.state.get.side_effect = lambda k, d: json.loads(
            json.dumps(self.state.get(k, d))
        )
        self.ctx.state.set.side_effect = self.state.__setitem__
        self.ctx.get_config.side_effect = lambda k, d=None: (
            ["job"] if k == "jobs" else k
        )
        self.service = Service(self.ctx)
        self.linear = Mock()
        self.linear.verify_issue.side_effect = lambda i, *args: {"identifier": i}
        self.linear.return_value = {
            "agentSessionCreateOnIssue": {"agentSession": {"id": "sid"}}
        }
        self.enterContext(
            patch.object(self.service, "client", return_value=self.linear)
        )
        self.api = self.enterContext(patch("linear.service.runs"))
        self.origin = {"platform": "cron", "job_id": "job"}

    async def submit(self) -> dict[str, Any]:
        register_entry(self.ctx, self.service.submit)
        tool = self.ctx.register_tool.call_args.kwargs["handler"]
        self.ctx.current_cron_execution.return_value = Mock(
            job_id="job", execution_id=str(self.api.call_count)
        )
        with patch(
            "linear.entry.bound_session_env", return_value=f"cron-{self.api.call_count}"
        ):
            value = await tool(
                dict(issue_id="TEST-1", finding="Found", title="Check", plan=["Verify"])
            )
        result: dict[str, Any] = json.loads(value)
        return result

    async def test_interrupted_plan_keeps_one_opening_activity(self) -> None:
        await self.check_opening(interrupt_at=UPDATE)

    async def test_interrupted_note_is_sent_only_after_session_is_found(self) -> None:
        await self.check_opening(interrupt_at=POST)

    async def check_opening(self, interrupt_at: str) -> None:
        interrupted = False
        visible = True
        notes: list[dict[str, Any]] = []
        plans: list[dict[str, Any]] = []

        def linear(query: str, variables: dict[str, Any]) -> dict[str, Any]:
            nonlocal interrupted
            if query == CREATE:
                return {"agentSessionCreateOnIssue": {"agentSession": {"id": "sid"}}}
            if query == interrupt_at and not interrupted:
                interrupted = True
                raise LinearError("interrupted opening")
            if query == POST:
                notes.append({"content": variables["input"]["content"]})
            elif query == UPDATE:
                plans.append(variables["input"])
            else:
                self.assertEqual(variables["id"], "sid")
                if not visible:
                    return {"agentSession": None}
                return {
                    "agentSession": {
                        "activities": {"nodes": [{"id": "opening"}] if notes else []}
                    }
                }
            return {}

        self.linear.side_effect = linear
        self.api.side_effect = [{"run_id": "run"}, {"session_id": "session"}]
        self.assertFalse((await self.submit())["success"])
        self.api.assert_not_called()
        if interrupt_at == POST:
            visible = False
            self.assertFalse((await self.submit())["success"])
            self.api.assert_not_called()
            self.assertFalse(notes)
            visible = True
        self.assertTrue((await self.submit())["success"])
        self.assertEqual(len(notes), 1)
        self.assertEqual(plans[-1]["summary"], "Check")
        self.assertEqual(
            sum(c.args[0] == CREATE for c in self.linear.call_args_list), 1
        )

    async def test_failed_launch_reuses_the_linear_session_on_retry(self) -> None:
        self.api.side_effect = [Timeout(), {"run_id": "run"}, {"session_id": "session"}]
        first = await self.submit()
        self.assertFalse(first["success"])
        self.assertTrue(first["error"])
        self.assertTrue((await self.submit())["success"])
        self.assertEqual(
            sum(c.args[0] == CREATE for c in self.linear.call_args_list), 1
        )
        self.assertEqual(self.api.call_args_list[0], self.api.call_args_list[1])
        self.assertTrue((await self.submit())["error"])

    async def test_unavailable_issue_does_not_silence_the_next_question(self) -> None:
        self.state["bindings"] = {
            k: dict(rid=k, session=k, sid=k, stopped=False, origin={})
            for k in ("first", "second")
        }

        def status(path: str) -> dict[str, Any]:
            if path == "runs/first":
                raise Timeout("private diagnostic")
            return dict(
                status="running",
                pending_controls=[
                    dict(kind="clarify", prompt_id="1", question="Which source?")
                ],
            )

        self.api.side_effect = status
        loop = asyncio.get_running_loop()
        sent = asyncio.Event()

        def post(query: str, variables: dict[str, Any]) -> None:
            if query == POST and variables["input"]["agentSessionId"] == "second":
                loop.call_soon_threadsafe(sent.set)

        self.linear.side_effect = post
        task = asyncio.create_task(self.service.watch())
        try:
            await asyncio.wait_for(sent.wait(), timeout=2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_refusal_and_lookup_outage_are_distinct(self) -> None:
        self.linear.event.side_effect = LinearError("private")
        self.assertFalse(await self.service.event({"action": "prompted"}))
        self.assertTrue(
            (
                await self.service.submit(
                    "TEST-1",
                    "Finding",
                    "Title",
                    ["Step"],
                    {"platform": "cron", "job_id": "other"},
                )
            )["error"]
        )

    async def test_denied_sender_does_not_request_redelivery(self) -> None:
        from linear.linear import Rejected

        self.linear.event.side_effect = Rejected("wrong author")
        self.assertTrue(await self.service.event({"action": "prompted"}))
        self.api.assert_not_called()

    async def test_failed_slack_return_keeps_the_confirmed_linear_result(self) -> None:
        self.api.side_effect = [
            {"run_id": "work"},
            {"session_id": "private"},
            {
                "status": "completed",
                "output": json.dumps(
                    {
                        "outcome": "Done",
                        "evidence": "Observed",
                        "plan": [{"content": "Verify", "status": "completed"}],
                    }
                ),
            },
        ]
        with patch.object(self.service, "slack_allowed", return_value=True):
            await self.service.submit(
                "TEST-1", "Found", "Check", ["Verify"], {"platform": "slack"}
            )
            with (
                patch(
                    "linear.service.return_to_slack",
                    side_effect=ValueError("private details"),
                ),
                self.assertLogs("linear.service") as logs,
            ):
                await self.service.relay("TEST-1", self.state["bindings"]["TEST-1"])
        self.assertNotIn("private details", str(logs.output))
        self.assertEqual(self.state["bindings"]["TEST-1"]["finished"], "work")
        self.assertEqual(
            [
                c.args[1]["input"]["content"]["type"]
                for c in self.linear.call_args_list
                if c.args[0] == POST
            ],
            ["thought", "response"],
        )

    async def test_lost_question_receipt_checks_linear_before_reposting(self) -> None:
        self.state["bindings"] = {
            "TEST-1": dict(
                rid="run", session="conv", sid="sid", stopped=False, origin={}
            )
        }
        self.api.return_value = dict(
            status="running",
            pending_controls=[
                dict(kind="clarify", prompt_id="first", question="Which source?")
            ],
        )
        accepted: list[str] = []

        def provider(query: str, variables: dict[str, Any]) -> dict[str, Any]:
            if query == POST:
                accepted.append(variables["input"].get("id", ""))
                raise LinearError("lost response")
            self.assertTrue(accepted[0])
            self.assertEqual(variables["id"], accepted[0])
            return {"agentActivity": {"id": accepted[0], "agentSession": {"id": "sid"}}}

        self.linear.side_effect = provider
        for _ in range(2):
            try:
                await self.service.relay("TEST-1", self.state["bindings"]["TEST-1"])
            except LinearError:
                pass
        self.assertEqual(len(accepted), 1)
        self.assertEqual(self.state["bindings"]["TEST-1"]["asked"], "first")

    async def test_only_the_original_slack_thread_can_retry(self) -> None:
        self.ctx.current_cron_execution.return_value = None
        register_entry(self.ctx, self.service.submit)
        tool = self.ctx.register_tool.call_args.kwargs["handler"]
        self.api.side_effect = [Timeout(), {"run_id": "run"}, {"session_id": "private"}]

        async def message(thread: str, message: str) -> bool:
            fields = dict(
                PLATFORM="slack",
                CHAT_ID="D123",
                MESSAGE_ID=message,
                THREAD_ID=thread,
                ID="conversation",
                ACTOR_ID="human",
                SCOPE_ID="workspace",
                CHAT_TYPE="dm",
            )
            with (
                patch(
                    "linear.entry.bound_session_env",
                    side_effect=lambda key: fields[key.removeprefix("HERMES_SESSION_")],
                ),
                patch.object(self.service, "slack_allowed", return_value=True),
            ):
                result = await tool(
                    dict(
                        issue_id="TEST-1",
                        finding="Found",
                        title="Check",
                        plan=["Verify"],
                    )
                )
            return bool(json.loads(result)["success"])

        self.assertFalse(await message("", "first"))
        self.assertFalse(await message("other", "second"))
        self.assertTrue(await message("first", "third"))
        self.assertEqual(
            sum(c.args[0] == CREATE for c in self.linear.call_args_list), 1
        )
