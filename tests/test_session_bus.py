# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for the local Unix-socket session bus (Phase G1)."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

from modulus.core import reports, session_bus
from modulus.core.resources.inbox import is_automatic
from modulus.core.resources.runtime.terminal.chat import TerminalChat
from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp
from modulus.core.session_bus import (
    MAX_MESSAGE_BYTES,
    AttachConnection,
    SessionBusServer,
    find_live_session,
    format_session_message,
    list_live_sessions,
    live_dir,
    send_session_message,
)


def make_chat(responder=None) -> TerminalChat:
    agent = SimpleNamespace(llm=SimpleNamespace(get_model=lambda: "fake-model"))
    flow = SimpleNamespace(agent_names=lambda: ["lead"], agents={"lead": agent})
    node_cfg = SimpleNamespace(params={"title": "Test Chat"})

    def _push(node_name, text, session_id=None, on_event=None, cancel=None):
        reply = responder(text) if responder is not None else "ok"
        if on_event is not None:
            on_event({"event": "reply", "text": reply})
        return reply

    deployment = SimpleNamespace(
        name="code",
        root=Path.cwd(),
        memories={},
        flows={"code": flow},
        config=SimpleNamespace(nodes={"chat": node_cfg}),
        info=lambda: {"nodes": [{"name": "chat", "flows": ["code"]}]},
        push=_push,
    )
    console = Console(file=StringIO(), width=100, force_terminal=False)
    return TerminalChat(SimpleNamespace(deployment=deployment), "chat", session_id="sess1", console=console)


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


@pytest.fixture
def short_home() -> Iterator[Path]:
    """Short temp directory so AF_UNIX socket paths stay under macOS's 104-byte limit."""
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="mbus-") as d:
        yield Path(d)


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
    monkeypatch.setattr(session_bus, "_BACKLOG", 1)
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
    monkeypatch.setattr(session_bus, "started_at", lambda pid: pytest.fail("a timeout needs no look at the process"))
    assert [e["session_id"] for e in list_live_sessions(short_home)] == ["busy-sess"]
    assert too_busy.socket_path.exists() and too_busy.registry_path.exists()


@pytest.mark.parametrize("after, alive", [(None, True), (-60, True), (1, True), (60, False)])
def test_a_refusal_is_decided_by_when_the_process_started(short_home, too_busy, monkeypatch, after, alive):
    began = json.loads(too_busy.registry_path.read_text())["started_at"]
    monkeypatch.setattr(session_bus, "_connects", lambda *_: None)
    # None: `ps` doesn't say. It's right to a second only, so one that seems to have started just after is the same
    monkeypatch.setattr(session_bus, "started_at", lambda pid: None if after is None else began + after)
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

    functions_dir = str(Path(__file__).resolve().parents[1] / "modulus" / "templates" / "home" / "functions")
    if functions_dir not in sys.path:
        sys.path.insert(0, functions_dir)
    from code_tools.git_flow import route_rules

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

            for _ in range(100):
                if done.is_set():
                    break
                await asyncio.sleep(0.05)

            assert done.is_set()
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
            for _ in range(100):
                if question_opened.is_set() and chat.tasks.current.questions:
                    break
                await asyncio.sleep(0.05)
            assert chat.tasks.current.questions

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
            for _ in range(100):
                if bus_ran.is_set():
                    break
                await asyncio.sleep(0.05)

            assert question_answer == ["yes"]
            assert bus_ran.is_set()

    asyncio.run(_run())


def test_session_message_waits_for_running_background_task(short_home, monkeypatch):
    """A session message to a running background task must queue, not start a concurrent turn."""
    home = short_home
    monkeypatch.setenv("MODULUS_HOME", str(home))
    ran: list[str] = []

    def reply(text, *args, **kwargs):
        ran.append(text)
        return "ok"

    chat = make_chat(reply)
    chat.session_id = "live-chat-bg"
    t2 = chat.tasks.new("bg work")
    t2.status = "running"

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            res = send_session_message(
                "live-chat-bg",
                "queued while running",
                to_task=t2.id,
                from_info={"session": "peer-2222", "task": 1},
                home=home,
            )
            assert res == {"ok": True, "task": t2.id, "id": res["id"], "state": "queued"}
            await asyncio.sleep(0.2)
            assert ran == []
            assert len(t2.queued) == 1

    asyncio.run(_run())


