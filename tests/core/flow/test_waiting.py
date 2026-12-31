# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Runs that wait for an answer without running: an ask_user in a run whose sink can ask sends the question through the sink,
saves where it was, and ends the run's thread with the run "waiting". An answer from the run's source (possibly after a
restart) carries on: an agent from its pending tool call, a node step from the top, where its asks return the answers already
given. Most tests use a project's own source and sink node types and scripted models.
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from modulus.cli.commands.runs import runs as cli_runs
from modulus.core.models.deployment import DeploymentConfig, NodeConfig
from modulus.core.models.flow import EdgeConfig, FlowConfig, StepConfig
from modulus.core.nodes import NodeType
from modulus.core.resources.agent import Agent
from modulus.core.resources.flow import Flow
from modulus.core.resources.human import ask_user, asking, waiting
from modulus.core.resources.llm.messages import LLMResponse, ToolCall
from modulus.core.resources.tool import Function
from modulus.core.runs import RunStore
from modulus.core.serving.deployment import Deployment
from tests.support.deployments import deployment_of, serve_scripted
from tests.support.fakes import ScriptedLLM, tool_call
from tests.support.projects import outbox, write_files
from tests.support.waiting import wait_until

SOURCE_TOML = """
[node]
name = "inbox"
kind = "trigger"
version = "0.1.0"
description = "Takes messages and answers over HTTP"
"""

SOURCE_PY = """
import json


def _write(ctx, entry):
    with open(ctx.path("outbox.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\\n")


def ask(reply_to, question, choices, wait_key, config, ctx):
    _write(ctx, {"kind": "ask", "reply_to": reply_to, "question": question, "choices": choices,
                 "wait_key": wait_key})


def routes(config, ctx):
    def post(request):
        body = request.json()
        return {"accepted": ctx.start_run(body["text"], reply_to={"chat": body["chat"]})}

    def answer(request):
        body = request.json()
        try:
            run_id = ctx.resume_waiting(body["wait_key"], body["answer"])
        except KeyError:
            from modulus.core.nodes import HttpResponse
            return HttpResponse(404, "no such question")
        return {"resumed": run_id}

    def runs(request):
        return {"runs": ctx.runs()}

    return [("POST", "/messages", post), ("POST", "/answer", answer), ("GET", "/runs", runs)]
"""

SINK_TOML = """
[node]
name = "outbox"
kind = "reply"
version = "0.1.0"
description = "Writes what it gets to outbox.jsonl"
"""

SINK_PY = """
import json


def _write(ctx, entry):
    with open(ctx.path("outbox.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\\n")


def send(reply_to, message, config, ctx):
    _write(ctx, {"kind": "send", "reply_to": reply_to, "message": message})

"""

TOOLS_PY = """
from modulus.core.resources.human import ask_user


def ask(question: str) -> str:
    \"\"\"Ask the person who sent the request.\"\"\"
    return ask_user(question, ["blue", "green"])
"""

AGENT_TOML = """
[agent]
llm = "m"
tools = ["ask"]

[provider.local]
type = "ollama"

[llm.m]
provider = "local"
model = "scripted"

[tool.ask]
type = "function"
function = "functions/tools.ask"
"""

FLOW_TOML = """
[flow]
start = "helper"

[node.helper]
agent = "helper"
"""

