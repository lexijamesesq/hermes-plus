"""One Linear session maps to one Hermes conversation."""

import json
from typing import Any
from collections.abc import Callable

from .linear import Linear, LinearError

Json = dict[str, Any]
INSTRUCTIONS = (
    "Use available issue tools to read the actual issue and relevant discussion. "
    "Name the work and share your own checklist with issue_update on delegation. "
    "Never publish private conversations, credentials or raw tool output in any activity, question, plan or result. Use issue_update to replace the current plan "
    "when it changes. Ask with clarify only when blocked. After verifying the result at "
    "its source, return only a JSON object with public outcome and evidence strings and "
    "a plan array of {content,status} entries. Use completed or canceled for each step. "
    "Never claim a result without evidence."
)

CREATE = "mutation($input:AgentSessionCreateOnIssue!){agentSessionCreateOnIssue(input:$input){success agentSession{id}}}"
UPDATE = "mutation($id:String!,$input:AgentSessionUpdateInput!){agentSessionUpdate(id:$id,input:$input){success}}"
POST = "mutation($input:AgentActivityCreateInput!){agentActivityCreate(input:$input){success}}"


OPENING = """
query Opening($id: String!) {
  agentSession(id: $id) {
    activities(first: 10) { nodes { content { ... on AgentActivityThoughtContent { body } } } }
  }
}
"""


class Issue:
    sid: str
    activity_id: str | None = None

    def __init__(self, api: Callable[..., Json], linear: "Linear") -> None:
        self.api, self.linear = api, linear
        self.stopped = False

    def open(self, issue: str) -> str:
        return str(
            self.linear(CREATE, {"input": {"issueId": issue}})[
                "agentSessionCreateOnIssue"
            ]["agentSession"]["id"]
        )

    def announce(
        self, finding: str, title: str, steps: list[str], *, retry: bool
    ) -> None:
        posted = False
        if retry:
            session = self.linear(OPENING, {"id": self.sid}).get("agentSession")
            if not session:
                raise LinearError("Linear did not return the existing session.")
            notes = session["activities"]["nodes"]
            posted = any(note["content"].get("body") == finding for note in notes)
        if not posted:
            self.post("thought", finding)
        plan = [dict(content=s, status="pending") for s in steps]
        plan[0]["status"] = "inProgress"
        self.linear(UPDATE, {"id": self.sid, "input": {"summary": title, "plan": plan}})

    def start(self, issue: str, finding: str) -> None:
        self.launch(
            {
                "input": f"Issue {issue}. Finding: {finding}",
            },
            "pickup",
        )
        self.session = self.status()["session_id"]

    def launch(self, body: Json, activity: str) -> None:
        body["instructions"] = INSTRUCTIONS
        self.rid = self.api("runs", body, f"{self.sid}-{activity}")["run_id"]
        self.path = "runs/" + self.rid

    def status(self) -> Json:
        return self.api(self.path)

    def post(self, kind: str, body: str) -> None:
        data: Json = dict(agentSessionId=self.sid, content=dict(type=kind, body=body))
        if self.activity_id:
            data["id"] = self.activity_id
        try:
            self.linear(POST, {"input": data})
        except LinearError:
            if not self.activity_id:
                raise
            # A lost response does not mean Linear discarded the activity.
            receipt = self.linear(
                "query($id:String!){agentActivity(id:$id){id agentSession{id}}}",
                {"id": self.activity_id},
            )["agentActivity"]
            if (
                receipt["id"] != self.activity_id
                or receipt["agentSession"]["id"] != self.sid
            ):
                raise

    def stop(self) -> None:
        self.stopped = True
        self.api(self.path + "/stop", {})
        self.post("thought", "Stop requested.")

    def direction(
        self, text: str, activity: str, read_only_answer: bool = False
    ) -> Json | None:
        status = self.status()
        if self.stopped:
            if text.strip().lower() != "resume" or status["status"] != "cancelled":
                self.post(
                    "response",
                    "Still stopped. Send Resume by itself after cancellation.",
                )
                return None
            self.stopped = False
        if status["status"] == "unknown":
            if not read_only_answer:
                self.post(
                    "error",
                    "Hermes lost the running turn. Check the source for changes before resolving the interrupted run.",
                )
                return None
            self.api(
                self.path + "/resolve-unknown",
                {
                    "admission_id": status["admission_id"],
                    "execution_generation": status["execution_generation"],
                },
            )
        for c in status["pending_controls"]:
            if c["kind"] == "clarify":
                return self.api(
                    self.path + "/clarify",
                    dict(
                        request_id=c["prompt_id"],
                        execution_generation=c["execution_generation"],
                        answer=text,
                    ),
                )
        if status["status"] == "running":
            return self.api(self.path + "/steer", {"input": text})
        self.launch(dict(session_id=self.session, input=text), activity)
        return None

    def finish(self, receipt: Json) -> str | None:
        if self.stopped:
            return None
        try:
            result = json.loads(receipt["output"])
        except (ValueError, TypeError, KeyError):
            result = None
        if not isinstance(result, dict):
            result = {}
        plan = result.get("plan")
        if (
            receipt["status"] != "completed"
            or not isinstance(plan, list)
            or not plan
            or not all(
                isinstance(step, dict)
                and step.get("status") in ("completed", "canceled")
                and step.get("content")
                for step in plan
            )
            or not all(
                isinstance(result.get(key), str) and result[key].strip()
                for key in ("outcome", "evidence")
            )
        ):
            self.post(
                "error",
                "The result could not be verified. Check the issue evidence before retrying.",
            )
            return None
        summary = f"{result['outcome']}\n\n{result['evidence']}"
        self.linear(UPDATE, {"id": self.sid, "input": {"plan": plan}})
        self.post("response", summary)
        return summary
