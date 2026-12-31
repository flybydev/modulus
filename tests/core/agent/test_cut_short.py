# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Work that an agent couldn't finish within its limit of tool rounds: the warning before it, going on by itself, and that
whoever reads the result (a caller, a flow, a coordinator) is told as data. And the reviewer's limit and unread files.
"""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from modulus.core.models.agent import AgentConfig
from modulus.core.resources.agent import REPEAT_STOP, Agent, AgentTool
from modulus.core.resources.agent import rounds as agent_rounds
from modulus.core.resources.agent.budget import Budget
from modulus.core.resources.flow import FlowError
from modulus.core.resources.human import steering
from modulus.core.resources.llm.messages import LLMResponse, ToolCall
from modulus.core.resources.memory import LocalConversationMemory
from modulus.core.resources.tool import Function
from modulus.core.runs import RunStore
from modulus.core.verify.agents import verify_agent
from tests.support.fakes import ScriptedLLM, look, tool_call
from tests.support.sessions import report_of
from tests.support.tool_parts import code as coding
from tests.support.traces import nested, step


def looker(rounds, answer="done", **settings):
    """An agent that makes `rounds` rounds of tool calls when it may, then answers."""
    return Agent("a", ScriptedLLM(*[look(n) for n in range(rounds)], answer),
                 tools={"look": Function("look", lambda n: f"page {n}", "look")}, **settings)


def last_results(agent):
    """The newest tool result each model call was sent, after its first one."""
    return [next(m for m in reversed(sent) if m.tool_results).tool_results[-1].content for sent in agent.llm.messages[1:]]


# ---------- the warning ----------

@pytest.mark.parametrize("limit, warned", [(30, {25: "5 rounds", 29: "1 round"}), (6, {4: "2 rounds", 5: "1 round"})])
def test_an_agent_is_told_a_few_rounds_before_its_limit(limit, warned):
    agent = looker(limit, max_iter=limit)
    agent.message("go")
    results = last_results(agent)
    found = {n: text for n, text in enumerate(results, 1) if "left for this request" in text}
    assert set(found) == set(warned)
    assert all(f"[modulus: {warned[n]} of tool calls" in found[n] and found[n].startswith("page ") for n in warned)
    # It isn't part of the prompt that every call begins with, and not of what's kept of the call
    assert not any("left for this request" in system for system in agent.llm.systems)
    assert not any("modulus:" in call.result for call in agent.last_tool_calls)


@pytest.mark.parametrize("looks, told", [(3, "2 rounds"), (4, "1 round")])
def test_a_correction_of_its_answer_doesnt_hide_the_warning(looks, told):
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    llm = ScriptedLLM(*[look(n) for n in range(looks)], "not JSON", '{"ok": true}')
    Agent("a", llm, tools={"look": Function("look", lambda n: "page", "look")}, max_iter=6, output_schema=schema).message("go")
    newest = llm.messages[-1][-1]
    assert newest.role == "user" and f"[modulus: {told} of tool calls" in newest.content


@pytest.mark.parametrize("looks, told", [(3, "2 rounds"), (4, "1 round")])
def test_a_message_from_the_person_doesnt_hide_the_warning(looks, told):
    llm = ScriptedLLM(*[look(n) for n in range(looks)], "done", "done again")
    agent = Agent("a", llm, tools={"look": Function("look", lambda n: "page", "look")}, max_iter=6)
    queued = ["also the docs"]
    with steering(lambda: [queued.pop()] if queued and len(llm.messages) == looks + 1 else [], threading.Event()):
        assert agent.message("go") == "done again"
    newest = llm.messages[-1][-1]
    assert newest.content.startswith("also the docs") and f"[modulus: {told} of tool calls" in newest.content


def test_an_agent_is_told_once_that_a_budget_is_nearly_used_and_again_when_it_was_raised():
    budget = Budget(10.0, owner="this brief", warn_at=0.5)
    budget.charge(6)
    agent = looker(4)
    agent.parent_budget = budget
    agent.tools["look"] = Function("look", lambda n: "page" if n != 2 else (budget.raise_limit(), budget.charge(6))[0] or "raised")
    agent.message("go")
    results = last_results(agent)
    assert ["of this brief is used" in text for text in results] == [True, False, True, False]
    assert "$6.00 of the $10.00" in results[0] and "$12.00 of the $20.00" in results[2]


# ---------- going on ----------

def test_an_agent_goes_on_at_its_limit_as_often_as_it_may():
    agent = looker(100, max_iter=4, continue_at_limit=2)
    events = []
    agent.on_event = events.append
    agent.message("go")
    assert len(agent.last_tool_calls) == 12 and agent.last_cut_short == "rounds"
    said = [e["text"] for e in events if e["event"] == "warning"]
    assert [("(1 of 2)" in text, "(2 of 2)" in text) for text in said] == [(True, False), (False, True)]
    # Told of a limit only when it's the last one
    results = last_results(agent)
    assert "go on with 4 more" in results[3] and [n for n, text in enumerate(results, 1) if "left for" in text] == [10, 11]
    assert [e["max"] for e in events if e["event"] == "turn"][-1] == 13


def test_how_early_the_warning_comes_goes_by_the_agents_own_limit():
    agent = looker(100, max_iter=20, continue_at_limit=1)
    agent.message("go")
    assert [n for n, text in enumerate(last_results(agent), 1) if "left for" in text] == [38, 39]


def test_an_agent_that_finishes_after_going_on_isnt_cut_short():
    agent = looker(6, max_iter=4, continue_at_limit=2)
    assert agent.message("go") == "done"
    assert len(agent.last_tool_calls) == 6 and agent.last_cut_short is None


def test_going_on_adds_no_more_than_a_fixed_number_of_rounds(monkeypatch):
    monkeypatch.setattr(agent_rounds, "CONTINUE_ROUNDS", 3)
    agent = looker(100, max_iter=10, continue_at_limit=2)
    agent.message("go")
    assert len(agent.last_tool_calls) == 16


def test_an_agent_without_rounds_makes_one_call_and_has_nothing_to_go_on_with():
    agent = looker(0, max_iter=0, continue_at_limit=2)
    assert agent.message("go") == "done"
    assert len(agent.llm.messages) == 1 and agent.last_cut_short is None


def test_the_same_call_over_and_over_doesnt_go_on():
    agent = Agent("a", ScriptedLLM(*[look(1)] * 9), max_iter=6, continue_at_limit=2,
                  tools={"look": Function("look", lambda n: "same", "look")})
    agent.message("go")
    assert agent.last_cut_short == "repeats" and len(agent.last_tool_calls) == REPEAT_STOP


# ---------- the limit by the size of the work ----------

def test_a_function_says_the_limit_for_each_request():
    limits = iter([2, 3])
    agent = looker(0, max_iter=9, rounds_function=lambda: next(limits))
    counts = []
    for _ in range(2):
        agent.llm = ScriptedLLM(*[look(n) for n in range(20)])
        agent.message("go")
        counts.append(len(agent.last_tool_calls))
    assert counts == [2, 3]


def test_a_function_that_fails_leaves_the_fixed_limit():
    agent = looker(20, max_iter=3, rounds_function=lambda: 1 // 0)
    agent.message("go")
    assert len(agent.last_tool_calls) == 3 and "ZeroDivisionError" in agent.last_warnings[0]


def test_the_persons_limit_wins_over_the_function():
    from modulus.core import settings
    params = {"max_tool_iterations": 12, "max_tool_iterations_function": "functions/code.review_rounds"}
    project = SimpleNamespace(vars=None, agents={"r": {"agent": SimpleNamespace(params=params)}})
    settings.set_agent_param("max_tool_iterations", 5)
    try:
        settings.apply_to_project(project)
    finally:
        settings.set_agent_param("max_tool_iterations", None)
    assert params == {"max_tool_iterations": 5}


@pytest.mark.parametrize("params, problem", [
    ({"continue_at_limit": 2}, None),
    ({"continue_at_limit": -1}, "continue_at_limit"),
    ({"continue_at_limit": "2"}, "continue_at_limit"),
    ({"max_tool_iterations_function": "nowhere"}, "max_tool_iterations_function"),
])
def test_verify_checks_the_settings(params, problem):
    config = AgentConfig(name="a", llm="m", prompt="p", params=params)
    problems = list(verify_agent(config, {"llm": {"m": object()}}))
    assert (len(problems) == 1 and problem in problems[0]) if problem else problems == []


# ---------- who reads the result ----------

@pytest.mark.parametrize("rounds, cut", [(9, True), (1, False)])
def test_a_caller_is_told_that_its_helper_was_cut_short(rounds, cut):
    tool = AgentTool("explore", "a", read_only=True)
    tool.agent = looker(rounds, answer="half of it", max_iter=3)
    lead = Agent("lead", ScriptedLLM(tool_call("explore", task="t"), "ok"), tools={"explore": tool})
    events = []
    lead.on_event = events.append
    lead.message("go")
    result = lead.last_tool_calls[0].result
    [done] = [e for e in events if e["event"] == "step_done"]
    assert ("[cut short: it reached its limit" in result) is cut
    assert done.get("cut_short") == ("rounds" if cut else None) == lead.last_subagents[0].get("cut_short")


def test_the_delegate_result_says_that_the_helper_was_cut_short(repo, monkeypatch):
    from tests.support.traces import delegate_result
    monkeypatch.setenv("MODULUS_CWD", str(repo))
    results = []
    for rounds in (9, 1):
        tool = AgentTool("delegate", "a", isolation="worktree")
        tool.agent = looker(rounds, max_iter=3)
        lead = Agent("lead", ScriptedLLM(tool_call("delegate", task="t"), "ok"), tools={"delegate": tool})
        lead.message("go")
        results.append(delegate_result(lead.last_tool_calls[0].result))
    assert results[0]["cut_short"] == "rounds" and "cut_short" not in results[1]


def ended(steps, hooks=None):
    def answer(_text, event, _on_event):
        event.trace = steps
        return "Parts 1 and 2 are done."
    return report_of(answer, hooks=hooks)


@pytest.mark.parametrize("cut", ["rounds", None])
def test_an_outcome_says_that_the_work_was_cut_short(live, cut):
    agent = {"step": "main", "agent": "a", "output": "x", **({"cut_short": cut} if cut else {})}
    report = ended([{"node": "chat", "steps": [agent, {"step": "tell", "output": "x"}]}])
    assert report.data["result"].get("cut_short") == cut and report.data["status"] == "done"
    assert ("Cut short: it reached its limit of rounds of tool calls" in report.text.partition("Result:")[0]) is bool(cut)


def test_steps_without_an_agent_after_the_one_cut_short_dont_hide_it(live):
    agent = {"step": "main", "agent": "a", "output": "x", "cut_short": "rounds"}
    report = ended([{"node": "chat", "steps": [
        {"step": "work", "trace": [agent]}, {"step": "after", "trace": [{"step": "tell", "agent": None, "output": "x"}]}]}])
    assert report.data["result"].get("cut_short") == "rounds"


@pytest.mark.parametrize("steps, cut", [
    ([{**step("lead", "A"), "agent": "code", "cut_short": "rounds"}, {**step("commit", "m"), "agent": "code_commit"}], "rounds"),
    # The lead took over and finished; a reviewer that ran out isn't the work
    ([{**step("quick", "Q"), "agent": "code_quick", "cut_short": "rounds"}, {**step("lead", "A"), "agent": "code"}], None),
    ([{**step("lead", "A"), "agent": "code"}, {**step("review", "{}"), "agent": "code_review", "cut_short": "rounds"}], None),
    # An answer to a question has no rounds
    ([{**step("ask", "A"), "agent": "code_ask", "cut_short": "budget"}], "budget"),
])
def test_only_the_agent_that_gave_the_answer_counts(live, steps, cut):
    report = ended(nested([step("route", route="task"), *steps]), hooks={"rounds": coding("rounds")})
    assert report.data["result"].get("cut_short") == cut


# ---------- the coding flow ----------

def _run(flow, request):
    events = []
    return flow.run(request, session_id="s", on_event=events.append), events


def test_the_lead_takes_over_from_a_quick_agent_that_was_cut_short(code_flow, repo):
    script, agents = code_flow
    agents["code_quick"].max_iter = 2
    flow = script(
        # Notes, not code: no tests to run, which this isn't about
        code_quick=[tool_call("write_file", path="one.md", content="One\n"), tool_call("read_file", path="one.md"),
                    "Only part 1 is done"],
        code=[tool_call("write_file", path="two.md", content="Two\n"), "Both parts are done"])
    result, events = _run(flow, "@quick add two notes")
    assert result.output.startswith("Both parts are done")
    assert (repo / "one.md").exists() and (repo / "two.md").exists()
    handed_over = agents["code"].llm.messages[0][-1].content
    assert "Only part 1 is done" in handed_over and "limit of rounds" in handed_over
    assert any("lead agent takes over" in e["text"] and "limit of rounds" in e["text"] for e in events if e["event"] == "notice")
    [quick, lead] = coding("rounds")(result.trace)
    assert quick["cut_short"] == "rounds" and quick["why"].startswith("the quick agent was cut short") and "cut_short" not in lead


def test_the_lead_goes_on_at_its_limit_and_the_trace_says_when_that_wasnt_enough(code_flow):
    script, agents = code_flow
    assert agents["code"].continue_at_limit == 2
    agents["code"].max_iter = 1
    looks = [tool_call("read_file", path=name) for name in ("pkg/calc.py", "tests/test_calc.py", "pkg/__init__.py")]
    result, events = _run(script(code=[*looks, "Read three files"]), "@task read them")
    [lead] = [entry for entry in result.trace if entry["step"] == "lead"]
    assert len(lead["tool_calls"]) == 3 and lead["cut_short"] == "rounds"
    assert [e["cut_short"] for e in events if e["event"] == "step_done" and e.get("step") == "lead"] == ["rounds"]


# ---------- what the conversation keeps of it ----------

def _said(text, path):
    return LLMResponse(text=text, tool_calls=[ToolCall(path, "read_file", {"path": path})])


def _turns(agents, session):
    memory = next(m for m in agents["code"].memories if isinstance(m, LocalConversationMemory))
    return memory.history(session, "code")


def _stop_and_carry_on(flow, agents, tmp_path, request, rest):
    """Run a request whose lead is stopped at its last scripted reply, and carry it on: the turns kept after each."""
    stop, session = threading.Event(), tmp_path.name        # its own: flows built in one process share conversations
    agents["code"].llm = agents["code"].escalate_llm = ScriptedLLM(*rest, lambda: stop.set() or "never")
    record = RunStore(tmp_path / "runs", "code").create("r1", "chat", request, session)
    with pytest.raises(FlowError):
        flow.run(request, session_id=session, cancel=stop, checkpoint=record.checkpoint("coding"))
    stopped = _turns(agents, session)
    agents["code"].llm = agents["code"].escalate_llm = ScriptedLLM("All read")
    assert flow.run(request, session_id=session, checkpoint=record.checkpoint("coding")).output.startswith("All read")
    return stopped, _turns(agents, session)


READS = [_said("First the code", "pkg/calc.py"), _said("Now its tests", "tests/test_calc.py"),
         _said("And the package", "pkg/__init__.py")]


@pytest.mark.parametrize("rounds", [2, 3], ids=["while it goes on", "at its forced answer"])
def test_a_lead_stopped_past_its_limit_keeps_one_whole_turn(code_flow, tmp_path, rounds):
    script, agents = code_flow
    agents["code"].max_iter = 1         # it may go on twice: three rounds in all
    [stopped], [turn] = _stop_and_carry_on(script(), agents, tmp_path, "@task read them", READS[:rounds])
    assert stopped.stopped and stopped.reply == "[stopped by the person]" and not turn.stopped
    assert turn.reply.startswith("All read")
    for kept in (stopped, turn):
        assert [t["arguments"]["path"] for t in kept.tools] == ["pkg/calc.py", "tests/test_calc.py", "pkg/__init__.py"][:rounds]
        assert kept.said == "\n\n".join(["First the code", "Now its tests", "And the package"][:rounds])


def test_a_lead_that_took_over_and_was_stopped_leaves_one_turn_for_each_agent(code_flow, tmp_path):
    script, agents = code_flow
    agents["code_quick"].max_iter = 1
    flow = script(code_quick=[_said("A quick look", "pkg/calc.py"), "Only part 1 is done"])
    stopped, turns = _stop_and_carry_on(flow, agents, tmp_path, "@quick read them", READS[1:])
    assert [(t.agent, t.stopped) for t in stopped] == [("code_quick", True), ("code", True)]
    assert [(t.agent, t.stopped, t.said, len(t.tools)) for t in turns] == [
        ("code_quick", False, "A quick look", 1), ("code", False, "Now its tests\n\nAnd the package", 2)]
    assert turns[0].reply == "Only part 1 is done" and turns[1].reply.startswith("All read")


def test_the_answer_of_a_lead_cut_short_is_kept_once_though_it_still_calls_a_tool(code_flow, tmp_path):
    script, agents = code_flow
    agents["code"].max_iter = 1
    flow = script(code=[*READS, _said("Read three files", "pkg/more.py")])
    result = flow.run("@task read them", session_id=tmp_path.name)
    [lead] = [entry for entry in result.trace if entry["step"] == "lead"]
    [turn] = _turns(agents, tmp_path.name)
    assert lead["cut_short"] == "rounds" and turn.reply.startswith("Read three files")
    assert turn.said == "First the code\n\nNow its tests\n\nAnd the package" and len(turn.tools) == 3


# ---------- the review ----------

@pytest.mark.parametrize("lines, rounds", [(0, 12), (99, 12), (100, 13), (550, 17), (5000, 30)])
def test_a_larger_change_gets_a_longer_review(code_flow, monkeypatch, lines, rounds):
    _, agents = code_flow
    function = agents["code_review"].rounds_function
    monkeypatch.setattr("code_tools.git.change_since.changes_since_baseline", lambda: (None, [], lines))
    assert function() == rounds


def test_files_a_review_didnt_read_are_told_to_the_person_and_left_open(code_flow, monkeypatch):
    monkeypatch.setenv("CODE_TEST_COMMAND", "true")     # a quick one: this isn't about the tests
    script, _ = code_flow
    big = "".join(f"def f{n}():\n    return {n}\n\n\n" for n in range(20))
    review = {"verdict": "approved", "problems": [], "checked": "the diff", "not_read": ["pkg/calc.py", "pkg/calc.py"]}
    result, events = _run(script(code=[tool_call("write_file", path="pkg/more.py", content=big), "Added it"],
                                 code_review=[json.dumps(review)]), "@task add twenty functions")
    assert [e["text"] for e in events if e["event"] == "notice" and "didn't read" in e["text"]] == [
        "The review approved the change but didn't read all of it: pkg/calc.py"]
    assert coding("risks")(result.trace) == ["the review didn't read: pkg/calc.py"]


def test_files_an_unhappy_review_didnt_read_are_the_leads_to_look_at():
    trace = [step("route", route="task"), step("review", verdict="revise", problems=[], not_read=["a.py"])]
    assert coding("risks")(trace) == []
