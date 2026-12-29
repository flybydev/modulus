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
from tests.fakes import ScriptedLLM, tool_call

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


@pytest.fixture
def serve():
    """Starts HTTP servers whose `reply(message)` gives (status, headers, body); returns the port and what each saw."""
    running = []

    def start(reply):
        seen = []

        class Server(BaseHTTPRequestHandler):
            def handle_any(self):
                message = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "{}")
                seen.append((message.get("method"), dict(self.headers)))
                status, headers, body = reply(message)
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

            do_GET = do_POST = handle_any

            def log_message(self, *args):
                pass

        httpd = HTTPServer(("127.0.0.1", 0), Server)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        running.append(httpd)
        return httpd.server_port, seen

    yield start
    for httpd in running:
        httpd.shutdown()
        httpd.server_close()


def test_a_redirect_never_carries_the_headers_or_the_session_on(serve):
    elsewhere, seen_elsewhere = serve(lambda message: (200, {}, {}))

    def reply(message):
        if message["method"] == "tools/list":
            return 302, {"Location": f"http://localhost:{elsewhere}/new?code=abc"}, b""
        return 200, {"Mcp-Session-Id": "s-1"}, answer(message) or b""

    port, _ = serve(reply)
    server = MCPServer("x", url=f"http://127.0.0.1:{port}/mcp", headers={"Authorization": "Bearer standin-key"})
    with pytest.raises(MCPError) as failed:
        server.list_tools()
    assert seen_elsewhere == []
    assert f"redirects to http://localhost:{elsewhere}/new," in str(failed.value) and "abc" not in str(failed.value)


def test_a_header_value_with_a_line_break_is_named_but_not_shown():
    server = MCPServer("x", url="http://127.0.0.1:9/mcp", headers={"X-Key": "standin\nkey"})
    with pytest.raises(MCPError, match="header X-Key has a line break") as failed:
        server.list_tools()
    assert "standin" not in str(failed.value)


def test_errors_dont_repeat_configured_values_a_server_echoes(serve):
    # The header as it is, its token alone, and a value that JSON writes with escapes
    said = 'refused Bearer standin-key-1: standin-key-1 is unknown, {"other": "a\\"b\\\\c-standin"}'
    port, _ = serve(lambda m: (200, {}, {"jsonrpc": "2.0", "id": m.get("id"), "error": {"message": said}}))
    over_http = MCPServer("x", url=f"http://127.0.0.1:{port}/mcp",
                          headers={"Authorization": "Bearer standin-key-1", "X-Other": 'a"b\\c-standin'})
    with pytest.raises(MCPError, match="refused") as failed:
        over_http.list_tools()
    assert "standin" not in str(failed.value) and "<redacted:Authorization> is unknown" in str(failed.value)

    # It exits a little after it spoke, so that what it said has been read by then
    script = ("import os, sys, time; sys.stdin.readline(); print('bad key', os.environ['KEY'], 'pin', os.environ['PIN'],"
              " file=sys.stderr, flush=True); time.sleep(0.3); sys.exit(1)")
    over_stdio = MCPServer("x", command=sys.executable, args=["-c", script], env={"KEY": "standin-key-2", "PIN": "4711"})
    with pytest.raises(MCPError, match="bad key <redacted:KEY> pin <redacted:PIN>") as failed:
        over_stdio.list_tools()
    assert "standin" not in str(failed.value)


def listing(result):
    """A server that starts well and answers tools/list with `result`."""
    return lambda message: {"jsonrpc": "2.0", "id": message["id"], "result": result} \
        if message["method"] == "tools/list" else answer(message) or b""


@pytest.mark.parametrize("reply, why", [
    (lambda message: b"<html>Sign in</html>", "isn't valid JSON"),
    (lambda message: [1, 2], "isn't an object"),
    (lambda message: {"id": message["id"], "error": "no"}, "initialize failed: no"),
    (lambda message: {"id": message["id"], "result": "hello"}, "result of initialize isn't an object"),
    (listing({"tools": {"add": {}}}), "isn't a list"),
    (listing({"tools": ["add"]}), "a tool without a name"),
    (listing({"tools": [{"name": "add", "inputSchema": "none"}]}), "inputSchema"),
    (listing({"tools": TOOLS, "nextCursor": "again"}), "has no end"),
])
def test_a_server_that_answers_wrongly_adds_no_tools_and_warns(serve, capsys, monkeypatch, reply, why):
    monkeypatch.setattr(mcp, "MAX_PAGES", 3, raising=False)
    asked = []

    def limited(message):
        asked.append(message)
        # Without a limit on the pages the client would ask for ever: this ends the test
        return (500, {}, b"") if len(asked) > 20 else (200, {"Content-Type": "application/json"}, reply(message))

    port, _ = serve(limited)
    assert mcp_tools("odd", {"url": f"http://127.0.0.1:{port}/mcp"}) == {}
    warning = capsys.readouterr().err
    assert "MCP server odd isn't available" in warning and why in warning


def test_a_server_that_closes_its_input_adds_no_tools_and_warns(capsys):
    # It answers initialize with its input closed already, so the next message can't be written
    script = ("import os, sys, time; sys.stdin.readline(); os.close(0);"
              "print('{\"id\": 1, \"result\": {}}', flush=True); time.sleep(30)")
    assert mcp_tools("deaf", {"command": sys.executable, "args": ["-c", script]}) == {}
    assert "the server closed its input" in capsys.readouterr().err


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
    assert not project_problems(root, {"agents/x.toml": agent, "flows/f.toml": '[node.a]\nagent = "x"'})
    flows, _, _ = build_flows(load_project(root), ["f"])
    built = flows["f"].agents["x"]
    assert sorted(built.tools) == ["calc_add", "calc_fail"]
    assert built.tools["calc_add"].server.env == {"TOKEN": "secret"}
