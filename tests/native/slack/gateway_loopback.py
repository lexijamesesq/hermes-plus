"""Point the real Slack SDK at the fixture while leaving Bolt and Hermes intact."""

from collections.abc import Callable
from typing import Any, cast
from unittest.mock import patch

from slack_sdk.web.async_client import AsyncWebClient

_init = AsyncWebClient.__init__


def loopback(self: AsyncWebClient, *args: Any, **kwargs: Any) -> None:
    kwargs["base_url"] = "http://127.0.0.1:8999/api/"
    _init(self, *args, **kwargs)


if __name__ == "__main__":
    with patch.object(AsyncWebClient, "__init__", loopback):
        from hermes_cli.main import main

        raise SystemExit(cast(Callable[[], int | None], main)())
