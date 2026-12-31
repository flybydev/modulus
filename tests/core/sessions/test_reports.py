# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for what a worker session tells its coordinator: its questions, delivered until they're settled."""

from __future__ import annotations

import asyncio
import io
import json
import shlex
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from rich.console import Console

from modulus.core.resources.agent import Agent, current_request
from modulus.core.resources.agent.subagent import AgentTool
from modulus.core.resources.human import BatchItem, NoOneToAsk, answering, ask_user, asking_as, is_unattended
from modulus.core.resources.llm.messages import LLMResponse
from modulus.core.resources.tool import Function
from modulus.core.sessions import reports
from modulus.core.sessions.bus import with_session_context
from modulus.core.sessions.reports import Report
from modulus.terminal.sessions import outcomes, reporting
from tests.core.sessions.test_bus import _wait_for
from tests.core.sessions.test_reports_to import BOSS, WORKER, chat_as, running
from tests.core.sessions.test_reports_to import live as live
from tests.core.sessions.test_reports_to import short_home as short_home
from tests.support.fakes import tool_call
from tests.support.paths import ROOT

OTHER = "oooo55556666"


@pytest.fixture(autouse=True)
def quick(live, monkeypatch):
    monkeypatch.setattr(reporting, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(reporting, "SETTLE_SECONDS", 0.3)
    # Only questions are counted here: how a request ended is a report too (tests/terminal/sessions/test_outcomes.py, also with questions)
    monkeypatch.setattr(outcomes, "push_outcome", lambda *args, **kwargs: None)
    # Approvals are asked, whatever the machine's own settings say
    monkeypatch.setenv("CODE_APPROVALS", "ask")


def asker(answers, *questions, **options):
    """A worker whose request asks these questions, one after the other."""
    def respond(text):
        for question in questions:
            try:
                answers.append(ask_user(question, **options))
            except NoOneToAsk:
                break       # the chat closed
        return "done"
    return respond


def coordinator(turns, act=None):
    """A coordinator that notes each turn's message, and whether it was an unattended one, then acts."""
    def respond(text):
        turns.append((text, is_unattended()))
        if act is not None:
            act(text)
        return "ok"
    return chat_as(BOSS, None, respond)


def ask(chat, text="go"):
    chat._textual_app._dispatch_text(text, task=chat.tasks.current)


def the_question(chat):
    return chat.tasks.current.questions[0]


def answer_here(chat, answer):
    """The person answers in the chat's own pane."""
    assert chat._textual_app._resolve_pending_question(answer)


async def quiet(turns, count, seconds=0.8):
    """No turn beyond `count` comes, also after a while."""
    await asyncio.sleep(seconds)
    assert len(turns) == count, [text for text, _ in turns]


def ids():
    return [r.id for r in reports.pending(BOSS)]


# ---------- what the coordinator is told ----------

def test_an_approval_reaches_the_coordinator_once_and_whole(live, monkeypatch):
    from code_tools.shell.commands import _approve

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
            assert await _wait_for(lambda: turns)
            question = the_question(worker)
            await quiet(turns, 1)
            answer_here(worker, "yes")
            assert await _wait_for(lambda: got == [None])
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
            assert await _wait_for(lambda: turns)
            answer_here(worker, "plan B")
            assert await _wait_for(lambda: answers == ["plan B"])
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
            assert await _wait_for(lambda: turns)
            assert len(the_question(worker)["batch"]) == 2
            answer_here(worker, "yes to all")
            assert await _wait_for(lambda: answers == ["yes", "yes"])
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
    from code_tools.shell.commands import _scripts_outside

    project, out = live / "project", live / "out"
    for folder in (project, out):
        folder.mkdir()
    (project / "inside.sh").write_text("echo in the diff")
    (out / "a.sh").write_text("echo a")
    (out / "b.py").write_text("print('b')")
    (out / "binary").write_bytes(b"\x7fELF\0\0")
    monkeypatch.setenv("MODULUS_CWD", str(project))
    found = _scripts_outside(command.format(out=out))
    assert [script["path"].rsplit("/", 1)[-1] for script in found] == shown
    assert all(script["text"] and script["cut"] == 0 for script in found)


def test_a_long_script_says_how_much_is_cut_and_one_with_secrets_isnt_shown(live, monkeypatch):
    from code_tools.shell.commands import SCRIPT_CHARS, _scripts_outside

    project = live / "project"
    project.mkdir()
    monkeypatch.setenv("MODULUS_CWD", str(project))
    (live / "long.sh").write_text("#" * SCRIPT_CHARS + "tail")
    (live / ".ssh").mkdir()
    (live / ".ssh" / "run.sh").write_text("the key")
    long, secret = _scripts_outside(f"sh {live}/long.sh; sh {live}/.ssh/run.sh")
    assert long["cut"] == 4 and len(long["text"]) == SCRIPT_CHARS
    assert "text" not in secret and "secrets" in secret["note"]
    info = {"id": "q1", "question": "Run?", "kind": "approval", "approval": {"scripts": [long, secret]}}
    text = reporting.question_text(WORKER, {}, info)
    assert "the last 4 characters are cut" in text and long["path"] in text and secret["note"] in text


# ---------- answering ----------

@pytest.mark.parametrize("way", ["answer_session", "modulus answer"])
def test_the_coordinators_answer_reaches_the_worker(live, way):
    from code_tools.coordination.sessions import answer_session

    from modulus.cli.commands.attach import answer_question

    turns, answers, said = [], [], []
    worker = chat_as(WORKER, BOSS, asker(answers, "Go on?", choices=["yes", "no"]))

    def act(text):
        [question] = ids()
        if way == "answer_session":
            said.append(answer_session("wwww", question, "1"))
            said.append(answer_session("wwww", question, "no"))
        else:
            said.append(answer_question("wwww", question, "1"))
            said.append(answer_question("wwww", question, "no"))

    async def _run():
        async with running(coordinator(turns, act)), running(worker):
            ask(worker)
            assert await _wait_for(lambda: len(said) == 2)
            assert await _wait_for(lambda: answers and worker.tasks.current.status == "done")
            assert answers == ["yes"]
            assert await _wait_for(lambda: ids() == [])
            await quiet(turns, 1)
        assert turns[0][1], "the answer was given in an unattended turn"
        if way == "answer_session":
            assert said[0].startswith("Answered question") and "Nothing was answered" in said[1]
        else:
            assert said == [0, 1]

    asyncio.run(_run())


def test_an_answer_is_for_that_question_of_that_session_only(live):
    from code_tools.coordination.sessions import answer_session

    answers = []
    worker, other = chat_as(WORKER, BOSS, asker(answers, "Go on?")), chat_as(OTHER, None, asker(answers, "Mine?"))

    async def _run():
        async with running(chat_as(BOSS)), running(worker), running(other):
            ask(worker)
            ask(other)
            assert await _wait_for(lambda: ids() and other.tasks.current.questions)
            with with_session_context(BOSS, 1, str(live)):
                assert "is from session" in answer_session("oooo", ids()[0], "yes")
                # A session that reports to no one, or to another one, isn't this one's to answer for
                assert "doesn't report" in answer_session("oooo", the_question(other)["id"], "yes")
                assert "give an answer" in answer_session("wwww", ids()[0])
            with with_session_context(OTHER, 1, str(live)):
                assert "doesn't report" in answer_session("wwww", ids()[0], "yes")
            assert answers == [] and worker.tasks.current.questions and other.tasks.current.questions
            answer_here(worker, "a")
            answer_here(other, "b")
            assert await _wait_for(lambda: len(answers) == 2)

    asyncio.run(_run())


def test_only_the_person_says_yes_to_a_hard_limit(live, monkeypatch):
    from code_tools.coordination.sessions import answer_session
    from code_tools.shell.commands import _approve

    monkeypatch.setenv("MODULUS_CWD", str(live))
    got = []
    worker = chat_as(WORKER, BOSS, lambda text: got.append(_approve("sudo rm -rf /")) or "done")

    async def _run():
        async with running(chat_as(BOSS)), running(worker):
            ask(worker)
            assert await _wait_for(ids)
            with with_session_context(BOSS, 1, str(live)):
                assert "only the person can say yes" in answer_session("wwww", ids()[0], "y")
                assert worker.tasks.current.questions and got == []
                assert "Only the person can say yes" in reports.pending(BOSS)[0].text
                assert "Answered" in answer_session("wwww", ids()[0], "no, that's the whole disk")
            assert await _wait_for(lambda: got)
        assert "that's the whole disk" in got[0]

    asyncio.run(_run())


def test_only_the_person_lets_a_worker_type_a_connect_line(live, monkeypatch):
    from code_tools.coordination import rex
    from code_tools.coordination.sessions import answer_session

    monkeypatch.setenv("MODULUS_CWD", str(live))
    typed, got = [], []
    monkeypatch.setattr(rex, "_rex_available", lambda: "rex")
    # Looking up the pane's label for the question types nothing
    monkeypatch.setattr(rex, "_run", lambda args, timeout=30: (
        (1, "") if args[1:3] == ["block", "inspect"] else typed.append(args) or (0, "")))
    monkeypatch.setattr(rex, "_rex_panes", {"block:9"})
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
            assert await _wait_for(ids)
            with with_session_context(BOSS, 1, str(live)):
                assert "only the person can say yes" in answer_session("wwww", ids()[0], "yes")
                assert worker.tasks.current.questions and got == typed == []
                assert "Answered" in answer_session("wwww", ids()[0], "no")
            assert await _wait_for(lambda: got)
        assert "declined" in got[0] and typed == []

    asyncio.run(_run())


def test_modulus_answer_from_the_coordinators_commands_cant_say_yes_to_a_hard_limit(live, monkeypatch):
    """What answer_session refuses isn't open to the agent through its shell: run for real, as run_command runs it."""
    from code_tools.shell.commands import _approve
    from code_tools.state import run_process

    monkeypatch.setenv("MODULUS_CWD", str(live))
    got = []
    worker = chat_as(WORKER, BOSS, lambda text: got.append(_approve("sudo rm -rf /")) or "done")

    def answer(text):
        command = shlex.join([sys.executable, "-c", "from modulus.cli.main import app; app()",
                              "answer", "wwww", ids()[0], text])
        with with_session_context(BOSS, 1, str(live)):
            code, output = run_process(command, live, 60, sandbox=False, env={"PYTHONPATH": str(ROOT)})
        return code, json.loads(output.strip().splitlines()[-1])

    async def _run():
        async with running(chat_as(BOSS)), running(worker):
            ask(worker)
            assert await _wait_for(ids)
            for yes in ("yes", "1", "y"):
                code, said = await asyncio.to_thread(answer, yes)
                assert code == 1 and said["accepted"] is False and "only the person can say yes" in said["error"]
            assert worker.tasks.current.questions and got == []
            code, said = await asyncio.to_thread(answer, "no")
            assert code == 0 and said["accepted"] is True
            assert await _wait_for(lambda: got)
        assert got[0] is not None

    asyncio.run(_run())


def test_a_background_command_knows_the_session_that_runs_it(live, monkeypatch):
    from tests.support.tool_parts import shell

    monkeypatch.setenv("MODULUS_CWD", str(live))
    monkeypatch.setattr(shell, "_approve", lambda command: None)
    with with_session_context(BOSS, 1, str(live)):
        started = shell.run_command("echo session=$MODULUS_SESSION", background=True)
    try:
        entry = shell._processes[started.split()[1]]
        entry["reader"].join(timeout=30)
        assert entry["output"] == [f"session={BOSS}\n"]
    finally:
        shell.stop_all()


def test_modulus_answer_answers_a_hard_limit_as_the_person(live, monkeypatch, capsys):
    """Outside the coordinator's own commands it's the person's command, like `modulus attach`."""
    from code_tools.shell.commands import _approve

    from modulus.cli.commands.attach import answer_question

    monkeypatch.setenv("MODULUS_CWD", str(live))
    got = []
    worker = chat_as(WORKER, BOSS, lambda text: got.append(_approve("sudo rm -rf /")) or "done")

    async def _run():
        async with running(worker):
            ask(worker)
            assert await _wait_for(ids)
            assert the_question(worker)["from"]["person_only"] is True
            assert await asyncio.to_thread(answer_question, "wwww", ids()[0], "yes") == 0
            assert await _wait_for(lambda: got == [None])
            assert await _wait_for(lambda: ids() == [])

    asyncio.run(_run())


def test_a_question_passed_up_is_left_to_the_person(live, monkeypatch):
    from code_tools.coordination.sessions import answer_session, list_sessions

    from modulus.core.resources import notify

    sent, turns, answers, said = [], [], [], []
    monkeypatch.setattr(notify, "deliver_notification", lambda title, sub, text, urgency, reports=None: sent.append(text))
    worker = chat_as(WORKER, BOSS, asker(answers, "Which licence?"))

    def act(text):
        said.append(answer_session("wwww", ids()[0], pass_up=True))

    async def _run():
        async with running(worker):
            async with running(coordinator(turns, act)):
                ask(worker)
                assert await _wait_for(lambda: said)
                assert "Left question" in said[0] and "They were notified" in said[0]
                assert any("Which licence?" in text for text in sent)
                with with_session_context(BOSS, 1, str(live)):
                    assert "Which licence? (left to the person)" in list_sessions()
            # Not given again, also after the coordinator restarts
            async with running(coordinator(turns)):
                await quiet(turns, 1)
            answer_here(worker, "MIT")
            assert await _wait_for(lambda: answers == ["MIT"] and ids() == [])

    asyncio.run(_run())


# ---------- while the coordinator's own turn runs ----------

class Model:
    """A model whose replies are made from the newest message's text, which it keeps."""

    def __init__(self, *steps):
        self.steps, self.saw = list(steps), []

    def get_model(self):
        return "scripted"

    def chat(self, messages, system=None, tools=None, on_delta=None):
        newest = messages[-1]
        self.saw.append("".join(r.content for r in newest.tool_results) if newest.role == "tool" else newest.content)
        step = self.steps.pop(0)
        return step(self.saw[-1]) if callable(step) else step if isinstance(step, LLMResponse) else LLMResponse(text=step)


def at_work(turns, model, work, then=None):
    """A coordinator whose first turn is an agent's, with a tool `work`; it only notes the ones after it."""
    from code_tools.coordination.sessions import answer_session

    def respond(text):
        turns.append((text, is_unattended()))
        if len(turns) == 1:
            Agent("boss", model, tools={"work": Function("work", work),
                                        "answer_session": Function("answer_session", answer_session)}).message(text)
            if then is not None:
                then()
        return "ok"
    return chat_as(BOSS, None, respond)


def soon(done):
    """For a tool, on its own thread: wait until it's so."""
    end = time.monotonic() + 10
    while not done():
        assert time.monotonic() < end
        time.sleep(0.02)


def test_a_question_comes_with_the_next_tool_results_and_is_answered_in_that_turn(live):
    turns, answers, requests, began = [], [], [], threading.Event()
    question = "Which plan?\n" + "a line of the plan\n" * 300 + "the last line"
    worker = chat_as(WORKER, BOSS, asker(answers, question))

    def work() -> str:
        requests.append(current_request().text)
        if len(requests) == 1:
            began.set()
            soon(ids)
            # Both are there at the next step: the person's own message goes first, and news waits for its own turn
            boss.tasks.current.queued.append("and be quick")
            reports.post(Report("news", "outcome", BOSS, WORKER, "the other part is done"))
        return "worked"
    model = Model(tool_call("work"), tool_call("work"),
                  lambda saw: tool_call("answer_session", session=WORKER, question_id=ids()[0], answer="plan B"), "done")
    boss = at_work(turns, model, work)

    async def _run():
        async with running(boss), running(worker):
            ask(boss, "work")
            assert await _wait_for(began.is_set)
            ask(worker)
            assert await _wait_for(lambda: answers == ["plan B"])
            assert await _wait_for(lambda: len(turns) == 2)
            await quiet(turns, 2)
        assert model.saw[1] == "and be quick" and model.saw[2].startswith("worked\n\n[automatic] 1 question")
        assert question in model.saw[2] and "go on with what you were doing" in model.saw[2]
        assert "the other part is done" not in "".join(model.saw)
        assert "the other part is done" in turns[1][0] and "Which plan?" not in turns[1][0]
        # What the approvals and a hand-over take for the request is still the person's
        assert requests == ["work", "and be quick"]

    asyncio.run(_run())


def test_a_question_to_the_person_says_how_many_workers_wait_behind_it(live):
    turns, given, answers = [], [], []
    boss = coordinator(turns, lambda text: given.append(ask_user("Push it?", ["yes", "no"])) if text == "work" else None)
    workers = [chat_as(WORKER, BOSS, asker(answers, "Go on?")), chat_as(OTHER, BOSS, asker(answers, "Which one?"))]

    def screen():
        app = boss._textual_app
        console = Console(width=app.size.width, height=app.size.height, record=True, file=io.StringIO())
        console.print(app.screen._compositor)
        return console.export_text()

    def drawn():
        """The question's last line on the screen, in its box."""
        rows = [line.strip("│ ") for line in screen().splitlines() if line.startswith("│")]
        return rows[-1] if rows else ""

    async def _run():
        async with running(boss), running(workers[0]), running(workers[1]):
            second = boss.tasks.new("second")
            reports.remember_pane(BOSS, "pane-2", second.id)
            asked = {"kind": "question", "coordinator": BOSS, "standing": True}
            reports.post(Report("of-the-second", worker="third", text="Another task's", pane="pane-2", **asked))
            ask(boss, "work")
            assert await _wait_for(lambda: "enter submits" in drawn())
            ask(workers[0])
            assert await _wait_for(lambda: drawn() == "1 worker waits for this answer")
            # A worker that asks two things is one that waits, and news isn't a question
            reports.post(Report("also", worker=WORKER, text="And this?", **asked))
            reports.post(Report("news", "outcome", BOSS, "fourth", "the other part is done"))
            ask(workers[1])
            assert await _wait_for(lambda: drawn() == "2 workers wait for this answer")
            # With the person already, so it doesn't wait for the coordinator
            reports.leave(BOSS, the_question(workers[1])["id"])
            assert await _wait_for(lambda: drawn() == "1 worker waits for this answer")
            # A kept question holds up nothing, nor does the one about quitting
            app, held = boss._textual_app, the_question(boss)
            held["kept"] = True
            assert reporting.workers_behind(boss, held) == []
            del held["kept"]
            assert len(reporting.workers_behind(boss, held)) == 1
            app._quit_confirm = {"question": "Quit?", "choices": ["yes", "no"], "done": threading.Event()}
            assert await _wait_for(lambda: "enter submits" in drawn())
            app._quit_confirm = None
            reports.close(BOSS, "also")
            answer_here(workers[0], "yes")
            assert await _wait_for(lambda: "enter submits" in drawn())
            assert given == [] and [text for text, _ in turns if text == "work"] == ["work"]
            answer_here(boss, "yes")
            answer_here(workers[1], "that")
            assert await _wait_for(lambda: given == ["yes"] and len(answers) == 2)

    asyncio.run(_run())


@pytest.mark.parametrize("ending", ["forgets it", "fails"])
def test_a_question_shown_on_the_way_and_left_open_gets_one_turn_of_its_own(live, monkeypatch, ending):
    monkeypatch.setattr(reporting, "RETRY_SECONDS", 0.2)
    turns, answers, began = [], [], threading.Event()
    # Too long to be sure that every model gets it whole on the way
    long = "Which of these?\n" + "x" * reporting.ON_THE_WAY_CHARS + "\nthe last line"
    worker, other = chat_as(WORKER, BOSS, asker(answers, "Go on?")), chat_as(OTHER, BOSS, asker(answers, long))

    def work() -> str:
        began.set()
        soon(lambda: len(ids()) == 2)
        return "worked"

    def then():
        if ending == "fails":
            boss.tasks.current.event.error = {"message": "the model can't be reached"}
    model = Model(tool_call("work"), "done")
    boss = at_work(turns, model, work, then)

    async def _run():
        async with running(boss), running(worker), running(other):
            ask(boss, "work")
            assert await _wait_for(began.is_set)
            ask(other)
            ask(worker)
            assert await _wait_for(lambda: len(turns) == 2)
            await quiet(turns, 2)
            assert "Go on?" in model.saw[1] and "Which of these?" not in model.saw[1]
            assert "Go on?" in turns[1][0] and long in turns[1][0]
            answer_here(worker, "yes")
            answer_here(other, "that")
            assert await _wait_for(lambda: len(answers) == 2)

    asyncio.run(_run())


def test_a_question_answered_before_the_next_step_isnt_shown(live):
    turns, answers, began = [], [], threading.Event()
    worker = chat_as(WORKER, BOSS, asker(answers, "Go on?"))

    def work() -> str:
        began.set()
        soon(lambda: answers and not ids())
        return "worked"
    model = Model(tool_call("work"), "done")
    boss = at_work(turns, model, work)

    async def _run():
        async with running(boss), running(worker):
            ask(boss, "work")
            assert await _wait_for(began.is_set)
            ask(worker)
            assert await _wait_for(ids)
            answer_here(worker, "yes")
            await quiet(turns, 1)
        assert model.saw == ["work", "worked"]

    asyncio.run(_run())


def test_only_the_turns_own_agent_that_can_answer_is_shown_a_question():
    shown = []
    tools = {"look": Function("look", lambda: "looked"), "answer_session": Function("answer_session", lambda: "")}
    helper = Model(tool_call("look"), "found")
    boss = Model(tool_call("helper", task="look"), "done")
    ask_helper = AgentTool("helper", "helper")
    ask_helper.agent = Agent("helper", helper, tools=tools)
    with answering("answer_session", lambda: ("the question", lambda: shown.append(True)), lambda room: ("a note", str)):
        # The helper has the tool, but not the turn; its caller has the turn, but not the tool, which a note doesn't need
        Agent("boss", boss, tools={"helper": ask_helper}).message("go")
        assert "the question" not in "".join(boss.saw + helper.saw) and len(helper.saw) == 2 and not shown
        assert "a note" not in "".join(helper.saw) and boss.saw[1].endswith("\n\na note")
        own = Model(tool_call("look"), "done")
        Agent("boss", own, tools=tools).message("go")
    assert own.saw[1] == "looked\n\nthe question\n\na note" and shown == [True]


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
            assert await _wait_for(lambda: turns)
            ask(worker)
            # The wake-up waits behind the coordinator's own request
            assert await _wait_for(lambda: boss.tasks.current.queued)
            assert boss._drain_task_interjections(boss.tasks.current) == []
            answer_here(worker, "yes")
            assert await _wait_for(lambda: answers and ids() == [])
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
            assert await _wait_for(ids)
            asked = the_question(worker)["id"]
            worker.publish_attach = sent.append
            assert worker.tasks.stop(worker.tasks.current.id)
            assert [(m["id"], m.get("reason")) for m in sent if m["type"] == "question_answered"] == [
                (asked, "its request was stopped")]
            assert await _wait_for(lambda: ids() == []) and answers == []

    asyncio.run(_run())


def test_a_restarted_coordinator_gets_a_pending_question_again_once(live):
    turns, answers = [], []
    worker = chat_as(WORKER, BOSS, asker(answers, "Go on?"))

    async def _run():
        async with running(worker):
            async with running(coordinator(turns)):
                ask(worker)
                assert await _wait_for(lambda: len(turns) == 1)
            async with running(coordinator(turns)):
                assert await _wait_for(lambda: len(turns) == 2)
                await quiet(turns, 2)
                assert the_question(worker)["id"] in turns[1][0]
                answer_here(worker, "yes")
                assert await _wait_for(lambda: answers and ids() == [])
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
            assert await _wait_for(ids)
            answer_here(worker, "one")
            # The first was settled before the coordinator came
            assert await _wait_for(lambda: [r.summary for r in reports.pending(BOSS)] == ["question: Second?"])
            async with running(coordinator(turns)):
                assert await _wait_for(lambda: turns)
                assert "Second?" in turns[0][0] and "First?" not in turns[0][0]
                answer_here(worker, "two")
                assert await _wait_for(lambda: len(answers) == 2)

    asyncio.run(_run())


def test_a_restarted_workers_question_is_the_new_one(live):
    turns, answers = [], []

    async def _run():
        async with running(coordinator(turns)):
            before = chat_as(WORKER, BOSS, asker([], "Go on?"))
            async with running(before):
                ask(before)
                assert await _wait_for(lambda: len(turns) == 1)
                old = the_question(before)["id"]
                before._textual_app._cancel_all_questions()
            assert ids() == []
            # Its request carries on in the new process, and asks again
            after = chat_as(WORKER, None, asker(answers, "Go on?"))
            async with running(after):
                ask(after)
                assert await _wait_for(lambda: len(turns) == 2)
                new = the_question(after)["id"]
                assert new != old and new in turns[1][0] and old not in turns[1][0]
                answer_here(after, "yes")
                assert await _wait_for(lambda: answers and ids() == [])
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
            assert await _wait_for(lambda: ids() == [])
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
                assert await _wait_for(lambda: len(ids()) == 1)
                await quiet(turns, 0, 0.3)
                ask(two)
                assert await _wait_for(lambda: len(ids()) == 2)
            assert await _wait_for(lambda: turns)
            await quiet(turns, 1)
            text = turns[0][0]
            assert text.startswith("[automatic] 2 questions from sessions")
            for worker, said in ((one, "From one?"), (two, "From two?")):
                assert f"--- Question {the_question(worker)['id']} from session {worker.session_id} ---" in text
                assert said in text
                answer_here(worker, "yes")
            assert await _wait_for(lambda: len(answers) == 2)

    asyncio.run(_run())


def test_a_question_follows_its_worker_through_new(live):
    """/new in the first task gives the session another id, while another task still waits for its answer."""
    turns, answers = [], []
    worker = chat_as(WORKER, BOSS, asker(answers, "Go on?"))

    async def _run():
        async with running(coordinator(turns)), running(worker):
            worker.parallel_command("ask it")
            assert await _wait_for(lambda: turns)
            worker.handle("/new", task=worker.tasks.tasks[1])
            assert await _wait_for(lambda: [r.worker for r in reports.pending(BOSS)] == [worker.session_id])
            from code_tools.coordination.sessions import answer_session
            with with_session_context(BOSS, 1, str(live)):
                said = await asyncio.to_thread(answer_session, worker.session_id, ids()[0], "yes")
            assert said.startswith("Answered") and await _wait_for(lambda: answers == ["yes"])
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
            assert await _wait_for(lambda: len(turns) == 2)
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
            kept.append(ids())
    boss.deployment.push = stopped_once
    reports.post(Report("news-1", "outcome", BOSS, WORKER, "Task 1 is merged."))

    async def _run():
        async with running(worker):
            ask(worker)
            assert await _wait_for(lambda: len(ids()) == 2)
            async with running(boss):
                assert await _wait_for(lambda: kept)
                assert len(kept[0]) == 2, "the news was closed by the turn that was stopped"
                for text, _ in turns:
                    assert "Task 1 is merged." in text and "Go on?" in text
                assert await _wait_for(lambda: ids() == [the_question(worker)["id"]])
                await quiet(turns, 2)
                answer_here(worker, "yes")

    asyncio.run(_run())


class Failing:
    """
    A coordinator on a clock the test moves, without its thread: `turns` has the minute and the text of each turn that was
    given reports. Its turns fail while `error` is set.
    """

    def __init__(self, monkeypatch):
        self.now, self.error, self.turns = 0.0, "the plan is used up", []
        self.stop, self.during = False, None
        start = time.time() + 60        # later than any report the test posts, so none is still settling
        monkeypatch.setattr(reporting, "time", SimpleNamespace(
            monotonic=lambda: self.now, time=lambda: start + self.now, strftime=time.strftime, localtime=time.localtime))
        self.chat = chat_as(BOSS)
        self.chat.deployment.push = self.push
        self.task = self.chat.tasks.current
        self.chat._ensure_task_inbox(self.task)
        self.reporting = self.chat.reporting = reporting.Reporting(self.chat, None)

    def push(self, _node, text, _session_id, _on_event, event):
        if "from sessions that report to this one" in text:
            self.turns.append((round(self.now / 60), text))
        if self.during is not None:
            self.during()
        if self.stop:
            event.cancel.set()
        elif self.error:
            event.error = {"message": self.error}

    def run(self, text):
        # Not on the main thread, which is the plain loop's path
        thread = threading.Thread(target=self.chat.run_request, args=(self.task, text), daemon=True)
        thread.start()
        thread.join(timeout=10)
        assert not thread.is_alive()

    def look(self):
        """What the reporting thread does each round, and the turns that come of it."""
        self.reporting._deliver()
        for _ in range(5):
            with self.chat._input_lock:
                text = reporting.next_queued(self.chat, self.task)
            if text is None:
                return
            self.run(text)
        raise AssertionError("the turns don't end")

    def minutes(self, count, each=lambda: None):
        for _ in range(count):
            self.now += 60
            each()
            self.look()

    def when(self):
        return [minute for minute, _ in self.turns]

    def said(self):
        return [str(getattr(line, "renderable", line)) for line in self.task.transcript
                if "reports are waiting" in str(getattr(line, "renderable", line))]


@pytest.fixture
def failing(live, monkeypatch):
    return Failing(monkeypatch)


def news(name):
    reports.post(Report(name, "outcome", BOSS, WORKER, f"{name} is merged."))


def question(name):
    reports.post(Report(name, "question", BOSS, WORKER, f"{name}?", standing=True))


def test_reports_come_later_after_each_failure_until_a_turn_goes_well(failing):
    news("one")
    failing.look()
    failing.minutes(95)
    assert failing.when() == [0, 1, 3, 7, 15, 31, 61, 91]
    assert all("one is merged." in text for _, text in failing.turns) and ids() == ["one"]
    [said] = failing.said()
    assert "the plan is used up" in said
    assert time.strftime("%H:%M", reporting.time.localtime(reporting.time.time() - 94 * 60)) in said

    failing.error = ""
    failing.minutes(26)
    assert failing.when()[8:] == [121] and ids() == []
    # The next run of failures starts at the first wait, and is said again
    failing.error = "signed out"
    failing.turns.clear()
    news("two")
    failing.look()
    failing.minutes(3)
    assert failing.when() == [121, 122, 124]
    assert len(failing.said()) == 2 and "signed out" in failing.said()[1]


def test_a_message_of_the_person_that_goes_well_brings_the_reports(failing):
    news("one")
    failing.look()
    failing.minutes(16)
    assert failing.when() == [0, 1, 3, 7, 15]
    failing.run("are you there?")           # it fails too
    failing.look()
    failing.error = ""
    for text in ("[automatic] wake-up: look", "[from session x task #1] hi", "[agent-started from task #1] look"):
        failing.run(text)
        failing.look()
    assert len(failing.turns) == 5
    failing.run("try again")
    failing.look()
    assert failing.when()[5:] == [16] and ids() == []


def test_a_message_of_the_person_starts_the_waits_again(failing):
    news("one")
    failing.look()
    failing.minutes(16)
    failing.error = ""
    failing.run("hello")
    failing.error = "the plan is used up"
    failing.look()
    failing.minutes(3)
    assert failing.when()[5:] == [16, 17, 19] and ids() == ["one"]


def test_new_reports_wait_with_the_others(failing):
    news("first")
    failing.look()
    names = iter(range(100))
    failing.minutes(32, lambda: news(f"news-{next(names)}"))
    assert failing.when() == [0, 1, 3, 7, 15, 31]
    assert "32 reports" in failing.turns[-1][1]


def test_a_report_that_comes_while_a_turn_fails_does_not_bring_the_next_one(failing):
    def another():
        news(f"during-{len(failing.turns)}")
        failing.reporting._deliver()
        assert failing.task.queued
    news("first")
    failing.during = another
    failing.look()
    failing.minutes(8)
    assert failing.when() == [0, 1, 3, 7]


def test_a_new_question_waits_five_minutes_at_most_and_only_once(failing):
    news("first")
    failing.look()
    failing.minutes(16)
    question("color")
    failing.minutes(40)
    # Without it, the try after 15 is at 31; once it was given, it waits like the rest
    assert failing.when() == [0, 1, 3, 7, 15, 20, 50]
    assert "color?" in failing.turns[5][1] and "first is merged." in failing.turns[5][1]


def test_new_questions_all_the_time_do_not_bring_the_fast_retries_back(failing):
    names = iter(range(100))
    question("first")
    failing.look()
    failing.minutes(23, lambda: question(f"question-{next(names)}"))
    assert failing.when() == [0, 1, 3, 7, 12, 17, 22]


def test_stopped_turns_do_not_make_the_waits_longer(failing):
    news("one")
    failing.stop = True
    failing.look()
    failing.minutes(4)
    assert failing.when() == [0, 1, 2, 3, 4] and failing.said() == [] and ids() == ["one"]


def test_the_wait_stays_at_the_longest_after_any_number_of_failures():
    assert reporting._Failures(5000, 0.0).wait() == reporting.LONGEST_RETRY_SECONDS


def test_a_stopped_coordinator_is_still_woken(live):
    turns = []
    worker, boss = chat_as(WORKER, BOSS, asker([], "Go on?")), coordinator(turns)

    async def _run():
        async with running(boss), running(worker):
            boss.tasks.current.status = "stopped"
            ask(worker)
            assert await _wait_for(lambda: turns)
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
            assert await _wait_for(lambda: worker.tasks.tasks[2].questions)
            worker.parallel_command("Fine?")
            assert await _wait_for(lambda: turns)
            assert "Fine?" in turns[0][0]
            worker._textual_app._cancel_all_questions()

    asyncio.run(_run())


def test_a_turn_carried_on_after_a_restart_can_answer(live):
    """A coordinator that closed in the middle of a wake-up resumes that turn, which still has to know its session."""
    from types import SimpleNamespace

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
            assert await _wait_for(lambda: seen)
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
            assert await _wait_for(ids)
            await quiet(turns, 0)
            inbox.reset_auto_limits()
            assert await _wait_for(lambda: len(turns) == 1)
            answer_here(worker, "yes")

    asyncio.run(_run())


@pytest.mark.parametrize("command", ["modulus", f"modulus --reports-to {BOSS}", "sh start-worker.sh", ""])
def test_a_question_goes_to_the_task_that_opened_the_worker(live, monkeypatch, command):
    from code_tools.coordination import rex

    monkeypatch.setattr(rex, "_rex_available", lambda: "rex")
    monkeypatch.setattr(rex, "_approve_rex_open", lambda command, direction: None)
    monkeypatch.setattr(rex, "with_coauthor", lambda command: command)
    monkeypatch.setattr(rex, "_rex_panes", set())
    monkeypatch.setattr(rex, "_run", lambda args, timeout=30: (0, '{"block_ids": ["block:pane-2"]}'))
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
            assert await _wait_for(lambda: len(turns) == 2)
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
            assert await _wait_for(lambda: turns and ids() == [])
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
    assert ids() == ["c", "a"]
    for bad in ("../x", "a/b", "", ".hidden"):
        with pytest.raises(ValueError):
            reports.post(Report(bad, "news", BOSS, WORKER, "x"))
    reports.close(BOSS, "a")
    reports.close(BOSS, "a")
    assert not reports.leave(BOSS, "a") and reports.leave(BOSS, "c") and reports.pending(BOSS)[0].left


def test_a_session_without_a_coordinator_tells_no_one(live):
    from code_tools.shell.commands import command_action

    answers = []
    alone = chat_as(OTHER, None, asker(answers, "Go on?"))

    async def _run():
        async with running(alone):
            ask(alone)
            assert await _wait_for(lambda: alone.tasks.current.questions)
            await asyncio.sleep(0.3)
            assert not (live / ".modulus" / "reports").exists()
            (live / "a.sh").write_text("echo a")
            with with_session_context(OTHER, 1, str(live)):
                assert "scripts" not in (command_action(f"sh {live}/a.sh").details or {})
            answer_here(alone, "yes")
            assert await _wait_for(lambda: answers == ["yes"])

    asyncio.run(_run())
