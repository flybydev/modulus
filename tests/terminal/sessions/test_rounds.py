# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tests for the answers of a request's earlier rounds in what its coordinator is told: which ones the coding flow gives, how
they read, and that neither their size nor a function that fails keeps the outcome from arriving whole.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest
from hypothesis import given
from hypothesis import strategies as st

from modulus.core.git import merge_queue
from modulus.core.resources.flow import FlowError
from modulus.core.runs import RunStore
from modulus.core.sessions import protocol, reports
from modulus.core.sessions.bus import MAX_STREAM_BYTES, AttachConnection, with_session_context
from modulus.terminal.sessions import outcomes, rounds
from tests.code_agent.git.test_merge_gate import APPROVED, BIG, _on_origin, _write_in_worktree
from tests.code_agent.git.test_merge_gate import _template_home as _template_home
from tests.code_agent.git.test_merge_gate import gated as gated
from tests.code_agent.git.test_merge_gate import healthy as healthy
from tests.core.sessions.test_bus import short_home as short_home
from tests.core.sessions.test_protocol import old_report, put, transcript
from tests.core.sessions.test_reports_to import BOSS, WORKER, running
from tests.core.sessions.test_reports_to import live as live
from tests.support.tool_parts import code as coding
from tests.terminal.sessions.test_outcomes import boss_chat, both, send, soon, worker_chat
from tests.terminal.sessions.test_outcomes import quick as quick

THREE = [{"answer": "Built the parser. Left out comments.", "why": "the checks failed: 1 failed"},
         {"answer": "Fixed the test, and added a cache.", "why": "the review asked for changes (2 problems)"},
         {"answer": "Fixed the two points.", "why": ""}]
RUN = [{"node": "code", "flow": "code", "steps": []}]
EARLIER = "Earlier answers in this request, oldest first."


def chat_with(hook, ends=lambda event: "Fixed the two points.", facts=None):
    """A worker whose requests end as `ends(event)` says, and whose flow has `hook` as its `rounds` function."""
    def answer(_text, event, on_event):
        event.trace = list(RUN)
        if facts:
            on_event({"event": "merge", **facts})
        return ends(event)
    chat = worker_chat(answer)
    chat._hook = lambda name: hook if name == "rounds" else None
    return chat


def report_of(chat):
    """The report the coordinator's mailbox gets for one request."""
    async def _run():
        async with running(chat):
            send("add a parser")
            assert await soon(lambda: reports.pending(BOSS))
    asyncio.run(_run())
    [report] = reports.pending(BOSS)
    reports.close(BOSS, report.id)
    return report


def without_time(text):
    return [line for line in text.splitlines() if "questions asked" not in line]


def untimed(data):
    return {**data, "result": {k: v for k, v in data["result"].items() if k != "elapsed"}}


# ---------- how they read ----------

def test_an_outcome_has_the_last_answer_first_and_then_the_earlier_ones_in_order(live):
    report = report_of(chat_with(lambda _trace: THREE))
    result, before = report.text.split(EARLIER)
    assert result.rstrip().endswith("Result:\nFixed the two points.")
    assert before == (" Later rounds may have corrected them; the result above is the current state.\n\n"
                      "Round 1 of 3, then the checks failed: 1 failed:\nBuilt the parser. Left out comments.\n\n"
                      "Round 2 of 3, then the review asked for changes (2 problems):\nFixed the test, and added a cache.")
    assert report.data["rounds"] == [{"round": n, **one} for n, one in enumerate(THREE[:2], 1)]
    assert protocol.OUTCOME_ROUNDS in report.capabilities and report.protocol == 1


def test_an_outcome_of_one_round_is_what_it_was(live):
    plain = report_of(chat_with(None))
    one = report_of(chat_with(lambda _trace: THREE[-1:]))
    assert without_time(one.text) == without_time(plain.text) and one.text.endswith("Result:\nFixed the two points.")
    assert untimed(one.data) == untimed(plain.data) and "rounds" not in one.data


@pytest.mark.parametrize("error, how", [
    ({"message": "Stopped", "stopped": True}, "was stopped"), ({"message": "the model refused"}, "failed")])
