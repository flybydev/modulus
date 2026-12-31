# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for viewers attached to a running session: what they see, and what they may send."""

from __future__ import annotations

import asyncio
import os
import socket
import stat
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from code_tools.coordination.sending import message_action

from modulus.core.resources.inbox import is_automatic
from modulus.core.sessions.bus import MAX_MESSAGE_BYTES, AttachConnection, live_dir
from modulus.core.sessions.server import SessionBusServer
from modulus.terminal.chat import TerminalChat
from modulus.terminal.screen.textual_app import ModulusTerminalApp
from tests.support.sessions import attach_live, make_chat
from tests.support.tool_parts import code
from tests.support.waiting import happened, wait_for


def _attach_server(home: Path, **kw) -> SessionBusServer:
    server = SessionBusServer(
        session_id="att-1234", deployment="code", folder=str(home), on_message=lambda *a: 1,
        tasks=[{"id": 1, "title": "main"}], home=home,
        snapshot=lambda: {"tasks": [{"id": 1, "title": "main", "status": "idle"}], "focused": 1,
                          "transcript": ["hello"]}, **kw)
    server.start()
    return server


def test_attach_snapshot_and_live_events_for_several_clients(short_home: Path):
    server = _attach_server(short_home)
    try:
        a = AttachConnection("att-1234", home=short_home)
        b = AttachConnection("att-1234", home=short_home)
        assert a.snapshot["session_id"] == "att-1234"
        assert a.snapshot["folder"] == str(short_home)
        assert a.snapshot["transcript"] == ["hello"]
        assert a.snapshot["tasks"][0]["status"] == "idle"
        assert happened(lambda: server.attached == 2)
        server.publish({"type": "event", "task": 1, "event": {"event": "reply", "text": "hi"}})
        assert next(a.messages())["event"] == {"event": "reply", "text": "hi"}
        assert next(b.messages())["task"] == 1
        # detaching one client leaves the session and the other client alone
        a.close()
        assert happened(lambda: server.attached == 1)
        server.publish({"type": "tasks", "tasks": []})
        assert next(b.messages())["type"] == "tasks"
        b.close()
    finally:
        server.stop()


def test_attach_socket_is_owner_only_and_oversize_is_refused(short_home: Path):
    server = _attach_server(short_home)
    try:
        path = live_dir(short_home) / "att-1234.sock"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        s = socket.socket(socket.AF_UNIX)
        s.connect(str(path))
        s.sendall(b'{"attach": true, "pad": "' + b"x" * (MAX_MESSAGE_BYTES + 10) + b'"}\n')
        reply = b""
        try:
            while b"\n" not in reply:
                chunk = s.recv(4096)
                if not chunk:
                    break
                reply += chunk
        except OSError:
            pass
        s.close()
        assert b'"snapshot"' not in reply
        assert server.attached == 0
    finally:
        server.stop()


def test_slow_client_is_dropped_without_blocking_publish(short_home: Path):
    server = _attach_server(short_home, attach_queue_size=4)
    try:
        conn = AttachConnection("att-1234", home=short_home)  # never reads
        assert happened(lambda: server.attached == 1)
        start = time.monotonic()
        for i in range(2000):
            server.publish({"type": "line", "task": 1, "ansi": "x" * 5000})
        assert time.monotonic() - start < 2.0
        assert happened(lambda: server.attached == 0)
        conn.close()
    finally:
        server.stop()


def _serving() -> list[threading.Thread]:
    """The threads that each serve one connection to the `att-1234` session."""
    return [t for t in threading.enumerate() if t.name == "session-bus-req-att-1234"]


def test_what_a_viewer_sent_before_it_left_is_handled_when_a_send_to_it_fails(short_home: Path, monkeypatch):
    monkeypatch.setattr("modulus.core.sessions.server._DRAIN_SECONDS", 60, raising=False)
    got: list[str] = []
    reading, go_on, failed = threading.Event(), threading.Event(), threading.Event()

    def on_input(_task: int, text: str, **_from) -> None:
        got.append(text)
        if text == "first":
            reading.set()
            go_on.wait(60)

    server = _attach_server(short_home, on_input=on_input)
    real_send = server._send
    monkeypatch.setattr(server, "_send", lambda conn, raw: real_send(conn, raw) or failed.set() or False)
    try:
        conn = AttachConnection("att-1234", home=short_home)
        conn.send_input(1, "first")
        assert reading.wait(30)
        # The reader is busy with the first, so these are still on their way when the viewer leaves
        conn.send_input(1, "second")
        conn.send_input(1, "third")
        conn.close()
        server.publish({"type": "tasks", "tasks": []})
        assert failed.wait(30)
        # A server that closes the connection at once has done so by the end of this wait
        happened(lambda: not _serving(), timeout=0.3)
        go_on.set()
        assert happened(lambda: not _serving(), timeout=30)
        assert got == ["first", "second", "third"]
        assert server.attached == 0
    finally:
        go_on.set()
        server.stop()


