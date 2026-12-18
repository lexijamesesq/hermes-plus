"""Exercise the installed tools via Hermes, with Linear at the HTTP boundary."""

import asyncio
import json
import threading
from typing import Any
from pathlib import Path
from collections.abc import Callable
from gateway.platform_registry import platform_registry
from gateway.config import PlatformConfig

from gateway.session_context import clear_session_vars, set_session_vars
from hermes_cli.lifecycle import invoke_hook
from hermes_cli.middleware import run_tool_execution_middleware
from tools.registry import registry


async def exercise(
    case: str,
    home: Path,
    endpoint: str,
    records: list[dict[str, Any]],
    prompts: list[dict[str, Any]],
    prompt: Callable[[str], dict[str, Any]],
) -> None:
    async def call(
        operation: str,
        fields: dict[str, Any],
        sid: str = "first",
        actor: str = "owner",
        message: str = "",
        mixed: bool = False,
        live: bool = True,
        ended: bool = False,
        stopped: bool = False,
        during_turn: Callable[[], None] | None = None,
        before_tool: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        def dispatch() -> dict[str, Any]:
            tokens = set_session_vars(
                platform="linearsessions" if message else "slack",
                user_id=actor,
                actor_id="" if mixed else actor,
                chat_id="chat" if message else "private",
                session_key="room",
                message_id=message or "origin",
                session_id=sid,
            )
            name = "linear_session_" + operation

            def execute(args: dict[str, Any]) -> Any:
                return registry.dispatch(name, args, session_id=sid)

            try:
                invoke_hook("pre_llm_call", session_id=sid, turn_id="turn")
                if ended:
                    invoke_hook("post_llm_call", session_id=sid, turn_id="turn")
                if stopped:
                    invoke_hook("agent_loop_stopped", session_key="room")
                if before_tool:
                    before_tool()
                raw = (
                    run_tool_execution_middleware(
                        name,
                        fields,
                        execute,
                        session_id=sid,
                        tool_call_id="test-call",
                        turn_id="turn",
                    )
                    if live
                    else execute(fields)
                )
                value = json.loads(raw) if isinstance(raw, str) else raw
                assert isinstance(value, dict)
                if during_turn:
                    during_turn()
                return value
            finally:
                invoke_hook("post_llm_call", session_id=sid, turn_id="turn")
                clear_session_vars(tokens)

        return await asyncio.to_thread(dispatch)

    def writes(*, temporary: bool = False) -> list[dict[str, Any]]:
        return [
            {k: v for k, v in r["variables"]["input"].items() if k != "id"}
            for r in records
            if "mutation" in r["query"]
            and bool(r["variables"]["input"].get("ephemeral")) == temporary
        ]

    initial = [
        {"content": "Read backlog", "status": "inProgress"},
        {"content": "Check age", "status": "pending"},
    ]
    start: dict[str, Any] = dict(
        issue="issue",
        title="Investigate queue",
        plan=initial,
        finding="Queue above threshold",
    )
    assert not (await call("start", start, actor="other")).get("accepted")
    assert not (await call("start", start, mixed=True)).get("accepted")
    assert not (await call("start", start, live=False)).get("accepted")
    assert not (await call("start", start, ended=True)).get("accepted")
    assert not (await call("start", start, stopped=True)).get("accepted")
    assert not records
    if case in ("issue-provider-renew", "issue-provider-timeout"):
        from importlib import import_module
        from unittest import TestCase

        assert (await call("start", start)).get("accepted")
        stop = prompt("stop")
        stop["signal"] = "stop"
        prompts.insert(0, stop)
        if case == "issue-provider-timeout":
            import_module("sample").delay()
        listener = platform_registry.create_adapter(
            "linearsessions", PlatformConfig(enabled=True, typing_indicator=False)
        )
        assert listener
        try:
            with TestCase().assertLogs(level="ERROR") as logs:
                assert await listener.connect()
                async with asyncio.timeout(29):
                    while not any("Backing off" in msg for msg in logs.output):
                        await asyncio.sleep(0.05)
            assert len(writes()) == 3
        finally:
            await listener.disconnect()
        if case == "issue-provider-timeout":
            await asyncio.sleep(7)
            assert listener.listening.credentials.current == "", (
                "Late token became active"
            )
            assert len(writes()) == 3
            return
        # Reconnect with a fresh adapter instead of sleeping through refusal backoff.
        listener = platform_registry.create_adapter(
            "linearsessions", PlatformConfig(enabled=True, typing_indicator=False)
        )
        assert listener and await listener.connect()
        try:
            async with asyncio.timeout(5):
                while len(writes()) == 3:
                    await asyncio.sleep(0.05)
            assert len(writes()) == 4 and "Resume" in writes()[-1]["content"]["body"]
        finally:
            await listener.disconnect()
        return
    if case.startswith("issue-provider"):
        assert not (await call("start", start)).get("accepted")
        if case == "issue-provider-missing":
            assert not records
        elif case == "issue-provider-write":
            assert len(writes()) == 1
            assert not (await call("start", start)).get("accepted")
            assert len(writes()) == 1
        else:
            assert len(records) == 1 and not writes()
            assert (await call("start", start)).get("accepted")
            assert "query Verify" in records[1]["query"]
            assert len(writes()) == 3
        return
    if case.startswith(("issue-origin-", "issue-controls-")):
        listener = platform_registry.create_adapter(
            "linearsessions", PlatformConfig(enabled=True, typing_indicator=False)
        )
        assert listener and await listener.connect()
        changes: list[str] = []
        changed = asyncio.Event()
        proceed = threading.Event()
        loop = asyncio.get_running_loop()

        def change(args: dict[str, Any]) -> str:
            changes.append(args["when"])
            return "ok"

        def origin_work() -> None:
            for when in ("before", "after"):
                run_tool_execution_middleware(
                    "write_fixture",
                    {"when": when},
                    change,
                    session_id="first",
                    turn_id="turn",
                    tool_call_id=when,
                )
                if when == "before":
                    loop.call_soon_threadsafe(changed.set)
                    assert proceed.wait(20)

        returning = case == "issue-origin-wake-return"
        if returning:
            assert (await call("start", start)).get("accepted")
            async with asyncio.timeout(9):
                while sum("query Read(" in r["query"] for r in records) < 3:
                    await asyncio.sleep(0.05)
            await asyncio.sleep(0.2)
        task = asyncio.create_task(
            call(
                "update" if returning else "start",
                dict(issue="issue", plan=initial, progress="Picking up", revision=1)
                if returning
                else start,
                during_turn=origin_work,
            )
        )
        try:
            async with asyncio.timeout(15):
                await changed.wait()
                assert changes == ["before"]
                if returning:
                    await asyncio.sleep(11)
                elif case.startswith("issue-origin-wake"):
                    # Wait for the first scheduled read after the two pickup
                    # reads. Send Stop well before the next five-second round.
                    while sum("query Read(" in r["query"] for r in records) < 3:
                        await asyncio.sleep(0.05)
                    await asyncio.sleep(0.2)
                    stop = prompt("stop")
                    stop["signal"] = "stop"
                    prompts.insert(0, stop)
                    before = len(records)
                    assert not (await listener.send("chat", "issue")).success
                    assert (await listener.send("wake", "untracked")).success
                    await asyncio.sleep(0.1)
                    assert len(records) == before, (
                        "A wake created work for an unknown issue"
                    )
                    assert (await listener.send("wake", "issue")).success
                    if case.endswith("refused"):
                        await asyncio.sleep(1)
                        assert len(records) == before, "A wake bypassed refusal backoff"
                    else:
                        async with asyncio.timeout(2):
                            while len(writes()) == 3:
                                await asyncio.sleep(0.05)
                        assert "Resume" in writes()[3]["content"]["body"]
                elif case == "issue-origin-outage":
                    from importlib import import_module

                    provider = import_module("sample")
                    provider.set_offline()
                    while not provider.failures:
                        await asyncio.sleep(0.05)
                    await asyncio.sleep(5.5)
                    assert provider.failures == 1, "Provider retried without backoff"
                elif case == "issue-controls-disconnect":
                    await listener.disconnect()
                elif case.startswith("issue-controls-"):
                    while sum("query Read(" in r["query"] for r in records) < 3:
                        await asyncio.sleep(0.05)
                    if case == "issue-controls-restored":
                        while sum("query Read(" in r["query"] for r in records) < 4:
                            await asyncio.sleep(0.05)
                    if case == "issue-controls-slow":
                        # The last good check expires while the next request is in flight.
                        await asyncio.sleep(6)
                    # Allow the listener to receive the HTTP error.
                    await asyncio.sleep(0.1)
                elif case == "issue-origin-stop":
                    stop = prompt("stop")
                    stop["signal"] = "stop"
                    prompts.insert(0, stop)
                    while len(writes()) == 3:
                        await asyncio.sleep(0.05)
                    body = writes()[3]["content"]["body"]
                    assert "Resume" in body and "verification" not in body, body
            proceed.set()
            assert (await task).get("accepted")
            assert changes == (
                ["before", "after"]
                if returning
                or case in ("issue-origin-control", "issue-controls-restored")
                else ["before"]
            ), f"Unexpected pickup changes for {case}: {changes}"
            if case in ("issue-controls-absent", "issue-controls-delivered"):
                async with asyncio.timeout(24):
                    while not any("query CheckActivity" in r["query"] for r in records):
                        await asyncio.sleep(0.05)
                    await asyncio.sleep(1)
                notices = [
                    r["variables"]["input"]
                    for r in records
                    if "agentActivityCreate" in r["query"]
                    and r["variables"]["input"]["content"]["type"] == "elicitation"
                ]
                assert len(notices) == (2 if case == "issue-controls-absent" else 1), (
                    "missing or duplicated recovery question"
                )
                assert notices[0]["id"] and notices[0]["id"] == notices[-1]["id"]
                assert notices[0] == notices[-1] and changes == ["before"]
            if case == "issue-controls-503":
                async with asyncio.timeout(12):
                    while len(writes()) == 3:
                        await asyncio.sleep(0.05)
                assert writes()[-1]["content"]["type"] == "elicitation"
                assert "blocked" in writes()[-1]["content"]["body"]
                assert changes == ["before"]
            return
        finally:
            proceed.set()
            await listener.disconnect()

    def check_queue() -> None:
        result = run_tool_execution_middleware(
            "read_queue",
            {},
            lambda args: "pending",
            session_id="first",
            turn_id="turn",
            tool_call_id="read",
        )
        assert result == "pending"

    if case == "issue-ended-pickup":
        listener = platform_registry.create_adapter(
            "linearsessions", PlatformConfig(enabled=True, typing_indicator=False)
        )
        assert listener
        pickup_contexts: list[dict[str, Any]] = []

        async def continue_work(event: Any) -> None:
            pickup_contexts.append(json.loads(event.text))

        listener.set_message_handler(continue_work)
        held = threading.Event()
        finish_pickup = threading.Event()

        def hold_pickup() -> None:
            held.set()
            assert finish_pickup.wait(25)

        pickup = asyncio.create_task(call("start", start, during_turn=hold_pickup))
        try:
            assert await asyncio.to_thread(held.wait, 10)
            before = len(records)
            assert await listener.connect()
            # Let the listener finish a full round with the turn still alive.
            async with asyncio.timeout(15):
                while sum("query Read(" in r["query"] for r in records[before:]) < 2:
                    await asyncio.sleep(0.05)
            assert len(writes()) == 2 and not pickup_contexts, (
                "Interrupted a live pickup"
            )
            finish_pickup.set()
            assert not (await pickup).get("accepted")
            async with asyncio.timeout(12):
                while len(writes()) < 3:
                    await asyncio.sleep(0.05)
            question = writes()[2]["content"]
            assert question["type"] == "elicitation" and "continue" in question["body"]
            assert not pickup_contexts
            prompts.insert(0, prompt("continue"))
            async with asyncio.timeout(16):
                while not pickup_contexts:
                    await asyncio.sleep(0.05)
            assert len(pickup_contexts) == 1 and start["finding"] in json.dumps(
                pickup_contexts
            )
            assert len(writes()) == 3
        finally:
            finish_pickup.set()
            await listener.disconnect()
        return
    result = await call(
        "start", start, during_turn=check_queue if case == "issue-question" else None
    )
    if case.endswith("-input"):
        assert bool(result.get("accepted")) == (case != "issue-plan-input")
        if case == "issue-progress-input":
            assert not (
                await call(
                    "update",
                    dict(
                        issue="issue",
                        revision=1,
                        plan=initial,
                        progress="Checking jobs",
                    ),
                )
            ).get("accepted")
        listener = platform_registry.create_adapter(
            "linearsessions", PlatformConfig(enabled=True, typing_indicator=False)
        )
        assert listener
        contexts: list[dict[str, Any]] = []

        async def receive(event: Any) -> None:
            contexts.append(json.loads(event.text))

        listener.set_message_handler(receive)
        stop = prompt("stop")
        stop["signal"] = "stop"
        prompts.insert(0, stop)
        before = len(writes())
        assert await listener.connect()
        try:
            async with asyncio.timeout(14):
                while len(writes()) == before:
                    await asyncio.sleep(0.05)
                assert "Resume" in writes()[-1]["content"]["body"]
                release_prompt = prompt("resume")
                release_prompt["content"]["body"] = "Resume"
                prompts.insert(0, release_prompt)
                while not contexts:
                    await asyncio.sleep(0.05)
                assert contexts[0]["revision"] >= 1 and contexts[0]["issue"] == "issue"
        finally:
            await listener.disconnect()
        return
    if case == "issue-no-grants":
        assert not result.get("accepted") and not records
        return
    if case in ("issue-read-outage", "issue-access-renewed"):
        assert not result.get("accepted")
        assert writes() == [{"issueId": "issue"}]
        result = await call("start", start)
    if case in (
        "issue-denied",
        "issue-lost-start",
        "issue-limited-create",
        "issue-dismissed",
    ):
        assert not result.get("accepted")
        assert not (await call("start", start)).get("accepted")
        assert writes() == ([] if case == "issue-denied" else [{"issueId": "issue"}])
        return
    assert result.get("accepted"), result
    assert writes() == [
        {"issueId": "issue"},
        {"summary": start["title"], "plan": initial},
        {
            "agentSessionId": "chat",
            "content": {"type": "thought", "body": start["finding"]},
        },
    ]
    assert not (await call("start", start, sid="second")).get("accepted")
    assert (await call("start", start)).get("accepted")
    assert len(writes()) == 3
    if case in ("issue-retire", "issue-archive", "issue-refused"):
        listener = platform_registry.create_adapter(
            "linearsessions", PlatformConfig(enabled=True, typing_indicator=False)
        )
        assert listener

        def reads() -> int:
            return sum("query Read(" in r["query"] for r in records)

        before = reads()
        assert await listener.connect()
        try:
            async with asyncio.timeout(8):
                while reads() == before:
                    await asyncio.sleep(0.05)
            await asyncio.sleep(5.6)
            assert reads() == before + 1, (
                "Terminal or refused read repeated at normal cadence"
            )
        finally:
            await listener.disconnect()
        if case != "issue-refused":
            assert "closed" in (await call("start", start))["error"].lower()
            assert reads() == before + 1
        return
    if case == "issue-gateway-restart":
        from gateway_restart import restart

        await restart(home, endpoint, prompts, prompt, writes)
        return
    revised = [
        {"content": "Read backlog", "status": "completed"},
        {"content": "Check age", "status": "inProgress"},
    ]
    progress = dict(
        issue="issue", plan=revised, progress="Three jobs remain", revision=1
    )
    if case == "issue-unsettled-progress":
        listener = platform_registry.create_adapter(
            "linearsessions", PlatformConfig(enabled=True, typing_indicator=False)
        )
        assert listener
        attempts: list[str] = []
        reports: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()

        def attempt() -> None:
            def change(args: dict[str, Any]) -> str:
                attempts.append("started")
                raise asyncio.CancelledError

            try:
                run_tool_execution_middleware(
                    "write_fixture",
                    {},
                    change,
                    session_id="linear",
                    turn_id="turn",
                    tool_call_id="action",
                )
            except asyncio.CancelledError:
                pass

        async def report(event: Any) -> None:
            context = json.loads(event.text)
            result = await call(
                "update",
                dict(progress, revision=context["revision"]),
                sid="linear",
                actor="operator",
                message=event.message_id,
                before_tool=attempt,
            )
            await reports.put((event.text, result))

        listener.set_message_handler(report)
        prompts.insert(0, prompt("first"))
        assert await listener.connect()
        try:
            _, first = await asyncio.wait_for(reports.get(), 12)
            assert not first.get("accepted") and attempts == ["started"]
            assert len(writes()) == 4, "The progress checklist must reach Linear"
            prompts.insert(0, prompt("next"))
            body, _ = await asyncio.wait_for(reports.get(), 15)
            assert attempts == ["started"], "A reply repeated an unresolved change"
            assert "write_fixture" in body and "Verify" in body
        finally:
            await listener.disconnect()
        return
    if case in (
        "issue-resume",
        "issue-continue",
        "issue-source",
        "issue-retry",
        "issue-effect",
        "issue-recover",
        "issue-approval",
    ):
        commands: list[str] = []
        release = threading.Event()
        committed = threading.Event()
        entered = asyncio.Event()
        cancelled = asyncio.Event()
        received: list[str] = []
        resumed: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        def post(
            key: str, body: str, *, stop: bool = False, actor: str = "operator"
        ) -> None:
            item = prompt(key)
            item["content"]["body"] = body
            item["user"]["id"] = actor
            item["signal"] = "stop" if stop else None
            prompts.insert(0, item)

        async def handler(event: Any) -> str | None:
            if event.text == "/discard" and event.allow_gateway_control:
                commands.append(event.text)
                return None
            if event.text == "/stop" and event.allow_gateway_control:
                event.accept_interrupt()
                return None
            received.append(event.message_id)
            if event.message_id == "running":
                assert (
                    await call(
                        "update",
                        progress,
                        sid="linear",
                        actor="operator",
                        message="running",
                    )
                ).get("accepted")
                if case == "issue-approval":
                    from gateway.relay.egress import declined_send

                    result_card = await adapter.send_exec_approval(
                        chat_id="chat",
                        session_key="room",
                        command="PRIVATE_COMMAND",
                        request_id="single",
                    )
                    entered.set()
                    assert declined_send(result_card)
                    return None
                loop = asyncio.get_running_loop()

                def delayed(args: dict[str, Any]) -> str:
                    loop.call_soon_threadsafe(entered.set)
                    if release.wait(25):
                        committed.set()
                    return "done"

                try:
                    if case in (
                        "issue-effect",
                        "issue-source",
                        "issue-continue",
                        "issue-retry",
                    ):
                        dispatched: list[str] = []

                        def spawn_child(args: dict[str, Any]) -> str:
                            dispatched.append(args["goal"])
                            return "dispatched"

                        await asyncio.to_thread(
                            run_tool_execution_middleware,
                            "delegate_task",
                            {"goal": "start a background change"},
                            spawn_child,
                            session_id="linear",
                            turn_id="turn",
                            tool_call_id="child",
                        )
                        assert not dispatched, "A child can outlive the issue turn"
                        (state,) = [
                            f
                            for f in home.rglob("state.json")
                            if "issue:" in f.read_text()
                        ]
                        original = state.read_bytes()
                        try:
                            for missing in (True, False):
                                if missing:
                                    state.unlink()
                                else:
                                    state.write_text("{}")
                                await asyncio.to_thread(
                                    run_tool_execution_middleware,
                                    "write_fixture",
                                    {"goal": "untracked write"},
                                    spawn_child,
                                    session_id="linear",
                                    turn_id="turn",
                                    tool_call_id="lost-record",
                                )
                                assert not dispatched, (
                                    "Missing issue allowed an untracked write"
                                )
                        finally:
                            state.write_bytes(original)
                        await asyncio.to_thread(
                            run_tool_execution_middleware,
                            "write_fixture",
                            {},
                            delayed,
                            session_id="linear",
                            turn_id="turn",
                            tool_call_id="counter",
                        )
                    else:
                        entered.set()
                        await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            else:
                context = json.loads(event.text)
                if case in (
                    "issue-effect",
                    "issue-source",
                    "issue-continue",
                    "issue-retry",
                ):
                    effects = []

                    async def submit(operation: str, **args: Any) -> dict[str, Any]:
                        return await call(
                            operation,
                            dict(issue="issue", revision=context["revision"], **args),
                            sid="linear",
                            actor="operator",
                            message=event.message_id,
                        )

                    done = dict(
                        plan=[dict(step, status="completed") for step in revised],
                        result="One change",
                        evidence="One entry in audit log",
                    )
                    if event.message_id == "resume":
                        assert not (await submit("complete", **done)).get("accepted")
                        await resumed.put(context)
                        return None
                    assert not (
                        await submit("complete", **dict(done, evidence=""))
                    ).get("accepted")

                    def attempt(args: dict[str, Any]) -> str:
                        effects.append("replayed")
                        return json.dumps(
                            {"success": True, "entries": int(committed.is_set())}
                            if case in ("issue-source", "issue-continue")
                            else {"success": False, "error": "log unavailable"}
                        )

                    run_tool_execution_middleware(
                        "write_fixture",
                        {},
                        attempt,
                        session_id="linear",
                        turn_id="turn",
                        tool_call_id="stale",
                    )
                    if event.message_id == "go":
                        assert len(effects) == 1
                        await resumed.put(context)
                        return None
                    assert not effects
                    if event.message_id == "confirmed":
                        assert (await submit("complete", **done)).get("accepted")
                        await resumed.put(context)
                        return None
                    assert not (await submit("complete", **done)).get("accepted")

                    assert "verify" in context["recovery"].lower()
                    run_tool_execution_middleware(
                        "read_fixture",
                        {},
                        attempt,
                        session_id="linear",
                        turn_id="turn",
                        tool_call_id="read",
                    )
                    assert len(effects) == 1
                    if case == "issue-continue":
                        assert (
                            await submit(
                                "update",
                                plan=revised,
                                progress="Change confirmed in the log",
                            )
                        ).get("accepted")
                        run_tool_execution_middleware(
                            "write_fixture",
                            {},
                            attempt,
                            session_id="linear",
                            turn_id="turn",
                            tool_call_id="next-step",
                        )
                        assert len(effects) == 2
                        await resumed.put(context)
                        return None
                    if case == "issue-source":
                        assert (await submit("complete", **done)).get("accepted")
                        await resumed.put(context)
                        return None
                    assert not (await submit("complete", **done)).get("accepted")
                    assert (
                        await submit(
                            "ask", question="Can you confirm the audit log entry?"
                        )
                    ).get("accepted")
                    await resumed.put(context)
                    return None
                result = await call(
                    "update",
                    dict(
                        progress,
                        revision=context["revision"],
                        progress="Checking overdue jobs",
                    ),
                    sid="linear",
                    actor="operator",
                    message=event.message_id,
                )
                assert result.get("accepted"), result
                await resumed.put(context)
            return None

        async def notice(after: int) -> str:
            async with asyncio.timeout(13):
                while len(writes()) <= after:
                    await asyncio.sleep(0.05)
            activity = writes()[after]["content"]
            assert activity["type"] == (
                "response"
                if after == 5 and case not in ("issue-recover", "issue-approval")
                else "elicitation"
            )
            return str(activity["body"])

        def platform() -> Any:
            result = platform_registry.create_adapter(
                "linearsessions", PlatformConfig(enabled=True, typing_indicator=False)
            )
            assert result
            result.set_message_handler(handler)
            return result

        adapter = platform()
        post("running", "Check west first")
        assert await adapter.connect()
        try:
            await asyncio.wait_for(entered.wait(), 10)
            if case == "issue-approval":
                body = await notice(5)
                assert (
                    "approval" in body
                    and "Resume" in body
                    and "PRIVATE_COMMAND" not in str(writes())
                )
                assert received == ["running"]
                return
            if case == "issue-recover":
                await adapter.disconnect()
                await adapter.cancel_background_tasks()
                post("stale", "Resume")
                adapter = platform()
                assert await adapter.connect()
                # Hermes still owns the conversation during command cleanup.
                # Delivering into that busy window can replace the authorized event.
                complete = adapter.on_processing_complete
                handle = adapter.handle_message
                draining = asyncio.Event()
                overlap = []

                async def slow_cleanup(event: Any, outcome: Any) -> None:
                    await complete(event, outcome)
                    if event.text == "/discard":
                        draining.set()
                        await asyncio.sleep(0.5)
                        draining.clear()

                async def observe(event: Any) -> None:
                    if draining.is_set():
                        overlap.append(event.message_id)
                    await handle(event)

                adapter.on_processing_complete = slow_cleanup
                adapter.handle_message = observe
                assert "Resume" in await notice(5)
                assert commands == [] and received == ["running"]
                post("correction", "Only count overdue jobs")
                post("resume", "Resume")
                resumed_context = await asyncio.wait_for(resumed.get(), 12)
                assert not overlap, "Delivered into a busy recovery command"
                assert "Only count overdue jobs" in resumed_context["instruction"]
                assert commands == ["/discard"] and len(received) == 2
                return
            post("stop", "Stop", stop=True)
            await asyncio.wait_for(cancelled.wait(), 12)
            status = await notice(5)
            if case in (
                "issue-effect",
                "issue-source",
                "issue-continue",
                "issue-retry",
            ):
                release.set()
                assert await asyncio.to_thread(committed.wait, 2)
                assert "Stop requested" in status and "verification" in status, status
                post("resume", "Resume")
                review = await asyncio.wait_for(resumed.get(), 12)
                (action,) = review["interrupted"]
                assert (
                    action["tool"] == "write_fixture" and action["step"] == "Check age"
                )
                assert "started" in action
                assert "verification" in (await notice(6)).lower()
                await adapter.disconnect()
                adapter = platform()
                assert await adapter.connect()
                post("retry", "Resume")
                await asyncio.wait_for(resumed.get(), 12)
                if case == "issue-continue":
                    assert writes()[-1]["content"]["type"] == "thought"
                    return
                if case == "issue-source":
                    assert writes()[-1]["content"]["type"] == "response"
                    return
                question = writes()[-1]
                assert question["signal"] == "select"
                assert [o["value"] for o in question["signalMetadata"]["options"]] == [
                    "It finished with the change",
                    "It finished without the change",
                    "Not sure",
                ]
                if case == "issue-retry":
                    for key, choice in (
                        ("absent", "It finished without the change"),
                        ("maybe", "Not sure"),
                        ("go", "Retry the action"),
                    ):
                        post(key, choice)
                        await asyncio.wait_for(resumed.get(), 12)
                        if key != "go":
                            assert (
                                writes()[-1]["signalMetadata"]["options"][0]["value"]
                                == "Retry the action"
                            )
                    return
                post("unsure", "Verified")
                await asyncio.wait_for(resumed.get(), 12)
                post("unclear", "Not sure")
                await asyncio.wait_for(resumed.get(), 12)
                post("confirmed", "It finished with the change")
                await asyncio.wait_for(resumed.get(), 12)
                assert received == [
                    "running",
                    "resume",
                    "retry",
                    "unsure",
                    "unclear",
                    "confirmed",
                ]
                return
            assert "Resume" in status
        finally:
            release.set()
            await adapter.disconnect()
        post("other", "Resume", actor="stranger")
        post("ordinary", "Resume and skip checks")
        adapter = platform()
        assert await adapter.connect()
        try:
            assert "Resume" in await notice(6)
            assert received == ["running"]
            post("resume", "  rEsUmE  ")
            data = await asyncio.wait_for(resumed.get(), 12)
            assert (
                "Check west first" in str(data["history"])
                and "skip checks" not in data["instruction"]
            )
            assert "Resume and skip checks" in str(data["history"])
            assert data["revision"] == 2
            assert (
                await call(
                    "update",
                    dict(progress, revision=2),
                    sid="linear",
                    actor="operator",
                    message="resume",
                )
            ).get("accepted") is False
            assert received == ["running", "resume"]
        finally:
            await adapter.disconnect()
        return
    if case in ("issue-question", "issue-direction"):
        adapter = platform_registry.create_adapter(
            "linearsessions", PlatformConfig(enabled=True, typing_indicator=False)
        )
        assert adapter is not None, "No path from an operator reply to the issue"
        seen: list[str] = []
        events: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()
        revision = 2 if case == "issue-question" else 1

        queued: asyncio.Queue[Any] = asyncio.Queue()
        restoring = case == "issue-question"
        queue_changes: list[str] = []
        refused_plan: dict[str, Any] = {}

        def attempt_change() -> None:
            def write(args: dict[str, Any]) -> str:
                queue_changes.append("changed")
                return '{"success":true}'

            run_tool_execution_middleware(
                "write_fixture",
                {},
                write,
                session_id="linear",
                turn_id="turn",
                tool_call_id="change",
            )

        async def answer(event: Any) -> str | None:
            if restoring:
                await queued.put(event)
                return None
            seen.append(event.message_id)
            body = event.text
            context = json.loads(body)
            if event.message_id in ("answer", "silent"):
                response = await call(
                    "update",
                    dict(
                        progress,
                        revision=context["revision"],
                        progress="Checking west region",
                    ),
                    sid="linear",
                    actor="operator",
                    message=event.message_id,
                )
            else:
                # Both decisions matter. The other region has overdue work,
                # and one west job is still inside its deadline.
                jobs = [("east", True), ("west", False)]
                region = next(
                    row["operator"].split()[1]
                    for row in context["history"]
                    if "operator" in row
                )
                overdue_only = "Only overdue jobs" in body
                count = sum(
                    1
                    for site, late in jobs
                    if site == region and (late or not overdue_only)
                )
                evidence = f"Overdue jobs in {region}: {count}"
                if context["instruction"] == "Include sample size":
                    evidence += f" of {len(jobs)}"
                    if case == "issue-question":
                        refused_plan.update(
                            await call(
                                "complete",
                                dict(
                                    issue="issue",
                                    revision=context["revision"],
                                    plan=context["plan"]
                                    + [dict(content="New job", status="completed")],
                                    result="New work",
                                    evidence="No evidence",
                                ),
                                sid="linear",
                                actor="operator",
                                message=event.message_id,
                            )
                        )
                response = await call(
                    "complete",
                    dict(
                        issue="issue",
                        revision=context["revision"],
                        plan=[dict(step, status="completed") for step in revised],
                        result=f"{region} queue checked",
                        evidence=evidence,
                    ),
                    sid="linear",
                    actor="operator",
                    message=event.message_id,
                    before_tool=attempt_change,
                )
            await events.put((body, response))
            return "PRIVATE_MODEL_TEXT"

        adapter.set_message_handler(answer)
        query = dict(issue="issue", revision=1, question="Which region?")
        assert not (await call("ask", query)).get("accepted"), (
            "Question sent without a listener"
        )
        if case == "issue-question":
            assert await adapter.connect()
            assert (await call("ask", query)).get("accepted")
            assert writes()[-1]["content"] == {
                "type": "elicitation",
                "body": "Which region?",
            }
            assert not (await call("update", dict(progress, revision=2))).get(
                "accepted"
            )
        wrong = prompt("outsider")
        wrong["user"]["id"] = "stranger"
        first = prompt("answer")
        first["content"]["body"] = "Check west only"
        prompts.extend([wrong, first, first])
        if case == "issue-direction":
            assert not (
                await call("update", dict(progress, progress="Checking west region"))
            ).get("accepted")
            assert await adapter.connect()
        assert not (
            await call(
                "update",
                dict(progress, revision=revision),
                sid="linear",
                actor="operator",
                message="answer",
            )
        ).get("accepted")
        try:
            if restoring:
                replay = await asyncio.wait_for(queued.get(), 12)
                temporary = writes(temporary=True)
                assert len(temporary) == 1, "Reply queued without a visible receipt"
                assert temporary[0]["agentSessionId"] == "chat"
                assert temporary[0]["content"]["type"] == "thought"
                assert "Check west only" not in str(temporary)
                restoring = False
                await adapter.handle_message(replay)
            body, response = await asyncio.wait_for(events.get(), 12)
            assert "recovery" not in json.loads(body), (
                "A finished queue read triggered verification"
            )
            assert response.get("accepted"), response
            assert (
                response["revision"] == revision + 1
                and writes()[-1]["content"]["body"] == "Checking west region"
            ), response
            assert (
                "Check west only" in body
                and start["finding"] in body
                and "PRIVATE_ANSWER" not in body
            )
            if case == "issue-question":
                assert "Which region?" in body
            assert not (
                await call("update", dict(progress, revision=revision + 1))
            ).get("accepted")
            next_prompt = prompt("clarify")
            next_prompt["content"]["body"] = "Only overdue jobs"
            prompts.insert(0, next_prompt)
            body, response = await asyncio.wait_for(events.get(), 12)
            assert bool(response.get("accepted")) == (case == "issue-question"), (
                response
            )
            assert all(
                value in body
                for value in (
                    "Only overdue jobs",
                    "Checking west region",
                    "Check west only",
                    start["finding"],
                )
            )
            assert seen == ["answer", "clarify"]
            assert len(writes(temporary=True)) == 2
            assert writes()[-1]["content"] == dict(
                type="response", body="west queue checked\n\nOverdue jobs in west: 0"
            )
            body, response = await asyncio.wait_for(events.get(), 15)
            assert response.get("accepted"), response
            assert seen == ["answer", "clarify", "late"]
            assert queue_changes == ["changed"], "A correction repeated the action"
            assert "Overdue jobs in west: 0" in body and start["finding"] in body
            assert writes()[-1]["content"]["body"].endswith("0 of 2")
            if case == "issue-question":
                assert not refused_plan["accepted"]
                assert "original checklist" in refused_plan["error"]
                assert "progress update" not in refused_plan["error"]
                # The model tries a new plan and leaves without a revised result.
                prompts.insert(0, prompt("silent"))
                _, refused = await asyncio.wait_for(events.get(), 12)
                assert not refused.get("accepted")
                async with asyncio.timeout(12):
                    while writes()[-1]["content"]["type"] != "elicitation":
                        await asyncio.sleep(0.05)
                assert "no revised result" in writes()[-1]["content"]["body"]
            else:
                # After a clean check even a reconnect must leave the issue retired.
                (state,) = [
                    f for f in home.rglob("state.json") if "issue:" in f.read_text()
                ]
                async with asyncio.timeout(12):
                    while "Include sample size" in state.read_text():
                        await asyncio.sleep(0.05)
                assert start["finding"] not in state.read_text()
                await adapter.disconnect()
                before = len(records)
                prompts.insert(0, prompt("after-retirement"))
                assert await adapter.connect()
                await asyncio.sleep(1)
                assert len(records) == before and events.empty()
            assert not (await adapter.send("chat", "PRIVATE_MODEL_TEXT")).success
            assert "PRIVATE_MODEL_TEXT" not in json.dumps(records)
        finally:
            await adapter.disconnect()
        return
    assert not (await call("update", progress, sid="second")).get("accepted")
    assert (await call("update", progress)).get("accepted")
    assert (await call("update", progress)).get("accepted")
    assert not (await call("update", dict(progress, progress="Stale"))).get("accepted")
    assert writes()[3:] == [
        {"plan": revised},
        {
            "agentSessionId": "chat",
            "content": {"type": "thought", "body": progress["progress"]},
        },
    ]
    final = [dict(step, status="completed") for step in revised]
    done: dict[str, Any] = dict(
        issue="issue",
        plan=final,
        result="No stuck jobs",
        evidence="Oldest job is 12 seconds old",
        revision=2,
    )
    assert not (await call("complete", dict(done, evidence="  "))).get("accepted")
    assert not (await call("complete", dict(done, plan=revised))).get("accepted")
    assert not (await call("complete", dict(done, evidence="\u200b"))).get("accepted")
    canceled = [dict(step, status="canceled") for step in revised]
    assert not (await call("complete", dict(done, plan=canceled))).get("accepted")
    unrelated = [dict(content="Unrelated task", status="completed")]
    assert not (await call("complete", dict(done, plan=unrelated))).get("accepted")
    assert len(writes()) == 5
    if case in ("issue-stop", "issue-reply", "issue-false-match"):
        for _ in range(2):
            assert not (await call("complete", done)).get("accepted")
        assert len(writes()) == (7 if case == "issue-false-match" else 6)
        return
    if case == "issue-receipt-outage":
        for _ in range(2):
            assert not (await call("complete", done)).get("accepted")
        assert len(writes()) == 7
    if case == "issue-read-receipt":
        assert not (await call("complete", done)).get("accepted")
        listener = platform_registry.create_adapter(
            "linearsessions", PlatformConfig(enabled=True, typing_indicator=False)
        )
        assert listener and await listener.connect()
        try:
            async with asyncio.timeout(8):
                while not any("query CheckActivity" in r["query"] for r in records):
                    await asyncio.sleep(0.05)
                while True:
                    reply = await call("complete", done)
                    if reply.get("accepted"):
                        assert reply.get("replayed")
                        break
                    await asyncio.sleep(0.05)
        finally:
            await listener.disconnect()
    if case.startswith("issue-lost"):
        assert not (await call("complete", done)).get("accepted")
    assert (await call("complete", done)).get("accepted")
    assert (await call("complete", done)).get("accepted")
    assert writes()[5:] == [
        {"plan": final},
        {
            "agentSessionId": "chat",
            "content": {
                "type": "response",
                "body": done["result"] + "\n\n" + done["evidence"],
            },
        },
    ]
    assert not (await call("update", dict(progress, revision=3))).get("accepted")
    assert len(writes()) == 7
    assert "private" not in json.dumps(records)
    assert "completed" in (await call("start", start))["error"].lower()
