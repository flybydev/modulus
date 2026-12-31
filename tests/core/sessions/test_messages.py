# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for messages between sessions: kept until they're handled, handled once, and found again after a timeout."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import given
from hypothesis import strategies as st
from typer.testing import CliRunner

from modulus.cli.main import app as cli
from modulus.core.resources.agent import Agent, current_request
from modulus.core.resources.agent.loop import Stopped
from modulus.core.resources.llm.claude_code_llm import ClaudeCodeLLM
from modulus.core.resources.llm.messages import LLMResponse
from modulus.core.resources.tool import Function, Tool
from modulus.core.runs import RunStore
from modulus.core.sessions import bus, messages, protocol
from modulus.core.sessions.bus import AttachConnection, SessionBusServer, send_session_message, with_session_context
from modulus.core.sessions.messages import Message
from modulus.terminal.sessions import reporting
from modulus.terminal.sessions.sent import MAX_TRIES, STARTED_BEFORE
from tests.core.llm.test_claude_code import fake_claude as fake_claude
from tests.core.sessions.test_reports import Model
from tests.core.sessions.test_reports_to import BOSS, WORKER, running
from tests.core.sessions.test_reports_to import live as live
from tests.core.sessions.test_reports_to import short_home as short_home
from tests.support.fakes import tool_call
from tests.terminal.sessions.test_outcomes import Gate, soon, worker_chat

