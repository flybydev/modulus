# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A brief: the files and limits a worker gets with a request (modulus/core/brief.py), and what holds at a limit."""
import json
from itertools import count
from typing import Any

import pytest

from modulus.core import brief, messages
from modulus.core.brief import Work, current_brief, from_dict, read, with_brief
from modulus.core.resources.agent import Agent, Budget
from modulus.core.resources.agent.budget import NO_LIMIT, TimeBudget
from modulus.core.resources.human import NoOneToAsk, PausableClock, asking, clocks_paused
from modulus.core.resources.tool import Function
from tests.fakes import tool_call
from tests.test_cost import PricedLLM, call
from tests.test_merge_gate import (  # noqa: F401
    _flow_branches,
    _git,
    _merge_facts,
    _on_origin,
    _template_home,
    _write_in_worktree,
    gated,
    healthy,
)

COST = 1.55     # of each PricedLLM call


def _work(**fields) -> Work:
    return Work(read(fields)[0])


def _agent(rounds: int, llm: Any = PricedLLM, look=None, **options) -> Any:
    """An agent that calls a tool so often, with another result each time, and then answers."""
    seen = count(1)
    tool = Function("look", look or (lambda: f"seen {next(seen)}"))
    return Agent("worker", llm(*[call()] * rounds, "done"), tools={"look": tool}, max_iter=30, **options)


def _run(agent: Agent, work: Work, above: Budget, answer=None) -> tuple[str, list[tuple[str, list[str]]]]:
    """One request of a brief under a person's budget, as a chat runs it, and what was asked."""
    asked = []

    def person(question, choices):
        asked.append((question, choices))
        return choices[answer]
    with with_brief(work) as budget:
        above.parent = budget
        agent.parent_budget = above
        if answer is None:
            return agent.message("go"), asked
        with asking(person):
            return agent.message("go"), asked


# ----------------------------
# What a brief may say
# ----------------------------

def test_a_brief_is_read_and_sent_again_the_same():
    given: dict[str, Any] = {"files": ["modulus/core/brief.py", "docs/*.md"], "max_cost": 3, "max_minutes": 60}
    found, unknown = read(given, "Build it")
    assert (found.text, found.fields(), unknown) == ("Build it", given, [])
    assert read({})[0].fields() == {}


def test_unknown_fields_are_named_and_grant_nothing():
    found, unknown = read({"max_cost": 3, "rounds": 5, "allow": ["git push*"]})
    assert unknown == ["allow", "rounds"]
    assert found == read({"max_cost": 3})[0]
    assert "push" not in found.prompt() + json.dumps(Work(found).to_dict())


@pytest.mark.parametrize("given", [
    [], "files", {"files": "a.py"}, {"files": [1]}, {"files": None}, {"files": ["/etc/passwd"]}, {"files": ["../x"]},
    {"files": ["a/../../x"]}, {"files": ["~/x"]}, {"files": [" "]}, {"max_cost": "3"}, {"max_cost": True},
    {"max_cost": None}, {"max_cost": 0}, {"max_cost": -1}, {"max_cost": 10 ** 400}, {"max_minutes": float("inf")}, {"max_minutes": float("nan")},
    {"max_minutes": [60]},
])
def test_a_field_of_the_wrong_type_is_refused(given):
    with pytest.raises(ValueError, match="brief"):
        read(given)


def test_the_prompt_has_the_text_and_the_fields_but_never_what_was_spent():
    work = Work(read({"files": ["a.py", "b/*.py"], "max_cost": 3, "max_minutes": 60}, "Build the parser")[0])
    before = work.now.prompt()
    assert before.startswith("## Your brief\n\nBuild the parser")
    assert "a.py, b/*.py" in before and "$3.00 and 60 minutes of working time" in before
    with with_brief(work) as budget:
        assert budget is not None
        budget.charge(1.23)
        assert work.now.prompt() == before
    assert work.now.prompt() == before
    long = read({}, "x" * 9000)[0].prompt()
    assert "x" * 8000 in long and "x" * 8001 not in long and "cut at 8000" in long


def test_both_environments_have_the_brief_only_inside_its_job(repo):
    from code_tools import meta

    work = Work(read({"files": ["pkg/a.py"]}, "Build the parser")[0])
    for environment in (meta.environment, meta.environment_brief):
        without = environment()
        with with_brief(work):
            assert environment() == f"{without}\n\n{work.now.prompt()}"
            with with_brief(None):      # another job's turn, started inside this one
                assert environment() == without
        assert "Your brief" not in without and current_brief() is None


