"""Validate records read from Hermes before resuming or confirming a turn."""

import re
from dataclasses import dataclass, field
from threading import Event
from typing import TYPE_CHECKING, Any, NotRequired, TypeGuard, TypedDict


if TYPE_CHECKING:
    from hermes_cli.plugins_state import PluginState


def read_state(store: "PluginState", key: str) -> Any:
    """A second read cannot tell us whether the first one failed."""
    try:
        return store.get(key)
    except (ValueError, RuntimeError):
        raise OSError("Linear profile state unreadable") from None


class Record(TypedDict):
    binding: str
    deadline: float
    phase: NotRequired[str]
    session: NotRequired[str]
    prompt: NotRequired[str]
    fingerprint: NotRequired[str]


def valid_record(value: object) -> TypeGuard[Record]:
    if not isinstance(value, dict):
        return False
    deadline = value.get("deadline")
    if (
        not isinstance(deadline, (int, float))
        or isinstance(deadline, bool)
        or not 0 < deadline < float("inf")
    ):
        return False
    for name in ("binding", "phase", "session", "prompt", "fingerprint"):
        if name in value and (
            not isinstance(value[name], str) or not value[name].strip()
        ):
            return False
    if not re.fullmatch("[0-9a-f]{64}", value.get("binding", "")):
        return False
    if value.get("phase") in ("waiting", "working") and "session" not in value:
        return False
    if value.get("phase") == "working":
        return (
            "prompt" in value
            and re.fullmatch("[0-9a-f]{64}", value.get("fingerprint", "")) is not None
        )
    return True


@dataclass
class Cancellation:
    """One pilot per profile. A delayed tool call cannot undo a local stop."""

    revoked: Event = field(default_factory=Event)
    pending: dict[str, object] | None = None
    warned: bool = False
    retry_at: float = 0
