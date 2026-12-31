# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for when a message from another session is read: its priority, notes to a busy worker, and taking one back."""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest
from code_tools.coordination import sending as tools
from typer.testing import CliRunner

from modulus.cli.main import app as cli
from modulus.core.resources.agent import Agent, Stopped, current_request
from modulus.core.resources.llm.claude_code_llm import ClaudeCodeLLM
from modulus.core.resources.llm.messages import LLMResponse
from modulus.core.resources.tool import Function, Tool
from modulus.core.sessions import bus, messages
from modulus.core.sessions.bus import send_session_message, with_session_context
from modulus.core.sessions.messages import Message
from modulus.terminal.sessions import reporting
from modulus.terminal.sessions.sent import STARTED_BEFORE
from tests.support.fakes import RepliesToNewest, tool_call
from tests.support.sessions import (
    BOSS,
    OTHER,
    WORKER,
    Gate,
    Receiver,
    chat_of,
    message_state,
    running,
    take_notes,
    worker_chat,
)
from tests.support.sessions import send_message as send
from tests.support.waiting import wait_for

pytestmark = pytest.mark.usefixtures("quick_messages")


# ---------- priority ----------

@pytest.fixture
def person(monkeypatch):
    """What the test sends is the person's, unless it says otherwise."""
    monkeypatch.delenv(bus.SESSION_ENV, raising=False)      # set when an agent runs the tests


async def sending(sender, text, id="", priority=""):
    """Send WORKER a request, from the agent of session `sender` or, without one, from the person."""
    if not sender:
        return await asyncio.to_thread(send, text, id, priority=priority)
    with with_session_context(sender, 1, "/w"):
        return await asyncio.to_thread(send, text, id, priority=priority)


async def tool(function, *args, sender=BOSS, **more):
    with with_session_context(sender, 1, "/w"):
        return await asyncio.to_thread(function, *args, **more)


def test_a_next_message_goes_behind_the_persons_requests_and_ahead_of_the_rest_and_an_idle_one_last(live, person):
    turns, gate = [], Gate()

    async def _run():
        async with running(chat_of(turns, gate)):
            await sending("", "slow one")
            assert await wait_for(gate.started.is_set)
            idle = await sending(BOSS, "idle", "m0", "idle")
            assert (idle["priority"], idle["ahead"]) == ("idle", 0)
            for sender, text in ((BOSS, "agent a"), ("", "person"), (BOSS, "agent b")):
                assert "priority" not in await sending(sender, text, text.replace(" ", "-"))
            first = await sending(BOSS, "next 1", "m1", "next")
            # A request isn't taken in by the one that runs, so for it now is next
            second = await sending(BOSS, "next 2", "m2", "now")
            assert [(r["priority"], r["ahead"]) for r in (first, second)] == [("next", 2), ("next", 3)]
            gate.go.set()
            assert await wait_for(lambda: len(turns) == 7)
    asyncio.run(_run())
    assert turns == ["slow one", "agent a", "person", "next 1", "next 2", "agent b", "idle"]


def test_a_restart_keeps_the_priorities(live):
    turns = []
    for at, (text, priority, sender) in enumerate([("plain", "", BOSS), ("idle", "idle", BOSS), ("next", "next", BOSS),
                                                   ("person", "", "")]):
        who = {"session": sender} if sender else {}
        messages.keep(WORKER, Message(f"m{at}", "input", 1, text, who, priority=priority, created=float(at + 1)))

    async def _run():
        async with running(chat_of(turns)):
            assert await wait_for(lambda: len(turns) == 4)
    asyncio.run(_run())
    assert turns == ["next", "plain", "person", "idle"]


def test_new_keeps_the_priorities(live, person):
    turns, gate = [], Gate()
    chat = chat_of(turns, gate)

    async def _run():
        async with running(chat):
            await sending("", "slow one")
            assert await wait_for(gate.started.is_set)
            for text, id, priority in (("/new", "c1", ""), ("idle", "m1", "idle"), ("last", "m2", "")):
                await sending("", text, id, priority)
            gate.go.set()
            assert await wait_for(lambda: len(turns) == 3)
            idle = messages.find(chat.session_id, "m1")
            assert chat.conversation != WORKER and idle is not None and idle.priority == "idle"
    asyncio.run(_run())
    assert turns == ["slow one", "last", "idle"]


