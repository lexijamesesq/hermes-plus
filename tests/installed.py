"""Run inside an isolated Hermes image with a disposable home."""

import asyncio
import json
import os
import shutil
import tarfile
import tempfile
from pathlib import Path
from unittest.mock import patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

ROOT = Path(__file__).resolve().parents[1]


async def run(home, case, *, archive: Path | None = None):
    os.environ.update(
        HERMES_HOME=str(home),
        LINEARSESSIONS_ALLOWED_USERS="operator",
        LINEAR_AGENT_TOKEN="synthetic",
    )
    if archive is None:
        shutil.copytree(ROOT / "plugins/linear", home / "plugins/linear")
    else:
        with tarfile.open(archive, "r:gz") as package:
            package.extractall(home, filter="data")
        assert (home / "plugins/linear/LICENSE").stat().st_size > 0
    config = {
        "plugins": {
            "enabled": ["linear"],
            "entries": {
                "linear": {
                    "settings": {
                        "workspace": "workspace",
                        "issue": "issue",
                        "app": "app",
                        "operator": "operator",
                        "plan": "Verify handoff",
                        "question": "Which sample?",
                        "outcome": "Sample verified.",
                    }
                }
            },
        }
    }
    (home / "config.yaml").write_text(json.dumps(config))
    from hermes_cli.plugins import discover_plugins
    from tools.registry import registry
    from gateway.session_context import set_session_vars, clear_session_vars
    from gateway.platform_registry import platform_registry
    from gateway.config import PlatformConfig

    discover_plugins()

    def tool(name, **context):
        tokens = set_session_vars(**context)
        try:
            result = registry.dispatch("linear_session_" + name, {})
            return json.loads(result)["accepted"]
        finally:
            clear_session_vars(tokens)

    records = []
    prompts = []
    archived = False

    async def service(request):
        body = await request.json()
        records.append(body)
        query = body["query"]
        owner = {
            "id": "app",
            "organization": {"id": "workspace"},
            "app": True,
            "active": True,
        }
        if case == "wrong-app":
            owner["id"] = "other"
        if case == "wrong-workspace":
            owner["organization"]["id"] = "other"
        if "viewer" in query:
            if (case == "incomplete" and len(records) == 1) or request.headers.get(
                "Authorization"
            ) == "Bearer unavailable":
                return web.json_response({"data": {"viewer": None, "issue": None}})
            data = {
                "viewer": dict(owner, id="other")
                if request.headers.get("Authorization") == "Bearer swapped"
                else owner,
                "issue": {
                    "id": "other" if case == "wrong-issue" else "issue",
                    "archivedAt": "2026-01-02T00:00:00Z" if archived else None,
                },
            }
        elif "agentSessionCreateOnIssue" in query:
            if case == "interrupted":
                return web.json_response(
                    {"errors": [{"message": "unknown write outcome"}]}
                )
            data = {
                "agentSessionCreateOnIssue": {
                    "success": True,
                    "agentSession": {"id": "chat"},
                }
            }
        elif "agentSessionUpdate" in query:
            if (
                case == "late-stop"
                and body["variables"]["input"]["plan"][0]["status"] == "completed"
            ):
                prompts.insert(0, prompt("stop", True))
            data = {"agentSessionUpdate": {"success": True}}
        elif "agentActivityCreate" in query:
            data = {"agentActivityCreate": {"success": True}}
        else:
            data = {
                "agentSession": {
                    "id": "chat",
                    "appUser": owner,
                    "issue": {"id": "issue"},
                    "dismissedAt": None,
                    "archivedAt": None,
                    "activities": {
                        "nodes": prompts,
                        "pageInfo": {"hasNextPage": False},
                    },
                }
            }
        return web.json_response({"data": data})

    def prompt(key, stop=False):
        return {
            "id": key,
            "user": {"id": "operator", "active": True, "app": False},
            "signal": "stop" if stop else None,
            "createdAt": "2026-01-01T00:00:00Z",
            "content": {
                "__typename": "AgentActivityPromptContent",
                "body": "PRIVATE_ANSWER",
            },
        }

    app = web.Application()
    app.router.add_post("/graphql", service)
    original = aiohttp.ClientSession.post
    async with TestServer(app) as server:

        def post(client, url, **kwargs):
            assert url == "https://api.linear.app/graphql"
            return original(client, server.make_url("/graphql"), **kwargs)

        with patch.object(aiohttp.ClientSession, "post", post):

            def make():
                adapter = platform_registry.create_adapter(
                    "linearsessions",
                    PlatformConfig(enabled=True, typing_indicator=False),
                )
                assert adapter is not None
                adapter.set_message_handler(handler)
                return adapter

            delivered = []
            cancelled = asyncio.Event()

            blocked = case.startswith("active-")

            async def handler(event):
                delivered.append(event)
                if blocked:
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        cancelled.set()
                        raise
                return "PRIVATE_MODEL_OUTPUT"

            adapter = make()
            assert not tool("start", platform="slack"), "unexpected non-scheduled start"
            from cron.scheduler import _CronRunScope

            def schedule():
                scope = _CronRunScope({}, "lab", "finding")
                scope.enter()
                try:
                    return json.loads(registry.dispatch("linear_session_start", {}))[
                        "accepted"
                    ]
                finally:
                    scope.exit()

            assert await asyncio.to_thread(schedule)
            if case == "incomplete":
                try:
                    await adapter.poll()
                except Exception as error:
                    assert type(error).__name__ == "ProtocolError"
                else:
                    raise AssertionError("Expected a retryable incomplete response")
                assert len(records) == 1
            if case == "expired-request":
                import time

                with patch("time.time", return_value=time.time() + 86401):
                    await adapter.poll()
                await make().poll()
                assert not records
                await adapter.disconnect()
                return
            if case == "start-loop":
                assert await adapter.connect()
                async with asyncio.timeout(5):
                    while not any("agentActivityCreate" in r["query"] for r in records):
                        await asyncio.sleep(0.01)
                await adapter.disconnect()
                return
            if case == "interrupted":
                try:
                    await adapter.poll()
                except Exception as error:
                    assert type(error).__name__ == "ProtocolError"
                await adapter.disconnect()
                await make().poll()
                assert (
                    sum("agentSessionCreateOnIssue" in r["query"] for r in records) == 1
                )
                return
            await adapter.poll()
            if case in {"wrong-app", "wrong-issue", "wrong-workspace"}:
                assert records and all(
                    "mutation" not in row["query"] for row in records
                )
                return
            assert (
                len([r for r in records if "agentSessionCreateOnIssue" in r["query"]])
                == 1
            )
            await adapter.disconnect()
            adapter = make()
            if case == "gateway":
                from gateway.run import GatewayRunner
                from gateway.config import GatewayConfig
                from gateway.session_authority import initialize_session_authority
                from gateway.session_results import execution_result

                runner = GatewayRunner(GatewayConfig())
                adapter.gateway_runner = runner
                runner.adapters = {adapter.platform: adapter}
                await initialize_session_authority(
                    runner, profile_id=str(home), instance_id="test"
                )
                runner._wire_adapter_handlers(adapter)
                runner._gateway_loop = asyncio.get_running_loop()
                runner._running = True

                async def turn(**kwargs):
                    result = await asyncio.to_thread(
                        registry.dispatch, "linear_session_confirm", {}
                    )
                    assert json.loads(result)["accepted"]
                    delivered.append(kwargs)
                    captured = execution_result.get()
                    if captured is not None:
                        captured["result"] = {
                            "final_response": "PRIVATE_MODEL_OUTPUT",
                            "messages": [],
                        }
                    return {"final_response": "PRIVATE_MODEL_OUTPUT", "messages": []}

                runner._run_agent = turn
            if case == "wrong-operator":
                other = prompt("untrusted")
                other["user"]["id"] = "other"
                prompts.append(other)
                await adapter.poll()
                await asyncio.sleep(0.05)
                assert not delivered
                assert not tool(
                    "confirm",
                    platform="linearsessions",
                    chat_id="chat",
                    user_id="other",
                    message_id="untrusted",
                )
                await adapter.disconnect()
                return
            if case == "waiting-restore":
                await adapter.poll()
                os.environ["LINEAR_AGENT_TOKEN"] = "unavailable"
                try:
                    await adapter.poll()
                except Exception as error:
                    assert type(error).__name__ == "ProtocolError"
                else:
                    raise AssertionError("Expected incomplete verification")
                os.environ["LINEAR_AGENT_TOKEN"] = "synthetic"
                archived = True
                prompts.append(prompt("answer"))
                await adapter.poll()
                await asyncio.sleep(0.05)
                assert not delivered, "Restored credential admitted an archived issue"
                await adapter.disconnect()
                return
            if case == "waiting-recovery":
                del os.environ["LINEAR_AGENT_TOKEN"]
                before = len(records)
                await adapter.poll()
                assert len(records) == before
                os.environ["LINEAR_AGENT_TOKEN"] = "restored"
            if case == "swapped-start":
                os.environ["LINEAR_AGENT_TOKEN"] = "swapped"
                prompts.append(prompt("answer"))
                await adapter.poll()
                await asyncio.sleep(0.05)
                assert not delivered, "Unverified actor dispatched a turn"
                await adapter.disconnect()
                return
            prompts.append(prompt("answer"))
            await adapter.poll()
            await adapter.poll()
            async with asyncio.timeout(3):
                while not delivered:
                    await asyncio.sleep(0.01)
            assert len(delivered) == 1
            event = delivered[0]
            if case != "gateway":
                assert (
                    event.text == "PRIVATE_ANSWER" and not event.allow_gateway_control
                )
            source = dict(
                platform="linearsessions",
                chat_id="chat",
                user_id="operator",
                message_id="answer",
            )
            for field in source:
                assert not tool("confirm", **{**source, field: "unbound"})
            if case == "timeout":
                await adapter.disconnect()
                before = len(records)
                restarted = make()
                import time

                with patch("time.time", return_value=time.time() + 3600):
                    await restarted.poll()
                await restarted.poll()
                assert not tool("confirm", **source)
                assert len(records) == before
                await restarted.disconnect()
                return
            if blocked:
                if case == "active-extra":
                    prompts.insert(0, prompt("clarification"))
                elif case == "active-edit":
                    prompts[0]["content"]["body"] = "PRIVATE_EDIT"
                elif case == "active-missing":
                    prompts.clear()
                elif case == "active-rotation":
                    os.environ["LINEAR_AGENT_TOKEN"] = "swapped"
                elif case == "active-key-loss":
                    del os.environ["LINEAR_AGENT_TOKEN"]
                elif case == "active-incomplete":
                    os.environ["LINEAR_AGENT_TOKEN"] = "unavailable"
                    try:
                        await adapter.poll()
                    except Exception as error:
                        assert type(error).__name__ == "ProtocolError"
                    else:
                        raise AssertionError("Expected incomplete verification")
                    os.environ["LINEAR_AGENT_TOKEN"] = "synthetic"
                elif case == "active-timeout":
                    import time

                    with patch("time.time", return_value=time.time() + 3600):
                        await adapter.poll()
                if case != "active-stop":
                    await adapter.poll()
                    await asyncio.wait_for(cancelled.wait(), timeout=3)
                prompts.insert(0, prompt("stop", True))
                await adapter.poll()
                await asyncio.wait_for(cancelled.wait(), timeout=3)
                assert not tool("confirm", **source)
                assert "Sample verified." not in json.dumps(records)
                await adapter.disconnect()
                return
            if case != "gateway":
                assert tool("confirm", **source)
            if case == "valid-rotation":
                os.environ["LINEAR_AGENT_TOKEN"] = "rotated"
                before = len(records)
                await adapter.poll()
                assert "viewer" in records[before]["query"]
            if case == "swapped-finish":
                os.environ["LINEAR_AGENT_TOKEN"] = "swapped"
                before = len(records)
                await adapter.poll()
                assert not any("mutation" in r["query"] for r in records[before:]), (
                    "Unverified actor wrote to Linear"
                )
                await adapter.disconnect()
                return
            if case == "drift":
                config["plugins"]["entries"]["linear"]["settings"]["outcome"] = (
                    "Different outcome"
                )
                (home / "config.yaml").write_text(json.dumps(config))
                before = len(records)
                await adapter.poll()
                await adapter.disconnect()
                await make().poll()
                assert len(records) == before
                return
            if case == "edited":
                prompts[0]["content"]["body"] = "PRIVATE_EDIT"
            if case == "extra":
                prompts.insert(0, prompt("clarification"))
            if case == "stop":
                prompts.insert(0, prompt("stop", True))
            await adapter.poll()
            await adapter.poll()
            await adapter.disconnect()
            outgoing = json.dumps(records)
            assert "PRIVATE_" not in outgoing
            assert outgoing.count("Which sample?") == 1
            assert outgoing.count("Sample verified.") == (
                0 if case in {"stop", "extra", "late-stop", "edited"} else 1
            )
            assert outgoing.count("agentSessionCreateOnIssue") == 1


