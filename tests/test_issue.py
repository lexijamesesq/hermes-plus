"""Observable Linear results from native Runs receipts."""

import unittest
from unittest.mock import Mock
import json
from linear.flow import Issue


class Completion(unittest.TestCase):
    def setUp(self) -> None:
        self.linear = Mock()
        self.issue = Issue(Mock(), self.linear)
        self.issue.sid = "session"

    def test_final_plan_is_the_agents_current_checklist(self) -> None:
        plan = [
            {"content": "Read evidence", "status": "completed"},
            {"content": "Publish original brief", "status": "canceled"},
        ]
        output = json.dumps(
            dict(outcome="Revised", evidence="Issue discussion", plan=plan)
        )
        self.assertEqual(
            self.issue.finish({"status": "completed", "output": output}),
            "Revised\n\nIssue discussion",
        )
        update, post = self.linear.call_args_list
        self.assertEqual(update.args[1], {"id": "session", "input": {"plan": plan}})
        self.assertEqual(post.args[1]["input"]["content"]["type"], "response")

    def test_no_success_without_a_resolved_plan_and_evidence(self) -> None:
        for result in (
            {"outcome": "Done"},
            {
                "outcome": "Done",
                "evidence": "Source",
                "plan": [{"content": "Still writing", "status": "pending"}],
            },
        ):
            self.assertIsNone(
                self.issue.finish({"status": "completed", "output": json.dumps(result)})
            )
            self.assertEqual(
                self.linear.call_args.args[1]["input"]["content"]["type"], "error"
            )