def test_a_note_to_a_busy_worker_is_read_at_its_next_step_only_with_now_and_the_reply_says_so(live):
    """A coordinator tells its worker something about the task it's doing."""
    turns, gate = [], Gate()
    chat = chat_of(turns, gate, reports_to=BOSS)

    async def _run():
        async with running(chat):
            task = chat.tasks.tasks[1]
            assert "(started)" in await tool(tools.send_to_session, WORKER, "slow one", priority="now")
            assert await wait_for(gate.started.is_set)
            said = await tool(tools.send_to_session, WORKER, "after this", priority="next")
            assert "doesn't see it during the current request" in said and "not applied" not in said
            assert "it starts when the current request ends" in await tool(tools.send_to_session, WORKER, "and this")
            assert chat._drain_task_interjections(task) == []
            said = await tool(tools.send_to_session, WORKER, "use tabs", priority="now")
            assert "reads it at its next step" in said
            read = take_notes(chat)
            assert read.startswith(f"[from session {BOSS[:8]}") and read.endswith("use tabs")
            gate.go.set()
            assert await wait_for(lambda: len(turns) == 3)
    asyncio.run(_run())
    assert turns == ["slow one", "after this", "and this"]


def test_a_running_request_doesnt_take_in_a_message_that_is_for_later(live):
    gate = Gate()
    chat = chat_of([], gate)

    async def _run():
        async with running(chat):
            chat._textual_app._dispatch_text("slow one")
            assert await wait_for(gate.started.is_set)
            for priority in ("next", "idle", "now", ""):
                sent = await asyncio.to_thread(lambda p=priority: send_session_message(WORKER, p or "none", priority=p))
                assert sent.get("priority", "") == priority
            # Nothing is taken off the queue while the person has one selected there
            chat.tasks.tasks[1].selected_queued = 0
            assert chat.sent.notes(chat.tasks.tasks[1], reporting.ON_THE_WAY_CHARS) is None
            chat.tasks.tasks[1].selected_queued = None
            assert [text.split()[-1] for text in take_notes(chat).split("\n\n")] == ["now", "none"]
            assert [str(text).split()[-1] for text in chat.tasks.tasks[1].queued] == ["next", "idle"]
            gate.go.set()
    asyncio.run(_run())


# ---------- notes come with the tool results ----------

def note(text, id):
    with with_session_context(OTHER, 1, "/w"):
        assert send_session_message(WORKER, text, id=id, priority="now", from_info={"session": OTHER, "task": 1})["ok"]


def noted(text):
    return f"[from session {OTHER[:8]} task #1] {text}"


def at_work(turns, llm, work, stopped=None, heard=None):
    """A worker whose first turn is an agent's, with a tool `work`; it only notes the ones after it."""
    stopped = [] if stopped is None else stopped
    tools: dict[str, Tool] = {"work": Function("work", work), "answer_session": Function("answer_session", lambda: "")}

    def answer(text, event, on_event):
        turns.append(text)
        if len(turns) > 1:
            return "ok"
        try:
            agent = Agent("worker", llm, tools=tools, max_iter=20)
            agent.on_event = heard.append if heard is not None else None
            said = agent.message(text)
            if heard is not None:
                heard.append({"event": "answered", "text": said})
            return said
        except Stopped:
            stopped.append(message_state("n1"))
            event.error = {"message": "Stopped", "stopped": True}
    return worker_chat(answer)


def test_a_note_doesnt_end_claude_codes_process_which_has_the_whole_result(live, fake_claude, monkeypatch):
    llm, runs = fake_claude([{"call": [{"name": "work", "arguments": {}}]}, {"answer": "done"}], [{"answer": "done"}])
    turns, started, launch = [], [], ClaudeCodeLLM._launch
    monkeypatch.setattr(ClaudeCodeLLM, "_launch", lambda *args, **more: started.append(1) or launch(*args, **more))
    result = "START " + "x" * 30_000 + " END"
    chat = at_work(turns, llm, lambda: note("use tabs", "n1") or result)

    async def _run():
        async with running(chat):
            chat._textual_app._dispatch_text("go")
            assert await wait_for(lambda: message_state("n1") == "done")
    asyncio.run(_run())
    assert len(started) == 1 and runs()[-1]["results"] == [[f"{result}\n\n{noted('use tabs')}"]] and turns == ["go"]


