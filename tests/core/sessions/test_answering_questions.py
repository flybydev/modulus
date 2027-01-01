# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for who may answer a worker's question, and how: its coordinator, the person, and what only the person may say yes to."""

from __future__ import annotations

import asyncio
import json
import shlex

import pytest
from code_tools.coordination import rex
from code_tools.coordination.sessions import answer_session, list_sessions
from code_tools.processes import run_process
from code_tools.shell.approval import _approve

from modulus.core.sessions import reports
from modulus.core.sessions.bus import with_session_context
from tests.support.python_process import python_command, python_env
from tests.support.questions import answer_here, ask, asker, coordinator, pending_ids, quiet, the_question
from tests.support.sessions import BOSS, OTHER, WORKER, chat_as, running
from tests.support.tool_parts import shell
from tests.support.waiting import wait_for

pytestmark = pytest.mark.usefixtures("quick_questions")


@pytest.mark.parametrize("way", ["answer_session", "modulus answer"])
def test_the_coordinators_answer_reaches_the_worker(live, way):
    from modulus.cli.commands.attach import answer_question

    turns, answers, said = [], [], []
    worker = chat_as(WORKER, BOSS, asker(answers, "Go on?", choices=["yes", "no"]))

    def act(text):
        [question] = pending_ids()
        if way == "answer_session":
            said.append(answer_session("wwww", question, "1"))
            said.append(answer_session("wwww", question, "no"))
        else:
            said.append(answer_question("wwww", question, "1"))
            said.append(answer_question("wwww", question, "no"))

    async def _run():
        async with running(coordinator(turns, act)), running(worker):
            ask(worker)
            assert await wait_for(lambda: len(said) == 2)
            assert await wait_for(lambda: answers and worker.tasks.current.status == "done")
            assert answers == ["yes"]
            assert await wait_for(lambda: pending_ids() == [])
            await quiet(turns, 1)
        assert turns[0][1], "the answer was given in an unattended turn"
        if way == "answer_session":
            assert said[0].startswith("Answered question") and "Nothing was answered" in said[1]
        else:
            assert said == [0, 1]

    asyncio.run(_run())


def test_an_answer_is_for_that_question_of_that_session_only(live):
    answers = []
    worker, other = chat_as(WORKER, BOSS, asker(answers, "Go on?")), chat_as(OTHER, None, asker(answers, "Mine?"))

    async def _run():
        async with running(chat_as(BOSS)), running(worker), running(other):
            ask(worker)
            ask(other)
            assert await wait_for(lambda: pending_ids() and other.tasks.current.questions)
            with with_session_context(BOSS, 1, str(live)):
                assert "is from session" in answer_session("oooo", pending_ids()[0], "yes")
                # A session that reports to no one, or to another one, isn't this one's to answer for
                assert "doesn't report" in answer_session("oooo", the_question(other)["id"], "yes")
                assert "give an answer" in answer_session("wwww", pending_ids()[0])
            with with_session_context(OTHER, 1, str(live)):
                assert "doesn't report" in answer_session("wwww", pending_ids()[0], "yes")
            assert answers == [] and worker.tasks.current.questions and other.tasks.current.questions
            answer_here(worker, "a")
            answer_here(other, "b")
            assert await wait_for(lambda: len(answers) == 2)

    asyncio.run(_run())


def test_only_the_person_says_yes_to_a_hard_limit(live, monkeypatch):
    monkeypatch.setenv("MODULUS_CWD", str(live))
    got = []
    worker = chat_as(WORKER, BOSS, lambda text: got.append(_approve("sudo rm -rf /")) or "done")

    async def _run():
        async with running(chat_as(BOSS)), running(worker):
            ask(worker)
            assert await wait_for(pending_ids)
            with with_session_context(BOSS, 1, str(live)):
                assert "only the person can say yes" in answer_session("wwww", pending_ids()[0], "y")
                assert worker.tasks.current.questions and got == []
                assert "Only the person can say yes" in reports.pending(BOSS)[0].text
                assert "Answered" in answer_session("wwww", pending_ids()[0], "no, that's the whole disk")
            assert await wait_for(lambda: got)
        assert "that's the whole disk" in got[0]

    asyncio.run(_run())


