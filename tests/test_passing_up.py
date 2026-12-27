# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tests for questions that go up one level at a time, with a worker (WORKER) that reports to a manager (MANAGER), which
reports to a director (BOSS), which may report to an owner's session (TOP).
"""

from __future__ import annotations

import asyncio
import importlib
import json
import time

import pytest

from modulus.core import protocol, reports
from modulus.core.resources import notify
from modulus.core.resources.human import only_the_person
from modulus.core.resources.runtime.terminal import outcomes, reporting
from modulus.core.session_bus import SESSION_ENV, with_session_context
from tests.test_reports import answer_here, ask, asker, the_question
from tests.test_reports_to import BOSS, WORKER, chat_as, running
from tests.test_reports_to import live as live
from tests.test_session_bus import _wait_for
from tests.test_session_bus import short_home as short_home

MANAGER, TOP = "mmmm77778888", "tttt99990000"
QUESTION = "Which licence?"


def soon(check):
    return _wait_for(check, tries=200)


@pytest.fixture(autouse=True)
def quick(live, monkeypatch):
    monkeypatch.setattr(reporting, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(reporting, "SETTLE_SECONDS", 0.1)
    monkeypatch.setattr(reporting, "LOOK_AFTER_SECONDS", 0.05)
    monkeypatch.setattr(reporting, "GONE_SECONDS", 0.2)
    # Only questions are looked at here
    monkeypatch.setattr(outcomes, "push_outcome", lambda *args, **kwargs: None)


@pytest.fixture
def told(monkeypatch):
    """What the person was notified of."""
    sent = []
    monkeypatch.setattr(notify, "deliver_notification", lambda title, sub, text, urgency, reports=None: sent.append(text))
    return sent


def level(session, up, turns, said=None, **how):
    """A session that notes its turns, and answers each question as `how` says (answer_session's arguments)."""
    from code_tools.sessions import answer_session

    def respond(text):
        turns.append(text)
        for report in reports.pending(session):
            if how and report.standing and not report.left:
                result = answer_session(report.worker, report.id, **how)
                if said is not None:
                    said.append(result)
        return "ok"
    return chat_as(session, up, respond)


def ids(session):
    return [r.id for r in reports.pending(session) if r.kind == protocol.QUESTION]


def everywhere():
    """The mailboxes a question is in."""
    return sorted(s for s in (MANAGER, BOSS, TOP) if ids(s))


async def looks(chat, count=5):
    """`chat` has looked after its questions `count` more times."""
    seen = []
    before = chat.reporting._look_after
    chat.reporting._look_after = lambda: (before(), seen.append(1))
    assert await soon(lambda: len(seen) >= count)
    chat.reporting._look_after = before


def test_a_question_goes_up_one_level_and_its_answer_comes_back_once(live, told):
    from code_tools.sessions import answer_session, list_sessions

    answers, middle, top, said = [], [], [], []
    worker = chat_as(WORKER, MANAGER, asker(answers, QUESTION))
    manager = level(MANAGER, BOSS, middle, said, pass_up=True)

    async def _run():
        async with running(level(BOSS, None, top)), running(manager), running(worker):
            ask(worker)
            assert await soon(lambda: top)
            [question] = ids(BOSS)
            assert said == [f"Passed question {question} up to session {BOSS[:8]}, which this one reports to. Its answer goes "
                            f"straight to session {WORKER[:8]}, and you read it with the next message that wakes you."]
            [report] = reports.pending(BOSS)
            assert report.worker == WORKER and report.data["chain"] == [WORKER, MANAGER]
            assert f"Session {WORKER} asked this first.\nSession {MANAGER} passed it up.\n--- Question {question}" in top[0]
            assert "use pass_up=true: what only the person can allow goes to them" in middle[0]
            with with_session_context(MANAGER, 1, str(live)):
                assert f"{QUESTION} (passed up to {BOSS[:8]})" in list_sessions()
            with with_session_context(BOSS, 1, str(live)):
                assert "Answered" in answer_session("wwww", question, "MIT")
                assert "Nothing was answered" in answer_session("wwww", question, "GPL")
            assert await soon(lambda: answers and everywhere() == [])
            # The manager isn't woken for the answer, and reads it with what wakes it next
            [note] = reports.pending(MANAGER)
            assert note.kind == protocol.ANSWER and note.data == {"question": question, "by": BOSS, "answer": "MIT"}
            assert not reports.job_open(MANAGER) or reports.workers_by_task(MANAGER)
            assert len(middle) == 1
            reports.post(reports.Report("news", protocol.OUTCOME, MANAGER, WORKER, "Merged"))
            assert await soon(lambda: len(middle) == 2 and reports.pending(MANAGER) == [])
            assert "Merged" in middle[1] and f"Session {BOSS} answered the question" in middle[1] and "MIT" in middle[1]
    asyncio.run(_run())
    assert answers == ["MIT"] and len(top) == 1 and told == []


def test_with_four_levels_each_passes_it_on_and_hears_the_answer(live, told):
    answers, lowest, middle, top = [], [], [], []
    worker = chat_as(WORKER, MANAGER, asker(answers, QUESTION))

    async def _run():
        async with (running(level(TOP, None, top, answer="MIT")), running(level(BOSS, TOP, middle, pass_up=True)),
                    running(level(MANAGER, BOSS, lowest, pass_up=True)), running(worker)):
            ask(worker)
            assert await soon(lambda: answers and everywhere() == [])
            for session in (MANAGER, BOSS):
                assert [r.data["answer"] for r in reports.pending(session)] == ["MIT"]
    asyncio.run(_run())
    assert (f"Session {WORKER} asked this first.\nSession {MANAGER} passed it up.\nSession {BOSS} passed it up.\n"
            "--- Question ") in top[0]
    assert answers == ["MIT"] and (len(lowest), len(middle), len(top)) == (1, 1, 1) and told == []


def test_only_the_top_passes_a_question_to_the_person_and_their_answer_clears_every_level(live, told):
    answers, top = [], []
    worker = chat_as(WORKER, MANAGER, asker(answers, QUESTION))

    async def _run():
        async with (running(level(BOSS, None, top, pass_up=True)), running(level(MANAGER, BOSS, [], pass_up=True)),
                    running(worker)):
            ask(worker)
            assert await soon(lambda: told)
            assert everywhere() == [BOSS, MANAGER] and reports.pending(BOSS)[0].left
            await looks(worker)
            answer_here(worker, "MIT")
            assert await soon(lambda: answers and everywhere() == [])
    asyncio.run(_run())
    assert len(told) == 1 and QUESTION in told[0] and len(top) == 1


def test_a_question_answered_in_the_workers_pane_leaves_every_level_before_it_is_read(live, told):
    answers, top = [], []
    worker = chat_as(WORKER, MANAGER, asker(answers, QUESTION))

    async def _run():
        async with running(level(MANAGER, BOSS, [], pass_up=True)), running(worker):
            ask(worker)
            assert await soon(lambda: ids(BOSS) and len(everywhere()) == 2)
            answer_here(worker, "MIT")
            assert await soon(lambda: everywhere() == [])
            async with running(level(BOSS, None, top)):
                await looks(worker)
    asyncio.run(_run())
    assert top == [] and answers == ["MIT"]


@pytest.mark.parametrize("where", ["pane", "modulus answer"])
def test_the_levels_that_passed_a_question_up_hear_what_the_person_answered(live, told, monkeypatch, where):
    from modulus.cli.commands.attach import answer_question

    monkeypatch.delenv(SESSION_ENV, raising=False)      # set when an agent runs the tests

    answers, lowest, middle = [], [], []
    worker = chat_as(WORKER, MANAGER, asker(answers, QUESTION))

    async def _run():
        async with (running(level(TOP, None, [], pass_up=True)), running(level(BOSS, TOP, middle, pass_up=True)),
                    running(level(MANAGER, BOSS, lowest, pass_up=True)), running(worker)):
            ask(worker)
            assert await soon(lambda: told)
            if where == "pane":
                answer_here(worker, "MIT")
            else:
                assert await asyncio.to_thread(answer_question, WORKER, the_question(worker)["id"], "MIT") == 0
            assert await soon(lambda: answers and everywhere() == [])
            for session, chain in ((MANAGER, None), (BOSS, [WORKER, MANAGER])):
                [note] = reports.pending(session)
                assert (note.kind, note.data["by"], note.data["answer"]) == (protocol.ANSWER, "", "MIT")
                assert note.data.get("chain") == chain and "The person" in note.text
            # The top left it to the person, so nothing went on from there
            assert reports.pending(TOP) == []
    asyncio.run(_run())
    assert answers == ["MIT"] and (len(lowest), len(middle)) == (1, 1)


def test_a_question_that_is_taken_back_tells_no_level_of_an_answer(live, told):
    answers = []
    worker = chat_as(WORKER, MANAGER, asker(answers, QUESTION))

    async def _run():
        async with running(level(BOSS, None, [])), running(level(MANAGER, BOSS, [], pass_up=True)):
            async with running(worker):
                ask(worker)
                assert await soon(lambda: ids(BOSS) and len(everywhere()) == 2)
            assert everywhere() == []
            assert [r for s in (MANAGER, BOSS) for r in reports.pending(s) if r.kind == protocol.ANSWER] == []
    asyncio.run(_run())


def test_what_only_the_person_allows_skips_the_levels_and_none_of_them_can_allow_it(live, told, monkeypatch):
    from code_tools.sessions import answer_session

    answers, top, printed = [], [], []
    attach = importlib.import_module("modulus.cli.commands.attach")
    monkeypatch.setattr(attach, "_print_json", printed.append)

    def respond(text):
        with only_the_person():
            return asker(answers, "Delete the disk?", choices=["yes", "no"])(text)
    worker = chat_as(WORKER, MANAGER, respond)

    async def _run():
        async with running(level(BOSS, None, top)), running(level(MANAGER, BOSS, [], pass_up=True)), running(worker):
            ask(worker)
            assert await soon(lambda: told)
            question = the_question(worker)["id"]
            assert everywhere() == [MANAGER]
            for session in (MANAGER, BOSS):
                with with_session_context(session, 1, str(live)):
                    assert answer_session("wwww", question, "yes").startswith("Error")
                monkeypatch.setenv(SESSION_ENV, session)
                assert attach.answer_question(WORKER, question, "yes") == 1
                assert "only the person can say yes" in printed[-1]["error"]
            assert answers == [] and worker.tasks.current.questions
            monkeypatch.delenv(SESSION_ENV)
            assert attach.answer_question(WORKER, question, "yes") == 0
            assert await soon(lambda: answers == ["yes"] and everywhere() == [])
    asyncio.run(_run())
    assert top == [] and len(told) == 1


def test_passing_up_a_question_never_lets_a_level_allow_more(live):
    """A copy that got up there all the same (a manager on 0.59, a file someone wrote) is held to the same rule."""
    from code_tools.sessions import answer_session

    def respond(text):
        with only_the_person():
            return asker([], "Delete the disk?", choices=["yes", "no"])(text)
    worker = chat_as(WORKER, MANAGER, respond)

    async def _run():
        async with running(worker):
            ask(worker)
            assert await soon(lambda: ids(MANAGER))
            question = ids(MANAGER)[0]
            assert reports.pass_up(MANAGER, question, BOSS)
            with with_session_context(BOSS, 1, str(live)):
                assert "only the person can say yes" in answer_session("wwww", question, "yes")
                assert "Answered" in answer_session("wwww", question, "no")
    asyncio.run(_run())


@pytest.mark.parametrize("how", ["closed", "crashed"])
def test_a_question_goes_on_from_a_manager_that_is_gone_and_isnt_asked_twice(live, told, how):
    answers, middle, top = [], [], []
    worker = chat_as(WORKER, MANAGER, asker(answers, QUESTION))

    async def _run():
        async with running(level(BOSS, None, top)), running(worker):
            async with running(level(MANAGER, BOSS, middle)):
                ask(worker)
                assert await soon(lambda: middle)
            if how == "crashed":
                from tests.test_jobs import crash
                crash(MANAGER, BOSS, state="idle")
            assert await soon(lambda: top)
            assert f"Session {MANAGER}, which it went to, isn't running any more, so it comes to you." in top[0]
            # Back, it has it on its list, and isn't asked again
            async with running(level(MANAGER, None, middle)):
                await looks(worker)
                assert ids(MANAGER)
                answer_here(worker, "MIT")
                assert await soon(lambda: answers and everywhere() == [])
    asyncio.run(_run())
    assert len(middle) == 1 and len(top) == 1 and told == []


def test_a_question_waits_for_a_manager_that_restarts(live, told):
    answers, middle, top = [], [], []
    worker, manager = chat_as(WORKER, MANAGER, asker(answers, QUESTION)), level(MANAGER, BOSS, middle)

    async def _run():
        async with running(level(BOSS, None, top)), running(worker):
            async with running(manager):
                ask(worker)
                assert await soon(lambda: middle)
                manager.restart_argv = ["modulus", "--resume", MANAGER]
            await looks(worker, 10)
            # Well over the time a closed one gets
            assert time.monotonic() - worker.reporting._away[MANAGER] > reporting.GONE_SECONDS
            assert everywhere() == [MANAGER]
            async with running(level(MANAGER, None, middle, answer="MIT")):
                assert await soon(lambda: answers == ["MIT"] and everywhere() == [])
    asyncio.run(_run())
    assert len(middle) == 2 and top == [] and told == []


def test_a_question_goes_on_from_a_director_that_is_gone_too(live, told):
    answers, top = [], []
    worker = chat_as(WORKER, MANAGER, asker(answers, QUESTION))

    async def _run():
        async with running(level(TOP, None, top, answer="MIT")), running(worker):
            async with running(level(BOSS, TOP, [])):
                pass
            async with running(level(MANAGER, BOSS, [], pass_up=True)):
                ask(worker)
                assert await soon(lambda: answers and everywhere() == [])
    asyncio.run(_run())
    assert f"Session {MANAGER} passed it up.\nSession {BOSS}, which it went to, isn't running" in top[0]


def test_the_person_is_told_once_when_no_session_is_left(live, told, monkeypatch):
    monkeypatch.setattr(reports, "STARTING_SECONDS", 0.2)
    answers, middle = [], []
    worker = chat_as(WORKER, MANAGER, asker(answers, QUESTION))

    async def _run():
        async with running(worker):
            ask(worker)
            assert await soon(lambda: told)
            await looks(worker)
            # It's still there for the manager, should that come back first
            async with running(level(MANAGER, None, middle, answer="MIT")):
                assert await soon(lambda: answers == ["MIT"])
    asyncio.run(_run())
    assert len(told) == 1 and f"{MANAGER[:8]}, which has its question, isn't running" in told[0]


# ---------- sessions of the last release ----------

def as_the_last_release_wrote(session, question):
    """A question in a mailbox without what 0.59 doesn't write."""
    file = reports.folder() / session / f"{question}.json"
    found = json.loads(file.read_text())
    for field in ("protocol", "capabilities"):
        del found[field]
    found["data"].pop("person_only", None)
    file.write_text(json.dumps(found))


@pytest.mark.parametrize("only_person", [False, True])
def test_a_question_of_an_old_worker_goes_to_the_person_who_is_told(live, told, only_person):
    from code_tools.sessions import answer_session

    answers, top = [], []

    def respond(text):
        if not only_person:
            return asker(answers, QUESTION)(text)
        with only_the_person():
            return asker(answers, QUESTION)(text)
    worker = chat_as(WORKER, MANAGER, respond)

    async def _run():
        async with running(level(TOP, None, top)), running(worker):
            worker.reporting._look_after = lambda: None         # it has no such thing
            async with running(level(BOSS, TOP, top)), running(level(MANAGER, BOSS, [])):
                ask(worker)
                assert await soon(lambda: ids(MANAGER))
                as_the_last_release_wrote(MANAGER, ids(MANAGER)[0])
                with with_session_context(MANAGER, 1, str(live)), notify.with_notifier(notify.Notifier()):
                    said = answer_session("wwww", ids(MANAGER)[0], pass_up=True)
                # The worker wouldn't take it further if the next one closed, or out of its mailbox once it's answered
                assert everywhere() == [MANAGER] and "to the person" in said
                assert len(told) == 1 and QUESTION in told[0]
                reports.close(MANAGER, the_question(worker)["id"])
                assert everywhere() == []
                answer_here(worker, "MIT")
                assert await soon(lambda: answers == ["MIT"])
    asyncio.run(_run())
    assert top == []


@pytest.mark.parametrize("old", [MANAGER, BOSS])
def test_an_old_session_in_between_passes_a_question_to_the_person_and_it_stays_there(live, told, old):
    answers, top = [], []
    worker = chat_as(WORKER, MANAGER, asker(answers, QUESTION))

    async def _run():
        async with running(level(TOP, None, top)), running(worker):
            ask(worker)
            assert await soon(lambda: ids(MANAGER))
            question = ids(MANAGER)[0]
            if old == BOSS:
                reports.pass_up(MANAGER, question, BOSS)
            assert reports.leave(old, question)       # all that 0.59 does, besides telling the person
            await looks(worker)
            assert ids(TOP) == [] and reports.pending(old)[0].left
            answer_here(worker, "MIT")
            assert await soon(lambda: answers and everywhere() == [])
    asyncio.run(_run())
    assert top == [] and told == []
