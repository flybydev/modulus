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
from modulus.core.resources.mcp import MCPError, MCPServer, check_settings, named_tools
from tests.support.fakes import ScriptedLLM, tool_call
from tests.support.paths import ROOT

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


def mcp_tools(block, settings):
    """One block's tools, as an agent that has only them gets them."""
    return named_tools(mcp.mcp_tools(block, settings))


STDIO_SERVER = f'''
import json, sys
sys.path.insert(0, {str(ROOT)!r})
from tests.core.agent.test_mcp import answer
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


@pytest.mark.parametrize("status, body, why", [
    (500, b"", "answered 500"), (200, b"<html>", "isn't valid JSON"), (200, [1], "isn't an object"),
    (302, b"", "redirects to")])
def test_errors_show_the_address_without_its_query(serve, status, body, why):
    port, _ = serve(lambda message: (status, {"Location": "/new?code=abc"}, body))
    server = MCPServer("x", url=f"http://127.0.0.1:{port}/mcp?version=2&k=standin")
    with pytest.raises(MCPError, match=why) as failed:
        server.list_tools()
    said = str(failed.value)
    assert f"http://127.0.0.1:{port}/mcp " in said and not any(part in said for part in ("standin", "version", "abc"))


def test_errors_dont_show_credentials_in_an_address_that_isnt_valid():
    # The port is read from what follows the user's colon, and http.client's error repeats it, or a query with a space
    wrong = []
    for address in ("someone:standin%2Fpw@127.0.0.1:9/mcp", "someone:stan/standin@127.0.0.1:9/mcp",
                    "someone:stan#standin@127.0.0.1:9/mcp", "someone:stan?standin@127.0.0.1:9/mcp",
                    "someone:stan din@127.0.0.1:9/mcp", "127.0.0.1:9/mcp?version=2&code=stan din"):
        with pytest.raises(MCPError) as failed:
            MCPServer("x", url=f"http://{address}", timeout=2).list_tools()
        said = str(failed.value)
        if "can't reach http://127.0.0.1:9/mcp: " not in said or "stan" in said or "someone" in said:
            wrong.append((address, said))
    assert not wrong
    assert mcp.shown_address("https://x.example:81/@scope/mcp") == "https://x.example:81/@scope/mcp"


def test_keys_in_the_address_and_the_arguments_are_taken_out_and_other_values_stay():
    url = "https://u:pw%2Fstandin-0@x.example/mcp?version=2&region=us-east-1&api_key=standin%2B1&access_token=standin-2"
    # What a server says -> what is left of it
    of_the_url = {"standin%2B1 or standin+1": "<redacted:api_key> or <redacted:api_key>",
                  "token standin-2": "token <redacted:access_token>",
                  "pw%2Fstandin-0, pw/standin-0": "<redacted:password>, <redacted:password>",
                  "version 2 in us-east-1": "version 2 in us-east-1"}
    args = ["-y", "some-server", "--api-key", "standin-3", "--token=standin-4", "--header", "Authorization: Bearer standin-5",
            "-e", "DB_PASSWORD=standin-6", "--db=postgres://u:standin-7@db.example/main", "--max-tokens", "4096",
            "--sort-key", "created_at",
            "--key-file", "/etc/desk.pem", "--region", "us-east-1", "--use-token", "--verbose", "-e", "DESK_TOKEN", "image-1"]
    of_the_args = {"bad standin-3": "bad <redacted:api-key>", "bad standin-4": "bad <redacted:token>",
                   "bad standin-5": "bad <redacted:Authorization>", "bad standin-6": "bad <redacted:DB_PASSWORD>",
                   "bad standin-7": "bad <redacted:password>"}
    ordinary = "-y some-server --max-tokens 4096 created_at /etc/desk.pem us-east-1 --verbose DESK_TOKEN image-1 db.example/main"
    of_the_args[ordinary] = ordinary
    wrong = [(said, left) for server, texts in ((MCPServer("x", url=url), of_the_url),
                                                (MCPServer("x", command="npx", args=args), of_the_args))
             for said, expected in texts.items() if (left := server.clean(said)) != expected]
    assert not wrong


def test_results_lose_the_configured_keys_and_nothing_else(serve):
    said = "Found 1 issue on port 5432 with standin-key-1, standin-key-2 and sk-abcdefghijklmnopqrstuvwx in us-east-1"
    port, _ = serve(lambda m: (200, {}, {"jsonrpc": "2.0", "id": m.get("id"),
                                         "result": {"content": [{"type": "text", "text": said}]}}))
    server = MCPServer("x", url=f"http://127.0.0.1:{port}/mcp?token=standin-key-2&region=us-east-1",
                       headers={"Authorization": "Bearer standin-key-1", "X-Port": "5432", "X-Page": "1"})
    assert server.call("find", {}) == said.replace("standin-key-1", "<redacted:Authorization>").replace(
        "standin-key-2", "<redacted:token>")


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


def built_agent(root, tools, blocks, functions=""):
    """The agent of a project whose file has these tool blocks, and what verify says of the project."""
    from modulus.core.build import build_agent
    from modulus.core.project import load_project
    from tests.core.flow.test_flow import project_problems

    agent = (f'[agent]\nllm = "m"\ntools = {json.dumps(tools)}\n[provider.p]\ntype = "ollama"\n[llm.m]\nprovider = "p"\n'
             f'model = "x"\n{blocks}')
    problems = project_problems(root, {"agents/x.toml": agent, "flows/f.toml": '[node.a]\nagent = "x"',
                                       "functions/own.py": functions})
    return (lambda: build_agent("x", load_project(root).agent_resources("x"))[0]), problems


def test_a_blocks_approve_function_decides_on_each_call(tmp_path, monkeypatch, serve):
    from modulus.core.build import load_function
    called = []

    def reply(message):
        if message["method"] == "tools/call":
            called.append(message["params"]["name"])
        return 200, {}, answer(message) or b""

    port, _ = serve(reply)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CALC_TOKEN", "standin-key")
    block = (f'type = "mcp"\nurl = "http://127.0.0.1:{port}/mcp"\nheaders = {{ Authorization = "@env:CALC_TOKEN" }}\n')
    functions = ("asked = []\ndef approve(*given):\n    asked.append(given)\n"
                 "    return 'not today' if given[2].get('a') == 13 else None\n")
    build, problems = built_agent(tmp_path, ["calc", "free"], f'[tool.calc]\n{block}read_only = true\n'
                                  f'approve = "functions/own.approve"\n[tool.free]\n{block}', functions)
    assert not problems
    tools = build().tools
    assert tools["calc_add"].call({"a": 1, "b": 1}) == "2"
    with pytest.raises(ValueError, match="not today"):
        tools["calc_add"].call({"a": 13, "b": 1})
    with pytest.raises(MCPError, match="it broke"):
        tools["calc_fail"].call({})
    assert called == ["add", "fail"]
    asked = load_function("functions/own.asked")
    # What the server says of the tool, not what the block does
    assert [given[:4] for given in asked] == [("calc", "add", {"a": 1, "b": 1}, True),
                                              ("calc", "add", {"a": 13, "b": 1}, True), ("calc", "fail", {}, False)]
    assert len({given[4] for given in asked}) == 1 and asked[0][4]
    # The block without the line shares the server, and runs unasked
    assert tools["free_add"].call({"a": 13, "b": 1}) == "14" and len(asked) == 3


def test_a_plain_setting_in_the_file_stays_in_results_and_keys_dont(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DESK_DATA", "/srv/data")
    # `add` says the variables it has, `fail` says them in an error
    (tmp_path / "server.py").write_text(STDIO_SERVER.replace("reply = answer(json.loads(line))", '''message = json.loads(line)
    reply = answer(message)
    if message["method"] == "tools/call":
        import os
        reply["result"]["content"][0]["text"] = " ".join(os.environ[n] for n in ("DATA", "DESK_TOKEN", "DB", "CACHE"))'''))

    def block(name, data):
        return (f'[tool.{name}]\ntype = "mcp"\ncommand = {json.dumps(sys.executable)}\nargs = ["server.py"]\n[tool.{name}.env]\n'
                f'DATA = "{data}"\nDESK_TOKEN = "standin-key"\nDB = "postgres://u:standin-pw@db.example/main"\n'
                f'CACHE = "redis://:pw@cache.example/0"\n')

    build, problems = built_agent(tmp_path, ["plain", "by_ref"], block("plain", "/srv/data") + block("by_ref", "@env:DESK_DATA"))
    assert not problems
    tools = build().tools
    hidden = "<redacted:DESK_TOKEN> <redacted:DB>db.example/main <redacted:CACHE>cache.example/0"
    # The same values once resolved, and still each block's own treatment
    assert tools["plain_add"].call({"a": 1, "b": 1}) == f"/srv/data {hidden}"
    assert tools["by_ref_add"].call({"a": 1, "b": 1}) == f"<redacted:DATA> {hidden}"
    for name in ("plain_fail", "by_ref_fail"):
        with pytest.raises(MCPError) as failed:
            tools[name].call({})
        assert str(failed.value) == "<redacted:DATA> <redacted:DESK_TOKEN> <redacted:DB> <redacted:CACHE>"


def test_keys_inside_a_plain_setting_and_values_that_are_also_a_key_are_taken_out_of_results():
    env = {"DB": "postgres://u:standin%2Fpw@db.example/main", "DSN": "host=db.example password=standin-2",
           "SAME": "standin-3"}
    server = MCPServer("x", command="npx", env=env, headers={"X-Key": "standin-3"}, plain=env)
    said = mcp._without(server._kept_from_results, "standin/pw standin%2Fpw standin-2 standin-3 db.example", 8)
    assert said == "<redacted:password> <redacted:password> <redacted:password> <redacted:X-Key> db.example"


@pytest.mark.parametrize("approve, problem", [
    ('"functions/own.missing"', "has no function missing"), ('""', "functions/<file>.<function>"),
    ("true", "functions/<file>.<function>")])
def test_an_approve_line_that_names_no_function_is_a_problem_and_never_lets_calls_through(tmp_path, monkeypatch, approve,
                                                                                          problem):
    monkeypatch.chdir(tmp_path)
    build, problems = built_agent(tmp_path, ["calc"], f'[tool.calc]\ntype = "mcp"\ncommand = "no-such-program"\n'
                                                      f'approve = {approve}\n', "def approve(*given): pass\n")
    assert any("MCP tool 'calc' has approve = " in p and problem in p for p in problems), problems
    with pytest.raises((AttributeError, ValueError)):
        build()


def test_mcp_tools_that_would_share_a_name_are_both_left_out(tmp_path, monkeypatch, serve, capsys):
    monkeypatch.chdir(tmp_path)
    long = "n" * 70

    def block(name, *tools):
        port, _ = serve(listing_of({"tools": [{"name": tool} for tool in tools]}))
        return f'[tool.{name}]\ntype = "mcp"\nurl = "http://127.0.0.1:{port}/mcp"\n'

    def listing_of(result):
        return lambda message: (200, {}, listing(result)(message))

    # Within one block (a character replaced, a name cut), across two, and with a function's name, listed after or before
    blocks = (block("a", "get.it", "get_it", f"{long}1", f"{long}2", "b_c", "own", "last", "fine") + block("a_b", "c", "fine")
              + "".join(f'[tool.{name}]\ntype = "function"\nfunction = "functions/own.own"\n' for name in ("a_own", "a_last")))
    build, problems = built_agent(tmp_path, ["a_own", "a", "a_b", "a", "a_last"], blocks, "def own(): return 'mine'\n")
    assert not problems
    tools = build().tools
    assert list(tools) == ["a_own", "a_fine", "a_b_fine", "a_last"]
    assert tools["a_own"].call({}) == tools["a_last"].call({}) == "mine"
    warned = capsys.readouterr().err
    assert "get.it of a and get_it of a would both be called a_get_it" in warned
    assert "b_c of a and c of a_b would both be called a_b_c" in warned
    assert f"{long}1 of a and {long}2 of a" in warned and "own of a would both be called a_own" in warned
    assert warned.count("would both be called") == 5 and "a_fine" not in warned


def test_an_agent_file_with_an_mcp_block_builds_its_tools(tmp_path, monkeypatch):
    from modulus.core.build import build_flows
    from modulus.core.project import load_project
    from tests.core.flow.test_flow import project_problems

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
