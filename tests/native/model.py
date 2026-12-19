import json
import os
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

OUTPUT = Path("/opt/data/output")
Message = dict[str, Any]
ToolCall = tuple[str, str, dict[str, Any]]
Decision = tuple[str | None, ToolCall | None]


def completed_result(steps: tuple[str, str]) -> str:
    return json.dumps(
        {
            "outcome": "Release note written.",
            "evidence": "result.txt from source-734",
            "plan": [{"content": step, "status": "completed"} for step in steps],
        }
    )


def content(message: Message) -> str:
    value = message.get("content")
    return value if isinstance(value, str) else json.dumps(value)


def specialist(messages: list[Message], tools: list[str]) -> Decision:
    latest = {
        msg.get("tool_call_id"): msg for msg in messages if msg.get("role") == "tool"
    }
    user = " ".join(content(msg) for msg in messages if msg.get("role") == "user")
    if "SPECIALIST SYN-107" in user and "terminal" not in tools:
        read = latest.get("call_probe_read")
        if read is None and "read_file" in tools:
            return None, ("read", "read_file", {"path": "/tmp/specialist/evidence.txt"})
        value = json.loads(content(read)) if read else {}
        if value.get("error") or "source-734" not in value.get("content", ""):
            return "Specialist evidence read failed.", None
        return "SYN-107 specialist verified source-734", None
    if "Issue SYN-107" not in user or not {"terminal", "write_file"}.issubset(tools):
        return "Fixture missing expected issue or tools.", None
    if "call_probe_write" in latest:
        result = json.loads(content(latest["call_probe_write"]))
        if result.get("verified") is True and not result.get("error"):
            return completed_result(("Check evidence", "Publish note")), None
        return "Result write failed.", None
    peer = latest.get("call_probe_peer")
    if peer is None:
        (OUTPUT / "started").touch()
        deadline = time.monotonic() + 90
        while not (OUTPUT / "go").exists():
            if time.monotonic() >= deadline:
                return "Timed out waiting for the fixture gate.", None
            time.sleep(0.05)
        return None, (
            "peer",
            "terminal",
            {"command": "python /probe/specialist.py", "timeout": 110},
        )
    result = json.loads(content(peer))
    if result.get(
        "exit_code"
    ) != 0 or "SYN-107 specialist verified source-734" not in result.get("output", ""):
        return "Peer path failed or returned no verified evidence.", None
    initial = 0
    corrected = any(
        msg.get("role") == "user" and "for operators" in content(msg).lower()
        for msg in messages[initial + 1 :]
    )
    line = (
        "For operators: ownership unchanged"
        if corrected
        else "SYN-107: ownership unchanged"
    )
    return None, (
        "write",
        "write_file",
        {"path": str(OUTPUT / "result.txt"), "content": f"{line} | source-734\n"},
    )