if __name__ == "__main__":
    import sys
    import subprocess

    cases = (
        "expired-request",
        "incomplete",
        "timeout",
        "drift",
        "active-stop",
        "active-extra",
        "active-edit",
        "active-missing",
        "active-timeout",
        "active-rotation",
        "active-key-loss",
        "active-incomplete",
        "waiting-recovery",
        "waiting-restore",
        "swapped-start",
        "swapped-finish",
        "valid-rotation",
        "normal",
        "wrong-app",
        "wrong-issue",
        "stop",
        "interrupted",
        "extra",
        "gateway",
        "start-loop",
        "late-stop",
        "edited",
        "wrong-workspace",
        "wrong-operator",
    )
    if not __debug__:
        raise SystemExit("Run without optimization so assertions execute")
    if len(sys.argv) == 1:
        for case in cases:
            subprocess.run([sys.executable, __file__, case], check=True, timeout=40)
            print(f"{case} passed", flush=True)
    elif sys.argv[1] in cases and len(sys.argv) in (2, 3):
        archive = Path(sys.argv[2]) if len(sys.argv) == 3 else None
        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(run(Path(directory), sys.argv[1], archive=archive))
            from gateway.status import flush_runtime_status

            assert flush_runtime_status()
    else:
        raise SystemExit("Unknown installed test case")
