import json
import os
import time
import urllib.request as http
from typing import Any, cast
from urllib.error import HTTPError, URLError


def api(
    path: str, body: dict[str, Any] | None = None, key: str | None = None
) -> dict[str, Any]:
    headers = {
        "Authorization": "Bearer " + os.environ["API_SERVER_KEY"],
        "Content-Type": "application/json",
    }
    if key:
        headers["Idempotency-Key"] = key
    req = http.Request(
        "http://127.0.0.1:8642/v1/" + path,
        headers=headers,
        data=None if body is None else json.dumps(body).encode(),
    )
    try:
        with http.urlopen(req, timeout=10) as r:
            return cast(dict[str, Any], json.load(r))
    except HTTPError as e:
        print(e.code, e.read()[:480])
        raise


def ready() -> None:
    for _ in range(100):
        try:
            print("ready", str(api("capabilities"))[:230])
            break
        except URLError:
            time.sleep(0.25)
    else:
        raise TimeoutError("gateway")