@pytest.fixture
def before_addresses(monkeypatch):
    """Sessions that say what 0.62 said: to those, /new gives a worker another id."""
    from modulus.core import protocol

    monkeypatch.setattr(protocol, "CAPABILITIES", tuple(c for c in protocol.CAPABILITIES if c != protocol.SESSION_ADDRESS))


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


def test_no_socket_in_legacy_loop_or_api_deployment(short_home, monkeypatch):
    """Legacy TerminalChat.loop() and non-interactive deployments must not create session bus sockets."""
    home = short_home
    monkeypatch.setenv("MODULUS_HOME", str(home))

    chat = make_chat(lambda text, *a, **kw: "ok")
    chat.session_id = "legacy-chat"
    monkeypatch.setattr(chat, "read", lambda: None)
    chat._loop()
    assert list_live_sessions(home=home) == []
    assert not (live_dir(home) / "legacy-chat.sock").exists()


def test_oversized_large_payload_and_sender_sanitization(short_home, monkeypatch):
    """A 512 KB payload returns a clear size-limit error (not Broken pipe) and sender IDs are sanitized."""
    home = short_home
    monkeypatch.setenv("MODULUS_HOME", str(home))
    assert format_session_message({"session": "ab]\n[cd1234", "task": 2}, "hi") == "[from session abcd1234 task #2] hi"

    server = SessionBusServer(
        session_id="big-test",
        deployment="code",
        folder=str(home),
        on_message=lambda to_task, sender, text: 1,
        home=home,
    )
    server.start()
    try:
        res = send_session_message("big-test", "x" * (512 * 1024), home=home)
        assert res["ok"] is False
        assert "byte limit" in res["error"].lower()
    finally:
        server.stop()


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
    from modulus.core.sessions import record_session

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
    import sys

    from modulus.core.resources.human import asking
    from modulus.core.session_bus import with_session_context

    monkeypatch.setenv("MODULUS_HOME", str(short_home))
    monkeypatch.setenv("MODULUS_CWD", str(short_home))

    funcs_dir = str(Path(__file__).resolve().parent.parent / "modulus" / "templates" / "home" / "functions")
    if funcs_dir not in sys.path:
        sys.path.insert(0, funcs_dir)
    from code_tools.sessions import list_sessions, send_to_session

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

                for _ in range(100):
                    if got_second.is_set():
                        break
                    await asyncio.sleep(0.05)

                assert got_second.is_set()
                assert any("[from session aaaa1111 task #1] first ping" in m for m in received_b)
                assert any("[from session aaaa1111 task #1] second ping" in m for m in received_b)

    asyncio.run(_run())


def test_a_coordinator_gives_its_worker_requests_and_is_woken_when_they_finish(short_home, monkeypatch):
    """A session in a pane the coordinator opened takes its messages as requests (fresh ones on asking), and
    watch_session wakes the coordinator when the worker finishes one."""
    import sys

    from modulus.core.resources.inbox import TaskInbox, with_inbox
    from modulus.core.session_bus import with_session_context

    monkeypatch.setenv("MODULUS_HOME", str(short_home))
    monkeypatch.setenv("MODULUS_CWD", str(short_home))
    monkeypatch.delenv("MODULUS_DISABLE_SESSION_BUS", raising=False)
    # Both chats run in this process: the worker's registry entry names this pane, which the coordinator opened
    monkeypatch.setenv("REX_BLOCK", "block:0000-worker-pane")
    funcs_dir = str(Path(__file__).resolve().parent.parent / "modulus" / "templates" / "home" / "functions")
    if funcs_dir not in sys.path:
        sys.path.insert(0, funcs_dir)
    from code_tools import rex as code_rex
    from code_tools.sessions import send_to_session, watch_session
    monkeypatch.setattr(code_rex, "_rex_panes", {"block:0000-worker-pane"})

    worker_got: list[str] = []
    chat_c = make_chat(lambda text, *a, **kw: "ok")
    chat_c.session_id = "cccc11112222"
    chat_w = make_chat(lambda text, *a, **kw: (worker_got.append(text), "task done")[1])
    chat_w.session_id = "wwww33334444"
    woken: list[str] = []
    inbox = TaskInbox(woken.append)

    async def _run():
        app_c = ModulusTerminalApp(chat_c)
        app_w = ModulusTerminalApp(chat_w)
        async with app_c.run_test(size=(100, 30)):
            async with app_w.run_test(size=(100, 30)):
                with with_session_context(chat_c.session_id, 1, str(short_home)), with_inbox(inbox):
                    assert "Watching session wwww3333" in watch_session("wwww")
                    sent = send_to_session("wwww", "Task 3: add /permissions mode", fresh=True)
                    assert "as a request" in sent and "new conversation" in sent
                assert await _wait_for(lambda: worker_got and woken, tries=200)
                # The worker took it as its person's own request, not as data from another session
                assert worker_got == ["Task 3: add /permissions mode"]
                assert any("task #1 finished (done)" in w for w in woken), woken
        inbox.cancel_all(close=True)

    asyncio.run(_run())


