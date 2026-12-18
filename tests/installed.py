"""Run inside an isolated Hermes image with a disposable home."""

import asyncio
import json
import os
import shutil
import tarfile
import tempfile
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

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
                        "app": "app",
                        "operator": "operator",
                        "webhook_wake": case.startswith("issue-origin-wake"),
                        "verification_tools": ["read_fixture", "read_queue"],
                        "origins": {"slack": ["owner"]},
                    }
                }
            },
        }
    }
    if case.startswith("issue-provider") or case in (
        "issue-origin-control",
        "issue-origin-outage",
    ):
        config["plugins"]["entries"]["linear"]["settings"]["credential_provider"] = (
            "sample"
        )
        if case != "issue-provider-missing":
            del os.environ["LINEAR_AGENT_TOKEN"]
            sys.path.insert(0, str(home))
            dist = home / "sample-1.dist-info"
            dist.mkdir()
            (dist / "entry_points.txt").write_text(
                "[hermes_plus.linear_credentials]\nsample = sample:token\n"
            )
            (home / "sample.py").write_text("""
import asyncio
import time
slow = False
def delay():
    global slow
    slow = True
current = "first"
failures = 0
offline = False
def set_offline():
    global offline
    offline = True
def token(rejected=None):
    global current, failures
    if slow:
        time.sleep(31)
    if offline:
        failures += 1
        raise RuntimeError("private failure")
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        if rejected == current:
            current = "replacement"
        return current
    raise AssertionError("Provider would block the gateway")
""")
    if case == "issue-no-grants":
        del config["plugins"]["entries"]["linear"]["settings"]["origins"]
    (home / "config.yaml").write_text(json.dumps(config))
    from hermes_cli.plugins import discover_plugins

    discover_plugins()
    if case == "issue-provider-missing":
        from hermes_cli.config import platform_manifest_secret_envs

        assert "LINEAR_AGENT_TOKEN" in platform_manifest_secret_envs(home)
        from hermes_cli.plugins_manifest import (
            parse_manifest_file,
            validate_config_schema,
        )

        directory = home / "plugins/linear"
        manifest = parse_manifest_file(directory / "plugin.yaml", directory, "user", "")
        assert manifest
        settings = config["plugins"]["entries"]["linear"]["settings"]
        assert not validate_config_schema("linear", manifest.config_schema, settings)
        assert validate_config_schema(
            "linear", manifest.config_schema, dict(settings, credential_provider=42)
        )

    records: list[dict[str, Any]] = []
    prompts: list[dict[str, Any]] = []

    async def service(request: web.Request) -> web.Response:
        body = await request.json()
        records.append(body)
        query = body["query"]
        if case in ("issue-provider", "issue-provider-write"):
            auth = request.headers["Authorization"]
            if auth == "Bearer first":
                if case == "issue-provider" or "mutation Start" in query:
                    return web.Response(status=401)
            else:
                assert auth == "Bearer replacement"
        owner: dict[str, Any] = {
            "id": "app",
            "organization": {"id": "workspace"},
            "app": True,
            "active": True,
        }
        if case in ("issue-denied",):
            owner["id"] = "other"
        data: dict[str, object]
        if "query CheckActivity" in query:
            if case == "issue-notice-input":
                return web.json_response({"data": {"agentActivity": None}})
            if (
                case == "issue-receipt-outage"
                and sum(r["query"] == query for r in records) == 1
            ):
                return web.Response(status=503)
            receipt = next(
                row["variables"]["input"]
                for row in reversed(records)
                if "agentActivityCreate" in row["query"]
                and row["variables"]["input"]["id"] == body["variables"]["id"]
            )
            activity = {
                "id": receipt["id"],
                "ephemeral": False,
                "archivedAt": None,
                "signal": receipt.get("signal"),
                "user": {"id": "app"},
                "content": {
                    "__typename": "AgentActivity"
                    + receipt["content"]["type"].capitalize()
                    + "Content",
                    "body": "other result"
                    if case == "issue-false-match"
                    else receipt["content"]["body"],
                },
            }

            data = {
                "agentSession": {
                    "id": "chat",
                    "issue": {"id": "issue"},
                    "appUser": owner,
                    "activities": {
                        "nodes": [] if case == "issue-controls-absent" else [activity]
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
        elif "query Verify" in query:
            data = {
                "viewer": dict(owner, id="other")
                if request.headers.get("Authorization") == "Bearer swapped"
                else owner,
                "issue": {
                    "id": "issue",
                    "archivedAt": None,
                },
            }
        elif "agentSessionCreateOnIssue" in query:
            if case == "issue-lost-start":
                return web.Response(status=503)
            if case == "issue-limited-create":
                return web.Response(status=429, headers={"Retry-After": "3600"})
            data = {
                "agentSessionCreateOnIssue": {
                    "success": True,
                    "agentSession": {"id": "chat"},
                }
            }
        elif "agentSessionUpdate" in query:
            if case == "issue-ended-pickup":
                return web.Response(status=503)
            if case in (
                "issue-plan-input",
                "issue-progress-input",
                "issue-unsettled-progress",
            ):
                count = sum("agentSessionUpdate" in row["query"] for row in records)
                if count == (1 if case == "issue-plan-input" else 2):
                    return web.Response(status=503)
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
            data = {"agentSessionUpdate": {"success": True}}
        elif "agentActivityCreate" in query:
            if case == "issue-direction" and body["variables"]["input"].get(
                "ephemeral"
            ):
                return web.Response(status=503)
            if (
                case in ("issue-controls-absent", "issue-controls-delivered")
                and body["variables"]["input"]["content"]["type"] == "elicitation"
                and sum("agentActivityCreate" in r["query"] for r in records) == 2
            ):
                return web.Response(status=503)
            if (
                case == "issue-notice-input"
                and body["variables"]["input"]["content"]["type"] == "response"
            ):
                return web.Response(status=503)
            if (
                case
                in (
                    "issue-lost-result",
                    "issue-receipt-outage",
                    "issue-read-receipt",
                    "issue-false-match",
                )
                and body["variables"]["input"]["content"]["type"] == "response"
            ):
                return web.Response(status=503)
            if (
                case in ("issue-question", "issue-direction")
                and body["variables"]["input"]["content"]["type"] == "response"
                and not any(p["id"] == "late" for p in prompts)
            ):
                late = prompt("late")
                late["content"]["body"] = "Include sample size"
                prompts.insert(0, late)
                if case == "issue-direction":
                    return web.Response(status=503)
            data = {"agentActivityCreate": {"success": True}}
        else:
            listening = sum(r["query"] == query for r in records) > 2
            if case == "issue-provider-renew" and listening:
                if request.headers["Authorization"] == "Bearer first":
                    return web.Response(status=401)
                assert request.headers["Authorization"] == "Bearer replacement"
            if (
                case.startswith("issue-controls-")
                and case != "issue-controls-disconnect"
                and sum(r["query"] == query for r in records) == 3
            ):
                if case == "issue-controls-slow":
                    await asyncio.sleep(9)
                elif case in (
                    "issue-controls-restored",
                    "issue-controls-absent",
                    "issue-controls-delivered",
                ):
                    return web.Response(status=503)
                else:
                    return web.Response(status=int(case.split("-")[-1]))
            if case in ("issue-refused", "issue-origin-wake-refused") and listening:
                return web.Response(status=403)
            if (
                case == "issue-read-outage"
                and sum(r["query"] == query for r in records) == 1
            ):
                return web.Response(status=503)
            if (
                case == "issue-access-renewed"
                and sum(r["query"] == query for r in records) == 1
            ):
                return web.Response(status=401)
            data = {
                "viewer": dict(owner, id="other")
                if request.headers.get("Authorization") == "Bearer swapped"
                else owner,
                "agentSession": {
                    "id": "chat",
                    "appUser": owner,
                    "issue": {
                        "id": "issue",
                        "archivedAt": "2026-01-01T00:00:00Z"
                        if case == "issue-archive" and listening
                        else None,
                    },
                    "dismissedAt": "2026-01-01T00:00:00Z"
                    if case == "issue-dismissed"
                    or (case == "issue-retire" and listening)
                    else None,
                    "archivedAt": None,
                    "activities": {
                        "nodes": prompts,
                        "pageInfo": {"hasNextPage": False},
                    },
                },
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

        with patch.object(aiohttp.ClientSession, "post", post):
            from issue_work import exercise

            await exercise(
                case, home, str(server.make_url("/graphql")), records, prompts, prompt
            )


if __name__ == "__main__":
    import sys

    cases = (
        "issue-provider",
        "issue-provider-write",
        "issue-provider-missing",
        "issue-provider-renew",
        "issue-provider-timeout",
        "issue-work",
        "issue-direction",
        "issue-resume",
        "issue-origin-stop",
        "issue-origin-wake",
        "issue-origin-wake-return",
        "issue-origin-wake-refused",
        "issue-controls-403",
        "issue-controls-429",
        "issue-controls-503",
        "issue-controls-absent",
        "issue-controls-delivered",
        "issue-controls-slow",
        "issue-controls-restored",
        "issue-controls-disconnect",
        "issue-origin-control",
        "issue-origin-outage",
        "issue-effect",
        "issue-source",
        "issue-continue",
        "issue-retire",
        "issue-archive",
        "issue-refused",
        "issue-retry",
        "issue-gateway-restart",
        "issue-ended-pickup",
        "issue-plan-input",
        "issue-progress-input",
        "issue-unsettled-progress",
        "issue-notice-input",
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
        "issue-access-renewed",
        "issue-receipt-outage",
        "issue-limited-create",
        "issue-dismissed",
    )
    if not __debug__:
        raise SystemExit("Run without optimization so assertions execute")
    if len(sys.argv) == 1 or (len(sys.argv) == 3 and sys.argv[1] == "--archive"):
        for case in cases:
            subprocess.run(
                [sys.executable, __file__, case, *sys.argv[2:]],
                check=True,
                timeout=130 if case == "issue-gateway-restart" else 65,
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
