# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Unit tests for durable ask_user waiting edge cases."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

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
from tests.support.fakes import ScriptedLLM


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