def test_a_watch_that_reattaches_late_still_wakes_once_for_what_finished_meanwhile(short_home, monkeypatch,
                                                                                   before_addresses):
    """After /new between sessions of 0.62, a short request can finish before the watch is attached to the new session: the coordinator is
    woken for it all the same, once, and not again for what the worker finished before /new."""
    import sys

    from modulus.core.resources.inbox import TaskInbox, with_inbox
    from modulus.core.session_bus import with_session_context

    monkeypatch.setenv("MODULUS_HOME", str(short_home))
    monkeypatch.setenv("MODULUS_CWD", str(short_home))
    monkeypatch.delenv("MODULUS_DISABLE_SESSION_BUS", raising=False)
    monkeypatch.setenv("REX_BLOCK", "block:0000-worker-pane")
    funcs_dir = str(Path(__file__).resolve().parent.parent / "modulus" / "templates" / "home" / "functions")
    if funcs_dir not in sys.path:
        sys.path.insert(0, funcs_dir)
    from code_tools import rex as code_rex
    from code_tools import sessions as code_sessions
    monkeypatch.setattr(code_rex, "_rex_panes", {"block:0000-worker-pane"})

    reattach = threading.Event()
    find = code_sessions._in_pane

    def late_for_the_watch(block, other_than, wait=5.0, mine=None):
        found = find(block, other_than, wait, mine)
        if mine is not None:
            # Only the watch passes `mine`; the sender goes ahead
            reattach.wait(10)
        return found
    monkeypatch.setattr(code_sessions, "_in_pane", late_for_the_watch)

    chat_c = make_chat(lambda text, *a, **kw: "ok")
    chat_c.session_id = "cccc12123434"
    chat_w = make_chat()
    chat_w.session_id = "wwww12123434"

    def push(_node, text, _session_id=None, _on_event=None, event=None):
        event.response = f"answer to {text}"
    chat_w.deployment.push = push
    woken: list[str] = []
    inbox = TaskInbox(woken.append)

    async def _run():
        app_c = ModulusTerminalApp(chat_c)
        app_w = ModulusTerminalApp(chat_w)
        async with app_c.run_test(size=(100, 30)):
            async with app_w.run_test(size=(100, 30)):
                task = chat_w.tasks.current
                with with_session_context(chat_c.session_id, 1, str(short_home)), with_inbox(inbox):
                    code_sessions.watch_session("wwww")
                    code_sessions.send_to_session("wwww", "first")
                    assert await _wait_for(lambda: len(woken) == 1, tries=200), woken
                    code_sessions.send_to_session("wwww", "second", fresh=True)
                    assert await _wait_for(lambda: task.result == "answer to second", tries=200)
                    reattach.set()
                    assert await _wait_for(lambda: len(woken) == 2, tries=200), woken
                    # Nothing is finished in a new conversation, so reattaching to it wakes no one
                    before = chat_w.conversation
                    app_w._dispatch_text("/new")
                    assert await _wait_for(lambda: chat_w.conversation != before and chat_w._attach_bus()
                                           and chat_w._attach_bus().session_id == chat_w.session_id
                                           and chat_w._attach_bus().attached, tries=200)
                    code_sessions.send_to_session(chat_w.session_id, "third")
                    assert await _wait_for(lambda: len(woken) >= 3, tries=200), woken
        inbox.cancel_all(close=True)

    asyncio.run(_run())
    assert [w.rsplit("answer to ", 1)[-1] for w in woken] == ["first", "second", "third"], woken


