# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What model calls cost: prices, cost per call and per step, and budgets (max_cost) that stop a request."""
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from modulus.core.models import FlowConfig, StepConfig
from modulus.core.parser import TomlParser
from modulus.core.resources.agent import Agent, AgentTool, Budget
from modulus.core.resources.agent.budget import NO_LIMIT
from modulus.core.resources.flow import Flow
from modulus.core.resources.human import QuestionWithdrawn, asking
from modulus.core.resources.llm.messages import LLMResponse, ToolCall
from modulus.core.resources.llm.prices import cost, money, price_for
from modulus.core.resources.tool import Function
from tests.fakes import ScriptedLLM

HOME_TEMPLATE = Path(__file__).parent.parent / "modulus" / "templates" / "home"
PRICE = {"input": 1.0, "output": 10.0, "cached_input": 0.1}


class PricedLLM(ScriptedLLM):
    """Every reply used 1M input tokens (half of them cached) and 100k output tokens: $0.55 + $1.00."""
    price = PRICE

    def chat(self, *args, **kwargs):
        response = super().chat(*args, **kwargs)
        response.input_tokens, response.cached_input_tokens, response.output_tokens = 1_000_000, 500_000, 100_000
        return response


def call(name="look"):
    return LLMResponse(text="", tool_calls=[ToolCall(id="1", name=name, arguments={})])


def test_prices_come_from_the_llm_block_then_the_project_then_the_defaults():
    project = {"m": {"input": 2.0, "output": 4.0}}
    assert price_for("m", {}, project) == {"input": 2.0, "output": 4.0}
    assert price_for("m", {"price_input": 1, "price_output": 3}, project) == {"input": 1, "output": 3}
    assert price_for("unknown", {}, project) is None


def test_cached_tokens_cost_less_and_cache_writes_more():
    assert cost(PRICE, 1_000_000, 100_000) == pytest.approx(2.0)
    assert cost(PRICE, 1_000_000, 100_000, cached_input_tokens=500_000) == pytest.approx(1.55)
    written = {**PRICE, "cache_write": 1.25}
    assert cost(written, 1_000_000, 0, cache_write_tokens=1_000_000) == pytest.approx(1.25)
    assert cost(None, 10, 10) is None
    assert money(0.004213) == "$0.0042" and money(12.5) == "$12.50"


def test_a_call_on_claude_fable_5_2_is_priced():
    price = price_for("claude-fable-5-2", {})
    # 200k fresh input at $8, 500k read from the cache at $0.20, 300k written to it at $10, 100k output at $40
    assert cost(price, 1_000_000, 100_000, cached_input_tokens=500_000, cache_write_tokens=300_000) == \
        pytest.approx(1.60 + 0.10 + 3.00 + 4.00)
    template = tomllib.loads((HOME_TEMPLATE / "modulus.toml").read_text(encoding="utf-8"))
    assert template["prices"]["claude-fable-5-2"] == price


def test_an_agent_adds_up_its_calls_and_stops_when_its_budget_is_spent():
    tool = Function("look", lambda: "seen")
    agent = Agent("a", PricedLLM(call(), call(), "wrapped up"), tools={"look": tool}, max_iter=10,
                  max_cost=2.0)
    events = []
    agent.on_event = events.append
    assert agent.message("go") == "wrapped up"
    # Two calls ($3.10) pass the $2 limit after the second; the third call is the answer without tools
    assert agent.last_cost == pytest.approx(1.55 * 3)
    assert any("of its $2.00 budget" in w for w in agent.last_warnings)
    assert "budget for this request ($2.00) is used up" in agent.llm.messages[-1][-1].content
    assert [e["cost"] for e in events if e["event"] == "turn_done"] == [pytest.approx(1.55)] * 3


