# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Flow and deployment tests. Each agent gets a scripted LLM, so these run without models.
"""
import json
import shutil
import threading
from contextlib import nullcontext
from pathlib import Path

import pytest

from modulus.core.git import flow_worktree
from modulus.core.git.flow_worktree import current_flow_worktree, in_read_only_checkout
from modulus.core.git.tidying import tidy_flow_branches, wait_for_tidying
from modulus.core.models import DeploymentConfig, FlowConfig, NodeConfig, RouteConfig, StepConfig
from modulus.core.models.flow import EXIT
from modulus.core.parser import TomlParser
from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE, Agent
from modulus.core.resources.flow import Flow, FlowError, merge_flow_branch, pick_route
from modulus.core.resources.human import Waiting
from modulus.core.resources.memory import LocalConversationMemory
from modulus.core.resources.tool import Function
from modulus.core.runs import RunStore
from modulus.core.serving.deployment import Deployment
from tests.support.fakes import ScriptedLLM, look
from tests.support.git_repos import commit_texts, flow_branches, git, init_repo
from tests.support.projects import AGENT, agents, last_input, node_functions, project_problems


def research_loop(max_rounds=3, verifier_routes=None):
    routes = verifier_routes or [
        RouteConfig("approved", EXIT, when="The answer is right"),
        RouteConfig("revise", "researcher", when="Something is wrong"),
    ]
    return FlowConfig("research", start=["researcher"], max_rounds=max_rounds, steps={
        "researcher": StepConfig("researcher", "researcher", next=["analyst"]),
        "analyst": StepConfig("analyst", "analyst", next=["verifier"]),
        "verifier": StepConfig("verifier", "verifier", routes=routes),
    })


def test_linear_flow_passes_the_request_and_the_previous_output():
    team = agents(a=["from a"], b=["from b"])
    flow = Flow(FlowConfig("f", steps={
        "a": StepConfig("a", "a", next=["b"]),
        "b": StepConfig("b", "b"),
    }), team)

    result = flow.run("why is the sky blue?")
    assert result.output == "from b"
    assert last_input(team["a"]) == "why is the sky blue?"
    assert last_input(team["b"]) == "## Request\n\nwhy is the sky blue?\n\n## From a\n\nfrom a"
    assert [t["step"] for t in result.trace] == ["a", "b"]


def test_loop_runs_until_the_verifier_approves():
    team = agents(
        researcher=["draft 1", "draft 2"],
        analyst=["analysis 1", "analysis 2"],
        verifier=["Missing sources.\nROUTE: revise", "Final answer.\n**ROUTE: approved**"],
    )
    result = Flow(research_loop(), team).run("question")

    assert result.output == "Final answer."
    assert [t["step"] for t in result.trace] == ["researcher", "analyst", "verifier"] * 2
    assert result.trace[2]["route"] == {"label": "revise", "to": "researcher", "how": "agent"}
    assert result.trace[-1]["exit"] is True
    # The second time round, the researcher sees its draft and the verifier's feedback (without the ROUTE line)
    second = last_input(team["researcher"])
    assert "## Your previous answer\n\ndraft 1" in second
    assert "## From verifier\n\nMissing sources." in second
    assert "ROUTE" not in second
    # The verifier is told how to choose
    assert "ROUTE: <label>" in team["verifier"].llm.systems[0]
    assert "- approved: The answer is right" in team["verifier"].llm.systems[0]


def test_max_rounds_stops_a_loop_that_never_approves():
    team = agents(researcher=[], analyst=[], verifier=["no\nROUTE: revise"] * 5)
    result = Flow(research_loop(max_rounds=2), team).run("question")

    assert [t["step"] for t in result.trace].count("researcher") == 2
    assert result.trace[-1]["dropped"] == ["researcher"]
    assert result.output == "no"


def test_a_matching_condition_beats_the_agents_choice():
    routes = [
        RouteConfig("approved", EXIT, contains="LGTM"),
        RouteConfig("revise", "researcher", when="Something is wrong"),
    ]
    route, output, how = pick_route(routes, "LGTM, ship it\nROUTE: revise")
    assert (route.label, output, how) == ("approved", "LGTM, ship it", "matched")

    route, _, how = pick_route(routes, "needs work")
    assert (route.label, how) == ("revise", "fallback")

    route, _, how = pick_route([RouteConfig("a", EXIT, regex=r"^ok\b"), RouteConfig("b", EXIT)], "OK then")
    assert (route.label, how) == ("a", "matched")


def test_fan_out_waits_for_every_branch_before_joining():
    team = agents(a=["A"], b=["B"], c=["C"], e=["E"], d=["D"])
    flow = Flow(FlowConfig("f", steps={
        "a": StepConfig("a", "a", next=["b", "c"]),
        "b": StepConfig("b", "b", next=["d"]),
        "c": StepConfig("c", "c", next=["e"]),
        "e": StepConfig("e", "e", next=["d"]),
        "d": StepConfig("d", "d"),
    }), team)

    result = flow.run("go")
    steps = [t["step"] for t in result.trace]
    assert steps.count("d") == 1 and steps[-1] == "d"
    joined = last_input(team["d"])
    assert "## From b\n\nB" in joined and "## From e\n\nE" in joined
    assert result.output == "D"


def test_a_gate_that_can_send_branches_back_still_waits_for_all_of_them():
    text = '''
[node.plan]
agent = "plan"
next = ["a", "b", "c"]
[node.a]
agent = "a"
next = ["gate"]
[node.b]
agent = "b"
next = ["gate"]
[node.c]
agent = "c"
next = ["gate"]
[node.gate]
agent = "gate"
routes = [{ label = "ok", to = "@exit", when = "x" }, { label = "a", to = "a", when = "y" },
          { label = "b", to = "b", when = "y" }, { label = "c", to = "c", when = "y" }]
'''
    team = agents(plan=["P"], a=["A"], b=["B"], c=["C"], gate=["ROUTE: ok"])
    flow = Flow(TomlParser().parse_flow_text("f", text), team)
    result = flow.run("go")
    assert [t["step"] for t in result.trace] == ["plan", "a", "b", "c", "gate"]
    assert all(f"## From {x}" in last_input(team["gate"]) for x in "abc")
    assert flow.loops == {("gate", "a"), ("gate", "b"), ("gate", "c")}


def test_steps_with_no_incoming_edges_all_get_the_input_and_parallel_ends_are_combined():
    team = agents(a=["A"], b=["B"], c=["C"])
    flow = Flow(FlowConfig("f", steps={
        "a": StepConfig("a", "a", next=["c"]),
        "b": StepConfig("b", "b"),
        "c": StepConfig("c", "c"),
    }), team)
    assert flow.run("go").output == "## b\n\nB\n\n## c\n\nC"
    assert last_input(team["a"]) == last_input(team["b"]) == "go"


# ----------------------------
# Deployments
# ----------------------------

def research_deployment(team):
    flow = Flow(research_loop(), team)
    config = DeploymentConfig("default", 8080, nodes={
        "ask": NodeConfig("ask", "api", ["research"], {"path": "/research", "trace": True}),
        "chat": NodeConfig("chat", "web", ["research"]),
        "research": NodeConfig("research", "flow", ["ask", "chat"]),
    })
    return Deployment(config, {"research": flow})


def approving_team():
    return agents(researcher=[], analyst=[], verifier=["yes\nROUTE: approved"] * 4)


def test_api_and_chat_nodes_serve_the_flow():
    from fastapi.testclient import TestClient

    from modulus.core.serving.fastapi_runtime import build_app

    client = TestClient(build_app(research_deployment(approving_team())))
    body = client.post("/research", json={"question": "why?"}).json()
    assert body["output"] == "yes"
    assert [s["step"] for s in body["trace"][0]["steps"]] == ["researcher", "analyst", "verifier"]

    reply = client.post("/chat", json={"message": "and?", "session_id": "s"}).json()
    assert reply["output"] == "yes"
    assert client.get("/chat").headers["content-type"].startswith("text/html")

    info = client.get("/_modulus/info").json()
    chat = next(n for n in info["nodes"] if n["name"] == "chat")
    assert chat["path"] == "/chat" and chat["flows"] == ["research"]


def test_plain_text_requests_and_bare_responses():
    from fastapi.testclient import TestClient

    from modulus.core.serving.fastapi_runtime import build_app

    team = agents(echo=["pong"])
    flow = Flow(FlowConfig("echo", steps={"echo": StepConfig("echo", "echo")}), team)
    config = DeploymentConfig("default", 8080, nodes={
        "ping": NodeConfig("ping", "api", ["echo"]),
        "echo": NodeConfig("echo", "flow", ["ping"]),
    })
    client = TestClient(build_app(Deployment(config, {"echo": flow})))
    assert client.post("/ping", content="ping", headers={"content-type": "text/plain"}).json() == "pong"
    assert last_input(team["echo"]) == "ping"


# ----------------------------
# Verify
# ----------------------------


def test_example_creates_a_valid_project(tmp_path, monkeypatch):
    from modulus.cli.commands.example import create_example
    from modulus.core.project import load_project
    from modulus.core.verify import verify_project

    monkeypatch.chdir(tmp_path)
    create_example(".")
    project = load_project(".")
    assert verify_project(project) == []
    assert set(project.agents) == {"researcher", "analyst", "verifier"}
    from modulus.cli.pick import runnable_flows
    assert runnable_flows(project) == ["app"] and project.flow_triggers("app") == ["ask", "chat"]


@pytest.mark.parametrize("flow, message", [
    ('[node.a]\nflow = "ghost"', "runs flow 'ghost', which doesn't exist"),
    ('[node.a]\nflow = "f"', "leads back here (f → f)"),
    ('[node.a]\nflow = "back"', "leads back here (f → back → f)"),
    ('[node.a]\nflow = "g"\ninput = "{nope}"', "unknown placeholder {nope}"),
    ('[node.a]\nflow = "g"\nurl = "x"', "has 'url', which a flow node doesn't take"),
    ('[node.a]\nagent = "x"\nflow = "g"', "both 'agent' and 'flow'"),
    ('[node.a]\nagent = "ghost"', "uses agent 'ghost'"),
    ('[node.a]\nagent = "x"\nnext = ["b"]\n[node.b]\nagent = "x"\nnext = ["a"]', "set 'start'"),
    ('[node.a]\nagent = "x"\n[node.b]\nagent = "x"\nroutes = [{ label = "l", to = "a" }, { label = "m", to = "@exit" }]\n'
     '[flow]\nstart = "a"', "never reached"),
    ('[node.a]\nagent = "x"\nroutes = [{ label = "l", to = "nope" }, { label = "m", to = "@exit" }]', "doesn't exist"),
    ('[node.a]\nagent = "x"\nnext = ["a"]\nroutes = [{ label = "l", to = "@exit" }, { label = "m", to = "@exit" }]',
     "both 'next' and 'routes'"),
    ('[node.a]\nagent = "x"\nroutes = [{ label = "l", to = "@exit", regex = "(" }, { label = "m", to = "@exit" }]',
     "invalid regex"),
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
def test_verify_flow_problems(tmp_path, flow, message):
    others = {"flows/g.toml": '[node.b]\nagent = "x"', "flows/back.toml": '[node.b]\nflow = "f"'}
    problems = project_problems(tmp_path, {"agents/x.toml": AGENT, "flows/f.toml": flow, **others})
    assert any(message in p for p in problems), problems


def test_a_loop_saves_only_each_steps_final_answer():
    session = LocalConversationMemory("session")
    team = agents(researcher=["draft 1", "draft 2"], analyst=[], verifier=["no\nROUTE: revise", "yes\nROUTE: approved"])
    team["researcher"].memories = [session]
    result = Flow(research_loop(), team).run("question", session_id="s1")

    turns = session.history("s1", "researcher")
    assert [(t.user, t.reply) for t in turns] == [("question", "draft 2")]
    saves = [e for t in result.trace if t["step"] == "researcher" for e in t["memory"] if e["direction"] == "save"]
    assert len(saves) == 1


def test_an_agent_needs_no_prompt(tmp_path):
    from modulus.core.build import build_agent
    from modulus.core.project import load_project

    problems = project_problems(tmp_path, {"agents/x.toml": AGENT.replace('prompt = "hi"\n', "")})
    assert problems == []
    config = load_project(tmp_path).agent_resources("x")
    assert config["agent"].prompt == ""
    agent, _ = build_agent("x", config)
    # Only the date, which the model doesn't know otherwise; `today = false` leaves it out
    import datetime
    assert agent._system_prompt(None) == f"Today is {datetime.date.today():%A, %-d %B %Y (%Y-%m-%d)}."
    agent.today = False
    assert agent._system_prompt(None) is None


def test_chat_can_stream_which_agent_is_working():
    import json

    from fastapi.testclient import TestClient

    from modulus.core.serving.fastapi_runtime import build_app

    team = agents(researcher=[], analyst=[], verifier=["no\nROUTE: revise", "yes\nROUTE: approved"])
    client = TestClient(build_app(research_deployment(team)))
    with client.stream("POST", "/chat", json={"message": "why?", "stream": True}) as response:
        assert response.headers["content-type"].startswith("application/x-ndjson")
        events = [json.loads(line) for line in response.iter_lines() if line]

    # Steps and flows only: agents also report each model call ("turn", "turn_done")
    kinds = [(e["event"], e.get("step")) for e in events if e["event"] not in ("turn", "turn_done")]
    assert kinds[0] == ("run", None) and events[0]["id"]
    assert kinds[1] == ("flow", None)
    assert kinds[2:5] == [("step", "researcher"), ("step_done", "researcher"), ("step", "analyst")]
    verifier_done = [e for e in events if e["event"] == "step_done" and e["step"] == "verifier"]
    assert [e["route"]["label"] for e in verifier_done] == ["revise", "approved"]
    assert verifier_done[-1]["exit"] is True
    second_researcher = [e for e in events if e["event"] == "step" and e["step"] == "researcher"][1]
    assert second_researcher["round"] == 2 and second_researcher["from"] == ["verifier"]
    assert events[-1]["event"] == "done" and events[-1]["output"] == "yes"
    # The request itself isn't changed by asking for progress
    assert last_input(team["researcher"]).startswith("## Request\n\nwhy?")


def test_a_flow_without_steps_is_an_error_not_an_empty_answer():
    from fastapi.testclient import TestClient

    from modulus.core.serving.fastapi_runtime import build_app

    config = DeploymentConfig("default", 8080, nodes={
        "chat": NodeConfig("chat", "web", ["empty"]),
        "empty": NodeConfig("empty", "flow", ["chat"]),
    })
    client = TestClient(build_app(Deployment(config, {"empty": Flow(FlowConfig("empty"), {})})), raise_server_exceptions=False)
    assert client.post("/chat", json={"message": "hi"}).status_code == 500
    lines = [line for line in client.post("/chat", json={"message": "hi", "stream": True}).text.splitlines() if line]
    assert "has no steps" in lines[-1] and '"error"' in lines[-1]


def test_run_refuses_a_deployment_with_problems(tmp_path, monkeypatch, capsys):
    from modulus.cli.commands.example import create_example
    from modulus.cli.commands.run import run

    monkeypatch.chdir(tmp_path)
    create_example(".")
    (tmp_path / "flows/research.toml").write_text('[flow]\ndescription = ""\n')
    (tmp_path / "flows/unused.toml").write_text('[node.a]\nagent = "ghost"\n')   # not in the deployment: ignored
    assert run(open_browser=False, pull=False) is False
    out = capsys.readouterr().out
    assert "flows/research.toml: The flow has no nodes yet" in out and "unused" not in out


class ThinkingLLM:
    """Thinks, then answers, streaming both when asked (like Ollama with think = true)."""

    def __init__(self, thinking, text, stop_reason="end_turn"):
        self.thinking, self.text, self.stop_reason = thinking, text, stop_reason
        self.streamed = False

    def get_model(self):
        return "thinker"

    def chat(self, messages, system=None, tools=None, on_delta=None):
        from modulus.core.resources.llm.messages import LLMResponse
        if on_delta:
            self.streamed = True
            for word in self.thinking.split(" "):
                on_delta("thinking", word + " ")
            on_delta("text", self.text)
        return LLMResponse(text=self.text, thinking=self.thinking, stop_reason=self.stop_reason)


def test_thinking_streams_live_and_is_kept_in_the_trace():
    import json

    from fastapi.testclient import TestClient

    from modulus.core.serving.fastapi_runtime import build_app

    verifier = Agent("verifier", ThinkingLLM("check the claim against the evidence", "Looks right.\nROUTE: approved"))
    team = {**agents(researcher=[], analyst=[]), "verifier": verifier}
    client = TestClient(build_app(research_deployment(team)))
    with client.stream("POST", "/chat", json={"message": "why?", "stream": True}) as response:
        events = [json.loads(line) for line in response.iter_lines() if line]

    deltas = [e for e in events if e["event"] == "delta"]
    assert {e["step"] for e in deltas} == {"verifier"}
    assert "".join(e["text"] for e in deltas if e["kind"] == "thinking").strip() == "check the claim against the evidence"
    assert [e["text"] for e in deltas if e["kind"] == "text"] == ["Looks right.\nROUTE: approved"]
    done = events[-1]
    step = done["trace"][0]["steps"][-1]
    assert done["output"] == "Looks right." and step["thinking"] == "check the claim against the evidence"
    assert "truncated" not in step

    # An API request streams too (so it can be stopped between tokens), and keeps the thinking in its trace
    body = client.post("/research", json={"question": "why?"}).json()
    assert body["output"] == "Looks right." and body["trace"][0]["steps"][-1]["thinking"]


def test_a_reply_cut_off_by_max_tokens_is_flagged():
    agent = Agent("verifier", ThinkingLLM("thinking for a long time", "", stop_reason="max_tokens"))
    result = Flow(FlowConfig("f", steps={"v": StepConfig("v", "verifier")}), {"verifier": agent}).run("q")
    assert result.trace[0]["truncated"] is True


def test_one_chat_page_reaches_every_running_deployment():
    from fastapi.testclient import TestClient

    from modulus.core.serving.fastapi_runtime import _Fixed, build_app

    def deployment(name, port, reply, chats):
        team = agents(echo=[reply] * 5)
        flow = Flow(FlowConfig("f", steps={"echo": StepConfig("echo", "echo")}), team)
        nodes = {c: NodeConfig(c, "web", ["f"], {"title": c.upper()}) for c in chats}
        nodes["f"] = NodeConfig("f", "flow", list(chats))
        return Deployment(DeploymentConfig(name, port, nodes=nodes), {"f": flow})

    a = deployment("default", 8090, "from default", ["chat"])
    b = deployment("research_station", 8091, "from research", ["chat", "chat_2"])
    hub = {"default": _Fixed(a), "research_station": _Fixed(b)}
    client = TestClient(build_app(a, hub=hub))   # the server on default's port

    assert client.get("/").headers["content-type"].startswith("text/html")
    listed = {d["deployment"]: d for d in client.get("/_modulus/deployments").json()}
    assert listed["default"]["home"] and not listed["research_station"]["home"]
    assert listed["research_station"]["port"] == 8091
    assert [c["name"] for c in listed["research_station"]["chats"]] == ["chat", "chat_2"]

    assert client.post("/_modulus/deployments/research_station/chat/chat_2", json={"message": "hi"}).json()["output"] == "from research"
    assert client.post("/_modulus/deployments/default/chat/chat", json={"message": "hi"}).json()["output"] == "from default"
    assert client.post("/_modulus/deployments/nope/chat/chat", json={"message": "hi"}).status_code == 404
    assert client.post("/_modulus/deployments/default/chat/f", json={"message": "hi"}).status_code == 404


def test_branches_that_are_ready_together_run_at_the_same_time():
    import time
    fan = FlowConfig("fan", start=["split"], steps={
        "split": StepConfig("split", "split", next=["left", "right"]),
        "left": StepConfig("left", "left", next=["join"]),
        "right": StepConfig("right", "right", next=["join"]),
        "join": StepConfig("join", "join"),
    })
    barrier, seen = threading.Barrier(2, timeout=2.0), []

    def meet(text):
        seen.append(threading.current_thread().name)
        barrier.wait()
        return text
    team = agents(split=["S"], left=[lambda: meet("L")], right=[lambda: meet("R")], join=["J"])
    result = Flow(fan, team).run("go")
    assert result.output == "J"
    # The trace and the join's input keep the file's order, whichever branch finished first
    assert [e["step"] for e in result.trace] == ["split", "left", "right", "join"]
    assert last_input(team["join"]) == "## Request\n\ngo\n\n## From left\n\nL\n\n## From right\n\nR"
    assert len(set(seen)) == 2

    # parallel = false: one at a time, as before
    fan.params["parallel"] = False
    order = []

    def alone(label):
        order.append(("start", label))
        time.sleep(0.05)    # long enough for the other branch to start, if it may
        order.append(("end", label))
        return label
    Flow(fan, agents(split=["S"], left=[lambda: alone("left")], right=[lambda: alone("right")], join=["J"])).run("go")
    assert order == [("start", "left"), ("end", "left"), ("start", "right"), ("end", "right")]


def test_one_agent_can_run_in_two_steps_at_the_same_time():
    barrier = threading.Barrier(2, timeout=2.0)
    both = FlowConfig("both", start=["a", "b"], steps={
        "a": StepConfig("a", "worker"), "b": StepConfig("b", "worker")})
    result = Flow(both, agents(worker=[lambda: str(barrier.wait())] * 2)).run("go")
    assert sorted(e["output"] for e in result.trace) == ["0", "1"]
    assert [e["step"] for e in result.trace] == ["a", "b"]


def test_flow_isolation_worktree_parsing():
    parser = TomlParser()
    cfg = parser.parse_flow_text("f", '[flow]\nisolation = "worktree"\n[node.a]\nagent = "a"')
    assert cfg.isolation == "worktree"

    cfg_none = parser.parse_flow_text("f", '[node.a]\nagent = "a"')
    assert cfg_none.isolation is None

    with pytest.raises(ValueError, match="isolation"):
        parser.parse_flow_text("f", '[flow]\nisolation = "invalid"\n[node.a]\nagent = "a"')

    # A node can say that it doesn't need the flow's worktree
    cfg = parser.parse_flow_text("f", '[flow]\nisolation = "worktree"\n[node.a]\nagent = "a"\nisolation = "none"\n'
                                      '[node.b]\nagent = "a"')
    assert cfg.steps["a"].isolation == "none" and cfg.steps["b"].isolation is None
    assert "isolation" not in cfg.steps["a"].params
    with pytest.raises(ValueError, match="node.a has invalid 'isolation'"):
        parser.parse_flow_text("f", '[node.a]\nagent = "a"\nisolation = "worktree"')


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    """The person's checkout, on main with a commit of a.txt and b.txt, which flows start from."""
    init_repo(tmp_path / "repo")
    commit_texts(tmp_path / "repo", "two files", a="line1\n", b="b1\n")
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path / "repo"))
    return tmp_path / "repo"


