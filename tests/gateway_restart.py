"""Exercise private issue recovery across a real gateway process boundary."""

import asyncio
import json
import os
import runpy
import signal
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer


if __name__ == "__main__":
    # Replace Linear and optional Slack transports. Run the pinned CLI with its normal
    # gateway, scheduler, session store and tool dispatch.
    if Path("slack-test").exists():
        from slack_transport import simulate

        simulate()
    post = aiohttp.ClientSession.post
    endpoint = sys.argv[1]

    def route(client: aiohttp.ClientSession, url: str, **kwargs: Any) -> Any:
        if url == "https://api.linear.app/graphql":
            url = endpoint
        return post(client, url, **kwargs)

    with patch.object(aiohttp.ClientSession, "post", route):
        sys.argv = ["hermes", "gateway", "run"]
        runpy.run_module("hermes_cli.main", run_name="__main__")


@asynccontextmanager
async def gateway(home: Path, endpoint: str) -> AsyncIterator[None]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(Path(__file__).resolve()),
        endpoint,
        cwd=home,
        start_new_session=True,
        env={
            **(
                {
                    "SLACK_ALLOWED_USERS": (home / "slack-test").read_text(),
                    "SLACK_BOT_TOKEN": "xoxb-synthetic",
                    "SLACK_APP_TOKEN": "xapp-synthetic",
                }
                if (home / "slack-test").exists()
                else {}
            ),
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "HERMES_HOME": str(home),
            "LANG": "C.UTF-8",
            "LINEARSESSIONS_ALLOWED_USERS": "operator,app"
            if "callback_port" in (home / "config.yaml").read_text()
            else "operator",
            "LINEAR_AGENT_TOKEN": "synthetic",
            "LINEAR_SESSION_WEBHOOK_SECRET": "synthetic-signature",
            "PYTHONPATH": "/opt/hermes",
        },
    )
    try:
        async with asyncio.timeout(55):
            yield
        assert process.returncode is None, "Gateway exited before the test interruption"
    finally:
        if process.returncode is None:
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()


async def restart(
    home: Path,
    endpoint: str,
    prompts: list[dict[str, Any]],
    prompt: Callable[[str], dict[str, Any]],
    writes: Callable[[], list[dict[str, Any]]],
) -> None:
    started = asyncio.Event()
    interrupted = asyncio.Event()
    turns: list[str] = []
    accepted = asyncio.Event()

    async def model(request: web.Request) -> web.StreamResponse:
        if request.method == "GET":
            return web.json_response(
                {"object": "list", "data": [{"id": "test-model", "object": "model"}]}
            )
        body = await request.json()
        messages = body["messages"]
        delta: dict[str, Any] = {"role": "assistant", "content": "PRIVATE_OUTPUT"}
        if body.get("tools") and messages[-1]["role"] == "user":
            text = messages[-1]["content"]
            turns.append(text)
            if len(turns) == 1:
                started.set()
                await interrupted.wait()
                return web.Response(status=503)
            context = json.JSONDecoder().raw_decode(text[text.index("{") :])[0]
            plan = [dict(step, status="completed") for step in context["plan"]]
            args = dict(
                issue=context["issue"],
                revision=context["revision"],
                plan=plan,
                result="Checked " + context["instruction"],
                evidence="Queue depth is zero",
            )
            delta = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "complete",
                        "type": "function",
                        "function": {
                            "name": "linear_session_complete",
                            "arguments": json.dumps(args),
                        },
                    }
                ],
            }
        elif messages[-1]["role"] == "tool" and '"accepted": true' in str(
            messages[-1]["content"]
        ):
            accepted.set()
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        finish = "tool_calls" if "tool_calls" in delta else "stop"
        for token, reason in ((delta, None), ({}, finish)):
            chunk = dict(
                id="test",
                model="test-model",
                object="chat.completion.chunk",
                created=1,
                choices=[dict(index=0, delta=token, finish_reason=reason)],
            )
            await response.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        await response.write(b"data: [DONE]\n\n")
        return response

    def send(key: str, body: str) -> None:
        message = prompt(key)
        message["content"]["body"] = body
        prompts.insert(0, message)

    app = web.Application()
    app.router.add_route("*", "/v1/{path:.*}", model)
    async with TestServer(app) as server:
        path = home / "config.yaml"
        config = json.loads(path.read_text())
        config.update(
            model=dict(
                default="test-model",
                provider="custom",
                base_url=str(server.make_url("/v1")),
                api_key="synthetic",
                context_length=200000,
            ),
            platforms=dict(
                linearsessions=dict(
                    enabled=True,
                    typing_indicator=False,
                    gateway_restart_notification=False,
                )
            ),
            platform_toolsets=dict(linearsessions=["linear-work"]),
        )
        path.write_text(json.dumps(config))
        async with gateway(home, endpoint):
            # The issue is open in another process. No Linear turn exists to discard.
            async with asyncio.timeout(20):
                while len(writes()) == 3:
                    await asyncio.sleep(0.1)
            notice = writes()[3]["content"]
            assert not turns and notice["type"] == "elicitation"
            assert "reply" in notice["body"].lower() and "discard" not in notice["body"]
            send("first", "Check west")
            await started.wait()
            assert "Check west" in turns[0]
        interrupted.set()
        send("correction", "Overdue jobs only")
        async with gateway(home, endpoint):
            while len(writes()) == 4:
                assert len(turns) == 1, (
                    "The gateway replayed a lost turn without consent"
                )
                await asyncio.sleep(0.1)
            assert len(turns) == 1
            assert "Resume" in writes()[4]["content"]["body"]
            send("release", "Resume")
            await accepted.wait()
            assert (
                len(turns) == 2
                and "Check west" in turns[1]
                and "Queue above threshold" in turns[1]
            )
            assert [
                row["content"]["body"] for row in writes()[5:] if "content" in row
            ] == ["Checked Overdue jobs only\n\nQueue depth is zero"]
            assert "PRIVATE_OUTPUT" not in str(writes())
