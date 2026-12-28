# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tests for what an outcome has as fields next to its text: the result, the evidence for the work, what was left open, and
what a coordinating worker said in turns that weren't reported. And that none of it has secrets.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict

import pytest

from modulus.core import reports
from modulus.core.resources.runtime.terminal import jobs, outcomes
from modulus.core.resources.runtime.terminal.outcomes import push_merge
from tests.test_jobs import MANAGER, crash, manager_chat, settled, worker
from tests.test_jobs import quick as quick
from tests.test_outcomes import Gate, boss_chat, send, soon, worker_chat
from tests.test_reports_to import BOSS, WORKER, running
from tests.test_reports_to import live as live
from tests.test_rounds import RUN, coding, nested, step
from tests.test_session_bus import short_home as short_home

KEY = "sk-ant-" + "a1B2" * 12
TESTS = {"scope": "related", "status": "passed", "passed": 12, "failed": 0, "skipped": 1}
FILES = {"count": 5, "paths": ["a.py", "b.py", "c.py", "d.py", "e.py"]}
SINCE = "Said since the last report, oldest first:"


def report_of(answer, request="add g", hooks=None):
    """The one report that a worker's request leaves in the coordinator's mailbox."""
    chat = worker_chat(answer)
    chat._hook = lambda name: (hooks or {}).get(name)

    async def _run():
        async with running(chat):
            send(request)
            assert await soon(lambda: reports.pending(BOSS))
    asyncio.run(_run())
    [report] = reports.pending(BOSS)
    return report


# ---------- the result and the evidence ----------

def test_the_result_is_there_as_fields(live):
    result = report_of(lambda *_: "Added g.").data["result"]
    assert result["answer"] == "Added g." and result["questions"] == 0 and "cost" in result
    assert "error" not in result and "risks" not in result


def test_an_error_is_there_as_a_field(live):
    def fail(_text, event, _on_event):
        event.error = {"message": "the model refused"}
    result = report_of(fail).data["result"]
    assert result["error"] == "the model refused" and "answer" not in result


def test_a_long_answer_is_cut_in_the_field_where_the_text_cuts_it(live):
    report = report_of(lambda *_: "x" * 100_000)
    answer = report.data["result"]["answer"]
    assert "[cut here: the first" in answer and report.text.endswith(answer)
    assert len(json.dumps(answer)) < outcomes.MAX_RESULT_BYTES + 200


def test_the_evidence_of_the_flow_is_passed_on_and_said_in_one_line(live):
    def answer(_text, _event, on_event):
        on_event({"event": "merge", "merged": True, "branch": "main", "commit": "abcdef1234567890", "tests": TESTS, "files": FILES})
        return "done"
    report = report_of(answer)
    assert report.data["merge"]["tests"] == TESTS and report.data["merge"]["files"] == FILES
    assert ("Merged into main as commit abcdef1234.\n"
            "Tests (related): passed (12 passed, 0 failed, 1 skipped). 5 files changed: a.py, b.py, c.py, 2 more.\n") in report.text


@pytest.mark.parametrize("facts, line", [
    ({}, ""),
    ({"tests": {"scope": "none"}, "files": {"count": 1, "paths": ["a.md"]}}, "No tests ran. 1 file changed: a.md."),
    ({"tests": {"scope": "full", "status": "stopped"}}, "Tests (full): stopped."),
    ({"files": {"count": 60}}, "60 files changed."),
    # A flow of the person's own may put anything there
    ({"tests": "ok", "files": ["a.py"]}, ""),
    ({"tests": {"scope": "none"}, "files": {"count": "5", "paths": ["a.py"]}}, "No tests ran."),
])
def test_the_line_says_only_what_is_known(facts, line):
    assert outcomes.evidence_line(facts) == line


def test_a_queued_merge_has_its_evidence_too(live):
    assert push_merge(BOSS, "modulus/coding-1", {"merged": True, "branch": "main", "tests": TESTS, "files": FILES}, "",
                      session_id=WORKER, task_id=1) is None
    [report] = reports.pending(BOSS)
    assert report.data["merge"]["tests"] == TESTS and "Tests (related): passed" in report.text


QUEUED = {"merged": False, "queued": True, "why_not_merged": "it's queued to merge", "branch": "modulus/coding-1", "worktree": "/w"}


@pytest.mark.parametrize("facts, said, noted", [
    (QUEUED, "All done, uncommitted on the flow branch.", True), ({"merged": True, "branch": "main"}, "It is not committed.", True),
    (QUEUED, "All done.", False),
    # Here it's true
    ({"merged": False, "why_not_merged": "the request asked", "worktree": "/w"}, "Left uncommitted.", False),
])
def test_an_answer_that_calls_committed_work_uncommitted_is_put_right(live, facts, said, noted):
    def answer(_text, _event, on_event):
        on_event({"event": "merge", "step": "merge", **facts})
        return said
    report = report_of(answer)
    assert ("(Written before its change was committed." in report.text) is noted
    assert ("It's committed there, and isn't merged yet" in report.text) is bool(facts.get("queued"))
    assert report.data["result"]["answer"] == said


