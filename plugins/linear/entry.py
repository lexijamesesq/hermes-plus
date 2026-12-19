"""Native issue pickup entry point for Slack and scheduled Hermes turns."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, cast

from gateway.session_context import bound_session_env


if TYPE_CHECKING:
    from cron.execution_identity import CronExecution
    from hermes_cli.plugins_context import PluginContext

    from .service import Service

Submit = Callable[[str, str, str, list[str], dict[str, str]], Awaitable[dict[str, Any]]]


def _origin(ctx: PluginContext) -> dict[str, str] | None:
    execution: CronExecution | None = ctx.current_cron_execution()
    if execution is not None:
        session_id = bound_session_env("HERMES_SESSION_ID")
        if not session_id:
            return None
        return {
            "platform": "cron",
            "chat_id": "",
            "thread_id": "",
            "session_id": session_id,
            "user_id": "",
            "job_id": execution.job_id,
            "execution_id": execution.execution_id,
        }

    platform = bound_session_env("HERMES_SESSION_PLATFORM")
    chat_id = bound_session_env("HERMES_SESSION_CHAT_ID")
    message_id = bound_session_env("HERMES_SESSION_MESSAGE_ID")
    thread_id = bound_session_env("HERMES_SESSION_THREAD_ID") or message_id
    session_id = bound_session_env("HERMES_SESSION_ID")
    user_id = bound_session_env("HERMES_SESSION_ACTOR_ID")
    workspace = bound_session_env("HERMES_SESSION_SCOPE_ID")
    if (
        platform != "slack"
        or bound_session_env("HERMES_SESSION_CHAT_TYPE") != "dm"
        or not all((workspace, chat_id, thread_id, session_id, user_id))
        or not chat_id.startswith("D")
    ):
        return None
    return {
        "platform": platform,
        "workspace": workspace,
        "chat_id": chat_id,
        "thread_id": thread_id,
        "session_id": session_id,
        "user_id": user_id,
        "message_id": message_id,
    }


async def _pickup(
    ctx: PluginContext, submit: Submit, args: dict[str, Any], **kwargs: object
) -> str:
    origin = _origin(ctx)
    if origin is None:
        return json.dumps(
            {
                "success": False,
                "error": "Issue pickup requires a bound Slack or scheduled turn.",
            }
        )
    fields = ("issue_id", "finding", "title", "plan")
    if (
        set(args) != set(fields)
        or any(
            not isinstance(args[field], str) or not args[field].strip()
            for field in fields[:3]
        )
        or not isinstance(args["plan"], list)
        or not args["plan"]
        or any(not isinstance(step, str) or not step.strip() for step in args["plan"])
    ):
        return json.dumps(
            {
                "success": False,
                "error": "Provide an issue ID, finding, title, and a list of plan steps.",
            }
        )
    result = await submit(
        args["issue_id"], args["finding"], args["title"], args["plan"], origin
    )
    return json.dumps(result)


def register_entry(ctx: PluginContext, submit: Submit) -> None:
    from functools import partial

    ctx.register_tool(
        name="issue_pickup",
        toolset="issue_entry",
        handler=partial(_pickup, ctx, submit),
        is_async=True,
        default_platforms=["slack", "cron"],
        schema={
            "name": "issue_pickup",
            "description": (
                "Submit a discovered issue for ordinary work. The finding, title, and plan "
                "are published to Linear and visible to people who can access the issue. "
                "Use a public-safe summary and keep secrets and private context local. "
                "Return the receipt in the current reply."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "issue_id": {"type": "string"},
                    "finding": {
                        "type": "string",
                        "description": (
                            "A finding safe to publish to Linear. Omit secrets, private "
                            "Slack or routine content, and raw tool output."
                        ),
                    },
                    "title": {"type": "string"},
                    "plan": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["issue_id", "finding", "title", "plan"],
                "additionalProperties": False,
            },
        },
    )


def return_to_slack(origin: dict[str, str], message: str) -> str:
    """Use Hermes' native send surface and the captured Slack reply target."""
    from gateway.outbound.send import send_message_tool

    if (
        origin["platform"] != "slack"
        or not origin["chat_id"]
        or not origin["thread_id"]
    ):
        raise ValueError("An original Slack conversation and thread are required.")
    target = f"slack:{origin['chat_id']}:{origin['thread_id']}"
    send = cast(Callable[[dict[str, str]], str], send_message_tool)
    result = send({"target": target, "message": message})
    try:
        receipt = json.loads(result)
    except (TypeError, ValueError):
        receipt = None
    if (
        not isinstance(receipt, dict)
        or receipt.get("success") is not True
        or receipt.get("error")
    ):
        raise ValueError("Slack did not confirm delivery.")
    return result


def register_progress(ctx: PluginContext, service: Service) -> None:
    def report(args: dict[str, Any], **kwargs: object) -> str:
        if bound_session_env("HERMES_SESSION_PLATFORM") != "api_server":
            return json.dumps({"success": False})
        session = bound_session_env("HERMES_SESSION_ID")
        return json.dumps(service.progress(session, args))

    ctx.register_tool(
        name="issue_update",
        toolset="issue_status",
        handler=report,
        default_platforms=["api_server"],
        schema={
            "name": "issue_update",
            "description": (
                "Share a decision, progress or blocker and replace the current issue checklist. "
                "The title, summary, and plan are published to Linear and visible to people "
                "who can access the issue. Keep secrets, raw tool output, and private context local."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Name the work in Linear.",
                    },
                    "summary": {"type": "string"},
                    "plan": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "content": {"type": "string"},
                                "status": {
                                    "type": "string",
                                    "enum": [
                                        "pending",
                                        "inProgress",
                                        "completed",
                                        "canceled",
                                    ],
                                },
                            },
                            "required": ["content", "status"],
                        },
                    },
                },
                "required": ["summary", "plan"],
            },
        },
    )