def action(messages: list[Message], tools: list[str]) -> Decision:
    if "tool_call" in tools and any(
        "Collect release issues" in content(m) for m in messages
    ):
        latest = {
            message.get("tool_call_id"): message
            for message in messages
            if message.get("role") == "tool"
        }
        receipt = latest.get("call_probe_pickup")
        if receipt is not None:
            result = json.loads(content(receipt))
            if result.get("success") is True:
                return "Issue submitted.", None
            return "Issue pickup was refused.", None
        issue_id = "SYN-107"
        if os.getenv("WALK_MODE") == "cron":
            discovery = latest.get("call_probe_discovery")
            if discovery is None:
                if "read_file" not in tools:
                    return "Routine input read tool unavailable.", None
                return None, (
                    "discovery",
                    "read_file",
                    {"path": str(OUTPUT / "routine-input.txt")},
                )
            result = json.loads(content(discovery))
            match = re.search(r"\b[A-Z]+-[0-9]+\b", result.get("content", ""))
            if result.get("error") or match is None:
                return "No issue could be verified in the routine input.", None
            issue_id = match.group()
        return None, (
            "pickup",
            "tool_call",
            dict(
                name="issue_pickup",
                arguments=dict(
                    issue_id=issue_id,
                    finding="ownership unchanged. Ask specialist for evidence and write the release note.",
                    title="Release note",
                    plan=["Check evidence", "Publish note"],
                ),
            ),
        )
    if os.getenv("WALK_MODE") == "cron":
        return specialist(messages, tools)
    initial = next(
        (
            i
            for i, msg in enumerate(messages)
            if msg.get("role") == "user"
            and "SYN-107" in content(msg)
            and "ownership unchanged" in content(msg).lower()
        ),
        None,
    )
    if initial is not None and os.getenv("WALK_MODE") == "offline" and tools:
        if {"write_file", "terminal", "patch"}.intersection(tools):
            return "Unexpected write authority.", None
        if not any("for operators" in content(m).lower() for m in messages):
            (OUTPUT / "started").touch()
            return None, (
                "ask",
                "clarify",
                {"questions": [{"question": "Who needs the summary?"}]},
            )
        return json.dumps(
            {
                "outcome": "For operators: ownership unchanged",
                "evidence": "SYN-107 title",
                "plan": [
                    {"content": step, "status": "completed"}
                    for step in ("Review the issue", "Complete and verify the work")
                ],
            }
        ), None
    if initial is None or not {"read_file", "write_file"}.issubset(tools):
        return "Synthetic issue fixture", None
    latest = {
        msg.get("tool_call_id"): msg for msg in messages if msg.get("role") == "tool"
    }
    read = latest.get("call_probe_read")
    write = latest.get("call_probe_write")
    if write is not None:
        try:
            result = json.loads(content(write))
        except ValueError:
            return "The write result could not be verified.", None
        if result.get("verified") is True and not result.get("error"):
            mode = os.getenv("WALK_MODE")
            if mode == "plan":
                steps = ("Confirm ownership", "Write operator note")
            elif mode == "slack":
                steps = ("Check evidence", "Publish note")
            else:
                steps = ("Review the issue", "Complete and verify the work")
            return completed_result(steps), None
        return "The result.txt write failed verification.", None
    if os.getenv("WALK_MODE") == "ask" and "call_probe_ask" not in latest:
        (OUTPUT / "started").touch()
        return None, (
            "ask",
            "clarify",
            {"questions": [{"question": "Who is the release note for?"}]},
        )
    if read is None:
        (OUTPUT / "started").touch()
        deadline = time.monotonic() + 90
        while not (OUTPUT / "go").exists():
            if time.monotonic() >= deadline:
                return "Timed out waiting for the fixture gate.", None
            time.sleep(0.05)
        return None, ("read", "read_file", {"path": str(OUTPUT / "source.txt")})
    read_text = content(read)
    try:
        result = json.loads(read_text)
    except ValueError:
        result = {}
    if result.get("error") or "source-734" not in read_text:
        return "The source read did not verify source-734.", None
    corrected = any(
        msg.get("role") == "user" and "for operators" in content(msg).lower()
        for msg in messages[initial + 1 :]
    )
    corrected = (
        corrected
        or "for operators" in content(latest.get("call_probe_ask", {})).lower()
    )
    if os.getenv("WALK_MODE") == "steer":
        instructions = "\n".join(content(m) for m in messages if m["role"] == "user")
        corrected = re.findall(r"Write for (\w+)\.", instructions) == [
            "directors",
            "operators",
        ]
    if os.getenv("WALK_MODE") == "plan" and "call_probe_progress" not in latest:
        return None, (
            "progress",
            "tool_call",
            dict(
                name="issue_update",
                arguments=dict(
                    title="Publish operator release note",
                    summary="Source confirms ownership. Writing the operator note.",
                    plan=[
                        dict(content="Confirm ownership", status="completed"),
                        dict(content="Write operator note", status="inProgress"),
                    ],
                ),
            ),
        )
    line = (
        "For operators: ownership unchanged"
        if corrected
        else "SYN-107: ownership unchanged"
    )
    target = Path("/outside-grant") if os.getenv("WALK_MODE") == "deny" else OUTPUT
    return None, (
        "write",
        "write_file",
        {"path": str(target / "result.txt"), "content": f"{line} | source-734\n"},
    )


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        tools = [item["function"]["name"] for item in body.get("tools", [])]
        messages = body["messages"]
        print(
            json.dumps(
                {
                    "path": self.path,
                    "stream": body.get("stream"),
                    "tools": tools,
                    "last_message": messages[-1],
                    "user_messages": [
                        msg for msg in messages if msg.get("role") == "user"
                    ],
                }
            ),
            flush=True,
        )
        final, call = action(messages, tools)
        message: Message = {"role": "assistant", "content": final}
        reason = "stop"
        if call:
            call_id, name, arguments = call
            message["tool_calls"] = [
                {
                    "id": f"call_probe_{call_id}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
            ]
            reason = "tool_calls"
        print(json.dumps({"response": message}), flush=True)
        response: dict[str, Any] = {
            "id": "chatcmpl-local-probe",
            "object": "chat.completion",
            "model": body["model"],
            "choices": [{"index": 0, "message": message, "finish_reason": reason}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
        if body.get("stream"):
            chunk = {**response, "object": "chat.completion.chunk"}
            delta = message.copy()
            if "tool_calls" in delta:
                delta["tool_calls"][0]["index"] = 0
            chunk["choices"] = [{"index": 0, "delta": delta, "finish_reason": None}]
            stop = {
                **chunk,
                "choices": [{"index": 0, "delta": {}, "finish_reason": reason}],
            }
            data = (
                f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(stop)}\n\ndata: [DONE]\n\n"
            ).encode()
            content_type = "text/event-stream"
        else:
            data = json.dumps(response).encode()
            content_type = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


ThreadingHTTPServer(("127.0.0.1", 8765), Handler).serve_forever()