@pytest.mark.parametrize("count", [1, 3])
def test_a_request_without_a_result_has_every_answer_it_gave(live, error, how, count):
    def ends(event):
        event.error = error
    report = report_of(chat_with(lambda _trace: THREE[:count], ends))
    assert f"Answers from before it {how}, oldest first." in report.text and "the result above" not in report.text
    assert [one["answer"] for one in report.data["rounds"]] == [one["answer"] for one in THREE[:count]]
    places = [report.text.index(one["answer"]) for one in THREE[:count]]
    assert places == sorted(places)
    if how == "failed":
        assert report.text.index("Error:\nthe model refused") < places[0]


def test_secrets_in_earlier_answers_are_taken_out(live):
    key = "sk-ant-" + "a1B2" * 12
    report = report_of(chat_with(lambda _trace: [{"answer": f"Set it to {key}", "why": f"{key} was refused"}, THREE[-1]]))
    assert "Set it to" in report.text and key not in report.text and key not in json.dumps(report.data)


def test_a_coordinator_reads_an_outcome_of_a_worker_that_does_not_know_rounds(live):
    boss, got = boss_chat()
    put(old_report(protocol=1, capabilities=["message", "report.outcome"], data={"task": 1, "status": "done"}))

    async def _run():
        async with running(boss):
            assert await soon(lambda: got and reports.pending(BOSS) == [])
    asyncio.run(_run())
    assert got[0].endswith("finished (done)")


# ---------- their size ----------

@pytest.mark.parametrize("letter", ["a", "\u4e16", '"'])
@pytest.mark.parametrize("last", [10, 100_000])
def test_the_largest_rounds_arrive_and_never_cost_the_facts_or_the_result(live, letter, last):
    """Through the mailbox to the coordinator's agent, with a program attached to each of the two sessions."""
    many = [{"answer": f"answer {n} " + letter * 50_000, "why": "the review asked for changes " * 40} for n in range(1, 6)]
    result = "the result " + letter * last
    facts = {"merged": False, "why_not_merged": "a conflict " * 4000, "branch": "modulus/coding-1"}
    worker = chat_with(lambda _trace: [*many, {"answer": result, "why": ""}], lambda _event: result, facts)
    boss, got = boss_chat()
    seen, read = {WORKER: [], BOSS: []}, []
    pending = reports.pending

    def keep(coordinator, *args, **more):
        found = pending(coordinator, *args, **more)
        read.extend(found)
        return found

    async def _run():
        async with both(worker, boss):
            watching = [AttachConnection(session, interactive=False) for session in (WORKER, BOSS)]
            for session, connection in zip((WORKER, BOSS), watching, strict=True):
                threading.Thread(target=lambda c=connection, s=session: seen[s].extend(c.messages()), daemon=True).start()
            send("add a parser")
            assert await soon(lambda: got)
            for session in (WORKER, BOSS):
                assert await soon(lambda s=session: any(m["type"] == "task_done" for m in seen[s])), session
            for connection in watching:
                connection.close()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(reports, "pending", keep)
        asyncio.run(_run())

    text = got[0].split("task #1 ---\n", 1)[1]
    assert len(json.dumps(text)) <= outcomes.MAX_OUTCOME_BYTES
    head = text.split("\nResult:\n")[0]
    assert head.startswith('finished (done): "add a parser"\nNot merged: a conflict')
    assert "The work is on branch modulus/coding-1." in head and "Idle, with nothing queued." in head
    said, before = text.split("\nResult:\n")[1].split(EARLIER)
    # The result comes before the others: all of a short one, and most of the room for a long one
    assert result in said if last == 10 else len(json.dumps(said)) > 20 * 1024
    assert len(json.dumps(EARLIER + before)) <= rounds.MAX_EARLIER_BYTES + 2
    # The middle ones go first, and each cut is said
    assert before.count("[left out here: ") + before.count("[cut here: ") == 5
    if last == 10:
        assert before.count("[left out here: ") == 4 and "answer 1 " in before.split("Round 2 of 6")[0]
    [data] = {json.dumps(r.data["rounds"]) for r in read if "rounds" in r.data}
    assert [one["round"] for one in json.loads(data)] == [1, 2, 3, 4, 5]
    assert len(data) < rounds.MAX_EARLIER_BYTES + 1024
    for session in seen:
        assert all(len(json.dumps(m)) < MAX_STREAM_BYTES for m in seen[session])