def _turn(read, cached, written):
    return {"input_tokens": read, "cached_input_tokens": cached, "output_tokens": written}


@pytest.mark.parametrize("cost, covered, line", [
    (0.0, True, "$0 (subscription) · 1.2M tokens read (75% cached), 3k written · "),
    (0.0, False, "$0 · 1.2M tokens read (75% cached), 3k written · "),
    (None, False, "\n1.2M tokens read (75% cached), 3k written · "), (1.5, False, "$1.5")])
def test_tokens_are_given_where_dollars_say_nothing(cost, covered, line):
    trace = [{"node": "chat", "steps": [{"step": "lead", "turns": [_turn(800_000, 700_000, 2000), {"input_tokens": None}],
                                         "subagents": [{"turns": [_turn(100_000, 0, 500)],
                                                        "subagents": [{"turns": [_turn(300_000, 200_000, 500)]}]}]}]}, {"step": "x"}]
    tokens = outcomes.tokens_of(trace)
    assert tokens == {"input": 1_200_000, "cached_input": 900_000, "output": 3000}
    text, data = outcomes._outcome({"status": "done", "cost": cost, "elapsed": 65.0, "questions": 0, "result": "ok"}, "add g", [],
                                   tokens=tokens, covered=covered)
    assert line in text and "1m 5s" in text and data["result"]["tokens"] == tokens
    assert ("tokens read" in text) is not bool(cost)


def test_an_outcome_has_the_tokens_of_its_run(live):
    def answer(_text, event, _on_event):
        event.trace = [{"step": "a", "agent": "a", "output": "x", "turns": [_turn(1500, 0, 20)]}]
        return "done"
    report = report_of(answer)
    assert report.data["result"]["tokens"] == {"input": 1500, "cached_input": 0, "output": 20}
    assert "2k tokens read, 20 written" in report.text


# ---------- what was left open ----------

def test_what_the_flow_says_is_left_open_is_a_field_and_in_the_text(live):
    def answer(_text, event, _on_event):
        event.trace = list(RUN)
        return "done"
    report = report_of(answer, hooks={"risks": lambda _trace: [f"uses {KEY}", *(f"risk {n}" for n in range(12))]})
    risks = report.data["result"]["risks"]
    assert risks[:2] == ["uses <redacted>", "risk 0"] and risks[-1] == "and 3 more" and len(risks) == 11
    assert "Left open:\n- uses <redacted>\n- risk 0\n" in report.text and report.text.endswith("Result:\ndone")


PROBLEM = {"where": "a.py:3", "problem": "no test for an empty list", "fix": "add one"}


@pytest.mark.parametrize("steps, expected", [
    ([step("lead", "A"), step("review", verdict="approved", problems=[PROBLEM], checked="all")],
     ["the review's remark on a.py:3: no test for an empty list"]),
    # Sent back for it, so it was worked on
    ([step("review", verdict="revise", problems=[PROBLEM]), step("lead", "B"), step("review", verdict="approved", problems=[])], []),
    ([step("give_up", verdict="known", known_issues=["t.py::a", "t.py::b"]), step("give_up", verdict="known", known_issues=["t.py::a"])],
     ["left failing as a known issue: t.py::a", "left failing as a known issue: t.py::b"]),
    # An agent's own words aren't a source
    ([step("lead", "Open risk: the cache is never cleared")], []),
])
def test_the_coding_flow_takes_risks_only_from_steps_that_say_them_as_data(steps, expected):
    assert coding("risks")(nested([step("route", route="task"), *steps])) == expected


# ---------- secrets ----------

@pytest.mark.parametrize("ends", ["answer", "error"])
def test_no_part_of_an_outcome_has_a_secret(live, monkeypatch, ends):
    monkeypatch.setenv("SOME_API_KEY", "plain-looking-value")

    def answer(_text, event, on_event):
        on_event({"event": "merge", "merged": False, "why_not_merged": f"the push with {KEY} was refused", "branch": "b"})
        said = f"I used {KEY} and plain-looking-value"
        if ends == "answer":
            return said
        event.error = {"message": said}
    report = report_of(answer, request=f"use {KEY}")
    whole = json.dumps(asdict(report))
    assert KEY not in whole and "plain-looking-value" not in whole
    assert "I used <redacted>" in report.data["result"][ends] and "the push with <redacted>" in report.data["merge"]["why_not_merged"]
    assert 'use <redacted>"' in report.text


@pytest.mark.parametrize("before", range(140, 160, 4))
def test_a_key_where_the_request_is_cut_leaves_no_half_of_it(live, before):
    report = report_of(lambda *_: "x", request=f"{'a' * before} {KEY}")
    assert "sk-ant" not in report.text and "sk-ant" not in report.summary


