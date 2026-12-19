import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, "/probe")
from hermes import ready  # noqa: E402


def wait_for(pred: Callable[[], object], reason: str) -> None:
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.1)
    raise TimeoutError(reason)


def calls() -> list[dict[str, Any]]:
    path = Path("slack-vendor.jsonl")
    return (
        [json.loads(line) for line in path.read_text().splitlines()]
        if path.exists()
        else []
    )


def reply() -> dict[str, Any] | None:
    return next(
        (
            call["data"]
            for call in calls()
            if call["kind"] == "chat.postMessage"
            and "Release note written" in call["data"].get("text", "")
        ),
        None,
    )


ready()
wait_for(
    lambda: "Socket Mode connected" in Path("gateway.log").read_text(), "Slack setup"
)
Path("inject").touch()
wait_for(Path("started").exists, "native issue pickup")
Path("go").touch()
wait_for(reply, "Slack completion")
assert Path("result.txt").read_text() == "SYN-107: ownership unchanged | source-734\n"
outbound = [json.loads(line) for line in Path("outbound").read_text().splitlines()]
assert sum(method == "agentSessionCreateOnIssue" for method, _ in outbound) == 1
assert any(
    call["kind"] == "socket-reply"
    and call["data"].get("envelope_id") == "fixture-pickup"
    for call in calls()
)
completion = reply()
assert completion is not None
assert completion["thread_ts"] == "1730001100.000100"
assert completion["channel"] == "D123456789"
published_at = next(
    index
    for index, (method, values) in enumerate(outbound)
    if method == "agentActivityCreate"
    and values["input"]["content"]["body"].startswith("Release note written")
)
plans = [
    values["input"]["plan"]
    for method, values in outbound[:published_at]
    if method == "agentSessionUpdate"
]
assert plans[-1] == [
    {"content": "Check evidence", "status": "completed"},
    {"content": "Publish note", "status": "completed"},
]
print("Native Slack Socket Mode pickup and thread return passed", completion)
