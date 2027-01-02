# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The coordinator's job in the `modulus` chat: the person's words, the plan and the decisions stay in its view through long runs
of reports, restarts and new requests, and what it may do itself. Scripted models.
"""
import json
import threading
import time
from pathlib import Path

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function
from modulus.core.resources.flow import FlowError
from modulus.core.resources.llm.messages import LLMResponse, ToolCall
from modulus.core.resources.memory import Turn
from modulus.core.sessions.bus import with_session_context
from tests.support.fakes import ScriptedLLM, tool_call
from tests.support.git_repos import git
from tests.support.working_flow import REPORT, asked, escalated, live_worker, scripted_working_flow

ASKED = "Move the billing module to the new API, and please keep the old names working"
PLAN = ["[>] Client (worker b1, billing/client.py)", "[>] Reports (worker b2, billing/reports.py)"]
DECISION = "The old names stay as aliases until 2.0, because the person said so"


def _start_job(script, session="s"):
    script(modulus=escalated("Migrate billing/ in two parts"),
           coordinator=[tool_call("todo_write", items=PLAN), tool_call("record_decision", decision=DECISION),
                        "Two workers started"]).run(ASKED, session_id=session)


@pytest.fixture
def job(working_flow):
    """The working flow, with a coordinator that has a job, a plan and a decision."""
    _start_job(working_flow[0])
    return working_flow


def _report(script, agents, text="", session="s"):
    """One worker's report, and what the coordinator's model was sent for it: (system prompt, history, message)."""
    script(coordinator=["Noted"]).run(f"{REPORT}\n{text}", session_id=session)
    llm = agents["coordinator"].llm
    return llm.systems[0], llm.messages[0][:-1], llm.messages[0][-1].content


def _size(messages):
    return sum(len(m.content) for m in messages)


def test_a_long_run_of_reports_leaves_the_job_in_the_coordinators_view(job, tmp_path):
    script, agents = job
    first, _, _ = _report(script, agents)
    for n in range(12):
        system, history, message = _report(script, agents, f"part {n} " + "x" * 10_000)
    # The person's words stay in its history, however much the reports take, and the job in its view
    assert any(ASKED in m.content for m in history)
    assert ASKED in system and "Migrate billing/ in two parts" in system
    assert all(item in message for item in PLAN) and DECISION in message
    # What changes comes with the message: the system prompt, and the provider's cache of it, stay the same
    assert system == first and DECISION not in system and PLAN[0] not in system

    # The same in a new process (--continue, /restart)
    script, agents = scripted_working_flow(tmp_path / "home")
    system, _, message = _report(script, agents)
    assert ASKED in system and PLAN[1] in message and DECISION in message
    # Another conversation in the same folder has no job
    system, _, message = _report(script, agents, session="other")
    assert ASKED not in system and PLAN[1] not in message and DECISION not in message


def test_the_coordinator_is_sent_more_of_the_conversation_and_the_first_agent_no_more_than_before(job):
    script, agents = job
    for n in range(45):
        agents["coordinator"].memories[0].append("s", "coordinator", _turn(n, 1500))
    _, history, _ = _report(script, agents)
    assert _size(history) > 60_000
    script(modulus=["Two"]).run("how many workers?", session_id="s")
    sent = agents["modulus"].llm.messages[0][:-1]
    # Shortened to about half when it's full, so it isn't again at the next request
    assert 10_000 < _size(sent) <= 24_000
    # Also by turns, when they are short
    for n in range(45):
        agents["coordinator"].memories[0].append("s", "coordinator", _turn(n, 10))
    script(modulus=["Two"]).run("how many workers?", session_id="s")
    assert len([m for m in agents["modulus"].llm.messages[0][:-1] if m.role == "user"]) == 30


def _turn(n, size):
    return Turn(f"report {n} " + "x" * size, "Noted", at=time.time())


def test_the_job_survives_a_request_that_is_shortened(job):
    script, agents = job
    agents["coordinator"].compact_at = 1000
    agents["coordinator"].compact_llm = ScriptedLLM(*["Looked for files"] * 8)
    looks = [LLMResponse(text="", input_tokens=5000, tool_calls=[ToolCall(str(n), "list_files", {"pattern": f"*.{n}"})])
             for n in range(8)]
    flow = script(coordinator=[*looks, "Done"])
    flow.run(REPORT, session_id="s")
    llm = agents["coordinator"].llm
    shortened = [i for i, sent in enumerate(llm.messages) if any("Your work on this so far" in m.content for m in sent)]
    assert shortened
    last = llm.messages[shortened[-1]]
    assert ASKED in llm.systems[shortened[-1]] and any(DECISION in m.content and PLAN[1] in m.content for m in last)


def test_a_new_job_replaces_one_whose_plan_is_done(job):
    script, agents = job
    script(coordinator=[tool_call("todo_write", items=["[x] Client", "[x] Reports"]), "All merged"]).run(
        REPORT, session_id="s")
    script(modulus=escalated("Split the docs"), coordinator=["One worker"]).run("Now split up the docs", session_id="s")
    system, _, message = _report(script, agents)
    assert "Now split up the docs" in system and "Split the docs" in system
    assert ASKED not in system and "Client" not in message and DECISION not in message


def test_a_request_while_the_job_is_under_way_is_added_to_it(job):
    """A question or a correction is escalated the same way as a new job: it must not push the job out."""
    script, agents = job
    script(modulus=escalated("The person wants the reports part first"), coordinator=["Will do"]).run(
        "do the reports first", session_id="s")
    system, _, message = _report(script, agents)
    assert system.index(ASKED) < system.index("do the reports first") and DECISION in message
    # When it is another job after all, the coordinator says so
    script(modulus=escalated("Stop that and split the docs"),
           coordinator=[tool_call("record_decision", decision="One worker for the docs", new_job=True), "OK"]).run(
        "forget billing, split up the docs", session_id="s")
    # It's told what is gone, in case some of it still counts
    assert ASKED in agents["coordinator"].llm.messages[1][-1].tool_results[0].content
    system, _, message = _report(script, agents)
    assert PLAN[0] not in message
    assert "forget billing, split up the docs" in system and ASKED not in system and "reports first" not in system
    assert "One worker for the docs" in message and DECISION not in message


def _view(script, agents, *calls):
    """What the tool calls of one turn return, and the plan and decisions in the coordinator's next message."""
    script(coordinator=[*calls, "OK"]).run(REPORT, session_id="s")
    sent = agents["coordinator"].llm.messages[-1]
    returned = [r.content for m in sent for r in m.tool_results or []][-len(calls):]
    _, _, message = _report(script, agents)
    return returned, message[message.index("## Your plan"):]


