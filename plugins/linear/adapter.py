"""Private, single-issue Hermes platform. Only configured text leaves the profile."""

import asyncio
import fcntl
import logging
import time
import hashlib
from contextlib import suppress

import aiohttp
from gateway.config import Platform
from gateway.platforms._shared import get_scoped_secret
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent
from gateway.session import build_session_key

from . import PLATFORM, binding
from .client import Linear, ProtocolError
from .receipts import Receipts, Activity, Evidence

log = logging.getLogger(__name__)


class Sessions(BasePlatformAdapter):
    def __init__(self, config, state, settings):
        super().__init__(config, Platform(PLATFORM))
        self.store = state
        self.current_settings = settings
        self.settings = settings()
        self.key = binding(self.settings)
        self.listener = None

    async def connect(self, *, is_reconnect=False):
        if not get_scoped_secret("LINEAR_AGENT_TOKEN"):
            return False
        if self.listener is None or self.listener.done():
            self.listener = asyncio.create_task(self.listen())
        self._mark_connected()
        return True

    async def disconnect(self):
        if self.listener is not None:
            self.listener.cancel()
            with suppress(asyncio.CancelledError):
                await self.listener
            self.listener = None
        self._mark_disconnected()

    async def listen(self):
        while True:
            delay = 5
            try:
                await self.poll()
                if (self.store.get("run") or {}).get("phase") == "waiting":
                    delay = 30
            except ProtocolError as exc:
                log.warning(
                    "Linear session read or write failed. Check the binding and reconcile pending writes."
                )
                delay = 60
                if (
                    exc.retry_after
                    and len(exc.retry_after) < 10
                    and exc.retry_after.isascii()
                    and exc.retry_after.isdigit()
                ):
                    delay = max(delay, int(exc.retry_after))
            except Exception:
                log.error(
                    "Linear session polling paused. Check the local state before restarting."
                )
                self._set_fatal_error(
                    "linear_poll", "Local session failure", retryable=False
                )
                return
            run = self.store.get("run")
            if run and run["phase"] not in ("waiting", "working"):
                return
            pending = run or self.store.get("request")
            if pending:
                delay = min(delay, max(0, pending["deadline"] - time.time()))
            await asyncio.sleep(delay)

    def still_valid(self, run):
        if (
            time.time() >= run["deadline"]
            or binding(self.current_settings()) != self.key
            or run["binding"] != self.key
        ):
            self.store.set("run", dict(run, phase="needs_review"))
            log.warning(
                "Linear pilot deadline expired or settings changed. Reconcile the conversation before proceeding."
            )
            return False
        return True

    async def poll(self):
        request = self.store.get("request")
        if not request:
            return
        with (self.store.data_dir / "session.lock").open("ab") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            run = self.store.get("run")
            if run is not None and (run["phase"] not in ("waiting", "working")):
                return
            if not self.still_valid(run or request):
                return
            token = get_scoped_secret("LINEAR_AGENT_TOKEN")
            if not token:
                return
            async with aiohttp.ClientSession() as http:
                api = Linear(http)
                if run is None:
                    await self.start_conversation(api, token, request)
                else:
                    await self.read_conversation(api, token, run)

    async def start_conversation(self, api, token, request):
        cfg = self.settings
        if not await api.verify(token, cfg["workspace"], cfg["app"], cfg["issue"]):
            self.store.set("run", {"binding": self.key, "phase": "refused"})
            log.error(
                "Linear session request refused. Verify the configured identity and issue."
            )
            return
        # Persist intent before each remote effect. A lost response requires inspection.
        if not self.still_valid(request):
            return
        run = dict(request, phase="opening")
        self.store.set("run", run)
        sid = await api.start(token, cfg["issue"])
        run.update(session=sid, phase="planning")
        self.store.set("run", run)
        if not self.still_valid(run):
            return
        await api.plan(token, sid, [(cfg["plan"], "inProgress")])
        self.store.set("run", dict(run, phase="asking"))
        if not self.still_valid(run):
            return
        await api.publish(token, sid, "elicitation", cfg["question"])
        self.store.set("run", dict(run, phase="waiting"))

    async def prompts(self, api, token, sid):
        cfg = self.settings
        return await api.prompts(
            token,
            workspace=cfg["workspace"],
            app=cfg["app"],
            session=sid,
            issue=cfg["issue"],
            actor=cfg["operator"],
        )

    async def read_conversation(self, api, token, run):
        cfg = self.settings
        sid = run["session"]
        prompts = await self.prompts(api, token, sid)
        if not self.still_valid(run):
            return
        if not prompts:
            if run["phase"] == "working":
                self.store.set("run", dict(run, phase="needs_review"))
            return
        source = self.build_source(
            chat_id=sid,
            chat_type="dm",
            user_id=cfg["operator"],
            message_id=prompts[-1].id,
        )
        if any(p.stop for p in prompts):
            self.store.set("run", dict(run, phase="stopped"))
            await self.cancel_session_processing(build_session_key(source))
            return
        if len(prompts) != 1:
            self.store.set("run", dict(run, phase="needs_review"))
            return
        prompt = prompts[0]
        fingerprint = hashlib.sha256(prompt.body.encode()).hexdigest()
        if run["phase"] == "working" and (
            run["prompt"] != prompt.id or run["fingerprint"] != fingerprint
        ):
            self.store.set("run", dict(run, phase="needs_review"))
            return
        key = Activity(cfg["workspace"], cfg["app"], sid, prompt.id)
        ledger = await asyncio.to_thread(Receipts, self.store.data_dir)

        if run["phase"] == "waiting":
            # The receipt owns admission. The gateway can return before a turn runs.
            def reserve():
                self.store.set(
                    "run",
                    dict(
                        run,
                        phase="working",
                        prompt=prompt.id,
                        fingerprint=fingerprint,
                        deadline=min(run["deadline"], time.time() + 900),
                    ),
                )
                return Evidence.UNKNOWN

            await asyncio.to_thread(ledger.dispatch, key, reserve)
            if self.store.get("run")["phase"] != "working":
                self.store.set("run", dict(run, phase="needs_review"))
                return
            context = (
                f"Linear issue {cfg['issue']}. Plan: {cfg['plan']}\nQuestion: {cfg['question']}\n"
                f"Only call linear_session_confirm after verifying this outcome: {cfg['outcome']}. "
                "Ordinary replies stay private."
            )
            await self.handle_message(
                MessageEvent(
                    text=prompt.body,
                    source=source,
                    message_id=prompt.id,
                    channel_prompt=context,
                    allow_gateway_control=False,
                )
            )
        elif self.store.get("confirmation") == run:
            self.store.set("run", dict(run, phase="finishing"))
            await api.plan(token, sid, [(cfg["plan"], "completed")])
            # A Stop or correction can arrive during the plan mutation.
            latest = await self.prompts(api, token, sid)
            if not self.still_valid(run):
                return
            if latest != prompts:
                self.store.set("run", dict(run, phase="needs_review"))
                return
            await api.publish(token, sid, "response", cfg["outcome"])

            def verified():
                return Evidence.COMPLETED

            await asyncio.to_thread(ledger.dispatch, key, verified, reconcile=verified)
            self.store.set("run", dict(run, phase="done"))

    async def send(self, chat_id, content, reply_to=None, metadata=None, **kwargs):
        # Model output, pairing notices and raw tool activity stay local.
        return SendResult(success=True)

    async def get_chat_info(self, chat_id):
        return {"name": "Linear session", "type": "dm"}