# A short text many times over: long ones take most of the time to make up
@given(answers=st.lists(st.builds(str.__mul__, st.text(max_size=30), st.integers(1, 100)), min_size=1, max_size=12),
       room=st.integers(-100, 13_000), status=st.sampled_from(["done", "error", "stopped"]))
def test_earlier_answers_never_take_more_than_their_room(answers, room, status):
    found = [rounds.Round(n, answer, "why") for n, answer in enumerate(answers, 1)]
    text, data = rounds.told(found, status, len(found) + 1, room)
    assert rounds.json_size(text) <= max(room, 0)
    whole = [one["answer"] for one in data] == answers
    assert whole or not text or "[cut here: " in text or "[left out here: " in text or "were left out" in text


# ---------- a function that doesn't do its part ----------

def raises(_trace):
    raise KeyError("no such step")


def hangs(_trace):
    time.sleep(30)


@pytest.mark.parametrize("hook, problem", [
    (raises, "no such step"), (hangs, "more than 0.2s"), (lambda _trace: "three", "didn't return a list"),
    (lambda _trace: [{"text": "x"}], "didn't return a list")])
def test_a_rounds_function_that_fails_or_hangs_costs_the_outcome_nothing(live, monkeypatch, hook, problem):
    monkeypatch.setattr(rounds, "ROUNDS_SECONDS", 0.2)
    plain, chat = report_of(chat_with(None)), chat_with(hook)
    began = time.monotonic()
    failed = report_of(chat)
    assert time.monotonic() - began < 20
    assert without_time(failed.text) == without_time(plain.text) and untimed(failed.data) == untimed(plain.data)
    assert "told without the request's earlier answers" in transcript(chat) and problem in transcript(chat)


def test_a_project_whose_files_lack_the_function_is_told_as_before(live):
    """A home project of 0.60.0 names no `rounds`; one updated by halves names one that isn't there."""
    def chat(**params):
        made = chat_with(None)
        del made._hook
        made.deployment.config.nodes["chat"].params.update(params)
        return made
    without, by_halves = chat(), chat(rounds="functions/code.rounds")
    old, half = report_of(without), report_of(by_halves)
    assert "rounds" not in transcript(without) and "`rounds` function failed" in transcript(by_halves)
    assert old.text.endswith("Result:\nFixed the two points.") and without_time(half.text) == without_time(old.text)


# ---------- the coding flow's rounds ----------

REVISE = json.dumps({"verdict": "revise", "checked": "the diff",
                     "problems": [{"where": "pkg/more.py:2", "problem": "f0 must return 100", "fix": "return 100"}]})
TEST = "from pkg.more import f0\n\n\ndef test_f0():\n    assert f0() == {}\n"


def three_rounds(script, last=None):
    """A lead whose tests fail after its first round, and whose second one the review sends back."""
    def write(files, said):
        def step():
            _write_in_worktree(files)
            return said
        return step
    fixed = BIG.replace("return 0\n", "return 100\n", 1)
    return script(code=[write({"pkg/more.py": BIG, "tests/test_more.py": TEST.format(7)}, "Added twenty functions"),
                        write({"tests/test_more.py": TEST.format(0)}, "Fixed the test"),
                        last or write({"pkg/more.py": fixed, "tests/test_more.py": TEST.format(100)}, "Fixed f0")],
                  code_review=[REVISE, APPROVED], code_commit=["Add twenty functions"] * 2)


def nested(trace):
    """A run's trace as the chat has it: the coding flow is a step of the chat's own flow."""
    return [{"node": "code", "flow": "code", "output": "x", "steps": [
        {"step": "coding", "flow": "coding", "trace": trace}, {"step": "answer", "output": "x"}]}]


def test_a_stopped_request_has_its_rounds_and_so_has_the_run_that_resumes_it(gated, healthy, tmp_path):
    script, _ = gated
    stop = threading.Event()

    def stopped():
        stop.set()
        return "never heard"
    record = RunStore(tmp_path, "code").create("r1", "chat", "@task add twenty functions", "s")
    with pytest.raises(FlowError) as ended:
        three_rounds(script, stopped).run("@task add twenty functions", session_id="s", cancel=stop,
                                          checkpoint=record.checkpoint("coding"))
    before = coding("rounds")(nested(ended.value.trace))
    assert [one["answer"] for one in before][:2] == ["Added twenty functions", "Fixed the test"]
    assert before[1]["why"].startswith("the review asked for changes")
    result = script(code=["Fixed f0"] * 3, code_review=[APPROVED], code_commit=["Add twenty functions"] * 2).run(
        "@task add twenty functions", session_id="s", checkpoint=record.checkpoint("coding"))
    after = [one["answer"] for one in coding("rounds")(nested(result.trace))]
    assert after[:2] == ["Added twenty functions", "Fixed the test"] and after[-1] in result.output