def here():
    return Path(WORKSPACE_OVERRIDE.get() or "")


def isolated(works, **flows):
    """The first of these isolated flows, which run one another. Each agent does its `works`, one each time it's run."""
    team = agents(**{name: [lambda do=do: do() or "done" for do in todo] for name, todo in ({"before": []} | works).items()})
    made = {}
    for name, nodes in flows.items():
        made[name] = Flow(TomlParser().parse_flow_text(name, f'[flow]\nisolation = "worktree"\n{nodes}'), team, flows=made)
    return next(iter(made.values()))


def run_isolated(work):
    """Run a flow in a worktree, whose agent does `work` in it."""
    isolated({"a": [lambda: work(here())]}, myflow='[node.a]\nagent = "a"').run("hi")


def test_flow_isolation_worktree_runs_in_separate_worktree(checkout):
    seen = []
    run_isolated(lambda folder: seen.append(
        (folder, git(folder, "branch", "--show-current"), ORIGIN_WORKSPACE.get(), ORIGIN_BRANCH.get())))
    [(folder, branch, origin, origin_branch)] = seen
    assert folder.is_absolute() and folder.resolve() != checkout.resolve() and branch.startswith("modulus/")
    assert Path(origin).resolve() == checkout.resolve() and origin_branch == "main"
    # Nothing of it is left
    assert WORKSPACE_OVERRIDE.get() is None and not folder.exists() and not flow_branches(checkout)