def test_a_worker_spends_from_the_callers_budget_and_doesnt_start_when_it_is_gone():
    worker = Agent("worker", PricedLLM("done"))
    tool = AgentTool("delegate", "worker")
    tool.agent = worker
    lead = Agent("lead", PricedLLM(LLMResponse(text="", tool_calls=[ToolCall("1", "delegate", {"task": "t"})]),
                                   "finished"), tools={"delegate": tool})
    lead.message("go")
    assert lead.last_cost == pytest.approx(1.55 * 3)    # its two calls and the worker's one

    spent = Budget(1.0)
    spent.charge(1.0)
    worker.parent_budget = spent
    assert "didn't start: the budget of $1.00 is used up" in worker.message("t")


def test_a_flow_records_each_steps_cost_and_shares_its_budget():
    agents = {"a": Agent("a", PricedLLM("first")), "b": Agent("b", PricedLLM("second"))}
    config = FlowConfig("f", steps={"a": StepConfig("a", agent="a", next=["b"]), "b": StepConfig("b", agent="b")},
                        params={"max_cost": 1.0})
    result = Flow(config, agents).run("go")
    assert result.trace[0]["cost"] == pytest.approx(1.55)
    # a used up the flow's $1, so b doesn't start
    assert "didn't start" in result.output


def test_modulus_toml_holds_prices():
    config = TomlParser().parse_project_text('[vars]\nX = "1"\n\n[prices]\n"m" = { input = 0.5, output = 3 }\n')
    assert config.prices == {"m": {"input": 0.5, "output": 3.0}}
    with pytest.raises(ValueError, match="must be like"):
        TomlParser().parse_project_text('[prices]\n"m" = { input = 0.5 }\n')


class Failing:
    """A model that fails every call with the given error."""

    def __init__(self, error):
        self.error = error
        self.calls = 0
        self.price = None

    def get_model(self):
        return "primary"

    def chat(self, *args, **kwargs):
        self.calls += 1
        raise self.error


class Overloaded(Exception):
    status_code = 529


class BadRequest(Exception):
    status_code = 400


def test_a_model_that_is_overloaded_hands_the_turn_to_its_fallback():
    from modulus.core.resources.agent import Agent
    from tests.fakes import ScriptedLLM

    primary, backup = Failing(Overloaded("overloaded")), ScriptedLLM("answered by the backup")
    primary.fallback = backup
    agent = Agent("a", primary)
    assert agent.message("hi") == "answered by the backup"
    assert any("uses its fallback, scripted" in w for w in agent.last_warnings)
    assert agent.last_turns[0]["model"] == "scripted"

    # A request the provider refused as wrong isn't the provider's trouble: no fallback
    primary = Failing(BadRequest("bad request"))
    primary.fallback = ScriptedLLM("never")
    with pytest.raises(BadRequest):
        Agent("a", primary).message("hi")


def test_fallbacks_are_checked_and_linked_when_built(tmp_path):
    from tests.test_flow import project_problems

    agent = ('[agent]\nllm = "main"\n[provider.p]\ntype = "ollama"\n'
             '[llm.main]\nprovider = "p"\nmodel = "a"\nfallback = "{}"\n[llm.backup]\nprovider = "p"\nmodel = "b"\n')
    problems = project_problems(tmp_path / "bad", {"agents/x.toml": agent.format("nothing"), "flows/f.toml": '[node.a]\nagent = "x"'})
    assert any("fallback = 'nothing', which isn't an [llm.<name>] block" in p for p in problems), problems
    tmp_path = tmp_path / "good"
    assert not project_problems(tmp_path, {"agents/x.toml": agent.format("backup"), "flows/f.toml": '[node.a]\nagent = "x"'})

    from modulus.core.build import build_flows
    from modulus.core.project import load_project
    flows, _, _ = build_flows(load_project(tmp_path), ["f"])
    llm = flows["f"].agents["x"].llm
    assert llm.get_model() == "a" and llm.fallback.get_model() == "b"


