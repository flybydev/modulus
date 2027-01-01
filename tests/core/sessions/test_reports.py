# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for what a worker session tells its coordinator: its questions, delivered until they're settled."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from code_tools.coordination import rex
from code_tools.coordination.sessions import answer_session
from code_tools.shell.approval import _approve, command_action
from code_tools.shell.named_files import SCRIPT_CHARS, scripts_outside

from modulus.core.resources.human import BatchItem, ask_user, asking_as
from modulus.core.sessions import reports
from modulus.core.sessions.bus import with_session_context
from modulus.core.sessions.reports import Report
from modulus.terminal.sessions import reporting
from tests.support.questions import answer_here, ask, asker, coordinator, pending_ids, quiet, the_question
from tests.support.sessions import BOSS, OTHER, WORKER, chat_as, running
from tests.support.waiting import wait_for

pytestmark = pytest.mark.usefixtures("quick_questions")


# ---------- what the coordinator is told ----------

def test_an_approval_reaches_the_coordinator_once_and_whole(live, monkeypatch):
    project, folder = live / "project", live / ".modulus" / "session-files" / WORKER
    project.mkdir()
    folder.mkdir(parents=True)
    monkeypatch.setenv("MODULUS_CWD", str(project))
    script = folder / "tidy.sh"
    script.write_text("#!/bin/sh\necho the text of the script\n")
    command = f"rm -r old-build && sh {script} " + " ".join(f"argument-{i}" for i in range(100)) + " the-end"
    assert len(command) > 1200
    turns, got = [], []

    def respond(text):
        with asking_as("coder", "implementer"):
            got.append(_approve(command))
        return "done"
    worker = chat_as(WORKER, BOSS, respond)

    async def _run():
        async with running(coordinator(turns)), running(worker):
            worker.tasks.current.title = "Tidy the build"
            ask(worker)
            assert await wait_for(lambda: turns)
            question = the_question(worker)
            await quiet(turns, 1)
            answer_here(worker, "yes")
            assert await wait_for(lambda: got == [None])
        text, unattended = turns[0]
        assert unattended and text.startswith("[automatic] 1 question from sessions")
        assert command in text and "the text of the script" in text and str(script) in text
        assert "DESTRUCTIVE: " + question["from"]["danger"] in text
        assert question["id"] in text and WORKER in text and "Kind: approval" in text
        assert 'task #1 "Tidy the build", agent coder (implementer)' in text
        approval = question["from"]["approval"]
        assert f"Where: {approval['where']}" in text and f"Needs: {', '.join(approval['needs'])}" in text
        assert "1. yes" in text and "answer_session" in text and "modulus answer" not in text

    asyncio.run(_run())


def test_a_question_reaches_the_coordinator_whole(live):
    turns, answers = [], []
    question = "Which plan?\n\n" + "\n".join(f"{i}. a step of the plan" for i in range(200)) + "\nthe last line"
    worker = chat_as(WORKER, BOSS, asker(answers, question, choices=["plan A", "plan B"]))

    async def _run():
        async with running(coordinator(turns)), running(worker):
            ask(worker)
            assert await wait_for(lambda: turns)
            answer_here(worker, "plan B")
            assert await wait_for(lambda: answers == ["plan B"])
        assert question in turns[0][0] and "Kind: question" in turns[0][0] and "2. plan B" in turns[0][0]
        assert "DESTRUCTIVE" not in turns[0][0]

    asyncio.run(_run())