MAIN_FLOW_TOML = """
[node.inbox]
type = "inbox"
port = 8766
next = ["paint"]

[node.paint]
flow = "paint"
next = ["outbox"]

[node.outbox]
type = "outbox"
"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    write_files(tmp_path, {
        "modulus.toml": "[vars]\n",
        "nodes/inbox/node.toml": SOURCE_TOML, "nodes/inbox/node.py": SOURCE_PY,
        "nodes/outbox/node.toml": SINK_TOML, "nodes/outbox/node.py": SINK_PY,
        "functions/tools.py": TOOLS_PY,
        "agents/helper.toml": AGENT_TOML,
        "flows/paint.toml": FLOW_TOML,
        "flows/main.toml": MAIN_FLOW_TOML,
    })
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _asked(root):
    return wait_until(lambda: [e for e in outbox(root) if e["kind"] == "ask"])


def _sent(root):
    return wait_until(lambda: [e for e in outbox(root) if e["kind"] == "send"])


def _start(client, text="paint it", chat="c1") -> str:
    return client.post("/hooks/inbox/messages", json={"text": text, "chat": chat}).json()["accepted"]


def test_a_question_goes_out_through_the_trigger_and_the_run_waits_without_running(project):
    deployment, llm, client = serve_scripted(project, tool_call("ask", question="Which color?"), "Painted it blue")
    run_id = _start(client)
    asked = _asked(project)
    assert asked[0]["question"] == "Which color?" and asked[0]["choices"] == ["blue", "green"]
    assert asked[0]["reply_to"] == {"chat": "c1"} and asked[0]["wait_key"]
    wait_until(lambda: RunStore(project, "main").get(run_id).status == "waiting")
    # Nothing is running for it while it waits, and the model was called once
    wait_until(lambda: deployment.active_runs() == [])
    assert len(llm.messages) == 1


def test_an_answer_carries_on_from_the_pending_question(project):
    deployment, llm, client = serve_scripted(project, tool_call("ask", question="Which color?"), "Painted it blue")
    run_id = _start(client)
    wait_key = _asked(project)[0]["wait_key"]
    wait_until(lambda: RunStore(project, "main").get(run_id).status == "waiting")

    response = client.post("/hooks/inbox/answer", json={"wait_key": wait_key, "answer": "blue"})
    assert response.status_code == 200 and response.json()["resumed"] == run_id
    # The resumed run finishes in the background: on a busy machine (tests in parallel) not straight away
    wait_until(lambda: RunStore(project, "main").get(run_id).status == "done")
    sent = _sent(project)
    assert sent == [{"kind": "send", "reply_to": {"chat": "c1"}, "message": "Painted it blue"}]
    # The model saw the answer as the tool's result, and wasn't asked to start over
    assert len(llm.messages) == 2
    assert "blue" in str(llm.messages[1][-1].content)
    assert RunStore(project, "main").get(run_id).status == "done"


def test_a_waiting_run_survives_a_restart(project):
    first, first_llm, first_client = serve_scripted(project, tool_call("ask", question="Which color?"), "never used")
    run_id = _start(first_client)
    wait_key = _asked(project)[0]["wait_key"]
    wait_until(lambda: RunStore(project, "main").get(run_id).status == "waiting")

    # A new process: new deployment, new agents, nothing in memory but what was saved
    second, second_llm, second_client = serve_scripted(project, "Painted it green")
    assert second_client.post("/hooks/inbox/answer", json={"wait_key": wait_key, "answer": "green"}).status_code == 200
    assert _sent(project)[0]["message"] == "Painted it green"
    assert len(first_llm.messages) == 1 and len(second_llm.messages) == 1
    # The restored conversation has the question the agent asked, and the answer as its result
    restored = second_llm.messages[0]
    assert any(getattr(m, "tool_calls", None) for m in restored)
    assert "green" in str(restored[-1].content)


def test_an_unknown_or_already_answered_question_is_refused(project):
    deployment, llm, client = serve_scripted(project, tool_call("ask", question="Which color?"), "Painted it blue")
    run_id = _start(client)
    wait_key = _asked(project)[0]["wait_key"]
    wait_until(lambda: RunStore(project, "main").get(run_id).status == "waiting")
    assert client.post("/hooks/inbox/answer", json={"wait_key": "nope", "answer": "x"}).status_code == 404
    assert client.post("/hooks/inbox/answer", json={"wait_key": wait_key, "answer": "blue"}).status_code == 200
    _sent(project)
    assert client.post("/hooks/inbox/answer", json={"wait_key": wait_key, "answer": "green"}).status_code == 404
    assert len(llm.messages) == 2


def test_waiting_runs_are_listed_but_not_resumed_without_an_answer(project):
    deployment, llm, client = serve_scripted(project, tool_call("ask", question="Which color?"), "Painted it blue")
    run_id = _start(client)
    _asked(project)
    wait_until(lambda: RunStore(project, "main").get(run_id).status == "waiting")
    assert run_id not in [r.id for r in RunStore(project, "main").resumable()]
    listed = client.get("/hooks/inbox/runs").json()["runs"]
    assert any(r["id"] == run_id and r["status"] == "waiting" for r in listed)


def test_without_a_trigger_that_can_ask_the_agent_hears_no_one_is_there(project):
    (project / "nodes/inbox/node.py").write_text(SOURCE_PY.replace("def ask(", "def _not_asking("))
    deployment, llm, client = serve_scripted(project, tool_call("ask", question="Which color?"), "I'll pick blue myself")
    run_id = _start(client)
    assert _sent(project)[0]["message"] == "I'll pick blue myself"
    # The reply is sent before the run is recorded as done
    wait_until(lambda: RunStore(project, "main").get(run_id).status == "done")
    assert len(llm.messages) == 2


def make_tool(fn):
    return Function(fn.__name__, fn)


def _sink_node_type(folder, ask_log: list, send_log: list) -> NodeType:
    class _Mod:
        @staticmethod
        def ask(reply_to, question, choices, wait_key, config, ctx):
            ask_log.append((reply_to, question, choices, wait_key))

        @staticmethod
        def send(reply_to, text, config, ctx):
            send_log.append((reply_to, text))

    return NodeType(name="test_sink", folder=folder, kind="reply", _module=_Mod)


def _source_node_type(folder) -> NodeType:
    class _Mod:
        pass

    return NodeType(name="test_source", folder=folder, kind="trigger", _module=_Mod)


def _wait_for_status(store: RunStore, run_id: str, status: str, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rec = store.get(run_id)
        if rec is not None and rec.status == status:
            return rec
        time.sleep(0.02)
    rec = store.get(run_id)
    raise AssertionError(f"Run {run_id} did not reach {status!r} (got {rec.status if rec else None!r})")


def _wait_for_question(ask_log: list, timeout: float = 5.0):
    # The run is saved as waiting before its question is delivered, so a test that
    # reads the question right after seeing "waiting" can be early.
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if ask_log:
            return ask_log[0]
        time.sleep(0.02)
    raise AssertionError("no question was delivered")


def _build_deployment(tmp_path, flow, ask_log, send_log):
    config = DeploymentConfig(
        name="dep",
        nodes={
            "src": NodeConfig(name="src", type="node", params={"type": "test_source"}),
            "work": NodeConfig(name="work", type="flow", inputs=["src"], params={"flow": flow.name}),
            "out": NodeConfig(name="out", type="node", inputs=["work"], params={"type": "test_sink"}),
        },
    )
    dep = Deployment(
        config=config,
        flows={flow.name: flow},
        root=tmp_path,
        vars={},
        node_types={
            "test_source": _source_node_type(tmp_path),
            "test_sink": _sink_node_type(tmp_path, ask_log, send_log),
        },
    )
    return dep, dep.run_store


def test_live_asker_wins_over_durable_waiter():
    waiter_calls = []
    asker_calls = []

    def live_asker(question, choices):
        asker_calls.append((question, choices))
        return "from-live"

    def durable_waiter(question, choices):
        waiter_calls.append((question, choices))
        return "unused-key"

    with waiting(durable_waiter), asking(live_asker):
        assert ask_user("Pick one?", ["a", "b"]) == "from-live"

    assert asker_calls == [("Pick one?", ["a", "b"])]
    assert waiter_calls == []


def test_concurrent_resume_waiting_resumes_once(tmp_path):
    ask_log: list = []
    send_log: list = []

    def ask_tool(question: str) -> str:
        return ask_user(question)

    llm = ScriptedLLM(
        LLMResponse(text="", tool_calls=[ToolCall("1", "ask_tool", {"question": "Color?"})]),
        "Got it!",
    )
    agent = Agent("a", llm, tools={"ask_tool": make_tool(ask_tool)})
    flow = Flow(
        FlowConfig(name="f", steps={"s": StepConfig(name="s", agent="a")}),
        {"a": agent},
    )
    dep, store = _build_deployment(tmp_path, flow, ask_log, send_log)
    ctx = dep._source_context(dep.config.nodes["src"])
    run_id = ctx.start_run("go", reply_to={"chat": 1})

    _wait_for_status(store, run_id, "waiting")
    wait_key = _wait_for_question(ask_log)[3]
    assert len(ask_log) == 1

    barrier = threading.Barrier(2)

    def attempt(answer: str):
        barrier.wait()
        try:
            return ("ok", ctx.resume_waiting(wait_key, answer))
        except KeyError:
            return ("key_error", None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt, ["blue", "red"]))

    assert sorted(o[0] for o in outcomes) == ["key_error", "ok"]
    _wait_for_status(store, run_id, "done")
    assert len(send_log) == 1
    assert send_log[0][1] == "Got it!"


def test_stop_clears_waiting_run(tmp_path):
    ask_log: list = []
    send_log: list = []

    def ask_tool(question: str) -> str:
        return ask_user(question)

    llm = ScriptedLLM(LLMResponse(text="", tool_calls=[ToolCall("1", "ask_tool", {"question": "Continue?"})]))
    agent = Agent("a", llm, tools={"ask_tool": make_tool(ask_tool)})
    flow = Flow(
        FlowConfig(name="f", steps={"s": StepConfig(name="s", agent="a")}),
        {"a": agent},
    )
    dep, store = _build_deployment(tmp_path, flow, ask_log, send_log)
    ctx = dep._source_context(dep.config.nodes["src"])
    run_id = ctx.start_run("go", reply_to={"chat": 1})

    _wait_for_status(store, run_id, "waiting")
    wait_key = _wait_for_question(ask_log)[3]

    stopped = dep.stop(run_id)
    assert run_id in stopped
    rec = store.get(run_id)
    assert rec is not None
    assert rec.status == "paused"
    assert rec.data.get("wait") is None

    with pytest.raises(KeyError):
        ctx.resume_waiting(wait_key, "yes")


def test_modulus_runs_cli_shows_waiting_question(tmp_path, monkeypatch, capsys):
    ask_log: list = []
    send_log: list = []

    def ask_tool(question: str) -> str:
        return ask_user(question)

    llm = ScriptedLLM(LLMResponse(text="", tool_calls=[ToolCall("1", "ask_tool", {"question": "Deploy to prod?"})]))
    agent = Agent("a", llm, tools={"ask_tool": make_tool(ask_tool)})
    flow = Flow(
        FlowConfig(name="f", steps={"s": StepConfig(name="s", agent="a")}),
        {"a": agent},
    )
    dep, store = _build_deployment(tmp_path, flow, ask_log, send_log)
    ctx = dep._source_context(dep.config.nodes["src"])
    run_id = ctx.start_run("go", reply_to={"chat": 1})
    _wait_for_status(store, run_id, "waiting")

    monkeypatch.chdir(tmp_path)
    (tmp_path / "modulus.toml").write_text("", encoding="utf-8")
    cli_runs()
    out = capsys.readouterr().out
    assert "waiting" in out
    assert "Deploy to prod?" in out


def test_multistep_cost_and_sibling_tool_calls_across_wait(tmp_path):
    ask_log: list = []
    send_log: list = []
    sibling_log: list = []

    def ask_tool(question: str) -> str:
        return ask_user(question)

    def echo_tool(tag: str) -> str:
        sibling_log.append(tag)
        return f"echo:{tag}"

    llm1 = ScriptedLLM(LLMResponse(text="step1-done", input_tokens=500_000, output_tokens=0))
    llm2 = ScriptedLLM(
        LLMResponse(
            text="",
            tool_calls=[
                ToolCall("1", "ask_tool", {"question": "Env?"}),
                ToolCall("2", "echo_tool", {"tag": "after"}),
            ],
            input_tokens=300_000,
            output_tokens=0,
        ),
        LLMResponse(text="all-done", input_tokens=300_000, output_tokens=0),
    )
    llm1.price = {"input": 0.10, "output": 0.0}  # $0.10 per 1M input tokens -> $0.05
    llm2.price = {"input": 0.10, "output": 0.0}  # $0.10 per 1M input tokens -> $0.03 + $0.03
    a1 = Agent("a1", llm1)
    a2 = Agent("a2", llm2, tools={"ask_tool": make_tool(ask_tool), "echo_tool": make_tool(echo_tool)})
    flow = Flow(
        FlowConfig(
            name="f",
            steps={
                "s1": StepConfig(name="s1", agent="a1", next=[EdgeConfig(to="s2")]),
                "s2": StepConfig(name="s2", agent="a2"),
            },
        ),
        {"a1": a1, "a2": a2},
    )
    dep, store = _build_deployment(tmp_path, flow, ask_log, send_log)
    ctx = dep._source_context(dep.config.nodes["src"])
    run_id = ctx.start_run("start", reply_to={"chat": 1})

    _wait_for_status(store, run_id, "waiting")
    wait_key = _wait_for_question(ask_log)[3]
    ctx.resume_waiting(wait_key, "staging")

    rec = _wait_for_status(store, run_id, "done")
    assert send_log == [({"chat": 1}, "all-done")]
    assert sibling_log == ["after"]
    # Second LLM call received both tool results (ask_tool and echo_tool)
    tool_msg = llm2.messages[1][-1]
    assert [r.tool_call_id for r in tool_msg.tool_results] == ["1", "2"]
    assert [r.content for r in tool_msg.tool_results] == ["staging", "echo:after"]
    # Cost: 0.05 (step1) + 0.03 (step2 pre-wait) + 0.03 (step2 post-wait) = 0.11
    assert rec.data["cost"] == pytest.approx(0.11)


def test_source_start_run_carries_max_cost_and_runs_report_cost(tmp_path):
    flow = Flow(FlowConfig(name="f", steps={"s": StepConfig(name="s", agent="a")}),
                {"a": Agent("a", ScriptedLLM("hi"))})
    dep, store = _build_deployment(tmp_path, flow, [], [])
    ctx = dep._source_context(dep.config.nodes["src"])
    seen = threading.Event()
    caps: list = []

    def fake_push(origin, text, session_id=None, **kw):
        caps.append(kw["event"].max_cost)
        seen.set()
    dep.push = fake_push
    run_id = ctx.start_run("go", reply_to={"chat": 1}, max_cost=0.25)
    assert seen.wait(5)
    assert caps == [0.25]
    row = next(r for r in ctx.runs() if r["id"] == run_id)
    assert "cost" in row and "wait" in row


def test_each_run_records_its_own_cost_when_runs_of_one_flow_overlap(tmp_path):
    """Parallel tasks run the same flow; a run that ends after another started must not record the other's cost."""
    slow_started, release = threading.Event(), threading.Event()

    class _ByRequestLLM(ScriptedLLM):
        price = {"input": 1.0, "output": 0.0}

        def chat(self, messages, system=None, tools=None, on_delta=None):
            text = str(messages[-1])
            if "slow" in text:
                slow_started.set()
                assert release.wait(5)
                return LLMResponse(text="slow done", input_tokens=500_000, output_tokens=0)  # $0.50
            return LLMResponse(text="fast done", input_tokens=20_000, output_tokens=0)  # $0.02

    flow = Flow(FlowConfig(name="f", steps={"s": StepConfig(name="s", agent="a")}),
                {"a": Agent("a", _ByRequestLLM())})
    dep, store = _build_deployment(tmp_path, flow, [], [])
    ctx = dep._source_context(dep.config.nodes["src"])
    slow = ctx.start_run("slow", reply_to={"chat": 1})
    assert slow_started.wait(5)
    fast = ctx.start_run("fast", reply_to={"chat": 2})
    _wait_for_status(store, fast, "done")
    release.set()
    slow_rec = _wait_for_status(store, slow, "done")

    assert store.get(fast).data["cost"] == pytest.approx(0.02)
    assert slow_rec.data["cost"] == pytest.approx(0.50)


