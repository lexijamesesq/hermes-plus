"""Private, single-issue Hermes platform. Only configured text leaves the profile."""

import asyncio
import fcntl
import logging
import time
import hashlib
from collections.abc import Callable, Mapping
from contextlib import suppress
from typing import Any, TYPE_CHECKING

import aiohttp
from gateway.config import Platform, PlatformConfig
from gateway.platforms._shared import get_scoped_secret
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent
from gateway.session import build_session_key

from . import PLATFORM, binding
from .client import Linear, ProtocolError, Prompt
from .state import Record, valid_record
from .receipts import Receipts, Activity, Evidence

if TYPE_CHECKING:
    from hermes_cli.plugins_state import PluginState

log = logging.getLogger(__name__)


class Sessions(BasePlatformAdapter):
    def __init__(
        self,
        config: PlatformConfig,
        state: "PluginState",
        settings: Callable[[], dict[str, str]],
    ) -> None:
        super().__init__(config, Platform(PLATFORM))
        self.store = state
        self.current_settings = settings
        self.settings = settings()
        self.key = binding(self.settings)
        self._verified_digest: bytes | None = None
        self._admitted: tuple[str, Record] | None = None
        self.listener: asyncio.Task[None] | None = None

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if not get_scoped_secret("LINEAR_AGENT_TOKEN"):
            return False
        if self.listener is None or self.listener.done():
            self.listener = asyncio.create_task(self.listen())
        self._mark_connected()
        return True

    async def disconnect(self) -> None:
        if self.listener is not None:
            self.listener.cancel()
            with suppress(asyncio.CancelledError):
                await self.listener
            self.listener = None
        if self._admitted is not None:
            key, admitted = self._admitted
            if self.store.get("confirmation") != admitted:
                await self.hold(admitted)
            else:
                # A durable confirmation can still be reconciled on restart.
                await self.cancel_session_processing(key)
                self._admitted = None
        self._mark_disconnected()

    async def listen(self) -> None:
        while True:
            delay: float = 5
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
            stored = self.store.get("run")
            run = self.recovery_record(stored) or stored
            if run is not None and (
                not valid_record(run) or run.get("phase") not in ("waiting", "working")
            ):
                return
            pending = run or self.store.get("request")
            if valid_record(pending):
                delay = min(delay, max(0, pending["deadline"] - time.time()))
            await asyncio.sleep(delay)

    async def hold(self, run: Mapping[str, object], *, stopped: bool = False) -> None:
        """Withdraw confirmation authority before cancelling a local turn."""
        self.store.set("run", dict(run, phase="stopped" if stopped else "needs_review"))
        if self._admitted is not None:
            key, _ = self._admitted
            await self.cancel_session_processing(key)
            self._admitted = None

    def recovery_record(self, damaged: object) -> Record | None:
        """Only reconstruct a missing hash from evidence recorded before the loss."""
        if (
            not isinstance(damaged, dict)
            or damaged.get("phase") != "working"
            or "fingerprint" in damaged
        ):
            return None
        original: object = (
            self._admitted[1] if self._admitted else self.store.get("confirmation")
        )
        if not valid_record(original) or original.get("phase") != "working":
            return None
        if damaged != {k: v for k, v in original.items() if k != "fingerprint"}:
            return None
        return original

    async def still_valid(self, run: Record) -> bool:
        try:
            current = binding(self.current_settings())
        except ValueError:
            current = None
        if (
            time.time() >= run["deadline"]
            or current != self.key
            or run["binding"] != self.key
        ):
            await self.hold(run)
            log.warning(
                "Linear pilot deadline expired or settings changed. Reconcile the conversation before proceeding."
            )
            return False
        return True

    async def poll(self) -> None:
        with (self.store.data_dir / "session.lock").open("ab") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            request: object = self.store.get("request")
            saved: object = self.store.get("run")
            if self._admitted is None and request is None and saved is None:
                return
            if (
                self._admitted is None
                and isinstance(saved, dict)
                and saved.get("phase")
                in (
                    "opening",
                    "planning",
                    "asking",
                    "finishing",
                    "needs_review",
                    "stopped",
                    "done",
                    "refused",
                )
            ):
                return

            repair = self.recovery_record(saved)
            candidate: object = repair or saved
            if self._admitted is not None and candidate != self._admitted[1]:
                # Cancel by the trusted handoff key even when disk identity is lost.
                await self.hold(self._admitted[1])
                return
            if candidate is None and valid_record(request) and "phase" not in request:
                pending = request
            elif valid_record(candidate) and candidate.get("phase") in (
                "waiting",
                "working",
            ):
                pending = candidate
                # Upgrade an in-progress pilot whose original request was retained.
                if request != "consumed":
                    self.store.set("request", "consumed")
            else:
                await self.hold(saved if isinstance(saved, dict) else {})
                log.error("Invalid Linear session record. Reconcile before restarting.")
                return
            if not await self.still_valid(pending):
                return
            if repair is not None:
                self._verified_digest = None
            token = get_scoped_secret("LINEAR_AGENT_TOKEN")
            if not isinstance(token, str) or not token.strip():
                self._verified_digest = None
                if pending.get("phase") == "working":
                    await self.hold(pending)
                    log.warning(
                        "Linear credential lost during work. Reconcile before restarting."
                    )
                return
            async with aiohttp.ClientSession() as http:
                api = Linear(http)
                digest = hashlib.sha256(token.encode()).digest()
                if self._verified_digest != digest:
                    self._verified_digest = None
                    cfg = self.settings
                    try:
                        verified = await api.verify(
                            token, cfg["workspace"], cfg["app"], cfg["issue"]
                        )
                    except ProtocolError:
                        if self._admitted is not None:
                            await self.hold(pending)
                        raise
                    if not verified:
                        await self.hold(pending)
                        log.error(
                            "Linear actor or issue mismatch. Reconcile before restarting."
                        )
                        return
                    self._verified_digest = digest
                    if not await self.still_valid(pending):
                        return
                if "phase" not in pending:
                    await self.start_conversation(api, token, pending)
                else:
                    await self.read_conversation(
                        api, token, pending, repairing=repair is not None
                    )

    async def start_conversation(
        self, api: Linear, token: str, request: Record
    ) -> None:
        cfg = self.settings
        # Persist intent before each remote effect. A lost response requires inspection.
        run: Record = {**request, "phase": "opening"}
        self.store.set("run", run)
        self.store.set("request", "consumed")
        sid = await api.start(token, cfg["issue"])
        run["session"] = sid
        run["phase"] = "planning"
        self.store.set("run", run)
        if not await self.still_valid(run):
            return
        await api.plan(token, sid, [(cfg["plan"], "inProgress")])
        self.store.set("run", dict(run, phase="asking"))
        if not await self.still_valid(run):
            return
        await api.publish(token, sid, "elicitation", cfg["question"])
        self.store.set("run", dict(run, phase="waiting"))

    async def prompts(self, api: Linear, token: str, sid: str) -> list[Prompt]:
        cfg = self.settings
        return await api.prompts(
            token,
            workspace=cfg["workspace"],
            app=cfg["app"],
            session=sid,
            issue=cfg["issue"],
            actor=cfg["operator"],
        )

    async def read_conversation(
        self, api: Linear, token: str, run: Record, *, repairing: bool
    ) -> None:
        cfg = self.settings
        sid = run["session"]
        prompts = await self.prompts(api, token, sid)
        if not await self.still_valid(run):
            return
        if not prompts:
            if run["phase"] == "working":
                await self.hold(run)
            return
        if any(p.stop for p in prompts):
            await self.hold(run, stopped=True)
            return
        if len(prompts) != 1:
            await self.hold(run)
            return
        prompt = prompts[0]
        fingerprint = hashlib.sha256(prompt.body.encode()).hexdigest()
        if run["phase"] == "working" and (
            run["prompt"] != prompt.id or run["fingerprint"] != fingerprint
        ):
            await self.hold(run)
            return
        key = Activity(cfg["workspace"], cfg["app"], sid, prompt.id)
        ledger = await asyncio.to_thread(Receipts, self.store.data_dir)

        if run["phase"] == "working" and key not in await asyncio.to_thread(
            ledger.unresolved
        ):
            await self.hold(run)
            return
        if repairing:
            self.store.set("run", run)

        if run["phase"] == "waiting":
            # The receipt owns admission. The gateway can return before a turn runs.
            def reserve() -> Evidence:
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
            admitted: object = self.store.get("run")
            if not valid_record(admitted) or admitted.get("phase") != "working":
                await self.hold(run)
                return
            context = (
                f"Linear issue {cfg['issue']}. Plan: {cfg['plan']}\nQuestion: {cfg['question']}\n"
                f"Only call linear_session_confirm after verifying this outcome: {cfg['outcome']}. "
                "Ordinary replies stay private."
            )
            source = self.build_source(
                chat_id=sid,
                chat_type="dm",
                user_id=cfg["operator"],
                message_id=prompt.id,
            )
            self._admitted = (build_session_key(source), admitted)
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
            if not await self.still_valid(run):
                return
            if latest != prompts:
                await self.hold(run)
                return
            await api.publish(token, sid, "response", cfg["outcome"])

            def verified() -> Evidence:
                return Evidence.COMPLETED

            await asyncio.to_thread(ledger.dispatch, key, verified, reconcile=verified)
            self.store.set("run", dict(run, phase="done"))
            self._admitted = None

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: str | None = None,
        metadata: dict[str, Any] | None = None,
        **kwargs: object,
    ) -> SendResult:
        # Model output, pairing notices and raw tool activity stay local.
        return SendResult(success=True)

    async def get_chat_info(self, chat_id: str) -> dict[str, str]:
        return {"name": "Linear session", "type": "dm"}
