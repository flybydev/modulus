# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A session takes back a question it no longer needs: it's gone everywhere, and a late answer is refused."""

from __future__ import annotations

import asyncio
import importlib
import re
import threading
import time
from contextvars import copy_context

import pytest

from modulus.core import reports
from modulus.core.resources.human import BatchItem, NoOneToAsk, QuestionWithdrawn, ask_user, asking, asking_together
from modulus.core.resources.inbox import TaskInbox, with_inbox
from modulus.core.resources.runtime.terminal import textual_app
from modulus.core.session_bus import AttachConnection, with_session_context
from tests.test_reports import ask, coordinator, ids, the_question
from tests.test_reports import quick as quick
from tests.test_reports_to import BOSS, WORKER, chat_as, running
from tests.test_reports_to import live as live
from tests.test_reports_to import short_home as short_home
from tests.test_session_bus import _wait_for

WHY = "the list was in the docs"


@pytest.fixture(autouse=True)
def workspace(live, monkeypatch):
    project = live / "project"
    project.mkdir()
    monkeypatch.setenv("MODULUS_CWD", str(project))
    return project


def withdraw(question_id, reason=WHY):
    from code_tools.meta import withdraw_question

    return withdraw_question(question_id, reason)


def approve(command):
    from code_tools.shell import _approve

    return _approve(command)


def worker_that(*turns):
    """A worker whose requests do these, one each, and what each returned (or raised)."""
    left, got = list(turns), []

    def respond(text):
        try:
            got.append(left.pop(0)())
        except Exception as exc:
            got.append(exc)
        return "done"
    return chat_as(WORKER, BOSS, respond), got


async def automatic_turn(chat, got):
    before = len(got)
    chat.tasks.current.inbox.deliver("[automatic] wake-up: go on")
    assert await _wait_for(lambda: len(got) > before and not chat._textual_app._focused_task_busy())


def kept_ids(chat):
    return [q.id for q in chat.tasks.current.inbox.kept_questions()]


def published(chat):
    """What the chat tells those who follow it, from now on."""
    sent, publish = [], chat.publish_attach
    chat.publish_attach = lambda message: (sent.append(message), publish(message))
    return sent


def gone(sent):
    return [(m["id"], m.get("reason")) for m in sent if m.get("type") == "question_answered"]


def test_a_kept_question_withdrawn_is_gone_everywhere_and_a_late_answer_is_refused(live, monkeypatch):
    from code_tools.sessions import answer_session

    attach = importlib.import_module("modulus.cli.commands.attach")
    turns, printed = [], []
    monkeypatch.setattr(attach, "_print_json", lambda value, out=None: printed.append(value))
    worker, got = worker_that(lambda: approve("touch a.txt"), lambda: withdraw(kept_ids(worker)[0]),
                              lambda: approve("touch a.txt"))

    async def _run():
        async with running(coordinator(turns)), running(worker):
            task = worker.tasks.current
            await automatic_turn(worker, got)
            [first] = kept_ids(worker)
            assert f"({first})" in got[0]              # the agent knows what to withdraw
            worker.put_kept_questions(task)
            asked = the_question(worker)["id"]
            assert await _wait_for(lambda: turns and ids() == [asked])
            sent = published(worker)

            await automatic_turn(worker, got)
            assert got[1].startswith("Withdrawn: ") and "touch a.txt" in got[1]
            assert not task.questions and not kept_ids(worker)
            assert gone(sent) == [(asked, WHY)]
            assert await _wait_for(lambda: ids() == [])
            connection = AttachConnection(WORKER, interactive=False)
            connection.close()
            assert connection.snapshot["questions"] == [] and connection.snapshot["withdrawn"] == {asked: WHY}

            with with_session_context(BOSS, 1, str(live)):
                said = await asyncio.to_thread(copy_context().run, answer_session, "wwww", asked, "yes")
            assert "was withdrawn" in said and WHY in said and "Nothing was answered" in said
            assert await asyncio.to_thread(attach.answer_question, "wwww", asked, "yes") == 1
            [refused] = printed
            assert refused["accepted"] is False and "was withdrawn" in refused["error"] and WHY in refused["error"]

            # Needed after all: asked anew
            await automatic_turn(worker, got)
            assert "not done" in got[2] and kept_ids(worker) not in ([], [first])
    asyncio.run(_run())