def test_a_batch_reaches_the_coordinator_with_each_item_whole(live):
    turns, answers = [], []
    long = "x" * 700

    def respond(text):
        from contextvars import copy_context

        from modulus.core.resources.human import asking_together

        def one(name, danger):
            answers.append(ask_user(f"Run {name}?\n\n  $ {name} {long} end-{name}", ["yes", "no"], danger=danger,
                                    details={"command": f"{name} {long} end-{name}", "where": f"in-{name}"},
                                    batch=BatchItem(f"$ {name}")))
        with asking_together():
            threads = [threading.Thread(target=copy_context().run, args=(one, name, danger))
                       for name, danger in (("first", None), ("second", "it deletes the logs"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        return "done"
    worker = chat_as(WORKER, BOSS, respond)

    async def _run():
        async with running(coordinator(turns)), running(worker):
            ask(worker)
            assert await wait_for(lambda: turns)
            assert len(the_question(worker)["batch"]) == 2
            answer_here(worker, "yes to all")
            assert await wait_for(lambda: answers == ["yes", "yes"])
        text = turns[0][0]
        assert "Item 1 of 2" in text and "Item 2 of 2" in text and "yes to all" in text
        assert f"{long} end-first" in text and f"{long} end-second" in text
        assert "DESTRUCTIVE: it deletes the logs" in text and "Where: in-second" in text
        await quiet(turns, 1, 0.1)

    asyncio.run(_run())


@pytest.mark.parametrize("command, shown", [
    ("sh {out}/a.sh", ["a.sh"]),
    ("cd {out} && ./a.sh --fast", ["a.sh"]),
    ("FOO=1 timeout 60 python3 -u {out}/b.py x", ["b.py"]),
    ("bash -c 'sh {out}/a.sh; python {out}/b.py'", ["a.sh", "b.py"]),
    ("sh inside.sh", []),
    ("cat {out}/a.sh", []),
    ("python -m pytest {out}/b.py", []),
    ("sh {out}/missing.sh", []),
    ("{out}/binary", []),
])
def test_the_scripts_a_command_runs_from_outside_are_found(live, monkeypatch, command, shown):
    project, out = live / "project", live / "out"
    for folder in (project, out):
        folder.mkdir()
    (project / "inside.sh").write_text("echo in the diff")
    (out / "a.sh").write_text("echo a")
    (out / "b.py").write_text("print('b')")
    (out / "binary").write_bytes(b"\x7fELF\0\0")
    monkeypatch.setenv("MODULUS_CWD", str(project))
    found = scripts_outside(command.format(out=out))
    assert [script["path"].rsplit("/", 1)[-1] for script in found] == shown
    assert all(script["text"] and script["cut"] == 0 for script in found)


def test_a_long_script_says_how_much_is_cut_and_one_with_secrets_isnt_shown(live, monkeypatch):
    project = live / "project"
    project.mkdir()
    monkeypatch.setenv("MODULUS_CWD", str(project))
    (live / "long.sh").write_text("#" * SCRIPT_CHARS + "tail")
    (live / ".ssh").mkdir()
    (live / ".ssh" / "run.sh").write_text("the key")
    long, secret = scripts_outside(f"sh {live}/long.sh; sh {live}/.ssh/run.sh")
    assert long["cut"] == 4 and len(long["text"]) == SCRIPT_CHARS
    assert "text" not in secret and "secrets" in secret["note"]
    info = {"id": "q1", "question": "Run?", "kind": "approval", "approval": {"scripts": [long, secret]}}
    text = reporting.question_text(WORKER, {}, info)
    assert "the last 4 characters are cut" in text and long["path"] in text and secret["note"] in text


# ---------- delivered until it's settled ----------

def test_a_question_answered_in_the_workers_pane_wakes_no_one(live):
    turns, answers, busy = [], [], threading.Event()

    def act(text):
        if text == "work":
            busy.wait(10)
    worker, boss = chat_as(WORKER, BOSS, asker(answers, "Go on?")), coordinator(turns, act)

    async def _run():
        async with running(boss), running(worker):
            ask(boss, "work")
            assert await wait_for(lambda: turns)
            ask(worker)
            # The wake-up waits behind the coordinator's own request
            assert await wait_for(lambda: boss.tasks.current.queued)
            assert boss._drain_task_interjections(boss.tasks.current) == []
            answer_here(worker, "yes")
            assert await wait_for(lambda: answers and pending_ids() == [])
            busy.set()
            await quiet(turns, 1)
            assert not boss.tasks.current.queued

    asyncio.run(_run())


def test_stopping_a_request_tells_who_follows_the_session_its_question_is_gone(live):
    answers, sent = [], []
    worker = chat_as(WORKER, BOSS, asker(answers, "Go on?"))

    async def _run():
        async with running(worker):
            ask(worker)
            assert await wait_for(pending_ids)
            asked = the_question(worker)["id"]
            worker.publish_attach = sent.append
            assert worker.tasks.stop(worker.tasks.current.id)
            assert [(m["id"], m.get("reason")) for m in sent if m["type"] == "question_answered"] == [
                (asked, "its request was stopped")]
            assert await wait_for(lambda: pending_ids() == []) and answers == []

    asyncio.run(_run())


def test_a_restarted_coordinator_gets_a_pending_question_again_once(live):
    turns, answers = [], []
    worker = chat_as(WORKER, BOSS, asker(answers, "Go on?"))

    async def _run():
        async with running(worker):
            async with running(coordinator(turns)):
                ask(worker)
                assert await wait_for(lambda: len(turns) == 1)
            async with running(coordinator(turns)):
                assert await wait_for(lambda: len(turns) == 2)
                await quiet(turns, 2)
                assert the_question(worker)["id"] in turns[1][0]
                answer_here(worker, "yes")
                assert await wait_for(lambda: answers and pending_ids() == [])
            # Answered: not even after another restart
            async with running(coordinator(turns)):
                await quiet(turns, 2)

    asyncio.run(_run())


def test_a_coordinator_opened_later_gets_what_was_asked_before(live):
    turns, answers = [], []
    worker = chat_as(WORKER, BOSS, asker(answers, "First?", "Second?"))

    async def _run():
        async with running(worker):
            ask(worker)
            assert await wait_for(pending_ids)
            answer_here(worker, "one")
            # The first was settled before the coordinator came
            assert await wait_for(lambda: [r.summary for r in reports.pending(BOSS)] == ["question: Second?"])
            async with running(coordinator(turns)):
                assert await wait_for(lambda: turns)
                assert "Second?" in turns[0][0] and "First?" not in turns[0][0]
                answer_here(worker, "two")
                assert await wait_for(lambda: len(answers) == 2)

    asyncio.run(_run())


def test_a_restarted_workers_question_is_the_new_one(live):
    turns, answers = [], []

    async def _run():
        async with running(coordinator(turns)):
            before = chat_as(WORKER, BOSS, asker([], "Go on?"))
            async with running(before):
                ask(before)
                assert await wait_for(lambda: len(turns) == 1)
                old = the_question(before)["id"]
                before._textual_app._cancel_all_questions()
            assert pending_ids() == []
            # Its request carries on in the new process, and asks again
            after = chat_as(WORKER, None, asker(answers, "Go on?"))
            async with running(after):
                ask(after)
                assert await wait_for(lambda: len(turns) == 2)
                new = the_question(after)["id"]
                assert new != old and new in turns[1][0] and old not in turns[1][0]
                answer_here(after, "yes")
                assert await wait_for(lambda: answers and pending_ids() == [])
                await quiet(turns, 2)

    asyncio.run(_run())


def test_a_question_that_died_with_its_worker_is_withdrawn(live):
    turns = []
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    reports.post(Report("killed", "question", BOSS, OTHER, "Go on?", standing=True, pid=gone.pid))
    # Left by an earlier process of a worker that's back, whose pid another program may have by now
    reports.post(Report("before", "question", BOSS, WORKER, "Go on?", standing=True))

    async def _run():
        async with running(chat_as(WORKER, BOSS)):
            assert await wait_for(lambda: pending_ids() == [])
            async with running(coordinator(turns)):
                await quiet(turns, 0)

    asyncio.run(_run())


def test_a_burst_from_two_workers_is_one_turn(live, monkeypatch):
    turns, answers = [], []
    one = chat_as(WORKER, BOSS, asker(answers, "From one?"))
    two = chat_as(OTHER, BOSS, asker(answers, "From two?"))

    async def _run():
        async with running(coordinator(turns)), running(one), running(two):
            # They come close together however long this machine takes for the second one
            with monkeypatch.context() as patch:
                patch.setattr(reporting, "SETTLE_SECONDS", 60.0)
                ask(one)
                assert await wait_for(lambda: len(pending_ids()) == 1)
                await quiet(turns, 0, 0.3)
                ask(two)
                assert await wait_for(lambda: len(pending_ids()) == 2)
            assert await wait_for(lambda: turns)
            await quiet(turns, 1)
            text = turns[0][0]
            assert text.startswith("[automatic] 2 questions from sessions")
            for worker, said in ((one, "From one?"), (two, "From two?")):
                assert f"--- Question {the_question(worker)['id']} from session {worker.session_id} ---" in text
                assert said in text
                answer_here(worker, "yes")
            assert await wait_for(lambda: len(answers) == 2)

    asyncio.run(_run())


def test_a_question_follows_its_worker_through_new(live):
    """/new in the first task gives the session another id, while another task still waits for its answer."""
    turns, answers = [], []
    worker = chat_as(WORKER, BOSS, asker(answers, "Go on?"))

    async def _run():
        async with running(coordinator(turns)), running(worker):
            worker.parallel_command("ask it")
            assert await wait_for(lambda: turns)
            worker.handle("/new", task=worker.tasks.tasks[1])
            assert await wait_for(lambda: [r.worker for r in reports.pending(BOSS)] == [worker.session_id])
            with with_session_context(BOSS, 1, str(live)):
                said = await asyncio.to_thread(answer_session, worker.session_id, pending_ids()[0], "yes")
            assert said.startswith("Answered") and await wait_for(lambda: answers == ["yes"])
            await quiet(turns, 1)

    asyncio.run(_run())


def test_a_turn_that_failed_is_given_its_questions_again(live, monkeypatch):
    monkeypatch.setattr(reporting, "RETRY_SECONDS", 0.2)
    turns = []
    worker, boss = chat_as(WORKER, BOSS, asker([], "Go on?")), coordinator(turns)
    push = boss.deployment.push

    def fail_once(node, text, session_id, on_event, event):
        push(node, text, session_id, on_event, event)
        if len(turns) == 1:
            event.error = {"message": "the model can't be reached"}
    boss.deployment.push = fail_once

    async def _run():
        async with running(boss), running(worker):
            ask(worker)
            assert await wait_for(lambda: len(turns) == 2)
            await quiet(turns, 2)
            answer_here(worker, "yes")

    asyncio.run(_run())


def test_a_stopped_turn_loses_nothing_it_was_given(live, monkeypatch):
    monkeypatch.setattr(reporting, "RETRY_SECONDS", 0.5)
    turns, kept = [], []
    worker, boss = chat_as(WORKER, BOSS, asker([], "Go on?")), coordinator(turns)
    push = boss.deployment.push

    def stopped_once(node, text, session_id, on_event, event):
        push(node, text, session_id, on_event, event)
        if len(turns) == 1:
            event.cancel.set()
            event.error = {"stopped": True, "message": "Stopped by user"}
        else:
            kept.append(pending_ids())
    boss.deployment.push = stopped_once
    reports.post(Report("news-1", "outcome", BOSS, WORKER, "Task 1 is merged."))

    async def _run():
        async with running(worker):
            ask(worker)
            assert await wait_for(lambda: len(pending_ids()) == 2)
            async with running(boss):
                assert await wait_for(lambda: kept)
                assert len(kept[0]) == 2, "the news was closed by the turn that was stopped"
                for text, _ in turns:
                    assert "Task 1 is merged." in text and "Go on?" in text
                assert await wait_for(lambda: pending_ids() == [the_question(worker)["id"]])
                await quiet(turns, 2)
                answer_here(worker, "yes")

    asyncio.run(_run())


def test_a_stopped_coordinator_is_still_woken(live):
    turns = []
    worker, boss = chat_as(WORKER, BOSS, asker([], "Go on?")), coordinator(turns)

    async def _run():
        async with running(boss), running(worker):
            boss.tasks.current.status = "stopped"
            ask(worker)
            assert await wait_for(lambda: turns)
            answer_here(worker, "yes")

    asyncio.run(_run())


def test_a_question_that_cant_be_posted_doesnt_hold_up_the_others(live, monkeypatch):
    turns, whole = [], reporting.question_text

    def broken(session, asked, info):
        if info["question"] == "Broken?":
            raise KeyError("path")
        return whole(session, asked, info)
    monkeypatch.setattr(reporting, "question_text", broken)
    worker = chat_as(WORKER, BOSS, lambda text: asker([], text)(text))

    async def _run():
        async with running(coordinator(turns)), running(worker):
            worker.parallel_command("Broken?")
            assert await wait_for(lambda: worker.tasks.tasks[2].questions)
            worker.parallel_command("Fine?")
            assert await wait_for(lambda: turns)
            assert "Fine?" in turns[0][0]
            worker._textual_app._cancel_all_questions()

    asyncio.run(_run())


def test_a_turn_carried_on_after_a_restart_can_answer(live):
    """A coordinator that closed in the middle of a wake-up resumes that turn, which still has to know its session."""

    from modulus.core.serving.deployment import Event
    from modulus.core.sessions.bus import current_session_context

    seen = []
    boss = chat_as(BOSS)
    record = SimpleNamespace(id="run-1", status="paused", data={"session_id": boss.tasks.current.session_id},
                             describe=lambda: {"text": "[automatic] 1 question"})
    boss.deployment.run_store = SimpleNamespace(list=lambda: [record])
    boss.deployment.new_event = lambda node: Event(origin=node)
    boss.deployment.resume = lambda run, on_event, event: seen.append(current_session_context())

    async def _run():
        async with running(boss):
            assert await wait_for(lambda: seen)
        assert seen[0] is not None and seen[0]["session_id"] == BOSS and seen[0]["task_id"] == 1

    asyncio.run(_run())


def test_a_capped_coordinator_gets_its_questions_when_the_cap_is_lifted(live):
    turns = []
    worker, boss = chat_as(WORKER, BOSS, asker([], "Go on?")), coordinator(turns)

    async def _run():
        async with running(boss), running(worker):
            inbox = boss._ensure_task_inbox(boss.tasks.current)
            inbox.max_turns_per_hour = 1
            inbox.record_auto_turn()
            ask(worker)
            assert await wait_for(pending_ids)
            await quiet(turns, 0)
            inbox.reset_auto_limits()
            assert await wait_for(lambda: len(turns) == 1)
            answer_here(worker, "yes")

    asyncio.run(_run())


@pytest.mark.parametrize("command", ["modulus", f"modulus --reports-to {BOSS}", "sh start-worker.sh", ""])
def test_a_question_goes_to_the_task_that_opened_the_worker(live, monkeypatch, command):
    monkeypatch.setattr(rex, "rex_available", lambda: "rex")
    monkeypatch.setattr(rex, "_approve_rex_open", lambda command, direction: None)
    monkeypatch.setattr(rex, "with_coauthor", lambda command: command)
    monkeypatch.setattr(rex, "rex_panes", set())
    monkeypatch.setattr(rex, "run_program", lambda args, timeout=30: (0, '{"block_ids": ["block:pane-2"]}'))
    turns = []
    boss = coordinator(turns)

    async def _run():
        async with running(boss):
            second = boss.tasks.new("second")
            boss._ensure_task_inbox(second)
            with with_session_context(BOSS, second.id, str(live)):
                rex.open_terminal(command)
            asked = {"kind": "question", "coordinator": BOSS, "worker": WORKER, "standing": True}
            reports.post(Report("from-pane", text="From the pane", pane="block:pane-2", **asked))
            reports.post(Report("elsewhere", text="From elsewhere", pane="block:pane-9", **asked))
            assert await wait_for(lambda: len(turns) == 2)
            of = {task.id: " ".join(r["text"] for r in task.requests) for task in boss.tasks.tasks.values()}
            told = {text.rsplit("\n\n", 1)[-1] for text, _ in turns}
            assert told == {"From the pane", "From elsewhere"} and all(of.values())
            assert reports.opened_by(reports.pending(BOSS)[0]) == second.id

    asyncio.run(_run())


# ---------- the mailbox itself, for any kind of report ----------

def test_news_outlives_its_worker_and_is_read_once(live):
    turns = []
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    reports.post(Report("done-1", "outcome", BOSS, WORKER, "Task 1 is merged.", pid=gone.pid))

    async def _run():
        async with running(coordinator(turns)):
            assert await wait_for(lambda: turns and pending_ids() == [])
            assert turns[0][0].startswith("[automatic] 1 report from") and "Task 1 is merged." in turns[0][0]
            assert "answer_session" not in turns[0][0]
        async with running(coordinator(turns)):
            await quiet(turns, 1)

    asyncio.run(_run())


def test_the_mailbox_is_private_ordered_and_safe_to_name(live):
    now = time.time()
    reports.post(Report("b", "news", BOSS, WORKER, "second", created=now))
    reports.post(Report("a", "news", BOSS, WORKER, "third", created=now + 1))
    reports.post(Report("c", "news", BOSS, WORKER, "first", created=now - 1))
    assert [r.text for r in reports.pending(BOSS)] == ["first", "second", "third"]
    root = live / ".modulus" / "reports"
    assert root.stat().st_mode & 0o777 == 0o700
    file = root / BOSS / "a.json"
    assert file.stat().st_mode & 0o777 == 0o600
    # A newer version's field is no reason to lose the report, and a broken file none to lose the others
    file.write_text(json.dumps({**json.loads(file.read_text()), "added_later": 1}))
    (root / BOSS / "b.json").write_text("{")
    assert pending_ids() == ["c", "a"]
    for bad in ("../x", "a/b", "", ".hidden"):
        with pytest.raises(ValueError):
            reports.post(Report(bad, "news", BOSS, WORKER, "x"))
    reports.close(BOSS, "a")
    reports.close(BOSS, "a")
    assert not reports.leave(BOSS, "a") and reports.leave(BOSS, "c") and reports.pending(BOSS)[0].left


def test_a_session_without_a_coordinator_tells_no_one(live):
    answers = []
    alone = chat_as(OTHER, None, asker(answers, "Go on?"))

    async def _run():
        async with running(alone):
            ask(alone)
            assert await wait_for(lambda: alone.tasks.current.questions)
            await asyncio.sleep(0.3)
            assert not (live / ".modulus" / "reports").exists()
            (live / "a.sh").write_text("echo a")
            with with_session_context(OTHER, 1, str(live)):
                assert "scripts" not in (command_action(f"sh {live}/a.sh").details or {})
            answer_here(alone, "yes")
            assert await wait_for(lambda: answers == ["yes"])

    asyncio.run(_run())