def test_one_item_of_the_plan_changes_without_writing_the_others_again(job):
    script, agents = job
    returned, view = _view(script, agents, tool_call("todo_write", change=1, to="[x]"),
                           tool_call("todo_write", add="[ ] Docs (worker b3)"),
                           tool_call("todo_write", items=[], change=2, to="2. [>] Reports (worker b9)"))
    assert returned[0] == f"1/2 done\n1. [x] {PLAN[0][4:]}" and returned[1] == "1/3 done\n3. [ ] Docs (worker b3)"
    # What's done is only counted, and the others keep the numbers that `change` and `remove` take
    assert "\n\n(1 finished item left out)\n2. [>] Reports (worker b9)\n3. [ ] Docs (worker b3)\n\n" in view
    returned, view = _view(script, agents, tool_call("todo_write", remove=2))
    assert returned == [f"1/2 done\n1. [x] {PLAN[0][4:]}\n2. [ ] Docs (worker b3)"] and "Reports" not in view


def test_a_plan_with_nothing_left_says_so(job):
    script, agents = job
    _, view = _view(script, agents, tool_call("todo_write", change=1, to="[x]"), tool_call("todo_write", change=2, to="[x]"))
    assert "## Your plan for the job\n\n(all done: 2 finished items left out)\n\n" in view and PLAN[0][4:] not in view


def test_a_plan_is_left_alone_by_a_change_that_cant_be_made(job):
    script, agents = job
    changes = [({"change": 3, "to": "[x]"}, "no item 3"), ({"change": -1, "to": "[x]"}, "no item -1"),
               ({"remove": 9}, "no item 9"), ({"change": 1}, "go together"), ({"add": "Docs"}, "start each item"),
               ({"add": "[ ] a", "remove": 1}, "give one of these"), ({}, "give one of these")]
    returned, view = _view(script, agents, *(tool_call("todo_write", **arguments) for arguments, _ in changes))
    wrong = [(arguments, said) for (arguments, problem), said in zip(changes, returned, strict=True) if problem not in said]
    assert not wrong and f"## Your plan for the job\n\n1. {PLAN[0]}\n2. {PLAN[1]}\n\n## Decisions" in view, (wrong, view)


