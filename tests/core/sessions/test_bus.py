# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for the local Unix-socket session bus."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
import threading
import uuid
from pathlib import Path
from typing import Any

import pytest
from code_tools.coordination import rex
from code_tools.coordination.sending import send_to_session
from code_tools.coordination.sessions import list_sessions, watch_session
from code_tools.routing import route_rules

from modulus.core.resources.inbox import is_automatic
from modulus.core.sessions import bus, reports
from modulus.core.sessions.bus import (
    MAX_MESSAGE_BYTES,
    format_session_message,
    list_live_sessions,
    live_dir,
    send_session_message,
)
from modulus.core.sessions.server import SessionBusServer
from modulus.terminal.screen.textual_app import ModulusTerminalApp
from tests.support.sessions import BOSS, WORKER, both, chat_as, make_chat
from tests.support.waiting import wait_for


def test_session_bus_permissions_listing_and_cleanup(short_home: Path):
    home = short_home
    received: list[tuple[int | None, dict[str, Any] | None, str]] = []

    def on_msg(to_task, sender, text):
        received.append((to_task, sender, text))
        return 1 if to_task is None else to_task

    server = SessionBusServer(
        session_id="sess-abcd1234",
        deployment="code",
        folder=str(home),
        on_message=on_msg,
        tasks=[{"id": 1, "title": "main"}],
        home=home,
    )
    server.start()
    try:
        ldir = live_dir(home)
        assert stat.S_IMODE(ldir.stat().st_mode) == 0o700
        assert stat.S_IMODE(server.socket_path.stat().st_mode) == 0o600
        assert server.registry_path.exists()

        sessions = list_live_sessions(home)
        assert len(sessions) == 1
        assert sessions[0]["session_id"] == "sess-abcd1234"
        assert sessions[0]["deployment"] == "code"
        assert sessions[0]["pid"] == os.getpid()
        assert sessions[0]["tasks"] == [{"id": 1, "title": "main"}]

        res = send_session_message(
            "sess-abcd1234",
            "hello from peer",
            from_info={"session": "peer-9999", "task": 2, "folder": "/tmp/peer"},
            home=home,
        )
        assert res == {"ok": True, "task": 1}
        assert len(received) == 1
        assert received[0][0] is None
        assert received[0][2] == "hello from peer"
    finally:
        server.stop()

    assert not server.socket_path.exists()
    assert not server.registry_path.exists()
    assert list_live_sessions(home) == []


def test_session_bus_rejects_bad_task_and_oversized_messages(short_home: Path):
    home = short_home
    assert format_session_message({"session": "ab]\n[cd1234", "task": 2}, "hi") == "[from session abcd1234 task #2] hi"

    def on_msg(to_task, sender, text):
        target = 1 if to_task is None else to_task
        if target != 1:
            raise ValueError(f"unknown task #{target}")
        return target

    server = SessionBusServer(
        session_id="sess-reject",
        deployment="code",
        folder=str(home),
        on_message=on_msg,
        home=home,
    )
    server.start()
    try:
        res_bad = send_session_message("sess-reject", "hi", to_task=99, home=home)
        assert res_bad["ok"] is False
        assert "unknown task #99" in res_bad["error"]

        big_text = "x" * (MAX_MESSAGE_BYTES + 1024)
        res_big = send_session_message("sess-reject", big_text, home=home)
        assert res_big["ok"] is False
        assert "too large" in res_big["error"] or "exceeds" in res_big["error"]
        # One far too large is refused in the same words, not as a broken pipe
        res_huge = send_session_message("sess-reject", "x" * (512 * 1024), home=home)
        assert res_huge["ok"] is False and "byte limit" in res_huge["error"].lower()

        # Also test sending oversized raw bytes directly over the socket
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(2.0)
            conn.connect(str(server.socket_path))
            conn.sendall(b"a" * (MAX_MESSAGE_BYTES + 50) + b"\n")
            reply = json.loads(conn.recv(4096).decode("utf-8").strip())
            assert reply["ok"] is False
            assert "too large" in reply["error"] or "exceeds" in reply["error"]
    finally:
        server.stop()


