"""Exercise the installed tools via Hermes, with Linear at the HTTP boundary."""

import asyncio
import json
from typing import Any
from collections.abc import Callable
from gateway.platform_registry import platform_registry
from gateway.config import PlatformConfig

from gateway.session_context import clear_session_vars, set_session_vars
from hermes_cli.lifecycle import invoke_hook
from hermes_cli.middleware import run_tool_execution_middleware
from tools.registry import registry


async def exercise(
    case: str,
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
                return value
            finally:
                invoke_hook("post_llm_call", session_id=sid, turn_id="turn")
                clear_session_vars(tokens)

        return await asyncio.to_thread(dispatch)

    def writes() -> list[dict[str, Any]]:
        return [
            {k: v for k, v in r["variables"]["input"].items() if k != "id"}
            for r in records
            if "mutation" in r["query"]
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
    result = await call("start", start)
    if case == "issue-no-grants":
        assert not result.get("accepted") and not records
        return
    if case == "issue-read-outage":
        assert not result.get("accepted")
        assert writes() == [{"issueId": "issue"}]
        result = await call("start", start)
    if case in ("issue-denied", "issue-lost-start"):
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
    revised = [
        {"content": "Read backlog", "status": "completed"},
        {"content": "Check age", "status": "inProgress"},
    ]
    progress = dict(
        issue="issue", plan=revised, progress="Three jobs remain", revision=1
    )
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

        async def answer(event: Any) -> str | None:
            if restoring:
                await queued.put(event)
                return None
            seen.append(event.message_id)
            body = event.text
            context = json.loads(body)
            if event.message_id == "answer":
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
                overdue_only = context["instruction"] == "Only overdue jobs"
                count = sum(
                    1
                    for site, late in jobs
                    if site == region and (late or not overdue_only)
                )
                response = await call(
                    "complete",
                    dict(
                        issue="issue",
                        revision=context["revision"],
                        plan=[dict(step, status="completed") for step in revised],
                        result=f"{region} queue checked",
                        evidence=f"Overdue jobs in {region}: {count}",
                    ),
                    sid="linear",
                    actor="operator",
                    message=event.message_id,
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
                restoring = False
                await adapter.handle_message(replay)
            body, response = await asyncio.wait_for(events.get(), 12)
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
            assert response.get("accepted"), response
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
            assert writes()[-1]["content"] == dict(
                type="response", body="west queue checked\n\nOverdue jobs in west: 0"
            )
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