APPROVAL_STEP_TOML = """
[node]
name = "approve"
kind = "step"
version = "0.1.0"
description = "Asks for an approval, then a cost centre"
"""

APPROVAL_STEP_PY = """
from modulus.core.resources.human import ask_user


def run(input, config, ctx):
    ok = ask_user(f"Approve {input}?", ["approve", "decline"])
    if ok != "approve":
        return f"declined: {ok}"
    centre = ask_user("Which cost centre?")
    return f"approved {input} on {centre}"
"""

APPROVAL_FLOW_TOML = """
[flow]
start = "approve"

[node.approve]
type = "approve"
"""


@pytest.fixture
def approval_project(tmp_path, monkeypatch):
    write_files(tmp_path, {
        "modulus.toml": "[vars]\n",
        "nodes/inbox/node.toml": SOURCE_TOML, "nodes/inbox/node.py": SOURCE_PY,
        "nodes/outbox/node.toml": SINK_TOML, "nodes/outbox/node.py": SINK_PY,
        "nodes/approve/node.toml": APPROVAL_STEP_TOML, "nodes/approve/node.py": APPROVAL_STEP_PY,
        "flows/paint.toml": APPROVAL_FLOW_TOML,
        "flows/main.toml": MAIN_FLOW_TOML,
    })
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _serve(root: Path):
    from fastapi.testclient import TestClient

    from modulus.core.serving.fastapi_runtime import build_app

    return TestClient(build_app(deployment_of(root)))