def test_session_bus_cleans_stale_entries_on_list(tmp_path: Path):
    home = tmp_path / "home"
    ldir = live_dir(home)
    ldir.mkdir(parents=True, exist_ok=True)
    os.chmod(ldir, 0o700)

    # 1. Dead PID entry
    dead_meta = ldir / "dead-sess.json"
    dead_sock = ldir / "dead-sess.sock"
    dead_meta.write_text(json.dumps({"session_id": "dead-sess", "pid": 999999999}))
    dead_sock.touch()

    # 2. Live PID (ours) but socket refuses connection (plain file / unbound)
    refuse_meta = ldir / "refuse-sess.json"
    refuse_sock = ldir / "refuse-sess.sock"
    refuse_meta.write_text(json.dumps({"session_id": "refuse-sess", "pid": os.getpid()}))
    refuse_sock.touch()

    assert list_live_sessions(home) == []
    assert not dead_meta.exists()
    assert not dead_sock.exists()
    assert not refuse_meta.exists()
    assert not refuse_sock.exists()


@pytest.fixture
def too_busy(short_home, monkeypatch):
    """A session whose queue of connections is full, as on a machine too loaded for it to take them."""
    monkeypatch.setattr("modulus.core.sessions.server._BACKLOG", 1)
    monkeypatch.setattr(SessionBusServer, "_serve", lambda self: None)
    server = SessionBusServer(session_id="busy-sess", deployment="code", folder="/", on_message=lambda *_: 1,
                              home=short_home, reports_to="boss-sess")
    server.start()
    waiting = []
    for _ in range(8):
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(0.1)
        waiting.append(conn)
        try:
            conn.connect(str(server.socket_path))
        except OSError:
            break       # full: refused on macOS, not now or a timeout on Linux
    else:
        pytest.fail("the queue never got full")
    yield server
    for conn in waiting:
        conn.close()
    server.stop()


def test_a_session_too_busy_to_answer_isnt_gone(short_home, too_busy):
    assert [e["session_id"] for e in list_live_sessions(short_home)] == ["busy-sess"]
    assert reports.workers_by_task("boss-sess", short_home) and reports.job_open("boss-sess", home=short_home)
    assert too_busy.socket_path.exists() and too_busy.registry_path.exists()


def test_a_session_whose_pid_another_process_has_by_now_is_gone(short_home, too_busy):
    """It crashed a while ago, and its pid went to a process that started later: this one."""
    entry = json.loads(too_busy.registry_path.read_text())
    left = SessionBusServer(session_id="dead-sess", deployment="code", folder="/", on_message=lambda *_: 1,
                            home=short_home)
    left.start()
    assert left._sock is not None
    left._sock.close()          # the file stays, and refuses
    left.registry_path.write_text(json.dumps({**entry, "session_id": "dead-sess", "socket": str(left.socket_path),
                                              "started_at": 1000.0, "tasks": [{"id": 1, "state": "running"}]}))
    assert "dead-sess" not in [e["session_id"] for e in list_live_sessions(short_home)]
    assert not left.registry_path.exists()
    assert [r.worker for r in reports.pending("boss-sess", short_home)] == ["dead-sess"]


@pytest.mark.parametrize("error", [TimeoutError(), BlockingIOError()])
def test_a_session_whose_socket_times_out_isnt_gone(short_home, too_busy, monkeypatch, error):
    """As Linux says it, also when its process can't be told from another one's."""
    def connect(self, address):
        raise error
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(bus, "started_at", lambda pid: pytest.fail("a timeout needs no look at the process"))
    assert [e["session_id"] for e in list_live_sessions(short_home)] == ["busy-sess"]
    assert too_busy.socket_path.exists() and too_busy.registry_path.exists()