def test_a_fresh_request_is_sent_when_new_closes_the_connection_before_confirming(short_home, monkeypatch,
                                                                                  before_addresses):
    """In 0.62, /new ends the session it is sent to, so its confirmation can be lost with the connection: the request still
    goes to the new session in the pane."""
    import sys

    from modulus.core.session_bus import AttachConnection, with_session_context

    monkeypatch.setenv("MODULUS_HOME", str(short_home))
    monkeypatch.setenv("MODULUS_CWD", str(short_home))
    monkeypatch.delenv("MODULUS_DISABLE_SESSION_BUS", raising=False)
    monkeypatch.setenv("REX_BLOCK", "block:0000-worker-pane")
    funcs_dir = str(Path(__file__).resolve().parent.parent / "modulus" / "templates" / "home" / "functions")
    if funcs_dir not in sys.path:
        sys.path.insert(0, funcs_dir)
    from code_tools import rex as code_rex
    from code_tools.sessions import send_to_session
    monkeypatch.setattr(code_rex, "_rex_panes", {"block:0000-worker-pane"})

    confirm = AttachConnection.send_and_wait

    def lost_for_new(self, task, message, *args, **kwargs):
        outcome = confirm(self, task, message, *args, **kwargs)
        if message == "/new":
            raise OSError("the session closed the connection; the message may have been delivered")
        return outcome
    monkeypatch.setattr(AttachConnection, "send_and_wait", lost_for_new)

    worker_got: list[str] = []
    chat_c = make_chat(lambda text, *a, **kw: "ok")
    chat_c.session_id = "cccc99990000"
    chat_w = make_chat(lambda text, *a, **kw: (worker_got.append(text), "task done")[1])
    chat_w.session_id = "wwww99990000"

    async def _run():
        app_c = ModulusTerminalApp(chat_c)
        app_w = ModulusTerminalApp(chat_w)
        async with app_c.run_test(size=(100, 30)):
            async with app_w.run_test(size=(100, 30)):
                with with_session_context(chat_c.session_id, 1, str(short_home)):
                    sent = send_to_session("wwww", "a fresh task", fresh=True)
                    assert "as a request" in sent and "new conversation" in sent, sent
                assert await _wait_for(lambda: worker_got, tries=200)
                assert worker_got == ["a fresh task"]

    asyncio.run(_run())


def test_a_watch_goes_on_after_a_request_that_asked_questions(short_home, monkeypatch):
    """A finished request's event counts the questions it asked (a number, not a list): the watcher reads it
    without failing, and still wakes the coordinator for the worker's next request."""
    import sys

    from modulus.core.resources.inbox import TaskInbox, with_inbox
    from modulus.core.session_bus import with_session_context

    monkeypatch.setenv("MODULUS_HOME", str(short_home))
    monkeypatch.setenv("MODULUS_CWD", str(short_home))
    monkeypatch.delenv("MODULUS_DISABLE_SESSION_BUS", raising=False)
    monkeypatch.setenv("REX_BLOCK", "block:0000-worker-pane")
    funcs_dir = str(Path(__file__).resolve().parent.parent / "modulus" / "templates" / "home" / "functions")
    if funcs_dir not in sys.path:
        sys.path.insert(0, funcs_dir)
    from code_tools import rex as code_rex
    from code_tools.sessions import send_to_session, watch_session
    monkeypatch.setattr(code_rex, "_rex_panes", {"block:0000-worker-pane"})

    worker_got: list[str] = []
    chat_c = make_chat(lambda text, *a, **kw: "ok")
    chat_c.session_id = "cccc55556666"
    chat_w = make_chat(lambda text, *a, **kw: (worker_got.append(text), "task done")[1])
    chat_w.session_id = "wwww77778888"
    publish = chat_w._publish_task_done
    chat_w._publish_task_done = lambda task, **kw: publish(task, **{**kw, "questions": 2})
    woken: list[str] = []
    inbox = TaskInbox(woken.append)

    def finished() -> int:
        return sum("finished (done)" in w for w in woken)

    async def _run():
        app_c = ModulusTerminalApp(chat_c)
        app_w = ModulusTerminalApp(chat_w)
        async with app_c.run_test(size=(100, 30)):
            async with app_w.run_test(size=(100, 30)):
                with with_session_context(chat_c.session_id, 1, str(short_home)), with_inbox(inbox):
                    watch_session("wwww")
                    send_to_session("wwww", "first task")
                    assert await _wait_for(lambda: finished() >= 1, tries=200), woken
                    send_to_session("wwww", "second task")
                    assert await _wait_for(lambda: finished() >= 2, tries=200), woken
                assert worker_got == ["first task", "second task"]
                assert not any("closed" in w for w in woken), woken
        inbox.cancel_all(close=True)

    asyncio.run(_run())


