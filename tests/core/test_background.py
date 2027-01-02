# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a task has in the background (shells and monitors): the description, the lines that say a monitor ended,
and the session snapshot and its events."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from code_tools.coordination.sessions import list_sessions, watch_session

from modulus.core.crash import list_crashes
from modulus.core.resources.background import Background, background_of, stop_one
from modulus.core.resources.inbox import TaskInbox, with_inbox
from modulus.core.sessions.bus import AttachConnection
from modulus.terminal.screen.textual_app import ModulusTerminalApp
from tests.support.background import collect, in_a_chat
from tests.support.python_process import run_python
from tests.support.sessions import first_task_transcript, make_chat
from tests.support.waiting import happened, wait_for

# ---------- shells ----------


def test_a_background_command_is_a_shell_until_it_exits(shell, inbox, tmp_path):
    command = "echo started; while [ ! -f go ]; do sleep 0.05; done; exit 3"
    before = time.time()
    with with_inbox(inbox):
        shell.run_command(command, background=True)
    [found] = background_of(inbox).shells
    row = found.row()
    assert (row["command"], row["status"], row["code"]) == (command, "running", None)
    assert before <= row["since"] <= time.time()
    assert "started" in Path(row["log"]).read_text() and found.tail(1) == "started\n"
    assert background_of(inbox).shell_count == 1

    (tmp_path / "go").touch()
    assert happened(lambda: background_of(inbox).shell_count == 0)
    row = background_of(inbox).shells[0].row()
    assert (row["status"], row["code"]) == ("exited", 3)


@pytest.mark.parametrize("how", ["stop_process", "the shell's own stop"])
def test_a_stopped_command_leaves_the_live_count(shell, inbox, how):
    with with_inbox(inbox):
        shell.run_command("sleep 60", background=True)
    [found] = background_of(inbox).shells
    if how == "stop_process":
        shell.stop_process(found.id)
    else:
        found.stop()
    assert background_of(inbox).shell_count == 0
    assert found.row()["status"] == "exited"
    assert found.id not in shell.background_processes


def test_a_command_that_survives_a_stop_is_kept_and_can_be_stopped_again(shell, inbox, monkeypatch):
    with with_inbox(inbox):
        shell.run_command("sleep 60", background=True)
    [found] = background_of(inbox).shells

    def refused(_group: int, _signal: int) -> None:
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(shell.os, "killpg", refused)
        assert stop_one(background_of(inbox), "shell", found.id) == f"{found.id} is still running: it could not be stopped"
    # Where stop_process and the end of the session look for it
    assert found.live and found.id in shell.background_processes

    assert stop_one(background_of(inbox), "shell", found.id) == f"stopped {found.id}"
    assert not found.live and found.id not in shell.background_processes


def test_a_command_moved_to_the_background_when_it_went_quiet_is_a_shell_too(shell, inbox):
    import subprocess

    process = subprocess.Popen(["sleep", "60"], start_new_session=True)
    reader = threading.Thread(target=lambda: None)
    reader.start()
    with with_inbox(inbox):
        pid = shell._keep_in_background(
            "make all", SimpleNamespace(process=process, output=["compiling\n"], elapsed=30.0, reader=reader))
    [found] = background_of(inbox).shells
    assert (found.id, found.command, found.live, found.tail(5)) == (pid, "make all", True, "compiling\n")
    assert time.time() - found.since >= 30


# ---------- monitors ----------


def test_a_wakeup_is_a_monitor_with_its_note_and_interval_and_its_last_firing(shell, inbox):
    before = time.time()
    with with_inbox(inbox):
        shell.schedule_wakeup(0.2, "check the build", every=60)
    [monitor] = background_of(inbox).monitors
    assert monitor.kind == "wakeup" and monitor.last_event is None and monitor.live
    assert monitor.watches["note"] == "check the build" and monitor.watches["every"] == 60
    assert before <= monitor.since <= time.time()
    assert happened(lambda: background_of(inbox).monitors[0].last_event)
    [monitor] = background_of(inbox).monitors
    assert monitor.live and monitor.last_event["what"] == "woke the task"
    assert monitor.last_event["at"] >= monitor.since