# ----------------------------
# Kept with its message
# ----------------------------

def test_a_message_keeps_its_brief_until_it_is_over():
    fields = {"files": ["a.py"], "max_cost": 3}

    def kept(session, message_id):
        found = messages.find(session, message_id)
        assert found is not None
        return found.brief
    for name in ("settled", "withdrawn", "moved"):
        messages.keep("one", messages.Message(name, "input", 1, "do it", {"session": "boss"}, brief=fields))
        assert kept("one", name) == fields
    messages.settle("one", "settled")
    messages.withdraw("one", "withdrawn", "boss")
    messages.move("one", "two")
    assert [kept("one", name) for name in ("settled", "withdrawn", "moved")] == [{}, {}, {}]
    assert kept("two", "moved") == fields


def test_a_message_kept_by_an_older_version_has_no_brief():
    messages.keep("one", messages.Message("old", "input", 1, "do it"))
    file = messages.folder() / "one" / "old.json"
    data = json.loads(file.read_text())
    del data["brief"]
    file.write_text(json.dumps(data))
    [found] = messages.unsettled("one")
    assert found.text == "do it" and found.brief == {}


# ----------------------------
# Limits
# ----------------------------

def _notes(agent: Any) -> list[str]:
    return [r.content for m in agent.llm.messages[-1] for r in m.tool_results or [] if " is used. At the limit" in r.content]


def test_the_agent_is_told_once_that_a_limit_is_near():
    agent = _agent(5)
    _run(agent, _work(max_cost=COST * 6.1), Budget())        # 80% is passed by the fifth call
    [note] = _notes(agent)
    assert note.startswith("seen 5") and "$7.75 of the $9.46 (budget) of this brief is used" in note

    agent = _agent(4)
    _run(agent, _work(max_cost=COST * 6.1), Budget())
    assert _notes(agent) == []


def test_at_the_limit_a_raise_carries_on_and_lasts_for_the_next_request():
    work, agent = _work(max_cost=2), _agent(2)
    reply, asked = _run(agent, work, Budget(), answer=0)
    assert reply == "done" and work.stopped == ""
    [(question, choices)] = asked
    assert question.startswith("The budget of this brief ($2.00) is used up: $3.10 spent")
    assert choices == ["Raise it by $2.00", "No limit for this request", "Stop here"]
    assert work.now.max_cost == pytest.approx(5.10) and work.brief.max_cost == 2


@pytest.mark.parametrize("answer", [0, 1])
def test_raising_or_lifting_a_briefs_limit_leaves_the_persons_in_force(answer):
    person = Budget(COST * 3, owner="this chat")
    agent = _agent(20)
    asked = []

    def choose(question, choices):
        asked.append(question)
        return choices[answer] if "this brief" in question else choices[2]
    with with_brief(_work(max_cost=1)) as budget:
        person.parent = budget
        agent.parent_budget = person
        with asking(choose):
            agent.message("go")
    assert "this chat" in asked[-1] and person.cut == {"worker"}
    assert len(agent.llm.messages) == 4       # three calls, and the answer without tools


def test_lifting_the_persons_budget_leaves_the_briefs_in_force():
    person = Budget(1.0, owner="this chat")
    agent = _agent(20, max_cost=1.0)
    asked = []

    def choose(question, choices):
        asked.append(question)
        return choices[2] if "this brief" in question else choices[1]
    work = _work(max_cost=COST * 3)
    with with_brief(work) as budget:
        person.parent = budget
        agent.parent_budget = person
        with asking(choose):
            agent.message("go")
    assert len(asked) == 2 and "this brief" in asked[1] and work.stopped == "max_cost"
    assert len(agent.llm.messages) == 4


def test_a_limit_that_stands_apart_holds_wherever_it_is_in_the_chain():
    top = Budget(5.0)
    apart = Budget(2.0, top, apart=True)
    under = Budget(1.0, apart)
    under.charge(3.0)
    under.root().lift()
    assert top.lifted and under.exceeded() is apart
    apart.lift()
    assert under.exceeded() is None
    # Lifting it alone leaves both others
    top, under = Budget(5.0), Budget(1.0)
    under.parent = Budget(2.0, top, apart=True)
    under.parent.root().lift()
    under.charge(3.0)
    assert under.exceeded() is under
    under.limit = None
    under.charge(3.0)
    assert under.exceeded() is top


