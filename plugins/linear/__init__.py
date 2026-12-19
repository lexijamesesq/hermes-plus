"""Register Linear issue tools and steering."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hermes_cli.plugins_context import PluginContext


PLATFORM = "linearsessions"


def register(ctx: "PluginContext") -> None:
    if ctx.get_config("callback_port") is not None:
        from .released import register_callback

        register_callback(ctx)
        return

    from .work import register_work
    from .steering import register as register_steering

    register_work(ctx, register_steering(ctx))
