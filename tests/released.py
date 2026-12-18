"""Real gateway, one unassigned issue. Only the provider and model are simulated."""

import asyncio
import hmac
import json
import os
import shutil
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from gateway_restart import gateway


async def run(home: Path, archive: str | None, independent: bool) -> None:
    os.environ["HERMES_HOME"] = str(home)
    from cron.jobs import create_job

    if archive:
        with tarfile.open(archive) as bundle:
            bundle.extractall(home, filter="data")
    else:
        shutil.copytree(
            Path(__file__).resolve().parents[1] / "plugins/linear",
            home / "plugins/linear",
        )
    writes: list[dict[str, Any]] = []
    turns: list[str] = []
    plans: list[Any] = []
    starts: list[str] = []
    failures: list[str] = []
    prompts = {
        "a": "COMPARE_WEST",
        "b": "ONLY_OVERDUE",
        "self": "PRIVATE_SELF",
        "hold": "LONG_READ",
        "stop": "stop",
        "note": "do more",
        "resume": "Resume",
        "quiet": "PROSE_ONLY",
    }

    async def api(req: web.Request) -> web.Response:
        assert req.headers["Authorization"] == "Bearer synthetic"
        doc = await req.json()
        op = doc["query"].split()[1].split("(")[0]
        args = doc["variables"]
        data: dict[str, Any] = {}
        viewer = dict(id="app", app=True, active=True, organization={"id": "workspace"})
        issue = dict(id="ticket", archivedAt=None, team={"id": "team"})
        if op == "Verify":
            data.update(viewer=viewer, issue=issue)
        elif op == "Start":
            starts.append(args["input"]["issueId"])
            data["agentSessionCreateOnIssue"] = dict(
                success=True, agentSession={"id": "session"}
            )
        elif op == "Plan":
            plans.append(args["input"])
            data["agentSessionUpdate"] = {"success": True}
        elif op == "Publish":
            writes.append(args["input"])
            data["agentActivityCreate"] = {"success": True}
        elif op == "Released":
            assert (
                args["session"] == "session"
                and "includeArchived: true" not in doc["query"]
            )
            key = args["activity"]
            user = dict(
                id="operator" if key != "self" else "app",
                active=True,
                app=key == "self",
            )
            record = dict(
                id=key,
                archivedAt=None,
                user=user,
                promptAuthor=user,
                signal="stop" if key == "stop" else None,
                content={
                    "__typename": "AgentActivityPromptContent",
                    "body": prompts[key],
                },
                agentSession=dict(
                    id="session",
                    appUser=viewer,
                    issue=issue,
                    archivedAt=None,
                    dismissedAt=None,
                ),
            )
            data.update(viewer=viewer, agentActivities=dict(nodes=[record]))
        else:
            failures.append(op)
            return web.json_response({"errors": [{}]})
        return web.json_response({"data": data})

    delay = asyncio.Event()
    reading = asyncio.Event()

    async def model(req: web.Request) -> web.Response:
        if req.method == "GET":
            return web.json_response({"object": "list", "data": []})
        b = await req.json()
        msgs = b["messages"]
        delta: dict[str, Any] = {"role": "assistant", "content": "PRIVATE_OUTPUT"}
        after_progress = (
            independent
            and msgs[-1]["role"] == "tool"
            and '"revision": 2' in str(msgs[-1]["content"])
        )
        if (
            b.get("tools")
            and msgs[-1]["role"] == "user"
            and "PROSE_ONLY" in str(msgs[-1]["content"])
        ):
            turns.append(str(msgs[-1]["content"]))
        elif b.get("tools") and (msgs[-1]["role"] == "user" or after_progress):
            msg = str(msgs[-1]["content"])
            if not after_progress:
                turns.append(msg)
            args: dict[str, Any] = {"issue": "ticket"}
            plan = [dict(content="Read source", status="inProgress")]
            if "ORIGIN_TEST" in msg:
                op = "start"
                args.update(title="Check jobs", finding="FINDING_TEST", plan=plan)
            else:
                if "running as a scheduled cron job" in str(b):
                    failures.append("cron in private turn")
                if "LONG_READ" in msg:
                    reading.set()
                    await delay.wait()
                if independent and not after_progress:
                    op = "update"
                    args.update(revision=1, plan=plan, progress="Scope confirmed")
                elif "COMPARE_WEST" in msg or after_progress:
                    op = "complete"
                    args.update(
                        revision=2,
                        plan=[dict(content="Read source", status="completed")],
                        result="Checked west",
                        evidence="Source: ticket",
                    )
                elif "ONLY_OVERDUE" in msg or "Resume" in msg or "LONG_READ" in msg:
                    op = "complete"
                    args.update(
                        revision=4 if "Resume" in msg or "LONG_READ" in msg else 3,
                        plan=[dict(content="Read source", status="completed")],
                        result="Rechecked"
                        if "Resume" in msg
                        else "Stale"
                        if "LONG_READ" in msg
                        else "Zero overdue",
                        evidence="Source: ticket",
                    )
                else:
                    op = "ask"
                    args.update(revision=1, question="Which comparison?")
            name = "linear_session_" + op
            if not any(t["function"]["name"] == name for t in b["tools"]):
                args = {"calls": [dict(name=name, arguments=args)]}
                name = "tool_call"
            delta = dict(
                role="assistant",
                tool_calls=[
                    dict(
                        index=0,
                        id=f"test{len(turns)}{op}",
                        type="function",
                        function=dict(name=name, arguments=json.dumps(args)),
                    )
                ],
            )
        elif msgs[-1]["role"] == "tool":
            print("tool receipt", str(msgs[-1]["content"])[:170], flush=True)
        stream = b.get("stream")
        choice = {
            "index": 0,
            "delta" if stream else "message": delta,
            "finish_reason": "tool_calls" if "tool_calls" in delta else "stop",
        }
        payload = dict(
            id="test",
            model="test-model",
            object="chat.completion.chunk" if stream else "chat.completion",
            created=1,
            choices=[choice],
        )
        if not stream:
            return web.json_response(payload)
        return web.Response(
            text="data: " + json.dumps(payload) + "\n\ndata: [DONE]\n\n",
            content_type="text/event-stream",
        )

    def bodies() -> list[str]:
        return [w["content"]["body"] for w in writes if not w.get("ephemeral")]

    async def wait_for_body(body: str) -> None:
        for _ in range(220):
            if body in bodies():
                return
            await asyncio.sleep(0.1)
        raise AssertionError((body, bodies(), len(turns), failures))

    async def send(key: str, expected: int = 200) -> None:
        data = dict(
            type="AgentSessionEvent",
            action="prompted",
            webhookTimestamp=int(time.time() * 1000),
            organizationId="workspace",
            appUserId="app",
            agentSession=dict(
                id="session",
                issueId="ticket",
                appUserId="app",
                organizationId="workspace",
            ),
            agentActivity=dict(
                id=key,
                userId="operator",
                agentSessionId="session",
                content={"body": "PRIVATE_PAYLOAD"},
            ),
        )
        raw = json.dumps(data).encode()
        sig = hmac.digest(b"synthetic-signature", raw, "sha256").hex()
        async with (
            ClientSession() as c,
            c.post(
                "http://127.0.0.1:8472/webhooks/linear-session",
                data=raw,
                headers={"Linear-Signature": sig},
            ) as r,
        ):
            assert r.status == expected, (key, r.status)

    app = web.Application()
    app.router.add_post("/graphql", api)
    app.router.add_route("*", "/v1/{path:.*}", model)
    async with TestServer(app) as server:
        settings: dict[str, Any] = dict(
            workspace="workspace",
            operator="operator",
            app="app",
            callback_port=8472,
            team="team",
            origins={"cron": []},
        )
        config = dict(
            model=dict(
                default="test-model",
                provider="custom",
                base_url=str(server.make_url("/v1")),
                api_key="synthetic",
                context_length=200000,
            ),
            plugins=dict(
                enabled=["linear"], entries=dict(linear=dict(settings=settings))
            ),
            platforms=dict(linearsessions=dict(enabled=True, typing_indicator=False)),
            platform_toolsets=dict(linearsessions=["linear-work"]),
        )
        path = home / "config.yaml"
        path.write_text(json.dumps(config))
        job = create_job(
            prompt="ORIGIN_TEST",
            schedule=(datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat(),
            repeat=1,
            deliver="local",
            enabled_toolsets=["linear-work"],
        )
        settings["origins"]["cron"].append(job["id"])
        path.write_text(json.dumps(config))
        endpoint = str(server.make_url("/graphql"))
        async with gateway(home, endpoint):
            if independent:
                await wait_for_body("Checked west\n\nSource: ticket")
                assert bodies() == [
                    "FINDING_TEST",
                    "Scope confirmed",
                    "Checked west\n\nSource: ticket",
                ]
                assert starts == ["ticket"] and len(turns) == 2 and not failures
                assert [w["content"]["type"] for w in writes] == [
                    "thought",
                    "thought",
                    "response",
                ]
                print(
                    "Independent pickup, plan, progress and evidence without a question."
                )
                return
            await wait_for_body("Which comparison?")
            assert len(turns) == 2 and "FINDING_TEST" in turns[1]
            await asyncio.sleep(1)
        async with gateway(home, endpoint):
            for _ in range(150):
                try:
                    await send("self")
                    break
                except OSError:
                    await asyncio.sleep(0.1)
            await send("a")
            await wait_for_body("Checked west\n\nSource: ticket")
            await send("a")
            assert len(turns) == 3 and "COMPARE_WEST" in turns[-1]
            await send("b")
            await wait_for_body("Zero overdue\n\nSource: ticket")
            await send("quiet")
            await wait_for_body(
                "The turn ended without a public result. Send a follow-up here to continue."
            )
            assert writes[-1]["content"]["type"] == "error"
            await send("hold")
            await asyncio.wait_for(reading.wait(), 8)
            await send("stop")
            delay.set()
            await send("note")
            await asyncio.sleep(1)
            assert (
                len(turns) == 6
                and "Stale" not in str(writes)
                and "remains stopped" in bodies()[-1]
            )
            await send("resume")
            await wait_for_body("Rechecked\n\nSource: ticket")
        assert starts == ["ticket"] and len(turns) == 7 and not failures
        assert "ONLY_OVERDUE" in turns[3] and "PRIVATE_" not in str(writes + turns)
        assert (
            plans[0]["summary"] == "Check jobs"
            and plans[-1]["plan"][0]["status"] == "completed"
        )
        print("One issue, correction, Stop and Resume, no early or duplicate release.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        args = [arg for arg in sys.argv[1:] if arg != "--independent"]
        asyncio.run(
            run(Path(directory), args[0] if args else None, "--independent" in sys.argv)
        )