def test_no_limit_in_the_chat_leaves_the_briefs_in_force():
    work = _work(max_cost=2)
    _run(_agent(20), work, Budget(NO_LIMIT))
    assert work.stopped == "max_cost" and work.cost == pytest.approx(COST * 3)


def test_what_was_spent_counts_over_the_requests_of_a_brief_and_survives_saving():
    work = _work(files=["a.py"], max_cost=COST * 2.5, max_minutes=60)
    assert _run(_agent(0), work, Budget())[0] == "done"
    saved = from_dict(json.loads(json.dumps(work.to_dict())))
    assert saved is not None and saved.brief == work.brief and saved.cost == pytest.approx(COST)
    _run(_agent(20), saved, Budget())
    assert saved.stopped == "max_cost" and saved.cost == pytest.approx(COST * 4)
    # The next request starts with the question again: a "stop" holds for the request it was said in
    reply, asked = _run(_agent(0), saved, Budget(), answer=2)
    assert "didn't start: the budget of" in reply and len(asked) == 1 and saved.stopped == "max_cost"
    reply, asked = _run(_agent(0), saved, Budget(), answer=0)
    assert reply == "done" and saved.stopped == ""
    assert (saved.now.max_cost or 0) > saved.cost
    again = from_dict(saved.to_dict())
    assert again is not None and again.now == saved.now


@pytest.mark.parametrize("saved", [[], {}, {"spent": {}}, {"max_cost": "x", "spent": {"cost": 0, "minutes": 0}, "raised": {}, "cut": {}}])
def test_a_saved_brief_that_cant_be_read_isnt_no_brief_and_holds_back_the_merge(saved):
    work = from_dict(saved)
    assert work is not None and work.brief.fields() == {}
    assert "can't be read" in work.hold() and work.stopped == ""
    assert from_dict(None) is None


def _clock(monkeypatch) -> list[float]:
    """The time as brief clocks read it, in seconds."""
    now = [1000.0]

    class Time:
        monotonic = staticmethod(lambda: now[0])
    monkeypatch.setattr("modulus.core.resources.human.time", Time)
    return now


def test_working_time_is_a_limit_also_when_calls_cost_nothing(monkeypatch):
    from tests.fakes import ScriptedLLM

    now = _clock(monkeypatch)

    def look():
        now[0] += 25 * 60
        return "seen"
    work, agent = _work(max_minutes=60), _agent(20, ScriptedLLM, look)
    reply, asked = _run(agent, work, Budget(), answer=2)
    [(question, choices)] = asked
    assert question.startswith("The working time of this brief (60 minutes) is used up: 75 minutes spent")
    assert choices[0] == "Raise it by 60 minutes"
    assert work.stopped == "max_minutes" and work.minutes == pytest.approx(75)
    assert "50 minutes of the 60 minutes (working time)" in _notes(agent)[0]
    assert "working time for this request (60 minutes) is used up" in agent.llm.messages[-1][-1].content
    # Between requests its clock stands still
    now[0] += 3600
    assert work.to_dict()["spent"]["minutes"] == pytest.approx(75)


def test_working_time_doesnt_count_waiting_for_an_answer_or_a_lock(monkeypatch):
    now = _clock(monkeypatch)
    work = _work(max_minutes=60)
    with with_brief(work) as budget:
        assert budget is not None
        with clocks_paused():
            now[0] += 5 * 3600
        now[0] += 60
        assert budget.exceeded() is None
    assert work.minutes == pytest.approx(1)


def test_minutes_and_dollars_are_never_added_up():
    time_limit = TimeBudget(PausableClock(), 60)
    dollars = Budget(5.0, time_limit, apart=True)
    under = Budget(1.0, dollars)
    under.charge(2.0)
    assert (under.spent, dollars.spent) == (2.0, 2.0) and time_limit.spent < 0.1
    assert Budget(None, time_limit).has_limit() is False      # no warning about prices for a limit of time only


# ----------------------------
# Stopped work isn't merged
# ----------------------------

SWAPPED = "def add(a, b):\n    return b + a\n"


def _change_that_spends(budget: Budget, dollars: float):
    def reply():
        budget.charge(dollars)
        _write_in_worktree({"pkg/calc.py": SWAPPED})
        return tool_call("read_file", path="pkg/calc.py")
    return reply