def test_a_note_follows_the_persons_message_and_the_questions_and_waits_until_the_model_has_replied(live, monkeypatch):
    turns, requests, states, heard = [], [], [], []
    question, long = "a question " * 500, "y" * 5000
    asked = [question]

    def work():
        requests.append(getattr(current_request(), "text", None))
        states.append(message_state("n1"))
        if len(requests) == 1:
            chat.tasks.current.queued.append("and be quick")
            note("use tabs", "n1")
            note(long, "n2")
        return f"step {len(requests)}"

    def reply(saw):
        states.append(message_state("n1"))
        with with_session_context(OTHER, 1, "/w"):
            states.append("has started on it" in tools.withdraw_message(WORKER, "n1"))
        return tool_call("work")
    model = RepliesToNewest(tool_call("work"), tool_call("work"), reply, "done")
    chat = at_work(turns, model, work, heard=heard)

    async def _run():
        async with running(chat):
            monkeypatch.setattr(chat.reporting, "on_the_way", lambda task: (question, asked.clear) if asked else None)
            chat._textual_app._dispatch_text("go")
            assert await wait_for(lambda: message_state("n2") == "done")
    asyncio.run(_run())
    # Both fit in a step, but not in one with the question
    assert model.saw == ["go", "and be quick", f"step 2\n\n{question}\n\n{noted('use tabs')}", f"step 3\n\n{noted(long)}"]
    # Before it was sent, at the step of the person's message, while the model has it, withdrawn then, and once it replied
    assert states == ["unknown", "queued", "queued", True, "started"] and message_state("n1") == "done"
    # Who watches sees them, as they do the person's message
    assert [e["text"] for e in heard if e["event"] == "interject"] == ["and be quick", noted("use tabs"), noted(long)]
    # A note isn't the person's word on what the request is
    assert requests == ["go", "and be quick", "and be quick"] and turns == ["go"]


@pytest.mark.parametrize("why", ["too long", "stopped", "during the last answer", "Ctrl+O", "Ctrl+O with a message"])
def test_a_note_the_model_didnt_reply_to_gets_one_turn_of_its_own(live, why):
    turns, stopped, heard, streams = [], [], [], []
    steers, typed = why.startswith("Ctrl+O"), why.endswith("a message")
    text = "y" * reporting.ON_THE_WAY_CHARS if why == "too long" else "use tabs"

    def work():
        if why in ("too long", "stopped"):
            note(text, "n1")
        return "worked"

    def reply(saw):
        if why == "stopped":
            time.sleep(0.5)     # the note's arrival is over: that would start a turn in a task that's stopped already
            raise Stopped()
        if why == "during the last answer" or steers:
            note(text, "n1")
        if steers:
            chat._feed_key(("be quick" if typed else "") + "\x0f")
            streams[-1]("text", "do")
            heard.append({"event": "streamed on"})
        return LLMResponse(text="done")

    class Streaming(RepliesToNewest):
        def chat(self, messages, system=None, tools=None, on_delta=None):
            streams.append(on_delta)
            return super().chat(messages, system, tools)
    model = Streaming(tool_call("work"), reply, "done quickly")
    chat = at_work(turns, model, work, stopped, heard)

    async def _run():
        async with running(chat):
            chat._textual_app._dispatch_text("go")
            if why == "stopped":
                # The queue waits for the task's next request
                assert await wait_for(lambda: chat.tasks.tasks[1].status == "stopped")
                await asyncio.sleep(0.3)
                assert turns == ["go"] and message_state("n1") == "queued"
                chat._textual_app._dispatch_text("go on")
            assert await wait_for(lambda: message_state("n1") == "done")
            await asyncio.sleep(0.3)
    asyncio.run(_run())
    assert model.saw[1] == (f"worked\n\n{noted(text)}" if why == "stopped" else "worked")
    # Ctrl+O interrupts the reply for what the person typed, and leaves it alone when only a note waits
    assert model.saw[2:] == (["be quick"] if typed else [])
    assert ({"event": "streamed on"} in heard) == (steers and not typed)
    assert [e["text"] for e in heard if e["event"] == "answered"] == (
        [] if why == "stopped" else ["done quickly" if typed else "done"])
    assert turns == ["go", *(["go on"] if why == "stopped" else []), noted(text)] and stopped == (["queued"] if why == "stopped" else [])