def test_a_key_where_the_answer_is_cut_leaves_no_half_of_it(live):
    for room in range(0, 60, 10):
        report = report_of(lambda *_, n=room: "a" * (outcomes.MAX_RESULT_BYTES - n) + f" {KEY}")
        reports.close(BOSS, report.id)
        assert "sk-ant" not in json.dumps(asdict(report))


def test_a_queued_merge_has_no_secrets(live):
    push_merge(BOSS, "b", {"merged": False, "why_not_merged": f"refused {KEY}"}, f"git said {KEY}", session_id=WORKER, task_id=1)
    assert KEY not in json.dumps(asdict(reports.pending(BOSS)[0]))


# ---------- what a manager only states ----------

def stating(turns, says):
    """A manager with two parts for its worker, which says each of `says` in turn."""
    left = list(says)

    def answer(text, _event, _on_event):
        turns.append(text)
        if len(turns) <= 2:
            send(f"part {len(turns)}")
        return left.pop(0)
    return worker_chat(answer, reports_to=BOSS, session=MANAGER)


def in_parts():
    gates = {"part 1": Gate(), "part 2": Gate()}
    return gates, worker(lambda text, event, on_event: gates[text](text, event, on_event))


def test_a_problem_a_manager_only_states_goes_up_with_the_next_outcome_once(live):
    (gates, below), (boss, got) = in_parts(), boss_chat()
    manager = stating([], ["handed out", f"Part 1 can't work: the API is gone, says {KEY}.", "all checked"])

    async def _run():
        async with running(boss), running(manager), running(below):
            send("the job", MANAGER)
            assert await soon(lambda: got)
            gates["part 1"].go.set()
            assert await soon(gates["part 2"].started.is_set)
            await settled(got, 1)
            [note] = (reports.job_note(MANAGER, 1) or {})["notes"]
            assert note["answer"] == "Part 1 can't work: the API is gone, says <redacted>."
            gates["part 2"].go.set()
            assert await soon(lambda: len(got) == 2)
            await settled(got, 2)
    asyncio.run(_run())
    assert f"{SINCE}\n\nPart 1 can't work: the API is gone, says <redacted>.\n\nResult:\nall checked" in got[1]
    assert SINCE not in got[0]


def test_what_was_said_outlives_a_restart_and_is_a_field_of_the_closing(live):
    gates, below = in_parts()
    turns = []
    first = stating(turns, ["handed out", "Part 1 can't work."])

    async def _run():
        async with running(below):
            async with running(first):
                send("the job", MANAGER)
                assert await soon(lambda: len(reports.pending(BOSS)) == 1)
                gates["part 1"].go.set()
                assert await soon(lambda: (reports.job_note(MANAGER, 1) or {}).get("notes"))
                first.restart_argv = ["modulus", "--resume", MANAGER]
            assert len(reports.pending(BOSS)) == 1
            async with running(manager_chat([])):
                pass
            gates["part 2"].go.set()
    asyncio.run(_run())
    closing = reports.pending(BOSS)[1]
    assert closing.data["status"] == "closed" and [one["answer"] for one in closing.data["notes"]] == ["Part 1 can't work."]
    assert f"{SINCE}\n\nPart 1 can't work." in closing.text


def test_what_does_not_fit_with_the_rest_is_reported_at_once_and_nothing_is_lost(live, monkeypatch):
    monkeypatch.setattr(jobs, "MAX_NOTES_BYTES", 40)
    (gates, below), (boss, got) = in_parts(), boss_chat()
    long = "Part 1 can't work, and this is why: " + "because " * 20
    manager = stating([], ["handed out", long, "all checked"])

    async def _run():
        async with running(boss), running(manager), running(below):
            send("the job", MANAGER)
            assert await soon(lambda: got)
            gates["part 1"].go.set()
            assert await soon(lambda: len(got) == 2)
            gates["part 2"].go.set()
            assert await soon(lambda: len(got) == 3)
    asyncio.run(_run())
    assert "its job is still open" in got[1] and got[1].endswith(long.strip()) and SINCE not in got[2]


def test_a_crash_is_told_with_what_was_said_before_it(live):
    crash(MANAGER, BOSS, state="idle", job={"state": "open"})
    reports.note_job(MANAGER, 1, {"since": 1.0, "told": "open", "up": BOSS, "notes": [{"at": 2.0, "answer": "Part 1 can't work."}]})
    reports.workers_by_task(BOSS)
    [report] = reports.pending(BOSS)
    assert report.data["status"] == "died" and report.data["notes"] == [{"at": 2.0, "answer": "Part 1 can't work."}]
    assert report.text.endswith(f"{SINCE}\n\nPart 1 can't work.") and reports.job_note(MANAGER, 1) is None
