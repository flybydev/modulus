# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for a question that reaches a coordinator while its own turn runs: it comes with the next tool results."""

from __future__ import annotations

import asyncio
import io
import threading

import pytest
from code_tools.coordination.sessions import answer_session
from rich.console import Console

from modulus.core.resources.agent import Agent, current_request
from modulus.core.resources.agent.subagent import AgentTool
from modulus.core.resources.human import answering, ask_user, is_unattended
from modulus.core.resources.tool import Function
from modulus.core.sessions import reports
from modulus.core.sessions.reports import Report
from modulus.terminal.sessions import reporting
from tests.support.fakes import RepliesToNewest, tool_call
from tests.support.questions import answer_here, ask, asker, coordinator, pending_ids, quiet, the_question
from tests.support.sessions import BOSS, OTHER, WORKER, chat_as, running
from tests.support.waiting import wait_for, wait_until

pytestmark = pytest.mark.usefixtures("quick_questions")


def at_work(turns, model, work, then=None):
    """A coordinator whose first turn is an agent's, with a tool `work`; it only notes the ones after it."""
    def respond(text):
        turns.append((text, is_unattended()))
        if len(turns) == 1:
            Agent("boss", model, tools={"work": Function("work", work),
                                        "answer_session": Function("answer_session", answer_session)}).message(text)
            if then is not None:
                then()
        return "ok"
    return chat_as(BOSS, None, respond)


def test_a_question_comes_with_the_next_tool_results_and_is_answered_in_that_turn(live):
    turns, answers, requests, began = [], [], [], threading.Event()
    question = "Which plan?\n" + "a line of the plan\n" * 300 + "the last line"
    worker = chat_as(WORKER, BOSS, asker(answers, question))

    def work() -> str:
        requests.append(current_request().text)
        if len(requests) == 1:
            began.set()
            wait_until(pending_ids)
            # Both are there at the next step: the person's own message goes first, and news waits for its own turn
            boss.tasks.current.queued.append("and be quick")
            reports.post(Report("news", "outcome", BOSS, WORKER, "the other part is done"))
        return "worked"
    model = RepliesToNewest(tool_call("work"), tool_call("work"),
                  lambda saw: tool_call("answer_session", session=WORKER, question_id=pending_ids()[0], answer="plan B"), "done")
    boss = at_work(turns, model, work)

    async def _run():
        async with running(boss), running(worker):
            ask(boss, "work")
            assert await wait_for(began.is_set)
            ask(worker)
            assert await wait_for(lambda: answers == ["plan B"])
            assert await wait_for(lambda: len(turns) == 2)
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
            assert await wait_for(lambda: "enter submits" in drawn())
            ask(workers[0])
            assert await wait_for(lambda: drawn() == "1 worker waits for this answer")
            # A worker that asks two things is one that waits, and news isn't a question
            reports.post(Report("also", worker=WORKER, text="And this?", **asked))
            reports.post(Report("news", "outcome", BOSS, "fourth", "the other part is done"))
            ask(workers[1])
            assert await wait_for(lambda: drawn() == "2 workers wait for this answer")
            # With the person already, so it doesn't wait for the coordinator
            reports.leave(BOSS, the_question(workers[1])["id"])
            assert await wait_for(lambda: drawn() == "1 worker waits for this answer")
            # A kept question holds up nothing, nor does the one about quitting
            app, held = boss._textual_app, the_question(boss)
            held["kept"] = True
            assert reporting.workers_behind(boss, held) == []
            del held["kept"]
            assert len(reporting.workers_behind(boss, held)) == 1
            app._quit_confirm = {"question": "Quit?", "choices": ["yes", "no"], "done": threading.Event()}
            assert await wait_for(lambda: "enter submits" in drawn())
            app._quit_confirm = None
            reports.close(BOSS, "also")
            answer_here(workers[0], "yes")
            assert await wait_for(lambda: "enter submits" in drawn())
            assert given == [] and [text for text, _ in turns if text == "work"] == ["work"]
            answer_here(boss, "yes")
            answer_here(workers[1], "that")
            assert await wait_for(lambda: given == ["yes"] and len(answers) == 2)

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
        wait_until(lambda: len(pending_ids()) == 2)
        return "worked"

    def then():
        if ending == "fails":
            boss.tasks.current.event.error = {"message": "the model can't be reached"}
    model = RepliesToNewest(tool_call("work"), "done")
    boss = at_work(turns, model, work, then)

    async def _run():
        async with running(boss), running(worker), running(other):
            ask(boss, "work")
            assert await wait_for(began.is_set)
            ask(other)
            ask(worker)
            assert await wait_for(lambda: len(turns) == 2)
            await quiet(turns, 2)
            assert "Go on?" in model.saw[1] and "Which of these?" not in model.saw[1]
            assert "Go on?" in turns[1][0] and long in turns[1][0]
            answer_here(worker, "yes")
            answer_here(other, "that")
            assert await wait_for(lambda: len(answers) == 2)

    asyncio.run(_run())


def test_a_question_answered_before_the_next_step_isnt_shown(live):
    turns, answers, began = [], [], threading.Event()
    worker = chat_as(WORKER, BOSS, asker(answers, "Go on?"))

    def work() -> str:
        began.set()
        wait_until(lambda: answers and not pending_ids())
        return "worked"
    model = RepliesToNewest(tool_call("work"), "done")
    boss = at_work(turns, model, work)

    async def _run():
        async with running(boss), running(worker):
            ask(boss, "work")
            assert await wait_for(began.is_set)
            ask(worker)
            assert await wait_for(pending_ids)
            answer_here(worker, "yes")
            await quiet(turns, 1)
        assert model.saw == ["work", "worked"]

    asyncio.run(_run())


def test_only_the_turns_own_agent_that_can_answer_is_shown_a_question():
    shown = []
    tools = {"look": Function("look", lambda: "looked"), "answer_session": Function("answer_session", lambda: "")}
    helper = RepliesToNewest(tool_call("look"), "found")
    boss = RepliesToNewest(tool_call("helper", task="look"), "done")
    ask_helper = AgentTool("helper", "helper")
    ask_helper.agent = Agent("helper", helper, tools=tools)
    with answering("answer_session", lambda: ("the question", lambda: shown.append(True)), lambda room: ("a note", str)):
        # The helper has the tool, but not the turn; its caller has the turn, but not the tool, which a note doesn't need
        Agent("boss", boss, tools={"helper": ask_helper}).message("go")
        assert "the question" not in "".join(boss.saw + helper.saw) and len(helper.saw) == 2 and not shown
        assert "a note" not in "".join(helper.saw) and boss.saw[1].endswith("\n\na note")
        own = RepliesToNewest(tool_call("look"), "done")
        Agent("boss", own, tools=tools).message("go")
    assert own.saw[1] == "looked\n\nthe question\n\na note" and shown == [True]