@pytest.mark.parametrize("after, alive", [(None, True), (-60, True), (1, True), (60, False)])
def test_a_refusal_is_decided_by_when_the_process_started(short_home, too_busy, monkeypatch, after, alive):
    began = json.loads(too_busy.registry_path.read_text())["started_at"]
    monkeypatch.setattr(bus, "_connects", lambda *_: None)
    # None: `ps` doesn't say. It's right to a second only, so one that seems to have started just after is the same
    monkeypatch.setattr(bus, "started_at", lambda pid: None if after is None else began + after)
    assert [e["session_id"] for e in list_live_sessions(short_home)] == (["busy-sess"] if alive else [])
    assert too_busy.registry_path.exists() is alive


def test_a_session_whose_files_an_older_one_removed_can_be_reached_again(short_home):
    server = SessionBusServer(session_id="busy-sess", deployment="code", folder="/", on_message=lambda *_: 7,
                              home=short_home)
    server.start()
    try:
        server.socket_path.unlink()
        server.registry_path.unlink()
        server.update_tasks([{"id": 1, "title": ""}])
        assert [e["session_id"] for e in list_live_sessions(short_home)] == ["busy-sess"]
        assert send_session_message("busy-sess", "hi", home=short_home) == {"ok": True, "task": 7}
    finally:
        server.stop()
    server.update_tasks([{"id": 1, "title": "late"}])
    assert not server.socket_path.exists() and not server.registry_path.exists()


def test_a_socket_that_was_just_made_isnt_taken_for_one_left_behind(short_home):
    live_dir(short_home).mkdir(parents=True)
    fresh, old = (live_dir(short_home) / f"{name}.sock" for name in ("fresh", "old"))
    for path in (fresh, old):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as made:
            made.bind(str(path))        # not listening yet
    os.utime(old, (1000, 1000))
    list_live_sessions(short_home)
    assert fresh.exists() and not old.exists()


def test_session_message_prefix_is_automatic_and_routes_to_lead():
    msg = format_session_message({"session": "abcdef123456", "task": 2}, "build finished")
    assert msg.startswith("[from session abcdef12 task #2]")
    assert is_automatic(msg)

    routed = json.loads(route_rules(msg))
    assert routed["route"] == "task"


def test_textual_chat_delivers_session_message_to_right_task_and_cleans_up(
    short_home: Path, monkeypatch: pytest.MonkeyPatch
):
    home = short_home
    monkeypatch.setenv("MODULUS_HOME", str(home))
    monkeypatch.delenv("MODULUS_DISABLE_SESSION_BUS", raising=False)

    seen_inputs: list[str] = []
    done = threading.Event()

    def responder(text: str) -> str:
        seen_inputs.append(text)
        if "hello task 2" in text:
            done.set()
        return f"ack: {text}"

    chat = make_chat(responder=responder)
    chat.session_id = "live-chat-1234"
    t2 = chat.tasks.new()
    t2.title = "worker"

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            sessions = list_live_sessions(home)
            assert any(s["session_id"] == "live-chat-1234" for s in sessions)

            # Bad task number is rejected
            res_bad = send_session_message("live-chat-1234", "nope", to_task=77, home=home)
            assert res_bad["ok"] is False
            assert "unknown task #77" in res_bad["error"]

            # Valid message to task 2 lands and runs when idle
            res = send_session_message(
                "live-chat-1234",
                "hello task 2",
                to_task=t2.id,
                from_info={"session": "peer-5678", "task": 1},
                home=home,
            )
            assert res == {"ok": True, "task": t2.id, "id": res["id"], "state": "queued"}

            assert await wait_for(done.is_set)
            assert any("[from session peer-567 task #1]" in s and "hello task 2" in s for s in seen_inputs)

        # After unmount / quit, socket and registry entry are removed
        assert list_live_sessions(home) == []
        assert not (live_dir(home) / "live-chat-1234.sock").exists()
        assert not (live_dir(home) / "live-chat-1234.json").exists()

    asyncio.run(_run())