def test_sessions_command_marks_live_sessions(short_home, monkeypatch):
    """/sessions marks currently running sessions with [live]."""
    from modulus.core.sessions import record_session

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


# --- attach stream (read-only mirror) ---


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
        assert _wait_until(lambda: server.attached == 2)
        server.publish({"type": "event", "task": 1, "event": {"event": "reply", "text": "hi"}})
        assert next(a.messages())["event"] == {"event": "reply", "text": "hi"}
        assert next(b.messages())["task"] == 1
        # detaching one client leaves the session and the other client alone
        a.close()
        assert _wait_until(lambda: server.attached == 1)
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
        assert _wait_until(lambda: server.attached == 1)
        start = time.monotonic()
        for i in range(2000):
            server.publish({"type": "line", "task": 1, "ansi": "x" * 5000})
        assert time.monotonic() - start < 2.0
        assert _wait_until(lambda: server.attached == 0)
        conn.close()
    finally:
        server.stop()


def _serving() -> list[threading.Thread]:
    """The threads that each serve one connection to the `att-1234` session."""
    return [t for t in threading.enumerate() if t.name == "session-bus-req-att-1234"]


def test_what_a_viewer_sent_before_it_left_is_handled_when_a_send_to_it_fails(short_home: Path, monkeypatch):
    monkeypatch.setattr("modulus.core.session_bus._DRAIN_SECONDS", 60, raising=False)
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
        _wait_until(lambda: not _serving(), timeout=0.3)
        go_on.set()
        assert _wait_until(lambda: not _serving(), timeout=30)
        assert got == ["first", "second", "third"]
        assert server.attached == 0
    finally:
        go_on.set()
        server.stop()


def test_a_viewer_that_stays_but_stops_reading_is_let_go_while_its_message_is_still_handled(short_home: Path, monkeypatch):
    monkeypatch.setattr("modulus.core.session_bus._DRAIN_SECONDS", 0.1, raising=False)
    monkeypatch.setattr("modulus.core.session_bus._CLIENT_TIMEOUT_SECONDS", 0.5)     # how long a send may block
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
        assert _wait_until(lambda: server.attached == 0 and not _serving(), timeout=30)
        assert not go_on.is_set()
    finally:
        go_on.set()
        conn.close()
        server.stop()


def test_session_end_closes_clients_with_message(short_home: Path):
    server = _attach_server(short_home)
    conn = AttachConnection("att-1234", home=short_home)
    assert _wait_until(lambda: server.attached == 1)
    server.stop()
    last = list(conn.messages())[-1]
    assert last["type"] == "closed" and "ended" in last["message"]
    conn.close()


def test_find_live_session_by_prefix(short_home: Path):
    server = _attach_server(short_home)
    try:
        entry, _ = find_live_session("att-", home=short_home)
        assert entry is not None and entry["session_id"] == "att-1234"
        assert find_live_session("zzz", home=short_home)[0] is None
    finally:
        server.stop()