def test_flow_isolation_worktree_deletes_merged_branch_and_detached_head(checkout):
    def merge_it(folder):
        commit_texts(folder, "add feature", feature="hello\n")
        git(checkout, "merge", "--no-edit", git(folder, "branch", "--show-current"))
        # Even if origin repo switches away from its branch, merged branch should still be deleted
        git(checkout, "checkout", "-b", "other")
        seen.append(flow_branches(checkout))
    seen = []
    run_isolated(merge_it)
    assert len(seen[0]) == 1 and not flow_branches(checkout)

    # Detached HEAD in origin repo should also clean up an empty flow branch
    git(checkout, "checkout", "--detach")
    run_isolated(lambda folder: seen.append(flow_branches(checkout)))
    assert len(seen[1]) == 1 and not flow_branches(checkout)


OUTER = '[node.a]\nagent = "before"\nnext = ["b"]\n[node.b]\nflow = "inner"\nnext = ["c"]\n[node.c]\nagent = "after"\n'


def checkpoint_in(tmp_path):
    return RunStore(tmp_path, "d").create("r", "chat", "go", "s").checkpoint("chat")


def land(name):
    """Commit a file in the flow running here and merge it, as its merge step does."""
    commit_texts(here(), name, **{name: "1\n"})
    merged, message = merge_flow_branch(ORIGIN_WORKSPACE.get() or "", ORIGIN_BRANCH.get() or "",
                                        git(here(), "branch", "--show-current"), worktree=str(here()), base=ORIGIN_BASE.get())
    assert merged, message