def test_a_viewer_that_stays_but_stops_reading_is_let_go_while_its_message_is_still_handled(short_home: Path, monkeypatch):
    monkeypatch.setattr("modulus.core.sessions.server._DRAIN_SECONDS", 0.1, raising=False)
    monkeypatch.setattr("modulus.core.sessions.server._CLIENT_TIMEOUT_SECONDS", 0.5)     # how long a send may block
    reading, go_on = threading.Event(), threading.Event()

    def on_input(_task: int, _text: str, **_from) -> None:
        reading.set()
        go_on.wait(60)

    server = _attach_server(short_home, on_input=on_input)
    conn = AttachConnection("att-1234", home=short_home, timeout=30)
    try:
        conn.send_input(1, "takes long")
        assert reading.wait(30)
        for _ in range(100):
            server.publish({"type": "line", "task": 1, "ansi": "x" * 50_000})
        assert happened(lambda: server.attached == 0 and not _serving(), timeout=30)
        assert not go_on.is_set()
    finally:
        go_on.set()
        conn.close()
        server.stop()


def test_session_end_closes_clients_with_message(short_home: Path):
    server = _attach_server(short_home)
    conn = AttachConnection("att-1234", home=short_home)
    assert happened(lambda: server.attached == 1)
    server.stop()
    last = list(conn.messages())[-1]
    assert last["type"] == "closed" and "ended" in last["message"]
    conn.close()


def test_chat_attach_snapshot_renders_transcript():
    chat = make_chat()
    task = chat.tasks.current
    task.transcript.append("a line")
    snap = chat.attach_snapshot()
    assert snap["focused"] == task.id
    assert snap["transcript"] == ["a line"]
    assert snap["tasks"][0]["id"] == task.id


@pytest.mark.parametrize("command", [
    "PATH=/opt/tools:$PATH scripts/check.sh", 'touch "$(basename x.txt)"', "touch x.txt",
])
def test_an_answer_for_the_session_given_from_outside_is_remembered(repo, short_home, monkeypatch, command):
    """`modulus answer <session> <id> "yes, for this session"`: the same command isn't asked about again."""
    from modulus.cli.commands.attach import answer_question
    approve = code("_approve")
    monkeypatch.setenv("CODE_APPROVALS", "ask")
    monkeypatch.setenv("MODULUS_CWD", str(repo))
    got: list[str | None] = []

    def responder(text: str) -> str:
        got.append(approve(command))
        return "ok"
    chat = make_chat(responder)
    attach_live(chat, short_home, monkeypatch, "live-approve")

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            task = chat.tasks.current
            app._dispatch_text("go")
            assert await wait_for(lambda: task.questions)
            code = await asyncio.to_thread(answer_question, "live-approve", task.questions[0]["id"],
                                           "yes, for this session")
            assert code == 0
            assert await wait_for(lambda: got and not app._focused_task_busy())
            app._dispatch_text("again")
            assert await wait_for(lambda: len(got) == 2 or task.questions)
            asked_again = bool(task.questions)
            app._cancel_all_questions()
            assert not asked_again, "asked about the same command again"

    asyncio.run(_run())
    assert got == [None, None]


@pytest.mark.parametrize("said", ["2", "yes, for this session: messages to session 0123abcd"])
def test_a_choice_with_what_it_covers_given_from_outside_is_that_choice(repo, short_home, monkeypatch, said):
    from modulus.cli.commands.attach import answer_question
    permit = code("permit")
    monkeypatch.setenv("CODE_APPROVALS", "ask")
    monkeypatch.setenv("MODULUS_CWD", str(repo))
    got: list[str | None] = []

    def responder(text: str) -> str:
        got.append(permit(message_action("session", "0123abcd", "session 0123abcd", "/work", text)))
        return "ok"
    chat = make_chat(responder)
    attach_live(chat, short_home, monkeypatch, "live-choice")

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            task = chat.tasks.current
            app._dispatch_text("go")
            assert await wait_for(lambda: task.questions)
            assert await asyncio.to_thread(answer_question, "live-choice", task.questions[0]["id"], said) == 0
            assert await wait_for(lambda: got and not app._focused_task_busy())
            app._dispatch_text("again")
            assert await wait_for(lambda: len(got) == 2 or task.questions)
            asked_again = bool(task.questions)
            app._cancel_all_questions()
            assert not asked_again, "asked about the same session again"

    asyncio.run(_run())
    assert got == [None, None]