def test_budget_zero_charge_and_boundary():
    parent = Budget(limit=1.0)
    child = Budget(limit=0.5, parent=parent)
    child.charge(0.0)
    assert child.spent == 0.0 and parent.spent == 0.0
    assert child.exceeded() is None and parent.exceeded() is None
    child.charge(0.5)
    assert child.exceeded() is child
    assert parent.exceeded() is None
    parent.charge(0.5)
    assert parent.exceeded() is parent


def test_monthly_budget_record_charge_idempotent_and_high_water_mark(tmp_path):
    from modulus.core.budget import BudgetConfig, get_spend, record_charge
    from modulus.core.state.store import open_state

    store = open_state(tmp_path, {"backend": "memory"})
    cfg = BudgetConfig(monthly=1.0, warn_at=0.8)

    # First charge for step round 1: under warn_at
    spent, warned = record_charge(store, "run1:main:step1:1", 0.50, config=cfg, month="2026-12")
    assert spent == 0.50 and warned is False

    # Re-submitting the same or smaller amount is idempotent
    spent, warned = record_charge(store, "run1:main:step1:1", 0.50, config=cfg, month="2026-12")
    assert spent == 0.50 and warned is False
    spent, warned = record_charge(store, "run1:main:step1:1", 0.40, config=cfg, month="2026-12")
    assert spent == 0.50 and warned is False

    # Resumed step round 1 incurs additional spend: high-water mark updates and crosses warn_at
    spent, warned = record_charge(store, "run1:main:step1:1", 0.85, config=cfg, month="2026-12")
    assert spent == 0.85 and warned is True
    assert get_spend(store, month="2026-12") == 0.85

    # Further increase doesn't warn a second time in the same month
    spent, warned = record_charge(store, "run1:main:step1:1", 0.95, config=cfg, month="2026-12")
    assert spent == 0.95 and warned is False


def test_monthly_budget_subflow_scope_charges_each_invocation(tmp_path):
    from modulus.core.budget import budget_context, budget_scope, charge_step_budget, get_spend
    from modulus.core.state.store import open_state

    (tmp_path / "modulus.toml").write_text("[budget]\nmonthly = 10.0\n", encoding="utf-8")
    store = open_state(tmp_path, {"backend": "memory"})

    with budget_context(tmp_path, store, "run1"):
        with budget_scope("call_a#1"):
            charge_step_budget("sub", "work", 1, 0.30)
        with budget_scope("call_b#1"):
            charge_step_budget("sub", "work", 1, 0.30)
        with budget_scope("call_a#2"):
            charge_step_budget("sub", "work", 1, 0.30)
        # Re-running the exact same scope and round is still idempotent
        with budget_scope("call_a#2"):
            charge_step_budget("sub", "work", 1, 0.30)

    assert get_spend(store) == 0.90


def test_monthly_budget_notify_falls_back_to_stderr_without_sink(tmp_path, capsys):
    from modulus.core.models.deployment import DeploymentConfig
    from modulus.core.serving.deployment import Deployment

    dep = Deployment(DeploymentConfig(name="d", nodes={}), flows={}, root=tmp_path)
    dep._notify_sinks([], None, "Monthly budget is spent.")
    err = capsys.readouterr().err
    assert "[modulus] warning: Monthly budget is spent." in err


def _lead_and_worker(worker_calls, worker_cap, lead_cap=None):
    look = {"look": Function("look", lambda: "seen")}
    worker = Agent("worker", PricedLLM(*[call()] * worker_calls, "worked"), tools=look, max_cost=worker_cap, max_iter=20)
    tool = AgentTool("delegate", "worker")
    tool.agent = worker
    lead = Agent("lead", PricedLLM(LLMResponse(text="", tool_calls=[ToolCall("1", "delegate", {"task": "t"})]), "finished"),
                 tools={"delegate": tool}, max_cost=lead_cap)
    return lead, worker


