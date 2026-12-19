import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

app = dict(id="app", app=True)
who = dict(id="owner", app=False)
at = "2026-12-18T21:00:00Z"
issue = dict(
    id="ticket",
    identifier="SYN-107",
    title="Release note: ownership unchanged",
    team={"id": "team"},
    delegate=None if os.environ["WALK_MODE"] in ("cron", "slack") else app,
    history={
        "nodes": []
        if os.environ["WALK_MODE"] in ("cron", "slack")
        else [dict(createdAt=at, actor=who, toDelegate=app)]
    },
)


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        q, v = b["query"], b["variables"]
        print(q.strip().splitlines()[0], v, flush=True)
        data: dict[str, Any] = dict(
            organization=dict(id="work"), viewer=app, issue=issue
        )
        if q.startswith("mutation"):
            field = q.split("{")[1].split("(")[0]
            data = {field: dict(success=True, agentSession=dict(id="opened"))}
            if field == "agentSessionUpdate" and set(v["input"]) - {"summary", "plan"}:
                self.send_error(400, "Unsupported AgentSessionUpdateInput field")
                return
            with open("outbound", "a") as f:
                print(json.dumps([field, v]), file=f)
        elif "session" in v:
            sid = v["session"]
            message = (
                json.loads(Path(v["activity"] + ".json").read_text())
                if "activity" in v
                else dict(signal=None, text="")
            )
            data.update(
                agentSession=dict(
                    id=sid, issue=issue, appUser=app, creator=who, createdAt=at
                ),
                agentActivity=dict(
                    id=v.get("activity"),
                    agentSession={"id": sid},
                    user=who,
                    promptAuthor=who,
                    signal=message["signal"],
                    content={
                        "__typename": "AgentActivityPromptContent",
                        "body": message["text"],
                    },
                ),
            )
        raw = json.dumps({"data": data}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


ThreadingHTTPServer(("127.0.0.1", 8908), Handler).serve_forever()