def test_exit_and_output_watches_are_monitors_of_their_command(shell, inbox, tmp_path):
    with with_inbox(inbox):
        shell.run_command("while [ ! -f go ]; do sleep 0.05; done; echo server ready; while [ ! -f end ]; do sleep 0.05; "
                          "done", background=True, notify=True, notify_on="ready")
    pid = background_of(inbox).shells[0].id
    on_exit, on_output = background_of(inbox).monitors
    assert (on_exit.kind, on_output.kind) == ("process_exit", "process_output")
    assert on_exit.watches["process"] == on_output.watches["process"] == pid
    assert on_output.watches["pattern"] == "ready" and "pattern" not in on_exit.watches
    assert on_exit.last_event is None and on_output.last_event is None

    (tmp_path / "go").touch()
    assert happened(lambda: background_of(inbox).monitors[1].last_event)
    assert background_of(inbox).monitors[1].last_event["what"] == "matched: server ready"
    assert background_of(inbox).monitor_count == 2

    (tmp_path / "end").touch()
    assert happened(lambda: background_of(inbox).monitor_count == 0)
    on_exit, on_output = background_of(inbox).monitors
    assert on_exit.last_event["what"] == "exited with code 0"
    assert on_exit.ended["reason"] == on_output.ended["reason"] == "its command exited with code 0"


def test_stopping_a_monitored_command_ends_its_monitors_with_the_reason(shell):
    ended: list[str] = []
    inbox = TaskInbox(lambda _text: None, on_end=lambda m: ended.append(f"{m.name}: {m.ended['reason']}"))
    with with_inbox(inbox):
        shell.run_command("sleep 60", background=True, notify=True, notify_on="ready")
    pid = background_of(inbox).shells[0].id
    shell.stop_process(pid)
    assert ended == [f"watch on {pid}: its command was stopped", f"watch on {pid} for /ready/: its command was stopped"]
    assert background_of(inbox).monitor_count == 0


def test_a_helper_or_the_claude_listener_is_not_a_monitor(inbox):
    inbox.register(lambda: None, kind="helper", label="h1 (explore)")
    inbox.register(lambda: None, kind="claude_peer", label="listener")
    assert background_of(inbox) == Background()


def test_a_monitor_stopped_by_the_person_stays_listed_until_the_conversation_ends(inbox):
    watcher = inbox.schedule_wakeup(60, "later")
    [monitor] = inbox.monitors()
    monitor.stop()
    [monitor] = inbox.monitors()
    assert (monitor.id, monitor.live, monitor.ended["reason"]) == (watcher, False, "stopped")
    inbox.cancel_all()
    assert inbox.monitors() == []


# ---------- a monitor that ends says so ----------


def _watched_and_watching(live_home, scenario) -> None:
    """Run scenario(watching chat, watched app) with the first chat's task watching the second's session."""
    watched = make_chat()
    watched.session_id = "04fb6fc5aaaa"
    chat = make_chat()
    chat.session_id = "cccc11112222"

    async def both(chat, _app) -> None:
        app = ModulusTerminalApp(watched)
        async with app.run_test(size=(100, 30)):
            with with_inbox(chat.tasks.current.inbox):
                assert "Watching session 04fb6fc5" in watch_session("04fb")
            await scenario(chat, app)

    in_a_chat(both, chat)


def test_a_session_watch_shows_what_it_saw_and_says_when_the_session_closed(live_home):
    async def scenario(chat, watched_app) -> None:
        [monitor] = chat.background().monitors
        assert (monitor.kind, monitor.watches, monitor.last_event) == ("session", {"session": "04fb6fc5aaaa"}, None)
        watched_app._dispatch_text("go")
        assert await wait_for(lambda: chat.background().monitors[0].last_event)
        assert "task #1 finished (done)" in chat.background().monitors[0].last_event["what"]

        watched_app._stop_session_bus()
        assert await wait_for(lambda: chat.background().monitor_count == 0)
        assert await wait_for(lambda: "watch on 04fb6fc5 ended: its session closed" in first_task_transcript(chat))
        chat.handle("/watchers")
        listed = first_task_transcript(chat).rsplit("Task #1", 1)[1]
        assert "watch on 04fb6fc5 ended" in listed and "its session closed" in listed

    _watched_and_watching(live_home, scenario)