APPROVED = '{"verdict": "approved", "problems": [], "checked": "the diff and its tests"}'


@pytest.mark.parametrize("request_text", ["@task swap them", "@task swap them, don't commit"])
@pytest.mark.parametrize("answered", [True, False])
def test_work_stopped_at_its_briefs_limit_stays_on_its_branch(gated, healthy, answered, request_text):  # noqa: F811
    script, _ = gated
    work, asked, events = _work(max_cost=1), [], []

    def person(question, choices):
        asked.append(question)
        return choices[-1]
    repo = healthy
    before = _git(repo, "rev-parse", "HEAD")
    with with_brief(work) as budget:
        assert budget is not None
        flow = script(code=[_change_that_spends(budget, 2.0), "Swapped them, the docs are open"], code_review=[APPROVED])
        if answered:
            with asking(person):
                result = flow.run(request_text, session_id="s", on_event=events.append, budget=Budget(None, budget))
        else:
            result = flow.run(request_text, session_id="s", on_event=events.append, budget=Budget(None, budget))
    assert len(asked) == answered and all("code isn't done" in question for question in asked)
    assert _git(repo, "rev-parse", "HEAD") == before and _git(repo, "status", "--porcelain") == ""
    [branch] = _flow_branches(repo)
    assert _git(repo, "show", f"{branch}:pkg/calc.py") == SWAPPED.strip()
    [facts] = [e for e in events if e["event"] == "merge"]
    assert facts["merged"] is False and facts["branch"] == branch
    assert facts["why_not_merged"].startswith("the work stopped at its brief's limit (max_cost), and wasn't finished since")
    assert 'send a request that says "merge it"' in facts["why_not_merged"]
    # The checks passed: only the limit held it back
    assert facts["tests"]["status"] == "passed"
    assert "Swapped them, the docs are open" in result.output and branch in result.output


def test_a_tool_that_merges_refuses_stopped_work_too(repo, tmp_path):
    """No agent of the home project has merge_to_origin, but another project's can."""
    from tests.test_merge_origin import _merge, _worktree

    folder = _worktree(repo, tmp_path)
    (folder / "new.txt").write_text("x\n")
    _git(folder, "add", "-A")
    _git(folder, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "half of it")
    before, work = _git(repo, "rev-parse", "HEAD"), _work(max_cost=2)
    work.cut = {"max_cost": ["code"]}
    with with_brief(work, resumed=True):
        said = _merge(repo, folder)
    assert "its brief's limit (max_cost)" in said and _git(repo, "rev-parse", "HEAD") == before
    # Also in the next request, until it's released
    with with_brief(work):
        assert "Not merged" in _merge(repo, folder)
        work.release()
        _merge(repo, folder)
    assert (repo / "new.txt").exists()


def test_an_interrupted_request_is_still_stopped_when_it_resumes():
    work = _work(max_cost=2)
    _run(_agent(20), work, Budget())
    saved = from_dict(json.loads(json.dumps(work.to_dict())))
    assert saved is not None and saved.stopped == "max_cost"
    with with_brief(saved, resumed=True):
        assert (current_brief() or work).stopped == "max_cost"
    assert saved.stopped == "max_cost"
    # The next request hasn't stopped at anything itself, and the work still isn't finished
    with with_brief(saved):
        assert saved.stopped == ""
    assert saved.cut == {"max_cost": ["worker"]} and "max_cost" in saved.hold()
    # Nor does a new brief finish it
    new = _work(max_cost=50)
    new.follows(saved)
    _run(_agent(0), new, Budget())
    assert "max_cost" in new.hold()
    new.release()
    assert new.hold() == ""


@pytest.mark.parametrize("crashed", [False, True])
def test_a_resumed_run_counts_what_it_spent_before_once(tmp_path, crashed):
    import threading

    from modulus.core.parser import TomlParser
    from modulus.core.resources.flow import Flow, FlowError
    from tests.test_runs import CHAIN, stop_at, store

    priced: Any = PricedLLM
    team = {name: Agent(name, priced(name.upper())) for name in "abc"}
    flow, record, cancel = Flow(TomlParser().parse_flow_text("f", CHAIN), team), store(tmp_path), threading.Event()
    work = _work(max_cost=50)
    work.cost = 4
    with with_brief(work) as budget:
        begun = work.to_dict()
        with pytest.raises(FlowError):
            flow.run("go", on_event=stop_at("c", cancel), cancel=cancel, checkpoint=record.checkpoint("f"),
                     budget=Budget(None, budget))
    assert work.cost == pytest.approx(4 + 2 * COST)
    # After a crash, what's saved is from when the request began
    again = from_dict(json.loads(json.dumps(begun if crashed else work.to_dict())))
    assert again is not None
    with with_brief(again, resumed=True) as budget:
        flow.run("go", checkpoint=record.checkpoint("f"), budget=Budget(None, budget))
    assert again.cost == pytest.approx(4 + 3 * COST)