@pytest.mark.parametrize("replied", [False, True])
def test_after_a_restart_a_note_is_new_only_when_the_model_hadnt_replied_to_it(live, replied):
    turns, again, gate = [], [], threading.Event()
    reached = threading.Event()

    def hold():
        reached.set()
        gate.wait(10)
        raise Stopped()

    def work():
        if reached.is_set() or message_state("n1") != "unknown":
            hold()
        note("use tabs", "n1")
        return "worked"
    model = RepliesToNewest(tool_call("work"), tool_call("work") if replied else lambda saw: hold(), lambda saw: hold())
    chat = at_work(turns, model, work)

    async def _run():
        async with running(chat):
            chat._textual_app._dispatch_text("go")
            assert await wait_for(reached.is_set)
        gate.set()
        await asyncio.to_thread(lambda: chat.tasks.tasks[1].thread.join(5))
        assert message_state("n1") == ("started" if replied else "queued")
        async with running(chat_of(again)):
            assert await wait_for(lambda: message_state("n1") == "done")
    asyncio.run(_run())
    assert turns == ["go"] and again == [noted("use tabs") + (STARTED_BEFORE if replied else "")]


def test_a_priority_or_a_withdrawal_that_an_older_session_doesnt_know_is_reported(live, monkeypatch):
    monkeypatch.setattr(tools, "permit", lambda _action: None)
    with Receiver(live, keeps=False) as session:
        with with_session_context(OTHER, 1, "/w"):
            assert "priority next not applied" in tools.send_to_session(WORKER, "one", priority="next")
        done = CliRunner().invoke(cli, ["send", WORKER, "two", "--priority", "idle"])
        assert done.exit_code == 0 and json.loads(done.output)["priority"] is None
        assert [text for text, _id in session.got] == ["one", "two"]
        with pytest.raises(ValueError, match="older Modulus"):
            bus.withdraw_message(WORKER, "m1")


def test_an_impossible_id_and_a_priority_there_isnt_are_refused(live):
    turns = []

    async def _run():
        async with running(chat_of(turns, reports_to=BOSS)):
            with pytest.raises(OSError, match="invalid message id"):
                await asyncio.to_thread(send, "one", "../../etc")
            with pytest.raises(OSError, match="invalid priority"):
                await asyncio.to_thread(send, "one", priority="urgent")
            assert "Error: priority is" in await tool(tools.send_to_session, WORKER, "one", priority="urgent")
    asyncio.run(_run())
    assert CliRunner().invoke(cli, ["send", WORKER, "x", "--priority", "urgent"]).exit_code == 2
    assert turns == []


# ---------- withdrawing ----------

def test_a_coordinator_takes_back_what_waits_and_hears_when_its_too_late(live):
    from modulus.core.sessions import reports

    turns, gate = [], Gate()
    chat = chat_of(turns, gate, reports_to=BOSS)

    async def _run():
        async with running(chat):
            await sending(BOSS, "slow one", "m1")
            assert await wait_for(gate.started.is_set)
            await sending(BOSS, "outdated", "m2")
            assert "has started on it" in await tool(tools.withdraw_message, WORKER, "m1")
            refused = await tool(tools.withdraw_message, WORKER, "m2", sender=OTHER)
            assert refused.startswith("Error") and message_state("m2") == "queued"
            assert "withdrawn, it won't run" in await tool(tools.withdraw_message, WORKER, "m2")
            task = chat.tasks.tasks[1]
            assert not task.queued and message_state("m2") == "withdrawn"
            assert "outdated" not in [str(text) for text in task.sent] and "outdated" not in chat._from_agents
            gate.go.set()
            assert await wait_for(lambda: message_state("m1") == "done")
            assert "handled already" in await tool(tools.withdraw_message, WORKER, "m1")
    asyncio.run(_run())
    assert turns == ["slow one"] and not any("outdated" in one.text for one in reports.pending(BOSS))


def test_a_withdrawn_parallel_request_leaves_nothing_that_makes_the_persons_words_an_agents(live):
    gate = Gate()
    chat = chat_of([], gate)
    # After a restart a /parallel waits its turn too
    for at, text in enumerate(("slow one", "/parallel fix it", "and that")):
        messages.keep(WORKER, Message(f"m{at}", "input", 1, text, {"session": OTHER}, created=float(at + 1)))

    async def _run():
        async with running(chat):
            assert await wait_for(gate.started.is_set)
            assert {"fix it", "and that"} <= set(chat._from_agents)
            for id in ("m1", "m2"):
                stands = await tool(bus.withdraw_message, WORKER, id, OTHER)
                assert stands["state"] == "withdrawn"
            assert not {"fix it", "and that"} & set(chat._from_agents)
            gate.go.set()
    asyncio.run(_run())


