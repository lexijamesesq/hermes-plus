"""Linear Agent Session webhook ingress for the walking skeleton."""

from __future__ import annotations

import hmac
import json
import time
from typing import TYPE_CHECKING, Any

from aiohttp import web
from gateway.config import Platform, PlatformConfig
from gateway.platforms._shared import get_scoped_secret
from gateway.platforms.base import BasePlatformAdapter, SendResult

if TYPE_CHECKING:
    from hermes_cli.plugins_context import PluginContext
    from hermes_cli.plugins_ledger import PluginRegistration

    from .service import Service

NAME = "linearsessions"
SECRET_ENV = "LINEAR_SESSION_WEBHOOK_SECRET"


class LinearSessionsAdapter(BasePlatformAdapter):
    def __init__(
        self, config: PlatformConfig, service: Service, host: str, port: int
    ) -> None:
        super().__init__(config, Platform(NAME))
        self.service = service
        self.host = host
        self.port = port
        self.runner: web.AppRunner | None = None

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        secret = get_scoped_secret(SECRET_ENV)
        if not secret:
            return False
        self.secret = secret.encode()
        app = web.Application()
        app.router.add_post("/webhooks/linear-session", self.callback)
        await self.service.start()
        self.runner = web.AppRunner(app)
        try:
            await self.runner.setup()
            await web.TCPSite(self.runner, self.host, self.port).start()
        except Exception:
            await self.disconnect()
            raise
        self._mark_connected()
        return True

    async def disconnect(self) -> None:
        runner, self.runner = self.runner, None
        if runner is not None:
            try:
                await runner.cleanup()
            finally:
                await self.service.close()
                self._mark_disconnected()

    async def callback(self, request: web.Request) -> web.Response:
        raw = await request.read()
        expected = hmac.digest(self.secret, raw, "sha256").hex().encode("ascii")
        supplied = request.headers.get("Linear-Signature", "").encode()
        if not hmac.compare_digest(expected, supplied):
            return web.Response(status=401)
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeError):
            return web.Response(status=400)
        if not isinstance(payload, dict):
            return web.Response(status=400)
        timestamp = payload.get("webhookTimestamp")
        now_ms = time.time_ns() // 1_000_000
        if type(timestamp) is not int or abs(timestamp - now_ms) > 60_000:
            return web.Response(status=401)
        accepted = await self.service.event(payload)
        return web.Response(status=200 if accepted else 503)

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        return SendResult(
            success=False, error="Agent activities are sent by the issue service"
        )

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        return {"name": chat_id, "type": "dm"}


def register_platform(
    ctx: PluginContext, service: Service
) -> PluginRegistration | None:
    host = ctx.get_config("callback_host", "127.0.0.1")
    port = int(ctx.get_config("callback_port", 8651))

    def factory(config: PlatformConfig) -> LinearSessionsAdapter:
        return LinearSessionsAdapter(config, service, host, port)

    registration: PluginRegistration | None = ctx.register_platform(
        name=NAME,
        label="Linear Agent Sessions",
        adapter_factory=factory,
        check_fn=lambda: bool(get_scoped_secret(SECRET_ENV)),
        required_env=[SECRET_ENV],
    )
    return registration
