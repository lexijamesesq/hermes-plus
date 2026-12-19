"""Register Linear issue tools and steering."""

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hermes_cli.plugins_context import PluginContext


PLATFORM = "linearsessions"


def register(ctx: "PluginContext") -> None:
    if ctx.get_config("callback_port") is not None:
        from .released import register_callback

        ctx.register_skill(
            "issue-pickup",
            Path(__file__).parent / "skills" / "issue-pickup" / "SKILL.md",
            "Hand an existing Linear issue to its own session when you take responsibility for the work.",
        )
        register_callback(ctx)
        return

    from .work import register_work
    from .steering import register as register_steering

    register_work(ctx, register_steering(ctx))