def test_a_session_watch_whose_thread_fails_says_the_error_and_wakes_the_task(live_home, monkeypatch):
    go = threading.Event()

    def broken(_conn):
        go.wait(10)
        raise TypeError("'int' object is not iterable")
        yield

    monkeypatch.setattr(AttachConnection, "messages", broken)

    async def scenario(chat, _watched_app) -> None:
        woken: list[str] = []
        chat._deliver_automatic = lambda _task, text: woken.append(text)
        go.set()
        ended = "watch on 04fb6fc5 ended: TypeError: 'int' object is not iterable"
        assert await wait_for(lambda: ended in first_task_transcript(chat) and woken), first_task_transcript(chat)
        assert woken[0].startswith(f"[automatic] {ended}")
        [monitor] = chat.background().monitors
        assert not monitor.live and monitor.ended["reason"] == "TypeError: 'int' object is not iterable"
        assert list_crashes()[0]["exception_message"] == "'int' object is not iterable"

    _watched_and_watching(live_home, scenario)


def test_an_output_watch_that_fails_wakes_the_task_and_the_output_is_still_read(shell, monkeypatch, tmp_path):
    def broken(_self, _batch):
        raise RuntimeError("no such batch")

    monkeypatch.setattr(shell.PatternWatch, "_deliver", broken)
    woken: list[str] = []
    inbox = TaskInbox(woken.append)
    with with_inbox(inbox):
        shell.run_command("while [ ! -f go ]; do sleep 0.05; done; echo ready; echo after", background=True,
                          notify_on="ready")
    [running] = inbox.shells()
    (tmp_path / "go").touch()
    assert happened(lambda: woken and not running.live)
    assert woken[0].startswith(f"[automatic] watch on {running.id} for /ready/ ended: RuntimeError: no such batch")
    assert len(woken) == 1
    assert happened(lambda: running.tail(2) == "ready\nafter\n")
    assert inbox.monitors()[0].ended["reason"] == "RuntimeError: no such batch"


@pytest.mark.parametrize("every", [60, 0])
def test_a_wakeup_that_cannot_reach_the_task_is_listed_with_the_error(every):
    def broken(_text: str) -> None:
        raise RuntimeError("the queue is gone")

    inbox = TaskInbox(broken)
    inbox.schedule_wakeup(0.05, "check the build", every=every)
    assert happened(lambda: inbox.monitors()[0].ended)
    assert inbox.monitors()[0].ended["reason"] == "RuntimeError: the queue is gone"
    # The crash log comes after that, and would go to the next test's folder
    assert happened(list_crashes)
    assert [crash["exception_message"] for crash in list_crashes()] == ["the queue is gone"]


def test_a_test_that_leaves_its_folder_does_not_leave_it_to_the_next_ones(tmp_path):
    """Crash logs go by the current folder, so the test above found those of the tests before it."""
    (tmp_path / "test_inner.py").write_text("""
import os, pytest
START = os.getcwd()

@pytest.mark.parametrize("how", ["left", "deleted", "failed", "monkeypatch", "last"])
def test_it(how, tmp_path, monkeypatch):
    assert os.getcwd() == START
    os.chdir(tmp_path)
    if how == "deleted":
        tmp_path.rmdir()
    if how == "monkeypatch":
        monkeypatch.chdir("/")
    assert how != "failed", "on purpose"
""")
    done = run_python("-m", "pytest", "-q", "-p", "tests.conftest", "test_inner.py", cwd=tmp_path)
    assert "1 failed, 4 passed" in done.stdout and "AssertionError: on purpose" in done.stdout, done.stdout + done.stderr