@pytest.mark.parametrize("recorded", [False, True])
def test_an_isolated_flow_run_by_another_has_its_own_worktree_and_merges_into_the_others(checkout, tmp_path, recorded):
    folders, states = [], []

    def before():
        folders.append(here())
        commit_texts(here(), "outer", outer="outer\n")
        for name in ("staged", "a", "notes"):
            (here() / f"{name}.txt").write_text("the outer's\n")
        git(here(), "add", "staged.txt")
        states.append(git(here(), "status", "--porcelain"))

    def inner():
        folders.append(here())
        assert (here() / "outer.txt").exists() and current_flow_worktree() is None     # so its merge isn't queued
        assert [(here() / f"{name}.txt").read_text() for name in ("staged", "a", "notes")] == ["the outer's\n"] * 3
        land("inner")

    def after():
        folders.append(here())
        assert (here() / "inner.txt").exists() and not folders[1].exists() and current_flow_worktree()
        assert states == [git(here(), "status", "--porcelain")] and "A  staged.txt" in states[0]
        git(here(), "reset", "-q", "--hard")
        (here() / "notes.txt").unlink()
    flow = isolated({"before": [before], "inner": [inner], "after": [after]}, outer=OUTER, inner='[node.a]\nagent = "inner"')
    assert flow.run("go", checkpoint=checkpoint_in(tmp_path) if recorded else None).output == "done"
    assert folders[0] == folders[2] != folders[1]
    # Nothing merged the outer flow's work, so its branch is kept, with the inner one's work on it
    [branch] = flow_branches(checkout)
    assert git(checkout, "log", "--format=%s", f"main..{branch}").splitlines() == ["inner", "outer"]
    assert not (checkout / "inner.txt").exists() and not folders[0].exists()