def test_a_decision_is_replaced_or_dropped_and_the_others_keep_their_numbers(job):
    script, agents = job
    _view(script, agents, tool_call("record_decision", decision="Release as 2.1"),
          tool_call("record_decision", decision="Docs come last"))
    returned, view = _view(script, agents, tool_call("record_decision", decision="Release as 3.0", replaces=2),
                           tool_call("record_decision", drop=1), tool_call("record_decision", drop=7))
    assert "decision 2 (3 for" in returned[0] and "Dropped decision 1 (2 for" in returned[1] and "no decision 7" in returned[2]
    assert "3. Docs come last\n2. Release as 3.0" in view and "2.1" not in view and DECISION not in view


def test_the_number_of_a_dropped_decision_isnt_used_again(job):
    script, agents = job
    _view(script, agents, tool_call("record_decision", decision="Release as 2.1"), tool_call("record_decision", drop=2),
          tool_call("todo_write", change=1, to="[x]"))
    returned, view = _view(script, agents, tool_call("record_decision", decision="Docs come last"))
    assert "decision 3 (2 for" in returned[0] and "3. Docs come last" in view
    # Also when none is left
    returned, view = _view(script, agents, tool_call("record_decision", drop=1), tool_call("record_decision", drop=3),
                           tool_call("record_decision", decision="Two workers"))
    assert "Dropped decision 3 (0 for" in returned[1] and "decision 4 (1 for" in returned[2] and "4. Two workers" in view


def test_items_taken_out_from_the_highest_number_down_are_the_ones_meant(job):
    script, agents = job
    _, view = _view(script, agents, tool_call("todo_write", items=["[ ] A", "[ ] B", "[ ] C", "[ ] D"]),
                    tool_call("todo_write", remove=3), tool_call("todo_write", remove=1))
    assert "1. [ ] B\n2. [ ] D" in view
    described = agents["coordinator"].tools["todo_write"].spec().parameters["properties"]["remove"]["description"]
    assert "begin with the highest" in described


def test_decisions_kept_by_an_older_version_get_numbers(job):
    script, agents = job
    [file] = Path(".modulus/jobs").glob("*.json")
    file.write_text(json.dumps({**json.loads(file.read_text()), "decisions": ["First", "7. Second", "Third"]}))
    _, view = _view(script, agents, tool_call("record_decision", drop=7))
    assert "1. First\n8. Third" in view and "Second" not in view


def test_a_correction_before_there_is_a_plan_doesnt_push_the_job_out(working_flow):
    script, agents = working_flow
    script(modulus=escalated("Migrate billing/"), coordinator=["Which names?"]).run(ASKED, session_id="s")
    script(coordinator=["Thanks"]).run("the public ones", session_id="s")     # it asked, so the answer goes to it
    system, _, _ = _report(script, agents)
    assert ASKED in system and "the public ones" in system


def test_what_a_program_wrote_isnt_kept_as_the_persons_words(working_flow):
    script, agents = working_flow
    woken = "[automatic] background p1 (make) exited 1"
    script(modulus=escalated("Fix the build in three packages"), coordinator=["On it"]).run(woken, session_id="s")
    system, _, _ = _report(script, agents)
    shown = system[system.index("## Your job"):]
    assert "Fix the build in three packages" in shown and woken not in shown and "The person's words" not in shown


def test_a_very_long_job_is_shortened_in_the_coordinators_view(working_flow):
    script, agents = working_flow
    script(modulus=escalated("task " * 20_000), coordinator=[
        tool_call("todo_write", items=[f"[x] old part {n} {'y' * 300}" for n in range(40)] + ["[ ] The last part"]),
        *[tool_call("record_decision", decision=f"Decision {n} " + "z" * 400) for n in range(20)], "Started"]).run(
        "start of it " + "words " * 20_000 + "end of it", session_id="s")
    job = load_function("functions/code_tools/coordination/job.job_environment").__globals__
    system, _, message = _report(script, agents)
    shown = system[system.index("## Your job"):]
    assert "start of it" in shown and "end of it" in shown
    assert len(shown) < job["REQUEST_CHARS"] + job["TASK_CHARS"] + 10_000    # the rest is the notes and the date
    # The newest decisions, and what's left of the plan
    assert "Decision 19 " in message and "Decision 0 " not in message and "oldest)" in message
    assert "[ ] The last part" in message and "40 finished items left out" in message