def test_a_lifted_budget_lifts_every_cap_under_it_but_none_above():
    top = Budget(5.0)
    lifted = Budget(NO_LIMIT, top)
    under = Budget(1.0, lifted)
    under.charge(2.0)
    assert under.exceeded() is None and under.has_limit()
    under.charge(4.0)
    assert under.exceeded() is top
    assert not Budget(1.0, Budget(NO_LIMIT)).has_limit()


def test_lifting_a_running_request_lifts_the_agents_caps_too():
    lead, _ = _lead_and_worker(3, 1.0, lead_cap=1.0)
    lead.parent_budget = Budget(NO_LIMIT)
    assert lead.message("go") == "finished"
    assert not lead.last_warnings and lead.last_cost == pytest.approx(1.55 * 6)


def test_a_used_up_cap_asks_and_a_raise_carries_on():
    lead, _ = _lead_and_worker(3, 2.0)
    asked = []

    def person(question, choices):
        asked.append((question, choices))
        return choices[0]
    with asking(person):
        assert lead.message("go") == "finished"
    # $3.10 passes the worker's $2: raised to $5.10, which its fourth call ($6.20) only passes with the answer
    assert len(asked) == 1
    assert "The budget of the agent worker ($2.00) is used up: $3.10 spent" in asked[0][0]
    assert asked[0][1] == ["Raise it by $2.00", "No limit for this request", "Stop here"]


def test_a_used_up_cap_can_be_dropped_or_kept():
    lead, _ = _lead_and_worker(6, 1.0)
    asked = []
    with asking(lambda q, c: asked.append(q) or c[1]):
        assert lead.message("go") == "finished"
    assert len(asked) == 1

    lead, worker = _lead_and_worker(6, 1.0)
    asked.clear()
    with asking(lambda q, c: asked.append(q) or c[2]):
        lead.message("go")
    # Told to wrap up after its first call: its second is the answer
    assert len(asked) == 1 and len(worker.llm.messages) == 2


def test_a_withdrawn_question_about_the_budget_isnt_a_no():
    agent = Agent("a", PricedLLM("done"))
    agent.parent_budget = Budget(1.0)
    agent.parent_budget.charge(1.0)

    def withdrawn(question, choices):
        raise QuestionWithdrawn("not needed")
    with asking(withdrawn):
        assert "didn't start" in agent.message("go")
    # The next agent under the same budget asks anew
    with asking(lambda q, c: c[0]):
        assert agent.message("go") == "done"


def test_an_agent_that_cant_start_asks_first():
    agent = Agent("a", PricedLLM("done"))
    agent.parent_budget = Budget(1.0, owner="the flow f")
    agent.parent_budget.charge(1.0)
    with asking(lambda q, c: c[0]):
        assert agent.message("go") == "done"
    agent = Agent("a", PricedLLM("done"))
    agent.parent_budget = Budget(1.0)
    agent.parent_budget.charge(1.0)
    assert "didn't start" in agent.message("go")


def test_raising_the_chats_budget_adds_its_whole_size_and_lasts():
    from tests.test_session_bus import make_chat

    chat = make_chat()
    chat.session_limit, chat.spent["cost"] = 10.0, 9.99
    event = SimpleNamespace(budget=None, max_cost=None)
    assert chat._limit(event)
    event.budget.charge(0.5)
    event.budget.raise_limit()
    assert event.budget.limit == pytest.approx(10.5)
    chat.spent["cost"] += 0.5
    # What's left for the next message is what this one could still have spent
    assert chat.session_limit - chat.spent["cost"] == pytest.approx(10.0)


def test_raising_a_limit_of_nothing_allows_something():
    budget = Budget(0.0)
    budget.raise_limit()
    assert budget.exceeded() is None


class Flaky:
    """A model that fails its first calls with the given error, then answers."""

    def __init__(self, error, failures, answer="ok"):
        self.error, self.failures, self.answer, self.calls, self.price = error, failures, answer, 0, None

    def get_model(self):
        return "flaky"

    def chat(self, *args, **kwargs):
        from modulus.core.resources.llm import LLMResponse
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error
        return LLMResponse(text=self.answer)