def test_a_coordinator_still_holding_the_report_is_told_it_was_withdrawn(live, monkeypatch):
    """The report can be on disk a moment longer than the question is open."""
    from code_tools.sessions import answer_session

    worker, got = worker_that(lambda: approve("touch a.txt"))

    async def _run():
        async with running(worker):
            await automatic_turn(worker, got)
            worker.put_kept_questions(worker.tasks.current)
            assert await _wait_for(ids)
            [report] = reports.pending(BOSS)
            worker.tasks.current.inbox.withdraw_question(kept_ids(worker)[0], WHY)
            assert await _wait_for(lambda: ids() == [])
            monkeypatch.setattr(reports, "pending", lambda *a, **k: [report])
            with with_session_context(BOSS, 1, str(live)):
                said = answer_session("wwww", report.id, "yes")
            assert said.startswith("Not accepted") and WHY in said
    asyncio.run(_run())


def test_withdrawing_one_of_several_puts_the_others_again():
    worker, got = worker_that(lambda: [approve(c) for c in ("touch a.txt", "mkdir b.d", "make c")])

    async def _run():
        async with running(worker):
            task = worker.tasks.current
            await automatic_turn(worker, got)
            worker.put_kept_questions(task)
            batch = the_question(worker)
            assert len(batch["batch"]) == 3
            sent = published(worker)
            assert task.inbox.withdraw_question(kept_ids(worker)[1], WHY)
            [again] = task.questions
            assert gone(sent) == [(batch["id"], WHY)] and again["id"] != batch["id"]
            assert "touch a.txt" in again["question"] and "make c" in again["question"]
            assert "mkdir" not in again["question"]
            assert task.inbox.withdraw_question(kept_ids(worker)[0], WHY)
            [last] = task.questions
            assert "make c" in last["question"] and "batch" not in last
            assert worker._textual_app._resolve_pending_question("no")
            assert not kept_ids(worker) and not task.questions
    asyncio.run(_run())


def test_two_withdrawn_at_once_from_one_question_are_both_gone(monkeypatch):
    """While one is taken out of a question for several, the others are off the screen for a moment."""
    worker, got = worker_that(lambda: [approve(c) for c in ("touch a.txt", "mkdir b.d", "make c")])

    async def _run():
        async with running(worker):
            task, app = worker.tasks.current, worker._textual_app
            await automatic_turn(worker, got)
            worker.put_kept_questions(task)
            first, second, left = kept_ids(worker)
            put, others = app.request_user_answer, []

            def slowly(*args, **kwargs):
                if not others:
                    others.append(threading.Thread(target=task.inbox.withdraw_question, args=(second, WHY)))
                    others[0].start()
                    others[0].join(0.3)
                put(*args, **kwargs)
            monkeypatch.setattr(app, "request_user_answer", slowly)
            await asyncio.to_thread(task.inbox.withdraw_question, first, WHY)
            await asyncio.to_thread(others[0].join, 10)
            [last] = task.questions
            assert last["kept"] == left and "make c" in last["question"] and kept_ids(worker) == [left]
    asyncio.run(_run())


def live_question(qid, command="make", **more):
    """A question a request waits on, as the chat holds it."""
    return {"id": qid, "question": f"Run {command}?", "choices": ["yes", "no"], "answer": None, "from": {},
            "done": threading.Event(), "item": BatchItem(command, command), **more}


def test_a_task_still_waits_when_one_of_its_questions_is_withdrawn():
    worker, got = worker_that(lambda: None)

    async def _run():
        async with running(worker):
            task, app = worker.tasks.current, worker._textual_app
            task.status = "waiting"
            first, second = live_question("aaaa0001"), live_question("aaaa0002")
            worker._put_questions(task, [first, second])
            put, released = app.request_user_answer, []

            def noting(*args, **kwargs):
                released.append(first["done"].is_set())
                put(*args, **kwargs)
            app.request_user_answer = noting
            assert task.inbox.withdraw_question("aaaa0001", WHY)
            # Its request goes on once the other is on screen again: before that it would see nothing that waits
            assert released == [False] and first["done"].is_set() and task.held_by_question()
            task.questions.clear()
    asyncio.run(_run())


def test_quitting_while_one_of_several_is_withdrawn_releases_the_others():
    worker, got = worker_that(lambda: None)

    async def _run():
        async with running(worker):
            task, app = worker.tasks.current, worker._textual_app
            first, second = live_question("aaaa0001"), live_question("aaaa0002")
            worker._put_questions(task, [first, second])
            put, quitting = app.request_user_answer, threading.Thread(target=app._cancel_all_questions)

            def slowly(*args, **kwargs):
                quitting.start()
                quitting.join(0.3)
                put(*args, **kwargs)
            app.request_user_answer = slowly
            await asyncio.to_thread(task.inbox.withdraw_question, "aaaa0001", WHY)
            await asyncio.to_thread(quitting.join, 10)
            assert first["done"].is_set() and second["done"].is_set() and not task.questions
    asyncio.run(_run())


