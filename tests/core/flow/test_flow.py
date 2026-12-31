# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Flow and deployment tests. Each agent gets a scripted LLM, so these run without models.
"""
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from modulus.core.models import DeploymentConfig, FlowConfig, NodeConfig, RouteConfig, StepConfig
from modulus.core.models.flow import EXIT
from modulus.core.nodes import NodeType, NodeTypes
from modulus.core.parser import TomlParser
from modulus.core.resources.agent import Agent
from modulus.core.resources.flow import Flow, FlowError, pick_route
from modulus.core.resources.human import Waiting
from modulus.core.resources.memory import LocalConversationMemory
from modulus.core.resources.tool import Function
from modulus.core.serving.deployment import Deployment
from tests.support.deployments import parse_deployment
from tests.support.fakes import ScriptedLLM, look
from tests.support.projects import AGENT, agents, last_input, project_problems


def node_functions(**functions):
    """Node types that each run a function of the text, the settings and the context."""
    types = NodeTypes()
    for name, run in functions.items():
        types.types[name] = NodeType(name=name, folder=Path("."), _module=SimpleNamespace(run=run))
    return types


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


def test_parallel_ends_are_combined():
    team = agents(a=["A"], b=["B"], c=["C"])
    flow = Flow(FlowConfig("f", steps={
        "a": StepConfig("a", "a", next=["b", "c"]),
        "b": StepConfig("b", "b"),
        "c": StepConfig("c", "c"),
    }), team)
    assert flow.run("go").output == "## b\n\nB\n\n## c\n\nC"


def test_steps_with_no_incoming_edges_all_get_the_input():
    team = agents(a=["A"], b=["B"], c=["C"])
    flow = Flow(FlowConfig("f", steps={
        "a": StepConfig("a", "a", next=["c"]),
        "b": StepConfig("b", "b", next=["c"]),
        "c": StepConfig("c", "c"),
    }), team)
    flow.run("go")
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


def test_text_nodes_run_through_chained_flows_to_outputs(tmp_path, capsys):
    team = agents(a=["first"], b=["second"])
    flows = {
        "one": Flow(FlowConfig("one", steps={"a": StepConfig("a", "a")}), team),
        "two": Flow(FlowConfig("two", steps={"b": StepConfig("b", "b")}), team),
    }
    config = DeploymentConfig("batch", nodes={
        "question": NodeConfig("question", "text", params={"text": "Why is the sky blue?"}),
        "one": NodeConfig("one", "flow", ["question"]),
        "two": NodeConfig("two", "flow", ["one"]),
        "print": NodeConfig("print", "console", ["two"]),
        "save": NodeConfig("save", "file", ["two"], {"path": "out/answer.md"}),
    })
    deployment = Deployment(config, flows, root=tmp_path)
    assert not deployment.serves_http

    deployment.run_text_nodes()
    assert last_input(team["a"]) == "Why is the sky blue?"
    assert last_input(team["b"]) == "first"
    assert "[print] second" in capsys.readouterr().out
    assert (tmp_path / "out/answer.md").read_text() == "second"


# ----------------------------
# Verify
# ----------------------------


def test_example_creates_a_valid_project(tmp_path, monkeypatch):
    from modulus.cli.commands.init import create_example
    from modulus.cli.commands.verify import verify_project
    from modulus.core.project import load_project

    monkeypatch.chdir(tmp_path)
    create_example(".")
    project = load_project(".")
    assert verify_project(project) == []
    assert set(project.agents) == {"researcher", "analyst", "verifier"}
    from modulus.cli.pick import runnable_flows
    assert runnable_flows(project) == ["app"] and project.flow_triggers("app") == ["ask", "chat"]


@pytest.mark.parametrize("flow, message", [
    ('[node.a]\nagent = "ghost"', "uses agent 'ghost'"),
    ('[node.a]\nagent = "x"\nnext = ["b"]\n[node.b]\nagent = "x"\nnext = ["a"]', "set 'start'"),
    ('[node.a]\nagent = "x"\n[node.b]\nagent = "x"\nroutes = [{ label = "l", to = "a" }, { label = "m", to = "@exit" }]\n'
     '[flow]\nstart = "a"', "never reached"),
    ('[node.a]\nagent = "x"\nroutes = [{ label = "l", to = "nope" }, { label = "m", to = "@exit" }]', "doesn't exist"),
    ('[node.a]\nagent = "x"\nnext = ["a"]\nroutes = [{ label = "l", to = "@exit" }, { label = "m", to = "@exit" }]',
     "both 'next' and 'routes'"),
    ('[node.a]\nagent = "x"\nroutes = [{ label = "l", to = "@exit", regex = "(" }, { label = "m", to = "@exit" }]',
     "invalid regex"),
])
def test_verify_flow_problems(tmp_path, flow, message):
    problems = project_problems(tmp_path, {"agents/x.toml": AGENT, "flows/f.toml": flow})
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
    from modulus.cli.commands.init import create_example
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

    class SyncLLM(ScriptedLLM):
        def __init__(self, *responses, barrier=None):
            super().__init__(*responses)
            self.barrier = barrier
            self.threads = set()
            self.lock = threading.Lock()
            self.active = 0
            self.max_active = 0

        def chat(self, *args, **kwargs):
            with self.lock:
                self.threads.add(threading.current_thread().name)
                self.active += 1
                self.max_active = max(self.max_active, self.active)
            try:
                if self.barrier is not None:
                    self.barrier.wait()
                return super().chat(*args, **kwargs)
            finally:
                with self.lock:
                    self.active -= 1

    fan = FlowConfig("fan", start=["split"], steps={
        "split": StepConfig("split", "split", next=["left", "right"]),
        "left": StepConfig("left", "left", next=["join"]),
        "right": StepConfig("right", "right", next=["join"]),
        "join": StepConfig("join", "join"),
    })
    barrier = threading.Barrier(2, timeout=2.0)
    team = {"split": Agent("split", ScriptedLLM("S")), "left": Agent("left", SyncLLM("L", barrier=barrier)),
            "right": Agent("right", SyncLLM("R", barrier=barrier)), "join": Agent("join", ScriptedLLM("J"))}
    events = []
    result = Flow(fan, team).run("go", on_event=events.append)
    assert result.output == "J"
    # The trace and the join's input keep the file's order, whichever branch finished first
    assert [e["step"] for e in result.trace] == ["split", "left", "right", "join"]
    assert last_input(team["join"]) == "## Request\n\ngo\n\n## From left\n\nL\n\n## From right\n\nR"
    assert team["left"].llm.threads != {threading.current_thread().name}

    # parallel = false: one at a time, as before
    fan.params["parallel"] = False
    order_lock = threading.Lock()
    active = [0]
    max_active = [0]
    seq_events = []

    class TrackingLLM(ScriptedLLM):
        def __init__(self, label, *responses):
            super().__init__(*responses)
            self.label = label

        def chat(self, *args, **kwargs):
            with order_lock:
                active[0] += 1
                max_active[0] = max(max_active[0], active[0])
                seq_events.append(("start", self.label))
            time.sleep(0.05)    # long enough for the other branch to start, if it may
            try:
                return super().chat(*args, **kwargs)
            finally:
                with order_lock:
                    seq_events.append(("end", self.label))
                    active[0] -= 1

    team["left"] = Agent("left", TrackingLLM("left", "L"))
    team["right"] = Agent("right", TrackingLLM("right", "R"))
    team["split"].llm.responses, team["join"].llm.responses = ["S"], ["J"]
    Flow(fan, team).run("go")
    assert max_active[0] == 1
    assert seq_events == [("start", "left"), ("end", "left"), ("start", "right"), ("end", "right")]


def test_one_agent_can_run_in_two_steps_at_the_same_time():
    import threading

    barrier = threading.Barrier(2, timeout=2.0)

    class BarrierLLM(ScriptedLLM):
        def chat(self, *args, **kwargs):
            barrier.wait()
            return super().chat(*args, **kwargs)

    both = FlowConfig("both", start=["a", "b"], steps={
        "a": StepConfig("a", "worker"), "b": StepConfig("b", "worker")})
    worker = Agent("worker", BarrierLLM("one", "two"))
    result = Flow(both, {"worker": worker}).run("go")
    assert sorted(e["output"] for e in result.trace) == ["one", "two"]
    assert [e["step"] for e in result.trace] == ["a", "b"]


def test_requests_in_different_conversations_run_at_the_same_time(tmp_path):
    import threading

    class ConcurrencyLLM(ScriptedLLM):
        def __init__(self, *responses):
            super().__init__(*responses)
            self.barrier = None
            self.lock = threading.Lock()
            self.active = 0
            self.max_active = 0

        def chat(self, *args, **kwargs):
            with self.lock:
                self.active += 1
                self.max_active = max(self.max_active, self.active)
            try:
                if self.barrier is not None:
                    self.barrier.wait()
                return super().chat(*args, **kwargs)
            finally:
                with self.lock:
                    self.active -= 1

    parser = TomlParser()
    llm = ConcurrencyLLM(*["ok"] * 6)
    team = {"a": Agent("a", llm)}
    flows = {"f": Flow(parser.parse_flow_text("f", '[node.a]\nagent = "a"'), team)}
    config = parse_deployment("d", '[terminal.chat]\ninput = "f"\n[flow.f]\ninput = "chat"')
    deployment = Deployment(config, flows, root=tmp_path)

    def two(first, second, barrier=None):
        llm.barrier = barrier
        llm.max_active = 0
        threads = [threading.Thread(target=deployment.push, args=("chat", "hi", s)) for s in (first, second)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return llm.max_active

    # Different conversations run side by side (both reach the barrier together)
    assert two("alice", "bob", barrier=threading.Barrier(2, timeout=2.0)) == 2
    # Same conversation takes turns
    assert two("alice", "alice") == 1
    # opt-out: one request at a time for the whole deployment
    config.params["one_at_a_time"] = True
    assert two("alice", "bob") == 1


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


def test_flow_isolation_worktree_runs_in_separate_worktree(tmp_path, monkeypatch):
    import subprocess
    from pathlib import Path

    from modulus.core.resources.agent import ORIGIN_BRANCH, ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE

    subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "Test"], check=True, capture_output=True)
    (tmp_path / "README.md").write_text("init\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-m", "init"], check=True, capture_output=True)
    orig_branch = subprocess.run(
        ["git", "-C", str(tmp_path), "rev-parse", "--abbrev-ref", "HEAD"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()

    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))

    observed = {}

    class ObservingLLM(ScriptedLLM):
        def chat(self, messages, system=None, tools=None, on_delta=None):
            ws = WORKSPACE_OVERRIDE.get()
            observed["ws"] = ws
            observed["origin_ws"] = ORIGIN_WORKSPACE.get()
            observed["origin_br"] = ORIGIN_BRANCH.get()
            if ws:
                observed["branch"] = subprocess.run(
                    ["git", "-C", ws, "rev-parse", "--abbrev-ref", "HEAD"],
                    check=True, capture_output=True, text=True,
                ).stdout.strip()
            return super().chat(messages, system=system, tools=tools, on_delta=on_delta)

    parser = TomlParser()
    cfg = parser.parse_flow_text("myflow", '[flow]\nisolation = "worktree"\n[node.a]\nagent = "a"')
    flow = Flow(cfg, {"a": Agent("a", ObservingLLM("done"))})

    assert WORKSPACE_OVERRIDE.get() is None
    flow.run("hi")

    assert observed["ws"] is not None
    assert Path(observed["ws"]).resolve() != tmp_path.resolve()
    assert observed["branch"].startswith("modulus/")
    assert Path(observed["origin_ws"]).resolve() == tmp_path.resolve()
    assert observed["origin_br"] == orig_branch
    assert WORKSPACE_OVERRIDE.get() is None
    assert not Path(observed["ws"]).exists()
    branches = subprocess.run(
        ["git", "-C", str(tmp_path), "branch", "--list", observed["branch"]],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert branches == ""


def test_flow_isolation_worktree_deletes_merged_branch_and_detached_head(tmp_path, monkeypatch):
    import subprocess
    from pathlib import Path

    from modulus.core.resources.agent import ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE

    subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "Test"], check=True, capture_output=True)
    (tmp_path / "README.md").write_text("init\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-m", "init"], check=True, capture_output=True)
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))

    observed = {}

    class MergingLLM(ScriptedLLM):
        def chat(self, messages, system=None, tools=None, on_delta=None):
            ws = WORKSPACE_OVERRIDE.get()
            orig_ws = ORIGIN_WORKSPACE.get()
            branch = subprocess.run(
                ["git", "-C", ws, "rev-parse", "--abbrev-ref", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            observed["branch"] = branch
            (Path(ws) / "feature.txt").write_text("hello\n")
            subprocess.run(["git", "-C", ws, "add", "feature.txt"], check=True, capture_output=True)
            subprocess.run(["git", "-C", ws, "commit", "-m", "add feature"], check=True, capture_output=True)
            subprocess.run(["git", "-C", orig_ws, "merge", "--no-edit", branch], check=True, capture_output=True)
            # Even if origin repo switches away from orig_br, merged branch should still be deleted
            subprocess.run(["git", "-C", orig_ws, "checkout", "-b", "other"], check=True, capture_output=True)
            return super().chat(messages, system=system, tools=tools, on_delta=on_delta)

    parser = TomlParser()
    cfg = parser.parse_flow_text("myflow", '[flow]\nisolation = "worktree"\n[node.a]\nagent = "a"')
    Flow(cfg, {"a": Agent("a", MergingLLM("done"))}).run("hi")

    remaining = subprocess.run(
        ["git", "-C", str(tmp_path), "branch", "--list", observed["branch"]],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert remaining == ""

    # Detached HEAD in origin repo should also clean up an empty flow branch
    subprocess.run(["git", "-C", str(tmp_path), "checkout", "--detach"], check=True, capture_output=True)
    detached_obs = {}

    class DetachedLLM(ScriptedLLM):
        def chat(self, messages, system=None, tools=None, on_delta=None):
            ws = WORKSPACE_OVERRIDE.get()
            detached_obs["branch"] = subprocess.run(
                ["git", "-C", ws, "rev-parse", "--abbrev-ref", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            return super().chat(messages, system=system, tools=tools, on_delta=on_delta)

    Flow(cfg, {"a": Agent("a", DetachedLLM("done"))}).run("hi")
    remaining = subprocess.run(
        ["git", "-C", str(tmp_path), "branch", "--list", detached_obs["branch"]],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert remaining == ""


def _init_git_repo(repo: Path):
    import subprocess
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True, capture_output=True)
    (repo / "a.txt").write_text("line1\n")
    (repo / "b.txt").write_text("b1\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def test_merge_flow_branch_with_dirty_origin_preserves_edits(tmp_path):
    import subprocess

    from modulus.core.resources.flow import merge_flow_branch

    repo = tmp_path / "repo"
    repo.mkdir()
    orig_br = _init_git_repo(repo)

    wt = tmp_path / "wt1"
    branch = "modulus/code-dirty1"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-b", branch, str(wt), "HEAD"],
                   check=True, capture_output=True)
    (wt / "a.txt").write_text("line1-from-branch\n")
    subprocess.run(["git", "-C", str(wt), "add", "a.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(wt), "commit", "-m", "update a"], check=True, capture_output=True)

    # Dirty the origin checkout with both tracked and untracked edits
    (repo / "b.txt").write_text("b1-uncommitted\n")
    (repo / "notes.txt").write_text("wip\n")

    ok, msg = merge_flow_branch(str(repo), orig_br, branch, worktree=str(wt))
    assert ok, msg
    assert (repo / "a.txt").read_text() == "line1-from-branch\n"
    assert (repo / "b.txt").read_text() == "b1-uncommitted\n"
    assert (repo / "notes.txt").read_text() == "wip\n"
    remaining = subprocess.run(
        ["git", "-C", str(repo), "branch", "--list", branch],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert remaining == ""
    subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)], capture_output=True)


def test_merge_flow_branch_dirty_origin_conflict_rolls_back(tmp_path):
    import subprocess

    from modulus.core.resources.flow import merge_flow_branch

    repo = tmp_path / "repo"
    repo.mkdir()
    orig_br = _init_git_repo(repo)

    wt = tmp_path / "wt2"
    branch = "modulus/code-conflict1"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-b", branch, str(wt), "HEAD"],
                   check=True, capture_output=True)
    (wt / "a.txt").write_text("from-branch\n")
    subprocess.run(["git", "-C", str(wt), "add", "a.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(wt), "commit", "-m", "branch edit"], check=True, capture_output=True)

    # Conflicting uncommitted edit on the same line in origin
    (repo / "a.txt").write_text("from-user-uncommitted\n")

    ok, msg = merge_flow_branch(str(repo), orig_br, branch, worktree=str(wt))
    assert not ok
    assert "conflict" in msg.lower()
    assert (repo / "a.txt").read_text() == "from-user-uncommitted\n"
    remaining = subprocess.run(
        ["git", "-C", str(repo), "branch", "--list", branch],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert branch in remaining
    subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)], capture_output=True)


def test_merge_flow_branch_concurrent_merges_serialize(tmp_path):
    import subprocess
    from concurrent.futures import ThreadPoolExecutor

    from modulus.core.resources.flow import merge_flow_branch

    repo = tmp_path / "repo"
    repo.mkdir()
    orig_br = _init_git_repo(repo)

    branches = []
    for i in range(3):
        wt = tmp_path / f"wt_{i}"
        br = f"modulus/code-conc{i}"
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-b", br, str(wt), "HEAD"],
                       check=True, capture_output=True)
        (wt / f"f{i}.txt").write_text(f"content-{i}\n")
        subprocess.run(["git", "-C", str(wt), "add", f"f{i}.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-m", f"add f{i}"], check=True, capture_output=True)
        branches.append((br, wt))

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda bw: merge_flow_branch(str(repo), orig_br, bw[0], worktree=str(bw[1])), branches))

    for ok, msg in results:
        assert ok, msg
    for i, (br, wt) in enumerate(branches):
        assert (repo / f"f{i}.txt").read_text() == f"content-{i}\n"
        remaining = subprocess.run(
            ["git", "-C", str(repo), "branch", "--list", br],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        assert remaining == ""
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)], capture_output=True)


def test_flow_token_totals():
    from modulus.core.resources.flow.engine import token_totals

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