def test_a_model_that_fails_for_a_moment_is_retried_with_backoff(monkeypatch):
    from modulus.core.resources.agent import Agent, loop

    waits = []
    monkeypatch.setattr(loop, "MODEL_RETRY_DELAYS", (0.01, 0.02, 0.03))
    monkeypatch.setattr(loop, "_wait_to_retry", lambda seconds, cancel: waits.append(seconds) or False)
    llm = Flaky(Overloaded("overloaded"), failures=2)
    agent = Agent("a", llm)
    assert agent.message("hi") == "ok"
    assert llm.calls == 3 and waits == [0.01, 0.02]
    assert any("retrying in" in w for w in agent.last_warnings)

    # It gives up after the last delay, and never retries a request the provider refused as wrong
    with pytest.raises(Overloaded):
        Agent("a", Flaky(Overloaded("overloaded"), failures=9)).message("hi")
    refused = Flaky(BadRequest("bad request"), failures=1)
    with pytest.raises(BadRequest):
        Agent("a", refused).message("hi")
    assert refused.calls == 1


def test_a_retry_wait_honours_retry_after_and_stops_when_cancelled(monkeypatch):
    import threading

    from modulus.core.resources.agent import Agent, Stopped, loop

    class Limited(Exception):
        status_code = 429
        response = type("R", (), {"status_code": 429, "headers": {"retry-after": "7"}})()

    monkeypatch.setattr(loop, "MODEL_RETRY_DELAYS", (0.01, 0.02))
    assert loop._retry_delay(Limited("slow down"), 0) == 7
    assert loop._retry_delay(Overloaded("x"), 1) == loop.MODEL_RETRY_DELAYS[1]

    agent = Agent("a", Flaky(Overloaded("overloaded"), failures=9))
    agent.cancel = threading.Event()
    monkeypatch.setattr(loop, "_wait_to_retry", lambda seconds, cancel: True)   # stopped while waiting
    with pytest.raises(Stopped):
        agent.message("hi")


def test_an_agent_whose_tool_calls_keep_failing_is_told_it_may_be_stuck_unless_one_succeeds():
    from modulus.core.resources.agent import Agent, loop
    from modulus.core.resources.tool import Function
    from tests.fakes import ScriptedLLM, tool_call

    def edit(path: str) -> str:
        if path == "ok.py":
            return "edited"
        raise ValueError(f"old text not found in {path}")

    def edits(*paths):
        agent = Agent("a", ScriptedLLM(*[tool_call("edit", path=p) for p in paths], "giving up"),
                      tools={"edit": Function("edit", edit)}, max_iter=20)
        agent.message("fix it")
        return agent

    failing = [f"a{i}.py" for i in range(loop.FAILURE_STREAK)]
    agent = edits(*failing)
    results = [c.result for c in agent.last_tool_calls]
    note = "tool calls all failed. Stop and rethink"
    assert note in results[-1] and not any(note in r for r in results[:-1])
    assert any("failed in a row" in w for w in agent.last_warnings)
    agent = edits(*failing[1:], "ok.py", "b.py")
    assert not any("failed in a row" in w for w in agent.last_warnings)


def test_an_hour_of_cache_costs_claude_twice_the_input_price_to_write():
    assert price_for("claude-opus-5-6", {})["cache_write"] == 5.0
    assert price_for("claude-opus-5-6", {"cache_ttl": "1h"})["cache_write"] == 8.0
    # Other providers don't take the setting, and a price set on the [llm] block is what the person pays
    assert "cache_write" not in price_for("gemini-4-neon", {"cache_ttl": "1h"})
    assert price_for("claude-opus-5-6", {"cache_ttl": "1h", "price_cache_write": 3})["cache_write"] == 3