def test_a_question_withdrawn_while_several_are_put_one_by_one_is_gone():
    worker, got = worker_that(lambda: None)

    async def _run():
        async with running(worker):
            task, app = worker.tasks.current, worker._textual_app
            first, second = live_question("aaaa0001"), live_question("aaaa0002")
            worker._put_questions(task, [first, second])
            [batch] = task.questions
            put_each, results = batch["then"], []
            other = threading.Thread(target=lambda: results.append(task.inbox.withdraw_question("aaaa0001", WHY)))

            def slowly(answer):
                other.start()
                other.join(0.3)
                put_each(answer)
            batch["then"] = slowly
            assert await asyncio.to_thread(app._resolve_pending_question, "choose one by one", batch)
            await asyncio.to_thread(other.join, 10)
            assert results == [first["question"]] and first["done"].is_set()
            assert list(task.questions) == [second]
            task.questions.clear()
    asyncio.run(_run())


def test_a_question_that_comes_just_after_the_stop_releases_who_asks(monkeypatch):
    worker, got = worker_that(lambda: ask_user("Go on?"))

    async def _run():
        async with running(worker):
            task = worker.tasks.current

            def stopped_meanwhile(*args):
                worker.tasks.stop(task.id)
                return False
            monkeypatch.setattr(worker, "_gather", stopped_meanwhile)
            ask(worker)
            assert await _wait_for(lambda: len(got) == 1) and isinstance(got[0], NoOneToAsk)
            assert not task.questions
    asyncio.run(_run())


def test_releasing_a_stopped_request_leaves_the_kept_questions():
    worker, got = worker_that(lambda: approve("touch a.txt"))

    async def _run():
        async with running(worker):
            task = worker.tasks.current
            await automatic_turn(worker, got)
            worker.put_kept_questions(task)
            [kept] = task.questions
            asked, held = live_question("aaaa0001"), live_question("aaaa0002")
            worker._textual_app.request_user_answer(asked, task_id=task.id)
            task.gathering.append(held)
            task.status = "stopped"
            worker._release_if_stopped(task)
            assert list(task.questions) == [kept] and not task.gathering
            assert asked["cancelled"] and held["cancelled"] and asked["done"].is_set() and held["done"].is_set()
            # An answer that had found it before the stop isn't said to be accepted
            assert not worker._textual_app._resolve_pending_question("yes", asked)
    asyncio.run(_run())


class Key:
    """A key press; `meanwhile` happens while the chat is handling it."""

    key, is_printable = "1", True

    def __init__(self, meanwhile=lambda: None):
        self.meanwhile = meanwhile

    @property
    def character(self):
        meanwhile, self.meanwhile = self.meanwhile, lambda: None
        meanwhile()
        return "1"


@pytest.mark.parametrize("pause, during", [(3600.0, False), (0.0, True)])
def test_a_key_meant_for_a_withdrawn_question_doesnt_answer_the_next_one(monkeypatch, pause, during):
    """Withdrawn just before the key, or while it's handled."""
    monkeypatch.setattr(textual_app, "KEPT_QUESTION_PAUSE", pause)
    said = []

    def one(question):
        try:
            said.append(ask_user(question, ["yes", "no"]))
        except QuestionWithdrawn:
            pass

    def request():
        first, second = (threading.Thread(target=copy_context().run, args=(one, question))
                         for question in ("Keep the old name?", "Delete the old files?"))
        first.start()
        # Only the first is waited for: once both are there one is withdrawn, and a wait for two could miss that moment
        while not worker.tasks.current.questions:
            time.sleep(0.01)
        second.start()
        for thread in (first, second):
            thread.join(10)
        return "over"
    worker, got = worker_that(request)

    async def _run():
        async with running(worker):
            task, app = worker.tasks.current, worker._textual_app
            ask(worker)
            assert await _wait_for(lambda: len(task.questions) == 2)
            first = task.questions[0]["id"]

            def withdrawn():
                assert task.inbox.withdraw_question(first, WHY)
            if not during:
                withdrawn()
            app._handle_question_key(Key(withdrawn if during else lambda: None))
            [left] = task.questions
            assert left["question"] == "Delete the old files?" and not left["answered"] and said == []
            assert app._resolve_pending_question("no")
            assert await _wait_for(lambda: got == ["over"]) and said == ["no"]
    asyncio.run(_run())


