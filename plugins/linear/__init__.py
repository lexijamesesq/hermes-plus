from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hermes_cli.plugins_context import PluginContext


def register(ctx: "PluginContext") -> None:
    from .entry import register_entry, register_progress
    from .service import Service
    from .platform import register_platform

    service = Service(ctx)
    register_entry(ctx, service.submit)
    register_progress(ctx, service)
    register_platform(ctx, service)
