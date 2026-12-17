"""Register Linear issue tools or the original offline fixture."""

import hashlib
import json
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from .state import Cancellation, read_state, valid_record
from .notice import validate_target

if TYPE_CHECKING:
    from gateway.config import PlatformConfig
    from hermes_cli.plugins_context import PluginContext
    from hermes_cli.plugins_state import PluginState
    from .adapter import Sessions

PLATFORM = "linearsessions"


def settings(ctx: "PluginContext") -> dict[str, str]:
    config = {
        k: ctx.get_config(k)
        for k in (
            "workspace",
            "app",
            "operator",
            "issue",
            "plan",
            "question",
            "outcome",
        )
    }
    if not all(isinstance(value, str) and value.strip() for value in config.values()):
        raise ValueError("Linear sessions require complete, nonempty settings")
    validate_target(ctx.get_config("recovery_target"))
    return config


def binding(config: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


def can_connect(store: "PluginState") -> bool:
    from agent.secret_scope import serves_routed_profile
    from gateway.platforms._shared import get_scoped_secret

    if serves_routed_profile():
        return False
    if get_scoped_secret("LINEAR_AGENT_TOKEN"):
        return True
    try:
        return bool(read_state(store, "run") or read_state(store, "request"))
    except OSError:
        # Let the listener report unreadable state and wait for recovery.
        # No provider request is possible without a credential.
        return True


def register(ctx: "PluginContext") -> None:
    if ctx.get_config("origins") is not None or ctx.get_config("issue") is None:
        from .work import register_work
        from .steering import register as register_steering

        register_work(ctx, register_steering(ctx))
        return

    from gateway.session_context import bound_session_env

    cancellation = Cancellation()

    def factory(config: "PlatformConfig") -> "Sessions":
        from .adapter import Sessions

        return Sessions(
            config,
            ctx.state,
            lambda: settings(ctx),
            validate_target(ctx.get_config("recovery_target")),
            cancellation,
        )

    def configured(config: "PlatformConfig") -> bool:
        return can_connect(ctx.state)

    ctx.register_platform(
        name=PLATFORM,
        label="Linear sessions",
        adapter_factory=factory,
        check_fn=lambda: True,
        allowed_users_env="LINEARSESSIONS_ALLOWED_USERS",
        is_connected=configured,
    )

    def request() -> bool:
        if bound_session_env("HERMES_CRON_SESSION") != "1":
            return False
        key = binding(settings(ctx))
        if ctx.state.get("run") or ctx.state.get("request"):
            return False
        ctx.state.set("request", {"binding": key, "deadline": time.time() + 86400})
        return True

    def confirm() -> bool:
        if cancellation.revoked.is_set():
            return False
        run = ctx.state.get("run") or {}
        config = settings(ctx)
        if (
            not valid_record(run)
            or run.get("phase") != "working"
            or run.get("binding") != binding(config)
            or time.time() >= run["deadline"]
        ):
            return False
        required = {
            "PLATFORM": PLATFORM,
            "CHAT_ID": run["session"],
            "USER_ID": config["operator"],
            "MESSAGE_ID": run["prompt"],
        }
        if any(
            bound_session_env("HERMES_SESSION_" + k) != v for k, v in required.items()
        ):
            return False
        ctx.state.set("confirmation", run)
        return True

    def tool(
        name: str, description: str, operation: Callable[[], bool], platform: str
    ) -> None:
        def handler(args: object, **kwargs: object) -> str:
            return json.dumps({"accepted": args == {} and operation()})

        ctx.register_tool(
            name=name,
            toolset="linear-start" if platform == "cron" else "linear-confirm",
            default_platforms=[platform],
            schema={
                "name": name,
                "description": description,
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            },
            handler=handler,
        )

    tool(
        "linear_session_start",
        "Request the configured Linear question after a scheduled finding. Acceptance means queued locally.",
        request,
        "cron",
    )
    tool(
        "linear_session_confirm",
        "Only after verifying the configured outcome, request publication of that exact statement to the originating Linear chat.",
        confirm,
        PLATFORM,
    )