@pytest.mark.parametrize("reads_first", [False, True])
def test_an_isolated_flow_works_in_the_repository_its_node_names_inside_another(checkout, tmp_path, reads_first):
    """Also while the outer flow has no worktree yet, and the checkout is read-only."""
    init_repo(tmp_path / "other")
    outer = OUTER.replace('"inner"', f'"inner"\nworkspace = "{tmp_path / "other"}"')
    outer = outer.replace('"before"', '"before"\nisolation = "none"').replace(
        'flow =', 'isolation = "none"\nflow =') if reads_first else outer

    def inner():
        assert current_flow_worktree() and not in_read_only_checkout()     # its merge may be queued, as in any checkout
        land("inner")
    flow = isolated({"inner": [inner], "after": [lambda: commit_texts(here(), "outer", outer="1\n")]},
                    outer=outer, inner='[node.a]\nagent = "inner"')
    flow.run("go", checkpoint=(checkpoint := checkpoint_in(tmp_path)))
    assert "merged_commit" not in checkpoint.record.data       # it would be taken for one of the outer's repository
    assert (tmp_path / "other" / "inner.txt").exists() and not flow_branches(tmp_path / "other")
    assert git(checkout, "log", "--format=%s", f"main..{flow_branches(checkout)[0]}") == "outer"


