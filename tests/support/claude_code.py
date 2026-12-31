# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Stand-ins for Claude Code: the `claude` program, which says what a test wrote down and logs how it was
started, and the inbox of a session of it."""
import json
import os
import socket
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from modulus.core.resources.llm.claude_code_llm import ClaudeCodeLLM, _the_server
from modulus.core.resources.provider.claude_code_provider import ClaudeCodeProvider

# The stand-in: follows the steps in $FAKE_CLAUDE_STEPS (one list per run, by run number), logs what it got
PROGRAM = r'''
import json, os, sys, threading, urllib.request, uuid
args = sys.argv[1:]
if args == ["auth", "status"]:
    open(os.environ["FAKE_CLAUDE_LOG"] + ".auth", "a").write("asked\n")
    print(os.environ["FAKE_CLAUDE_AUTH"])
    sys.exit(0)
if "--no-session-persistence" in args:    # asked about the plan's limits: what it prints, or "hang"
    open(os.environ["FAKE_CLAUDE_LOG"] + ".usage", "a").write(sys.stdin.readline())
    if os.environ["FAKE_CLAUDE_USAGE"] == "hang":
        sys.stdin.read()
    print(os.environ["FAKE_CLAUDE_USAGE"], flush=True)
    sys.exit(0)
log = os.environ["FAKE_CLAUDE_LOG"]
partial = "--include-partial-messages" in args
if partial and os.environ.get("FAKE_CLAUDE_OLD"):    # one from before the flag
    open(log + ".refused", "a").write("refused\n")
    print("error: unknown option '--include-partial-messages'", file=sys.stderr)
    sys.exit(1)
runs = [json.loads(l) for l in open(log)] if os.path.exists(log) else []
steps = json.load(open(os.environ["FAKE_CLAUDE_STEPS"]))[len(runs)]
raw = sys.stdin.read()
entry = {"args": args, "prompt": raw, "results": [], "images": 0}
if "--input-format" in args:
    content = json.loads(raw.splitlines()[0])["message"]["content"]
    entry["images"] = sum(1 for b in content if b["type"] == "image")
    entry["prompt"] = "".join(b.get("text", "") for b in content if b["type"] == "text")
# Sessions are kept by the folder they ran in, as Claude Code does; a resumed one goes on under a new id when forked
known = open("sessions").read().split() if os.path.exists("sessions") else []
if "--resume" in args:
    resumed = args[args.index("--resume") + 1]
    if resumed not in known:
        open(log, "a").write(json.dumps(entry) + "\n")
        if steps and steps[0].get("unknown") == "result":
            print(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True,
                              "session_id": str(uuid.uuid4())}), flush=True)
        print(f"No conversation found with session ID: {resumed}", file=sys.stderr)
        sys.exit(1)
    session = str(uuid.uuid4()) if "--fork-session" in args else resumed
else:
    session = args[args.index("--session-id") + 1] if "--session-id" in args else str(uuid.uuid4())
entry["session"] = session
if "--no-session-persistence" not in args:
    open("sessions", "a").write(session + "\n")
server = json.load(open(args[args.index("--mcp-config") + 1]))["mcpServers"]["modulus"]
url = server["url"]
entry["window"] = os.environ.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW")
entry["ttl"] = os.environ.get("CLAUDE_CODE_PROMPT_CACHE_TTL")
entry["tool_limits"] = [os.environ.get("MCP_TOOL_TIMEOUT"), server.get("timeout")]
model = args[args.index("--model") + 1]

def rpc(method, params, id=1):
    body = json.dumps({"jsonrpc": "2.0", "id": id, "method": method, "params": params}).encode()
    request = urllib.request.Request(url, body, {"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(request, timeout=60))

def emit(event):
    # The adapter kills this process once it reads a result, so the run is logged before that
    if event["type"] == "result":
        open(log, "a").write(json.dumps(entry) + "\n")
    print(json.dumps(event), flush=True)

def stream(event):
    emit({"type": "stream_event", "event": event, "session_id": session, "parent_tool_use_id": None})

def say(id, block, usage, chunks=None, last=True):
    # One content block as Claude Code sends it: its partial messages, then the block whole, then its stop event
    streamed = partial and block["type"] in ("text", "thinking") and chunks != []
    if streamed:
        kind = block["type"]
        text = block[kind]
        stream({"type": "content_block_start", "index": 0, "content_block": {"type": kind, kind: ""}})
        for chunk in chunks or [text[:3], text[3:]]:
            stream({"type": "content_block_delta", "index": 0, "delta": {"type": kind + "_delta", kind: chunk}})
    if last:
        emit({"type": "assistant", "message": {"id": id, "model": model, "content": [block], "usage": usage}})
        if streamed:
            stream({"type": "content_block_stop", "index": 0})

def begin(id):
    if partial:
        stream({"type": "message_start", "message": {"id": id, "model": model, "content": [], "usage": {}}})

emit({"type": "system", "subtype": "init", "model": model, "session_id": session,
      "apiKeySource": os.environ["FAKE_CLAUDE_KEY_SOURCE"]})
rpc("initialize", {"protocolVersion": "2025-06-18"})
listed = rpc("tools/list", {})["result"]["tools"]
entry["tools"] = [t["name"] for t in listed]
entry["schemas"] = {t["name"]: t["inputSchema"] for t in listed}
for n, step in enumerate(steps):
    usage = {"input_tokens": 10, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 100, "output_tokens": 20}
    if "signin" in step:
        emit({"type": "result", "subtype": "success", "is_error": True, "result": "Invalid API key · Please run /login"})
        sys.exit(1)
    if "raw" in step:    # events as given
        for event in step["raw"]:
            emit(event)
        if step.get("die"):
            open(log, "a").write(json.dumps(entry) + "\n")
            sys.exit(1)
        continue
    if "limit" in step:
        emit({"type": "rate_limit_event", "rate_limit_info": step["limit"], "session_id": session})
    elif "outputs" in step:    # one reply whose calls run one after the other: each block repeats its usage, with these output tokens
        begin(f"m{n}")
        for i, (c, output) in enumerate(zip(step["call"], step["outputs"], strict=True)):
            say(f"m{n}", {"type": "tool_use", "id": f"u{n}{i}", "name": "mcp__modulus__" + c["name"], "input": c["arguments"]},
                {**usage, "output_tokens": output})
            done = rpc("tools/call", {"name": c["name"], "arguments": c["arguments"]}, id=10 + i)["result"]
            entry["results"].append([done["content"][0]["text"]])
    elif "call" in step:
        uses = [{"type": "tool_use", "id": f"u{n}{i}", "name": "mcp__modulus__" + c["name"], "input": c["arguments"]}
                for i, c in enumerate(step["call"])]
        # A call's blocks come in separate events with the same usage: counted once
        begin(f"m{n}")
        for block in [{"type": "thinking", "thinking": f"Hm {n}"}] * bool(step.get("think")) + [
                {"type": "text", "text": f"Step {n}."}] + uses:
            say(f"m{n}", block, usage)
        results = [None] * len(step["call"])
        def call(i, c):
            results[i] = rpc("tools/call", {"name": c["name"], "arguments": c["arguments"]}, id=10 + i)["result"]
        threads = [threading.Thread(target=call, args=(i, c)) for i, c in enumerate(step["call"])]
        [t.start() for t in threads]
        [t.join() for t in threads]
        entry["results"].append([r["content"][0]["text"] for r in results])
        entry.setdefault("result_images", []).append(sum(1 for r in results for c in r["content"] if c["type"] == "image"))
    else:
        begin(f"m{n}")
        if "cut" in step:    # the connection dropped, and the answer comes again as another message
            say(f"m{n}", {"type": "text", "text": ""}, usage, [step["cut"]], last=False)
            begin(f"m{n}b")
        say(f"m{n}b" if "cut" in step else f"m{n}", {"type": "text", "text": step["answer"]}, usage, step.get("chunks"))
        emit({"type": "result", "subtype": "success", "is_error": False, "result": step["answer"], "total_cost_usd": 0.01,
              "session_id": session, **({"usage": step["total"]} if "total" in step else {})})
'''
SUBSCRIPTION = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"})


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))    # the folder sessions are kept by
    program = tmp_path / "claude"
    program.write_text(f"#!{sys.executable}\n" + PROGRAM)
    program.chmod(0o755)
    log, steps = tmp_path / "log.jsonl", tmp_path / "steps.json"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("FAKE_CLAUDE_STEPS", str(steps))
    monkeypatch.setenv("FAKE_CLAUDE_AUTH", SUBSCRIPTION)
    monkeypatch.setenv("FAKE_CLAUDE_KEY_SOURCE", "none")
    monkeypatch.setenv("FAKE_CLAUDE_USAGE", "")
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
                 "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", "DISABLE_AUTO_COMPACT", "DISABLE_COMPACT",
                 "CLAUDE_CODE_PROMPT_CACHE_TTL", "ENABLE_PROMPT_CACHING_1H", "FORCE_PROMPT_CACHING_5M"):
        monkeypatch.delenv(name, raising=False)

    def run(*runs):
        steps.write_text(json.dumps(list(runs)))
        llm = ClaudeCodeLLM(ClaudeCodeProvider(params={"command": str(program)}), "claude-opus-5-6")
        return llm, lambda: [json.loads(line) for line in log.read_text().splitlines()]
    yield run
    # One server holds the requests of the whole process, so one a test leaves waiting would be found by later tests
    server = _the_server()
    for request in list(server.requests.values()):
        server.finish(request)


def resumed_session(run):
    """The session a run of the stand-in was told to resume, if any."""
    return run["args"][run["args"].index("--resume") + 1] if "--resume" in run["args"] else None


class FakeClaude:
    """A Claude session's inbox: reads newline-delimited frames per connection and answers nothing."""

    def __init__(self, path: Path) -> None:
        self.path = str(path)
        self.raw: list[bytes] = []
        self.got = threading.Event()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.path)
        os.chmod(self.path, 0o600)
        self.sock.listen(4)
        self.sock.settimeout(5)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                data = b""
                while chunk := conn.recv(65536):
                    data += chunk
            self.raw.append(data)
            self.got.set()

    def frames(self) -> list[dict]:
        assert self.got.wait(5)
        data = self.raw[0]
        assert data.endswith(b"\n") and data.count(b"\n") == 1
        return [json.loads(data)]

    def close(self) -> None:
        self.sock.close()
        if os.path.exists(self.path):
            os.unlink(self.path)