def test_attached_question_race_both_orders(short_home: Path, monkeypatch: pytest.MonkeyPatch):
    from modulus.core.resources.human import ask_user

    answers: list[str] = []
    opened = threading.Event()

    def responder(text: str) -> str:
        opened.set()
        answers.append(ask_user("Pick", ["a", "b"]))
        return "done"

    chat = make_chat(responder=responder)
    attach_live(chat, short_home, monkeypatch, "live-chat-race")

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            for order in ("attached_first", "local_first"):
                answers.clear()
                opened.clear()
                app._dispatch_text("go")
                assert await wait_for(lambda: chat.tasks.current.questions)
                conn = AttachConnection("live-chat-race", home=short_home)
                try:
                    qs = conn.snapshot["questions"]
                    assert len(qs) == 1
                    qid = qs[0]["id"]
                    if order == "attached_first":
                        conn.answer(qid, "a")
                        assert await wait_for(lambda: answers)
                        assert app._resolve_pending_question("b") is False
                    else:
                        assert app._resolve_pending_question("b") is True
                        conn.answer(qid, "a")
                        res = next(m for m in conn.messages() if m.get("type") == "answer_result")
                        assert res["accepted"] is False
                finally:
                    conn.close()
                assert await wait_for(lambda: answers)
                assert answers == ["a" if order == "attached_first" else "b"]
                assert not chat.tasks.current.questions
                assert await wait_for(lambda: chat.tasks.current.status != "running")

    asyncio.run(_run())


def test_attached_input_is_own_input_with_marker(short_home: Path, monkeypatch: pytest.MonkeyPatch):
    seen: list[str] = []
    chat = make_chat(responder=lambda t: (seen.append(t), "ok")[1])
    attach_live(chat, short_home, monkeypatch, "live-chat-input")
    calls: list[object] = []
    monkeypatch.setattr(chat, "deliver_session_message",
                        lambda *a, **k: calls.append(a), raising=False)

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            conn = AttachConnection("live-chat-input", home=short_home)
            try:
                conn.send_input(1, "hello from afar")
                assert await wait_for(lambda: seen)
            finally:
                conn.close()
            assert seen == ["hello from afar"]
            assert not is_automatic(seen[0])
            lines = [str(o) for o in chat.tasks.current.transcript]
            assert any("> hello from afar" in ln and "[attached]" in ln for ln in lines)
            assert calls == []

    asyncio.run(_run())


def test_attached_input_allows_only_listed_commands(short_home: Path, monkeypatch: pytest.MonkeyPatch):
    chat = make_chat()
    attach_live(chat, short_home, monkeypatch, "live-chat-cmds")

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            for bad in ("/quit", "/exit", "!ls", "/model x"):
                with pytest.raises(ValueError):
                    chat.deliver_attached_input(1, bad)
            with pytest.raises(ValueError):
                chat.deliver_attached_input(99, "hi")
            conn = AttachConnection("live-chat-cmds", home=short_home)
            try:
                conn.send_input(1, "/quit")
                msg = None
                for m in conn.messages():
                    if m.get("type") == "error":
                        msg = m
                        break
                assert msg and "not allowed" in msg["error"]
            finally:
                conn.close()

    asyncio.run(_run())


class _Profiles:
    """A chat source with profiles, as LiveDeployment has them."""

    def __init__(self, deployment) -> None:
        self.deployment = deployment
        self.profile: str | None = "claude_code"

    def profiles(self):
        return {"claude": {"PROVIDER": "anthropic"}, "claude_code": {"PROVIDER": "claude_code"}}

    def set_profile(self, name):
        self.profile = name
        return {"ok": True}