def test_chat_attach_snapshot_renders_transcript():
    chat = make_chat()
    task = chat.tasks.current
    task.transcript.append("a line")
    snap = chat.attach_snapshot()
    assert snap["focused"] == task.id
    assert snap["transcript"] == ["a line"]
    assert snap["tasks"][0]["id"] == task.id


def _attach_live(chat, home, monkeypatch, sid):
    monkeypatch.setenv("MODULUS_HOME", str(home))
    monkeypatch.delenv("MODULUS_DISABLE_SESSION_BUS", raising=False)
    chat.session_id = sid


def _wait_for(pred, tries=100):
    async def _w():
        for _ in range(tries):
            if pred():
                return True
            await asyncio.sleep(0.05)
        return False
    return _w()


@pytest.mark.parametrize("command", [
    "PATH=/opt/tools:$PATH scripts/check.sh", 'touch "$(basename x.txt)"', "touch x.txt",
])
def test_an_answer_for_the_session_given_from_outside_is_remembered(repo, short_home, monkeypatch, command):
    """`modulus answer <session> <id> "yes, for this session"`: the same command isn't asked about again."""
    from modulus.cli.commands.attach import answer_question
    from modulus.cli.commands.init import HOME_TEMPLATE
    from modulus.core.build import load_function
    approve = load_function(f"{HOME_TEMPLATE}/functions/code._approve")
    monkeypatch.setenv("CODE_APPROVALS", "ask")
    monkeypatch.setenv("MODULUS_CWD", str(repo))
    got: list[str | None] = []

    def responder(text: str) -> str:
        got.append(approve(command))
        return "ok"
    chat = make_chat(responder)
    _attach_live(chat, short_home, monkeypatch, "live-approve")

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            task = chat.tasks.current
            app._dispatch_text("go")
            assert await _wait_for(lambda: task.questions)
            code = await asyncio.to_thread(answer_question, "live-approve", task.questions[0]["id"],
                                           "yes, for this session")
            assert code == 0
            assert await _wait_for(lambda: got and not app._focused_task_busy())
            app._dispatch_text("again")
            assert await _wait_for(lambda: len(got) == 2 or task.questions)
            asked_again = bool(task.questions)
            app._cancel_all_questions()
            assert not asked_again, "asked about the same command again"

    asyncio.run(_run())
    assert got == [None, None]


@pytest.mark.parametrize("said", ["2", "yes, for this session: messages to session 0123abcd"])
def test_a_choice_with_what_it_covers_given_from_outside_is_that_choice(repo, short_home, monkeypatch, said):
    from modulus.cli.commands.attach import answer_question
    from modulus.cli.commands.init import HOME_TEMPLATE
    from modulus.core.build import load_function
    permit = load_function(f"{HOME_TEMPLATE}/functions/code.permit")
    from code_tools.sessions import message_action
    monkeypatch.setenv("CODE_APPROVALS", "ask")
    monkeypatch.setenv("MODULUS_CWD", str(repo))
    got: list[str | None] = []

    def responder(text: str) -> str:
        got.append(permit(message_action("session", "0123abcd", "session 0123abcd", "/work", text)))
        return "ok"
    chat = make_chat(responder)
    _attach_live(chat, short_home, monkeypatch, "live-choice")

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            task = chat.tasks.current
            app._dispatch_text("go")
            assert await _wait_for(lambda: task.questions)
            assert await asyncio.to_thread(answer_question, "live-choice", task.questions[0]["id"], said) == 0
            assert await _wait_for(lambda: got and not app._focused_task_busy())
            app._dispatch_text("again")
            assert await _wait_for(lambda: len(got) == 2 or task.questions)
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
    _attach_live(chat, short_home, monkeypatch, "live-chat-race")

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            for order in ("attached_first", "local_first"):
                answers.clear()
                opened.clear()
                app._dispatch_text("go")
                assert await _wait_for(lambda: chat.tasks.current.questions)
                conn = AttachConnection("live-chat-race", home=short_home)
                try:
                    qs = conn.snapshot["questions"]
                    assert len(qs) == 1
                    qid = qs[0]["id"]
                    if order == "attached_first":
                        conn.answer(qid, "a")
                        assert await _wait_for(lambda: answers)
                        assert app._resolve_pending_question("b") is False
                    else:
                        assert app._resolve_pending_question("b") is True
                        conn.answer(qid, "a")
                        res = next(m for m in conn.messages() if m.get("type") == "answer_result")
                        assert res["accepted"] is False
                finally:
                    conn.close()
                assert await _wait_for(lambda: answers)
                assert answers == ["a" if order == "attached_first" else "b"]
                assert not chat.tasks.current.questions
                assert await _wait_for(lambda: chat.tasks.current.status != "running")

    asyncio.run(_run())