def test_the_coding_flow_tells_every_round_and_a_queued_merge_comes_after_them(live, gated, healthy, monkeypatch, tmp_path):
    """The real flow and function behind a worker's chat: the rounds come with the request, the merge after it."""
    monkeypatch.setattr(merge_queue, "POLL", 0.02)
    script, _ = gated
    flow, store, results = three_rounds(script), RunStore(tmp_path, "code"), []

    def answer(text, event, on_event):
        with with_session_context(WORKER, 1, str(healthy)):
            result = flow.run(text, session_id="s", on_event=on_event,
                              checkpoint=store.create("r1", "chat", text, "s").checkpoint("coding"))
        event.trace = nested(result.trace)
        results.append(result)
        return result.output
    chat = worker_chat(answer)
    chat.deployment.config.nodes["chat"].params["rounds"] = "functions/code.rounds"

    async def _run():
        async with running(chat):
            send("@task add twenty functions")
            for _ in range(1200):
                if len(reports.pending(BOSS)) == 2:
                    return
                await asyncio.sleep(0.05)
    try:
        asyncio.run(_run())
    finally:
        merge_queue.close()
    found = {"rounds" in r.data: r for r in reports.pending(BOSS)}
    assert "Queued to merge" in found[True].text and [r["round"] for r in found[True].data["rounds"]] == [1, 2]
    assert "Added twenty functions" in found[True].text.split(EARLIER)[1]
    assert found[False].data["merge"]["merged"] is True and EARLIER not in found[False].text
    assert (_on_origin(healthy, "pkg/more.py") or "").startswith("def f0():\n    return 100\n")

    [result] = results
    first, second, third = coding("rounds")(nested(result.trace))
    assert first["answer"] == "Added twenty functions" and first["why"].startswith("the checks failed: 1 failed")
    assert second == {"answer": "Fixed the test", "why": "the review asked for changes (1 problem)"}
    assert third == {"answer": "Fixed f0", "why": ""}
    # The last one is in the answer the request ends with, so the outcome doesn't have it twice
    told, problem = rounds.ask_flow(lambda: coding("rounds"), nested(result.trace), 30)
    assert problem == ""
    assert [one.round for one in rounds.earlier(told, result.output)] == [1, 2]


def step(name, output="", **data):
    return {"step": name, "output": json.dumps(data) if data else output}


@pytest.mark.parametrize("steps, expected", [
    # Rounds before a commit and after a failed merge count here
    ([step("lead", "A"), step("merge", verdict="fix", command="merge", summary="Merge conflict in a.py\nmore"),
      step("lead", "B"), step("merge", verdict="merged")], [("A", "it couldn't be merged: Merge conflict in a.py"), ("B", "")]),
    ([step("lead", "A"), step("merge", verdict="fix", command="merge approval", summary="The person said: no")],
     [("A", "the person said: no")]),
    # The quick agent's answer is a round, but not when it only hands the request on
    ([step("quick", "Q"), step("check_quick", verdict="fix", summary="1 failed"), step("lead", "A")],
     [("Q", "the checks failed: 1 failed"), ("A", "")]),
    ([step("quick", "ESCALATE: too large"), step("lead", "A"), step("check", verdict="done")], [("A", "")]),
    # A round that ended without an answer has none to tell, and going on after the limit keeps the first reason
    ([step("lead", "A"), step("check", verdict="fix", summary="1 failed"), step("give_up", verdict="continue"),
      step("lead", "")], [("A", "the checks failed: 1 failed")]),
    ([step("ask", "It does x")], []),
])
def test_what_counts_as_a_round_of_the_coding_flow(steps, expected):
    found = coding("rounds")(nested([step("route", route="task"), *steps]))
    assert [(one["answer"], one["why"]) for one in found] == expected
    assert coding("rounds")([]) == []
