"""Private, single-issue Hermes platform. Only configured text leaves the profile."""

import asyncio
import fcntl
import sqlite3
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

from . import PLATFORM, binding, can_connect
from .client import AccessDenied, Linear, ProtocolError, Prompt, SessionClosed
from .notice import deliver, notice_due, notify
from .state import Cancellation, Record, read_state, valid_record
from .receipts import Receipts, Activity, Evidence

if TYPE_CHECKING:
    from hermes_cli.plugins_state import PluginState

log = logging.getLogger(__name__)
MAX_RECOVERY_WAIT = 300
# Hermes wraps failures to parse the existing state during set() in RuntimeError.
STATE_ERRORS = (OSError, ValueError, RuntimeError)


class HoldPending(Exception):
    """Leave the current poll without touching failed storage again."""


class StopRequest(MessageEvent):
    """Observe the gateway's public acceptance hook, not the text of its reply."""

    accepted = False

    def accept_interrupt(self) -> None:
        super().accept_interrupt()
        self.accepted = True


class Sessions(BasePlatformAdapter):
    def __init__(
        self,
        config: PlatformConfig,
        state: "PluginState",
        settings: Callable[[], dict[str, str]],
        recovery_target: str,
        cancellation: Cancellation,
    ) -> None:
        super().__init__(config, Platform(PLATFORM))
        self.store = state
        self.cancellation = cancellation
        self.recovery_target = recovery_target
        self.current_settings = settings
        self.settings = settings()
        self.key = binding(self.settings)
        self._verified_digest: bytes | None = None
        self._admitted: tuple[str, Record] | None = None
        self.listener: asyncio.Task[None] | None = None
        self._degraded = False

    DEGRADED_STATUS_CODE = "linear_notice_pending"
    DEGRADED_STATUS_MESSAGE = "Check Linear recovery delivery and profile storage."

    @property
    def send_path_degraded(self) -> bool:
        return self._degraded

    def _mark_degraded(self) -> None:
        self._write_runtime_status_safe(
            "linear_recovery",
            platform_state="retrying",
            needs_attention=True,
            error_code=self.DEGRADED_STATUS_CODE,
            error_message=self.DEGRADED_STATUS_MESSAGE,
        )

    def recovery_pending(self) -> bool:
        guard = self.cancellation
        if guard.pending is not None or guard.warned:
            return True
        run = read_state(self.store, "run")
        if isinstance(run, dict) and run.get("phase") in ("done", "stopped"):
            return False
        return read_state(self.store, "notice_sent") is not True and bool(
            guard.retry_at
            or read_state(self.store, "notice_after") is not None
            or (
                isinstance(run, dict)
                and run.get("phase") in ("opening", "needs_review", "refused")
            )
        )

    def report_health(self, pending: bool) -> None:
        if pending and self._degraded:
            # The earlier status write may have shared the storage outage.
            self._mark_degraded()
        elif pending != self._degraded:
            self._degraded = pending
            if pending:
                log.error(self.DEGRADED_STATUS_MESSAGE)
            self._mark_connected()

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if not can_connect(self.store):
            return False
        try:
            self._degraded = self.recovery_pending()
        except STATE_ERRORS:
            self._degraded = True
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
            _, admitted = self._admitted
            try:
                confirmed = read_state(self.store, "confirmation") == admitted
            except STATE_ERRORS:
                confirmed = False
            if not confirmed:
                with suppress(HoldPending):
                    await self.hold(admitted)
            else:
                # A durable confirmation can still be reconciled on restart.
                await self.interrupt_turn()
        self._mark_disconnected()

    async def listen(self) -> None:
        while True:
            try:
                await self.listen_until_idle()
                return
            except (OSError, sqlite3.Error):
                self.report_health(True)
                if self._admitted is not None:
                    with suppress(HoldPending):
                        await self.hold(self._admitted[1])
                await asyncio.sleep(30)
            except Exception:
                if self._admitted is not None:
                    with suppress(HoldPending):
                        await self.hold(self._admitted[1])
                self.poll_failed()
                return

    def poll_failed(self) -> None:
        log.error(
            "Linear session polling paused. Check the local state before restarting."
        )
        self._set_fatal_error("linear_poll", "Local session failure", retryable=False)

    async def listen_until_idle(self) -> None:
        while True:
            delay: float = 5
            try:
                await self.poll()
                if self.cancellation.pending is not None:
                    self.report_health(True)
                    await asyncio.sleep(30)
                    continue
                if (read_state(self.store, "run") or {}).get("phase") == "waiting":
                    delay = 30
            except ProtocolError as exc:
                log.warning(
                    "Linear session read or write failed. Check the binding and reconcile pending writes."
                )
                delay = 60 if isinstance(exc, AccessDenied) else exc.retry_delay()
            self.report_health(self.recovery_pending())
            stored = read_state(self.store, "run")
            run = self.recovery_record(stored) or stored
            if run is not None and (
                not valid_record(run) or run.get("phase") not in ("waiting", "working")
            ):
                if isinstance(run, dict) and run.get("phase") in ("done", "stopped"):
                    return
                if read_state(self.store, "notice_sent") is True:
                    return
                # Readback records govern provider calls independently of local checks.
                delay = 30
                if valid_record(run) and run["deadline"] > time.time():
                    delay = min(delay, max(0, run["deadline"] - time.time()))
                await asyncio.sleep(delay)
                continue
            pending = run or read_state(self.store, "request")
            if valid_record(pending):
                delay = min(delay, max(0, pending["deadline"] - time.time()))
            await asyncio.sleep(delay)

    async def hold(
        self, run: Mapping[str, object], *, stopped: bool = False, refused: bool = False
    ) -> None:
        """Withdraw confirmation authority before cancelling a local turn."""
        self.cancellation.revoked.set()
        # Never persist a quiet Stop until the gateway has accepted the request.
        self.cancellation.pending = dict(
            run, phase="refused" if refused else "needs_review"
        )
        try:
            self.store.set("run", self.cancellation.pending)
        except STATE_ERRORS:
            await self.interrupt_turn()
            await self.warn_unsaved()
            raise HoldPending from None
        accepted = await self.interrupt_turn()
        if stopped and accepted:
            try:
                self.store.set("run", dict(run, phase="stopped"))
            except STATE_ERRORS:
                await self.warn_unsaved()
                raise HoldPending from None
        self.cancellation.pending = None

    async def warn_unsaved(self) -> None:
        """Storage itself failed. Use the independent route without requiring a state write."""
        guard = self.cancellation
        if guard.warned or time.monotonic() < guard.retry_at:
            return
        guard.retry_at = time.monotonic() + 300
        log.error(
            "Linear hold could not be saved. Check the original work and profile storage."
        )
        guard.warned = await asyncio.to_thread(
            deliver,
            self.recovery_target,
            "Hermes could not save the Linear stop or hold. Work may still be running. "
            "Check the original turn and profile storage before restarting.",
        )

    async def interrupt_turn(self) -> bool:
        """Stop the gateway-owned worker as well as the adapter's waiting task."""
        if self._admitted is None:
            return True
        key, admitted = self._admitted
        try:
            if self.gateway_runner is not None:
                # Only the original admission supplies identity. Never interpret a reply as a command.
                message_id = "stop-" + admitted["prompt"]
                source = self.build_source(
                    chat_id=admitted["session"],
                    chat_type="dm",
                    user_id=self.settings["operator"],
                    message_id=message_id,
                )
                if build_session_key(source) != key:
                    raise RuntimeError("Linear cancellation identity changed")
                request = StopRequest(
                    text="/stop",
                    source=source,
                    message_id=message_id,
                    allow_gateway_control=True,
                )
                await self.handle_message(request)
                return request.accepted
            return True
        finally:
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
            self._admitted[1]
            if self._admitted
            else read_state(self.store, "confirmation")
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
        with (
            suppress(HoldPending),
            (self.store.data_dir / "session.lock").open("ab") as lock,
        ):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            guard = self.cancellation
            if guard.warned and guard.pending is None:
                try:
                    self.store.set("notice_sent", True)
                    guard.warned = False
                except STATE_ERRORS:
                    log.error(
                        "Unable to persist recovery delivery. Retrying the receipt."
                    )
                return
            if guard.pending is not None:
                try:
                    self.store.set("run", guard.pending)
                    if guard.warned:
                        self.store.set("notice_sent", True)
                        guard.warned = False
                    elif time.monotonic() < guard.retry_at:
                        self.store.set(
                            "notice_after",
                            time.time() + guard.retry_at - time.monotonic(),
                        )
                    guard.pending = None
                except STATE_ERRORS:
                    await self.warn_unsaved()
                    return
            run = read_state(self.store, "run")
            if isinstance(run, dict) and run.get("phase") in (
                "opening",
                "planning",
                "completing",
                "asking",
                "finishing",
                "needs_review",
                "refused",
            ):
                if read_state(self.store, "notice_sent") is True:
                    return
                phase = run["phase"]
                if phase in (
                    "planning",
                    "completing",
                    "asking",
                    "finishing",
                ) and valid_record(run):
                    if await self.resolve_or_wait(run):
                        return
                if self._admitted is not None:
                    if phase == "finishing":
                        # Retain evidence for read-only settlement if delivery fails.
                        self.cancellation.revoked.set()
                        await self.interrupt_turn()
                    else:
                        await self.hold(run)
                await notify(self.store, self.recovery_target, phase, guard)
                return
            try:
                await self.advance()
            except SessionClosed:
                await self.hold(run, stopped=True)
                return
            except ProtocolError as error:
                # A failed mutation may already have consumed the request.
                pending = (
                    run
                    if isinstance(error, AccessDenied) and run
                    else read_state(self.store, "run")
                    or read_state(self.store, "request")
                )
                # Withdrawal must take priority over writing a retry timestamp.
                if not (
                    isinstance(error, AccessDenied)
                    and valid_record(pending)
                    and await self.access_lost(pending)
                ):
                    if (
                        error.retry_after
                        and valid_record(pending)
                        and pending.get("phase") != "opening"
                    ):
                        try:
                            self.defer_provider(pending, error.retry_delay())
                        except STATE_ERRORS:
                            await self.hold(pending)
                            return
                    raise
            held = read_state(self.store, "run")
            if isinstance(held, dict) and held.get("phase") in (
                "needs_review",
                "refused",
            ):
                await notify(self.store, self.recovery_target, held["phase"], guard)

    def defer_provider(self, pending: Record, wait: int) -> None:
        phase = pending.get("phase")
        if phase in ("planning", "asking", "completing", "finishing"):
            self.store.set(
                "readback",
                {
                    "phase": phase,
                    "next": time.time() + wait,
                    "count": 3 if wait > MAX_RECOVERY_WAIT else 0,
                },
            )
        else:
            self.store.set("provider_after", time.time() + wait)

    def provider_delayed(self) -> bool:
        after = read_state(self.store, "provider_after")
        return isinstance(after, (float, int)) and time.time() < after

    async def access_lost(self, pending: Record) -> bool:
        """Allow credentials to return while idle. Interrupt active work immediately."""
        self._verified_digest = None
        if pending.get("phase") != "working":
            now = time.time()
            first = read_state(self.store, "access_lost")
            if first is None:
                try:
                    self.store.set("access_lost", now)
                except STATE_ERRORS:
                    await self.hold(pending)
                    return True
                return False
            if isinstance(first, (int, float)) and 0 <= now - first < 120:
                return False
        await self.hold(pending, refused=True)
        return True

    async def resolve_or_wait(self, run: Record) -> bool:
        """After three reads, recheck a final result only when another notice is due."""
        now = time.time()
        if not await self.still_valid(run):
            return False
        phase = run["phase"]
        previous = read_state(self.store, "readback")
        count = 0
        if isinstance(previous, dict) and previous.get("phase") == phase:
            retries, next_check = previous.get("count"), previous.get("next")
            if (
                type(retries) is not int
                or not 0 <= retries <= 3
                or not isinstance(next_check, (int, float))
            ):
                return False
            count = retries
            if count == 3:
                if (
                    phase != "finishing"
                    or not notice_due(self.store, self.cancellation, retry_only=True)
                    or now < next_check
                ):
                    return False
            if now < next_check:
                return True
        if self.provider_delayed():
            return True
        delay = 60
        try:
            if await self.reconcile_write(run):
                return True
        except SessionClosed:
            # Withdrawal does not prove what happened to an earlier publication.
            await self.hold(run)
            return False
        except ProtocolError as error:
            delay = error.retry_delay()
        # A verified plan can lead to a new, independently uncertain publication.
        current = read_state(self.store, "run")
        next_phase = current.get("phase") if isinstance(current, dict) else None
        if next_phase != phase:
            if (phase, next_phase) not in (
                ("planning", "asking"),
                ("completing", "finishing"),
            ):
                return False
            count = 0
        else:
            count = min(count + 1, 3)
        if delay > MAX_RECOVERY_WAIT:
            count = 3
        try:
            self.store.set(
                "readback",
                {"phase": next_phase, "count": count, "next": time.time() + delay},
            )
        except STATE_ERRORS:
            await self.hold(current if valid_record(current) else run)
            return False
        return count < 3

    async def reconcile_write(self, run: Record) -> bool:
        """Use Linear's activity record to settle an interrupted publication, never resend it."""
        cfg = self.settings
        token = get_scoped_secret("LINEAR_AGENT_TOKEN")
        sid = run.get("session")
        if (
            not sid
            or not isinstance(token, str)
            or not token
            or not await self.still_valid(run)
        ):
            return False
        phase = run["phase"]
        plan_status = {"planning": "inProgress", "completing": "completed"}.get(phase)
        finishing = phase in ("finishing", "completing")
        if finishing:
            confirmation = read_state(self.store, "confirmation")
            if (
                not valid_record(confirmation)
                or confirmation.get("phase") != "working"
                or dict(confirmation, phase=phase) != run
            ):
                return False
        async with aiohttp.ClientSession() as http:
            api = Linear(http)
            if not await api.verify(token, cfg["workspace"], cfg["app"], cfg["issue"]):
                return False
            found = await api.matches_write(
                token,
                sid,
                workspace=cfg["workspace"],
                issue=cfg["issue"],
                app=cfg["app"],
                kind="response" if finishing else "elicitation",
                body=cfg["plan"]
                if plan_status
                else cfg["outcome"]
                if finishing
                else cfg["question"],
                plan_status=plan_status,
            )
            if not found or not await self.still_valid(run):
                return False
            if phase == "planning":
                prompts = await self.prompts(api, token, sid)
                if prompts:
                    await self.hold(run, stopped=any(p.stop for p in prompts))
                    return True
                await self.ask(api, token, run)
            elif phase == "completing":
                # Revalidate the original prompt, deadline and pending receipt before publishing.
                working = run.copy()
                working["phase"] = "working"
                await self.read_conversation(
                    api, token, working, repairing=False, plan_complete=True
                )
            elif phase == "finishing":
                key = Activity(cfg["workspace"], cfg["app"], sid, run["prompt"])
                ledger = await asyncio.to_thread(Receipts, self.store.data_dir)
                await self.finish(ledger, key, run)
            else:
                self.store.set("run", dict(run, phase="waiting"))
            return True

    async def advance(self) -> None:
        request: object = read_state(self.store, "request")
        saved: object = read_state(self.store, "run")
        if self._admitted is None and request is None and saved is None:
            return
        if (
            self._admitted is None
            and isinstance(saved, dict)
            and saved.get("phase") in ("stopped", "done")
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
            await self.access_lost(pending)
            return
        if self.provider_delayed():
            if read_state(self.store, "access_lost") is not None:
                await self.access_lost(pending)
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
                except AccessDenied:
                    raise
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

            if read_state(self.store, "access_lost") is not None:
                current = read_state(self.store, "run")
                if valid_record(current) and current.get("phase") in (
                    "waiting",
                    "working",
                ):
                    try:
                        self.store.set("access_lost", None)
                    except STATE_ERRORS:
                        await self.hold(current)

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
        await self.ask(api, token, run)

    async def ask(self, api: Linear, token: str, run: Record) -> None:
        self.store.set("run", dict(run, phase="asking"))
        if not await self.still_valid(run):
            return
        await api.publish(
            token, run["session"], "elicitation", self.settings["question"]
        )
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
        self,
        api: Linear,
        token: str,
        run: Record,
        *,
        repairing: bool,
        plan_complete: bool = False,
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
            admitted: object = read_state(self.store, "run")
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
        elif read_state(self.store, "confirmation") == run:
            if not plan_complete:
                self.store.set("run", dict(run, phase="completing"))
                await api.plan(token, sid, [(cfg["plan"], "completed")])
                # A Stop or correction can arrive during the plan mutation.
                latest = await self.prompts(api, token, sid)
                if not await self.still_valid(run):
                    return
                if latest != prompts:
                    await self.hold(run, stopped=any(p.stop for p in latest))
                    return
            self.store.set("run", dict(run, phase="finishing"))
            await api.publish(token, sid, "response", cfg["outcome"])

            await self.finish(ledger, key, run)

    async def finish(self, ledger: Receipts, key: Activity, run: Record) -> None:
        def verified() -> Evidence:
            return Evidence.COMPLETED

        # Linear confirmed delivery. A local failure must retain the finishing
        # record for read-only reconciliation, never turn it into a new hold.
        self._admitted = None
        await asyncio.to_thread(ledger.dispatch, key, verified, reconcile=verified)
        if not await asyncio.to_thread(ledger.settled, key):
            raise BlockingIOError("Linear receipt settlement pending")
        try:
            self.store.set("run", dict(run, phase="done"))
        except STATE_ERRORS:
            raise OSError("Unable to persist Linear completion") from None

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