def _asks(root, n):
    return wait_until(lambda: (lambda a: a if len(a) >= n else None)([e for e in outbox(root) if e["kind"] == "ask"]))


def test_a_node_step_asks_waits_and_carries_on_with_each_answer(approval_project):
    client = _serve(approval_project)
    run_id = _start(client, text="a new drill")
    first = _asks(approval_project, 1)[0]
    assert first["question"] == "Approve a new drill?" and first["choices"] == ["approve", "decline"]
    wait_until(lambda: RunStore(approval_project, "main").get(run_id).status == "waiting")

    assert client.post("/hooks/inbox/answer", json={"wait_key": first["wait_key"], "answer": "approve"}).status_code == 200
    second = _asks(approval_project, 2)[1]
    # Run again from the top, the first ask returned its answer and only the second one went out
    assert second["question"] == "Which cost centre?" and second["wait_key"] != first["wait_key"]
    wait_until(lambda: RunStore(approval_project, "main").get(run_id).status == "waiting")

    # A restart in between: the answers live in the run, not in memory
    client = _serve(approval_project)
    assert client.post("/hooks/inbox/answer", json={"wait_key": second["wait_key"], "answer": "CC-12"}).status_code == 200
    assert _sent(approval_project)[0]["message"] == "approved a new drill on CC-12"
    assert len([e for e in outbox(approval_project) if e["kind"] == "ask"]) == 2


def test_a_declined_node_step_finishes_with_the_answer(approval_project):
    client = _serve(approval_project)
    run_id = _start(client, text="a boat")
    first = _asks(approval_project, 1)[0]
    wait_until(lambda: RunStore(approval_project, "main").get(run_id).status == "waiting")
    client.post("/hooks/inbox/answer", json={"wait_key": first["wait_key"], "answer": "decline"})
    assert _sent(approval_project)[0]["message"] == "declined: decline"
