"""Resolve the profile's configured Linear credential outside the model turn."""

import asyncio
from collections.abc import Callable
from importlib.metadata import entry_points
from threading import Lock

from agent.secret_scope import serves_routed_profile
from gateway.platforms._shared import get_scoped_secret

from .client import ProtocolError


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

    def _resolve(self) -> str:
        # Tool calls and the gateway listener can run on different event loops.
        with self._worker:
            try:
                if self.provider:
                    token = self.provider(self._rejected)
                    with self._state:
                        if (
                            isinstance(token, str)
                            and token.strip()
                            and token != self._rejected
                        ):
                            self._token = token
                            self._rejected = None
                            return token
            except Exception:
                pass
            self._token = ""
            raise ProtocolError("Linear credential unavailable")

    async def token(self) -> str:
        if self.static:
            return self.current
        return await asyncio.to_thread(self._resolve)
