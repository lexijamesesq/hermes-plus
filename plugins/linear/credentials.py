"""Resolve the profile's configured Linear credential outside the model turn."""

import asyncio
from collections.abc import Callable
from importlib.metadata import entry_points
from threading import Lock
from time import monotonic

from agent.secret_scope import serves_routed_profile
from gateway.platforms._shared import get_scoped_secret

from .client import AccessDenied


LOOKUP_SECONDS = 25


class Credentials:
    def __init__(self, name: object):
        self.static = name is None
        self.provider: Callable[[str | None], str] | None = None
        self._token = ""
        self._rejected: str | None = None
        self._worker = Lock()
        self._state = Lock()
        if isinstance(name, str) and name.strip():
            try:
                (entry,) = entry_points(
                    group="hermes_plus.linear_credentials", name=name
                )
                provider = entry.load()
                if callable(provider):
                    self.provider = provider
            except Exception:
                # Missing, duplicate or broken providers never select another identity.
                pass

    def available(self) -> bool:
        return not serves_routed_profile() and bool(self.provider or self.current)

    @property
    def current(self) -> str:
        if self.static:
            return get_scoped_secret("LINEAR_AGENT_TOKEN") or ""
        return self._token

    def reject(self, token: str) -> None:
        with self._state:
            if token == self._token:
                self._token = ""
                self._rejected = token

    def _resolve(self, deadline: float) -> str:
        # A timed-out synchronous provider can still be running. Never queue
        # another lookup behind it indefinitely or publish a late result.
        if not self._worker.acquire(timeout=max(0, deadline - monotonic())):
            raise TimeoutError
        try:
            if self.provider and monotonic() < deadline:
                token = self.provider(self._rejected)
                with self._state:
                    if (
                        monotonic() < deadline
                        and isinstance(token, str)
                        and token.strip()
                        and token != self._rejected
                    ):
                        self._token = token
                        self._rejected = None
                        return token
            raise AccessDenied("Linear credential unavailable")
        finally:
            self._worker.release()

    async def token(self) -> str:
        if self.static:
            return self.current
        try:
            async with asyncio.timeout(LOOKUP_SECONDS):
                return await asyncio.to_thread(
                    self._resolve, monotonic() + LOOKUP_SECONDS
                )
        except Exception:
            with self._state:
                self._token = ""
            raise AccessDenied("Linear credential unavailable") from None
