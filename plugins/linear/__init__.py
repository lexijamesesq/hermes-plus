"""Register Linear issue tools and steering."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hermes_cli.plugins_context import PluginContext


PLATFORM = "linearsessions"


def can_connect() -> bool:
    from agent.secret_scope import serves_routed_profile
    from gateway.platforms._shared import get_scoped_secret

    return not serves_routed_profile() and bool(get_scoped_secret("LINEAR_AGENT_TOKEN"))


def register(ctx: "PluginContext") -> None:
    from .work import register_work
    from .steering import register as register_steering

    register_work(ctx, register_steering(ctx))