@pytest.mark.parametrize("lands_again", [False, True])
def test_an_inner_flows_work_isnt_lost_when_the_outer_one_has_merged_before_it(checkout, tmp_path, lands_again):
    (checkout / "notes.txt").write_text("the person's\n")
    isolated({"before": [lambda: land("outer")], "inner": [lambda: land("inner")],
              "after": [(lambda: land("last")) if lands_again else lambda: None]}, outer=OUTER, inner='[node.a]\nagent = "inner"').run("go")
    on = "main" if lands_again else flow_branches(checkout)[0]
    assert git(checkout, "show", f"{on}:inner.txt") == "1" and len(flow_branches(checkout)) == (not lands_again)


@pytest.mark.parametrize("runs", ["inner", "plain"])
def test_a_node_that_runs_an_isolated_flow_has_the_outer_ones_worktree_made_whatever_it_says(checkout, tmp_path, runs):
    """Also through a flow that isn't isolated: else the work would land on the person's branch."""
    nodes = '[node.a]\nagent = "before"\nisolation = "none"\nnext = ["b"]\n[node.b]\nisolation = "none"\nflow = '
    folders = []
    flow = isolated({"before": [lambda: folders.append(here())], "inner": [lambda: land("inner")]}, outer=f'{nodes}"{runs}"',
                    plain='[node.a]\nflow = "inner"', inner='[node.a]\nagent = "inner"')
    flow.flows["plain"].config.isolation = None
    flow.run("go", checkpoint=checkpoint_in(tmp_path))
    assert folders[0].resolve() == checkout.resolve() and not (checkout / "inner.txt").exists()
    assert [git(checkout, "show", f"{branch}:inner.txt") for branch in flow_branches(checkout)] == ["1"]


@pytest.mark.parametrize("how", ["as it was", "old record", "folders gone"])
def test_a_resumed_run_finds_the_worktree_of_each_flow_and_makes_none_for_a_finished_one(checkout, tmp_path, monkeypatch, how):
    """A record from before flows had one each names the outer flow's: the inner one gets its own on the way."""
    seen, made, stop, new = [], [], threading.Event(), flow_worktree._new_place
    monkeypatch.setattr(flow_worktree, "_new_place", lambda name, *rest: made.append(name) or new(name, *rest))

    def note(then=lambda: None):
        return lambda: seen.append(here()) or then()
    flow = isolated({"before": [note()], "inner": [note(stop.set)], "more": [note(lambda: land("more"))], "after": [note(lambda: 1 / 0), note()]},
                    outer=OUTER, inner='[node.a]\nagent = "inner"\nnext = ["b"]\n[node.b]\nagent = "more"')
    checkpoint = checkpoint_in(tmp_path)
    with pytest.raises(FlowError, match="Stopped"):
        flow.run("go", checkpoint=checkpoint, cancel=stop)
    if how == "old record":
        data = checkpoint.record.data
        data.pop("worktrees", None)
        data["worktree"].pop("flow", None)
    for folder in set(seen) if how == "folders gone" else ():
        shutil.rmtree(folder)
    for error in ("division by zero", None):        # the second time, the inner flow has finished
        checkpoint.record.save()
        checkpoint.record.data = json.loads(checkpoint.record.path.read_text())
        with pytest.raises(FlowError, match=error) if error else nullcontext():
            flow.run("go", checkpoint=checkpoint)
    outer, inner, more, *after = seen
    assert len({outer, *after}) == 1 + (how == "folders gone") and not {outer, *after} & {inner, more}
    assert after[0] == after[1] and (inner == more) == (how == "as it was")
    assert made == ["outer", "inner"] + ["inner"] * (how == "old record")
    assert not checkpoint.record.data.get("worktree") and not checkpoint.record.data.get("worktrees")