def test_only_the_person_lets_a_worker_type_a_connect_line(live, monkeypatch):
    monkeypatch.setenv("MODULUS_CWD", str(live))
    typed, got = [], []
    monkeypatch.setattr(rex, "rex_available", lambda: "rex")
    # Looking up the pane's label for the question types nothing
    monkeypatch.setattr(rex, "run_program", lambda args, timeout=30: (
        (1, "") if args[1:3] == ["block", "inspect"] else typed.append(args) or (0, "")))
    monkeypatch.setattr(rex, "rex_panes", {"block:9"})
    monkeypatch.setattr(rex, "_typed", {})

    def respond(text):
        try:
            got.append(rex.send_terminal("block:9", "/connect add desk npx server"))
        except ValueError as e:
            got.append(str(e))
        return "done"
    worker = chat_as(WORKER, BOSS, respond)

    async def _run():
        async with running(chat_as(BOSS)), running(worker):
            ask(worker)
            assert await wait_for(pending_ids)
            with with_session_context(BOSS, 1, str(live)):
                assert "only the person can say yes" in answer_session("wwww", pending_ids()[0], "yes")
                assert worker.tasks.current.questions and got == typed == []
                assert "Answered" in answer_session("wwww", pending_ids()[0], "no")
            assert await wait_for(lambda: got)
        assert "declined" in got[0] and typed == []

    asyncio.run(_run())


def test_modulus_answer_from_the_coordinators_commands_cant_say_yes_to_a_hard_limit(live, monkeypatch):
    """What answer_session refuses isn't open to the agent through its shell: run for real, as run_command runs it."""
    monkeypatch.setenv("MODULUS_CWD", str(live))
    got = []
    worker = chat_as(WORKER, BOSS, lambda text: got.append(_approve("sudo rm -rf /")) or "done")

    def answer(text):
        command = shlex.join(python_command("-c", "from modulus.cli.main import app; app()",
                                            "answer", "wwww", pending_ids()[0], text))
        with with_session_context(BOSS, 1, str(live)):
            code, output = run_process(command, live, 60, sandbox=False, env=python_env({}))
        return code, json.loads(output.strip().splitlines()[-1])

    async def _run():
        async with running(chat_as(BOSS)), running(worker):
            ask(worker)
            assert await wait_for(pending_ids)
            for yes in ("yes", "1", "y"):
                code, said = await asyncio.to_thread(answer, yes)
                assert code == 1 and said["accepted"] is False and "only the person can say yes" in said["error"]
            assert worker.tasks.current.questions and got == []
            code, said = await asyncio.to_thread(answer, "no")
            assert code == 0 and said["accepted"] is True
            assert await wait_for(lambda: got)
        assert got[0] is not None

    asyncio.run(_run())


def test_a_background_command_knows_the_session_that_runs_it(live, monkeypatch):
    monkeypatch.setenv("MODULUS_CWD", str(live))
    monkeypatch.setattr(shell, "_approve", lambda command: None)
    with with_session_context(BOSS, 1, str(live)):
        started = shell.run_command("echo session=$MODULUS_SESSION", background=True)
    try:
        entry = shell.background_processes[started.split()[1]]
        entry["reader"].join(timeout=30)
        assert entry["output"] == [f"session={BOSS}\n"]
    finally:
        shell.stop_all()


def test_modulus_answer_answers_a_hard_limit_as_the_person(live, monkeypatch, capsys):
    """Outside the coordinator's own commands it's the person's command, like `modulus attach`."""
    from modulus.cli.commands.attach import answer_question

    monkeypatch.setenv("MODULUS_CWD", str(live))
    got = []
    worker = chat_as(WORKER, BOSS, lambda text: got.append(_approve("sudo rm -rf /")) or "done")

    async def _run():
        async with running(worker):
            ask(worker)
            assert await wait_for(pending_ids)
            assert the_question(worker)["from"]["person_only"] is True
            assert await asyncio.to_thread(answer_question, "wwww", pending_ids()[0], "yes") == 0
            assert await wait_for(lambda: got == [None])
            assert await wait_for(lambda: pending_ids() == [])

    asyncio.run(_run())


def test_a_question_passed_up_is_left_to_the_person(live, monkeypatch):
    from modulus.core.resources import notify

    sent, turns, answers, said = [], [], [], []
    monkeypatch.setattr(notify, "deliver_notification", lambda title, sub, text, urgency, reports=None: sent.append(text))
    worker = chat_as(WORKER, BOSS, asker(answers, "Which licence?"))

    def act(text):
        said.append(answer_session("wwww", pending_ids()[0], pass_up=True))

    async def _run():
        async with running(worker):
            async with running(coordinator(turns, act)):
                ask(worker)
                assert await wait_for(lambda: said)
                assert "Left question" in said[0] and "They were notified" in said[0]
                assert any("Which licence?" in text for text in sent)
                with with_session_context(BOSS, 1, str(live)):
                    assert "Which licence? (left to the person)" in list_sessions()
            # Not given again, also after the coordinator restarts
            async with running(coordinator(turns)):
                await quiet(turns, 1)
            answer_here(worker, "MIT")
            assert await wait_for(lambda: answers == ["MIT"] and pending_ids() == [])

    asyncio.run(_run())
