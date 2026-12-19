import json
import os
import subprocess
import time
from typing import Any, cast


def peer(*args: str) -> dict[str, Any]:
    env = {**os.environ, "HOME": "/tmp/lab", "HERMES_HOME": "/tmp/lab/.hermes"}
    output = subprocess.check_output(
        ["hermes", "peer", *args, "--json"], text=True, env=env
    )
    return cast(dict[str, Any], json.loads(output))


run = peer(
    "run",
    "specialist",
    "--idempotency-key",
    "fixture-syn-107-specialist",
    "SPECIALIST SYN-107. Read the scoped evidence file and report only the finding.",
)
for _ in range(80):
    state = peer("status", "specialist", run["run_id"])
    if state["status"] not in {"started", "queued", "running", "pending"}:
        print(json.dumps(state))
        if state[
            "status"
        ] != "completed" or "SYN-107 specialist verified source-734" not in str(state):
            raise SystemExit("Specialist did not return the evidence")
        break
    time.sleep(0.25)
else:
    raise SystemExit("Specialist timed out")