def test_the_coordinator_can_have_a_question_looked_up(working_flow):
    script, agents = working_flow
    flow = script(modulus=escalated("Find out who calls add()"),
                  coordinator=[tool_call("explore", task="Who calls add()?"), "Only the tests do"],
                  code_explore=["tests/test_calc.py:4 calls it"])
    assert flow.run("who calls add, everywhere?", session_id="s").output == "Only the tests do"
    assert "tests/test_calc.py:4" in agents["coordinator"].llm.messages[1][-1].tool_results[0].content


def test_two_parts_in_the_same_file_go_to_one_helper_that_leaves_the_checkout_alone(working_flow, repo, monkeypatch):
    script, agents = working_flow
    monkeypatch.setenv("MODULUS_CWD", str(repo))
    before = git(repo, "status", "--porcelain")
    flow = script(modulus=escalated("Add subtract() and multiply() to pkg/calc.py"),
                  coordinator=[tool_call("delegate", task="Draft subtract() and multiply() in pkg/more.py"), "Drafted"],
                  code_worker=[tool_call("write_file", path="pkg/more.py", content="def multiply(a, b):\n    return a * b\n"),
                               "Wrote both"])
    assert flow.run("add subtract and multiply", session_id="s").output == "Drafted"
    result = agents["coordinator"].llm.messages[1][-1].tool_results[0].content
    # The draft reaches it as a patch, and an uncommitted change never reaches the checkout workers merge into
    assert '"status": "patch"' in result and "+def multiply(a, b):" in result
    assert git(repo, "status", "--porcelain") == before and not (repo / "pkg/more.py").exists()


def test_the_coordinator_writes_in_its_session_folder_and_never_code(working_flow, repo, tmp_path, monkeypatch):
    script, agents = working_flow
    monkeypatch.setenv("MODULUS_HOME", str(tmp_path / "home"))
    brief = tmp_path / "home/.modulus/session-files/s/brief.md"
    source = (repo / "pkg/calc.py").read_text()
    flow = script(modulus=escalated("Two parts"), coordinator=[
        tool_call("write_file", path="pkg/more.py", content="x = 1\n", commit_subject="Add more"),
        tool_call("edit_file", path="pkg/calc.py", old=source, new=""),
        tool_call("write_file", path=str(brief), content="The brief\n"),
        tool_call("edit_file", path=str(brief), old="The", new="A"), "Done"])
    with with_session_context("s", 1, str(repo)):
        flow.run("do both", session_id="s")
    results = [sent[-1].tool_results[0] for sent in agents["coordinator"].llm.messages[1:]]
    assert [r.is_error for r in results] == [True, True, False, False]
    assert "Give the change to a worker" in results[0].content
    assert not (repo / "pkg/more.py").exists() and (repo / "pkg/calc.py").read_text() == source
    assert brief.read_text() == "A brief\n"


def test_the_coordinators_prompt_says_when_a_part_is_a_session_and_when_a_subagent(home_template):
    prompt = (home_template / "prompts/coordinator.prompt").read_text()
    assert "**A worker session** for a part that is large, independent" in prompt
    assert "**A subagent** for work inside one change, and for anything read-only" in prompt
    assert "One worker with helpers beats several workers when the parts touch the same files" in prompt
    assert "one-line fix" not in prompt and "queued to merge" in prompt


def test_a_message_that_goes_straight_to_the_coordinator_is_added_to_its_job(job, tmp_path):
    script, agents = job
    with live_worker():
        script(coordinator=["Will do"]).run("do the reports first", session_id="s")
        assert asked(agents) == {"coordinator"}
        script, agents = scripted_working_flow(tmp_path / "home")
        system, _, message = _report(script, agents)
        assert system.index(ASKED) < system.index("do the reports first")
        assert all(item in message for item in PLAN) and DECISION in message
        # Asked for another job in place of it, the coordinator can still drop the old one
        script(coordinator=[tool_call("record_decision", decision="One worker for the docs", new_job=True), "OK"]).run(
            "forget billing, split up the docs", session_id="s")
        system, _, message = _report(script, agents)
    assert "forget billing, split up the docs" in system and ASKED not in system
    assert "One worker for the docs" in message and DECISION not in message and PLAN[0] not in message


