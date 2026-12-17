"""Last-resort delivery to a configured operator route via the Hermes CLI."""

import asyncio
import json
import logging
import os
import re
import subprocess
import time
from typing import TYPE_CHECKING

from .state import read_state


log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from hermes_cli.plugins_state import PluginState
    from .state import Cancellation


def validate_target(target: object) -> str:
    if (
        not isinstance(target, str)
        or not re.fullmatch(r"[a-z][a-z0-9_-]*:[A-Za-z0-9_-]+", target)
        or target.startswith("linearsessions:")
    ):
        raise ValueError("Set recovery_target to an independent platform:chat_id")
    return target


def deliver(target: str, text: str) -> bool:
    """A zero exit can also mean that Hermes deliberately skipped delivery."""
    from agent.secret_scope import serves_routed_profile
    from hermes_constants import get_hermes_home

    if serves_routed_profile():
        return False
    env = {
        name: os.environ[name]
        for name in ("HOME", "PATH", "LANG")
        if name in os.environ
    }
    env["HERMES_HOME"] = str(get_hermes_home())
    try:
        result = subprocess.run(
            ["hermes", "send", "--json", "--to", validate_target(target)],
            env=env,
            input=text,
            text=True,
            capture_output=True,
            timeout=30,
        )
        payload = json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        log.warning("Linear recovery notice timed out. Delivery is unknown.")
        return False
    except (OSError, ValueError):
        log.warning("Linear recovery notice lacked a usable delivery receipt.")
        return False
    accepted = (
        result.returncode == 0
        and isinstance(payload, dict)
        and payload.get("success") is True
        and not payload.get("error")
        and not payload.get("skipped")
        and not payload.get("partial_success")
    )
    if not accepted:
        log.warning("Hermes did not confirm the Linear recovery notice.")
    return accepted


def notice_due(
    store: "PluginState", guard: "Cancellation", *, retry_only: bool
) -> bool:
    """Use the same retry clock for settlement and delivery."""
    if guard.retry_at:
        return time.monotonic() >= guard.retry_at
    until = read_state(store, "notice_after")
    if not isinstance(until, (float, int)):
        return not retry_only
    now = time.time()
    return not now < until <= now + 300


async def notify(
    store: "PluginState", target: str, phase: str, guard: "Cancellation"
) -> bool:
    """Called under the profile lock. One conversation per disposable profile."""
    if read_state(store, "notice_sent") is True:
        return True
    if not notice_due(store, guard, retry_only=False):
        return False
    reason = {
        "refused": "Linear access could not be restored. Check the app grant and credentials.",
        "opening": "Linear did not confirm whether the session opened.",
        "planning": "The plan update could not be verified.",
        "completing": "Linear did not confirm the plan completion update.",
        "asking": "Delivery of the question could not be verified.",
        "finishing": "The published result could not be verified.",
    }.get(phase, "The turn could no longer be verified.")
    message = (
        f"The Linear pilot needs review. Work may still be running. {reason} "
        "Check the issue history and the original Hermes turn before restarting. "
        "Do not repeat an action whose outcome is unknown."
    )
    try:
        store.set("notice_after", time.time() + 300)
        guard.retry_at = 0
    except (OSError, ValueError, RuntimeError):
        log.error("Unable to save recovery retry time. Using local timer.")
        guard.retry_at = time.monotonic() + 300
    if await asyncio.to_thread(deliver, target, message):
        try:
            store.set("notice_sent", True)
        except (OSError, ValueError, RuntimeError):
            log.error("Recovery delivered. Receipt persistence pending.")
            guard.warned = True
        return True
    return False