def test_attached_input_is_own_input_with_marker(short_home: Path, monkeypatch: pytest.MonkeyPatch):
    seen: list[str] = []
    chat = make_chat(responder=lambda t: (seen.append(t), "ok")[1])
    _attach_live(chat, short_home, monkeypatch, "live-chat-input")
    calls: list[object] = []
    monkeypatch.setattr(chat, "deliver_session_message",
                        lambda *a, **k: calls.append(a), raising=False)

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            conn = AttachConnection("live-chat-input", home=short_home)
            try:
                conn.send_input(1, "hello from afar")
                assert await _wait_for(lambda: seen)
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
    _attach_live(chat, short_home, monkeypatch, "live-chat-cmds")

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
    _attach_live(chat, home, monkeypatch, sid)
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
                assert await _wait_for(lambda: any("Active profile" in str(o) for o in chat.tasks.current.transcript))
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
                assert await _wait_for(lambda: chat.tasks.current.questions, tries=40)
            finally:
                os.write(keyboard, b"\x03")
            assert chat.deliver_attached_input(1, "hello") == {"queued": True}
            choices = chat.tasks.current.questions[0]["choices"]
            assert app._resolve_pending_question(next(c for c in choices if c.startswith("claude  ")))
            assert await _wait_for(lambda: seen)
            assert seen == [("hello", "claude")]

    asyncio.run(_run())


def test_a_message_queued_behind_a_resumed_run_starts_when_it_ends(short_home: Path, monkeypatch):
    seen: list[str] = []
    chat = make_chat(responder=lambda t: (seen.append(t), "ok")[1])
    _attach_live(chat, short_home, monkeypatch, "live-chat-resumed")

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
            assert await _wait_for(lambda: seen, tries=40)
            assert seen == ["hello"] and not task.queued

    asyncio.run(_run())


def test_a_sent_message_waits_for_its_own_request_instead_of_joining_the_running_one():
    from modulus.core.resources.runtime.terminal.textual_app import AttachedText

    # A running request takes in what the person types meanwhile, but a message from `modulus send` or an attached
    # viewer is a request of its own: taken in, it could land in an agent that can't act on it and be lost
    chat = make_chat(responder=lambda t: "ok")
    task = chat.tasks.current
    task.queued.extend(["also check the docs", AttachedText("Next task: add /permissions mode")])
    assert chat._drain_task_interjections(task) == ["also check the docs"]
    assert list(task.queued) == ["Next task: add /permissions mode"]


def test_a_stopped_task_keeps_its_queued_messages(short_home: Path, monkeypatch):
    seen: list[str] = []
    chat = make_chat(responder=lambda t: (seen.append(t), "ok")[1])
    _attach_live(chat, short_home, monkeypatch, "live-chat-kept")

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
    _attach_live(chat, short_home, monkeypatch, "live-chat-stop")

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            app._dispatch_text("work")
            assert await _wait_for(started.is_set)
            task = chat.tasks.current
            conn = AttachConnection("live-chat-stop", home=short_home)
            try:
                conn.send_input(task.id, f"/parallel stop #{task.id}")
                assert await _wait_for(lambda: task.status == "stopped")
            finally:
                conn.close()
                release.set()
            assert not task.queued

    asyncio.run(_run())


def test_unscoped_ask_is_reported_under_its_task(short_home: Path, monkeypatch: pytest.MonkeyPatch):
    chat = make_chat()
    _attach_live(chat, short_home, monkeypatch, "live-chat-unscoped")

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
                assert await _wait_for(asked["done"].is_set)
                assert app._resolve_pending_question("local") is False
            finally:
                conn.close()
            assert asked["answer"] == "remote"

    asyncio.run(_run())
