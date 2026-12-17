"""Run inside an isolated Hermes image with a disposable home."""

import asyncio
import json
import os
import shutil
import tarfile
import tempfile
import subprocess
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast
from unittest.mock import patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

if TYPE_CHECKING:
    from linear.adapter import Sessions
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner


class InitializeAuthority(Protocol):
    """The pinned gateway exposes this async entry point without annotations."""

    async def __call__(
        self, runner: "GatewayRunner", *, profile_id: str, instance_id: str
    ) -> object: ...


ROOT = Path(__file__).resolve().parents[1]


async def run(home: Path, case: str, *, archive: Path | None = None) -> None:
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
    config: dict[str, Any] = {
        "plugins": {
            "enabled": ["linear"],
            "entries": {
                "linear": {
                    "settings": {
                        "workspace": "workspace",
                        "issue": "issue",
                        "app": "app",
                        "operator": "operator",
                        "recovery_target": "slack:C01234567",
                        "plan": "Verify handoff",
                        "question": "Which sample?",
                        "outcome": "Sample verified.",
                    }
                }
            },
        }
    }
    if case.startswith("issue-"):
        config["plugins"]["entries"]["linear"]["settings"] = {
            "workspace": "workspace",
            "app": "app",
            "operator": "operator",
            "verification_tools": ["read_fixture"],
            "origins": {"slack": ["owner"]},
        }
    if case == "issue-no-grants":
        del config["plugins"]["entries"]["linear"]["settings"]["origins"]
    (home / "config.yaml").write_text(json.dumps(config))
    from hermes_cli.plugins import discover_plugins
    from tools.registry import registry
    from gateway.session_context import set_session_vars, clear_session_vars
    from gateway.platform_registry import platform_registry
    from gateway.config import PlatformConfig

    discover_plugins()

    def accepted(result: object) -> bool:
        assert isinstance(result, str)
        value = json.loads(result)["accepted"]
        assert isinstance(value, bool)
        return value

    def tool(
        name: str,
        *,
        platform: str,
        chat_id: str = "",
        user_id: str = "",
        message_id: str = "",
    ) -> bool:
        tokens = set_session_vars(
            platform=platform, chat_id=chat_id, user_id=user_id, message_id=message_id
        )
        try:
            result = registry.dispatch("linear_session_" + name, {})
            return accepted(result)
        finally:
            clear_session_vars(tokens)

    records: list[dict[str, Any]] = []
    prompts: list[dict[str, Any]] = []
    archived = False

    async def service(request: web.Request) -> web.Response:
        body = await request.json()
        records.append(body)
        query = body["query"]
        owner: dict[str, Any] = {
            "id": "app",
            "organization": {"id": "workspace"},
            "app": True,
            "active": True,
        }
        if case in ("wrong-app", "issue-denied"):
            owner["id"] = "other"
        if case == "wrong-workspace":
            owner["organization"]["id"] = "other"
        data: dict[str, object]
        if "query CheckActivity" in query:
            receipt = next(
                row["variables"]["input"]
                for row in reversed(records)
                if "agentActivityCreate" in row["query"]
            )
            data = {
                "agentActivity": {
                    "id": receipt["id"],
                    "ephemeral": False,
                    "archivedAt": None,
                    "signal": None,
                    "user": {"id": "app"},
                    "agentSession": {
                        "id": "chat",
                        "issue": {"id": "issue"},
                        "appUser": owner,
                    },
                    "content": {
                        "__typename": "AgentActivityResponseContent",
                        "body": "other result"
                        if case == "issue-false-match"
                        else receipt["content"]["body"],
                    },
                }
            }
        elif "query CheckPlan" in query:
            latest = next(
                row["variables"]["input"]
                for row in reversed(records)
                if "agentSessionUpdate" in row["query"]
            )
            data = {
                "agentSession": {
                    "id": "chat",
                    "issue": {"id": "issue"},
                    "appUser": owner,
                    "plan": {"entries": latest["plan"]},
                    "summary": latest.get("summary"),
                    "archivedAt": None,
                    "dismissedAt": None,
                }
            }
        elif "viewer" in query:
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
            if case == "issue-lost-start":
                return web.Response(status=503)
            if case.startswith("limited-create"):
                return web.Response(status=429, headers={"Retry-After": "3600"})
            if case in {
                "notice-unreadable",
                "notice-health",
                "interrupted",
                "notice-retry",
                "notice-partial",
                "notice-error",
                "notice-exit",
                "notice-timeout",
                "notice-profile",
                "notice-offline",
            }:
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
            if case.startswith("limited-plan"):
                return web.Response(status=429, headers={"Retry-After": "999999"})
            status = body["variables"]["input"]["plan"][0]["status"]
            if case == "issue-lost-checklist" and all(
                step["status"] == "completed"
                for step in body["variables"]["input"]["plan"]
            ):
                return web.Response(status=503)
            if case in ("issue-stop", "issue-reply") and all(
                step["status"] == "completed"
                for step in body["variables"]["input"]["plan"]
            ):
                prompts.insert(0, prompt("new", case == "issue-stop"))
            if (case == "lost-plan" and status == "inProgress") or (
                case.startswith("lost-completion") and status == "completed"
            ):
                return web.json_response({"errors": [{"message": "plan interrupted"}]})
            if (
                case == "late-stop"
                and body["variables"]["input"]["plan"][0]["status"] == "completed"
            ):
                prompts.insert(0, prompt("stop", True))
            data = {"agentSessionUpdate": {"success": True}}
        elif "agentActivityCreate" in query:
            if (
                case in ("issue-lost-result", "issue-read-receipt", "issue-false-match")
                and body["variables"]["input"]["content"]["type"] == "response"
            ):
                return web.Response(status=503)
            if case == "lost-question" and "Which sample?" in json.dumps(body):
                return web.json_response(
                    {"errors": [{"message": "lost question response"}]}
                )
            if (
                case.startswith("lost-result") or case == "lost-completion-chain"
            ) and "Sample verified." in json.dumps(body):
                if case == "lost-result-backoff":
                    return web.Response(status=429, headers={"Retry-After": "300"})
                return web.json_response({"errors": [{"message": "unknown outcome"}]})
            if case == "settle-contention" and "Sample verified." in json.dumps(body):
                import fcntl

                fcntl.flock(activity_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                failed.append("busy")
            data = {"agentActivityCreate": {"success": True}}
        elif "query Readback" in query:
            if (
                case in {"lost-result-transient", "lost-result-throttled"}
                and sum("query Readback" in r["query"] for r in records) == 1
            ):
                if case == "lost-result-throttled":
                    return web.Response(status=429, headers={"Retry-After": "120"})
                return web.json_response({"errors": [{"message": "read unavailable"}]})
            if (
                case.startswith("lost-result-outage")
                and sum("query Readback" in r["query"] for r in records) <= 3
            ):
                return web.Response(status=503)
            if case == "lost-result-limited":
                return web.Response(status=429, headers={"Retry-After": "3600"})
            question = body["variables"]["kind"] == "elicitation"
            data = {
                "agentSession": {
                    "id": "chat",
                    "issue": {"id": "issue"},
                    "appUser": owner,
                    "dismissedAt": "2026-01-01T00:00:00Z"
                    if case == "lost-result-closed"
                    else None,
                    "archivedAt": "2026-01-01T00:00:00Z"
                    if case == "lost-result-archived"
                    else None,
                    "activities": {
                        "nodes": [
                            {
                                "archivedAt": None,
                                "ephemeral": False,
                                "signal": "continue"
                                if case == "lost-result-signal"
                                else None,
                                "user": {
                                    "id": "other"
                                    if case
                                    in {"lost-result-foreign", "lost-result-archived"}
                                    else "app"
                                },
                                "content": {
                                    "__typename": "AgentActivityElicitationContent"
                                    if question
                                    else "AgentActivityResponseContent",
                                    "body": "Which sample?"
                                    if question
                                    else "Sample verified.",
                                },
                            }
                        ]
                    },
                }
            }
            reads = sum("query Readback" in r["query"] for r in records)
            if case == "lost-completion-chain" and reads < 3:
                return web.json_response({"errors": [{"message": "read unavailable"}]})
            if case == "lost-plan" or (
                case.startswith("lost-completion") and reads <= 3
            ):
                session = data["agentSession"]
                assert isinstance(session, dict)
                session["activities"] = {"nodes": []}
                session["plan"] = {
                    "entries": [
                        {
                            "content": "Verify handoff",
                            "status": "inProgress"
                            if question or case == "lost-completion-stale"
                            else "completed",
                        }
                    ]
                }
                if case == "lost-completion-stop":
                    prompts.insert(0, prompt("stop", True))
        else:
            if (
                case == "issue-read-outage"
                and sum(r["query"] == query for r in records) == 1
            ):
                return web.Response(status=503)
            if case == "gateway-storage-refusal" and len(prompts) > 1:
                return web.Response(status=403, headers={"Retry-After": "180"})
            if case == "limited-access":
                return web.Response(status=403, headers={"Retry-After": "3600"})
            if case == "access-denied":
                return web.Response(status=401, headers={"Retry-After": "3600"})
            if (
                case == "access-renewed"
                and request.headers.get("Authorization") == "Bearer synthetic"
            ):
                return web.Response(status=401)
            if (
                case == "access-transient"
                and sum("query Read(" in r["query"] for r in records) == 1
            ):
                return web.Response(status=503)
            data = {
                "agentSession": {
                    "id": "chat",
                    "appUser": owner,
                    "issue": {"id": "issue"},
                    "dismissedAt": "2026-01-01T00:00:00Z"
                    if case == "access-dismissed"
                    else False
                    if case == "access-malformed"
                    else None,
                    "archivedAt": None,
                    "activities": {
                        "nodes": prompts,
                        "pageInfo": {"hasNextPage": False},
                    },
                }
            }
        return web.json_response({"data": data})

    def prompt(key: str, stop: bool = False) -> dict[str, Any]:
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

        def post(client: aiohttp.ClientSession, url: str, **kwargs: Any) -> Any:
            assert url == "https://api.linear.app/graphql"
            return original(client, server.make_url("/graphql"), **kwargs)

        with patch.object(aiohttp.ClientSession, "post", post), ExitStack() as patches:
            notices: list[str] = []
            real_run = subprocess.run

            def send(
                command: list[str], **kwargs: Any
            ) -> subprocess.CompletedProcess[str]:
                if command[:2] != ["hermes", "send"]:
                    return real_run(command, **kwargs)
                assert command == [
                    "hermes",
                    "send",
                    "--json",
                    "--to",
                    "slack:C01234567",
                ]
                assert case != "notice-profile", "Routed profile reached the launch CLI"
                child = kwargs.get("env", os.environ)
                assert "LINEAR_AGENT_TOKEN" not in child
                assert child["HERMES_HOME"] == str(home)
                notices.append(kwargs["input"])
                if case == "notice-health" and len(notices) == 2:
                    raise subprocess.TimeoutExpired(
                        command, 30, output="PRIVATE_TIMEOUT"
                    )
                if case == "notice-health" and len(notices) == 1:
                    return subprocess.CompletedProcess(
                        command, 0, '{"success":true,"skipped":true}', ""
                    )
                if case == "notice-timeout" and len(notices) == 1:
                    raise subprocess.TimeoutExpired(command, 30)
                if len(notices) == 1:
                    if case == "notice-partial":
                        return subprocess.CompletedProcess(
                            command, 0, '{"success":true,"partial_success":true}', ""
                        )
                    if case == "notice-error":
                        return subprocess.CompletedProcess(
                            command, 0, '{"success":true,"error":"PRIVATE_ERROR"}', ""
                        )
                    if case == "notice-exit":
                        return subprocess.CompletedProcess(
                            command, 1, '{"success":true}', ""
                        )
                skipped = (
                    case == "notice-retry" or case.startswith("lost-result-outage")
                ) and len(notices) == 1
                return subprocess.CompletedProcess(
                    command, 0, json.dumps({"success": True, "skipped": skipped}), ""
                )

            patches.enter_context(patch.object(subprocess, "run", send))

            def make() -> "Sessions":
                adapter = platform_registry.create_adapter(
                    "linearsessions",
                    PlatformConfig(enabled=True, typing_indicator=False),
                )
                assert adapter is not None
                adapter.set_message_handler(handler)
                # The gateway imports the installed plugin under its own namespace.
                return cast("Sessions", adapter)

            delivered: list[MessageEvent | dict[str, object]] = []
            cancelled = asyncio.Event()
            ticks: list[int] = []

            blocked = case.startswith("active-")

            async def handler(event: "MessageEvent") -> str:
                delivered.append(event)
                if blocked:
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        cancelled.set()
                        raise
                return "PRIVATE_MODEL_OUTPUT"

            if case.startswith("issue-"):
                from issue_work import exercise

                await exercise(
                    case,
                    home,
                    str(server.make_url("/graphql")),
                    records,
                    prompts,
                    prompt,
                )
                return
            adapter = make()
            assert not tool("start", platform="slack"), "unexpected non-scheduled start"
            from cron.scheduler import _CronRunScope

            def schedule() -> bool:
                scope = _CronRunScope({}, "lab", "finding")
                scope.enter()
                try:
                    return accepted(registry.dispatch("linear_session_start", {}))
                finally:
                    scope.exit()

            assert await asyncio.to_thread(schedule)
            if case in {"lost-question", "lost-plan"}:
                try:
                    await adapter.poll()
                except Exception as error:
                    assert type(error).__name__ == "ProtocolError"
                else:
                    raise AssertionError("Expected an ambiguous question")
                await adapter.disconnect()
                adapter = make()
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
            if case.startswith("limited-"):
                import time

                base = time.time()
                limit = {
                    "limited-create": 60,
                    "limited-create-storage": 60,
                    "limited-plan": 60,
                    "limited-plan-storage": 60,
                    "limited-access": 155,
                }[case]
                real_sleep = asyncio.sleep
                elapsed = 0.0

                faults = []
                if case.endswith("-storage"):
                    persist = adapter.store.set

                    def outage_after_create(name: str, value: object) -> None:
                        operation = (
                            "agentSessionUpdate"
                            if case == "limited-plan-storage"
                            else "agentSessionCreateOnIssue"
                        )
                        if elapsed <= 30 and any(
                            operation in row["query"] for row in records
                        ):
                            faults.append(name)
                            raise OSError("PRIVATE_DISK")
                        persist(name, value)

                    patches.enter_context(
                        patch.object(
                            adapter.store, "set", side_effect=outage_after_create
                        )
                    )

                async def advance_clock(delay: float) -> None:
                    nonlocal elapsed
                    if asyncio.current_task() is adapter.listener:
                        elapsed += delay
                        assert elapsed <= limit, "Linear blocked the independent notice"
                        await real_sleep(0)
                    else:
                        await real_sleep(delay)

                with (
                    patch("time.time", side_effect=lambda: base + elapsed),
                    patch("asyncio.sleep", advance_clock),
                ):
                    assert await adapter.connect()
                    assert adapter.listener is not None
                    await asyncio.wait_for(adapter.listener, timeout=5)
                await adapter.disconnect()
                assert len(notices) == 1 and not adapter.has_fatal_error
                if case.endswith("-storage"):
                    assert faults
                    await make().poll()
                    assert len(notices) == 1
                assert (
                    len(records)
                    == {
                        "limited-create": 2,
                        "limited-create-storage": 2,
                        "limited-plan": 3,
                        "limited-plan-storage": 3,
                        "limited-access": 5,
                    }[case]
                ), "Retried Linear while throttled"
                assert (
                    sum("agentSessionCreateOnIssue" in r["query"] for r in records) == 1
                )
                return
            if case == "start-loop":
                assert await adapter.connect()
                async with asyncio.timeout(5):
                    while not any("agentActivityCreate" in r["query"] for r in records):
                        await asyncio.sleep(0.01)
                await adapter.disconnect()
                return
            if case in {
                "notice-unreadable",
                "notice-health",
                "interrupted",
                "notice-retry",
                "notice-partial",
                "notice-error",
                "notice-exit",
                "notice-timeout",
                "notice-profile",
                "notice-offline",
            }:
                try:
                    await adapter.poll()
                except Exception as error:
                    assert type(error).__name__ == "ProtocolError"
                await adapter.disconnect()
                restarted = make()
                if case == "notice-unreadable":
                    del os.environ["LINEAR_AGENT_TOKEN"]
                    from gateway.status import flush_runtime_status, read_runtime_status

                    state = restarted.store.path
                    previous = state.read_bytes()
                    state.write_text("PRIVATE_DAMAGED")
                    assert await restarted.connect()
                    assert restarted.send_path_degraded
                    assert flush_runtime_status()
                    row = (read_runtime_status() or {})["platforms"]["linearsessions"]
                    assert row.get("needs_attention") and "PRIVATE" not in json.dumps(
                        row
                    )
                    state.write_bytes(previous)
                    assert restarted.listener
                    await asyncio.wait_for(restarted.listener, timeout=5)
                    assert len(notices) == 1 and not restarted.send_path_degraded
                    await restarted.disconnect()
                    assert flush_runtime_status()
                    return
                if case == "notice-health":
                    from gateway.status import flush_runtime_status, read_runtime_status
                    import time

                    base = time.time()

                    def status() -> dict[str, Any]:
                        assert flush_runtime_status()
                        snapshot = read_runtime_status()
                        assert snapshot
                        return cast(
                            dict[str, Any], snapshot["platforms"]["linearsessions"]
                        )

                    del os.environ["LINEAR_AGENT_TOKEN"]
                    for step, offset in enumerate((0, 310, 620)):
                        fresh = make()
                        with patch("time.time", return_value=base + offset):
                            assert await fresh.connect()
                            assert status()["state"] == "retrying", (
                                "Restart hid a pending notice"
                            )
                            async with asyncio.timeout(4):
                                while len(notices) <= step:
                                    await asyncio.sleep(0.01)
                                while not (
                                    fresh.send_path_degraded
                                    if step < 2
                                    else fresh.store.get("notice_sent")
                                ):
                                    assert fresh.listener and not fresh.listener.done()
                                    await asyncio.sleep(0.01)
                            row = status()
                            if step < 2:
                                assert (
                                    row["state"] == "retrying"
                                    and row["needs_attention"]
                                )
                                assert "notice" in row[
                                    "error_code"
                                ] and "PRIVATE" not in json.dumps(row)
                            else:
                                assert row["state"] == "connected" and not row.get(
                                    "needs_attention"
                                )
                                assert not fresh.send_path_degraded
                            await fresh.disconnect()
                    assert (
                        len(notices) == 3
                        and sum(
                            "agentSessionCreateOnIssue" in r["query"] for r in records
                        )
                        == 1
                    )
                    return
                if case == "notice-profile":
                    from hermes_constants import set_hermes_home_override

                    set_hermes_home_override(str(home / "secondary"))
                    from gateway.config import GatewayConfig

                    gateway = GatewayConfig(
                        platforms={restarted.platform: PlatformConfig(enabled=True)}
                    )
                    assert restarted.platform not in gateway.get_connected_platforms()
                    assert not await restarted.connect()
                    assert not notices
                    return
                if case == "notice-offline":
                    del os.environ["LINEAR_AGENT_TOKEN"]
                    from gateway.config import GatewayConfig

                    gateway = GatewayConfig(
                        platforms={restarted.platform: PlatformConfig(enabled=True)}
                    )
                    assert restarted.platform in gateway.get_connected_platforms()
                    assert await restarted.connect()
                    async with asyncio.timeout(5):
                        while not notices:
                            await asyncio.sleep(0.01)
                    await restarted.disconnect()
                    assert len(notices) == 1
                    return
                await restarted.poll()
                if case in {
                    "notice-retry",
                    "notice-timeout",
                    "notice-partial",
                    "notice-error",
                    "notice-exit",
                }:
                    assert len(notices) == 1, (
                        "An ambiguous session creation was invisible"
                    )
                    assert "issue" in notices[0] and "PRIVATE" not in notices[0]
                    await restarted.poll()
                    assert len(notices) == 1
                    import time

                    with patch("time.time", return_value=time.time() + 3600):
                        await make().poll()
                        await make().poll()
                    assert len(notices) == 2 and notices[0] == notices[1]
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
            if case == "gateway" or case.startswith("gateway-"):
                from gateway.run import GatewayRunner
                from gateway.config import GatewayConfig
                from gateway.session_authority import initialize_session_authority
                from gateway.session_results import execution_result

                runner = GatewayRunner(GatewayConfig())
                patches.enter_context(patch.object(adapter, "gateway_runner", runner))
                runner.adapters = {adapter.platform: adapter}
                initialize: InitializeAuthority = initialize_session_authority
                await initialize(runner, profile_id=str(home), instance_id="test")
                runner._wire_adapter_handlers(adapter)
                runner._gateway_loop = asyncio.get_running_loop()
                runner._running = True

                async def turn(**kwargs: object) -> dict[str, object]:
                    result = await asyncio.to_thread(
                        registry.dispatch, "linear_session_confirm", {}
                    )
                    assert accepted(result)
                    delivered.append(kwargs)
                    captured = execution_result.get()
                    if captured is not None:
                        captured["result"] = {
                            "final_response": "PRIVATE_MODEL_OUTPUT",
                            "messages": [],
                        }
                    return {"final_response": "PRIVATE_MODEL_OUTPUT", "messages": []}

                if case.startswith("gateway-"):
                    from gateway.run_turn_runner import TurnRunner
                    from gateway.turn_context import TurnContext

                    class Worker:
                        interrupted = False

                        def interrupt(self, *args: object, **kwargs: object) -> None:
                            self.interrupted = True

                        def clear_interrupt(self) -> None:
                            self.interrupted = False

                    async def active_turn(
                        event: MessageEvent,
                        source: Any,
                        quick_key: str,
                        run_generation: int,
                    ) -> None:
                        ctx = TurnContext(
                            session_id=runner.session_store.peek_session_id(quick_key),
                            session_key=quick_key,
                            source=source,
                        )
                        # Follow the pinned Hermes messaging Stop fixture. Only the worker is fake.
                        claim: object = TurnRunner(runner, ctx)._approval_owner
                        assert isinstance(claim, tuple)
                        owner, sid, generation = claim
                        worker = Worker()
                        owner.adopt_agent(sid, generation, worker)
                        delivered.append(event)
                        while not worker.interrupted:
                            ticks.append(1)
                            await asyncio.sleep(0.01)
                        cancelled.set()
                        captured = execution_result.get()
                        if captured is not None:
                            captured["result"] = {
                                "final_response": "",
                                "messages": [],
                                "interrupted": True,
                            }

                    patches.enter_context(
                        patch.object(runner, "_handle_message_with_agent", active_turn)
                    )
                else:
                    patches.enter_context(patch.object(runner, "_run_agent", turn))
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
            if case in {"access-storage", "access-clear-storage"}:
                del os.environ["LINEAR_AGENT_TOKEN"]
                if case == "access-clear-storage":
                    await adapter.poll()
                    os.environ["LINEAR_AGENT_TOKEN"] = "synthetic"
                with patch.object(
                    adapter.store, "set", side_effect=OSError("PRIVATE_DISK")
                ) as failed_write:
                    await adapter.poll()
                    assert failed_write.called
                await adapter.poll()
                await adapter.disconnect()
                await make().poll()
                assert not delivered and len(notices) == 1 and "storage" in notices[0]
                return
            if case.startswith("access-"):
                import time

                base = time.time()
                if case == "access-missing":
                    del os.environ["LINEAR_AGENT_TOKEN"]
                for offset in (0, 70, 140):
                    if offset and case == "access-renewed":
                        os.environ["LINEAR_AGENT_TOKEN"] = "restored"
                    with patch("time.time", return_value=base + offset):
                        try:
                            await adapter.poll()
                        except Exception as error:
                            assert type(error).__name__ in {
                                "ProtocolError",
                                "AccessDenied",
                                "SessionClosed",
                            }
                    if offset == 0:
                        assert not notices
                    await adapter.disconnect()
                    adapter = make()
                assert not delivered
                if case in {"access-denied", "access-missing"}:
                    assert len(notices) == 1 and "access" in notices[0]
                    if case == "access-denied":
                        assert sum("query Read(" in r["query"] for r in records) == 1
                    await adapter.poll()
                    assert len(notices) == 1
                    return
                if case == "access-malformed":
                    assert (
                        adapter.store.get("run")["phase"] == "waiting" and not delivered
                    )
                    return
                if case == "access-dismissed":
                    assert adapter.store.get("run")["phase"] == "stopped"
                    assert not notices
                    return
                assert not notices
                prompts.append(prompt("answer"))
                await adapter.poll()
                async with asyncio.timeout(3):
                    while not delivered:
                        await asyncio.sleep(0.01)
                assert len(delivered) == 1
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
            if case.startswith("gateway-"):
                import time

                if case == "gateway-denied":
                    os.environ["LINEARSESSIONS_ALLOWED_USERS"] = "unrelated"
                if case in {"gateway-stop", "gateway-denied"} or case.startswith(
                    "gateway-storage"
                ):
                    prompts.insert(0, prompt("stop", True))
                if case == "gateway-edit":
                    prompts[0]["content"]["body"] = "PRIVATE_EDIT"
                if case == "gateway-shutdown-corrupt":
                    path = adapter.store.path
                    saved = path.read_bytes()
                    path.write_text("PRIVATE_BROKEN_SHUTDOWN")
                    try:
                        await adapter.disconnect()
                    finally:
                        path.write_bytes(saved)
                    assert not tool(
                        "confirm",
                        platform="linearsessions",
                        chat_id="chat",
                        user_id="operator",
                        message_id="answer",
                    )
                    await make().poll()
                    assert adapter.store.get("run")["phase"] == "needs_review"
                    assert len(notices) == 1 and "storage" in notices[0]
                elif case == "gateway-fleeting":
                    path = adapter.store.path
                    saved = path.read_bytes()
                    real_get = adapter.store.get
                    injected = False

                    def briefly_broken(key: str) -> Any:
                        nonlocal injected
                        if asyncio.current_task() is adapter.listener and not injected:
                            injected = True
                            path.write_text("PRIVATE_CORRUPTION")
                            try:
                                return real_get(key)
                            finally:
                                path.write_bytes(saved)
                        return real_get(key)

                    sleep = asyncio.sleep

                    async def tick(delay: float) -> None:
                        await sleep(
                            0 if asyncio.current_task() is adapter.listener else delay
                        )

                    with (
                        patch.object(adapter.store, "get", side_effect=briefly_broken),
                        patch("asyncio.sleep", tick),
                    ):
                        assert await adapter.connect()
                        assert adapter.listener
                        await asyncio.wait_for(adapter.listener, timeout=5)
                    assert injected and not adapter.has_fatal_error
                    assert adapter.store.get("run")["phase"] == "needs_review"
                    assert not tool(
                        "confirm",
                        platform="linearsessions",
                        chat_id="chat",
                        user_id="operator",
                        message_id="answer",
                    )
                    await make().poll()
                elif case == "gateway-unreadable":
                    path = adapter.store.path
                    intact = path.read_bytes()
                    slept = asyncio.sleep
                    restored = False

                    async def restore(delay: float) -> None:
                        nonlocal restored
                        if asyncio.current_task() is adapter.listener:
                            if not restored:
                                assert cancelled.is_set() or notices
                                assert adapter.send_path_degraded
                                path.write_bytes(intact)
                                restored = True
                            await slept(0)
                        else:
                            await slept(delay)

                    path.write_text("PRIVATE_BROKEN_STATE")
                    try:
                        with patch("asyncio.sleep", restore):
                            assert await adapter.connect()
                            assert adapter.listener
                            await asyncio.wait_for(adapter.listener, timeout=5)
                            assert restored and not adapter.has_fatal_error
                    finally:
                        if not restored:
                            path.write_bytes(intact)
                    assert adapter.store.get("run")["phase"] == "needs_review"
                    assert not adapter.send_path_degraded
                    await make().poll()
                elif case.startswith("gateway-storage"):
                    save = adapter.store.set

                    def fail_save(name: str, value: object) -> None:
                        if case == "gateway-storage-read":
                            raise RuntimeError("PRIVATE_BAD_JSON")
                        if case == "gateway-storage-final" and not (
                            name == "run"
                            and isinstance(value, dict)
                            and value.get("phase") == "stopped"
                        ):
                            save(name, value)
                            return
                        raise OSError("PRIVATE_DISK")

                    with patch.object(adapter.store, "set", side_effect=fail_save):
                        await adapter.poll()
                        assert len(notices) == 1 and "storage" in notices[0]
                        await adapter.poll()
                        assert len(notices) == 1
                    assert not tool(
                        "confirm",
                        platform="linearsessions",
                        chat_id="chat",
                        user_id="operator",
                        message_id="answer",
                    )
                    await adapter.poll()
                    assert adapter.store.get("run")["phase"] == (
                        "refused"
                        if case == "gateway-storage-refusal"
                        else "needs_review"
                    )
                    await make().poll()
                else:
                    with patch(
                        "time.time",
                        return_value=time.time()
                        + (3600 if case == "gateway-expiry" else 0),
                    ):
                        await adapter.poll()
                if case == "gateway-denied":
                    assert len(notices) == 1 and "may still be running" in notices[0]
                    return
                before = len(ticks)
                await asyncio.sleep(0.5)
                assert before > 0 and cancelled.is_set() and len(ticks) == before
                assert len(delivered) == 1
                assert len(notices) == (0 if case == "gateway-stop" else 1)
                assert all(
                    "paused" not in notice and "PRIVATE" not in notice
                    for notice in notices
                )
                assert "Sample verified." not in json.dumps(records)
                await adapter.disconnect()
                return
            event = delivered[0]
            if case != "gateway":
                assert not isinstance(event, dict)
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
            if (
                case == "broken-state"
                or case.startswith("active-broken-")
                or case == "lost-run"
            ):
                # Simulate a partial record after an interrupted state update.
                saved = adapter.store.get("run")
                field = case.split("-")[-1]
                if case == "lost-run":
                    adapter.store.set("run", None)
                    await adapter.disconnect()
                    before = len(records)
                    await make().poll()
                    assert len(records) == before, (
                        "Lost run replayed a consumed request"
                    )
                    return
                if field == "null":
                    adapter.store.set("run", None)
                else:
                    del saved["fingerprint" if field == "state" else field]
                    adapter.store.set("run", saved)
                assert not tool("confirm", **source), (
                    "Incomplete turn accepted confirmation"
                )
                if case == "active-broken-state":
                    await adapter.poll()
                    assert not cancelled.is_set() and len(delivered) == 1
                    prompts.insert(0, prompt("stop", True))
                    await adapter.poll()
                    await asyncio.wait_for(cancelled.wait(), timeout=3)
                elif blocked:
                    before = len(records)
                    await adapter.poll()
                    await asyncio.wait_for(cancelled.wait(), timeout=3)
                    assert len(records) == before
                    assert len(notices) == 1 and "PRIVATE" not in notices[0]
                    await make().poll()
                    assert len(notices) == 1
                await adapter.disconnect()
                return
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
                if case == "active-disconnect":
                    await adapter.disconnect()
                    await asyncio.wait_for(cancelled.wait(), timeout=3)
                    assert not tool("confirm", **source)
                    await make().poll()
                    assert len(delivered) == 1
                    return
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
                if case == "active-stop":
                    assert not notices
                elif case == "active-edit":
                    assert len(notices) == 1 and "PRIVATE" not in notices[0]
                await adapter.disconnect()
                return
            if case != "gateway":
                assert tool("confirm", **source)
            if case.startswith(("recover-missing", "recover-settled")):
                saved = adapter.store.get("run")
                if case.startswith("recover-settled"):
                    await adapter.poll()
                    assert json.dumps(records).count("Sample verified.") == 1
                await adapter.disconnect()
                if case.startswith("recover-missing"):
                    ledger = adapter.store.data_dir / "receipts.sqlite3"
                    ledger.rename(ledger.with_suffix(".missing"))
                if not case.endswith("-intact"):
                    del saved["fingerprint"]
                adapter.store.set("run", saved)
                before = len(records)
                fresh = make()
                await fresh.poll()
                await fresh.poll()
                await fresh.disconnect()
                assert len(delivered) == 1
                assert not any("mutation" in r["query"] for r in records[before:])
                return
            if case in {"recover-confirmed", "recover-edited", "recover-stop"}:
                await adapter.disconnect()
                saved = adapter.store.get("run")
                del saved["fingerprint"]
                adapter.store.set("run", saved)
                if case == "recover-edited":
                    prompts[0]["content"]["body"] = "PRIVATE_EDIT"
                if case == "recover-stop":
                    prompts.insert(0, prompt("stop", True))
                adapter = make()
            if case.startswith("settle-"):
                import sqlite3
                from contextlib import closing

                failed: list[str] = []
                save = adapter.store.set

                def fail_done(key: str, value: object) -> None:
                    if (
                        key == "run"
                        and isinstance(value, dict)
                        and value.get("phase") == "done"
                        and not failed
                    ):
                        failed.append(key)
                        raise OSError("PRIVATE_DISK")
                    save(key, value)

                ledger_file = adapter.store.data_dir / "receipts.sqlite3"
                if case == "settle-contention":
                    (activity_file,) = (
                        p
                        for p in ledger_file.parent.glob("*.lock")
                        if p.name != "session.lock" and len(p.stem) == 64
                    )
                    activity_lock = patches.enter_context(activity_file.open("ab"))
                elif case == "settle-ledger":
                    with closing(sqlite3.connect(ledger_file)) as db:
                        db.execute(
                            "CREATE TRIGGER outage BEFORE UPDATE ON receipts BEGIN SELECT RAISE(ABORT,'PRIVATE_DISK'); END"
                        )
                else:
                    patches.enter_context(
                        patch.object(adapter.store, "set", side_effect=fail_done)
                    )
                original_sleep = asyncio.sleep

                async def recover_disk(delay: float) -> None:
                    if asyncio.current_task() is adapter.listener:
                        if case == "settle-contention" and not activity_lock.closed:
                            assert (
                                failed
                                and adapter.store.get("run")["phase"] == "finishing"
                            )
                            activity_lock.close()
                        if case == "settle-ledger" and not failed:
                            with closing(sqlite3.connect(ledger_file)) as db:
                                db.execute("DROP TRIGGER outage")
                            failed.append("ledger")
                        await original_sleep(0)
                    else:
                        await original_sleep(delay)

                with patch("asyncio.sleep", recover_disk):
                    assert await adapter.connect()
                    assert adapter.listener
                    await asyncio.wait_for(adapter.listener, timeout=5)
                assert failed and not notices and not adapter.has_fatal_error
                assert (
                    adapter.store.get("run")["phase"] == "done"
                    and not adapter.send_path_degraded
                )
                with closing(sqlite3.connect(ledger_file)) as db:
                    assert db.execute("SELECT settled FROM receipts").fetchall() == [
                        (1,)
                    ]
                assert sum("query Readback" in r["query"] for r in records) == 1
                await adapter.disconnect()
                await make().poll()
                assert (
                    len(delivered) == 1
                    and json.dumps(records).count("Sample verified.") == 1
                )
                return
            if case.startswith("lost-result") or case.startswith("lost-completion"):
                try:
                    await adapter.poll()
                except Exception as error:
                    assert type(error).__name__ == "ProtocolError"
                else:
                    raise AssertionError("Expected an ambiguous response")
                if case == "lost-result-backoff":
                    import time

                    base = time.time()
                    await adapter.disconnect()
                    count = len(records)
                    for offset in (0, 70, 140, 310):
                        with patch("time.time", return_value=base + offset):
                            await make().poll()
                        if offset < 300:
                            assert len(records) == count and not notices
                    assert make().store.get("run")["phase"] == "done"
                    assert json.dumps(records).count("Sample verified.") == 1
                    return
                if case.startswith("lost-result-outage"):
                    import time

                    base = time.time()
                    monotonic = time.monotonic
                    faults = []
                    if case.endswith("storage"):
                        persist = adapter.store.set

                        def unavailable_timer(key: str, value: object) -> None:
                            if key == "notice_after" and not faults:
                                faults.append(key)
                                raise OSError("PRIVATE_DISK")
                            persist(key, value)

                        patches.enter_context(
                            patch.object(
                                adapter.store, "set", side_effect=unavailable_timer
                            )
                        )
                    for offset in (0, 70, 140, 210, 450):
                        if case.endswith("restart"):
                            await adapter.disconnect()
                            adapter = make()
                        with (
                            patch("time.time", return_value=base + offset),
                            patch(
                                "time.monotonic",
                                side_effect=lambda offset=offset: monotonic() + offset,
                            ),
                        ):
                            await adapter.poll()
                        if case.endswith("storage") and offset >= 140:
                            assert faults
                        assert len(notices) == int(offset >= 140)
                        if offset == 210:
                            assert (
                                sum("query Readback" in r["query"] for r in records)
                                == 3
                            )
                    assert adapter.store.get("run")["phase"] == "done"
                    assert json.dumps(records).count("Sample verified.") == 1
                    assert len(delivered) == 1
                    await adapter.disconnect()
                    return
                if case.startswith("lost-result-hold-"):
                    import time

                    # Exercise the live listener. Restore the disk on its first scheduled retry.
                    recovered = asyncio.Event()
                    real_sleep = asyncio.sleep
                    save_record = adapter.store.set

                    def save_when_recovered(name: str, value: object) -> None:
                        if not recovered.is_set():
                            raise OSError("PRIVATE_DISK")
                        save_record(name, value)

                    async def next_poll(seconds: float) -> None:
                        if asyncio.current_task() is adapter.listener and seconds >= 1:
                            recovered.set()
                            await real_sleep(0)
                        else:
                            await real_sleep(seconds)

                    now = time.time()
                    if case == "lost-result-hold-expired":
                        now += 3600
                    else:
                        config["plugins"]["entries"]["linear"]["settings"][
                            "outcome"
                        ] = "Changed outcome"
                        (home / "config.yaml").write_text(json.dumps(config))
                    with (
                        patch.object(
                            adapter.store, "set", side_effect=save_when_recovered
                        ),
                        patch("asyncio.sleep", next_poll),
                        patch("time.time", return_value=now),
                    ):
                        assert await adapter.connect()
                        assert adapter.listener is not None
                        await asyncio.wait_for(adapter.listener, timeout=4)
                    assert recovered.is_set(), (
                        "Listener exited while a hold was pending"
                    )
                    assert adapter.store.get("run")["phase"] == "needs_review"
                    assert len(notices) == 1 and "storage" in notices[0]
                    await adapter.disconnect()
                    await make().poll()
                    assert len(notices) == 1
                    assert json.dumps(records).count("Sample verified.") == 1
                    return
                await adapter.disconnect()
                fresh = make()
                await fresh.poll()
                await fresh.poll()
                if case in {
                    "lost-result-closed",
                    "lost-result-archived",
                    "lost-result-limited",
                }:
                    assert (
                        len(delivered) == 1
                        and json.dumps(records).count("Sample verified.") == 1
                    )
                    assert sum("query Readback" in r["query"] for r in records) == 1
                    if case == "lost-result-closed":
                        assert fresh.store.get("run")["phase"] == "done" and not notices
                    else:
                        assert len(notices) == 1
                    return
                if case == "lost-completion-chain":
                    import time

                    base = time.time()
                    for offset in (70, 140, 210):
                        with patch("time.time", return_value=base + offset):
                            await make().poll()
                    assert not notices, (
                        "New publication inherited exhausted recovery attempts"
                    )
                    assert fresh.store.get("run")["phase"] == "done"
                    assert json.dumps(records).count("Sample verified.") == 1
                    assert len(delivered) == 1
                    return
                if case == "lost-completion-stop":
                    assert not notices and fresh.store.get("run")["phase"] == "stopped"
                    assert "Sample verified." not in json.dumps(records)
                    return
                if case in {
                    "lost-completion-stale",
                    "lost-result-transient",
                    "lost-result-throttled",
                    "lost-result-foreign",
                    "lost-result-signal",
                }:
                    assert not notices, (
                        "Operator interrupted before recovery was exhausted"
                    )
                    assert sum("query Readback" in r["query"] for r in records) == 1
                    import time

                    base = time.time()
                    for delay in (70, 140):
                        with patch("time.time", return_value=base + delay):
                            await make().poll()
                        if case == "lost-result-throttled":
                            assert sum(
                                "query Readback" in r["query"] for r in records
                            ) == (1 if delay == 70 else 2)
                assert len(delivered) == 1
                if case == "lost-completion-stale":
                    assert "plan" in notices[0] and "completion" in notices[0]
                    assert len(notices) == 1 and "Sample verified." not in json.dumps(
                        records
                    )
                    return
                assert sum("Sample verified." in json.dumps(r) for r in records) == 1
                assert sum("agentSessionUpdate" in r["query"] for r in records) == 2
                if case in {"lost-result-foreign", "lost-result-signal"}:
                    assert len(notices) == 1
                else:
                    assert fresh.store.get("run")["phase"] == "done", (
                        "Provider evidence was ignored"
                    )
                    assert not notices
                await fresh.disconnect()
                return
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
            assert len(delivered) == 1, "Recovery repeated the original turn"
            outgoing = json.dumps(records)
            assert "PRIVATE_" not in outgoing
            assert outgoing.count("Which sample?") == 1
            if case == "lost-plan":
                assert outgoing.count("agentSessionUpdate") == 2
            assert outgoing.count("Sample verified.") == (
                0
                if case
                in {
                    "stop",
                    "extra",
                    "late-stop",
                    "edited",
                    "recover-edited",
                    "recover-stop",
                }
                else 1
            )
            assert outgoing.count("agentSessionCreateOnIssue") == 1
            if case in {
                "normal",
                "gateway",
                "stop",
                "recover-stop",
                "recover-confirmed",
                "lost-plan",
                "late-stop",
                "lost-question",
            }:
                assert not notices, "A resolved conversation alerted the operator"


if __name__ == "__main__":
    import sys

    cases = (
        "issue-work",
        "issue-direction",
        "issue-resume",
        "issue-origin-stop",
        "issue-origin-control",
        "issue-effect",
        "issue-gateway-restart",
        "issue-approval",
        "issue-recover",
        "issue-question",
        "issue-no-grants",
        "issue-read-outage",
        "issue-stop",
        "issue-reply",
        "issue-lost-start",
        "issue-lost-checklist",
        "issue-lost-result",
        "issue-read-receipt",
        "issue-false-match",
        "issue-denied",
        "expired-request",
        "broken-state",
        "active-broken-state",
        "active-broken-session",
        "active-broken-prompt",
        "active-broken-phase",
        "active-broken-null",
        "lost-run",
        "recover-confirmed",
        "recover-missing",
        "recover-settled",
        "recover-missing-intact",
        "recover-settled-intact",
        "recover-edited",
        "recover-stop",
        "incomplete",
        "timeout",
        "drift",
        "active-stop",
        "active-extra",
        "active-disconnect",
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
        "notice-unreadable",
        "notice-health",
        "notice-retry",
        "notice-partial",
        "notice-error",
        "notice-exit",
        "notice-timeout",
        "notice-profile",
        "notice-offline",
        "lost-result-signal",
        "lost-plan",
        "lost-completion",
        "lost-completion-chain",
        "lost-completion-stop",
        "lost-completion-stale",
        "lost-result",
        "access-denied",
        "access-missing",
        "access-malformed",
        "access-dismissed",
        "access-renewed",
        "access-transient",
        "limited-create",
        "limited-create-storage",
        "limited-plan",
        "limited-plan-storage",
        "limited-access",
        "lost-result-backoff",
        "access-storage",
        "access-clear-storage",
        "lost-result-closed",
        "lost-result-archived",
        "lost-result-limited",
        "lost-result-outage",
        "lost-result-outage-restart",
        "lost-result-outage-storage",
        "lost-result-hold-expired",
        "lost-result-hold-drift",
        "lost-result-transient",
        "lost-result-throttled",
        "lost-question",
        "lost-result-foreign",
        "extra",
        "gateway",
        "gateway-stop",
        "gateway-denied",
        "gateway-storage",
        "gateway-storage-read",
        "gateway-unreadable",
        "gateway-fleeting",
        "gateway-shutdown-corrupt",
        "settle-profile",
        "settle-ledger",
        "settle-contention",
        "gateway-storage-final",
        "gateway-storage-refusal",
        "gateway-edit",
        "gateway-expiry",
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
            subprocess.run(
                [sys.executable, __file__, case],
                check=True,
                timeout=130 if case == "issue-gateway-restart" else 40,
            )
            print(f"{case} passed", flush=True)
    elif sys.argv[1] in cases and len(sys.argv) in (2, 3):
        archive = Path(sys.argv[2]) if len(sys.argv) == 3 else None
        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(run(Path(directory), sys.argv[1], archive=archive))
            from gateway.status import flush_runtime_status

            assert flush_runtime_status()
    else:
        raise SystemExit("Unknown installed test case")
