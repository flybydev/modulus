# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tools from MCP servers (`[tool.x] type = "mcp"`), against small stand-in servers: one started as a process
(stdio), one over streamable HTTP.
"""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from modulus.core.resources import mcp
from modulus.core.resources.agent import Agent
from modulus.core.resources.mcp import MCPError, MCPServer, check_settings, mcp_tools

from tests.test_memory import ScriptedLLM, tool_call

TOOLS = [
    {"name": "add", "description": "Add two numbers", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
                     "required": ["a", "b"]}},
    {"name": "fail", "description": "Always fails", "inputSchema": {"type": "object", "properties": {}}},
]


def answer(message):
    """The stand-in server's reply to one JSON-RPC message (None for notifications)."""
    if "id" not in message:
        return None
    method, params = message["method"], message.get("params") or {}
    if method == "initialize":
        result = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "calc", "version": "1"}}
    elif method == "tools/list":
        # Two pages, to check the cursor is followed
        result = {"tools": TOOLS[:1], "nextCursor": "2"} if not params.get("cursor") else {"tools": TOOLS[1:]}
    elif method == "tools/call" and params["name"] == "add":
        args = params["arguments"]
        result = {"content": [{"type": "text", "text": str(args["a"] + args["b"])}]}
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": "it broke"}], "isError": True}
    else:
        return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "unknown method"}}
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


STDIO_SERVER = f'''
import json, sys
sys.path.insert(0, {str(__import__("pathlib").Path(__file__).resolve().parents[1])!r})
from tests.test_mcp import answer
print("a server that says hello on stdout first", flush=True)
for line in sys.stdin:
    reply = answer(json.loads(line))
    if reply is not None:
        print(json.dumps(reply), flush=True)
'''


@pytest.fixture(autouse=True)
def fresh_servers():
    yield
    mcp.close_all()


def test_a_stdio_servers_tools_become_the_agents_tools(tmp_path):
    script = tmp_path / "server.py"
    script.write_text(STDIO_SERVER)
    tools = mcp_tools("calc", {"command": sys.executable, "args": [str(script)], "env": {"X": "1"}})
    assert sorted(tools) == ["calc_add", "calc_fail"]
    add = tools["calc_add"]
    assert add.spec().description == "Add two numbers" and add.spec().parameters["required"] == ["a", "b"]
    assert add.read_only and not tools["calc_fail"].read_only
    assert add.call({"a": 2, "b": 3}) == "5"
    with pytest.raises(MCPError, match="it broke"):
        tools["calc_fail"].call({})

    agent = Agent("a", ScriptedLLM(tool_call("calc_add", a=40, b=2), "It's 42."), tools=tools)
    assert agent.message("what's 40 + 2?") == "It's 42."
    assert agent.last_tool_calls[0].result == "42"
    # Only the tools asked for; the same server is shared, not started again
    only = mcp_tools("calc", {"command": sys.executable, "args": [str(script)], "env": {"X": "1"}, "tools": ["add"]})
    assert list(only) == ["calc_add"] and only["calc_add"].server is add.server


def test_a_server_over_http_with_a_session(tmp_path):
    seen = []

    class Server(BaseHTTPRequestHandler):
        def do_POST(self):
            message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((message.get("method"), self.headers.get("Mcp-Session-Id"), self.headers.get("Authorization")))
            reply = answer(message)
            self.send_response(202 if reply is None else 200)
            if message.get("method") == "initialize":
                self.send_header("Mcp-Session-Id", "s-1")
            if reply is not None and message.get("method") == "tools/call":
                # Answered as a stream of events
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(f"event: message\ndata: {json.dumps(reply)}\n\n".encode())
                return
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if reply is not None:
                self.wfile.write(json.dumps(reply).encode())

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    tools = mcp_tools("calc", {"url": f"http://127.0.0.1:{httpd.server_port}/mcp",
                               "headers": {"Authorization": "Bearer t"}})
    assert tools["calc_add"].call({"a": 1, "b": 1}) == "2"
    assert seen[0] == ("initialize", None, "Bearer t")
    assert all(session == "s-1" for _, session, _ in seen[1:])
    httpd.shutdown()


def test_a_server_that_cant_start_adds_no_tools_and_warns(capsys):
    assert mcp_tools("gone", {"command": "/no/such/program"}) == {}
    assert "MCP server gone isn't available" in capsys.readouterr().err
    with pytest.raises(MCPError, match="can't reach"):
        MCPServer("x", url="http://127.0.0.1:9/mcp", timeout=2).list_tools()


@pytest.mark.parametrize("settings, problem", [
    ({}, "needs either command"),
    ({"command": "npx", "url": "https://x"}, "not both"),
    ({"command": "npx", "args": "-y"}, "args should be a list"),
    ({"url": "ftp://x"}, "should start with http"),
    ({"command": "npx", "env": "X=1"}, "env should be a table"),
    ({"command": "npx", "tools": "add"}, "tools should be a list"),
    ({"command": "npx", "args": ["-y", "server"], "env": {"TOKEN": "@env:TOKEN"}}, None),
])
def test_mcp_settings_are_checked(settings, problem):
    found = check_settings(settings)
    assert (problem is None and found is None) or (problem and problem in found)


def test_an_agent_file_with_an_mcp_block_builds_its_tools(tmp_path, monkeypatch):
    from modulus.core.build import build_flows
    from modulus.core.project import load_project
    from tests.test_flow import project_problems

    script = tmp_path / "server.py"
    script.write_text(STDIO_SERVER)
    monkeypatch.setenv("CALC_TOKEN", "secret")
    agent = (f'[agent]\nllm = "m"\ntools = ["calc"]\n[provider.p]\ntype = "ollama"\n[llm.m]\nprovider = "p"\n'
             f'model = "x"\n[tool.calc]\ntype = "mcp"\ncommand = {json.dumps(sys.executable)}\n'
             f'args = [{json.dumps(str(script))}]\nenv = {{ TOKEN = "@env:CALC_TOKEN" }}\n')
    root = tmp_path / "project"
    assert not project_problems(root, {"agents/x.toml": agent, "flows/f.toml": '[step.a]\nagent = "x"'})
    flows, _, _ = build_flows(load_project(root), ["f"])
    built = flows["f"].agents["x"]
    assert sorted(built.tools) == ["calc_add", "calc_fail"]
    assert built.tools["calc_add"].server.env == {"TOKEN": "secret"}
