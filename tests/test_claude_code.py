# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Claude Code as a provider (`type = "claude_code"`): a stand-in `claude` that speaks its stream and calls the MCP tools."""
import json
import sys
import threading
from pathlib import Path

import pytest

from modulus.core.resources.agent import Agent
from modulus.core.resources.human import asking
from modulus.core.resources.llm.claude_code_llm import ClaudeCodeLLM, _prompt, _the_server
from modulus.core.resources.llm.messages import Message, ToolCall, ToolResult
from modulus.core.resources.provider.claude_code_provider import ClaudeCodeProvider
from modulus.core.resources.tool import Function

# The stand-in: follows the steps in $FAKE_CLAUDE_STEPS (one list per run, by run number), logs what it got
FAKE = r'''
import json, os, sys, threading, urllib.request
args = sys.argv[1:]
log = os.environ["FAKE_CLAUDE_LOG"]
runs = [json.loads(l) for l in open(log)] if os.path.exists(log) else []
steps = json.load(open(os.environ["FAKE_CLAUDE_STEPS"]))[len(runs)]
entry = {"args": args, "prompt": sys.stdin.read(), "results": []}
url = json.load(open(args[args.index("--mcp-config") + 1]))["mcpServers"]["modulus"]["url"]
model = args[args.index("--model") + 1]

def rpc(method, params, id=1):
    body = json.dumps({"jsonrpc": "2.0", "id": id, "method": method, "params": params}).encode()
    request = urllib.request.Request(url, body, {"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(request, timeout=60))

def emit(event):
    print(json.dumps(event), flush=True)

emit({"type": "system", "subtype": "init", "model": model})
rpc("initialize", {"protocolVersion": "2025-06-18"})
entry["tools"] = [t["name"] for t in rpc("tools/list", {})["result"]["tools"]]
for n, step in enumerate(steps):
    usage = {"input_tokens": 10, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 100, "output_tokens": 20}
    if "signin" in step:
        emit({"type": "result", "subtype": "success", "is_error": True, "result": "Invalid API key · Please run /login"})
        open(log, "a").write(json.dumps(entry) + "\n")
        sys.exit(1)
    if "call" in step:
        uses = [{"type": "tool_use", "id": f"u{n}{i}", "name": "mcp__modulus__" + c["name"], "input": c["arguments"]}
                for i, c in enumerate(step["call"])]
        # A call's blocks come in separate events with the same usage: counted once
        for block in [{"type": "text", "text": f"Step {n}."}] + uses:
            emit({"type": "assistant", "message": {"id": f"m{n}", "model": model, "content": [block], "usage": usage}})
        results = [None] * len(step["call"])
        def call(i, c):
            results[i] = rpc("tools/call", {"name": c["name"], "arguments": c["arguments"]}, id=10 + i)["result"]
        threads = [threading.Thread(target=call, args=(i, c)) for i, c in enumerate(step["call"])]
        [t.start() for t in threads]
        [t.join() for t in threads]
        entry["results"].append([r["content"][0]["text"] for r in results])
    else:
        emit({"type": "assistant", "message": {"id": f"m{n}", "model": model,
                                               "content": [{"type": "text", "text": step["answer"]}], "usage": usage}})
        emit({"type": "result", "subtype": "success", "is_error": False, "result": step["answer"], "total_cost_usd": 0.01})
open(log, "a").write(json.dumps(entry) + "\n")
'''


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    program = tmp_path / "claude"
    program.write_text(f"#!{sys.executable}\n" + FAKE)
    program.chmod(0o755)
    log, steps = tmp_path / "log.jsonl", tmp_path / "steps.json"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("FAKE_CLAUDE_STEPS", str(steps))

    def run(*runs):
        steps.write_text(json.dumps(list(runs)))
        llm = ClaudeCodeLLM(ClaudeCodeProvider(params={"command": str(program)}), "claude-opus-5-6")
        return llm, lambda: [json.loads(line) for line in log.read_text().splitlines()]
    return run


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


def test_tool_calls_made_together_come_back_together(fake_claude):
    llm, runs = fake_claude([{"call": [{"name": "add", "arguments": {"a": 1, "b": 1}},
                                       {"name": "add", "arguments": {"a": 2, "b": 2}}]}, {"answer": "2 and 4"}])
    tool, ran = adder()
    agent = Agent("a", llm, tools={"add": tool})
    assert agent.message("two sums") == "2 and 4"
    assert sorted(ran) == [(1, 1), (2, 2)] and len(agent.last_turns) == 2
    assert sorted(runs()[0]["results"][0]) == ["2", "4"]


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
