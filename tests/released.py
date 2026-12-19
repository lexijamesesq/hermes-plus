"""Real gateway, one unassigned issue. Only the provider and model are simulated."""

import argparse
import asyncio
import hmac
import json
import os
import re
import secrets
import shutil
import tarfile
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from gateway_restart import gateway


async def run(
    home: Path,
    archive: str | None,
    independent: str | None,
    resume: str,
    slack: str | None,
    delegation: str | None,
) -> None:
    revoked = slack not in (None, "intact")
    delegated = delegation is not None
    race = delegation == "stop"
    checking = asyncio.Event()
    revoked_check = asyncio.Event()
    started = asyncio.Event()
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
    refused: list[str] = []
    receipts: asyncio.Queue[str] = asyncio.Queue()
    receipt = asyncio.Event()
    resume_delivery = asyncio.Event()
    lookups: list[str] = []
    prompts = {
        "removed": "PRIVATE_REMOVED",
        "a": "COMPARE_WEST",
        "b": "ONLY_OVERDUE",
        "failed": "PRIVATE_FAILED",
        "self": "PRIVATE_SELF",
        "hold": "LONG_READ",
        "stop": "stop",
        "note": "**Resume** after checking",
        "resume": resume,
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
        if op == "Delegation":
            sid = args["session"]
            if sid == "broken":
                return web.json_response(
                    {"data": dict(viewer=viewer, agentSession={"id": sid})}
                )
            if receipt.is_set() and delegation == "revoked":
                revoked_check.set()
                sid_owner = "other"
            else:
                sid_owner = "app"
            if race and sid == "session":
                checking.set()
                await delay.wait()
            data.update(
                viewer=viewer,
                agentSession=dict(
                    id=sid,
                    appUser={"id": "app"},
                    creator=dict(
                        id="operator" if sid != "forged" else "other",
                        active=True,
                        app=False,
                    ),
                    createdAt="2026-01-01T00:00:00Z",
                    sourceComment=None,
                    sourceMetadata={
                        "type": "comment",
                        "agentSessionMetadata": {"sourceCommentId": "prior"},
                    }
                    if sid == "mention"
                    else None,
                    issue=dict(
                        issue,
                        title="Check jobs",
                        history={
                            "nodes": [
                                dict(
                                    actorId="other"
                                    if sid == "automated"
                                    else "operator",
                                    botActor=None,
                                    createdAt="2025-12-31T23:59:03.575Z"
                                    if sid in ("session", "stale")
                                    else "2026-01-01T00:00:00Z",
                                    updatedAt="2025-12-31T23:59:59Z"
                                    if sid == "stale"
                                    else "2026-01-01T00:00:00.045Z",
                                    toDelegate=None
                                    if receipt.is_set()
                                    else {"id": "app"},
                                )
                            ]
                        },
                        delegate=dict(id=sid_owner if sid != "unassigned" else "other"),
                    ),
                    archivedAt=None,
                    dismissedAt=None,
                    status="active"
                    if receipt.is_set()
                    else "pending"
                    if sid != "stopping"
                    else "stopping",
                ),
            )
            if sid == "no-delegate":
                data["agentSession"]["issue"]["delegate"] = None
            elif sid == "empty-history":
                data["agentSession"]["issue"]["history"]["nodes"] = []
        elif op == "Verify":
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
            if args["input"].get("ephemeral") and not receipt.is_set():
                receipt.set()
                await resume_delivery.wait()
            data["agentActivityCreate"] = {"success": True}
        elif op == "Released":
            assert (
                args["session"] == "session"
                and "includeArchived: true" not in doc["query"]
            )
            key = args["activity"]
            lookups.append(key)
            if key == "failed" and lookups.count(key) > 1:
                return web.Response(status=503)
            if key == "b" and lookups.count(key) == 2:
                return web.Response(status=503)
            if key == "removed" and lookups.count(key) > 1:
                return web.json_response(
                    {"data": dict(viewer=viewer, agentActivities=dict(nodes=[]))}
                )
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

    report = home / "report.txt"
    job_ref = secrets.token_hex(6)
    if independent:
        report.write_text(f"Overdue job {job_ref}\nPRIVATE_NOTES")

    west = asyncio.Event()
    correct = asyncio.Event()
    delay = asyncio.Event()
    reading = asyncio.Event()

    async def model(req: web.Request) -> web.Response:
        if req.method == "GET":
            return web.json_response({"object": "list", "data": []})
        b = await req.json()
        msgs = b["messages"]
        delta: dict[str, Any] = {"role": "assistant", "content": "PRIVATE_OUTPUT"}
        after_start = (
            delegated
            and msgs[-1]["role"] == "tool"
            and '"revision": 1' in str(msgs[-1]["content"])
        )
        after_progress = (
            independent
            and msgs[-1]["role"] == "tool"
            and '"revision": 2' in str(msgs[-1]["content"])
        )
        evidence = (
            re.search(r"Overdue job ([0-9a-f]+)", str(msgs[-1]["content"]))
            if independent and msgs[-1]["role"] == "tool"
            else None
        )
        if (
            b.get("tools")
            and msgs[-1]["role"] == "user"
            and "PROSE_ONLY" in str(msgs[-1]["content"])
        ):
            turns.append(str(msgs[-1]["content"]))
        elif b.get("tools") and (
            msgs[-1]["role"] == "user" or after_progress or after_start or evidence
        ):
            msg = str(msgs[-1]["content"])
            if msgs[-1]["role"] == "user":
                turns.append(msg)
                if delegation == "interrupted":
                    started.set()
                    await delay.wait()
            args: dict[str, Any] = {"issue": "ticket"}
            plan = [dict(content="Identify overdue jobs", status="inProgress")]
            if "ORIGIN_TEST" in msg or (delegated and msgs[-1]["role"] == "user"):
                op = "start"
                if slack:
                    args["issue"] = (
                        "other"
                        if "ORIGIN_TEST 1" in msg or "ORIGIN_TEST 2" in msg
                        else "ticket"
                    )
                args.update(title="Check jobs", finding="FINDING_TEST", plan=plan)
            else:
                if "running as a scheduled cron job" in str(b):
                    failures.append("cron in private turn")
                if "LONG_READ" in msg:
                    reading.set()
                    await delay.wait()
                if after_progress:
                    op = "read"
                    args = {"path": str(report)}
                elif independent and not evidence:
                    op = "update"
                    args.update(revision=1, plan=plan, progress="Scope confirmed")
                elif "COMPARE_WEST" in msg or evidence:
                    if not evidence:
                        west.set()
                        await correct.wait()
                    op = "complete"
                    args.update(
                        revision=2,
                        plan=[
                            dict(content="Identify overdue jobs", status="completed")
                        ],
                        result=f"Overdue job {evidence[1]}"
                        if evidence
                        else "Checked west",
                        evidence="Source: report.txt" if evidence else "Source: ticket",
                    )
                elif "ONLY_OVERDUE" in msg or "Resume" in msg or "LONG_READ" in msg:
                    op = "complete"
                    args.update(
                        revision=4 if "Resume" in msg or "LONG_READ" in msg else 3,
                        plan=[
                            dict(content="Identify overdue jobs", status="completed")
                        ],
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
            name = "read_file" if op == "read" else "linear_session_" + op
            visible = {t["function"]["name"] for t in b["tools"]}
            if name not in visible and "tool_call" in visible:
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
            if independent:
                receipts.put_nowait(str(msgs[-1]["content"]))
            if slack and '"accepted": false' in str(msgs[-1]["content"]):
                refused.append(str(msgs[-1]["content"]))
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

    async def send(
        key: str, expected: int = 200, *, stamp: int | None = None, invalid: str = ""
    ) -> None:
        data: dict[str, Any] = dict(
            type="AgentSessionEvent",
            action="prompted",
            webhookTimestamp=stamp or int(time.time() * 1000),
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
        if delegated and key not in ("stop", "note"):
            data.update(action="created", promptContext="PRIVATE_PAYLOAD")
            del data["agentActivity"]
            data["agentSession"].update(id=key, creatorId="operator")
        if invalid and invalid != "signature":
            parent, _, field = invalid.rpartition(".")
            target: Any = data[parent] if parent else data
            target[field] = "other"
        raw = json.dumps(data).encode()
        sig = hmac.digest(b"synthetic-signature", raw, "sha256").hex()
        if invalid == "signature":
            raw += b" "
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
        config: dict[str, Any] = dict(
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
        if independent:
            # Only in the disposable offline profile. The result must come
            # from the source read, never from the pickup instruction.
            config["platform_toolsets"]["linearsessions"].append("file")
            settings["verification_tools"] = (
                [] if independent == "no-read" else ["read_file"]
            )
        path = home / "config.yaml"
        path.write_text(json.dumps(config))
        if delegated:
            if delegation != "missing":
                settings["delegation"] = delegation != "off"
        elif slack:
            (home / "slack-test").write_text("U123,U999")
            settings.update(
                origins={"slack": ["U123"]},
                slack_dm=dict(workspace="T123", channel="D123"),
            )
            config["platform_toolsets"]["slack"] = ["linear-work"]
        else:
            job = create_job(
                prompt="ORIGIN_TEST",
                skills=["linear:issue-pickup"] if independent else None,
                schedule=(
                    datetime.now(timezone.utc) + timedelta(seconds=2)
                ).isoformat(),
                repeat=1,
                deliver="local",
                enabled_toolsets=["file"]
                if independent == "no-tools"
                else ["linear-work"],
            )
            if independent != "no-grant":
                settings["origins"]["cron"].append(job["id"])
        path.write_text(json.dumps(config))
        endpoint = str(server.make_url("/graphql"))
        if delegated:
            async with gateway(home, endpoint):
                for _ in range(160):
                    try:
                        await send("session", invalid="agentSession.creatorId")
                        break
                    except OSError:
                        await asyncio.sleep(0.1)
                await send("session", 403, invalid="signature")
                if delegation in ("off", "missing"):
                    await send("session")
                    await asyncio.sleep(1)
                    assert not writes and not turns and not starts and not plans
                    print("Delegation disabled:", delegation)
                    return
                await send("broken", 503)
                await send("session", invalid="agentSession.sourceCommentId")
                await send("session", invalid="agentSession.sourceMetadata")
                for sid in (
                    "forged",
                    "unassigned",
                    "no-delegate",
                    "empty-history",
                    "stopping",
                    "automated",
                    "mention",
                    "stale",
                ):
                    await send(sid)
                await asyncio.sleep(2)
                assert not writes and not turns and not starts
                if race:
                    admission = asyncio.create_task(send("session"))
                    await asyncio.wait_for(checking.wait(), 5)
                    stop = asyncio.create_task(send("stop"))
                    await asyncio.sleep(0.25)
                    delay.set()
                    resume_delivery.set()
                    await asyncio.gather(admission, stop)
                    assert (
                        lookups == ["stop"]
                        and not turns
                        and "Further steps are blocked" in bodies()[-1]
                    )
                    print("Stop during admission prevented work.")
                    return
                start = time.monotonic()
                await send("session")
                assert time.monotonic() - start < 5
                await asyncio.wait_for(receipt.wait(), 10)
                assert time.monotonic() - start < 10
                assert not turns
                if delegation == "interrupted":
                    resume_delivery.set()
                    await asyncio.wait_for(started.wait(), 12)
            delay.set()
            resume_delivery.set()
            async with gateway(home, endpoint):
                if delegation == "revoked":
                    await asyncio.wait_for(revoked_check.wait(), 12)
                    await asyncio.sleep(1)
                    assert not turns and not bodies() and not plans
                    print("Revoked delegation did not resume.")
                    return
                if delegation == "interrupted":
                    while not bodies():
                        await asyncio.sleep(0.1)
                    assert (
                        len(turns) == 1
                        and len(bodies()) == 1
                        and "Resume" in bodies()[0]
                    )
                    assert writes[-1]["content"]["type"] == "error"
                    await send("note")
                    assert "Work remains stopped" in bodies()[-1] and len(turns) == 1
                    print("Interrupted work stayed stopped without replay.")
                    return
                await wait_for_body(f"Overdue job {job_ref}\n\nSource: report.txt")
                await send("session")
                assert (
                    not starts
                    and len(turns) == 1
                    and "PRIVATE_PAYLOAD" not in str(turns)
                )
                assert all(w["agentSessionId"] == "session" for w in writes)
                assert plans[0]["summary"] == "Check jobs"
                assert bodies() == [
                    "FINDING_TEST",
                    "Scope confirmed",
                    f"Overdue job {job_ref}\n\nSource: report.txt",
                ]
                print(
                    "One human delegation after idle, one result on the original session."
                )
                return
        async with gateway(home, endpoint):
            if independent:
                if independent in ("no-grant", "no-tools"):
                    denial = await asyncio.wait_for(receipts.get(), 15)
                    assert "linear_session_start" in turns[0]
                    assert not starts and not writes and len(turns) == 1
                    if independent == "no-grant":
                        assert '"accepted": false' in denial, denial
                    else:
                        assert (
                            "linear_session_start" in denial
                            and "does not exist" in denial
                        ), denial
                    print(f"{independent}: refused pickup with skill loaded")
                    return
                if independent == "no-read":
                    await wait_for_body(
                        "The turn ended without a public result. Send a follow-up here to continue."
                    )
                    assert '"nominated": true' in receipts.get_nowait()
                    assert (
                        "Only configured reads are available" in receipts.get_nowait()
                    )
                    assert starts == ["ticket"] and job_ref not in str(writes)
                    assert not any(w["content"]["type"] == "response" for w in writes)
                    print("Missing read grant prevented completion")
                    return
                outcome = f"Overdue job {job_ref}\n\nSource: report.txt"
                await wait_for_body(outcome)
                assert bodies() == ["FINDING_TEST", "Scope confirmed", outcome]
                assert "linear_session_start" in turns[0], "Missing pickup guidance"
                assert "linear:issue-pickup" not in turns[1], (
                    "Scheduled skill leaked into work"
                )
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
            if slack:
                assert starts == ["ticket"] and len(refused) == 2, (starts, refused)
            else:
                assert len(turns) == 2 and "FINDING_TEST" in turns[1]
            await asyncio.sleep(1)
        if slack:
            if slack == "native":
                (home / "slack-test").write_text("U999")
            elif slack in ("scalar", "plugin"):
                settings["origins"]["slack"] = (
                    "U1234" if slack == "scalar" else ["U999"]
                )
                path.write_text(json.dumps(config))
            async with gateway(home, endpoint):
                async with asyncio.timeout(25):
                    if slack == "native":
                        while not (home / "reconnected").exists():
                            await asyncio.sleep(0.1)
                    else:
                        while len(refused) < 3:
                            await asyncio.sleep(0.1)
                        expected = (
                            "Check the current turn"
                            if slack in ("scalar", "plugin")
                            else "already nominated"
                        )
                        assert expected in refused[-1]
                    if slack == "workspace":
                        (home / "workspace-changed").touch()
                    resume_delivery.set()
                    await send("a")
                    await asyncio.wait_for(west.wait(), 5)
                    await send("a")
                    # A second release disappears before its turn. The
                    # confirmed first result must still reach the DM.
                    await send("removed")
                    correct.set()
                    await wait_for_body("Checked west\n\nSource: ticket")
                    while lookups.count("removed") < 2:
                        await asyncio.sleep(0.1)
                    await asyncio.sleep(0.5)
                    sent = [
                        json.loads(line)
                        for line in (home / "sent").read_text().splitlines()
                    ]
                    results = [
                        (m["channel"], m.get("thread_ts"), m["text"])
                        for m in sent
                        if "Checked west" in m["text"]
                    ]
                    assert results == (
                        []
                        if revoked
                        else [
                            (
                                "D123",
                                "1700000003.000001",
                                "Checked west\n\nSource: ticket",
                            )
                        ]
                    ), results
                    assert not any(
                        term in str(sent)
                        for term in (
                            "FINDING_TEST",
                            "Which comparison?",
                            "COMPARE_WEST",
                        )
                    )
                    assert (
                        len(turns) == (5 if slack == "native" else 6)
                        and starts == ["ticket"]
                        and len(writes) == 4
                    ), (turns, writes)
                    assert plans[-1]["plan"] == [
                        {"content": "Identify overdue jobs", "status": "completed"}
                    ]
                    print(
                        f"Slack return suppressed after {slack} change."
                        if revoked
                        else "Slack thread preserved across restart. One authorized reply and one result."
                    )
            return
        offline = int(time.time() * 1000)
        for key in ("a", "b", "stop"):
            try:
                await send(key, stamp=offline)
            except ConnectionRefusedError:
                pass
            except OSError as exc:
                assert exc.errno == 111
            else:
                raise AssertionError("Expected an offline gateway")
        # Retry the same signed bytes after Linear's first retry interval.
        await asyncio.sleep(61)
        async with gateway(home, endpoint):
            for _ in range(150):
                try:
                    await send("self")
                    break
                except OSError:
                    await asyncio.sleep(0.1)
            assert lookups == ["self"]
            await send("a", 403, invalid="signature")
            await send("a", 403, stamp=offline - 3600000)
            await send("a", 403, stamp=int(time.time() * 1000) + 61000)
            for field in (
                "appUserId",
                "organizationId",
                "agentSession.id",
                "agentSession.issueId",
                "agentSession.appUserId",
                "agentSession.organizationId",
                "agentActivity.agentSessionId",
                "agentActivity.userId",
            ):
                await send("a", invalid=field)
            assert lookups == ["self"]
            await send("a", stamp=offline)
            await asyncio.wait_for(receipt.wait(), 5)
        assert len(turns) == 2
        resume_delivery.set()
        async with gateway(home, endpoint):
            await asyncio.wait_for(west.wait(), 20)
            await send("a")
            assert len(turns) == 3 and "COMPARE_WEST" in turns[-1]
            await send("removed")
            await send("failed")
            await send("b", stamp=offline)
            await send("a", stamp=offline)
            await send("b")
            correct.set()
            await wait_for_body("Checked west\n\nSource: ticket")
            await wait_for_body("Zero overdue\n\nSource: ticket")
            assert lookups.count("failed") == 3 and lookups.count("b") == 3
            assert (
                bodies().count(
                    "Could not confirm this reply. Send a follow-up to continue."
                )
                == 1
            )
            await send("quiet")
            await wait_for_body(
                "The turn ended without a public result. Send a follow-up here to continue."
            )
            assert writes[-1]["content"]["type"] == "error"
            await send("hold")
            await asyncio.wait_for(reading.wait(), 8)
            await send("stop", stamp=offline)
            await send("resume", 403, stamp=offline)
            assert "Further steps are blocked" in bodies()[-1]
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
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", nargs="?")
    parser.add_argument(
        "--independent",
        nargs="?",
        const="allowed",
        choices=["allowed", "no-grant", "no-tools", "no-read"],
    )
    parser.add_argument("--plain", action="store_true")
    parser.add_argument(
        "--slack",
        nargs="?",
        const="intact",
        choices=["intact", "scalar", "plugin", "native", "workspace"],
    )
    parser.add_argument(
        "--delegated",
        dest="delegation",
        nargs="?",
        const="work",
        choices=["work", "stop", "missing", "off", "revoked", "interrupted"],
    )
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(
            run(
                Path(directory),
                args.archive,
                "allowed" if args.delegation else args.independent,
                "Resume" if args.plain else "**Resume**",
                args.slack,
                args.delegation,
            )
        )
