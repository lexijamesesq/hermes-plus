"""Loopback Slack Socket Mode input and Web API responses for the installed gateway."""

import asyncio
import json
from pathlib import Path
from typing import Any

from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.request.async_request import AsyncBoltRequest
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse


async def respond(
    client: AsyncWebClient, api_method: str, **kwargs: Any
) -> AsyncSlackResponse:
    params = kwargs.get("json") or kwargs.get("params") or {}
    data: dict[str, Any] = dict(
        ok=True,
        team_id="T456" if Path("workspace-changed").exists() else "T123",
        user_id="UBOT",
        bot_id="B123",
        user="assistant",
        team="test",
        messages=[],
    )
    if api_method == "users.info":
        data["user"] = dict(
            id=params.get("user"), is_bot=False, name="human", profile={}
        )
    if api_method == "chat.postMessage":
        with Path("sent").open("a") as f:
            print(json.dumps(params), file=f)
        data["ts"] = "1700000004.000001"
    return AsyncSlackResponse(
        client=client,
        http_verb="POST",
        api_url=api_method,
        req_args={},
        data=data,
        headers={},
        status_code=200,
    )


async def socket(handler: AsyncSocketModeHandler) -> None:
    await asyncio.sleep(2)
    first = not Path("restarted").exists()
    Path("restarted").touch()
    chats = (
        [("U999", "D123"), ("U123", "D234"), ("U123", "D123")]
        if first
        else [("U123", "D123")]
    )
    for index, (actor, channel) in enumerate(chats, 1 if first else 4):
        event = dict(
            type="message",
            channel=channel,
            channel_type="im",
            user=actor,
            text=f"ORIGIN_TEST {index}",
            ts=f"170000000{index}.000002",
            thread_ts=f"170000000{index}.000001",
        )
        request = AsyncBoltRequest(
            mode="socket_mode",
            body=dict(
                type="event_callback",
                team_id="T123",
                event_id=f"Ev{index}",
                event=event,
            ),
        )
        await handler.app.async_dispatch(request)
        await asyncio.sleep(0.5)
    if not first:
        Path("reconnected").touch()
    await asyncio.Event().wait()


def simulate() -> None:
    setattr(AsyncWebClient, "api_call", respond)
    setattr(AsyncSocketModeHandler, "start_async", socket)