def test_a_message_after_the_plan_is_done_keeps_the_job_while_its_workers_are_open(job):
    script, agents = job
    done = ["[x] Client", "[x] Reports"]
    with live_worker():
        script(coordinator=[tool_call("todo_write", items=done), "All merged"]).run(REPORT, session_id="s")
        script(coordinator=["Closed"]).run("good, close the workers", session_id="s")
        system, _, message = _report(script, agents)
    assert ASKED in system and "good, close the workers" in system
    assert "(all done: 2 finished items left out)" in message and DECISION in message


@pytest.mark.parametrize("ending", ["stopped", "asked"])
def test_the_message_after_a_coordinators_unfinished_request_keeps_the_job(job, ending):
    script, agents = job
    if ending == "asked":
        script(modulus=escalated("Check the names"), coordinator=["Keep both names?"]).run("and the names?", session_id="s")
    else:
        stop = threading.Event()
        with pytest.raises(FlowError) as error:     # as soon as the escalation is announced
            script(modulus=escalated("Check the names"), coordinator=["not reached"]).run(
                "and the names?", session_id="s", cancel=stop,
                on_event=lambda e: stop.set() if e.get("event") == "notice" else None)
        assert error.value.stopped
    script(coordinator=["Going on"]).run("yes, go on", session_id="s")
    assert asked(agents) == {"coordinator"}
    system, _, message = _report(script, agents)
    assert system.index(ASKED) < system.index("and the names?") < system.index("yes, go on")
    assert PLAN[1] in message and DECISION in message


def test_what_is_left_of_the_coordinators_job_is_its_plan_and_an_open_question(working_flow):
    script, _ = working_flow
    job_left = load_function(f"{HOME_TEMPLATE}/functions/code_tools/coordination/escalate.job_left")
    assert job_left("s") == ""
    _start_job(script)
    parts = sum(not item.startswith("[x]") for item in PLAN)
    assert parts and job_left("s").startswith(f"{parts} item")
    done = [f"[x] {item.split('] ', 1)[-1]}" for item in PLAN]
    script(coordinator=[tool_call("todo_write", items=done), "Close the workers?"]).run(REPORT, session_id="s")
    assert job_left("s") == "its last request didn't finish, or ended with a question"
    script(coordinator=["Closed them"]).run("yes", session_id="s")
    assert job_left("s") == "" and job_left("other") == ""


def test_the_plan_the_chat_shows_stays_until_the_job_is_replaced(job):
    script, _ = job
    current_plan = load_function("functions/code.current_plan")
    marks = {"done": "x", "doing": ">", "todo": " "}

    def plan():
        return [f"[{marks[item['status']]}] {item['text']}" for item in current_plan("s")["items"]]

    assert plan() == PLAN
    script(coordinator=["Noted"]).run(REPORT, session_id="s")
    with live_worker():
        script(coordinator=["Will do"]).run("the reports first, please", session_id="s")
    assert plan() == PLAN
    events = []
    done = ["[x] Client", "[x] Reports"]
    script(coordinator=[tool_call("todo_write", items=done), "All merged"]).run(
        REPORT, session_id="s", on_event=events.append)
    assert [item["status"] for e in events if e["event"] == "plan" for item in e["items"]] == ["done", "done"]
    assert plan() == done
    script(modulus=escalated("Split the docs"), coordinator=["One worker"]).run("Now split up the docs", session_id="s")
    assert plan() == []
    # Put aside by the coordinator itself, the plan goes from the screen at once
    _start_job(script)
    events.clear()
    script(modulus=escalated("Stop that"), coordinator=[
        tool_call("record_decision", decision="One worker for the docs", new_job=True), "OK"]).run(
        "forget billing", session_id="s", on_event=events.append)
    assert [e["items"] for e in events if e["event"] == "plan"] == [[]] and plan() == []
