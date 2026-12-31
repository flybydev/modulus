# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Conditional edges, error handling (retries, on_error, timeouts) and node types (steps that aren't agents).
"""
import json
import time
from pathlib import Path

import pytest

from modulus.core.models import ConditionConfig, DeploymentConfig, EdgeConfig, FlowConfig, NodeConfig, StepConfig
from modulus.core.models.flow import EXIT
from modulus.core.nodes import NodeContext, load_node_types
from modulus.core.nodes.text import check_template, loads_loose
from modulus.core.parser import TomlParser
from modulus.core.resources.agent import Agent
from modulus.core.resources.flow import Flow, FlowError, condition_holds
from modulus.core.resources.llm.messages import LLMResponse
from modulus.core.resources.tool import Function
from modulus.core.serving.deployment import Deployment
from tests.support.fakes import ScriptedLLM, tool_call
from tests.support.projects import AGENT, agents, last_input, node, node_types, project_problems


def step(name, agent=None, **kw):
    return StepConfig(name, agent or name, **kw)


# ----------------------------
# Conditional edges
# ----------------------------

def test_conditions():
    for condition, output, holds in [
        (ConditionConfig(contains="claim"), "One CLAIM here", True),
        (ConditionConfig(regex=r"^ok\b"), "OK then", True),
        (ConditionConfig(json="risk", op=">", value=0.8), '{"risk": 0.9}', True),
        (ConditionConfig(json="risk", op=">", value=0.8), 'Here you go:\n```json\n{"risk": 0.2}\n```', False),
        (ConditionConfig(json="verdict", value="Approved"), '{"verdict": "approved "}', True),
        (ConditionConfig(json="tags", op="contains", value="urgent"), '{"tags": ["urgent", "x"]}', True),
        (ConditionConfig(json="items.0.id", op="exists"), '{"items": [{"id": 1}]}', True),
        (ConditionConfig(json="risk", op=">", value=0.8), "not json at all", False),
        (ConditionConfig(contains="error", negate=True), "all fine", True),
        (ConditionConfig(contains="a", regex="b"), "a only", False),
        # Without an op or a value: whether it's there
        (ConditionConfig(json="a"), '{"a": 0}', True),
        (ConditionConfig(json="missing"), '{"a": 0}', False),
        (ConditionConfig(json="a"), "not json", False),
        (ConditionConfig(json="a", negate=True), '{"a": 1}', False),
        (ConditionConfig(json="missing", negate=True), '{"a": 1}', True),
        (ConditionConfig(json="a", op="bogus", value=1), '{"a": 1}', False),
    ]:
        assert condition_holds(condition, output) is holds, (condition, output)
    # A field `x` of the answer, compared with a value
    for x, op, value, holds in [
        ('"3.0"', "==", 3, True), ('"abc"', "==", 3, False), ("4", "!=", 3, True), ("3", "!=", 3, False),
        ('"  yes  "', "==", "Yes", True), ('"no"', "!=", "Yes", True),
        ("true", "==", True, True), ("1", "==", True, True), ("true", "==", False, False),
        ("6", ">", 5, True), ("5", ">", 5, False), ("5", ">=", 5, True), ("4", ">=", 5, False),
        ("4", "<", 5, True), ("5", "<", 5, False), ("5", "<=", 5, True), ("6", "<=", 5, False),
        ('"nan-text"', ">", 5, False),
        ('["bug", "ui"]', "contains", "bug", True), ('["bug", "ui"]', "contains", "sec", False),
        ('"fatal error"', "contains", "Err", True), ('"fatal error"', "contains", "ok", False),
        ('"prod"', "in", ["prod", "staging"], True), ('"dev"', "in", ["prod", "staging"], False),
        ('"prod"', "in", "prod", False),
    ]:
        assert condition_holds(ConditionConfig(json="x", op=op, value=value), f'{{"x": {x}}}') is holds, (x, op, value)


def triage(output):
    team = agents(analyst=[output], logger=["logged"], verifier=["verified"], alert=["alerted"], writer=["written"])
    flow = Flow(FlowConfig("triage", steps={
        "analyst": step("analyst", next=[
            EdgeConfig("logger"),
            EdgeConfig("verifier", ConditionConfig(contains="CLAIM")),
            EdgeConfig("alert", ConditionConfig(json="risk", op=">", value=0.8)),
            EdgeConfig("writer", otherwise=True),
        ]),
        "logger": step("logger"), "verifier": step("verifier"), "alert": step("alert"),
        "writer": step("writer"),
    }), team)
    return flow.run("q")


def test_every_edge_whose_condition_holds_is_taken():
    result = triage('CLAIM: {"risk": 0.95}')
    first = result.trace[0]
    assert first["next"] == ["logger", "verifier", "alert"] and first["skipped"] == ["writer"]
    assert {e["step"] for e in result.trace[1:]} == {"logger", "verifier", "alert"}


def test_else_is_taken_when_no_condition_holds():
    result = triage('{"risk": 0.1}')
    assert result.trace[0]["next"] == ["logger", "writer"]
    assert result.trace[0]["skipped"] == ["verifier", "alert"]
    assert result.output == "## logger\n\nlogged\n\n## writer\n\nwritten"


def test_a_join_only_waits_for_branches_that_were_taken():
    team = agents(a=['{"ok": true}'], b=["from b"], c=["never"], d=["joined"])
    flow = Flow(FlowConfig("f", steps={
        "a": step("a", next=[EdgeConfig("b"), EdgeConfig("c", ConditionConfig(json="ok", value=False))]),
        "b": step("b", next=["d"]), "c": step("c", next=["d"]), "d": step("d"),
    }), team)
    result = flow.run("q")
    assert [e["step"] for e in result.trace] == ["a", "b", "d"] and result.output == "joined"


def test_routes_take_an_if_condition_too():
    team = agents(v=['{"verdict": "revise"}', '{"verdict": "approved"}'], w=["draft", "draft 2"])
    parser = TomlParser()
    flow = Flow(parser.parse_flow_text("f", '''
[flow]
start = "w"

[node.w]
agent = "w"
next = ["v"]

[node.v]
agent = "v"
routes = [
    { label = "done", to = "@exit", if = { json = "verdict", value = "approved" } },
    { label = "again", to = "w", if = { json = "verdict", value = "revise" } },
]
'''), team)
    result = flow.run("q")
    assert [e["step"] for e in result.trace] == ["w", "v", "w", "v"]
    assert result.trace[-1]["route"]["how"] == "matched"


@pytest.mark.parametrize("key", ["next", "routes"])
@pytest.mark.parametrize("replies, called", [
    ([tool_call("approve", ok=True), "done"], True),
    ([tool_call("approve", ok=False), "approve"], False),   # the call failed
    (['approve({"ok": true}) -> approved'], False),         # only its words say so
])
def test_a_tool_condition_holds_only_for_a_call_that_succeeded(tmp_path, monkeypatch, key, replies, called):
    def approve(ok: bool) -> str:
        if not ok:
            raise ValueError("no")
        return "approved"
    monkeypatch.chdir(tmp_path)
    (tmp_path / "functions").mkdir()
    (tmp_path / "functions/seen.py").write_text(
        "import json\ndef calls(text, ctx):\n    return json.dumps(ctx.tool_calls['a'])\n")
    edges = {"next": '{ to = "yes", if = { tool = "approve" } }, { to = "no", else = true }',
             "routes": '{ label = "y", to = "yes", if = { tool = "approve" } }, { label = "n", to = "no" }'}[key]
    team = {"a": Agent("a", ScriptedLLM(*replies), "p", tools={"approve": Function("approve", approve)})}
    flow = Flow(TomlParser().parse_flow_text("f", f'''
[node.a]
agent = "a"
{key} = [{edges}]
[node.yes]
type = "function"
function = "functions/seen.calls"
[node.no]
type = "template"
template = "no"
'''), team, load_node_types(tmp_path), root=tmp_path)
    result = flow.run("q")
    assert [e["step"] for e in result.trace] == ["a", "yes" if called else "no"]
    if called:
        [call] = json.loads(result.output)
        assert (call["name"], call["arguments"], call["is_error"]) == ("approve", {"ok": True}, False)


def test_next_entries_parse_as_edges():
    parsed = TomlParser().parse_flow_text("f", '''
[node.a]
agent = "a"
next = [
    "b",
    { to = "c", if = { json = "risk", op = ">=", value = 0.8, not = true } },
    { to = "d", else = true },
]
''').steps["a"]
    assert parsed.next == [EdgeConfig("b"), EdgeConfig("c", ConditionConfig(json="risk", op=">=", value=0.8, negate=True)),
                           EdgeConfig("d", otherwise=True)]
    alone = TomlParser().parse_flow_text("f", '[node.a]\nagent = "a"\nnext = "b"\n').steps["a"]
    assert alone.next == [EdgeConfig("b")]


@pytest.mark.parametrize("text, message", [
    ('next = [{ to = "b", if = { contains = "x" }, else = true }]', "both 'if' and 'else'"),
    ('next = [{ to = "b", if = { json = "x", op = "~" } }]', "'op' is '~'"),
    ('next = [{ to = "b", if = { size = 3 } }]', "unknown key"),
    ('next = [{ if = { contains = "x" } }]', "missing 'to'"),
    ('retries = -1', "invalid 'retries'"),
])
def test_bad_edges_and_settings_are_parse_errors(text, message):
    with pytest.raises(ValueError, match=message):
        TomlParser().parse_flow_text("f", f'[node.a]\nagent = "a"\n{text}\n[node.b]\nagent = "a"\n')


@pytest.mark.parametrize("flow, message", [
    ('[node.a]\nagent = "x"\nnext = [{ to = "b", else = true }]\n[node.b]\nagent = "x"', "no conditional"),
    ('[node.a]\nagent = "x"\nnext = [{ to = "b", if = { json = "r", op = ">", value = "high" } }]\n[node.b]\nagent = "x"',
     "isn't a number"),
    ('[node.a]\ntype = "template"\ntemplate = "x"\nnext = [{ to = "b", if = { tool = "t" } }]\n[node.b]\nagent = "x"',
     "only an agent node calls tools"),
    ('[node.a]\nagent = "x"\nnext = [{ to = "b", if = { tool = "hand_ovr" } }]\n[node.b]\nagent = "x"',
     "Node 'a' edge to 'b' tests for a call to tool 'hand_ovr', which agent 'x' doesn't have"),
    ('[node.a]\nagent = "x"\nroutes = [{ label = "l", to = "@exit", if = { tool = "t", not = true } }, '
     '{ label = "m", to = "@exit" }]', "route 'l' tests for a call to tool 't', which agent 'x' doesn't have"),
    ('[node.a]\nagent = "x"\non_error = "nope"', "sends errors to node 'nope'"),
    ('[node.a]\ntype = "template"\nnext = ["b"]\n[node.b]\nagent = "x"', "needs 'template'"),
    ('[node.a]\ntype = "template"\ntemplate = "{nope}"', "unknown placeholder"),
    ('[node.a]\ntype = "http"\nurl = "x"\ncolour = "red"', "'colour' isn't a setting"),
    ('[node.a]\ntype = "teleport"', "isn't a node type"),
    ('[node.a]\ntype = "template"\ntemplate = "x"\nroutes = [{ label = "l", to = "@exit", when = "w" }, '
     '{ label = "m", to = "@exit", contains = "m" }]', "no agent to choose"),
])
def test_verify_new_flow_problems(tmp_path, monkeypatch, flow, message):
    monkeypatch.chdir(tmp_path)
    problems = project_problems(tmp_path, {"agents/x.toml": AGENT, "flows/f.toml": flow})
    assert any(message in p for p in problems), problems


@pytest.mark.parametrize("kind, code, cause", [
    ("step", "import nowhere_to_be_found\n", "ModuleNotFoundError: No module named 'nowhere_to_be_found'"),
    ("trigger", "raise ValueError('two\\nlines')\n", "ValueError: two lines"),
])
def test_a_node_type_that_cant_be_loaded_is_a_problem_of_one_line(tmp_path, monkeypatch, capsys, kind, code, cause):
    from modulus.cli.commands.run import headless_flow
    from modulus.core.project import load_project
    from modulus.core.serving.live import LiveDeployment, ReloadError
    from modulus.core.verify import verify_project

    monkeypatch.chdir(tmp_path)
    where = {"step": "nodes/broken", "trigger": "packs/pk/nodes/broken"}[kind]
    name = {"step": "broken", "trigger": "pk.broken"}[kind]
    files = {f"{where}/node.toml": f'[node]\nname = "broken"\nkind = "{kind}"\n', f"{where}/node.py": code}
    listed = f"{where}/node.py: node type '{name}' can't be loaded: {cause}"
    assert [p for p in project_problems(tmp_path, files) if "broken" in p] == [listed]

    # The same when a flow uses it, which doesn't start then
    flow = (f'[node.go]\ntype = "terminal.chat"\nnext = ["x"]\n[node.x]\ntype = "{name}"\nnext = ["out"]\n' if kind == "step"
            else f'[node.x]\ntype = "{name}"\nnext = ["out"]\n') + '[node.out]\ntype = "terminal.reply"'
    (tmp_path / "flows").mkdir()
    (tmp_path / "flows/f.toml").write_text(flow)
    assert [p for p in verify_project(load_project(".")) if "broken" in p] == [listed]
    with pytest.raises(ReloadError) as refused:
        LiveDeployment("f", Path(".")).start()
    assert refused.value.problems == [listed]
    (tmp_path / "flows/f.toml").write_text(f'[node.x]\ntype = "{name}"')
    assert not headless_flow("f", "go", "s", "text", None)
    assert f"Flow f can't run:\n  {listed}" in capsys.readouterr().err


@pytest.mark.parametrize("tool, known", [
    ("approve", True), ("unlisted", False), ("load_tools", True), ("load_skill", True),
    # A notes or mcp block is a set of tools: its own name isn't one of them
    ("read_note", True), ("save_note", True), ("delete_note", True), ("notes", False),
    ("my-server_anything", True), ("my-server", False), ("docs_find", True), ("docs_delete", False),
])
def test_verify_knows_the_names_an_agents_tools_are_called_by(tmp_path, monkeypatch, tool, known):
    monkeypatch.chdir(tmp_path)
    agent = AGENT.replace('llm = "m"', '''llm = "m"
tools = ["approve", "notes", "my-server", "docs"]
deferred_tools = ["approve"]
skills = "all"
memory = ["notebook"]''') + '''
[memory.notebook]
type = "notes"
[tool.approve]
type = "function"
function = "functions/f.approve"
[tool.unlisted]
type = "function"
function = "functions/f.approve"
[tool.notes]
type = "notes"
memory = "notebook"
[tool.my-server]
type = "mcp"
command = "server"
[tool.docs]
type = "mcp"
command = "server"
tools = ["find"]
'''
    problems = project_problems(tmp_path, {
        "agents/x.toml": agent, "functions/f.py": "def approve():\n    return 'ok'\n",
        "flows/f.toml": f'[node.a]\nagent = "x"\nnext = [{{ to = "b", if = {{ tool = "{tool}" }} }}]\n'
                        '[node.b]\nagent = "x"\n'})
    assert [p for p in problems if "tests for a call" not in p] == []
    assert (problems == []) is known, problems


# ----------------------------
# Errors
# ----------------------------

class FailingLLM(ScriptedLLM):
    """Raises for its first `failures` calls, then replies like ScriptedLLM."""

    def __init__(self, failures, *responses):
        super().__init__(*responses)
        self.failures = failures

    def chat(self, messages, system=None, tools=None, on_delta=None, timeout=None):
        if self.failures:
            self.failures -= 1
            raise ConnectionError("model server went away")
        return super().chat(messages, system, tools, on_delta)


def test_a_step_is_retried_before_it_fails():
    team = {"a": Agent("a", FailingLLM(2, "fine"))}
    events = []
    flow = Flow(FlowConfig("f", steps={"a": step("a", retries=2, retry_delay=0.01)}), team)
    result = flow.run("q", on_event=events.append)
    assert result.output == "fine" and result.trace[0]["attempts"] == 3
    # Each wait is twice the last
    assert [(e["attempt"], e["delay"]) for e in events if e["event"] == "retry"] == [(2, 0.01), (3, 0.02)]


def test_a_stop_while_a_step_waits_to_be_retried_ends_it():
    import threading
    failing, cancel = FailingLLM(1, "fine"), threading.Event()
    flow = Flow(FlowConfig("f", steps={"a": step("a", retries=1, retry_delay=0.01)}), {"a": Agent("a", failing)})
    events = []

    def watch(event):
        events.append(event["event"])
        if event["event"] == "retry":
            cancel.set()
    with pytest.raises(FlowError) as raised:
        flow.run("q", on_event=watch, cancel=cancel)
    assert raised.value.stopped and "attempts" not in raised.value.trace[0]
    assert events.count("turn") == 1 and events[-2:] == ["retry", "step_done"]


def test_an_unhandled_error_fails_the_flow_with_what_ran():
    team = {"a": Agent("a", ScriptedLLM("first")), "b": Agent("b", FailingLLM(5))}
    flow = Flow(FlowConfig("f", steps={"a": step("a", next=["b"]), "b": step("b", retries=1, retry_delay=0)}), team)
    with pytest.raises(FlowError) as raised:
        flow.run("q")
    assert raised.value.step == "b" and "model server went away" in str(raised.value)
    assert [e["step"] for e in raised.value.trace] == ["a", "b"] and raised.value.trace[1]["attempts"] == 2


def test_on_error_sends_the_error_to_another_step():
    team = {"a": Agent("a", FailingLLM(1)), "fallback": Agent("fallback", ScriptedLLM("sorry, try later"))}
    flow = Flow(FlowConfig("f", steps={"a": step("a", on_error="fallback"), "fallback": step("fallback")}), team)
    result = flow.run("q")
    assert result.output == "sorry, try later"
    assert "## Error from a\n\nStep 'a' failed: ConnectionError: model server went away" in last_input(team["fallback"])
    assert result.trace[0]["error"] == "ConnectionError: model server went away"


def test_on_error_exit_ends_the_flow_with_the_error():
    team = {"a": Agent("a", FailingLLM(1)), "b": Agent("b", ScriptedLLM())}
    flow = Flow(FlowConfig("f", steps={"a": step("a", on_error=EXIT, next=["b"]), "b": step("b")}), team)
    result = flow.run("q")
    assert result.output.startswith("Step 'a' failed") and [e["step"] for e in result.trace] == ["a"]


class SlowToolLLM(ScriptedLLM):
    def chat(self, messages, system=None, tools=None, on_delta=None, timeout=None):
        time.sleep(0.15)
        return tool_call("ping")


def test_an_agent_that_runs_out_of_time_fails():
    from modulus.core.resources.tool import Function

    def ping() -> str:
        """Ping."""
        return "pong"

    agent = Agent("a", SlowToolLLM(), tools={"ping": Function("ping", ping)})
    flow = Flow(FlowConfig("f", steps={"a": step("a", timeout=0.1)}), {"a": agent})
    with pytest.raises(FlowError, match="timed out after 0.1s"):
        flow.run("q")


def test_a_failed_request_answers_with_the_error_and_the_step():
    from fastapi.testclient import TestClient

    from modulus.core.serving.fastapi_runtime import build_app

    team = {"a": Agent("a", FailingLLM(9))}
    flow = Flow(FlowConfig("f", steps={"a": step("a")}), team)
    config = DeploymentConfig("d", 8080, nodes={
        "ask": NodeConfig("ask", "api", ["f"], {"trace": True}),
        "chat": NodeConfig("chat", "web", ["f"]),
        "f": NodeConfig("f", "flow", ["ask", "chat"]),
    })
    client = TestClient(build_app(Deployment(config, {"f": flow})))
    response = client.post("/ask", json={"message": "hi"})
    assert response.status_code == 500
    body = response.json()
    assert body["step"] == "a" and body["flow"] == "f" and "model server went away" in body["error"]
    assert body["trace"][0]["steps"][0]["error"]

    lines = client.post("/chat", json={"message": "hi", "stream": True}).text.splitlines()
    import json
    last = json.loads(lines[-1])
    assert last["event"] == "error" and last["step"] == "a" and last["trace"][0]["steps"][0]["step"] == "a"


# ----------------------------
# Node types
# ----------------------------


def test_builtin_node_types_load():
    types = load_node_types()
    assert {"function", "http", "template", "read_file", "write_file"} <= set(types.types)
    assert all(t.builtin and t.description for t in types.types.values())
    assert types.get("http").to_dict()["fields"][0]["key"] == "url"


def test_template_nodes_combine_earlier_outputs(tmp_path, monkeypatch):
    team = agents(researcher=['{"title": "Sky", "facts": ["blue"]}'], writer=["done"])
    flow = Flow(FlowConfig("f", steps={
        "researcher": step("researcher", next=["brief"]),
        "brief": node("brief", "template", template="Write about {input.title} ({from.researcher.facts.0}) "
                                                   "for {vars.audience}. Request: {request}", next=["writer"]),
        "writer": step("writer"),
    }), team, node_types(tmp_path, monkeypatch), tmp_path, {"audience": "pilots"})
    result = flow.run("why?")
    assert result.trace[1]["output"] == "Write about Sky (blue) for pilots. Request: why?"
    assert result.trace[1]["type"] == "template" and result.trace[1]["agent"] is None
    assert last_input(team["writer"]).endswith("## From brief\n\nWrite about Sky (blue) for pilots. Request: why?")


def test_function_and_file_nodes(tmp_path, monkeypatch):
    types = node_types(tmp_path, monkeypatch)
    (tmp_path / "functions").mkdir()
    (tmp_path / "functions/text.py").write_text(
        "def shout(text):\n    return text.upper()\n\n"
        "def stats(text, ctx):\n    return {'chars': len(text), 'step': ctx.step}\n")
    (tmp_path / "data").mkdir()
    (tmp_path / "data/note.md").write_text("hello")
    flow = Flow(FlowConfig("f", steps={
        "read": node("read", "read_file", path="data/{input}.md", next=["shout"]),
        "shout": node("shout", "function", function="functions/text.shout", next=["save"]),
        "save": node("save", "write_file", path="out/{session_id}.md", next=["stats"]),
        "stats": node("stats", "function", function="functions/text.stats"),
    }), {}, types, tmp_path)
    result = flow.run("note", session_id="s1")
    assert (tmp_path / "out/s1.md").read_text() == "HELLO"
    assert loads_loose(result.output) == {"chars": 5, "step": "stats"}


def test_file_nodes_stay_inside_the_project(tmp_path, monkeypatch):
    flow = Flow(FlowConfig("f", steps={"read": node("read", "read_file", path="{input}")}), {},
                node_types(tmp_path, monkeypatch), tmp_path)
    with pytest.raises(FlowError, match="outside the project"):
        flow.run("../../etc/passwd")


def test_http_nodes_fetch_and_push(tmp_path, monkeypatch):
    import httpx
    calls = []

    def fake_request(method, url, **kw):
        calls.append((method, url, kw))
        if "missing" in url:
            return httpx.Response(404, text="<html>Not Found</html>", headers={"content-type": "text/html"})
        if "fail" in url:
            return httpx.Response(503, text="down")
        return httpx.Response(200, json={"results": [{"summary": "sunny"}]})

    monkeypatch.setattr(httpx, "request", fake_request)
    monkeypatch.setenv("HOOK_TOKEN", "secret")
    types = node_types(tmp_path, monkeypatch)
    flow = Flow(FlowConfig("f", steps={
        "fetch": node("fetch", "http", url="https://api.test/weather?city={input|url}", json_path="results.0.summary",
                      next=["push"]),
        "push": node("push", "http", url="https://hooks.test/x", method="POST", json={"text": "Weather: {input}"},
                     headers={"Authorization": "Bearer {env.HOOK_TOKEN}"}, output="input"),
    }), {}, types, tmp_path)
    assert flow.run("New York").output == "sunny"
    assert calls[0][1] == "https://api.test/weather?city=New%20York"
    assert calls[1][2]["json"] == {"text": "Weather: sunny"}
    assert calls[1][2]["headers"] == {"Authorization": "Bearer secret"}

    broken = Flow(FlowConfig("f", steps={"fetch": node("fetch", "http", url="https://fail.test", retries=1,
                                                        retry_delay=0)}), {}, types, tmp_path)
    with pytest.raises(FlowError, match="returned HTTP 503 Service Unavailable: down"):
        broken.run("x")
    assert len([c for c in calls if "fail" in c[1]]) == 2

    # Retrying a 404 can't help
    missing = Flow(FlowConfig("f", steps={"fetch": node("fetch", "http", url="https://missing.test", retries=3,
                                                         retry_delay=0)}), {}, types, tmp_path)
    with pytest.raises(FlowError, match=r"HTTP 404 Not Found$"):
        missing.run("x")
    assert len([c for c in calls if "missing" in c[1]]) == 1


def test_a_slow_node_times_out(tmp_path, monkeypatch):
    types = node_types(tmp_path, monkeypatch)
    (tmp_path / "functions").mkdir()
    (tmp_path / "functions/slow.py").write_text("import time\n\ndef wait(text):\n    time.sleep(1)\n    return text\n")
    flow = Flow(FlowConfig("f", steps={
        "wait": node("wait", "function", function="functions/slow.wait", timeout=0.1, on_error="explain"),
        "explain": node("explain", "template", template="Sorry: {input}"),
    }), {}, types, tmp_path)
    assert flow.run("x").output == "Sorry: Step 'wait' failed: timed out after 0.1s"


CUSTOM_NODE = '''
[node]
name = "reverse"
version = "0.1.0"
description = "Reverses text"

[[field]]
key = "times"
kind = "number"
default = 1

[[field]]
key = "suffix"
kind = "string"
'''


def test_a_project_can_add_its_own_node_types(tmp_path, monkeypatch):
    folder = tmp_path / "nodes/reverse"
    folder.mkdir(parents=True)
    (folder / "node.toml").write_text(CUSTOM_NODE)
    (folder / "node.py").write_text(
        "def run(input, config, ctx):\n"
        "    for _ in range(int(config['times'])):\n        input = input[::-1]\n"
        "    ctx.log('reversed')\n    return input + config.get('suffix', '')\n")
    (tmp_path / "nodes/http").mkdir()
    (tmp_path / "nodes/http/node.toml").write_text('[node]\nname = "http"\n')
    (tmp_path / "nodes/broken").mkdir()
    (tmp_path / "nodes/broken/node.toml").write_text('[node]\nname = "other"\n')

    types = node_types(tmp_path, monkeypatch)
    assert types.get("reverse").version == "0.1.0" and not types.get("reverse").builtin
    assert "built-in" in types.errors["nodes/http"] and "must match" in types.errors["nodes/broken"]

    events = []
    monkeypatch.setenv("SUFFIX", "!")
    flow = Flow(FlowConfig("f", steps={"r": node("r", "reverse", suffix="@env:SUFFIX")}), {}, types, tmp_path)
    assert flow.run("abc", on_event=events.append).output == "cba!"
    assert {"event": "log", "text": "reversed", "step": "r"}.items() <= next(e for e in events if e["event"] == "log").items()

    problems = project_problems(tmp_path, {"flows/f.toml": '[node.r]\ntype = "reverse"\ntimes = "twice"'})
    assert any("'times' should be a number" in p for p in problems), problems
    assert any(p.startswith("nodes/broken:") for p in problems)


def test_templates_are_checked():
    assert check_template("{input} and {from.a.b|url} {{literal}}") is None
    assert "unknown placeholder" in check_template("{nope}")
    assert "needs a name" in check_template("{vars}")
    assert "unknown filter" in check_template("{input|base64}")
    assert "isn't part of a placeholder" in check_template("{ input }")


def test_node_context_render(tmp_path):
    ctx = NodeContext("f", "s", "req", [], {"a": '{"x": [1, 2]}'}, "sid", tmp_path, {"v": "V"}, input="in")
    assert ctx.render('{input}|{request}|{from.a.x.1}|{vars.v}|{session_id}|{from.missing}|{input|json}') == \
        "in|req|2|V|sid||in"


# ----------------------------
# Stopping
# ----------------------------

class SlowStreamLLM(ScriptedLLM):
    """Streams a long reply a word at a time, slowly."""

    def __init__(self):
        super().__init__()
        self.words_sent = 0

    def chat(self, messages, system=None, tools=None, on_delta=None, timeout=None):
        for _ in range(200):
            time.sleep(0.01)
            if on_delta:
                on_delta("text", "word ")
            self.words_sent += 1
        return LLMResponse(text="word " * 200)


class UntilStoppedLLM(ScriptedLLM):
    """Streams until the request is stopped (its on_delta raises), or 30 seconds at most."""

    def chat(self, messages, system=None, tools=None, on_delta=None, timeout=None):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            time.sleep(0.01)
            if on_delta:
                on_delta("text", "word ")
        return LLMResponse(text="gave up waiting to be stopped")


def test_a_stopped_flow_stops_inside_the_agent():
    import threading
    llm = SlowStreamLLM()
    team = {"a": Agent("a", llm), "b": Agent("b", ScriptedLLM())}
    flow = Flow(FlowConfig("f", steps={"a": step("a", next=["b"], retries=3, on_error="b"), "b": step("b")}), team)
    cancel = threading.Event()
    threading.Timer(0.1, cancel.set).start()
    with pytest.raises(FlowError) as raised:
        flow.run("q", cancel=cancel)
    # Neither retried nor handed to on_error: it was stopped, it didn't fail
    assert raised.value.stopped and raised.value.step == "a" and llm.words_sent < 50
    assert team["b"].llm.messages == [] and raised.value.trace[0]["error"] == "Stopped"


def test_requests_can_be_stopped_by_id_and_free_the_deployment():
    import json
    import threading

    from fastapi.testclient import TestClient

    from modulus.core.serving.fastapi_runtime import build_app

    # Busy until stopped, however slow the machine is to queue the second request
    team = {"a": Agent("a", UntilStoppedLLM())}
    config = DeploymentConfig("d", 8080, nodes={
        "ask": NodeConfig("ask", "api", ["f"]), "chat": NodeConfig("chat", "web", ["f"]),
        "f": NodeConfig("f", "flow", ["ask", "chat"]),
    })
    deployment = Deployment(config, {"f": Flow(FlowConfig("f", steps={"a": step("a")}), team)})
    client = TestClient(build_app(deployment))

    # A queued API request (waiting behind the chat below) can be stopped too
    queued = {}
    def ask():
        queued["response"] = client.post("/ask", json={"message": "second"})

    with client.stream("POST", "/chat", json={"message": "first", "stream": True}) as response:
        lines = response.iter_lines()
        run = json.loads(next(lines))
        assert run["event"] == "run"
        # Not fixed sleeps, for a busy machine: the first request is in step a (it reports "run" before it takes
        # the deployment's lock), and only then does the second start, and wait behind it
        def until(check):
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                listed = client.get("/_modulus/deployments").json()[0]["runs"]
                if check(listed):
                    break
                time.sleep(0.05)
            return listed
        until(lambda listed: any(r["id"] == run["id"] and r.get("step") == "a" for r in listed))
        waiter = threading.Thread(target=ask)
        waiter.start()
        listed = until(lambda listed: any(r["waiting"] for r in listed))
        assert {r["id"] for r in listed} >= {run["id"]} and any(r["waiting"] for r in listed)
        assert client.post(f"/_modulus/deployments/d/stop/{run['id']}").json() == {"stopped": [run["id"]]}
        events = [json.loads(line) for line in lines if line]
    assert events[-1]["event"] == "stopped" and events[-1]["step"] == "a"

    # The queued request then runs; stop everything that's left
    time.sleep(0.2)
    assert client.post("/_modulus/deployments/d/stop").json()["stopped"]
    waiter.join(5)
    assert queued["response"].status_code == 409 and queued["response"].json()["stopped"]
    assert deployment.runs == {}
    assert client.post("/_modulus/deployments/d/stop/nope").status_code == 404


# ----------------------------
# Progress details
# ----------------------------

class CountingLLM(ScriptedLLM):
    """ScriptedLLM that reports token counts, with an 8k context."""

    def __init__(self, *responses, input_tokens=1000):
        super().__init__(*responses)
        self.input_tokens = input_tokens

    def context_window(self):
        return 8192

    def chat(self, messages, system=None, tools=None, on_delta=None):
        response = super().chat(messages, system, tools, on_delta)
        response.input_tokens, response.output_tokens = self.input_tokens, 50
        self.input_tokens += 3000
        return response


def test_agents_report_turns_tool_calls_tokens_and_warnings():
    from modulus.core.resources.tool import Function

    def look(path: str) -> str:
        """Look at a file."""
        return "same content"

    thinking_aloud = LLMResponse(text="Let me look at the file.", tool_calls=tool_call("look", path="a.py").tool_calls)
    llm = CountingLLM(thinking_aloud, tool_call("look", path="a.py"), tool_call("look", path="a.py"), "done")
    agent = Agent("a", llm, tools={"look": Function("look", look)}, max_iter=5)
    events = []
    result = Flow(FlowConfig("f", steps={"a": step("a")}), {"a": agent}).run("q", on_event=events.append)

    kinds = [e["event"] for e in events if e["event"] in ("turn", "turn_done", "tool", "tool_done")]
    assert kinds[:4] == ["turn", "turn_done", "tool", "tool_done"]
    first_tool = next(e for e in events if e["event"] == "tool")
    assert first_tool["arguments"] == '{"path": "a.py"}' and first_tool["step"] == "a"
    assert next(e for e in events if e["event"] == "tool_done")["result"] == "same content"
    assert next(e for e in events if e["event"] == "turn")["max"] == 6

    warnings = [e["text"] for e in events if e["event"] == "warning"]
    assert any("3 times with the same result" in w for w in warnings)
    assert any("fills 85% of the model's context" in w for w in warnings)   # 7000 of 8192

    entry = result.trace[0]
    assert [t["turn"] for t in entry["turns"]] == [1, 2, 3, 4]
    assert entry["turns"][0]["text"] == "Let me look at the file." and entry["turns"][0]["calls"] == [0]
    assert entry["tokens"] == {"input": 1000 + 4000 + 7000 + 10000, "output": 200, "cached_input": 0, "cache_write": 0, "context_used": 10000, "context": 8192}
    assert len(entry["warnings"]) == 2


def test_a_loop_that_repeats_itself_is_flagged():
    team = agents(w=["draft", "draft", "draft"], v=["no\nROUTE: again"] * 3)
    flow = Flow(TomlParser().parse_flow_text("f", '''
[flow]
start = "w"
max_rounds = 3

[node.w]
agent = "w"
next = ["v"]

[node.v]
agent = "v"
routes = [{ label = "again", to = "w", when = "w" }, { label = "ok", to = "@exit", when = "ok" }]
'''), team)
    events = []
    result = flow.run("q", on_event=events.append)
    flagged = [e for e in events if e["event"] == "warning"]
    assert {(e["step"], e["text"].split(":")[0]) for e in flagged} == {("w", "same answer as its round 1"),
                                                                     ("w", "same answer as its round 2"),
                                                                     ("v", "same answer as its round 1"),
                                                                     ("v", "same answer as its round 2")}
    assert result.trace[2]["warnings"] == ["same answer as its round 1: the loop isn't making progress"]


def test_a_loop_out_of_rounds_goes_to_on_max_rounds():
    team = agents(w=["draft 1", "draft 2"], v=["no\nROUTE: again"] * 2)
    text = '''
[flow]
start = "w"
max_rounds = 2
on_max_rounds = "explain"

[node.w]
agent = "w"
next = ["v"]

[node.v]
agent = "v"
routes = [{ label = "again", to = "w", when = "w" }, { label = "ok", to = "@exit", when = "ok" }]

[node.explain]
type = "template"
template = "Gave up. Last draft: {from.w}. Last review: {input}"
'''
    flow = Flow(TomlParser().parse_flow_text("f", text), team, load_node_types())
    # Not a start step, though nothing leads to it
    assert flow.starts == ["w"]
    result = flow.run("q")
    assert [e["step"] for e in result.trace] == ["w", "v", "w", "v", "explain"]
    assert result.trace[3]["gave_up"] == "explain" and result.trace[3]["dropped"] == ["w"]
    assert result.output == "Gave up. Last draft: draft 2. Last review: no"


def test_verify_checks_on_max_rounds(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    problems = project_problems(tmp_path, {"agents/x.toml": AGENT, "flows/f.toml":
                                           '[flow]\non_max_rounds = "nope"\n[node.a]\nagent = "x"'})
    assert any("on_max_rounds names node 'nope'" in p for p in problems), problems
    (tmp_path / "ok").mkdir()
    fine = project_problems(tmp_path / "ok", {"agents/x.toml": AGENT, "flows/f.toml":
                                       '[flow]\non_max_rounds = "b"\nstart = "a"\n[node.a]\nagent = "x"\n[node.b]\nagent = "x"'})
    assert fine == [], fine


def test_an_agent_in_a_loop_can_leave_out_its_previous_answer():
    from modulus.core.nodes import load_node_types
    team = agents(reader=["first part's facts", "second part's facts"])
    text = '''
[flow]
start = "next"

[node.next]
type = "template"
template = "part"
next = ["reader"]

[node.reader]
agent = "reader"
previous_answer = false
routes = [{ label = "more", to = "next", contains = "first" }, { label = "done", to = "@exit", contains = "second" }]
'''
    Flow(TomlParser().parse_flow_text("f", text), team, load_node_types()).run("doc")
    assert "Your previous answer" not in last_input(team["reader"])


def test_downstream_sinks_stops_at_reply_nodes(tmp_path):
    """A sink behind a reply node (api/web/terminal) must not receive progress/failed from another branch."""
    (tmp_path / "nodes" / "sink_b").mkdir(parents=True)
    (tmp_path / "nodes" / "sink_b" / "node.toml").write_text('[node]\nname = "sink_b"\nkind = "reply"\n')
    (tmp_path / "nodes" / "sink_b" / "node.py").write_text(
        "CALLS = []\n"
        "def send(reply_to, message, config, ctx): CALLS.append(('send', message))\n"
        "def progress(reply_to, event, config, ctx): CALLS.append(('progress', event))\n"
        "def failed(reply_to, error, config, ctx): CALLS.append(('failed', error))\n"
    )
    team = {"a": Agent("a", ScriptedLLM(["ok"]))}
    flow_a = Flow(FlowConfig("fa", steps={"a": step("a")}), team)
    flow_b = Flow(FlowConfig("fb", steps={"a": step("a")}), team)
    config = DeploymentConfig("d", 8080, nodes={
        "src": NodeConfig("src", "text", [], {"text": "hi"}),
        "fa": NodeConfig("fa", "flow", ["src"], {"flow": "fa"}),
        "api": NodeConfig("api", "api", ["fa"], {"path": "/ask"}),
        "fb": NodeConfig("fb", "flow", ["api"], {"flow": "fb"}),
        "sb": NodeConfig("sb", "node", ["fb"], {"type": "sink_b"}),
    })
    dep = Deployment(config, {"fa": flow_a, "fb": flow_b}, root=tmp_path)
    assert [s.name for s in dep._downstream_sinks("src")] == []
    assert [s.name for s in dep._downstream_sinks("api")] == ["sb"]
    dep.push("src", "hi")
    assert dep.node_types.get("sink_b").module().CALLS == []


def test_waiting_for_the_persons_answer_does_not_count_against_a_nodes_timeout(tmp_path, monkeypatch):
    from modulus.core.resources.human import asking

    types = node_types(tmp_path, monkeypatch)
    (tmp_path / "functions").mkdir()
    # A merge that asks "commit these files too?" and is answered after its step's time is up
    (tmp_path / "functions/merge.py").write_text(
        "import time\nfrom modulus.core.resources.human import ask_user\n\n"
        "def merge(text):\n    time.sleep(0.05)\n    return 'merged: ' + ask_user('Commit them too?', ['yes', 'no'])\n")
    flow = Flow(FlowConfig("f", steps={"merge": node("merge", "function", function="functions/merge.merge", timeout=0.3)}),
                {}, types, tmp_path)

    def slow_answer(question, choices):
        time.sleep(0.6)
        return "yes"
    with asking(slow_answer):
        assert flow.run("x").output == "merged: yes"
    # The work itself is still timed
    (tmp_path / "functions/slow.py").write_text("import time\n\ndef wait(text):\n    time.sleep(1)\n    return text\n")
    slow = Flow(FlowConfig("f", steps={"wait": node("wait", "function", function="functions/slow.wait", timeout=0.3)}),
                {}, types, tmp_path)
    with asking(slow_answer), pytest.raises(FlowError, match="timed out after 0.3s"):
        slow.run("x")