def test_session_message_waits_while_question_is_open(
    short_home: Path, monkeypatch: pytest.MonkeyPatch
):
    home = short_home
    monkeypatch.setenv("MODULUS_HOME", str(home))
    monkeypatch.delenv("MODULUS_DISABLE_SESSION_BUS", raising=False)

    from modulus.core.resources.human import ask_user

    question_opened = threading.Event()
    question_answer: list[str] = []
    bus_ran = threading.Event()
    seen_inputs: list[str] = []

    def responder(text: str) -> str:
        seen_inputs.append(text)
        if text == "ask me":
            question_opened.set()
            ans = ask_user("Pick one", ["yes", "no"])
            question_answer.append(ans)
            return f"got {ans}"
        if "from peer" in text:
            bus_ran.set()
        return f"ack: {text}"

    chat = make_chat(responder=responder)
    chat.session_id = "live-chat-ask"

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            # Start a turn that opens a question
            app._dispatch_text("ask me")
            assert await wait_for(lambda: question_opened.is_set() and chat.tasks.current.questions)

            # Send a session message while the question is open
            res = send_session_message(
                "live-chat-ask",
                "from peer",
                to_task=1,
                from_info={"session": "peer-1111", "task": 1},
                home=home,
            )
            assert res == {"ok": True, "task": 1, "id": res["id"], "state": "queued"}

            # Give the tick loop time to run — the message must NOT answer the question or run yet
            await asyncio.sleep(0.25)
            assert chat.tasks.current.questions
            assert question_answer == []
            assert not bus_ran.is_set()

            # Answer the question via the UI
            await pilot.press("1", "enter")
            assert await wait_for(bus_ran.is_set)
            assert question_answer == ["yes"]

    asyncio.run(_run())


def test_registry_updates_task_titles_and_new_keeps_the_session(short_home, monkeypatch):
    """list_live_sessions() reflects /rename title updates, and /new changes the conversation there, not the session_id."""
    home = short_home
    monkeypatch.setenv("MODULUS_HOME", str(home))
    chat = make_chat(lambda text, *a, **kw: "ok")
    chat.session_id = "live-chat-titles"

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            chat.rename_command("my renamed task")
            live = list_live_sessions(home=home)
            assert len(live) == 1
            assert live[0]["tasks"][0]["title"] == "my renamed task"

            before = live[0]["conversation"]
            chat.handle("/new")
            live_after = list_live_sessions(home=home)
            assert [s["session_id"] for s in live_after] == [chat.session_id] == ["live-chat-titles"]
            assert live_after[0]["conversation"] == chat.conversation != before == "live-chat-titles"

    asyncio.run(_run())


def test_session_message_respects_automatic_cap(short_home, monkeypatch):
    """Once automatic turns are capped, session messages return an error instead of ok=True."""
    home = short_home
    monkeypatch.setenv("MODULUS_HOME", str(home))
    chat = make_chat(lambda text, *a, **kw: "ok")
    chat.session_id = "live-chat-cap"
    t1 = chat.tasks.tasks.get(1)
    assert t1 is not None
    inbox = chat._ensure_task_inbox(t1)
    inbox.max_turns_per_hour = 1
    inbox.record_auto_turn(0.0)

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            res = send_session_message(
                "live-chat-cap",
                "should be capped",
                to_task=1,
                from_info={"session": "peer-3333", "task": 1},
                home=home,
            )
            assert res["ok"] is False
            assert "paused" in res["error"].lower()

    asyncio.run(_run())


def test_no_socket_for_piped_input_or_api_deployment(short_home, monkeypatch):
    """Legacy TerminalChat.loop() and non-interactive deployments must not create session bus sockets."""
    home = short_home
    monkeypatch.setenv("MODULUS_HOME", str(home))

    chat = make_chat(lambda text, *a, **kw: "ok")
    chat.session_id = "legacy-chat"
    monkeypatch.setattr(chat, "read", lambda: None)
    chat._loop()
    assert list_live_sessions(home=home) == []
    assert not (live_dir(home) / "legacy-chat.sock").exists()


