"""Profile-local Hermes API. Only the gateway supplies authentication."""

from typing import Any, cast

import requests
from gateway.platforms._shared import get_scoped_secret


def runs(
    path: str, body: dict[str, Any] | None = None, key: str | None = None
) -> dict[str, Any]:
    headers = {"Authorization": "Bearer " + get_scoped_secret("API_SERVER_KEY")}
    if key:
        headers["Idempotency-Key"] = key
    with requests.Session() as http:
        http.trust_env = False
        res = http.request(
            "GET" if body is None else "POST",
            "http://127.0.0.1:8642/v1/" + path,
            json=body,
            headers=headers,
            allow_redirects=False,
            timeout=8,
        )
        res.raise_for_status()
        return cast(dict[str, Any], res.json())
