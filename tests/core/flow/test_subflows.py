# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Flow steps: a step that runs another flow, so an agent can route a request to the flow that handles it.
"""
import threading

import pytest

from modulus.core.budget import budget_context, get_spend
from modulus.core.parser import TomlParser
from modulus.core.resources.agent import Agent
from modulus.core.resources.flow import Flow, FlowError
from modulus.core.runs import RunStore
from tests.support.fakes import PricedLLM, ScriptedLLM
from tests.support.projects import AGENT, agents, last_input, node_functions, project_problems

ROUTER = '''
[node.router]
agent = "router"
routes = [
    { label = "ask", to = "ask", when = "A question about the code" },
    { label = "code", to = "code", when = "A change to the code" },
]

[node.ask]
flow = "ask"

[node.code]
flow = "code"
'''


def build(texts, team, node_types=None):
    parser = TomlParser()
    flows = {}
    for name, text in texts.items():
        flows[name] = Flow(parser.parse_flow_text(name, text), team, node_types, flows=flows)
    return flows


def router_flows(router_reply):
    team = agents(router=[router_reply], explainer=["It counts words."], coder=["Added median."],
                  reviewer=["Looks good"])
    return build({
        "assistant": ROUTER,
        "ask": '[node.explainer]\nagent = "explainer"',
        "code": '[node.coder]\nagent = "coder"\nnext = ["reviewer"]\n[node.reviewer]\nagent = "reviewer"',
    }, team), team


def test_a_router_sends_the_request_to_the_flow_it_picks():
    flows, team = router_flows("ROUTE: code")
    result = flows["assistant"].run("add a median function")
    assert result.output == "Looks good"
    assert [e["step"] for e in result.trace] == ["router", "code"]
    code = result.trace[1]
    assert code["type"] == "flow" and code["flow"] == "code"
    assert [e["step"] for e in code["trace"]] == ["coder", "reviewer"]
    # The router answered with its route alone, so the flow gets the request as it was
    assert last_input(team["coder"]) == "add a median function"
    assert team["explainer"].llm.messages == []


def test_what_the_router_says_goes_along_with_the_request():
    flows, team = router_flows("They want to know about word counts.\nROUTE: ask")
    assert flows["assistant"].run("what does count do?").output == "It counts words."
    assert last_input(team["explainer"]) == ("## Request\n\nwhat does count do?\n\n"
                                             "## From router\n\nThey want to know about word counts.")


def test_input_template_chooses_what_the_flow_gets():
    team = agents(router=["noted\nROUTE: code"], coder=["done"], reviewer=["ok"], explainer=[])
    flows = build({
        "assistant": ROUTER.replace('flow = "code"', 'flow = "code"\ninput = "Task: {request}"'),
        "ask": '[node.explainer]\nagent = "explainer"',
        "code": '[node.coder]\nagent = "coder"\nnext = ["reviewer"]\n[node.reviewer]\nagent = "reviewer"',
    }, team)
    flows["assistant"].run("add median")
    assert last_input(team["coder"]) == "Task: add median"


def test_flow_step_events_are_nested():
    flows, _ = router_flows("ROUTE: code")
    events = []
    flows["assistant"].run("add median", on_event=events.append)
    steps = [(e["event"], e["flow"], e["step"], e.get("depth", 0)) for e in events if e["event"] in ("step", "step_done")]
    assert steps == [
        ("step", "assistant", "router", 0), ("step_done", "assistant", "router", 0),
        ("step", "assistant", "code", 0),
        ("step", "code", "coder", 1), ("step_done", "code", "coder", 1),
        ("step", "code", "reviewer", 1), ("step_done", "code", "reviewer", 1),
        ("step_done", "assistant", "code", 0),
    ]
    assert next(e for e in events if e["event"] == "step" and e["step"] == "code")["subflow"] == "code"


def test_a_failing_flow_fails_its_step_which_can_handle_it():
    team = {"router": Agent("router", ScriptedLLM("ROUTE: code")), "coder": Agent("coder", ScriptedLLM())}
    team["coder"].llm.chat = lambda *a, **k: (_ for _ in ()).throw(ConnectionError("model is down"))
    flows = build({
        "assistant": ROUTER.replace('flow = "code"', 'flow = "code"\non_error = "@exit"'),
        "ask": '[node.x]\nagent = "router"',
        "code": '[node.coder]\nagent = "coder"',
    }, team)
    result = flows["assistant"].run("add median")
    assert result.output.startswith("Step 'code' failed: Step 'coder' of flow 'code' failed")
    assert result.trace[1]["trace"][0]["step"] == "coder"


def test_a_flow_step_whose_flow_is_missing_fails():
    flows, _ = router_flows("ROUTE: code")
    del flows["code"]
    with pytest.raises(FlowError, match="there's no flow 'code'"):
        flows["assistant"].run("add median")


def test_stopping_stops_the_flow_inside_a_flow_step():
    flows, _ = router_flows("ROUTE: code")
    cancel = threading.Event()

    def stop_in_code(event):
        if event["event"] == "step" and event["step"] == "reviewer":
            cancel.set()

    with pytest.raises(FlowError) as info:
        flows["assistant"].run("add median", on_event=stop_in_code, cancel=cancel)
    assert info.value.stopped and info.value.step == "code"


def test_a_flow_step_stops_its_flow_at_its_time_limit_and_when_the_request_is_stopped():
    for timeout, message in ((0.1, "timed out after 0.1s"), (30, "Stopped during step 'outer'")):
        cancel, told = threading.Event(), threading.Event()

        def wait(text, cfg, ctx, timeout=timeout, cancel=cancel, told=told):
            if timeout == 30:
                cancel.set()
            if ctx.cancel.wait(5):
                told.set()
            return "late"
        flows = build({"f": f'[node.outer]\nflow = "inner"\ntimeout = {timeout}',
                       "inner": '[node.wait]\ntype = "wait"\nnext = ["more"]\n[node.more]\nagent = "never"'},
                      agents(never=[]), node_functions(wait=wait))
        with pytest.raises(FlowError, match=message) as raised:
            flows["f"].run("go", cancel=cancel)
        assert raised.value.stopped == (timeout == 30) and told.wait(2), message


def test_a_flow_that_two_steps_run_counts_twice_in_the_months_spending(tmp_path):
    store = RunStore(tmp_path, "d").create("r1", "chat", "go", None).store
    team = {"paid": Agent("paid", PricedLLM("1", "2"))}
    flows = build({"f": '[node.a]\nflow = "inner"\nnext = ["b"]\n[node.b]\nflow = "inner"',
                   "inner": '[node.paid]\nagent = "paid"'}, team)
    with budget_context(tmp_path, store, "r1"):
        flows["f"].run("go")
    assert get_spend(store) == pytest.approx(1.55 * 2)


def test_flows_that_run_each_other_stop_instead_of_recursing_forever():
    team = agents()
    flows = build({"a": '[node.b]\nflow = "b"', "b": '[node.a]\nflow = "a"'}, team)
    with pytest.raises(FlowError, match="nested more than"):
        flows["a"].run("hi")


@pytest.mark.parametrize("flows, message", [
    ({"f": '[node.a]\nflow = "ghost"'}, "runs flow 'ghost', which doesn't exist"),
    ({"f": '[node.a]\nflow = "g"', "g": '[node.b]\nflow = "f"'}, "leads back here (f → g → f)"),
    ({"f": '[node.a]\nflow = "f"'}, "leads back here (f → f)"),
    ({"f": '[node.a]\nflow = "g"\ninput = "{nope}"', "g": '[node.b]\nagent = "x"'}, "unknown placeholder {nope}"),
    ({"f": '[node.a]\nflow = "g"\nurl = "x"', "g": '[node.b]\nagent = "x"'}, "has 'url', which a flow node doesn't take"),
    ({"f": '[node.a]\nagent = "x"\nflow = "g"', "g": '[node.b]\nagent = "x"'}, "both 'agent' and 'flow'"),
])
def test_verify_flow_step_problems(tmp_path, flows, message):
    files = {"agents/x.toml": AGENT, **{f"flows/{n}.toml": t for n, t in flows.items()}}
    problems = project_problems(tmp_path, files)
    assert any(message in p for p in problems), problems


def test_a_served_flow_builds_the_flows_its_nodes_run(tmp_path, monkeypatch):
    from modulus.core.build import build_flows
    from modulus.core.project import load_project
    from modulus.core.serving.live import used_files

    monkeypatch.chdir(tmp_path)
    files = {
        "agents/x.toml": AGENT, "agents/y.toml": AGENT,
        "flows/top.toml": '[node.r]\nagent = "x"\nnext = ["c"]\n[node.c]\nflow = "inner"',
        "flows/inner.toml": '[node.y]\nagent = "y"',
        "flows/app.toml": '[node.c]\ntype = "web.chat"\nport = 9\nnext = ["top"]\n[node.top]\nflow = "top"\n'
                          'next = ["r"]\n[node.r]\ntype = "web.reply"',
    }
    assert project_problems(tmp_path, files) == []
    project = load_project(tmp_path)
    config = project.flow_service("app")
    assert project.deployment_flows(config) == ["app@c", "top", "inner"]
    assert project.flow_agents(["app"]) == ["x", "y"]
    used = used_files(project, config)
    assert {"flows/app.toml", "flows/inner.toml", "agents/y.toml"} <= set(used)
    flows, agents_, _ = build_flows(project, ["top"])
    assert set(flows) == {"top", "inner"} and set(agents_) == {"x", "y"}
    assert flows["top"].flows["inner"] is flows["inner"]
    assert flows["top"].agent_names() == ["x", "y"]