def test_the_same_isolated_flow_twice_at_once_and_inside_itself_has_a_worktree_each_time(checkout, tmp_path):
    both, folders, landed = threading.Barrier(2), [], []

    def work(name):
        folders.append(here())
        name == "deep" or both.wait(30)     # both have their worktree before either merges
        land(name)

    def after():
        folders.append(here())
        landed.extend(path.stem for path in here().glob("*.txt"))
    isolated({"twice": [lambda: work("one"), lambda: work("two")], "after": [after],
              "again": [lambda: folders.append(here()) or "deeper", lambda: work("deep"), lambda: land("back")]},
             outer='[node.a]\nflow = "twice"\nnext = ["c"]\n[node.b]\nflow = "twice"\nnext = ["c"]\n'
                   '[node.c]\nflow = "again"\nnext = ["d"]\n[node.d]\nagent = "after"',
             twice='[node.a]\nagent = "twice"',
             again='[node.a]\nagent = "again"\nnext = [{ to = "b", if = { contains = "deeper" } }, { to = "@exit", else = true }]\n'
                   '[node.b]\nflow = "again"\nnext = ["c"]\n[node.c]\nagent = "again"').run("go", checkpoint=checkpoint_in(tmp_path))
    assert len(set(folders)) == len(folders) == 5 and sorted(landed) == ["a", "b", "back", "deep", "one", "two"]


def test_work_an_inner_flow_doesnt_merge_stays_on_its_branch_and_a_warning_names_it(checkout, tmp_path, capfd):
    def after():
        assert not (here() / "inner.txt").exists()
        land("outer")
    isolated({"inner": [lambda: (here() / "inner.txt").write_text("1\n") and None], "after": [after]}, outer=OUTER,
             inner='[node.a]\nagent = "inner"').run("go", checkpoint=checkpoint_in(tmp_path))
    wait_for_tidying()
    assert tidy_flow_branches(str(checkout), "main") == [] and (checkout / "outer.txt").exists()
    [branch] = flow_branches(checkout)
    assert git(checkout, "show", f"{branch}:inner.txt") == "1" and (
        f"kept branch {branch} with unmerged commits: the next steps of the flow around it don't have that work" in capfd.readouterr().err)


def branch_with(checkout, name, **files):
    """A flow's branch with a commit of `files`, and its worktree."""
    folder = checkout.parent / name
    git(checkout, "worktree", "add", "-b", f"modulus/{name}", str(folder), "HEAD")
    commit_texts(folder, "work", **files)
    return f"modulus/{name}", str(folder)


@pytest.mark.parametrize("edits", [{"b": "b1-uncommitted\n", "notes": "wip\n"}, {"a": "from-user-uncommitted\n"}],
                         ids=["tracked and untracked", "on the same line"])
def test_merge_flow_branch_with_dirty_origin_preserves_edits_and_rolls_back_on_a_conflict(checkout, edits):
    branch, folder = branch_with(checkout, "dirty", a="line1-from-branch\n")
    for name, text in edits.items():
        (checkout / f"{name}.txt").write_text(text)
    ok, msg = merge_flow_branch(str(checkout), "main", branch, worktree=folder)
    assert ok is ("a" not in edits) and (ok or "conflict" in msg.lower()), msg
    for name, text in {"a": "line1-from-branch\n", **edits}.items():
        assert (checkout / f"{name}.txt").read_text() == text
    assert flow_branches(checkout) == ([] if ok else [branch])


def test_merge_flow_branch_concurrent_merges_serialize(checkout):
    from concurrent.futures import ThreadPoolExecutor

    branches = [branch_with(checkout, f"conc{i}", **{f"f{i}": f"content-{i}\n"}) for i in range(3)]
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda b: merge_flow_branch(str(checkout), "main", b[0], worktree=b[1]), branches))
    assert all(ok for ok, _ in results), results
    assert [(checkout / f"f{i}.txt").read_text() for i in range(3)] == [f"content-{i}\n" for i in range(3)]
    assert not flow_branches(checkout)


def test_flow_token_totals():
    from modulus.core.resources.flow.steps import token_totals

    class FakeLLM:
        def context_window(self):
            return 8192

    assert token_totals([], FakeLLM()) is None
    assert token_totals([{"output_tokens": 5}], FakeLLM()) is None
    totals = token_totals(
        [
            {"input_tokens": 100, "output_tokens": 20},
            {"input_tokens": 250, "output_tokens": None},
            {"input_tokens": 150, "output_tokens": 30},
        ],
        FakeLLM(),
    )
    assert totals == {"input": 500, "output": 50, "cached_input": 0, "cache_write": 0, "context_used": 250, "context": 8192}
    totals_no_ctx = token_totals([{"input_tokens": 10, "output_tokens": 5}], object())
    assert totals_no_ctx == {"input": 10, "output": 5, "cached_input": 0, "cache_write": 0, "context_used": 10, "context": None}


def test_an_on_max_rounds_step_can_grant_more_rounds():
    ran = []

    def work(text, cfg, ctx):
        ran.append("work")
        return "good" if ran.count("work") >= 5 else "bad"

    def limit(text, cfg, ctx):
        ran.append("limit")
        ctx.more_rounds()
        return "again"
    types = node_functions(work=work, limit=limit, same=lambda text, cfg, ctx: text)
    config = TomlParser().parse_flow_text("f", """
[flow]
start = "a"
max_rounds = 2
on_max_rounds = "limit"
[node.a]
type = "work"
next = ["b"]
[node.b]
type = "same"
next = [{ to = "a", if = { contains = "bad" } }, { to = "@exit", else = true }]
[node.limit]
type = "limit"
next = ["a"]
""")
    assert Flow(config, {}, node_types=types).run("go").output == "good"
    # It's asked again each time the rounds it granted are used up
    assert ran == ["work", "work", "limit", "work", "work", "limit", "work"], ran