def test_long_home_path_falls_back_to_short_socket_dir(tmp_path):
    """When MODULUS_HOME makes the socket path exceed AF_UNIX limits, fall back to /tmp/modulus-<uid>/."""
    long_home = tmp_path / ("a" * 50) / ("b" * 50)
    long_home.mkdir(parents=True)
    received: list[tuple[int | None, dict | None, str]] = []

    def on_msg(to_task, sender, text):
        received.append((to_task, sender, text))
        return 1

    sid = f"longpath-{uuid.uuid4().hex[:12]}"   # the folder is shared with other test runs
    server = SessionBusServer(
        session_id=sid,
        deployment="code",
        folder=str(tmp_path),
        on_message=on_msg,
        home=long_home,
    )
    assert server._use_short_dir is True
    assert str(server.socket_path).startswith(f"/tmp/modulus-{os.getuid()}/")
    server.start()
    try:
        assert stat.S_IMODE(os.lstat(server.socket_path.parent).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(server.socket_path).st_mode) == 0o600
        assert server.registry_path.parent == live_dir(long_home)
        live = list_live_sessions(home=long_home)
        assert [s["session_id"] for s in live] == [sid]
        assert live[0]["socket"] == str(server.socket_path)
        res = send_session_message(sid, "via short dir", home=long_home)
        assert res == {"ok": True, "task": 1}
        assert received == [(None, {}, "via short dir")]
    finally:
        server.stop()
    assert not server.socket_path.exists()
    assert not server.registry_path.exists()


def test_sessions_with_the_same_id_in_two_long_homes_keep_their_own_sockets(tmp_path):
    """Both sockets go in /tmp/modulus-<uid>/, where one session must not replace the other's or take it along."""
    sid = f"twohomes-{uuid.uuid4().hex[:12]}"
    homes = [tmp_path / name / ("a" * 90) for name in ("one", "two")]
    first, second = (SessionBusServer(session_id=sid, deployment="code", folder="/", home=home,
                                      on_message=lambda *_, task=task: task) for task, home in enumerate(homes, 1))
    first.start()
    try:
        second.start()
        try:
            assert send_session_message(sid, "hi", home=homes[0]) == {"ok": True, "task": 1}
            assert send_session_message(sid, "hi", home=homes[1]) == {"ok": True, "task": 2}
        finally:
            second.stop()
        assert [s["session_id"] for s in list_live_sessions(home=homes[0])] == [sid]
        assert list_live_sessions(home=homes[1]) == []
    finally:
        first.stop()


def test_start_session_bus_prints_warning_on_oserror(short_home, monkeypatch):
    """If SessionBusServer.start() fails with OSError, _start_session_bus prints a warning."""
    monkeypatch.setenv("MODULUS_HOME", str(short_home))
    printed: list[str] = []

    chat = make_chat(lambda text, *a, **kw: "ok")
    chat.session_id = "warn-chat-1"
    orig_print = chat.console.print
    chat.console.print = lambda obj, *a, **kw: (printed.append(str(obj)), orig_print(obj, *a, **kw))

    def boom(self):
        raise OSError("bind failed")

    monkeypatch.setattr(SessionBusServer, "start", boom)

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            assert app._session_bus is None
            for obj in chat.tasks.current.transcript:
                printed.append(str(obj))

    asyncio.run(_run())
    assert any("[modulus] warning: session messaging unavailable: bind failed" in line for line in printed)