def test_a_wakeup_that_fired_and_a_command_that_exited_say_so_in_the_chat(live_home, shell):
    async def scenario(chat, _app) -> None:
        with with_inbox(chat.tasks.current.inbox):
            shell.schedule_wakeup(0.05, "check the build")
            shell.run_command("exit 2", background=True, notify=True)
        pid = chat.background().shells[0].id
        assert await wait_for(lambda: 'wake-up "check the build" ended: it fired' in first_task_transcript(chat))
        assert await wait_for(lambda: f"watch on {pid} ended: its command exited with code 2" in first_task_transcript(chat))
        assert chat.background().counts() == {"shell_count": 0, "monitor_count": 0}
        # A new conversation starts without them
        chat.handle("/new")
        assert chat.background() == Background()

    in_a_chat(scenario)


# ---------- the session snapshot and its events ----------


def test_an_attached_client_starts_with_the_lists_and_hears_of_each_change(live_home, shell):
    async def scenario(chat, _app) -> None:
        with with_inbox(chat.tasks.current.inbox):
            shell.run_command("sleep 60", background=True, notify=True)
        [running] = chat.background().shells
        conn = AttachConnection(chat.session_id, interactive=False)
        got: list[dict[str, Any]] = []
        threading.Thread(target=collect, args=(conn, got), daemon=True).start()

        def last_counts() -> tuple[int, int] | None:
            lists = [m for m in list(got) if m.get("type") == "tasks"]
            return (lists[-1]["shell_count"], lists[-1]["monitor_count"]) if lists else None

        try:
            snapshot = conn.snapshot
            for part in (snapshot, snapshot["tasks"][0]):
                assert (part["shell_count"], part["monitor_count"]) == (1, 1)
                assert [(s["id"], s["command"], s["status"]) for s in part["shells"]] == [
                    (running.id, "sleep 60", "running")]
                assert [(m["kind"], m["watches"]["process"]) for m in part["monitors"]] == [("process_exit", running.id)]

            chat.tasks.current.inbox.schedule_wakeup(60, "later")
            assert await wait_for(lambda: last_counts() == (1, 2)), got
            await asyncio.to_thread(running.stop)
            assert await wait_for(lambda: last_counts() == (0, 1)), got
            [task] = [m for m in got if m.get("type") == "tasks"][-1]["tasks"]
            assert task["shells"][0]["status"] == "exited"
            assert [m["status"] for m in task["monitors"]] == ["ended", "live"]
        finally:
            conn.close()

    in_a_chat(scenario)


def test_a_client_hears_of_a_change_back_to_what_an_earlier_client_was_sent(live_home):
    """The list is sent when it differs from the last one sent, which a client that came later never saw."""
    async def scenario(chat, app) -> None:
        inbox = chat.tasks.current.inbox
        first = AttachConnection(chat.session_id, interactive=False)
        chat.publish_attach({"type": "notification", "text": "hi"})
        first.close()
        assert await wait_for(lambda: not app._session_bus.attached)
        unregister, _ = inbox.register(lambda: None, kind="session", meta={"session": "04fb6fc5"})
        second = AttachConnection(chat.session_id, interactive=False)
        try:
            assert second.snapshot["monitor_count"] == 1
            got: list[dict[str, Any]] = []
            threading.Thread(target=collect, args=(second, got), daemon=True).start()
            unregister()
            assert await wait_for(lambda: any(m.get("monitor_count") == 0 for m in list(got))), got
        finally:
            second.close()

    in_a_chat(scenario)


def test_list_sessions_and_a_finished_request_give_the_counts(live_home):
    async def scenario(chat, app) -> None:
        chat.tasks.current.inbox.schedule_wakeup(60, "one")
        chat.tasks.current.inbox.schedule_wakeup(60, "two")
        assert "#1 · 2 monitors" in list_sessions()
        published: list[dict[str, Any]] = []
        chat.publish_attach = published.append
        app._dispatch_text("go")
        assert await wait_for(lambda: any(m["type"] == "task_done" for m in published))
        [done] = [m for m in published if m["type"] == "task_done"]
        assert (done["shell_count"], done["monitor_count"]) == (0, 2)

    in_a_chat(scenario)