def test_an_on_max_rounds_step_out_of_rounds_itself_is_not_run_again():
    ran = []

    def noted(text, cfg, ctx):
        ran.append(ctx.step)
        return f"{ctx.step} {ran.count(ctx.step)}"
    config = TomlParser().parse_flow_text("f", """
[flow]
start = "work"
max_rounds = 2
on_max_rounds = "check"
[node.work]
type = "noted"
next = [{ to = "redo", if = { contains = "work 1" } }, { to = "check", else = true }]
[node.redo]
type = "noted"
next = ["work"]
[node.check]
type = "noted"
next = ["work"]
""")
    result = Flow(config, {}, node_types=node_functions(noted=noted)).run("go")
    assert ran == ["work", "redo", "work", "check"]
    assert result.trace[-1]["dropped"] == ["work"] and "gave_up" not in result.trace[-1]
    assert result.output == "check 1"


def test_a_flow_ends_after_the_most_steps_it_may_run(monkeypatch):
    monkeypatch.setattr("modulus.core.resources.flow.engine.MAX_STEP_RUNS", 3)
    team = agents(researcher=[], analyst=[], verifier=["no\nROUTE: revise"] * 9)
    result = Flow(research_loop(max_rounds=9), team).run("question")
    assert [e["step"] for e in result.trace] == ["researcher", "analyst", "verifier", None]
    assert result.trace[-1]["error"] == "stopped after 3 steps"


def test_step_done_has_the_whole_text_only_where_an_agent_wrote_it_or_works_on_it():
    text = "x" * 400        # longer than the preview
    types = node_functions(write=lambda *_: text)
    config = TomlParser().parse_flow_text("f", """
[node.one]
type = "write"
next = ["two"]
[node.two]
type = "write"
next = ["a"]
[node.a]
agent = "a"
next = ["three"]
[node.three]
type = "write"
""")
    events = []
    Flow(config, agents(a=["my answer"]), node_types=types).run("go", on_event=events.append)
    done = {e["step"]: e for e in events if e["event"] == "step_done"}
    assert {name: e.get("answer") for name, e in done.items()} == {"one": None, "two": text, "a": "my answer", "three": None}
    assert done["one"]["preview"] == "x" * 300


def test_step_done_names_the_next_steps_as_people_see_them():
    config = TomlParser().parse_flow_text("f", """
[node.a]
agent = "a"
next = ["plain", "titled", "hidden", "node"]
[node.plain]
agent = "helper"
[node.titled]
agent = "helper"
title = "The helper"
[node.hidden]
flow = "inner"
title = ""
[node.node]
type = "say"
""")
    events, types = [], node_functions(say=lambda *_: "done")
    inner = Flow(FlowConfig("inner", steps={"say": StepConfig("say", type="say")}), {}, node_types=types)
    flow = Flow(config, agents(a=["go"], helper=["1", "2"]), node_types=types, flows={"inner": inner})
    flow.run("go", on_event=events.append)
    done = next(e for e in events if e["event"] == "step_done")
    assert done["next"] == ["plain", "titled", "hidden", "node"]
    assert done["next_shown"] == ["helper", "The helper"]


def test_an_answer_is_remembered_when_a_later_step_fails_and_ends_the_flow():
    team = {"a": Agent("a", ScriptedLLM("the answer"), memories=[LocalConversationMemory("m")])}

    def fail(text, cfg, ctx):
        raise ValueError("no")
    config = TomlParser().parse_flow_text(
        "f", '[node.a]\nagent = "a"\nnext = ["b"]\n[node.b]\ntype = "fail"\non_error = "@exit"\n')
    assert "no" in Flow(config, team, node_types=node_functions(fail=fail)).run("go", session_id="s").output
    assert [t.reply for t in team["a"].memories[0].history("s", "a")] == ["the answer"]


def test_a_flow_that_waits_says_which_step_does():
    def ask(text, cfg, ctx):
        raise Waiting("key", "Which one?")
    config = TomlParser().parse_flow_text("f", '[node.a]\ntype = "ask"\n[node.b]\ntype = "say"\n')
    with pytest.raises(Waiting) as waiting:
        Flow(config, {}, node_types=node_functions(ask=ask, say=lambda *_: "b")).run("go")
    assert waiting.value.step == "a"


def test_when_steps_side_by_side_fail_the_first_in_the_flows_order_is_reported():
    second_failed = threading.Event()

    def first(text, cfg, ctx):
        second_failed.wait(5)
        raise ValueError("the first")

    def second(text, cfg, ctx):
        second_failed.set()
        raise ValueError("the second")
    config = TomlParser().parse_flow_text("f", '[node.a]\ntype = "first"\n[node.b]\ntype = "second"\n')
    with pytest.raises(FlowError, match="the first") as raised:
        Flow(config, {}, node_types=node_functions(first=first, second=second)).run("go")
    assert raised.value.step == "a"
    assert [e["error"] for e in raised.value.trace] == ["ValueError: the first", "ValueError: the second"]


def test_agents_stopped_side_by_side_each_keep_a_turn():
    stop = threading.Event()
    both_started = threading.Barrier(2, action=stop.set)

    def reply():
        both_started.wait(5)
        return look(1)
    team = {name: Agent(name, ScriptedLLM(reply, "never"), tools={"look": Function("look", lambda n: f"page {n}")},
                        memories=[LocalConversationMemory("m")]) for name in "ab"}
    flow = Flow(FlowConfig("f", steps={"a": StepConfig("a", "a"), "b": StepConfig("b", "b")}), team)
    with pytest.raises(FlowError) as raised:
        flow.run("look at both", session_id="s", cancel=stop)
    assert raised.value.stopped
    for name, agent in team.items():
        [turn] = agent.memories[0].history("s", name)
        assert turn.stopped and turn.reply == "[stopped by the person]"