def test_sessions_switch_keeps_the_session_and_dismiss_syncs_tasks(short_home, monkeypatch):
    """/sessions <n> shows the conversation switched to in the registry, under the same session_id, and dismissing a task updates the registry."""
    from modulus.core.sessions.store import record_session

    monkeypatch.setenv("MODULUS_HOME", str(short_home))
    ws = str(short_home)
    monkeypatch.setenv("MODULUS_CWD", ws)
    chat = make_chat(lambda text, *a, **kw: "ok")
    chat.session_id = "sess-a111"
    record_session(chat.deployment.name, ws, "sess-a111", snippet="first")
    record_session(chat.deployment.name, ws, "sess-b222", snippet="second")
    t2 = chat.tasks.new("extra task")
    t2.status = "done"

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            # Dismiss task 2 via _dismiss_selected_task and check registry tasks updated
            chat._selected_task = t2.id
            chat._dismiss_selected_task()
            live = list_live_sessions(home=short_home)
            assert [t["id"] for t in live[0]["tasks"]] == [1]

            # Switch to sess-b222 via /sessions
            chat.handle("/sessions sess-b222")
            assert chat.conversation == "sess-b222"
            live_after = list_live_sessions(home=short_home)
            assert [(s["session_id"], s["conversation"]) for s in live_after] == [("sess-a111", "sess-b222")]

    asyncio.run(_run())


def test_session_tools_end_to_end_and_approval_once_per_target(short_home, monkeypatch):
    """Two chats exchange a message through list_sessions and send_to_session; approval is asked once."""

    from modulus.core.resources.human import asking
    from modulus.core.sessions.bus import with_session_context

    monkeypatch.setenv("MODULUS_HOME", str(short_home))
    monkeypatch.setenv("MODULUS_CWD", str(short_home))

    received_b: list[str] = []
    got_second = threading.Event()

    def reply_b(text, *args, **kwargs):
        received_b.append(text)
        if len(received_b) >= 2:
            got_second.set()
        return "ack"

    chat_a = make_chat(lambda text, *a, **kw: "ok")
    chat_a.session_id = "aaaa11112222"
    chat_b = make_chat(reply_b)
    chat_b.session_id = "bbbb33334444"

    questions_asked: list[str] = []

    offered: list[list[str]] = []

    def fake_ask(q, choices=None):
        questions_asked.append(q)
        offered.append(choices)
        return "yes, for this session"

    async def _run():
        app_a = ModulusTerminalApp(chat_a)
        app_b = ModulusTerminalApp(chat_b)
        async with app_a.run_test(size=(100, 30)):
            async with app_b.run_test(size=(100, 30)):
                with with_session_context(chat_a.session_id, 1, str(short_home)):
                    listing = list_sessions()
                    assert "aaaa1111 (this session)" in listing
                    assert "bbbb3333" in listing

                    # Refuses to message itself
                    self_err = send_to_session("aaaa", "hi self")
                    assert "Error:" in self_err and "itself" in self_err

                    # Unknown prefix
                    unk_err = send_to_session("zzzz", "hi nobody")
                    assert "Error:" in unk_err and "no live session" in unk_err

                    # First send asks for approval once
                    with asking(fake_ask):
                        r1 = send_to_session("bbbb", "first ping")
                        assert "Sent message to session bbbb3333 task #1" in r1
                        assert len(questions_asked) == 1
                        assert "Send a message to session bbbb3333 in" in questions_asked[0]
                        assert "first ping" in questions_asked[0]
                        covers = "messages to session bbbb3333"
                        assert offered == [["yes", f"yes, for this session: {covers}",
                                            f"yes, always in this workspace: {covers}", "no",
                                            f"yes, always in every project: {covers}"]]

                        # Second send to same target does NOT ask again
                        r2 = send_to_session("bbbb", "second ping")
                        assert "Sent message to session bbbb3333 task #1" in r2
                        assert len(questions_asked) == 1

                assert await wait_for(got_second.is_set)
                assert any("[from session aaaa1111 task #1] first ping" in m for m in received_b)
                assert any("[from session aaaa1111 task #1] second ping" in m for m in received_b)

    asyncio.run(_run())


@pytest.fixture
def worker_pane(short_home, monkeypatch):
    """Both chats run in this process: the worker's registry entry names this pane, which the coordinator opened."""
    monkeypatch.setenv("MODULUS_HOME", str(short_home))
    monkeypatch.setenv("MODULUS_CWD", str(short_home))
    monkeypatch.delenv("MODULUS_DISABLE_SESSION_BUS", raising=False)
    monkeypatch.setenv("REX_BLOCK", "block:0000-worker-pane")
    monkeypatch.setattr(rex, "rex_panes", {"block:0000-worker-pane"})
    return short_home