OTHER = "oooo55556666"


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(reporting, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(reporting, "SETTLE_SECONDS", 0.0)
    monkeypatch.setattr(bus, "_STATUS_SECONDS", 0.3)


def chat_of(turns, gate=None, reports_to=""):
    """A chat of session WORKER that notes the requests it's given; `gate` holds up the ones that start with "slow"."""
    def answer(text, event, on_event):
        turns.append(text)
        return gate(text, event, on_event) if gate is not None and text.startswith("slow") else f"did {text}"
    return worker_chat(answer, reports_to=reports_to)


def send(text, id="", session=WORKER, priority=""):
    connection = AttachConnection(session)
    try:
        return connection.send_and_wait(1, text, id=id, priority=priority)
    finally:
        connection.close()


def sent_id(text):
    return getattr(text, "message_id", "")


def take_notes(chat):
    """The running agent is given the notes that wait, and its model replies to them."""
    task = chat.tasks.tasks[1]
    assert chat._drain_task_interjections(task) == []       # not as messages of the person's
    text, read = chat.sent.notes(task, reporting.ON_THE_WAY_CHARS)
    assert read() == text
    return text


def state(message_id, session=WORKER):
    return messages.status(session, message_id)["state"]


async def cut_off(chat, gate, *sent):
    """Run a chat that gets `sent` and ends while the first of them runs, as one that quits or crashes does."""
    async with running(chat):
        for message in sent:
            await asyncio.to_thread(message)
        assert await soon(gate.started.is_set)
    gate.go.set()
    thread = chat.tasks.tasks[1].thread
    if thread is not None:
        await asyncio.to_thread(thread.join, 5)


# ---------- the files ----------

def test_a_message_is_owner_only_and_loses_its_text_once_its_settled(live):
    assert messages.keep(WORKER, Message("m1", "input", 1, "a secret plan", {"session": BOSS})) is None
    file = messages.folder() / WORKER / "m1.json"
    assert stat.S_IMODE(file.stat().st_mode) == 0o600 and stat.S_IMODE(messages.folder().stat().st_mode) == 0o700
    written = json.loads(file.read_text())
    assert written["from"] == {"session": BOSS} and not {"pid", "folder", "pane"} & set(written)
    assert messages.settle(WORKER, "m1")
    assert "secret" not in file.read_text() and state("m1") == "done"


def test_settled_messages_are_forgotten_after_a_week_and_waiting_ones_never(live):
    for name in ("old", "fresh", "waits"):
        messages.keep(WORKER, Message(name, "input", 1, "x"))
    messages.settle(WORKER, "old")
    messages.settle(WORKER, "fresh")
    past = time.time() - messages.KEEP_SECONDS - 60
    for name in ("old", "waits"):
        os.utime(messages.folder() / WORKER / f"{name}.json", (past, past))
    messages.prune()
    assert [state(name) for name in ("old", "fresh", "waits")] == ["unknown", "done", "queued"]


def test_a_newer_versions_fields_are_ignored_and_a_broken_file_holds_up_no_other(live):
    messages.keep(WORKER, Message("good", "input", 1, "x"))
    file = messages.folder() / WORKER / "good.json"
    file.write_text(json.dumps({**json.loads(file.read_text()), "colour": "red"}))
    (messages.folder() / WORKER / "broken.json").write_text("{")
    assert [m.id for m in messages.unsettled(WORKER)] == ["good"]


@pytest.mark.parametrize("bad", ["", "../up", ".hidden", "a/b", "a b", "x" * 101, "ab\n"])
def test_an_id_cant_name_another_file(live, bad):
    assert not messages.valid_id(bad)
    with pytest.raises(ValueError):
        messages.keep(WORKER, Message(bad, "input", 1, "x"))


@given(st.lists(st.sampled_from(["keep", "start", "queue_again", "settle", "drop", "withdraw", "a", "b", "c"]), max_size=12))
def test_whatever_happens_a_message_is_in_one_place_and_what_is_over_stays_over(steps):
    with tempfile.TemporaryDirectory() as folder:
        home, at, over = Path(folder), "a", False
        messages.keep(at, Message("m", "input", 1, "x"), home)
        for step in steps:
            if step == "keep":
                assert messages.keep(at, Message("m", "input", 1, "again"), home) is not None
            elif step in ("a", "b", "c"):       # moved there, also back to where it was
                messages.move(at, step, home=home)
                at = at if over else step
            elif step == "start":
                assert not (messages.start(at, "m", home=home) and over)
            elif step == "queue_again":
                assert not (messages.queue_again(at, "m", home=home) and over)
            elif step == "withdraw":
                before = messages.status(at, "m", home)["state"]
                after = messages.withdraw(at, "m", "", home)["state"]
                assert after == (messages.WITHDRAWN if before == messages.QUEUED else before)
                over = over or after == messages.WITHDRAWN
            else:
                messages.settle(at, "m", messages.DONE if step == "settle" else messages.DROPPED, home=home)
                over = True
            waiting = [(p.parent.name, m.text) for p in messages.folder(home).glob("*/m.json")
                       for m in messages.unsettled(p.parent.name, home)]
            assert waiting == ([] if over else [(at, "x")])
            assert messages.status("a", "m", home)["state"] in (("done", "dropped", "withdrawn") if over else ("queued", "started"))


# ---------- handled once ----------

def test_a_message_is_on_disk_when_the_sender_hears_ok_and_done_when_its_turn_has_ended(live):
    turns, gate = [], Gate()

    async def _run():
        async with running(chat_of(turns, gate)):
            first = await asyncio.to_thread(send, "slow one", "m1")
            assert await soon(gate.started.is_set)
            second = await asyncio.to_thread(send, "two", "m2")
            assert (first["id"], first["queued"], second["queued"], second["state"]) == ("m1", False, True, "queued")
            assert [(m.id, m.state, m.text) for m in messages.unsettled(WORKER)] == [
                ("m1", "started", "slow one"), ("m2", "queued", "two")]
            gate.go.set()
            assert await soon(lambda: state("m2") == "done")
    asyncio.run(_run())
    assert turns == ["slow one", "two"] and state("m1") == "done"


@pytest.mark.parametrize("as_input", [True, False])
def test_the_same_id_again_isnt_run_again_and_the_reply_says_how_it_stands(live, as_input):
    turns, gate = [], Gate()

    def give(text, sender=BOSS):
        with with_session_context(sender, 1, "/w"):
            return send(text, "m1") if as_input else send_session_message(
                WORKER, text, from_info={"session": sender, "task": 1}, id="m1")

    async def _run():
        async with running(chat_of(turns, gate)):
            await asyncio.to_thread(send, "slow one")
            assert await soon(gate.started.is_set)
            assert "duplicate" not in await asyncio.to_thread(give, "two")
            again = await asyncio.to_thread(give, "two")
            assert again["duplicate"] is True and again["state"] == "queued"
            gate.go.set()
            assert await soon(lambda: state("m1") == "done")
            again = await asyncio.to_thread(give, "two")
            assert again["duplicate"] is True and again["state"] == "done"
            # Another session can't find out about it, or take its place
            if as_input:
                with pytest.raises(OSError, match="another sender"):
                    await asyncio.to_thread(give, "mine", OTHER)
            else:
                assert "another sender" in (await asyncio.to_thread(give, "mine", OTHER))["error"]
            await asyncio.sleep(0.2)
    asyncio.run(_run())
    assert len(turns) == 2 and turns[1].endswith("two")


def test_the_same_id_again_says_how_a_message_stands_that_went_along_to_another_session(live, monkeypatch):
    monkeypatch.delenv(bus.SESSION_ENV, raising=False)      # set when an agent runs the tests
    messages.keep(WORKER, Message("m1", "input", 1, "one"))
    messages.move(WORKER, OTHER)
    turns = []

    async def _run():
        async with running(chat_of(turns)):
            again = await asyncio.to_thread(send, "one", "m1")
            assert again["duplicate"] and again["queued"] and again["state"] == "queued"
    asyncio.run(_run())
    assert turns == []


@pytest.mark.parametrize("as_input", [True, False])
def test_a_message_that_comes_in_while_the_chat_restores_runs_once(live, monkeypatch, as_input):
    """/sessions can restore between the message's file and its place in the queue."""
    turns = []
    chat = chat_of(turns)
    keep = chat.sent.keep

    def keep_then_restore(*args):
        kept = keep(*args)
        chat.sent.restore({}, ())
        return kept
    monkeypatch.setattr(chat.sent, "keep", keep_then_restore)

    def deliver():
        send("one", "m1") if as_input else send_session_message(WORKER, "one", id="m1")

    async def _run():
        async with running(chat):
            await asyncio.to_thread(deliver)
            assert await soon(lambda: state("m1") == "done")
            await asyncio.sleep(0.3)
    asyncio.run(_run())
    assert len(turns) == 1


def test_a_message_that_cant_be_written_is_refused_and_not_run(live, monkeypatch):
    turns = []

    def full(*_args):
        raise OSError("No space left on device")

    async def _run():
        async with running(chat_of(turns)):
            monkeypatch.setattr(messages, "keep", full)
            with pytest.raises(OSError, match="can't be kept on disk, so it wasn't taken: No space left"):
                await asyncio.to_thread(send, "one")
            assert "wasn't taken" in (await asyncio.to_thread(send_session_message, WORKER, "two"))["error"]
            await asyncio.sleep(0.2)
    asyncio.run(_run())
    assert turns == []


# ---------- restarts and crashes ----------

def test_messages_that_waited_when_the_session_ended_run_when_its_back_in_their_order(live):
    turns, gate = [], Gate()

    async def _run():
        await cut_off(chat_of(turns, gate), gate, lambda: send("slow one", "m1"), lambda: send("two", "m2"),
                      lambda: send_session_message(WORKER, "three", from_info={"session": BOSS}, id="m3"),
                      # As a session with an older Modulus sends it, without an id
                      lambda: bus._ask(bus._resolve_socket_path(WORKER),
                                               b'{"type": "message", "text": "four"}\n', 5))
        assert turns == ["slow one"] and state("m2") == state("m3") == "queued"
        messages.settle(WORKER, "m1")
        async with running(chat_of(turns)):
            assert await soon(lambda: len(turns) == 4 and not messages.unsettled(WORKER))
    asyncio.run(_run())
    assert turns[1:] == ["two", f"[from session {BOSS[:8]}] three", "[from session unknown] four"]


def test_a_message_cut_off_without_a_run_to_resume_is_given_again_and_says_so(live):
    turns, gate = [], Gate()

    async def _run():
        await cut_off(chat_of(turns, gate), gate, lambda: send("slow one", "m1"))
        assert state("m1") == "started"
        async with running(chat_of(turns)):
            assert await soon(lambda: state("m1") == "done")
    asyncio.run(_run())
    assert turns == ["slow one", "slow one" + STARTED_BEFORE]


def test_a_message_that_was_cut_off_too_often_is_dropped_and_the_coordinator_hears_of_it(live):
    from modulus.core.sessions import reports

    turns = []
    messages.keep(WORKER, Message("m1", "input", 1, "crash it", {"session": BOSS}))
    for _ in range(MAX_TRIES):
        messages.start(WORKER, "m1")
        messages.queue_again(WORKER, "m1")
    messages._change(WORKER, "m1", ("queued",), lambda m: messages.replace(m, state="started"), None)

    async def _run():
        async with running(chat_of(turns, reports_to=BOSS)):
            assert await soon(lambda: reports.pending(BOSS))
            await asyncio.sleep(0.2)
    asyncio.run(_run())
    assert turns == [] and messages.status(WORKER, "m1")["why"].startswith(f"the session ended {MAX_TRIES} times")
    assert 'The message "crash it" won\'t run' in reports.pending(BOSS)[0].text


@pytest.mark.parametrize("joined", [False, True])
def test_a_message_whose_run_is_resumed_isnt_given_again_unless_it_joined_that_run(live, tmp_path, joined):
    """The resumed run has the message it began with. One a running agent took in on the way may be gone with it."""
    turns, resumed = [], []
    chat = chat_of(turns)
    store = chat.deployment.run_store = RunStore(tmp_path, "code")
    record = store.create("run1", "chat", "one", chat.tasks.tasks[1].session_id)
    record.set(status="paused")
    chat.deployment.new_event = lambda node: SimpleNamespace(
        id="new", started=time.time(), cancel=threading.Event(), error=None, response=None, responded=True, trace=[])

    def resume(run, _on_event, event):
        resumed.append((run, state("m1")))
        event.response = "did one"
    chat.deployment.resume = resume
    messages.keep(WORKER, Message("m1", "input", 1, "one"))
    messages.start(WORKER, "m1", "run1", joined)

    async def _run():
        async with running(chat):
            assert await soon(lambda: state("m1") == "done")
            await asyncio.sleep(0.2)
    asyncio.run(_run())
    assert resumed == [("run1", "queued" if joined else "started")]
    assert turns == (["one" + STARTED_BEFORE] if joined else [])


@pytest.mark.parametrize("status, after", [
    ("done", "done"),
    # Its turn had ended: the run goes on by itself once it has its answer, lock or budget
    ("waiting", "done"),
    ("paused", "resumed"), ("failed", "resumed"), ("interrupted", "resumed"),
    # Another process has it. Once that is gone, the run counts as interrupted
    ("running", "started")])
def test_what_a_restart_does_with_a_started_message_for_each_status_of_its_run(live, tmp_path, status, after):
    turns, resumed = [], []
    store = RunStore(tmp_path, "code")

    def back():
        chat = chat_of(turns)
        chat.deployment.run_store = store
        chat.deployment.new_event = lambda node: SimpleNamespace(
            id="new", started=time.time(), cancel=threading.Event(), error=None, response="ok", responded=True, trace=[])
        chat.deployment.resume = lambda run, _on_event, event: resumed.append(run)
        return chat

    async def restart(chat, stands):
        async with running(chat):
            assert await soon(lambda: state("m1") == stands)
            await asyncio.sleep(0.2)
            assert state("m1") == stands

    chat = back()
    record = store.create("run1", "chat", "one", chat.tasks.tasks[1].session_id)
    if status != "running":
        record.set(status=status)
    messages.keep(WORKER, Message("m1", "input", 1, "one"))
    messages.start(WORKER, "m1", "run1")
    asyncio.run(restart(chat, "started" if after == "started" else "done"))
    assert turns == [] and resumed == (["run1"] if after == "resumed" else [])
    if after == "started":
        record.set(pid=0)
        asyncio.run(restart(back(), "done"))
        assert turns == [] and resumed == ["run1"]


def test_a_dropped_message_sent_again_says_why_it_was_dropped(live, monkeypatch):
    monkeypatch.delenv(bus.SESSION_ENV, raising=False)      # set when an agent runs the tests
    messages.keep(WORKER, Message("m1", "input", 1, "one"))
    messages.settle(WORKER, "m1", messages.DROPPED, "its task was dismissed")

    async def _run():
        async with running(chat_of([])):
            again = await asyncio.to_thread(send, "one", "m1")
            assert (again["state"], again.get("why")) == ("dropped", "its task was dismissed")
    asyncio.run(_run())


def test_a_message_whose_unfinished_run_isnt_the_last_one_is_given_again(live, tmp_path):
    """Only a conversation's last run is resumed, so nothing goes on with this one."""
    turns = []
    chat = chat_of(turns)
    store = chat.deployment.run_store = RunStore(tmp_path, "code")
    conversation = chat.tasks.tasks[1].session_id
    store.create("run1", "chat", "one", conversation).set(status="paused")
    time.sleep(0.01)
    store.create("run2", "chat", "two", conversation).finish("did two", 0.0, [])
    messages.keep(WORKER, Message("m1", "input", 1, "one"))
    messages.start(WORKER, "m1", "run1")

    async def _run():
        async with running(chat):
            assert await soon(lambda: state("m1") == "done")
    asyncio.run(_run())
    assert turns == ["one" + STARTED_BEFORE]


def test_a_message_whose_run_cant_be_resumed_yet_isnt_done_with_the_next_request(live, tmp_path):
    turns = []
    chat = chat_of(turns)
    store = chat.deployment.run_store = RunStore(tmp_path, "code")
    store.create("run1", "chat", "one", chat.tasks.tasks[1].session_id).set(status="paused")
    chat.deployment.new_event = lambda node: SimpleNamespace(
        id="new", started=time.time(), cancel=threading.Event(), error=None, response="ok", responded=True, trace=[])
    chat.session_limit = 0.0        # the chat's budget is used up
    messages.keep(WORKER, Message("m1", "input", 1, "one"))
    messages.start(WORKER, "m1", "run1")

    async def _run():
        async with running(chat):
            chat.session_limit = None
            await asyncio.to_thread(send, "two", "m2")
            assert await soon(lambda: state("m2") == "done")
            assert state("m1") == "started"
    asyncio.run(_run())
    assert turns == ["two"]


def test_restoring_in_a_chat_that_runs_doesnt_give_a_message_again_that_is_being_handled(live):
    """/sessions restores the chosen session's tasks while the chat goes on."""
    turns, gate = [], Gate()
    chat = chat_of(turns, gate)

    async def _run():
        async with running(chat):
            await asyncio.to_thread(send, "slow one", "m1")
            assert await soon(gate.started.is_set)
            chat.sent.restore({}, ())
            assert not chat.tasks.tasks[1].queued and state("m1") == "started"
            gate.go.set()
            assert await soon(lambda: state("m1") == "done")
    asyncio.run(_run())
    assert turns == ["slow one"]


def test_a_command_that_was_cut_off_is_never_repeated(live):
    messages.keep(WORKER, Message("c1", "input", 1, "/new"))
    messages.start(WORKER, "c1")
    chat = chat_of([])

    async def _run():
        async with running(chat):
            assert state("c1") == "dropped" and chat.session_id == WORKER
    asyncio.run(_run())


def test_a_message_the_running_request_takes_in_is_kept_until_that_ends(live):
    turns, gate = [], Gate()
    chat = chat_of(turns, gate)

    async def _run():
        async with running(chat):
            chat._textual_app._dispatch_text("slow one")
            assert await soon(gate.started.is_set)
            await asyncio.to_thread(lambda: send_session_message(WORKER, "by the way", id="m1"))
            assert take_notes(chat) == "[from session unknown] by the way"
            [kept] = messages.unsettled(WORKER)
            assert (kept.state, kept.joined) == ("started", True)
            gate.go.set()
            assert await soon(lambda: state("m1") == "done")
    asyncio.run(_run())


def test_a_restored_message_has_only_the_rights_it_came_with(live):
    """Who sent it is only in memory while a chat runs: an agent's words mustn't become the person's by a restart."""
    messages.keep(WORKER, Message("agent", "input", 1, "delete it all", {"session": OTHER}, created=1.0))
    messages.keep(WORKER, Message("person", "input", 1, "be careful", created=2.0))
    messages.keep(WORKER, Message("apart", "input", 1, "/parallel do this", {"session": OTHER}, created=2.5))
    messages.keep(WORKER, Message("scope", "input", 1, "@scope read:~/x look there", {"session": OTHER}, created=3.0))
    turns = []
    chat = chat_of(turns)

    async def _run():
        async with running(chat):
            assert await soon(lambda: not messages.unsettled(WORKER))
            assert await soon(lambda: "do this" in turns)
            assert [task.said for task in chat.tasks.tasks.values()] == [["be careful"], []]
    asyncio.run(_run())
    assert sorted(turns) == ["be careful", "delete it all", "do this"] and state("scope") == "dropped"


# ---------- /new, and the queue ----------

def test_new_takes_the_queue_along_and_a_sender_still_finds_its_message(live):
    turns, gate = [], Gate()
    chat = chat_of(turns, gate)

    async def _run():
        async with running(chat):
            for text, id in (("slow one", "m1"), ("/new", "c1"), ("slow two", "m2"), ("three", "m3")):
                await asyncio.to_thread(send, text, id)
            assert await soon(gate.started.is_set)
            gate.started.clear()
            gate.go.set()
            assert await soon(lambda: chat.conversation != WORKER and state("m3") == "done")
            assert chat.session_id == WORKER and state("c1") == "done"
    asyncio.run(_run())
    assert turns == ["slow one", "slow two", "three"]


def test_a_sent_message_changed_in_the_queue_is_dropped_and_one_only_looked_at_stays(live):
    gate = Gate()
    chat = chat_of([], gate)

    async def _run():
        async with running(chat):
            await asyncio.to_thread(send, "slow one")
            assert await soon(gate.started.is_set)
            await asyncio.to_thread(send, "two", "m2")
            with chat._input_lock:
                chat._select_queued(-1)
                chat._commit_selected_queued()
                assert sent_id(chat._queued[0]) == "m2" and state("m2") == "queued"
                chat._draft = "two, but later"
                chat._commit_selected_queued()
                chat._selected_queued, chat._draft = None, ""
            assert messages.status(WORKER, "m2")["why"] == "it was changed in the queue"
            gate.go.set()
    asyncio.run(_run())


# ---------- timeouts, and other versions ----------

class Receiver:
    """A session that keeps messages, and answers after `slow` seconds; `lose` of them never reach it."""

    def __init__(self, home, slow=0.0, keeps=True):
        self.home, self.slow, self.got = home, slow, []
        self.server = SessionBusServer(
            session_id=WORKER, deployment="code", folder=str(home), home=home, keeps=keeps, snapshot=dict,
            on_message=lambda task, _from, text, **id: self.take("message", task or 1, text, **id),
            on_input=lambda task, text, sender="", **id: self.take("input", task, text, **id))

    def take(self, kind, task, text, id=""):
        there = messages.keep(WORKER, Message(id, kind, task, text), self.home) if id else None
        if there is None:
            self.got.append((text, id))
        time.sleep(self.slow)
        stands = {"id": id, "state": "queued"} if id else {}
        return {"queued": True, **stands} if kind == "input" else {"task": task, **stands}

    def __enter__(self):
        self.server.start()
        return self

    def __exit__(self, *exc):
        self.server.stop()

    def send(self, kind, text="go", **more):
        if kind == "message":
            return send_session_message(WORKER, text, home=self.home, **more)
        connection = AttachConnection(WORKER, home=self.home)
        try:
            return connection.send_and_wait(1, text, **more)
        finally:
            connection.close()


@pytest.mark.parametrize("kind", ["message", "input"])
def test_a_message_that_arrived_isnt_reported_as_failed_when_the_reply_is_late(short_home, kind):
    with Receiver(short_home, slow=1.0) as session:
        sent = session.send(kind, timeout=0.2)
        assert sent["state"] == "queued" and session.got == [("go", sent["id"])]


@pytest.mark.parametrize("kind", ["message", "input"])
@pytest.mark.parametrize("lost", [1, 2])
def test_a_message_that_got_lost_is_sent_once_more_and_then_reported_with_its_id(short_home, monkeypatch, kind, lost):
    left = [lost]
    ask, once = bus._ask, AttachConnection._send_once

    def losing(way, message, *args):
        if message and left[0]:
            left[0] -= 1
            return None
        return way(*args)

    def losing_ask(sock_path, raw, timeout):
        return losing(ask, b'"text"' in raw, sock_path, raw, timeout) or ({"ok": False, "error": "timed out"}, True)

    def losing_once(self, *args):
        if (reply := losing(once, True, self, *args)) is None:
            raise bus._Unconfirmed("no answer; maybe")
        return reply
    monkeypatch.setattr(bus, "_ask", losing_ask)
    monkeypatch.setattr(AttachConnection, "_send_once", losing_once)
    with Receiver(short_home) as session:
        if lost == 1:
            assert session.send(kind)["state"] == "queued" and len(session.got) == 1
            return
        if kind == "message":
            error = session.send(kind, id="m1")["error"]
        else:
            with pytest.raises(OSError) as failed:
                session.send(kind, id="m1")
            error = str(failed.value)
        assert "isn't there now" in error and "with the id m1 is safe" in error and session.got == []
        assert session.send(kind, id="m1")["id"] == "m1" and session.got == [("go", "m1")]


@pytest.mark.parametrize("kind", ["message", "input"])
def test_a_session_that_doesnt_keep_messages_is_sent_them_as_before(short_home, kind):
    with Receiver(short_home, keeps=False) as session:
        [entry] = bus.list_live_sessions(short_home)
        assert protocol.MESSAGE_KEPT not in entry["capabilities"]
        assert "id" not in session.send(kind, id="m1") and session.got == [("go", "")]


# ---------- the tool and the command ----------

def test_the_status_of_a_message_to_a_session_that_isnt_found_is_an_error_not_unknown(live):
    """"unknown" says that the message can be sent again, which a part of a closed session's id can't tell."""
    messages.keep(WORKER, Message("m1", "input", 1, "one"))
    done = CliRunner().invoke(cli, ["send", WORKER[:6], "--status", "m1"])
    assert done.exit_code == 2 and "whole id" in json.loads(done.output)["error"]


@pytest.mark.parametrize("stands, said", [
    ({"state": "done"}, "handled already"),
    ({"state": "dropped", "why": "its task was dismissed"}, "it won't run: its task was dismissed")])
def test_send_to_session_says_when_a_message_it_found_later_is_over(live, monkeypatch, stands, said):
    from code_tools.coordination import sessions as tools

    monkeypatch.setattr(AttachConnection, "send_and_wait", lambda *_a, **_k: {"queued": False, "id": "m1", **stands})

    async def _run():
        async with running(chat_of([], reports_to=BOSS)):
            with with_session_context(BOSS, 1, "/w"):
                assert f"({said})" in await asyncio.to_thread(tools.send_to_session, WORKER, "one")
    asyncio.run(_run())


def test_send_to_session_gives_the_id_or_says_that_it_isnt_kept(live, monkeypatch):
    from code_tools.coordination import sessions as tools

    monkeypatch.setattr(tools, "permit", lambda _action: None)

    async def _run():
        async with running(chat_of([], reports_to=BOSS)):
            with with_session_context(BOSS, 1, "/w"):
                as_worker = await asyncio.to_thread(tools.send_to_session, WORKER, "one")
            with with_session_context(OTHER, 1, "/w"):
                as_other = await asyncio.to_thread(tools.send_to_session, WORKER, "two")
            for said in (as_worker, as_other):
                sent = said.split("message id ")[1].split(".")[0].split(",")[0]
                assert state(sent) in ("queued", "started", "done"), said
    asyncio.run(_run())
    with Receiver(live, keeps=False), with_session_context(OTHER, 1, "/w"):
        assert "not kept on disk: that session runs an older Modulus" in tools.send_to_session(WORKER, "three")


def test_modulus_send_prints_how_a_message_stands_also_for_a_closed_session(live):
    turns = []

    def modulus(*args):
        done = CliRunner().invoke(cli, ["send", *args])
        return done.exit_code, json.loads(done.output)

    async def _run():
        async with running(chat_of(turns)):
            code, sent = await asyncio.to_thread(modulus, WORKER[:6], "one", "--id", "m1")
            assert code == 0 and sent["accepted"] and sent["kept"] and sent["id"] == "m1"
            assert await soon(lambda: state("m1") == "done")
            code, sent = await asyncio.to_thread(modulus, WORKER[:6], "one", "--id", "m1")
            assert code == 0 and sent["duplicate"] and sent["state"] == "done"
            assert await asyncio.to_thread(modulus, WORKER[:6], "--status", "m1") == \
                (0, {"id": "m1", "state": "done", "task": 1})
    asyncio.run(_run())
    assert turns == ["one"]
    assert modulus(WORKER, "--status", "m1") == (0, {"id": "m1", "state": "done", "task": 1})
    assert modulus(WORKER, "--status", "m9") == (1, {"id": "m9", "state": "unknown"})
    assert CliRunner().invoke(cli, ["send", WORKER]).exit_code == 2
    assert CliRunner().invoke(cli, ["send", WORKER, "x", "--id", "a/b"]).exit_code == 2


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
            assert await soon(gate.started.is_set)
            idle = await sending(BOSS, "idle", "m0", "idle")
            assert (idle["priority"], idle["ahead"]) == ("idle", 0)
            for sender, text in ((BOSS, "agent a"), ("", "person"), (BOSS, "agent b")):
                assert "priority" not in await sending(sender, text, text.replace(" ", "-"))
            first = await sending(BOSS, "next 1", "m1", "next")
            # A request isn't taken in by the one that runs, so for it now is next
            second = await sending(BOSS, "next 2", "m2", "now")
            assert [(r["priority"], r["ahead"]) for r in (first, second)] == [("next", 2), ("next", 3)]
            gate.go.set()
            assert await soon(lambda: len(turns) == 7)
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
            assert await soon(lambda: len(turns) == 4)
    asyncio.run(_run())
    assert turns == ["next", "plain", "person", "idle"]


def test_new_keeps_the_priorities(live, person):
    turns, gate = [], Gate()
    chat = chat_of(turns, gate)

    async def _run():
        async with running(chat):
            await sending("", "slow one")
            assert await soon(gate.started.is_set)
            for text, id, priority in (("/new", "c1", ""), ("idle", "m1", "idle"), ("last", "m2", "")):
                await sending("", text, id, priority)
            gate.go.set()
            assert await soon(lambda: len(turns) == 3)
            idle = messages.find(chat.session_id, "m1")
            assert chat.conversation != WORKER and idle is not None and idle.priority == "idle"
    asyncio.run(_run())
    assert turns == ["slow one", "last", "idle"]


def test_a_note_to_a_busy_worker_is_read_at_its_next_step_only_with_now_and_the_reply_says_so(live):
    """A coordinator tells its worker something about the task it's doing."""
    from code_tools.coordination import sessions as tools

    turns, gate = [], Gate()
    chat = chat_of(turns, gate, reports_to=BOSS)

    async def _run():
        async with running(chat):
            task = chat.tasks.tasks[1]
            assert "(started)" in await tool(tools.send_to_session, WORKER, "slow one", priority="now")
            assert await soon(gate.started.is_set)
            said = await tool(tools.send_to_session, WORKER, "after this", priority="next")
            assert "doesn't see it during the current request" in said and "not applied" not in said
            assert "it starts when the current request ends" in await tool(tools.send_to_session, WORKER, "and this")
            assert chat._drain_task_interjections(task) == []
            said = await tool(tools.send_to_session, WORKER, "use tabs", priority="now")
            assert "reads it at its next step" in said
            read = take_notes(chat)
            assert read.startswith(f"[from session {BOSS[:8]}") and read.endswith("use tabs")
            gate.go.set()
            assert await soon(lambda: len(turns) == 3)
    asyncio.run(_run())
    assert turns == ["slow one", "after this", "and this"]


def test_a_running_request_doesnt_take_in_a_message_that_is_for_later(live):
    gate = Gate()
    chat = chat_of([], gate)

    async def _run():
        async with running(chat):
            chat._textual_app._dispatch_text("slow one")
            assert await soon(gate.started.is_set)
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
            stopped.append(state("n1"))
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
            assert await soon(lambda: state("n1") == "done")
    asyncio.run(_run())
    assert len(started) == 1 and runs()[-1]["results"] == [[f"{result}\n\n{noted('use tabs')}"]] and turns == ["go"]


def test_a_note_follows_the_persons_message_and_the_questions_and_waits_until_the_model_has_replied(live, monkeypatch):
    from code_tools.coordination import sessions as tools

    turns, requests, states, heard = [], [], [], []
    question, long = "a question " * 500, "y" * 5000
    asked = [question]

    def work():
        requests.append(getattr(current_request(), "text", None))
        states.append(state("n1"))
        if len(requests) == 1:
            chat.tasks.current.queued.append("and be quick")
            note("use tabs", "n1")
            note(long, "n2")
        return f"step {len(requests)}"

    def reply(saw):
        states.append(state("n1"))
        with with_session_context(OTHER, 1, "/w"):
            states.append("has started on it" in tools.withdraw_message(WORKER, "n1"))
        return tool_call("work")
    model = Model(tool_call("work"), tool_call("work"), reply, "done")
    chat = at_work(turns, model, work, heard=heard)

    async def _run():
        async with running(chat):
            monkeypatch.setattr(chat.reporting, "on_the_way", lambda task: (question, asked.clear) if asked else None)
            chat._textual_app._dispatch_text("go")
            assert await soon(lambda: state("n2") == "done")
    asyncio.run(_run())
    # Both fit in a step, but not in one with the question
    assert model.saw == ["go", "and be quick", f"step 2\n\n{question}\n\n{noted('use tabs')}", f"step 3\n\n{noted(long)}"]
    # Before it was sent, at the step of the person's message, while the model has it, withdrawn then, and once it replied
    assert states == ["unknown", "queued", "queued", True, "started"] and state("n1") == "done"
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

    class Streaming(Model):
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
                assert await soon(lambda: chat.tasks.tasks[1].status == "stopped")
                await asyncio.sleep(0.3)
                assert turns == ["go"] and state("n1") == "queued"
                chat._textual_app._dispatch_text("go on")
            assert await soon(lambda: state("n1") == "done")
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
        if reached.is_set() or state("n1") != "unknown":
            hold()
        note("use tabs", "n1")
        return "worked"
    model = Model(tool_call("work"), tool_call("work") if replied else lambda saw: hold(), lambda saw: hold())
    chat = at_work(turns, model, work)

    async def _run():
        async with running(chat):
            chat._textual_app._dispatch_text("go")
            assert await soon(reached.is_set)
        gate.set()
        await asyncio.to_thread(lambda: chat.tasks.tasks[1].thread.join(5))
        assert state("n1") == ("started" if replied else "queued")
        async with running(chat_of(again)):
            assert await soon(lambda: state("n1") == "done")
    asyncio.run(_run())
    assert turns == ["go"] and again == [noted("use tabs") + (STARTED_BEFORE if replied else "")]


def test_a_priority_or_a_withdrawal_that_an_older_session_doesnt_know_is_reported(live, monkeypatch):
    from code_tools.coordination import sessions as tools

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
    from code_tools.coordination import sessions as tools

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
    from code_tools.coordination import sessions as tools

    from modulus.core.sessions import reports

    turns, gate = [], Gate()
    chat = chat_of(turns, gate, reports_to=BOSS)

    async def _run():
        async with running(chat):
            await sending(BOSS, "slow one", "m1")
            assert await soon(gate.started.is_set)
            await sending(BOSS, "outdated", "m2")
            assert "has started on it" in await tool(tools.withdraw_message, WORKER, "m1")
            refused = await tool(tools.withdraw_message, WORKER, "m2", sender=OTHER)
            assert refused.startswith("Error") and state("m2") == "queued"
            assert "withdrawn, it won't run" in await tool(tools.withdraw_message, WORKER, "m2")
            task = chat.tasks.tasks[1]
            assert not task.queued and state("m2") == "withdrawn"
            assert "outdated" not in [str(text) for text in task.sent] and "outdated" not in chat._from_agents
            gate.go.set()
            assert await soon(lambda: state("m1") == "done")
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
            assert await soon(gate.started.is_set)
            assert {"fix it", "and that"} <= set(chat._from_agents)
            for id in ("m1", "m2"):
                stands = await tool(bus.withdraw_message, WORKER, id, OTHER)
                assert stands["state"] == "withdrawn"
            assert not {"fix it", "and that"} & set(chat._from_agents)
            gate.go.set()
    asyncio.run(_run())


def test_a_command_with_now_is_a_command_also_when_the_worker_is_busy(live):
    from code_tools.coordination import sessions as tools

    gate = Gate()
    chat = chat_of([], gate, reports_to=BOSS)

    async def _run():
        async with running(chat):
            await sending(BOSS, "slow one")
            assert await soon(gate.started.is_set)
            said = await tool(tools.send_to_session, WORKER, "/budget off", priority="now")
            assert "as a request" in said and "next step" not in said and not chat.tasks.tasks[1].queued
            gate.go.set()
    asyncio.run(_run())


def test_a_message_is_withdrawn_from_a_closed_session_and_never_runs(live, person):
    from code_tools.coordination import sessions as tools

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
            assert await soon(lambda: state("m3") == "done")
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
            assert await soon(first.started.is_set)
            first.go.set()
            # The new conversation is at work, so "three" waits in it
            assert await soon(second.started.is_set)
            assert chat.conversation != WORKER and state("m3") == "queued"
            stands = await asyncio.to_thread(bus.withdraw_message, WORKER, "m3")
            assert stands["state"] == state("m3") == "withdrawn"
            second.go.set()
            assert await soon(lambda: state("m2") == "done")
            await asyncio.sleep(0.2)
    asyncio.run(_run())
    assert turns == ["slow one", "slow two"]


def test_withdrawing_a_message_the_person_has_selected_in_the_queue_lets_go_of_it(live, person):
    gate = Gate()
    chat = chat_of([], gate)

    async def _run():
        async with running(chat):
            await sending("", "slow one")
            assert await soon(gate.started.is_set)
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


# ---------- runs that end the session, and what others are told ----------

@pytest.mark.parametrize("kept, conversation", [(True, ""), (True, "cccc77778888"), (False, "")])
def test_the_report_of_a_crash_says_that_the_messages_are_kept_when_there_are_any(live, kept, conversation):
    from modulus.core.sessions import reports

    messages.keep(WORKER, Message("m1", "input", 1, "one", {"session": BOSS}))
    if not kept:
        messages.settle(WORKER, "m1")
    reports.tell_if_died({"session_id": WORKER, "reports_to": BOSS, "pid": 0, "tasks": [{"id": 1, "state": "running"}],
                          **({"conversation": conversation} if conversation else {})})
    [report] = reports.pending(BOSS)
    resumed = f"go on when it's resumed (--resume {conversation or WORKER}): don't send them again"
    assert (resumed in report.text) == kept and report.worker == WORKER


def test_the_messages_of_a_dismissed_task_are_dropped_and_the_coordinator_hears_of_it(live):
    from modulus.core.sessions import reports

    chat = chat_of([], reports_to=BOSS)

    async def _run():
        async with running(chat):
            task = chat.tasks.new("other")
            task.status = "stopped"
            chat._textual_app._busy_tasks.add(task.id)
            chat.deliver_attached_input(task.id, "do it", BOSS, id="m1")
            chat.parallel_command("clear")
            assert messages.status(WORKER, "m1") == {"id": "m1", "state": "dropped", "task": 2,
                                                     "why": "its task was dismissed"}
            assert await soon(lambda: reports.pending(BOSS))
    asyncio.run(_run())
    assert "The queued message \"do it\" won't run: its task was dismissed." in reports.pending(BOSS)[0].text


def test_a_run_that_ends_the_session_each_time_isnt_resumed_for_ever(live, tmp_path):
    from modulus.core.sessions import reports

    resumed, store = [], RunStore(tmp_path, "code")

    def back():
        chat = chat_of([], reports_to=BOSS)
        chat.deployment.run_store = store
        chat.deployment.new_event = lambda node: SimpleNamespace(
            id="new", started=time.time(), cancel=threading.Event(), error=None, response="ok", responded=True, trace=[])
        # The run stays interrupted, as when the session dies again
        chat.deployment.resume = lambda run, _on_event, event: resumed.append(run)
        return chat

    async def start(chat):
        async with running(chat):
            await asyncio.sleep(0.3)

    chat = back()
    store.create("run1", "chat", "one", chat.tasks.tasks[1].session_id).set(status="interrupted")
    for _ in range(MAX_TRIES + 1):
        asyncio.run(start(chat))
        chat = back()
    # The first start was the request itself
    assert resumed == ["run1"] * (MAX_TRIES - 1)

    messages.keep(WORKER, Message("m1", "input", 1, "crash it", {"session": BOSS}))
    messages.start(WORKER, "m1", "run1")
    asyncio.run(start(chat))
    assert state("m1") == "dropped" and len(resumed) == MAX_TRIES - 1
    assert any('The message "crash it" won\'t run' in one.text for one in reports.pending(BOSS))


def test_programs_are_told_how_a_request_ended_without_the_secrets_in_its_answer(live):
    secret = "sk-ant-api03-" + "a1B2" * 12

    async def _run():
        async with running(chat_of([])):
            await asyncio.to_thread(send, f"the key is {secret}", "m1")
            assert await soon(lambda: state("m1") == "done")
            connection = await asyncio.to_thread(AttachConnection, WORKER)
            connection.close()
            [done] = connection.snapshot["finished"]
            assert done["result"].startswith("did the key is") and secret not in json.dumps(done)
    asyncio.run(_run())


def test_deleting_a_session_deletes_its_messages(live):
    from modulus.core.sessions.store import delete_session, record_session

    record_session("code", "/w", WORKER)
    messages.keep(WORKER, Message("m1", "input", 1, "a secret plan"))
    assert delete_session("code", "/w", WORKER) and state("m1") == "unknown"
