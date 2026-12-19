import hmac
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import requests

from hermes import ready

mode, job = sys.argv[1:]
sid = "opened" if mode == "cron" else "existing"


def wait(f: Callable[[], bool]) -> None:
    for _ in range(500):
        if f():
            return
        time.sleep(0.1)
    raise TimeoutError(f)


def callback(
    activity: str, text: str, action: str = "prompted", signal: str | None = None
) -> None:
    Path(activity + ".json").write_text(json.dumps(dict(text=text, signal=signal)))
    raw = json.dumps(
        dict(
            webhookTimestamp=int(time.time() * 1000),
            action=action,
            type="AgentSessionEvent",
            organizationId="work",
            appUserId="app",
            agentSession=dict(id=sid, issueId="ticket"),
            **({"agentActivity": dict(id=activity)} if action == "prompted" else {}),
        )
    ).encode()
    signature = hmac.digest(
        os.environ["LINEAR_SESSION_WEBHOOK_SECRET"].encode(), raw, "sha256"
    ).hex()
    res = requests.post(
        "http://127.0.0.1:8651/webhooks/linear-session",
        data=raw,
        headers={"Linear-Signature": signature},
        timeout=15,
    )
    print(activity, res.status_code, res.text[:130])
    res.raise_for_status()


def records() -> list[tuple[str, dict[str, Any]]]:
    if not Path("outbound").exists():
        return []
    return [
        (field, values)
        for field, values in map(json.loads, Path("outbound").read_text().splitlines())
    ]


def sent(kind: str) -> bool:
    return any(d["input"].get("content", {}).get("type") == kind for _, d in records())


def check_ready() -> None:

    ready()

    def connected() -> bool:
        with socket.socket() as sock:
            return sock.connect_ex(("127.0.0.1", 8651)) == 0

    wait(connected)


def check_routine_discovery() -> None:
    issue_id = Path("routine-input.txt").read_text().strip()
    trace = [
        json.loads(line)
        for line in Path("model.log").read_text().splitlines()
        if line.startswith("{")
    ]
    discovery_index = next(
        index
        for index, row in enumerate(trace)
        if row.get("last_message", {}).get("tool_call_id") == "call_probe_discovery"
        and issue_id in row["last_message"]["content"]
    )
    pickup_index = next(
        index
        for index, row in enumerate(trace)
        if any(
            call["id"] == "call_probe_pickup"
            and json.loads(call["function"]["arguments"])["arguments"]["issue_id"]
            == issue_id
            for call in row.get("response", {}).get("tool_calls", [])
        )
    )
    assert discovery_index < pickup_index


check_ready()
if mode == "cron":
    subprocess.run(["hermes", "cron", "run", job], check=True)
else:
    callback(
        "delegate",
        "ownership unchanged. Inspect source.txt and write a release note.",
        action="created",
    )
wait(Path("started").exists)
if mode in ("ask", "offline"):
    wait(lambda: sent("elicitation"))
if mode == "offline":
    Path("restart").touch()
    wait(Path("restarted").exists)
    check_ready()
if mode == "steer":
    callback("initial", "Write for directors.")
    callback("correction", "Write for operators.")
    callback("initial", "Write for directors.")
if mode in ("ask", "plan", "offline"):
    callback("correction", "Write for operators.")
if mode in ("resume", "restart"):
    callback("stop", "Stop", signal="stop")
    time.sleep(1)
    assert not Path("result.txt").exists()
    callback("hold", "Stay brief")
    wait(lambda: sent("response"))
    assert not Path("result.txt").exists()
    if mode == "restart":
        Path("restart").touch()
        wait(Path("restarted").exists)
        check_ready()
    callback("resume", "Resume")
Path("go").touch()
if mode == "offline":
    wait(lambda: sent("response") or sent("error"))
    answers = [
        v["input"]["content"]["body"]
        for f, v in records()
        if f == "agentActivityCreate" and v["input"]["content"]["type"] == "response"
    ]
    assert answers == [
        "For operators: ownership unchanged\n\nSYN-107 title"
    ] and not sent("error"), records()
    print("PASS offline", answers)
    sys.exit(0)
wait(
    lambda: (
        any(
            v["input"]
            .get("content", {})
            .get("body", "")
            .startswith("Release note written")
            for f, v in records()
        )
        or sent("error")
    )
)
print("events", records())
assert sent("response") and not sent("error")
assert sum(f == "agentSessionCreateOnIssue" for f, _ in records()) == int(
    mode == "cron"
)
assert all(
    d["input"]["agentSessionId"] == sid
    for f, d in records()
    if f == "agentActivityCreate"
)
result = Path("result.txt").read_text()
assert (
    result
    == ("For operators" if mode in ("ask", "steer", "plan") else "SYN-107")
    + ": ownership unchanged | source-734\n"
)
if mode == "cron":
    check_routine_discovery()
events = records()
published_at = next(
    index
    for index, (field, values) in enumerate(events)
    if field == "agentActivityCreate"
    and values["input"]["content"]["body"].startswith("Release note written")
)
plans = [
    values["input"]["plan"]
    for field, values in events[:published_at]
    if field == "agentSessionUpdate"
]
if mode == "plan":
    assert any(
        field == "agentSessionUpdate"
        and values["id"] == sid
        and values["input"].get("summary") == "Publish operator release note"
        for field, values in events[:published_at]
    )
    assert len(plans) == 3 and all(len(plan) == 2 for plan in plans)
    assert plans[1] == [
        {"content": "Confirm ownership", "status": "completed"},
        {"content": "Write operator note", "status": "inProgress"},
    ]
    steps = ["Confirm ownership", "Write operator note"]
elif mode == "cron":
    steps = ["Check evidence", "Publish note"]
else:
    steps = ["Review the issue", "Complete and verify the work"]
assert plans[-1] == [{"content": step, "status": "completed"} for step in steps]
print("PASS", mode, result)