def test_starting_over_puts_the_approval_that_waited_behind_a_kept_question():
    worker, got = worker_that(lambda: approve("touch a.txt"))

    async def _run():
        async with running(worker):
            task = worker.tasks.current
            await automatic_turn(worker, got)
            worker.put_kept_questions(task)
            held = {"id": "held0001", "question": "Run it?", "choices": ["yes", "no"], "answer": None,
                    "done": threading.Event(), "from": {}, "item": None}
            task.gathering.append(held)
            worker.drop_kept_questions(task)
            assert list(task.questions) == [held] and not task.gathering
            assert worker._textual_app._resolve_pending_question("no") and held["done"].is_set()
    asyncio.run(_run())


def test_only_an_open_question_of_the_own_task_can_be_withdrawn():
    worker, got = worker_that(lambda: approve("touch a.txt"), lambda: withdraw("nope1234"))

    async def _run():
        async with running(worker):
            await automatic_turn(worker, got)
            [mine] = kept_ids(worker)
            await automatic_turn(worker, got)
            assert isinstance(got[1], ValueError) and "'nope1234'" in str(got[1])
            assert mine in str(got[1]) and "touch a.txt" in str(got[1])      # what it could have meant
            other = worker._ensure_task_inbox(worker.tasks.new("another task"))
            with with_inbox(other), pytest.raises(ValueError, match="None is open here"):
                withdraw(mine)
            with with_inbox(worker.tasks.current.inbox), pytest.raises(ValueError, match="say why"):
                withdraw(mine, " ")
            assert kept_ids(worker) == [mine]
    asyncio.run(_run())
    with with_inbox(None), pytest.raises(ValueError, match="terminal chat"):
        withdraw("nope1234")


def test_a_question_a_helper_is_asking_is_withdrawn_and_nobody_said_no():
    """The person is looking at it: one tool call waits for the answer, and another of the same request withdraws it."""
    said, waiting = [], threading.Event()

    def request():
        helper = threading.Thread(target=copy_context().run, args=(lambda: said.append(approve("touch a.txt")),))
        helper.start()
        assert waiting.wait(10)
        result = withdraw(the_question(worker)["id"])
        helper.join(10)
        return result
    worker, got = worker_that(request)

    async def _run():
        async with running(worker):
            sent = published(worker)
            ask(worker)
            assert await _wait_for(lambda: worker.tasks.current.questions and ids())
            asked = the_question(worker)["id"]
            waiting.set()
            assert await _wait_for(lambda: got and not worker._textual_app._focused_task_busy())
            assert got[0].startswith("Withdrawn: ") and gone(sent) == [(asked, WHY)]
            assert WHY in said[0] and "asked anew" in said[0] and "declined" not in said[0]
            assert not worker.tasks.current.questions and await _wait_for(lambda: ids() == [])
            assert worker.tasks.current.status == "done"
    asyncio.run(_run())


def test_an_approval_held_back_to_be_put_with_others_can_be_withdrawn():
    said = []

    def request():
        def one(command):
            said.append(approve(command))
        with asking_together():
            threads = [threading.Thread(target=copy_context().run, args=(one, c)) for c in ("touch a.txt", "mkdir b")]
        ask_first = threading.Thread(target=copy_context().run, args=(lambda: said.append(ask_user("Which one?")),))
        ask_first.start()
        while not worker.tasks.current.questions:
            pass
        for thread in threads:
            thread.start()
        for thread in (ask_first, *threads):
            thread.join(10)
        return "over"
    worker, got = worker_that(request)

    async def _run():
        async with running(worker):
            task = worker.tasks.current
            ask(worker)
            assert await _wait_for(lambda: len(task.gathering) == 2)
            held = next(one for one in task.gathering if "touch" in one["question"])
            assert (held["id"], held["question"]) in task.inbox.open_questions()
            assert task.inbox.withdraw_question(held["id"], WHY)
            assert await _wait_for(lambda: len(said) == 1) and WHY in said[0]
            assert worker._textual_app._resolve_pending_question("that one")
            assert await _wait_for(lambda: task.questions and "mkdir b" in the_question(worker)["question"])
            assert worker._textual_app._resolve_pending_question("yes")
            assert await _wait_for(lambda: got == ["over"])
            assert set(said[1:]) == {"that one", None}
    asyncio.run(_run())


