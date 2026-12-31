# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A channel for a test's project, as a pack would add one: the trigger `inbox`, which starts a run for a message over HTTP
and takes the answers to its questions, and the reply `outbox`. What either tells the person is a line of outbox.jsonl
(read with `outbox`): {"kind": "send", "ask", "failed", "progress" or "notify", "reply_to", ...}.
"""
import json
from pathlib import Path

INBOX_TOML = """
[node]
name = "inbox"
kind = "trigger"
version = "0.1.0"
description = "Takes messages and answers over HTTP"
entry = "node.py:routes"

[[field]]
key = "token"
kind = "string"
default = ""

[[field]]
key = "port"
kind = "number"
"""

INBOX_PY = """
import json

from modulus.core.nodes import HttpResponse


def _write(ctx, kind, reply_to, **entry):
    with open(ctx.path("outbox.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"kind": kind, "reply_to": reply_to, **entry}) + "\\n")


def routes(config, ctx):
    def post(request):
        if config["token"] and request.headers.get("x-token") != config["token"]:
            return HttpResponse(401, "bad token")
        body = request.json()
        return {"accepted": ctx.start_run(body["text"], reply_to={"chat": body.get("chat", body["text"])})}

    def answer(request):
        body = request.json()
        try:
            return {"resumed": ctx.resume_waiting(body["wait_key"], body["answer"])}
        except KeyError:
            return HttpResponse(404, "no such question")

    def runs(request):
        return {"runs": ctx.runs()}

    return [("POST", "/messages", post), ("POST", "/answer", answer), ("GET", "/runs", runs)]


def progress(reply_to, event, config, ctx):
    if event.get("event") == "step":
        _write(ctx, "progress", reply_to, step=event.get("step"))


def ask(reply_to, question, choices, wait_key, config, ctx):
    _write(ctx, "ask", reply_to, question=question, choices=choices, wait_key=wait_key)


def failed(reply_to, error, config, ctx):
    _write(ctx, "failed", reply_to, error=error)


def notify(reply_to, text, config, ctx):
    _write(ctx, "notify", reply_to, text=text)
"""

OUTBOX_TOML = """
[node]
name = "outbox"
kind = "reply"
version = "0.1.0"
description = "Writes what it gets to outbox.jsonl"
entry = "node.py:send"

[[field]]
key = "label"
kind = "string"
default = ""
"""

OUTBOX_PY = """
import json


def send(reply_to, message, config, ctx):
    with open(ctx.path("outbox.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"kind": "send", "label": config["label"], "reply_to": reply_to, "message": message}) + "\\n")
"""

# The files of the two node types, for write_files
CHANNEL = {"nodes/inbox/node.toml": INBOX_TOML, "nodes/inbox/node.py": INBOX_PY,
           "nodes/outbox/node.toml": OUTBOX_TOML, "nodes/outbox/node.py": OUTBOX_PY}


def outbox(root: Path, kind: str | None = None) -> list[dict]:
    """What the project's channel told the person, in order: all of it, or only what is of this kind."""
    path = root / "outbox.jsonl"
    lines = path.read_text().splitlines() if path.exists() else []
    return [entry for line in lines if kind in (None, (entry := json.loads(line))["kind"])]
