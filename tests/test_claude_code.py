# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Claude Code as a provider (`type = "claude_code"`): a stand-in `claude` that speaks its stream and calls the MCP tools."""
import http.client
import io
import json
import queue
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from modulus.core.resources.agent import Agent
from modulus.core.resources.agent.subagent import AgentTool
from modulus.core.resources.human import answering, asking, steering
from modulus.core.resources.llm import claude_code_llm
from modulus.core.resources.llm.claude_code_llm import MAX_RESULT_CHARS, ClaudeCodeLLM, _fit, _prompt, _the_server
from modulus.core.resources.llm.messages import Message, ToolCall, ToolResult
from modulus.core.resources.memory.conversation import LocalConversationMemory
from modulus.core.resources.provider.claude_code_provider import ClaudeCodeProvider
from modulus.core.resources.tool import Function
from tests.test_purpose import SCHEMAS, Raw, check_offered
from tests.tui_helpers import _chat

# The stand-in: follows the steps in $FAKE_CLAUDE_STEPS (one list per run, by run number), logs what it got
FAKE = r'''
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
PRICE = {"input": 4.0, "output": 20.0, "cached_input": 0.2, "cache_write": 5.0}
# One call of the stand-in at PRICE: 10 fresh, 1000 cached and 100 written tokens in, 20 out
CALL_COST = (10 * 4.0 + 1000 * 0.2 + 100 * 5.0 + 20 * 20.0) / 1_000_000


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))    # the folder sessions are kept by
    program = tmp_path / "claude"
    program.write_text(f"#!{sys.executable}\n" + FAKE)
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
    return run


@pytest.fixture(autouse=True)
def no_program_refused_yet(monkeypatch):
    monkeypatch.setattr(claude_code_llm, "_without_partial", set(), raising=False)
    monkeypatch.setattr(claude_code_llm, "_unreported", {}, raising=False)


def adder():
    ran = []

    def add(a: int, b: int) -> str:
        """Add two numbers."""
        ran.append((a, b))
        return str(a + b)
    return Function("add", add), ran


def test_claude_code_runs_the_model_and_modulus_runs_the_tools(fake_claude):
    llm, runs = fake_claude([{"call": [{"name": "add", "arguments": {"a": 2, "b": 3}}]}, {"answer": "It's 5."}])
    tool, ran = adder()
    agent = Agent("a", llm, prompt="Be brief.", tools={"add": tool})
    assert agent.message("what is 2 + 3?") == "It's 5."
    # The tool ran here, in the agent, and its result went back to Claude Code
    assert ran == [(2, 3)] and agent.last_tool_calls[0].result == "5"
    [run] = runs()
    assert run["results"] == [["5"]] and run["tools"] == ["add"] and "what is 2 + 3?" in run["prompt"]
    args = run["args"]
    assert args[args.index("--model") + 1] == "claude-opus-5-6" and args[args.index("--tools") + 1] == ""
    assert "Be brief." in args[args.index("--system-prompt") + 1] and "--strict-mcp-config" in args
    # Each API call counted once, though its blocks came in several events
    first, second = agent.last_turns
    assert first["input_tokens"] == 1110 and first["output_tokens"] == 20 and first["cached_input_tokens"] == 1000
    assert second["input_tokens"] == 1110


def test_an_agents_cache_ttl_reaches_claude_code_unless_the_person_set_one(fake_claude, monkeypatch):
    llm, runs = fake_claude(*[[{"answer": "ok"}]] * 5)

    def told(ttl):
        llm.params = {} if ttl is None else {"cache_ttl": ttl}
        Agent("a", llm).message("hi")
        return runs()[-1]["ttl"]
    assert [told(ttl) for ttl in (None, "5m", "1h", "2 days")] == [None, "5m", "1h", None]
    monkeypatch.setenv("CLAUDE_CODE_PROMPT_CACHE_TTL", "1h")
    assert told("5m") == "1h"


def _adds(*numbers):
    return [{"name": "add", "arguments": {"a": n, "b": n}} for n in numbers]


def _used(agent, key):
    return [t[key] for t in agent.last_turns]


def test_a_reply_whose_tool_calls_run_one_by_one_counts_its_usage_once(fake_claude):
    llm, _ = fake_claude([{"call": _adds(1, 2, 3), "outputs": [20, 20, 20]}, {"answer": "Done"}])
    tool, ran = adder()
    agent = Agent("a", llm, tools={"add": tool})
    assert agent.message("go") == "Done" and ran == [(1, 1), (2, 2), (3, 3)]
    # The first reply came as three turns; the second has the same usage under an id of its own, and counts in full
    assert _used(agent, "input_tokens") == [1110, 0, 0, 1110]
    assert _used(agent, "cached_input_tokens") == [1000, 0, 0, 1000]
    assert _used(agent, "cache_write_tokens") == [100, 0, 0, 100]
    assert _used(agent, "output_tokens") == [20, 0, 0, 20]


def test_output_that_grew_while_a_reply_ran_counts_only_the_difference(fake_claude):
    llm, _ = fake_claude([{"call": _adds(1, 2, 3), "outputs": [5, 12, 30]}, {"answer": "Done"}])
    tool, _ = adder()
    agent = Agent("a", llm, tools={"add": tool})
    agent.message("go")
    assert _used(agent, "output_tokens") == [5, 7, 18, 20] and _used(agent, "input_tokens") == [1110, 0, 0, 1110]


def test_the_result_gives_the_real_output_tokens_and_no_input_again(fake_claude):
    # What an assistant event says of output is a placeholder from the start of the reply; the result has the run's total
    total = {"input_tokens": 20, "cache_read_input_tokens": 2000, "cache_creation_input_tokens": 200, "output_tokens": 900}
    llm, _ = fake_claude([{"call": _adds(1, 2), "outputs": [8, 8]}, {"answer": "Done", "total": total}],
                         [{"answer": "Again", "total": {**total, "output_tokens": 50}}])
    tool, _ = adder()
    agent = Agent("a", llm, tools={"add": tool})
    agent.message("go")
    assert sum(_used(agent, "output_tokens")) == 900 and sum(_used(agent, "input_tokens")) == 2220
    # A request that resumes the session starts its own count
    agent.message("again", resume=agent.last_conversation)
    assert _used(agent, "output_tokens") == [50] and _used(agent, "input_tokens") == [1110]


def _shown(llm, tools=None, **kwargs):
    """An agent's answer, and the text a watching chat was shown during each of its model calls, in pieces."""
    turns = []
    agent = Agent("a", llm, tools=tools or {}, **kwargs)

    def on_event(e):
        if e["event"] == "turn":
            turns.append([])
        elif e["event"] == "delta":
            assert e["kind"] == "text"
            turns[-1].append(e["text"])
    agent.on_event = on_event
    return agent, agent.message("go"), turns


def test_text_shows_as_it_arrives_and_only_once(fake_claude, monkeypatch):
    run = [{"call": [{"name": "add", "arguments": {"a": 2, "b": 3}}], "think": True},
           {"answer": "It's 5, surely.", "chunks": ["It's", " 5, ", "surely."]}]
    llm, runs = fake_claude(run, run)
    tool, ran = adder()
    agent, answer, turns = _shown(llm, {"add": tool})
    assert "--include-partial-messages" in runs()[0]["args"]
    assert turns == [["Ste", "p 0."], ["It's", " 5, ", "surely."]]
    assert answer == "It's 5, surely." and ran == [(2, 3)]

    # Without partial messages: the same turns, with their text, thinking, calls, usage and cost, shown block by block
    def recorded(agent):
        return [{k: v for k, v in t.items() if k not in ("at", "elapsed")} for t in agent.last_turns]
    monkeypatch.setenv("FAKE_CLAUDE_OLD", "1")
    plain, answer, turns = _shown(llm, {"add": tool})
    assert turns == [["Step 0."], ["It's 5, surely."]] and answer == "It's 5, surely."
    assert recorded(plain) == recorded(agent) and recorded(agent)[0]["input_tokens"] == 1110


def test_text_shows_before_the_message_is_whole(fake_claude):
    begun = [{"type": "stream_event", "event": e} for e in (
        {"type": "message_start", "message": {"id": "m", "model": "claude-opus-5-6"}},
        {"type": "content_block_start", "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Look"}})]
    # No whole message ever comes: the text can only be from the partial ones
    llm, runs = fake_claude([{"raw": begun, "die": True}])
    shown = []
    gone = {"provider": "claude_code", "session": "s1", "model": "claude-opus-5-6"}
    with pytest.raises(RuntimeError, match="stopped without an answer"):
        llm.chat([Message(role="user", content="hi")], on_delta=lambda kind, text: shown.append((kind, text)))
    assert shown == [("text", "Look")] and len(runs()) == 1
    # A resumed request that died after it began isn't taken for a session that's gone, and run (and shown) again
    folder = Path(claude_code_llm._session_folder(llm.model))
    (folder / "sessions").write_text("s1\n")
    llm, runs = fake_claude([], [{"raw": begun, "die": True}])
    with pytest.raises(RuntimeError, match="stopped without an answer"):
        llm.chat([Message(role="user", content="hi"), Message(role="assistant", content="hello", raw=gone),
                  Message(role="user", content="hi again")], on_delta=lambda kind, text: shown.append((kind, text)))
    assert shown == [("text", "Look")] * 2 and len(runs()) == 2


@pytest.mark.parametrize("answer, chunks, shown", [
    ("Hello there", [], ["Hello there"]),
    ("Hello there", ["Hello"], ["Hello", " there"]),
    ("Hello there", ["\n\nHello there\n"], ["\n\nHello there\n"]),
], ids=["no partial messages", "some missing", "whitespace trimmed"])
def test_what_the_partial_messages_left_out_shows_with_the_whole_one(fake_claude, answer, chunks, shown):
    llm, _ = fake_claude([{"answer": answer, "chunks": chunks}])
    _, reply, turns = _shown(llm)
    assert reply == answer and turns == [shown]


def test_a_reply_begun_again_shows_whole_after_what_was_cut(fake_claude):
    llm, _ = fake_claude([{"answer": "A new start", "cut": "An old", "chunks": []}])
    _, reply, turns = _shown(llm)
    assert reply == "A new start" and turns == [["An old", "A new start"]]


def test_several_blocks_and_odd_events_show_each_text_once(fake_claude):
    def block(*chunks):
        return [{"type": "stream_event", "event": {"type": "content_block_start", "content_block": {"type": "text"}}}] + [
            {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": c}}}
            for c in chunks]

    def whole(*texts):
        return {"type": "assistant", "message": {"id": "m", "model": "x", "content": [
            {"type": "text", "text": t} for t in texts]}}
    odd = [{"type": "stream_event"}, {"type": "stream_event", "event": "text"},
           {"type": "stream_event", "event": {"type": "content_block_delta", "delta": "text"}},
           {"type": "stream_event", "event": {"type": "message_start", "message": None}}]
    # An empty block never comes whole; the others come together at the end of their message
    llm, _ = fake_claude([{"raw": [*odd, *block(), *block("O", "ne"), *block("One more"),
                                   whole("One", "One more"), whole("Unstreamed")]}, {"answer": "Done"}])
    _, reply, turns = _shown(llm)
    assert reply == "Done" and turns == [["O", "ne", "One more", "Unstreamed", "Don", "e"]]


def test_a_claude_code_from_before_partial_messages_runs_without_them(fake_claude, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_CLAUDE_OLD", "1")
    llm, runs = fake_claude([{"answer": "hello"}], [{"answer": "hello again"}])
    agent, reply, turns = _shown(llm)
    assert reply == "hello" and turns == [["hello"]]
    # Asked once, and a session it's to resume is still resumed
    assert agent.message("again", resume=agent.last_conversation) == "hello again"
    first, second = runs()
    assert _resumed(second) == first["session"] and "--include-partial-messages" not in first["args"]
    assert (tmp_path / "log.jsonl.refused").read_text() == "refused\n" and _the_server().requests == {}


def test_refusing_the_flag_does_not_lose_the_session_to_resume(fake_claude, monkeypatch):
    llm, runs = fake_claude([{"answer": "one"}], [{"answer": "two"}])
    messages = [Message(role="user", content="first")]
    messages += [llm.chat(messages).to_message(), Message(role="user", content="second")]
    assert "--include-partial-messages" not in runs()[0]["args"]    # nobody watched
    monkeypatch.setenv("FAKE_CLAUDE_OLD", "1")
    assert llm.chat(messages, on_delta=lambda *_: None).text == "two"
    assert _resumed(runs()[1]) == runs()[0]["session"] and runs()[1]["prompt"] == "second"


def test_claude_code_does_not_give_up_on_a_tool_that_waits_in_silence(fake_claude):
    # Its own idle limit (5 minutes) would end a call waiting for the person, or for another session's test run
    llm, runs = fake_claude([{"answer": "hi"}])
    assert Agent("a", llm).message("hello") == "hi"
    [run] = runs()
    day = 24 * 3600 * 1000
    assert run["tool_limits"] == [str(day), day]


@pytest.mark.parametrize("kind", SCHEMAS)
def test_claude_code_gets_a_valid_schema_whatever_the_tools_own(fake_claude, kind):
    own, arguments = SCHEMAS[kind]
    llm, runs = fake_claude([{"call": [{"name": "look", "arguments": {**arguments, "purpose": "Find the parser"}}]},
                             {"call": [{"name": "look", "arguments": arguments}]}, {"answer": "done"}])
    tool = Raw(own)
    agent = Agent("a", llm, tools={"look": tool})
    events = []
    agent.on_event = events.append
    assert agent.message("look") == "done"
    check_offered(runs()[0]["schemas"]["look"], own)
    assert tool.ran == [arguments, arguments] and runs()[0]["results"] == [["looked"], ["looked"]]
    calls = [e for e in events if e["event"] == "tool"]
    assert [c.get("purpose") for c in calls] == ["Find the parser", None]
    assert json.loads(calls[0]["arguments"]) == arguments


def test_many_tool_calls_at_once_all_connect_while_the_server_is_busy(monkeypatch):
    # Nothing is accepted until all are connected, so they have to fit in the queue however fast the machine is
    server, go = _the_server(), threading.Event()
    accept = server.http.get_request
    monkeypatch.setattr(server.http, "get_request", lambda: (go.wait(60), accept())[1])
    request = claude_code_llm._Request("many", [])
    server.add(request)
    calls = [http.client.HTTPConnection("127.0.0.1", server.port, timeout=10) for _ in range(30)]
    try:
        for call in calls:
            call.connect()
        go.set()
        for i, call in enumerate(calls):
            call.request("POST", "/mcp/many", json.dumps({"jsonrpc": "2.0", "id": i, "method": "ping"}))
        assert [json.load(call.getresponse())["id"] for call in calls] == list(range(30))
    finally:
        go.set()
        for call in calls:
            call.close()
        server.finish(request)


def test_a_long_error_output_keeps_the_exception_at_its_end(fake_claude, tmp_path):
    llm, _ = fake_claude([])
    (tmp_path / "claude").write_text(f"#!{sys.executable}\nimport sys\n"
                                     "sys.exit('It began here\\n' + 'at a line\\n' * 500 + 'ConnectionResetError: gone')")
    with pytest.raises(RuntimeError, match=r"(?s)exit code 1\): It began here.*ConnectionResetError: gone$") as raised:
        llm.chat([Message(role="user", content="hi")])
    assert len(str(raised.value)) < 1100


class _Arriving(queue.Queue):
    """
    The calls of a request whose stand-in makes two at once. The adapter sees none until both are there, however slow the
    machine is. With `late`, the second then stays away until the first was handed over.
    """
    late = False

    def __init__(self):
        super().__init__()
        self.both = threading.Event()
        self.taken = 0

    def put(self, *args, **kwargs):
        super().put(*args, **kwargs)
        if self.taken + self.qsize() == 2:
            self.both.set()

    def get(self, block=True, timeout=None):
        assert self.both.wait(30), "the stand-in didn't make both calls"
        if self.late and self.taken == 1:
            self.taken = 2          # the adapter's look for another call finds none, once
            raise queue.Empty
        item = super().get(block, timeout)
        self.taken = max(self.taken, 1)
        return item


@pytest.mark.parametrize("late", [False, True])
def test_tool_calls_made_together_come_back_together(fake_claude, monkeypatch, late):
    """One that comes too late for the first one's turn gets one of its own: no result, order or usage is lost."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    llm, runs = fake_claude([{"call": _adds(1, 2)}, {"answer": "2 and 4"}])
    llm.price = PRICE
    monkeypatch.setattr(_Arriving, "late", late)
    monkeypatch.setattr(claude_code_llm, "GATHER", 0)       # what is there already comes along without a wait
    real = claude_code_llm._Request.__init__

    def init(self, *args):
        real(self, *args)
        self.calls = _Arriving()
    monkeypatch.setattr(claude_code_llm._Request, "__init__", init)
    tool, ran = adder()
    agent = Agent("a", llm, tools={"add": tool})
    assert agent.message("two sums") == "2 and 4"
    assert sorted(ran) == [(1, 1), (2, 2)] and len(agent.last_turns) == (3 if late else 2)
    assert runs()[0]["results"] == [["2", "4"]]             # each call its own, in the order they were made
    # Which turn has a reply's usage depends on when its events are read; the sum doesn't
    assert [sum(used or 0 for used in _used(agent, key)) for key in ("input_tokens", "output_tokens")] == [2220, 40]
    assert agent.last_cost == pytest.approx(2 * CALL_COST)


def test_an_expired_sign_in_asks_to_log_in_again_and_carries_on(fake_claude):
    llm, runs = fake_claude([{"signin": True}], [{"answer": "Signed in again."}])
    asked = []

    def person(question, choices):
        asked.append(question)
        return "Retry"
    with asking(person):
        assert Agent("a", llm).message("hello") == "Signed in again."
    assert len(asked) == 1 and "claude /login" in asked[0] and len(runs()) == 2
    # Nothing of the refused request is left: no process, no folder, no held calls
    assert _the_server().requests == {}


def test_a_request_whose_agent_is_gone_is_ended_with_its_process(fake_claude):
    llm, _ = fake_claude([{"call": [{"name": "add", "arguments": {"a": 1, "b": 2}}]}, {"answer": "never"}])
    tool, _ = adder()
    got = []
    # The agent's thread gets a tool call, then stops without sending the result (Ctrl+C, a budget)
    worker = threading.Thread(target=lambda: got.append(llm.chat([Message(role="user", content="go")],
                                                                 tools=[tool.spec()])))
    worker.start()
    worker.join(timeout=30)
    assert got and got[0].tool_calls[0].name == "add"
    server = _the_server()
    [request] = server.requests.values()
    server.reap_once()
    assert server.requests == {} and request.closed and request.process.poll() is not None
    assert not Path(request.workdir).exists()


def test_the_reaper_leaves_a_request_whose_agent_is_running_a_tool(fake_claude):
    # With a stall watchdog, the agent loop makes each model call from a short-lived thread, which is gone by the
    # time the tools run: a reaper tick during a long tool (tests, an approval) used to end Claude Code mid-call
    llm, runs = fake_claude([{"call": [{"name": "slow", "arguments": {}}]}, {"answer": "done"}])
    reaped = []

    def slow() -> str:
        """A tool that runs past a reaper tick."""
        server = _the_server()
        server.reap_once()
        reaped.append(len(server.requests))
        return "finished"
    agent = Agent("a", llm, tools={"slow": Function("slow", slow)})
    agent.stall_timeout = 60
    assert agent.message("go") == "done"
    assert reaped == [1] and len(runs()) == 1 and runs()[0]["results"] == [["finished"]]


def test_a_subscription_costs_nothing_and_is_asked_about_once(fake_claude, tmp_path):
    llm, _ = fake_claude([{"answer": "one"}], [{"answer": "two"}], [{"answer": "three"}])
    llm.price = PRICE
    # Another agent has a provider and a model of its own, for the same program
    other = ClaudeCodeLLM(ClaudeCodeProvider(params=llm.provider.params), "claude-opus-5-6")
    other.price = PRICE
    assert not llm.subscription    # not known yet, and asking here runs nothing
    assert not (tmp_path / "log.jsonl.auth").exists()
    first, second = Agent("a", llm), Agent("b", other)
    for agent in (first, first, second):
        agent.message("hello")
        assert agent.last_cost == 0 and agent.last_turns[0]["input_tokens"] == 1110
    assert llm.subscription and other.subscription
    assert (tmp_path / "log.jsonl.auth").read_text() == "asked\n"


@pytest.mark.parametrize("env", [
    {"ANTHROPIC_API_KEY": "test-key"},
    {"FAKE_CLAUDE_KEY_SOURCE": "/login managed key"},
    {"FAKE_CLAUDE_AUTH": json.dumps({"loggedIn": True, "authMethod": "api_key", "apiProvider": "firstParty"})},
    {"FAKE_CLAUDE_AUTH": json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "bedrock"})},
    {"FAKE_CLAUDE_AUTH": "error: unknown command 'auth'"},
], ids=["key in the environment", "key named by the init event", "key login", "another cloud", "no auth status"])
def test_calls_a_subscription_does_not_cover_cost_the_models_price(fake_claude, monkeypatch, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    llm, _ = fake_claude([{"answer": "hi"}])
    llm.price = PRICE
    agent = Agent("a", llm)
    agent.message("hello")
    assert agent.last_cost == pytest.approx(CALL_COST) and not llm.subscription


def test_max_cost_stops_at_its_limit_when_a_reply_makes_several_calls(fake_claude, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    llm, _ = fake_claude([{"call": _adds(1, 2, 3), "outputs": [20, 20, 20]}, {"call": _adds(4)}, {"call": _adds(5)},
                          {"call": _adds(6)}, {"answer": "never"}])
    llm.price = PRICE
    ran = []

    def add(a: int, b: int) -> str:
        """Add two numbers."""
        ran.append(a)
        if a == 5:    # the run stopped by the budget isn't logged, so the one that wraps up takes the first steps
            fake_claude([{"answer": "Wrapped up"}])
        return str(a + b)
    agent = Agent("a", llm, tools={"add": Function("add", add)}, max_iter=10, max_cost=2.5 * CALL_COST)
    assert agent.message("go") == "Wrapped up"
    # Three replies pass the limit of two and a half; the first one's three calls don't count as three
    assert ran == [1, 2, 3, 4, 5] and agent.last_cut_short == "budget"
    assert agent.last_cost == pytest.approx(4 * CALL_COST)


def test_signing_in_again_asks_who_pays_again(fake_claude, monkeypatch):
    llm, _ = fake_claude()
    llm.price = PRICE
    monkeypatch.setenv("FAKE_CLAUDE_AUTH", json.dumps({"loggedIn": False, "authMethod": "none"}))
    assert llm.price == PRICE
    monkeypatch.setenv("FAKE_CLAUDE_AUTH", SUBSCRIPTION)    # signed out isn't remembered
    assert llm.price["input"] == 0
    monkeypatch.setenv("FAKE_CLAUDE_AUTH", json.dumps({"loggedIn": True, "authMethod": "api_key"}))
    assert llm.price["input"] == 0
    llm.provider.reset()
    assert llm.price == PRICE


def test_cost_and_the_dashboard_say_a_subscription_pays(fake_claude):
    from modulus.core.resources.runtime.dashboard import DashboardState
    llm, _ = fake_claude([{"answer": "hi"}])
    llm.price = PRICE
    agent = Agent("a", llm)
    agent.message("hello")
    chat, buf = _chat()
    chat.deployment.flows = {"main": SimpleNamespace(agents={"a": agent})}
    chat.spent.update(requests=1, cost=agent.last_cost, input=1110, output=20)
    chat.handle("/cost")
    assert "$0.0000 (subscription) over 1 reply" in buf.getvalue()
    out = io.StringIO()
    Console(file=out, width=140).print(DashboardState(chat).render(width=140, height=40))
    assert "$0 (subscription)" in out.getvalue()


def test_the_dashboard_says_a_subscription_pays_for_agents_that_have_not_run_yet(fake_claude):
    """Each agent has a provider of its own, and gets a new one when /set or a profile changes the project."""
    from modulus.core.resources.runtime.dashboard.inspector import collect_provider_model_info
    llm, _ = fake_claude([{"answer": "hi"}])
    ran = Agent("ran", llm)
    ran.message("hello")

    def waiting(name, **options):
        return Agent(name, ClaudeCodeLLM(ClaudeCodeProvider(params=llm.provider.params), "claude-opus-5-6"), **options)
    tool = AgentTool("helper", "helper")
    tool.agent = waiting("helper")
    lead = waiting("lead", tools={"helper": tool})
    chat, _ = _chat()
    chat.deployment.flows = {"main": SimpleNamespace(agents={"ran": ran, "lead": lead})}
    rows = collect_provider_model_info(chat)["rows"]
    assert {row["agent"]: row["subscription"] for row in rows} == {"ran": True, "lead": True, "helper": True}


@pytest.mark.parametrize("model, labelled", [("unpriced-model", False), ("claude-opus-5-5", True)])
def test_cost_names_the_subscription_only_when_no_other_agent_could_be_free(fake_claude, model, labelled):
    llm, _ = fake_claude([{"answer": "hi"}])
    agent = Agent("a", llm)
    agent.message("hello")
    # A $0 total can hide the other agent's calls when its model has no known price, not when it has one
    other = SimpleNamespace(llm=SimpleNamespace(model=model, params={}))
    chat, buf = _chat()
    chat.deployment.flows = {"main": SimpleNamespace(agents={"a": agent, "b": other})}
    chat.spent.update(requests=1, cost=0.0, input=1110, output=20)
    chat.handle("/cost")
    assert "over 1 reply" in buf.getvalue() and ("(subscription)" in buf.getvalue()) == labelled


def test_the_dashboard_does_not_ask_claude_who_pays(fake_claude, tmp_path):
    from modulus.core.resources.runtime.dashboard import DashboardState
    llm, _ = fake_claude()
    chat, _ = _chat()
    chat.deployment.flows = {"main": SimpleNamespace(agents={"a": Agent("a", llm)})}
    out = io.StringIO()
    Console(file=out, width=140).print(DashboardState(chat).render(width=140, height=40))
    assert "claude-opus-5-6" in out.getvalue() and "(subscription)" not in out.getvalue()
    assert not (tmp_path / "log.jsonl.auth").exists()


def _resumed(run):
    """The session a run of the stand-in was told to resume, if any."""
    return run["args"][run["args"].index("--resume") + 1] if "--resume" in run["args"] else None


def test_a_second_request_resumes_the_session_and_sends_only_the_new_text(fake_claude, tmp_path):
    llm, runs = fake_claude([{"call": [{"name": "add", "arguments": {"a": 2, "b": 3}}]}, {"answer": "It's 5."}],
                            [{"answer": "6"}], [{"answer": "7"}])
    tool, _ = adder()

    def agent():    # its memory read back from disk, as after a restart
        return Agent("a", llm, prompt="Be brief.", tools={"add": tool},
                     memories=[LocalConversationMemory("chat", path=str(tmp_path / "chat"))])
    agent().message("what is 2 + 3?", session_id="s")
    agent().message("plus one?", session_id="s")
    agent().message("and one more?", session_id="s")
    first, second, third = runs()
    assert _resumed(first) is None and "--no-session-persistence" not in first["args"]
    assert second["prompt"] == "plus one?" and _resumed(second) == first["session"]
    assert third["prompt"] == "and one more?" and _resumed(third) == second["session"]
    assert "Be brief." in second["args"][second["args"].index("--system-prompt") + 1]
    # A copy of the session, so the first request's stays as its reply left it
    assert second["session"] != first["session"]


def test_work_sent_back_in_the_same_conversation_resumes_the_session(fake_claude):
    llm, runs = fake_claude([{"answer": "done"}], [{"answer": "fixed"}])
    agent = Agent("a", llm)
    agent.message("change it")
    assert agent.message("a test fails", resume=agent.last_conversation) == "fixed"
    first, second = runs()
    assert second["prompt"] == "a test fails" and _resumed(second) == first["session"]


@pytest.mark.parametrize("refusal", [[], [{"unknown": "result"}]], ids=["stderr only", "error result"])
def test_a_session_claude_code_no_longer_has_falls_back_to_the_transcript(fake_claude, refusal):
    llm, runs = fake_claude(refusal, [{"answer": "hello again"}])
    gone = {"provider": "claude_code", "session": "gone", "model": "claude-opus-5-6"}
    messages = [Message(role="user", content="hi"), Message(role="assistant", content="hello", raw=gone),
                Message(role="user", content="hi again")]
    response = llm.chat(messages)
    failed, fresh = runs()
    assert _resumed(failed) == "gone" and failed["prompt"] == "hi again"
    assert _resumed(fresh) is None and fresh["prompt"] == _prompt(messages) and "You: hello" in fresh["prompt"]
    assert response.text == "hello again" and response.raw == {**gone, "session": fresh["session"]}
    assert _the_server().requests == {}


def test_a_session_is_not_resumed_by_another_model(fake_claude):
    llm, runs = fake_claude([{"answer": "one"}], [{"answer": "two"}], [{"answer": "three"}])
    other = ClaudeCodeLLM(llm.provider, "claude-opus-5-5")
    messages = [Message(role="user", content="first")]
    messages += [llm.chat(messages).to_message(), Message(role="user", content="second")]
    messages += [other.chat(messages).to_message(), Message(role="user", content="third")]
    llm.chat(messages)
    first, second, third = runs()
    assert _resumed(second) is None and "You: one" in second["prompt"]
    # Back on the first model: its own session, told what the other one did since
    assert _resumed(third) == first["session"]
    assert "You: two" in third["prompt"] and "You: one" not in third["prompt"] and third["prompt"].endswith("third")


def test_a_message_sent_during_a_tool_call_replaces_the_waiting_request(fake_claude):
    llm, _ = fake_claude([{"call": [{"name": "add", "arguments": {"a": 1, "b": 2}}]}, {"answer": "never"}])
    tool, _ = adder()
    messages = [Message(role="user", content="go")]
    asked = llm.chat(messages, tools=[tool.spec()])
    [waiting] = _the_server().requests.values()
    call = asked.tool_calls[0]
    messages += [asked.to_message(), Message(role="tool", tool_results=[ToolResult(call.id, "add", "3")]),
                 Message(role="user", content="stop there")]
    # The stand-in logs a run at its end, which the first, stopped here, never reaches: these are the first steps
    llm, runs = fake_claude([{"answer": "ok"}])
    assert llm.chat(messages).text == "ok"
    assert waiting.closed and waiting.process.poll() is not None and _the_server().requests == {}
    [second] = runs()
    assert _resumed(second) == asked.raw["session"]
    assert "Result of add: 3" in second["prompt"] and second["prompt"].endswith("Now:\n\nstop there")


def test_compacting_a_conversation_leaves_its_claude_code_session_behind(fake_claude):
    llm, runs = fake_claude(*[[{"answer": str(n)}] for n in range(4)])
    memory = LocalConversationMemory("chat")
    agent = Agent("a", llm, memories=[memory])
    for n in range(3):
        agent.message(f"request {n}", session_id="s")
    memory.compact("s", keep=1)
    agent.message("next", session_id="s")
    assert _resumed(runs()[2]) is not None
    assert _resumed(runs()[3]) is None and "[compacted earlier conversation]" in runs()[3]["prompt"]


def test_a_request_past_compact_at_is_left_to_claude_code(fake_claude):
    # Every call of the stand-in reports 1110 tokens: Claude Code's own context, whatever the agent's messages hold
    llm, runs = fake_claude([*[{"call": [{"name": "add", "arguments": {"a": n, "b": 10 ** 90}}]} for n in range(6)],
                             {"answer": "done"}])
    tool, ran = adder()
    agent = Agent("a", llm, tools={"add": tool}, max_iter=10, compact_at=1000)
    assert agent.message("add them up") == "done"
    assert len(ran) == 6 and not agent.last_warnings and len(runs()) == 1


@pytest.mark.parametrize("compact_at, window", [(250_000, "283000"), (60_000, "233000"), (0, None), (None, None)])
def test_compact_at_sets_when_claude_code_shortens_its_session(fake_claude, compact_at, window):
    llm, runs = fake_claude([{"answer": "one"}], [{"answer": "two"}])
    agent = Agent("a", llm, memories=[LocalConversationMemory("chat")], compact_at=compact_at)
    for text in ("first", "second"):
        agent.message(text, session_id="s")
    # Also for a request that resumes the session: it's a new process
    assert _resumed(runs()[1]) and [run["window"] for run in runs()] == [window] * 2
    assert agent.context_report()["compact_at"] == (int(window) - 33_000 if window else None)


@pytest.mark.parametrize("env, params", [
    ({"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "150000"}, {}),
    ({"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "50"}, {}),
    ({"DISABLE_AUTO_COMPACT": "1"}, {}),
    ({"DISABLE_COMPACT": "1"}, {}),
    ({}, {"extra_args": ["--autocompact", "150000"]}),
    ({}, {"extra_args": ["--settings=mine.json"]}),
    ({}, {"extra_args": ["--setting-sources", "user"]}),
    ({}, {"setting_sources": "user"}),
])
def test_the_persons_own_limit_for_claude_code_wins_over_compact_at(fake_claude, monkeypatch, env, params):
    llm, runs = fake_claude([{"answer": "ok"}])
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    llm.params = params
    agent = Agent("a", llm, compact_at=250_000)
    agent.message("go")
    assert runs()[0]["window"] == env.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW")
    assert agent.context_report()["compact_at"] is None


def _boundary(**about):
    return {"raw": [{"type": "system", "subtype": "compact_boundary", "compact_metadata": {"trigger": "auto", **about}}]}


def test_after_claude_code_shortened_its_session_the_request_is_given_again_once(fake_claude):
    llm, runs = fake_claude([{"call": _adds(1)}, _boundary(pre_tokens=201_234), {"call": _adds(2)}, {"call": _adds(3)},
                             {"answer": "done"}])
    tool, ran = adder()
    agent = Agent("a", llm, tools={"add": tool}, max_iter=10, compact_at=200_000)
    assert agent.message("add them, code word heron") == "done" and len(ran) == 3
    before, after, later = [result for [result] in runs()[0]["results"]]
    # With the next tool result the model gets, after the result itself, and not with the ones after that
    assert before == "2" and later == "6"
    assert after.startswith("4\n\n[modulus: the conversation was shortened") and after.endswith("add them, code word heron")
    # The saved run has it: a warning, and the size on the turn it came before
    assert agent.last_warnings == ["Claude Code shortened the conversation at 201k tokens"]
    assert [t.get("compacted") for t in agent.last_turns] == [None, 201_234, None, None]
    assert agent.last_tool_calls[1].result == "4"


def test_a_shortening_without_its_size_still_brings_the_request_back(fake_claude):
    llm, runs = fake_claude([_boundary(), {"call": _adds(1)}, {"answer": "done"}])
    tool, _ = adder()
    agent = Agent("a", llm, tools={"add": tool})
    agent.message("code word heron")
    assert runs()[0]["results"][0][0].endswith("code word heron")
    assert agent.last_warnings == ["Claude Code shortened the conversation"] and agent.last_turns[0]["compacted"] == 0


def test_a_long_request_given_again_after_a_long_result_keeps_its_start_and_end(fake_claude):
    llm, runs = fake_claude([_boundary(pre_tokens=200_000), {"call": [{"name": "read", "arguments": {}}]}, {"answer": "done"}])
    agent = Agent("a", llm, tools={"read": Function("read", lambda: "r" * 100_000)})
    agent.message("FIRST " + "x" * 100_000 + " LAST")
    [[result]] = runs()[0]["results"]
    assert "what you were asked for" in result and "FIRST" in result and result.endswith("LAST")
    assert len(result) < MAX_RESULT_CHARS + 500


def test_what_the_person_added_comes_back_too_after_a_shortening(fake_claude, monkeypatch):
    from modulus.core.resources.agent import loop

    queued = []

    def drain():
        said = queued[:]
        queued.clear()
        return said
    monkeypatch.setattr(loop, "drain_interjections", drain)
    llm, runs = fake_claude([_boundary(pre_tokens=200_000), {"call": [{"name": "look", "arguments": {}}]}, {"answer": "never"}])
    looks = []

    def look() -> str:
        # The person's words replace the request that waits by a new process, for which these are the first steps: the
        # stand-in logs a run at its end, which the first never reaches
        looks.append(1)
        if len(looks) == 1:
            queued.append("use bigger numbers")
            fake_claude([_boundary(pre_tokens=210_000), {"call": [{"name": "look", "arguments": {}}]}, {"answer": "ok"}])
        return "seen"
    agent = Agent("a", llm, tools={"look": Function("look", look)}, compact_at=200_000)
    assert agent.message("add them") == "ok" and len(looks) == 2
    [second] = runs()
    # The request goes before the person's new words, which stay last
    said = second["prompt"]
    assert "shortened" in said and said.index("add them") < said.index("this is new") and said.endswith("use bigger numbers")
    # At the next shortening those words are part of what was asked
    [[result]] = second["results"]
    assert result.startswith("seen\n\n[modulus") and result.endswith("add them\n\nuse bigger numbers")
    assert result.count("add them") == 1 and result.count("was shortened") == 1


@pytest.mark.parametrize("parked", [True, False], ids=["waiting for an answer", "stopped after the round"])
def test_a_resumed_round_after_a_shortening_still_brings_the_request_back(fake_claude, parked):
    from modulus.core.resources.agent.loop import Stopped
    from modulus.core.resources.human import Waiting

    class Checkpoint:
        record = SimpleNamespace(data={"wait_answers": {"w": "yes"}})
        state = None

        def load(self):
            return self.state

        def save(self, state):
            self.state = json.loads(json.dumps(state))
            if not parked and "messages" in state and stop:
                stop.clear()
                raise Stopped()

    stop = [1]

    def ask() -> str:
        if parked:
            raise Waiting("w", "May I?")
        return "r" * 5000       # a resumed session gets only the start of it
    # What was asked is longer than a transcript keeps of a tool result, too
    asked = "code word heron " + "x" * 3000 + " LAST"
    checkpoint, tool = Checkpoint(), Function("ask", ask)
    llm, _ = fake_claude([_boundary(pre_tokens=200_000), {"call": [{"name": "ask", "arguments": {}}]}, {"answer": "never"}])
    with pytest.raises(Waiting if parked else Stopped):
        Agent("a", llm, tools={"ask": tool}).message(asked, checkpoint=checkpoint)
    llm, runs = fake_claude([{"answer": "ok"}])
    assert Agent("a", llm, tools={"ask": tool}).message(asked, checkpoint=checkpoint) == "ok"
    [resumed] = runs()
    assert _resumed(resumed) and resumed["prompt"].count("heron") == 1 and resumed["prompt"].count("was shortened") == 1
    assert resumed["prompt"].endswith("LAST")


def test_a_shortening_before_an_interrupted_reply_is_said_by_the_next_one(fake_claude):
    tool, _ = adder()
    llm, _ = fake_claude([{"call": _adds(1)}, _boundary(pre_tokens=200_000), {"answer": "a long answer"}])
    messages = [Message(role="user", content="go")]
    asked = llm.chat(messages, tools=[tool.spec()])
    messages += [asked.to_message(), Message(role="tool", tool_results=[ToolResult(asked.tool_calls[0].id, "add", "2")])]

    def steer(kind, text):
        raise InterruptedError
    with pytest.raises(InterruptedError):
        llm.chat(messages, tools=[tool.spec()], on_delta=steer)
    # The interrupted run may or may not have been logged before it was killed: the same steps for either
    llm, _ = fake_claude(*[[{"call": _adds(2)}, {"answer": "ok"}]] * 2)
    messages.append(Message(role="user", content="wait"))
    reply = llm.chat(messages, tools=[tool.spec()])
    assert reply.compacted == 200_000
    messages += [reply.to_message(), Message(role="tool", tool_results=[ToolResult(reply.tool_calls[0].id, "add", "4")])]
    assert llm.chat(messages).compacted is None and claude_code_llm._unreported == {}


def test_the_request_given_again_survives_the_person_steering_the_next_reply():
    from modulus.core.resources.agent.with_results import RESTATED, give_again

    result = ToolResult("1", "add", "4")
    messages = [Message(role="user", content="add them"), Message(role="assistant", content=""),
                Message(role="tool", tool_results=[result])]
    give_again(messages, 0)
    assert result.content.startswith("4\n\n" + RESTATED) and result.content.endswith("add them")
    # The new process gets the result cut, so the request goes with the person's words instead
    messages.append(Message(role="user", content="faster"))
    give_again(messages, 0)
    assert result.content == "4"
    assert messages[-1].content.count("add them") == 1 and messages[-1].content.endswith("faster")


QUESTION = "[automatic] 1 question\n" + "a line of it\n" * 1200 + "the last line"


@pytest.mark.parametrize("starts_over", [None, "steered", "failed", "reaped", "late call, steered", "late call, message",
                                         "late call, last round", "shortened"])
def test_a_workers_question_reaches_claude_code_whole_or_not_at_all(fake_claude, starts_over):
    """A process that takes over gets the results it hasn't seen cut, so a question in them would be cut too."""
    call, answer = {"call": _adds(1)}, {"answer": "It's all done", "chunks": ["It's", " all", " done"]}
    calls = 1
    if starts_over and starts_over.startswith("late call"):
        # Its second call comes once the first is answered, but the model wrote it before it saw that answer
        call, calls = {"call": _adds(1, 2), "outputs": [20, 20]}, 2
    # A process that's ended doesn't log its run, so the next one follows the first steps again
    first = {"failed": [call, {"raw": [], "die": True}], "shortened": [call, _boundary(pre_tokens=200_000), call, call, answer]}
    llm, runs = fake_claude(first.get(starts_over, [call, answer]), [call, answer])
    steer, said, shown, ran, saved = threading.Event(), [], [], [], []

    def add(a: int, b: int) -> str:
        ran.append(a)
        if starts_over == "reaped" and len(ran) == 1:
            for request in list(_the_server().requests.values()):
                _the_server().finish(request)
        if starts_over == "late call, message" and len(ran) == 2:
            said.append("faster")
        return "x" * 100_000

    def on_event(e):
        # The person interrupts the reply to the first message's results
        if (starts_over or "").endswith("steered") and e["event"] == "delta" and len(ran) == calls and not said:
            said.append("faster")
            steer.set()

    def drain():
        steer.clear()
        return [said.append("") or "faster"] if said == ["faster"] else []
    agent = Agent("a", llm, tools={"add": Function("add", add), "answer_session": Function("answer_session", lambda: "")},
                  max_iter=2 if starts_over == "late call, last round" else 10)
    agent.on_event = on_event
    checkpoint = SimpleNamespace(
        load=lambda: None, save=lambda state: saved.append((len(shown), json.dumps(state.get("messages")))))
    with (asking(lambda question, choices: "Retry"), steering(drain, steer),
          answering("answer_session", lambda: None if shown else (QUESTION, lambda: shown.append(len(ran))))):
        answered = agent.message("go", checkpoint=checkpoint)
    if starts_over == "late call, last round":
        # A new process gives the last answer, without tools: the question waits for a turn of its own
        assert len(ran) == 2 and not shown
        assert agent.last_conversation and "1 question" not in str(agent.last_conversation.messages)
        return
    assert answered == "It's all done"
    # Counted once the model replied: to its one process, or to the one that took over and had it with its first result. One
    # that shortened the conversation replied to a summary: it has it again after the request, which goes first
    assert shown == [{None: 1, "shortened": 3}.get(starts_over, 2 * calls)] and (starts_over or len(runs()) == 1)
    last = runs()[-1]
    assert last["results"][2 if starts_over == "shortened" else 0][0].endswith("\n\n" + QUESTION)
    assert "1 question" not in last["prompt"]
    # A run that's resumed from a checkpoint starts over too
    assert saved and not any("1 question" in messages for count, messages in saved if not count)


def test_earlier_turns_go_in_as_a_transcript():
    messages = [Message(role="user", content="fix the bug"),
                Message(role="assistant", content="Looking.", tool_calls=[ToolCall("1", "read_file", {"path": "a"})]),
                Message(role="tool", tool_results=[ToolResult("1", "read_file", "x = 1")]),
                Message(role="assistant", content="Fixed it."),
                Message(role="user", content="now add a test")]
    text = _prompt(messages)
    assert text.startswith("Earlier in this conversation:") and text.endswith("Now:\n\nnow add a test")
    assert "You: Looking. (you called: read_file)" in text and "Result of read_file: x = 1" in text
    assert _prompt([Message(role="user", content="hi")]) == "hi"


def test_a_missing_claude_says_how_to_install_it(tmp_path):
    provider = ClaudeCodeProvider(params={"command": str(tmp_path / "nowhere" / "claude")})
    with pytest.raises(FileNotFoundError, match="Claude Code isn't installed here"):
        provider.program()
    assert "claude /login" in provider.sign_in_hint()
    assert not Path(tmp_path / "nowhere").exists()


def test_a_long_tool_result_keeps_its_start_and_end_so_claude_code_shows_it_inline():
    # Claude Code saves a longer one to a file its model can't read here, and the model calls the tool again
    text = "start\n" + "x" * 100_000 + "\nEND"
    fitted = _fit(text)
    assert len(fitted) < MAX_RESULT_CHARS + 500 and fitted.startswith("start") and fitted.endswith("END")
    assert "characters cut from the middle" in fitted and "offset and limit" in fitted
    assert _fit("short") == "short"


def test_only_the_part_of_the_system_prompt_that_stays_the_same_is_claude_codes_system_prompt(fake_claude):
    """It comes first in every request: the workspace's state in it would make every request miss the prompt cache."""
    from modulus.core.resources.llm.messages import SYSTEM_BOUNDARY

    llm, runs = fake_claude([{"answer": "one"}], [{"answer": "two"}])
    first = llm.chat([Message(role="user", content="first")], system="Be brief." + SYSTEM_BOUNDARY + "Branch: a, 1 file changed")
    llm.chat([Message(role="user", content="first"), first.to_message(), Message(role="user", content="second")],
             system="Be brief." + SYSTEM_BOUNDARY + "Branch: a, 2 files changed")
    one, two = runs()
    prompts = [run["args"][run["args"].index("--system-prompt") + 1] for run in (one, two)]
    assert prompts == ["Be brief.", "Be brief."]
    # What changes goes with the request, before it
    assert one["prompt"].startswith("Branch: a, 1 file changed") and one["prompt"].endswith("first")
    assert two["prompt"].startswith("Branch: a, 2 files changed") and two["prompt"].endswith("second")


def test_an_image_the_person_attaches_reaches_claude_code_with_the_message(fake_claude):
    from modulus.core.resources.llm.messages import Image

    llm, runs = fake_claude([{"answer": "a red square"}])
    picture = Image("image/png", b"\x89PNG fake", "shot.png")
    assert llm.accepts_images()
    llm.chat([Message(role="user", content="what do you see", images=[picture])])
    [run] = runs()
    assert run["images"] == 1 and run["prompt"].endswith("what do you see")
    assert run["args"][run["args"].index("--input-format") + 1] == "stream-json"


def test_a_tools_images_go_back_to_claude_code_as_mcp_image_content(fake_claude):
    from modulus.core.resources.llm.messages import Image, ToolOutput

    llm, runs = fake_claude([{"call": [{"name": "shot", "arguments": {}}]}, {"answer": "seen"}])

    def shot() -> str:
        """Take a screenshot."""
        return ToolOutput("the page", images=[Image("image/png", b"\x89PNG fake")])
    assert Agent("a", llm, tools={"shot": Function("shot", shot)}).message("look") == "seen"
    assert runs()[0]["result_images"] == [1]


def test_images_a_model_cant_take_are_said_to_be_left_out_in_the_chat():
    from modulus.core.resources.attachments import with_images
    from modulus.core.resources.llm.messages import Image
    from tests.fakes import ScriptedLLM

    class TextOnly(ScriptedLLM):
        def accepts_images(self):
            return False
    events = []
    agent = Agent("a", TextOnly("ok"))
    agent.on_event = events.append
    with with_images([Image("image/png", b"\x89PNG fake")]):
        agent.message("what is this")
    assert any(e.get("event") == "warning" and "can't take images" in e.get("text", "") for e in events)