def test_only_the_agent_that_stopped_has_to_finish_not_those_that_couldnt_start_after_it():
    work, coder, committer = _work(max_cost=2), _agent(20), _agent(0)
    committer.name = "committer"
    with with_brief(work) as budget:
        coder.parent_budget = committer.parent_budget = budget
        coder.message("go")
        assert "didn't start" in committer.message("go")
    assert work.cut == {"max_cost": ["worker"]} and work.stopped == "max_cost"
    # Without another one that stopped, what it didn't start is what's open
    work = _work(max_cost=1)
    with with_brief(work) as budget:
        assert budget is not None
        budget.charge(2)
        committer.parent_budget = budget
        committer.message("go")
    assert work.cut == {"max_cost": ["committer"]}


def test_an_agent_that_fails_after_a_raise_hasnt_finished():
    work, agent = _work(max_cost=2), _agent(20)
    _run(agent, work, Budget())

    def fails(*_args, **_more):
        raise RuntimeError("the model is down")

    def raises_the_limit_only(question, choices):
        if "is used up" in question:
            return choices[0]
        raise NoOneToAsk
    agent.llm.chat = fails
    with with_brief(work) as budget, asking(raises_the_limit_only):
        agent.parent_budget = budget
        with pytest.raises(NoOneToAsk):
            agent.message("go")
    assert (work.now.max_cost or 0) > 2
    assert "max_cost" in work.hold()


def test_a_raise_for_the_next_agent_doesnt_finish_the_work_of_the_one_that_stopped():
    from modulus.core.resources.human import QuestionWithdrawn

    def withdrawn(question, choices):
        raise QuestionWithdrawn("not needed")
    work, coder, reviewer = _work(max_cost=2), _agent(20), _agent(0)
    reviewer.name = "reviewer"
    with with_brief(work) as budget:
        coder.parent_budget = reviewer.parent_budget = budget
        with asking(withdrawn):
            coder.message("go")
        with asking(lambda question, choices: (choices or [""])[0]):
            assert reviewer.message("go") == "done"
            assert (current_brief() or work).cut == {"max_cost": ["worker"]}
            coder.llm = PricedLLM("finished")
            assert coder.message("go") == "finished"
    assert work.stopped == ""


def test_a_stop_at_the_requests_own_limit_counts_when_the_briefs_is_used_up_too():
    work = _work(max_cost=3)
    _run(_agent(20, max_cost=3.0), work, Budget(), answer=2)
    assert work.stopped == "max_cost"
    work = _work(max_cost=30)
    _run(_agent(20, max_cost=3.0), work, Budget(), answer=2)
    assert work.stopped == ""


def test_a_helper_that_stopped_doesnt_hold_back_the_agent_that_finished():
    helper, work = _agent(20), _work(max_cost=2)
    helper.depth = 1
    _run(helper, work, Budget())
    assert work.stopped == ""


def test_work_goes_on_and_is_merged_after_a_raise(gated, healthy):  # noqa: F811
    script, _ = gated
    work = _work(max_cost=1)
    with with_brief(work) as budget, asking(lambda question, choices: choices[0]):
        assert budget is not None
        flow = script(code=[_change_that_spends(budget, 2.0), "Swapped"], code_review=[APPROVED], code_commit=["Swap them"])
        flow.run("@task swap them", session_id="s", budget=Budget(None, budget))
    assert _on_origin(healthy, "pkg/calc.py") == SWAPPED and work.stopped == ""


def test_work_within_its_brief_is_merged(gated, repo):  # noqa: F811
    script, _ = gated
    with with_brief(_work(max_cost=brief.WARN_AT)):
        facts = _merge_facts(script(code=[tool_call("write_file", path="pkg/more.py", content="x = 1\n"), "Added x"],
                                    code_review=[APPROVED], code_commit=["Add x"]))
    assert facts["merged"] is True
