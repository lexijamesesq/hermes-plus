"""Exercise the installed tools via Hermes, with Linear at the HTTP boundary."""

import asyncio
import json
from typing import Any

from gateway.session_context import clear_session_vars, set_session_vars
from hermes_cli.lifecycle import invoke_hook
from hermes_cli.middleware import run_tool_execution_middleware
from tools.registry import registry


async def exercise(
    case: str, records: list[dict[str, Any]], prompts: list[dict[str, Any]]
) -> None:
    async def call(
        operation: str,
        fields: dict[str, Any],
        sid: str = "first",
        actor: str = "owner",
        mixed: bool = False,
        live: bool = True,
        ended: bool = False,
        stopped: bool = False,
    ) -> dict[str, Any]:
        def dispatch() -> dict[str, Any]:
            tokens = set_session_vars(
                platform="slack",
                user_id=actor,
                actor_id="" if mixed else actor,
                chat_id="private",
                session_key="room",
                message_id="origin",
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
    start = dict(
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