@pytest.fixture
def keyboard(monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    """The chat's terminal, for code that reads keys from it: what's written to this end is typed there."""
    pty = pytest.importorskip("pty")
    typed, terminal = pty.openpty()
    with os.fdopen(terminal, "r", closefd=False) as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        yield typed
    os.close(typed)
    os.close(terminal)


def _profile_chat(home: Path, monkeypatch: pytest.MonkeyPatch, sid: str, responder=None) -> TerminalChat:
    """An idle chat in a real terminal, on the claude_code profile."""
    chat = make_chat(responder=responder)
    chat.source = _Profiles(chat.deployment)
    chat.interactive = True
    attach_live(chat, home, monkeypatch, sid)
    return chat


def test_a_sent_profile_command_is_confirmed_by_an_idle_chat(short_home: Path, monkeypatch, keyboard: int):
    chat = _profile_chat(short_home, monkeypatch, "live-chat-profile")

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            conn = AttachConnection("live-chat-profile", home=short_home)
            try:
                done = await asyncio.to_thread(conn.send_and_wait, 1, "/profile", 2.0)
            finally:
                os.write(keyboard, b"\x03")      # ends a menu left reading the terminal
                conn.close()
            assert done["queued"] is False
            assert "Active profile: claude_code" in done["output"] and "claude" in done["output"]

    asyncio.run(_run())


def test_keys_typed_after_a_sent_profile_command_do_not_switch_the_profile(short_home: Path, monkeypatch, keyboard: int):
    chat = _profile_chat(short_home, monkeypatch, "live-chat-keys")

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            conn = AttachConnection("live-chat-keys", home=short_home)
            try:
                conn.send_input(1, "/profile")
                assert await wait_for(lambda: any("Active profile" in str(o) for o in chat.tasks.current.transcript))
                await asyncio.sleep(0.2)
                os.write(keyboard, b"j\r")       # down, enter in a menu
                await asyncio.sleep(0.3)
            finally:
                conn.close()
            assert chat.source.profile == "claude_code"

    asyncio.run(_run())


def test_a_typed_profile_command_asks_on_a_card_and_then_runs_what_was_sent_meanwhile(
        short_home: Path, monkeypatch, keyboard: int):
    seen: list[tuple[str, str | None]] = []
    chat = _profile_chat(short_home, monkeypatch, "live-chat-card",
                         responder=lambda t: (seen.append((t, chat.source.profile)), "ok")[1])

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            app._dispatch_text("/profile")
            try:
                assert await wait_for(lambda: chat.tasks.current.questions, tries=40)
            finally:
                os.write(keyboard, b"\x03")
            assert chat.deliver_attached_input(1, "hello") == {"queued": True}
            choices = chat.tasks.current.questions[0]["choices"]
            assert app._resolve_pending_question(next(c for c in choices if c.startswith("claude  ")))
            assert await wait_for(lambda: seen)
            assert seen == [("hello", "claude")]

    asyncio.run(_run())


def test_a_message_queued_behind_a_resumed_run_starts_when_it_ends(short_home: Path, monkeypatch):
    seen: list[str] = []
    chat = make_chat(responder=lambda t: (seen.append(t), "ok")[1])
    attach_live(chat, short_home, monkeypatch, "live-chat-resumed")

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            # A run resumed at startup has its own worker, which leaves the queue alone when it ends
            release = threading.Event()
            task = chat.tasks.current
            task.status = "running"
            task.thread = threading.Thread(target=release.wait, args=(10,), daemon=True)
            task.thread.start()
            assert chat.deliver_attached_input(1, "hello") == {"queued": True}
            await asyncio.sleep(0.3)
            assert seen == []
            task.status = "done"
            release.set()
            assert await wait_for(lambda: seen, tries=40)
            assert seen == ["hello"] and not task.queued

    asyncio.run(_run())


def test_a_stopped_task_keeps_its_queued_messages(short_home: Path, monkeypatch):
    seen: list[str] = []
    chat = make_chat(responder=lambda t: (seen.append(t), "ok")[1])
    attach_live(chat, short_home, monkeypatch, "live-chat-kept")

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            task = chat.tasks.current
            task.status = "stopped"
            task.queued.append("later")
            await asyncio.sleep(0.4)
            assert seen == [] and list(task.queued) == ["later"]

    asyncio.run(_run())


def test_attached_stop_command_acts_on_busy_task(short_home: Path, monkeypatch: pytest.MonkeyPatch):
    release = threading.Event()
    started = threading.Event()

    def responder(text: str) -> str:
        started.set()
        release.wait(10)
        return "ok"

    chat = make_chat(responder=responder)
    attach_live(chat, short_home, monkeypatch, "live-chat-stop")

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            app._dispatch_text("work")
            assert await wait_for(started.is_set)
            task = chat.tasks.current
            conn = AttachConnection("live-chat-stop", home=short_home)
            try:
                conn.send_input(task.id, f"/parallel stop #{task.id}")
                assert await wait_for(lambda: task.status == "stopped")
            finally:
                conn.close()
                release.set()
            assert not task.queued

    asyncio.run(_run())


def test_unscoped_ask_is_reported_under_its_task(short_home: Path, monkeypatch: pytest.MonkeyPatch):
    chat = make_chat()
    attach_live(chat, short_home, monkeypatch, "live-chat-unscoped")

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            asked = {"question": "q?", "choices": None, "answer": None, "done": threading.Event()}
            app.request_user_answer(asked)
            assert asked["task_id"] == chat.tasks.current.id
            conn = AttachConnection("live-chat-unscoped", home=short_home)
            try:
                qs = conn.snapshot["questions"]
                assert [q["task_id"] for q in qs] == [chat.tasks.current.id]
                conn.answer(asked["id"], "remote")
                assert await wait_for(asked["done"].is_set)
                assert app._resolve_pending_question("local") is False
            finally:
                conn.close()
            assert asked["answer"] == "remote"

    asyncio.run(_run())