def test_a_command_with_now_is_a_command_also_when_the_worker_is_busy(live):
    gate = Gate()
    chat = chat_of([], gate, reports_to=BOSS)

    async def _run():
        async with running(chat):
            await sending(BOSS, "slow one")
            assert await wait_for(gate.started.is_set)
            said = await tool(tools.send_to_session, WORKER, "/budget off", priority="now")
            assert "as a request" in said and "next step" not in said and not chat.tasks.tasks[1].queued
            gate.go.set()
    asyncio.run(_run())


def test_a_message_is_withdrawn_from_a_closed_session_and_never_runs(live, person):
    turns = []
    messages.keep(WORKER, Message("m1", "input", 1, "one", {"session": BOSS}))
    messages.keep(WORKER, Message("m2", "input", 1, "two"))
    with with_session_context(BOSS, 1, "/w"):
        assert "whole ID" in tools.withdraw_message(WORKER[:6], "m1")
        assert "withdrawn, it won't run" in tools.withdraw_message(WORKER, "m1")
    done = CliRunner().invoke(cli, ["send", WORKER, "--withdraw", "m2"])
    assert done.exit_code == 0 and json.loads(done.output)["state"] == "withdrawn"

    async def _run():
        async with running(chat_of(turns)):
            await sending("", "three", "m3")
            assert await wait_for(lambda: message_state("m3") == "done")
    asyncio.run(_run())
    assert turns == ["three"]
    assert CliRunner().invoke(cli, ["send", WORKER, "--withdraw", "m3"]).exit_code == 1
    assert CliRunner().invoke(cli, ["send", WORKER, "x", "--withdraw", "m3"]).exit_code == 2


def test_a_message_withdrawn_before_it_arrives_doesnt_run_when_it_does(live, person):
    turns = []

    async def _run():
        async with running(chat_of(turns)):
            stands = await asyncio.to_thread(bus.withdraw_message, WORKER, "late")
            assert stands["state"] == "withdrawn"
            sent = await sending("", "one", "late")
            assert (sent["state"], sent["queued"]) == ("withdrawn", False)
            await asyncio.sleep(0.2)
    asyncio.run(_run())
    assert turns == []


def test_a_message_that_went_along_to_a_new_conversation_can_still_be_withdrawn(live, person):
    turns, first, second = [], Gate(), Gate()
    chat = chat_of(turns, lambda text, *more: (first if text == "slow one" else second)(text, *more))

    async def _run():
        async with running(chat):
            for text, id in (("slow one", "m1"), ("/new", "c1"), ("slow two", "m2"), ("three", "m3")):
                await sending("", text, id)
            assert await wait_for(first.started.is_set)
            first.go.set()
            # The new conversation is at work, so "three" waits in it
            assert await wait_for(second.started.is_set)
            assert chat.conversation != WORKER and message_state("m3") == "queued"
            stands = await asyncio.to_thread(bus.withdraw_message, WORKER, "m3")
            assert stands["state"] == message_state("m3") == "withdrawn"
            second.go.set()
            assert await wait_for(lambda: message_state("m2") == "done")
            await asyncio.sleep(0.2)
    asyncio.run(_run())
    assert turns == ["slow one", "slow two"]


def test_withdrawing_a_message_the_person_has_selected_in_the_queue_lets_go_of_it(live, person):
    gate = Gate()
    chat = chat_of([], gate)

    async def _run():
        async with running(chat):
            await sending("", "slow one")
            assert await wait_for(gate.started.is_set)
            await sending("", "two", "m2")
            await sending("", "three", "m3")
            with chat._input_lock:
                chat._select_queued(-1)
                assert chat._draft == "three"
            await asyncio.to_thread(bus.withdraw_message, WORKER, "m2")
            assert chat._selected_queued == 0 and chat._draft == "three"
            await asyncio.to_thread(bus.withdraw_message, WORKER, "m3")
            assert chat._selected_queued is None and chat._draft == "" and not chat._queued
            gate.go.set()
    asyncio.run(_run())