def test_an_answer_that_crosses_the_withdrawal_says_it_wasnt_used():
    worker, got = worker_that(lambda: approve("touch a.txt"))

    async def _run():
        async with running(worker):
            task = worker.tasks.current
            await automatic_turn(worker, got)
            [kept] = task.inbox.kept_questions()
            task.inbox.withdraw_question(kept.id, WHY)
            worker._kept_answered(task, kept, "yes")
            assert "your answer wasn't used" in "\n".join(str(item) for item in task.transcript)
            assert not task.queued and len(got) == 1
    asyncio.run(_run())


def test_asking_the_same_live_takes_the_kept_question_off_the_screen():
    worker, got = worker_that(lambda: approve("touch a.txt"))

    async def _run():
        async with running(worker):
            task = worker.tasks.current
            await automatic_turn(worker, got)
            worker.put_kept_questions(task)
            assert task.questions
            with with_inbox(task.inbox), asking(lambda question, choices: "yes"):
                assert approve("touch a.txt") is None
            assert not task.questions and not kept_ids(worker)
    asyncio.run(_run())


def test_a_withdrawn_question_about_a_folder_without_git_is_asked_again(workspace):
    from code_tools.files import write_file
    from code_tools.state import _edits_allowed

    _edits_allowed.clear()
    asked = []

    def person(question, choices):
        asked.append(question)
        if len(asked) == 1:
            raise QuestionWithdrawn(WHY)
        return "yes"
    try:
        with with_inbox(TaskInbox(lambda text: None)), asking(person):
            with pytest.raises(ValueError, match=re.escape(WHY)):
                write_file("a.txt", "x")
            write_file("a.txt", "x")
        assert len(asked) == 2 and (workspace / "a.txt").read_text() == "x"
    finally:
        _edits_allowed.clear()


def answer_from_elsewhere(question_id, answer="yes"):
    """As `modulus answer` does, over the session's socket: its exit code."""
    return importlib.import_module("modulus.cli.commands.attach").answer_question("wwww", question_id, answer)


@pytest.mark.parametrize("waits", [False, True], ids=["arrives after", "waits already"])
@pytest.mark.parametrize("how", ["withdrawn", "answered elsewhere"])
def test_a_key_doesnt_answer_a_question_that_takes_the_place_of_one_that_just_went(monkeypatch, how, waits):
    monkeypatch.setattr(textual_app, "KEPT_QUESTION_PAUSE", 3600.0)
    worker, got = worker_that(lambda: None)

    async def _run():
        async with running(worker):
            task, app = worker.tasks.current, worker._textual_app
            first, second = live_question("aaaa0001"), live_question("aaaa0002")
            app.request_user_answer(first, task_id=task.id)
            if waits:
                app.request_user_answer(second, task_id=task.id)
            if how == "withdrawn":
                assert task.inbox.withdraw_question("aaaa0001", WHY)
            else:
                assert await asyncio.to_thread(answer_from_elsewhere, "aaaa0001") == 0
            went = time.monotonic()
            if not waits:
                app.request_user_answer(second, task_id=task.id)
            app._sync_question()
            since = second.get("put_at")
            app._handle_question_key(Key())
            assert second["answer"] is None and list(task.questions) == [second]
            assert since is not None and since <= went      # the pause counts from when the first went
            # Only keys are held up
            assert await asyncio.to_thread(answer_from_elsewhere, "aaaa0002", "no") == 0
            assert second["answer"] == "no" and not task.questions
    asyncio.run(_run())


@pytest.mark.parametrize("before", ["nothing", "answered with a key", "went long ago"])
def test_a_key_answers_a_question_at_once_when_none_just_went(monkeypatch, before):
    # As on a machine that has just started, where the clock is still near 0
    clock, started = time.monotonic, time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: clock() - started)
    monkeypatch.setattr(textual_app, "KEPT_QUESTION_PAUSE", 0.0 if before == "went long ago" else 3600.0)
    worker, got = worker_that(lambda: None)

    async def _run():
        async with running(worker):
            task, app = worker.tasks.current, worker._textual_app
            first, second = live_question("aaaa0001"), live_question("aaaa0002")
            if before != "nothing":
                app.request_user_answer(first, task_id=task.id)
            if before == "answered with a key":
                app._handle_question_key(Key())
                assert first["answer"] == "yes"
            elif before == "went long ago":
                assert task.inbox.withdraw_question("aaaa0001", WHY)
            app.request_user_answer(second, task_id=task.id)
            app._handle_question_key(Key())
            assert second["answer"] == "yes" and not task.questions
    asyncio.run(_run())
