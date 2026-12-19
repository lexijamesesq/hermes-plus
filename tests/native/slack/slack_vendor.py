import asyncio
import json
import time
from pathlib import Path
from typing import Any

from aiohttp import web

CHANNEL = "D123456789"
TEAM = "T123456789"
OPERATOR = "U123456789"
BOT = "U987654321"
APP = "A123456789"
THREAD = "1730001100.000100"
OUT = Path("/opt/data/output")


def record(kind: str, data: dict[str, Any]) -> None:
    with (OUT / "slack-vendor.jsonl").open("a") as stream:
        print(json.dumps({"kind": kind, "data": data}), file=stream)


async def api(request: web.Request) -> web.Response:
    method = request.match_info["method"]
    if method == "apps.connections.open":
        record("socket-discovery", {})
        return web.json_response({"ok": True, "url": "ws://127.0.0.1:8999/socket"})
    if method == "auth.test":
        return web.json_response(
            dict(
                ok=True,
                url="https://example.invalid/",
                team="Fixture",
                team_id=TEAM,
                user="fixture-bot",
                user_id=BOT,
                bot_id="B123456789",
            )
        )
    data = (
        await request.json()
        if request.content_type == "application/json"
        else dict(await request.post())
    )
    record(method, data)
    result: dict[str, Any] = {"ok": True}
    if method == "conversations.info":
        result["channel"] = dict(id=CHANNEL, is_im=True, user=OPERATOR)
    if method == "users.info":
        result["user"] = dict(
            id=OPERATOR,
            is_bot=False,
            is_app_user=False,
            name="fixture-operator",
            real_name="Fixture Operator",
            profile={},
        )
    if method in {"conversations.replies", "conversations.history"}:
        result["messages"] = []
    if method == "chat.postMessage":
        result.update(ts=f"{time.time():.6f}", channel=CHANNEL, message=data)
    return web.json_response(result)


async def emit(ws: web.WebSocketResponse) -> None:
    while not (OUT / "inject").exists():
        await asyncio.sleep(0.1)
    ts = f"{time.time():.6f}"
    inner = dict(
        type="message",
        user=OPERATOR,
        channel=CHANNEL,
        channel_type="im",
        text="Collect release issues and register SYN-107 for pickup.",
        ts=ts,
        thread_ts=THREAD,
        event_ts=ts,
    )
    payload = dict(
        type="event_callback",
        team_id=TEAM,
        api_app_id=APP,
        event_id="EvFixturePickup",
        event_time=int(time.time()),
        event=inner,
        authorizations=[dict(team_id=TEAM, user_id=BOT, is_bot=True)],
    )
    envelope = dict(
        type="events_api",
        envelope_id="fixture-pickup",
        payload=payload,
        accepts_response_payload=False,
    )
    await ws.send_json(envelope)
    record("inbound", envelope)


async def socket(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    await ws.send_json({"type": "hello", "num_connections": 1})
    task = asyncio.create_task(emit(ws))
    try:
        async for message in ws:
            if message.type == web.WSMsgType.TEXT:
                record("socket-reply", json.loads(message.data))
    finally:
        task.cancel()
    return ws


app = web.Application()
app.router.add_route("*", "/api/{method}", api)
app.router.add_get("/socket", socket)
web.run_app(app, host="127.0.0.1", port=8999)