def test_a_coordinator_gives_its_worker_requests_and_is_woken_when_they_finish(worker_pane):
    """A session in a pane the coordinator opened takes its messages as requests (fresh ones on asking), and
    watch_session wakes the coordinator when the worker finishes one."""

    from modulus.core.resources.inbox import TaskInbox, with_inbox
    from modulus.core.sessions.bus import with_session_context

    worker_got: list[str] = []
    chat_c = chat_as(BOSS)
    chat_w = chat_as(WORKER, responder=lambda text: (worker_got.append(text), "task done")[1])
    woken: list[str] = []
    inbox = TaskInbox(woken.append)

    async def _run():
        async with both(chat_w, chat_c):
            with with_session_context(chat_c.session_id, 1, str(worker_pane)), with_inbox(inbox):
                assert "Watching session wwww3333" in watch_session("wwww")
                sent = send_to_session("wwww", "Task 3: add /permissions mode", fresh=True)
                assert "as a request" in sent and "new conversation" in sent
            assert await wait_for(lambda: worker_got and woken)
            # The worker took it as its person's own request, not as data from another session
            assert worker_got == ["Task 3: add /permissions mode"]
            assert any("task #1 finished (done)" in w for w in woken), woken
        inbox.cancel_all(close=True)

    asyncio.run(_run())


def test_a_watch_goes_on_after_a_request_that_asked_questions(worker_pane):
    """A finished request's event counts the questions it asked (a number, not a list): the watcher reads it
    without failing, and still wakes the coordinator for the worker's next request."""

    from modulus.core.resources.inbox import TaskInbox, with_inbox
    from modulus.core.sessions.bus import with_session_context

    worker_got: list[str] = []
    chat_c = chat_as(BOSS)
    chat_w = chat_as(WORKER, responder=lambda text: (worker_got.append(text), "task done")[1])
    publish = chat_w._publish_task_done
    chat_w._publish_task_done = lambda task, **kw: publish(task, **{**kw, "questions": 2})
    woken: list[str] = []
    inbox = TaskInbox(woken.append)

    def finished() -> int:
        return sum("finished (done)" in w for w in woken)

    async def _run():
        async with both(chat_w, chat_c):
            with with_session_context(chat_c.session_id, 1, str(worker_pane)), with_inbox(inbox):
                watch_session("wwww")
                send_to_session("wwww", "first task")
                assert await wait_for(lambda: finished() >= 1), woken
                send_to_session("wwww", "second task")
                assert await wait_for(lambda: finished() >= 2), woken
            assert worker_got == ["first task", "second task"]
            assert not any("closed" in w for w in woken), woken
        inbox.cancel_all(close=True)

    asyncio.run(_run())


def test_sessions_command_marks_live_sessions(short_home, monkeypatch):
    """/sessions marks currently running sessions with [live]."""
    from modulus.core.sessions.store import record_session

    monkeypatch.setenv("MODULUS_HOME", str(short_home))
    ws = str(short_home)
    monkeypatch.setenv("MODULUS_CWD", ws)
    printed: list[str] = []

    chat = make_chat(lambda text, *a, **kw: "ok")
    chat.session_id = "live-mark-1"
    record_session(chat.deployment.name, ws, "live-mark-1", snippet="active")
    record_session(chat.deployment.name, ws, "dead-mark-2", snippet="stopped")
    orig_print = chat.console.print
    chat.console.print = lambda obj, *a, **kw: (printed.append(str(obj)), orig_print(obj, *a, **kw))

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            chat.handle("/sessions")
            for obj in chat.tasks.current.transcript:
                printed.append(str(obj))

    asyncio.run(_run())
    live_line = next(line for line in printed if "live-mark-1" in line)
    dead_line = next(line for line in printed if "dead-mark-2" in line)
    assert "[live]" in live_line
    assert "[live]" not in dead_line
