# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a task has in the background (shells and monitors): the description, the lines that say a monitor ended, the
session snapshot and its events, and the counts in the chat's bar and the attached viewer."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from modulus.core.crash import list_crashes
from modulus.core.resources.background import Background, Shell, background_of, stop_one
from modulus.core.resources.inbox import TaskInbox, with_inbox
from modulus.core.resources.runtime.dashboard import apply_dashboard_action
from modulus.core.resources.runtime.terminal.activity import Activity, background_text
from modulus.core.resources.runtime.terminal.attach_app import AttachApp
from modulus.core.resources.runtime.terminal.background_pane import BackgroundPane, Entry, PolledOutput
from modulus.core.resources.runtime.terminal.state import Running
from modulus.core.resources.runtime.terminal.task import _TaskConsole
from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp
from modulus.core.session_bus import AttachConnection, shell_output
from tests.test_attach_app import FakeConn, _screen, _snap
from tests.test_session_bus import make_chat

HOME_FUNCS = Path(__file__).resolve().parent.parent / "modulus" / "templates" / "home" / "functions"
if str(HOME_FUNCS) not in sys.path:
    sys.path.insert(0, str(HOME_FUNCS))


def _until(check: Callable[[], Any], timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while not check() and time.monotonic() < deadline:
        time.sleep(0.02)
    return bool(check())


async def _soon(check: Callable[[], Any], timeout: float = 10.0) -> bool:
    """Like _until, letting the app run meanwhile."""
    deadline = time.monotonic() + timeout
    while not check() and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    return bool(check())


@pytest.fixture
def shell(tmp_path, monkeypatch) -> Iterator[Any]:
    from tests.tool_parts import shell as module

    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    monkeypatch.setattr(module, "_approve", lambda _command: None)
    yield module
    module.stop_all()


@pytest.fixture
def inbox() -> Iterator[TaskInbox]:
    box = TaskInbox(lambda _text: None)
    yield box
    box.cancel_all(close=True)


@pytest.fixture
def live_home(monkeypatch) -> Iterator[Path]:
    """A home short enough for session sockets, with the session bus on."""
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="mbg-") as folder:
        monkeypatch.setenv("MODULUS_HOME", folder)
        monkeypatch.setenv("MODULUS_CWD", folder)
        monkeypatch.delenv("MODULUS_DISABLE_SESSION_BUS", raising=False)
        monkeypatch.delenv("REX_BLOCK", raising=False)
        yield Path(folder)


def _said(chat) -> str:
    """Everything printed in the chat's first task."""
    return "\n".join(str(item) for item in chat.tasks.tasks[1].transcript)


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
    assert _until(lambda: background_of(inbox).shell_count == 0)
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
    assert found.id not in shell._processes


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
    assert found.live and found.id in shell._processes

    assert stop_one(background_of(inbox), "shell", found.id) == f"stopped {found.id}"
    assert not found.live and found.id not in shell._processes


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
    assert _until(lambda: background_of(inbox).monitors[0].last_event)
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
    assert _until(lambda: background_of(inbox).monitors[1].last_event)
    assert background_of(inbox).monitors[1].last_event["what"] == "matched: server ready"
    assert background_of(inbox).monitor_count == 2

    (tmp_path / "end").touch()
    assert _until(lambda: background_of(inbox).monitor_count == 0)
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


def _in_a_chat(scenario: Callable[[Any, Any], Any], chat=None) -> None:
    chat = chat or make_chat()

    async def run() -> None:
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            chat._ensure_task_inbox(chat.tasks.current)
            await scenario(chat, app)

    asyncio.run(run())


def _watched_and_watching(live_home, scenario) -> None:
    """Run scenario(watching chat, watched app) with the first chat's task watching the second's session."""
    from code_tools.sessions import watch_session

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

    _in_a_chat(both, chat)


def test_a_session_watch_shows_what_it_saw_and_says_when_the_session_closed(live_home):
    async def scenario(chat, watched_app) -> None:
        [monitor] = chat.background().monitors
        assert (monitor.kind, monitor.watches, monitor.last_event) == ("session", {"session": "04fb6fc5aaaa"}, None)
        watched_app._dispatch_text("go")
        assert await _soon(lambda: chat.background().monitors[0].last_event)
        assert "task #1 finished (done)" in chat.background().monitors[0].last_event["what"]

        watched_app._stop_session_bus()
        assert await _soon(lambda: chat.background().monitor_count == 0)
        assert await _soon(lambda: "watch on 04fb6fc5 ended: its session closed" in _said(chat))
        chat.handle("/watchers")
        listed = _said(chat).rsplit("Task #1", 1)[1]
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
        assert await _soon(lambda: ended in _said(chat) and woken), _said(chat)
        assert woken[0].startswith(f"[automatic] {ended}")
        [monitor] = chat.background().monitors
        assert not monitor.live and monitor.ended["reason"] == "TypeError: 'int' object is not iterable"
        assert list_crashes()[0]["exception_message"] == "'int' object is not iterable"

    _watched_and_watching(live_home, scenario)


def test_an_output_watch_that_fails_wakes_the_task_and_the_output_is_still_read(shell, monkeypatch, tmp_path):
    def broken(_self, _batch):
        raise RuntimeError("no such batch")

    monkeypatch.setattr(shell._PatternWatcher, "_deliver", broken)
    woken: list[str] = []
    inbox = TaskInbox(woken.append)
    with with_inbox(inbox):
        shell.run_command("while [ ! -f go ]; do sleep 0.05; done; echo ready; echo after", background=True,
                          notify_on="ready")
    [running] = inbox.shells()
    (tmp_path / "go").touch()
    assert _until(lambda: woken and not running.live)
    assert woken[0].startswith(f"[automatic] watch on {running.id} for /ready/ ended: RuntimeError: no such batch")
    assert len(woken) == 1
    assert _until(lambda: running.tail(2) == "ready\nafter\n")
    assert inbox.monitors()[0].ended["reason"] == "RuntimeError: no such batch"


def test_a_wakeup_that_cannot_reach_the_task_is_listed_with_the_error():
    def broken(_text: str) -> None:
        raise RuntimeError("the queue is gone")

    inbox = TaskInbox(broken)
    inbox.schedule_wakeup(0.05, "check the build", every=60)
    assert _until(lambda: inbox.monitors()[0].ended)
    assert inbox.monitors()[0].ended["reason"] == "RuntimeError: the queue is gone"
    # The crash log comes after that, and would go to the next test's folder
    assert _until(list_crashes)
    assert [crash["exception_message"] for crash in list_crashes()] == ["the queue is gone"]


def test_a_wakeup_that_fired_and_a_command_that_exited_say_so_in_the_chat(live_home, shell):
    async def scenario(chat, _app) -> None:
        with with_inbox(chat.tasks.current.inbox):
            shell.schedule_wakeup(0.05, "check the build")
            shell.run_command("exit 2", background=True, notify=True)
        pid = chat.background().shells[0].id
        assert await _soon(lambda: 'wake-up "check the build" ended: it fired' in _said(chat))
        assert await _soon(lambda: f"watch on {pid} ended: its command exited with code 2" in _said(chat))
        assert chat.background().counts() == {"shell_count": 0, "monitor_count": 0}
        # A new conversation starts without them
        chat.handle("/new")
        assert chat.background() == Background()

    _in_a_chat(scenario)


# ---------- the session snapshot and its events ----------


def _collect(conn: AttachConnection, got: list[dict[str, Any]]) -> None:
    """Add each message to `got` as it arrives, until the connection closes."""
    for message in conn.messages():
        got.append(message)


def test_an_attached_client_starts_with_the_lists_and_hears_of_each_change(live_home, shell):
    async def scenario(chat, _app) -> None:
        with with_inbox(chat.tasks.current.inbox):
            shell.run_command("sleep 60", background=True, notify=True)
        [running] = chat.background().shells
        conn = AttachConnection(chat.session_id, interactive=False)
        got: list[dict[str, Any]] = []
        threading.Thread(target=_collect, args=(conn, got), daemon=True).start()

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
            assert await _soon(lambda: last_counts() == (1, 2)), got
            await asyncio.to_thread(running.stop)
            assert await _soon(lambda: last_counts() == (0, 1)), got
            [task] = [m for m in got if m.get("type") == "tasks"][-1]["tasks"]
            assert task["shells"][0]["status"] == "exited"
            assert [m["status"] for m in task["monitors"]] == ["ended", "live"]
        finally:
            conn.close()

    _in_a_chat(scenario)


def test_a_client_hears_of_a_change_back_to_what_an_earlier_client_was_sent(live_home):
    """The list is sent when it differs from the last one sent, which a client that came later never saw."""
    async def scenario(chat, app) -> None:
        inbox = chat.tasks.current.inbox
        first = AttachConnection(chat.session_id, interactive=False)
        chat.publish_attach({"type": "notification", "text": "hi"})
        first.close()
        assert await _soon(lambda: not app._session_bus.attached)
        unregister, _ = inbox.register(lambda: None, kind="session", meta={"session": "04fb6fc5"})
        second = AttachConnection(chat.session_id, interactive=False)
        try:
            assert second.snapshot["monitor_count"] == 1
            got: list[dict[str, Any]] = []
            threading.Thread(target=_collect, args=(second, got), daemon=True).start()
            unregister()
            assert await _soon(lambda: any(m.get("monitor_count") == 0 for m in list(got))), got
        finally:
            second.close()

    _in_a_chat(scenario)


def test_list_sessions_and_a_finished_request_give_the_counts(live_home):
    from code_tools.sessions import list_sessions

    async def scenario(chat, app) -> None:
        chat.tasks.current.inbox.schedule_wakeup(60, "one")
        chat.tasks.current.inbox.schedule_wakeup(60, "two")
        assert "#1 · 2 monitors" in list_sessions()
        published: list[dict[str, Any]] = []
        chat.publish_attach = published.append
        app._dispatch_text("go")
        assert await _soon(lambda: any(m["type"] == "task_done" for m in published))
        [done] = [m for m in published if m["type"] == "task_done"]
        assert (done["shell_count"], done["monitor_count"]) == (0, 2)

    _in_a_chat(scenario)


# ---------- a selected shell or monitor ----------


def _pane(inbox: TaskInbox, can_stop: bool = True) -> BackgroundPane:
    def output(shell: str, lines: int) -> str:
        return next(s for s in inbox.shells() if s.id == shell).tail(lines)

    return BackgroundPane(lambda: background_of(inbox).data(), output,
                          (lambda entry: stop_one(background_of(inbox), *entry)) if can_stop else None)


def _view(pane: BackgroundPane, entry: Entry) -> str:
    """The entry's heading and lines, or nothing when it's no longer listed."""
    view = pane.view(entry)
    return "\n".join(line.plain for line in (view.heading(set()), *view.lines([]))) + "\n" if view is not None else ""


def test_a_selected_shell_shows_its_command_and_its_output_as_it_is_printed(shell, inbox, tmp_path):
    command = "echo first; while [ ! -f go ]; do sleep 0.05; done; echo second; while [ ! -f end ]; do sleep 0.05; done; exit 3"
    with with_inbox(inbox):
        shell.run_command(command, background=True)
    pane = _pane(inbox)
    [entry] = pane.entries()
    view = _view(pane, entry)
    assert f"shell {entry.id} · running · since " in view and f"$ {command}\n" in view
    assert "\nfirst\n" in view and "\nsecond" not in view

    (tmp_path / "go").touch()
    assert _until(lambda: "\nfirst\nsecond\n" in _view(pane, entry))
    (tmp_path / "end").touch()
    assert _until(lambda: "exited with code 3 · since " in _view(pane, entry) and ", ended " in _view(pane, entry))
    # It's over: still there to read, with nothing to stop
    assert pane.entries() == [entry] and "ctrl+x" not in _view(pane, entry)
    assert not pane.stop(entry)


def test_a_shells_output_is_drawn_in_colors_not_escape_codes_and_a_huge_line_is_cut():
    row = {"id": "p1", "command": "make", "status": "running", "since": 0.0}
    printed = "\x1b[31mred\x1b[0m\n" + "x" * 100_000 + "\n"
    view = BackgroundPane(lambda: {"shells": [row]}, lambda _id, _n: printed, None).view(Entry("shell", "p1"))
    assert view is not None
    _, red, huge = view.lines([])
    assert red.plain == "red" and red.spans and len(huge.plain) == 2000


def test_a_view_is_drawn_again_for_new_output_and_not_for_the_time_passing(monkeypatch):
    row = {"id": "p1", "command": "make", "status": "running", "since": 100.0}
    printed = ["one\n"]
    pane = BackgroundPane(lambda: {"shells": [row]}, lambda _id, _n: printed[0], None)
    monkeypatch.setattr(time, "time", lambda: 105.0)
    first = pane.view(Entry("shell", "p1"))
    assert first is not None and "(5s)" in first.heading(set()).plain
    monkeypatch.setattr(time, "time", lambda: 106.0)
    later = pane.view(Entry("shell", "p1"))
    assert later is not None and "(6s)" in later.heading(set()).plain and later.key == first.key
    printed[0] = "one\ntwo\n"
    more = pane.view(Entry("shell", "p1"))
    assert more is not None and more.key != first.key


def test_a_shell_without_output_says_so():
    row = {"id": "p1", "command": "sleep 9", "status": "running", "since": 0.0}
    for output, said in ((None, "(reading its output)"), ("", "(no output yet)")):
        pane = BackgroundPane(lambda: {"shells": [row]}, lambda _id, _n, output=output: output, None)
        assert said in _view(pane, Entry("shell", "p1"))
    row["status"] = "exited"
    pane = BackgroundPane(lambda: {"shells": [row]}, lambda _id, _n: "", None)
    assert "(no output)" in _view(pane, Entry("shell", "p1"))


@pytest.mark.parametrize(("kind", "watches", "said"), [
    ("wakeup", {"note": "check the build", "every": 60.0, "due_at": 1000.0}, "watches: check the build · every 1m 0s · next at "),
    ("session", {"session": "04fb6fc5aaaa"}, "watches: session 04fb6fc5aaaa: "),
    ("process_exit", {"process": "p3", "command": "make all"}, "watches: the exit of p3: make all"),
    ("process_output", {"process": "p3", "command": "make all", "pattern": "ready"},
     "watches: output matching /ready/ of p3: make all"),
])
def test_a_selected_monitor_shows_what_it_watches_its_last_event_and_how_it_ended(kind, watches, said, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 1000.0)
    row: dict[str, Any] = {"id": "w1", "kind": kind, "watches": watches, "status": "live", "since": 940.0,
                           "last_event": None, "ended": None}
    pane = BackgroundPane(lambda: {"monitors": [row]}, lambda _id, _n: None, lambda _entry: None)
    entry = Entry("monitor", "w1")
    view = _view(pane, entry)
    assert said in view and " · watching · since " in view and "(1m 0s)" in view
    assert "last event: none yet" in view and "ended" not in view and "ctrl+x stops it" in view

    row["last_event"] = {"what": "it happened", "at": 990.0}
    happened = f"last event: {time.strftime('%H:%M:%S', time.localtime(990))} it happened\n"
    assert happened in _view(pane, entry)

    row.update(status="ended", ended={"reason": "its session closed", "at": 995.0})
    view = _view(pane, entry)
    assert " · ended · since " in view and view.endswith(f"{time.strftime('%H:%M:%S', time.localtime(995))} its session closed\n")
    assert happened in view and "ctrl+x" not in view and "next at" not in view


def test_the_entries_are_the_shells_then_the_monitors_with_the_live_ones_first(shell, inbox):
    first, second = inbox.schedule_wakeup(60, "one"), inbox.schedule_wakeup(60, "two")
    with with_inbox(inbox):
        shell.run_command("true", background=True)
        assert _until(lambda: background_of(inbox).shell_count == 0)
        shell.run_command("sleep 60", background=True)
    over, running = (s.id for s in inbox.shells())
    inbox.cancel(first)
    pane = _pane(inbox)
    assert pane.entries() == [("shell", running), ("shell", over), ("monitor", second), ("monitor", first)]
    inbox.cancel_all()
    assert pane.entries() == [("shell", running)]
    assert pane.view(Entry("monitor", first)) is None


def test_stopping_the_selected_entry_stops_only_it_and_its_view_says_so(shell, inbox):
    with with_inbox(inbox):
        shell.run_command("sleep 60", background=True)
        shell.run_command("sleep 60", background=True)
    inbox.schedule_wakeup(60, "one")
    inbox.schedule_wakeup(60, "two")
    pane = _pane(inbox)
    chosen, other, one, two = pane.entries()
    # Looking stops nothing
    for entry in pane.entries():
        _view(pane, entry)
    assert background_of(inbox).counts() == {"shell_count": 2, "monitor_count": 2}

    assert pane.stop(chosen)
    assert _until(lambda: f"stopped {chosen.id}" in _view(pane, chosen))
    assert "exited with code" in _view(pane, chosen)
    assert [s.id for s in inbox.shells() if s.live] == [other.id] and background_of(inbox).monitor_count == 2
    assert "stopped" not in _view(pane, other)

    assert pane.stop(one)
    assert _until(lambda: 'stopped wake-up "one"' in _view(pane, one))
    assert [m.id for m in inbox.monitors() if m.live] == [two.id] and background_of(inbox).shell_count == 1


def test_a_shell_that_ends_while_it_is_shown_keeps_its_place_so_down_skips_none():
    rows = [{"id": f"p{n}", "command": "make", "status": "running", "since": 0.0} for n in (1, 2, 3)]
    pane = BackgroundPane(lambda: {"shells": rows}, lambda _id, _n: "", None)
    first = pane.after(None)
    assert first == ("shell", "p1")
    rows[0]["status"] = "exited"
    assert "↓ next" in _view(pane, Entry("shell", "p1"))
    assert pane.after(first) == ("shell", "p2")
    # One that starts meanwhile comes after those, and the next time around the live ones are first again
    rows.append({"id": "p4", "command": "make", "status": "running", "since": 0.0})
    assert pane.after(Entry("shell", "p3")) == ("shell", "p4") and pane.after(Entry("shell", "p4")) is None
    assert pane.after(None) == ("shell", "p2") and pane.after(Entry("shell", "p4")) == ("shell", "p1")


def test_a_second_press_while_stopping_does_nothing_and_a_failure_is_shown():
    go, calls = threading.Event(), []
    row = {"id": "p1", "command": "make", "status": "running", "since": 0.0}

    def stop(entry: Entry) -> str:
        calls.append(entry)
        go.wait(10)
        raise OSError("the session is gone")

    pane = BackgroundPane(lambda: {"shells": [row]}, lambda _id, _n: "", stop)
    entry = Entry("shell", "p1")
    assert pane.stop(entry) and not pane.stop(entry)
    assert "stopping" in _view(pane, entry) and "ctrl+x" not in _view(pane, entry)
    go.set()
    assert _until(lambda: "could not stop p1: the session is gone" in _view(pane, entry))
    assert calls == [entry] and "ctrl+x stops it" in _view(pane, entry)


def test_a_pane_that_only_looks_offers_no_stop(shell, inbox):
    with with_inbox(inbox):
        shell.run_command("sleep 60", background=True)
    pane = _pane(inbox, can_stop=False)
    [entry] = pane.entries()
    assert "ctrl+x" not in _view(pane, entry) and not pane.stop(entry)
    assert background_of(inbox).shell_count == 1


def test_polled_output_never_waits_asks_again_and_keeps_what_it_read_when_the_session_goes():
    go, asked, answers = threading.Event(), [], ["one\n", "two\n"]

    def fetch(_shell: str, _lines: int) -> str:
        go.wait(10)
        asked.append(1)
        if len(asked) > len(answers):
            raise OSError("closed")
        return answers[len(asked) - 1]

    output = PolledOutput(fetch, every=0.0)
    assert output("p1", 5) is None and output("p1", 5) is None
    go.set()
    assert _until(lambda: output("p1", 5) == "two\n")
    assert _until(lambda: output("p1", 5) and len(asked) > 4) and output("p1", 5) == "two\n"

    def gone(_shell: str, _lines: int) -> str:
        raise OSError("closed")

    never = PolledOutput(gone, every=0.0)
    assert _until(lambda: never("p1", 5)) and "could not be read: closed" in str(never("p1", 5))


def test_a_client_reads_a_shells_output_and_only_an_interactive_one_stops_it(live_home, shell):
    async def scenario(chat, _app) -> None:
        with with_inbox(chat.tasks.current.inbox):
            shell.run_command("echo hello; sleep 60", background=True)
        [running] = chat.background().shells
        said = await asyncio.to_thread(shell_output, chat.session_id, 1, running.id, 5)
        assert said == "hello\n"
        with pytest.raises(OSError, match="no shell p0 in task #1"):
            await asyncio.to_thread(shell_output, chat.session_id, 1, "p0", 5)

        watching = AttachConnection(chat.session_id, interactive=False)
        typing = AttachConnection(chat.session_id)
        got: list[dict[str, Any]] = []
        threading.Thread(target=_collect, args=(typing, got), daemon=True).start()
        try:
            watching.stop_background(1, "shell", running.id)
            # The session answers the other client's request, which came later, and the shell still runs
            typing.stop_background(1, "monitor", "w0")
            assert await _soon(lambda: any(m.get("id") == "w0" for m in list(got)))
            assert running.live
            typing.stop_background(1, "shell", running.id)
            assert await _soon(lambda: any(m.get("id") == running.id for m in list(got)))
            [answer] = [m for m in got if m.get("id") == running.id]
            assert answer == {"type": "stop_result", "task": 1, "kind": "shell", "id": running.id,
                              "result": f"stopped {running.id}"}
            assert not running.live
        finally:
            watching.close()
            typing.close()

    _in_a_chat(scenario)


def test_a_shell_that_is_slow_to_stop_does_not_hold_up_the_clients_other_requests(live_home):
    async def scenario(chat, _app) -> None:
        over = threading.Event()
        chat.tasks.current.inbox.add_shell(Shell("p9", "stubborn", 0.0, lambda: 0 if over.is_set() else None, lambda _n: "",
                                                 lambda: over.wait(30)))
        conn = AttachConnection(chat.session_id)
        got: list[dict[str, Any]] = []
        threading.Thread(target=_collect, args=(conn, got), daemon=True).start()
        try:
            conn.stop_background(1, "shell", "p9")
            conn.stop_background(1, "monitor", "w0")
            assert await _soon(lambda: any(m.get("id") == "w0" for m in list(got)))
            assert not any(m.get("id") == "p9" for m in list(got))
            over.set()
            assert await _soon(lambda: any(m.get("result") == "stopped p9" for m in list(got)))
        finally:
            over.set()
            conn.close()

    _in_a_chat(scenario)


# ---------- choosing one with ↓, in the chat and in the attached viewer ----------


REQUEST = "the request's own line"


def _transcript(app) -> str:
    return "\n".join(line.text.rstrip() for line in app.query_one("#transcript").lines)


def _chosen(app) -> str:
    """What's in brackets in the bar."""
    for line in _screen(app).splitlines():
        if ("agents (" in line or "[shell " in line or "[monitor " in line) and "[" in line:
            return line[line.index("[") + 1:line.rindex("]")]
    return ""


def _with_keys(scenario: Callable[[Any, Any, Any], Any]) -> None:
    """Run scenario(chat, app, pilot) in a chat whose task has printed a line."""
    chat = make_chat()

    async def run() -> None:
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 30)) as pilot:
            chat._ensure_task_inbox(chat.tasks.current)
            _TaskConsole(chat, chat.tasks.current).print(REQUEST)
            await scenario(chat, app, pilot)

    asyncio.run(run())


def test_down_goes_through_the_agents_the_shells_and_the_monitors_and_back(live_home, shell):
    async def scenario(chat, app, pilot) -> None:
        task = chat.tasks.current
        with with_inbox(task.inbox):
            shell.run_command("echo from the shell; sleep 60", background=True)
        task.inbox.schedule_wakeup(60, "check the build")
        [running], [monitor] = chat.background().shells, chat.background().monitors
        task.status, task.activity = "running", Activity(_TaskConsole(chat, task))
        lead = {"flow": "coding", "step": "lead", "agent": "code", "type": "agent", "depth": 0}
        task.activity.on_event({"event": "step", **lead})
        task.activity.on_event({"event": "step", **lead, "step": "explore", "agent": "explore", "depth": 1, "helper": "h1",
                                "from": ["code"]})
        assert await _soon(lambda: _chosen(app) == "code")
        before = _transcript(app)
        assert REQUEST in before

        await pilot.press("down")
        assert await _soon(lambda: _chosen(app) == "2: explore")
        assert "↓ shells and monitors, then the whole request" in _screen(app)
        await pilot.press("down")
        assert await _soon(lambda: _chosen(app) == f"shell {running.id}" and "from the shell" in _transcript(app))
        assert REQUEST not in _transcript(app) and "· 1 shell · 1 monitor" in _screen(app)
        await pilot.press("down")
        assert await _soon(lambda: _chosen(app) == f"monitor {monitor.id}" and "watches: check the build" in _transcript(app))
        assert "↓ back to the whole request" in _screen(app)
        await pilot.press("down")
        assert await _soon(lambda: _chosen(app) == "code")
        assert _transcript(app) == before
        task.activity = None

    _with_keys(scenario)


def test_what_the_lead_is_writing_isnt_drawn_under_the_monitor_that_is_shown(live_home):
    async def scenario(chat, app, pilot) -> None:
        task = chat.tasks.current
        task.inbox.schedule_wakeup(60, "check the build")
        task.status, task.activity = "running", Activity(_TaskConsole(chat, task))
        lead = {"flow": "coding", "step": "lead", "agent": "code", "type": "agent", "depth": 0}
        task.activity.on_event({"event": "step", **lead})
        task.activity.on_event({"event": "delta", **lead, "kind": "text", "text": "half an answer"})
        assert await _soon(lambda: "half an answer" in _screen(app))
        await pilot.press("down")
        assert await _soon(lambda: _chosen(app).startswith("monitor ") and "half an answer" not in _screen(app))
        assert "code is writing its answer" in _screen(app)
        await pilot.press("down")
        assert await _soon(lambda: "half an answer" in _screen(app))
        task.activity = None

    _with_keys(scenario)


def test_opening_an_agent_or_the_session_in_the_dashboard_leaves_the_monitor_that_is_shown(live_home):
    async def scenario(chat, app, pilot) -> None:
        task = chat.tasks.current
        task.inbox.schedule_wakeup(60, "check the build")
        task.status, task.activity = "running", Activity(_TaskConsole(chat, task))
        lead = {"flow": "coding", "step": "lead", "agent": "code", "type": "agent", "depth": 0}
        task.activity.on_event({"event": "step", **lead})
        task.activity.on_event({"event": "step", **lead, "step": "explore", "agent": "explore", "depth": 1, "helper": "h1",
                                "from": ["code"]})
        for row, chosen in ((1, "2: explore"), (0, "code")):
            for _ in range(3):
                if task.picked is None:
                    await pilot.press("down")
                    await pilot.pause(0.05)
            assert await _soon(lambda: _chosen(app).startswith("monitor "))
            app.open_dashboard()
            await pilot.pause(0.1)
            await pilot.press(*["down"] * row, "enter")
            assert await _soon(lambda want=chosen: _chosen(app) == want), chosen
            assert "watches: check the build" not in _transcript(app)
        task.activity = None
        await pilot.press("down")
        assert await _soon(lambda: task.picked is not None)
        apply_dashboard_action(chat, {"action": "open", "item": {"kind": "main"}})
        assert await _soon(lambda: REQUEST in _transcript(app)) and _chosen(app) == ""

    _with_keys(scenario)


def test_with_only_a_shell_down_shows_it_as_it_prints_and_down_again_is_the_whole_request(live_home, shell, tmp_path):
    async def scenario(chat, app, pilot) -> None:
        with with_inbox(chat.tasks.current.inbox):
            shell.run_command("echo first; while [ ! -f go ]; do sleep 0.05; done; echo second; sleep 60", background=True)
        [running] = chat.background().shells
        await pilot.press("down")
        assert await _soon(lambda: _transcript(app).endswith("\nfirst"))
        assert _transcript(app).startswith("$ echo first; while") and f"shell {running.id} · running · since" in _screen(app)
        # What the task prints meanwhile isn't in the shell's view, and is there afterwards
        _TaskConsole(chat, chat.tasks.current).print("printed meanwhile")
        (tmp_path / "go").touch()
        assert await _soon(lambda: _transcript(app).endswith("\nfirst\nsecond"))
        assert "printed meanwhile" not in _transcript(app)
        await pilot.press("down")
        assert await _soon(lambda: _transcript(app).endswith(f"{REQUEST}\nprinted meanwhile"))
        assert not app.query_one("#view-line").display and _chosen(app) == ""

    _with_keys(scenario)


def test_ctrl_x_stops_only_the_shell_or_monitor_that_is_shown(live_home, shell):
    async def scenario(chat, app, pilot) -> None:
        inbox = chat.tasks.current.inbox
        with with_inbox(inbox):
            shell.run_command("sleep 60", background=True)
            shell.run_command("sleep 60", background=True)
        inbox.schedule_wakeup(60, "check the build")
        first, second = chat.background().shells
        # With none shown, and with a letter while one is, nothing stops
        await pilot.press("ctrl+x", "down", "x", "backspace")
        assert await _soon(lambda: "ctrl+x stops it" in _screen(app))
        assert chat.background().counts() == {"shell_count": 2, "monitor_count": 1}

        await pilot.press("ctrl+x")
        assert await _soon(lambda: f"· stopped {first.id} ·" in _screen(app))
        assert not first.live and second.live and "exited with code" in _screen(app)
        assert "· 1 shell · 1 monitor" in _screen(app) and "ctrl+x" not in _screen(app)

        # The one that ended keeps its place, so the other shell is next and then the monitor
        await pilot.press("down")
        assert await _soon(lambda: _chosen(app) == f"shell {second.id}")
        await pilot.press("down", "ctrl+x")
        assert await _soon(lambda: 'stopped wake-up "check the build"' in _screen(app))
        assert second.live and chat.background().monitor_count == 0
        assert "stopped" in _transcript(app).splitlines()[-1]

    _with_keys(scenario)


def test_a_message_or_a_new_conversation_leaves_the_shells_view(live_home, shell):
    async def scenario(chat, app, pilot) -> None:
        chat.tasks.current.inbox.schedule_wakeup(60, "check the build")
        await pilot.press("down")
        assert await _soon(lambda: "watches: check the build" in _transcript(app))
        await pilot.press(*"/cost", "enter")
        assert await _soon(lambda: REQUEST in _transcript(app) and "watches:" not in _transcript(app))

        await pilot.press("down")
        assert await _soon(lambda: "watches: check the build" in _transcript(app))
        # Cleared from elsewhere: there's nothing left to show
        chat.tasks.current.inbox.cancel_all()
        assert await _soon(lambda: REQUEST in _transcript(app) and chat.tasks.current.picked is None)

    _with_keys(scenario)


def test_down_leaves_a_selected_queued_message_before_it_goes_to_a_monitor(live_home, shell):
    async def scenario(chat, app, pilot) -> None:
        chat.tasks.current.inbox.schedule_wakeup(60, "check the build")
        chat.tasks.current.status = "running"       # an idle task starts what's queued at the app's next tick
        chat._queued.append("later")
        await pilot.press("up")
        assert await _soon(lambda: chat._selected_queued == 0)
        await pilot.press("down")
        assert await _soon(lambda: chat._selected_queued is None)
        assert chat.tasks.current.picked is None
        await pilot.press("down")
        assert await _soon(lambda: chat.tasks.current.picked is not None)

    _with_keys(scenario)


def test_someone_who_scrolled_back_in_a_shells_output_stays_there_as_it_prints(live_home, shell, tmp_path):
    async def scenario(chat, app, pilot) -> None:
        with with_inbox(chat.tasks.current.inbox):
            shell.run_command("seq 100; while [ ! -f go ]; do sleep 0.05; done; echo more; sleep 60", background=True)
        await pilot.press("down")
        log = app.query_one("#transcript")
        assert await _soon(lambda: _transcript(app).endswith("\n100") and log.is_vertical_scroll_end)
        await pilot.press("pageup")
        assert await _soon(lambda: not log.is_vertical_scroll_end and log.scroll_y == log.scroll_target_y)
        at = log.scroll_y
        (tmp_path / "go").touch()
        assert await _soon(lambda: _transcript(app).endswith("\nmore"))
        await pilot.pause()
        assert log.scroll_y == at

    _with_keys(scenario)


@pytest.mark.parametrize("read_only", [False, True])
def test_the_attached_viewer_shows_them_too_and_stops_one_unless_it_is_read_only(live_home, shell, tmp_path, read_only):
    async def scenario(chat, _app, _pilot) -> None:
        with with_inbox(chat.tasks.current.inbox):
            shell.run_command("echo first; while [ ! -f go ]; do sleep 0.05; done; echo second; sleep 60", background=True)
        chat.tasks.current.inbox.schedule_wakeup(60, "check the build")
        [running], [monitor] = chat.background().shells, chat.background().monitors
        viewer = AttachApp(AttachConnection(chat.session_id, interactive=not read_only), read_only=read_only)
        async with viewer.run_test(size=(120, 30)) as pilot:
            before = _transcript(viewer)
            assert REQUEST in before
            await pilot.press("down")
            assert await _soon(lambda: _transcript(viewer).endswith("\nfirst"))
            assert _chosen(viewer) == f"shell {running.id}" and REQUEST not in _transcript(viewer)
            (tmp_path / "go").touch()
            assert await _soon(lambda: _transcript(viewer).endswith("\nfirst\nsecond"))

            await pilot.press("ctrl+x")
            if read_only:
                assert "ctrl+x" not in _screen(viewer)
            else:
                assert await _soon(lambda: f"· stopped {running.id} ·" in _screen(viewer) and "· 1 shell" not in _screen(viewer))
                assert "exited with code" in _screen(viewer)
            await pilot.press("down")
            assert await _soon(lambda: "watches: check the build" in _transcript(viewer))
            assert _chosen(viewer) == f"monitor {monitor.id}"
            await pilot.press("down")
            assert await _soon(lambda: _transcript(viewer) == before and _chosen(viewer) == "")
            assert running.live is read_only and chat.background().monitor_count == 1
            assert chat.tasks.current.picked is None      # what a viewer looks at is its own
            viewer.action_detach()

    _with_keys(scenario)


@pytest.mark.parametrize("read_only", [False, True])
def test_the_attached_viewer_goes_from_the_last_agent_to_the_monitors(read_only):
    snapshot = _snap()
    ended = {"reason": "its session closed", "at": 5.0}
    snapshot["tasks"][0].update(shell_count=0, monitor_count=0, shells=[], monitors=[
        {"id": "w1", "kind": "session", "watches": {"session": "04fb6fc5"}, "status": "ended", "since": 1.0,
         "last_event": None, "ended": ended}])
    snapshot["agents"] = {"1": [{"id": 1, "name": "code", "helper": None, "status": ""},
                                {"id": 2, "name": "explore", "helper": "h1", "status": "waiting"}]}

    async def run() -> None:
        app = AttachApp(FakeConn(snapshot), read_only=read_only)
        async with app.run_test(size=(120, 30)) as pilot:
            seen = []
            for _ in range(4):
                await pilot.pause()
                seen.append(_chosen(app))
                if seen[-1] == "monitor w1":
                    assert "its session closed" in _transcript(app)
                await pilot.press("down")
            assert seen == ["code", "2: explore", "monitor w1", "code"]

    asyncio.run(run())


@pytest.mark.parametrize("message", [{"type": "error", "error": "no such request"},
                                     {"type": "closed", "message": "no such request"}])
def test_the_attached_viewer_says_so_when_a_stop_is_refused_or_the_session_goes(message):
    snapshot = _snap()
    snapshot["tasks"][0].update(shell_count=0, monitor_count=1, shells=[], monitors=[
        {"id": "w1", "kind": "session", "watches": {"session": "04fb6fc5"}, "status": "live",
         "since": time.time(), "last_event": None, "ended": None}])

    class Silent(FakeConn):
        def stop_background(self, task_id: int, kind: str, id: str) -> None:
            pass

    async def run() -> None:
        app = AttachApp(Silent(snapshot))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.press("down", "ctrl+x")
            assert await _soon(lambda: "· stopping ·" in _screen(app))
            app.handle_message(message)
            assert await _soon(lambda: "could not stop w1: no such request" in _screen(app) and "ctrl+x stops it" in _screen(app))

    asyncio.run(run())


def test_a_refresh_while_the_chat_closes_and_its_top_line_is_gone_raises_nothing(live_home):
    async def scenario(chat, app, pilot) -> None:
        chat.tasks.current.inbox.schedule_wakeup(60, "check the build")
        await pilot.press("down")
        assert await _soon(lambda: "watches: check the build" in _transcript(app))
        with app.batch_update():
            await app.query_one("#view-line").remove()
            app._refresh_bottom()

    _with_keys(scenario)


@pytest.mark.parametrize("gone", ["#view-line", "#transcript", "#agents"])
def test_a_refresh_while_the_attached_viewer_closes_and_a_widget_is_gone_raises_nothing(gone):
    snapshot = _snap()
    monitor = {"id": "w1", "kind": "session", "watches": {"session": "04fb6fc5"}, "status": "live", "since": time.time(),
               "last_event": None, "ended": None}
    snapshot["tasks"][0].update(shell_count=0, monitor_count=1, shells=[], monitors=[monitor])

    async def run() -> None:
        app = AttachApp(FakeConn(snapshot))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.press("down")
            assert await _soon(lambda: "watches: session 04fb6fc5" in _transcript(app))
            await app.query_one(gone).remove()
            # Something new to draw
            app.tasks[0]["monitors"] = [{**monitor, "last_event": {"what": "it finished", "at": time.time()}}]
            app._refresh_picked()

    asyncio.run(run())


# ---------- the bar ----------


BAR = [((0, 0), ""), ((1, 0), "· 1 shell"), ((0, 1), "· 1 monitor"), ((1, 2), "· 1 shell · 2 monitors")]


def _behind(line: str) -> str:
    return line[line.index("·"):].strip() if "·" in line and ("shell" in line or "monitor" in line) else ""


def _counted(screen: str) -> list[str]:
    return [found for line in screen.splitlines() if "enter sends" not in line and (found := _behind(line))]


@pytest.mark.parametrize(("counts", "text"), BAR)
def test_the_bar_text_counts_shells_and_monitors(counts, text):
    assert background_text(*counts) == text


@pytest.mark.parametrize(("counts", "text"), BAR)
def test_the_chat_shows_the_counts_idle_and_at_work(live_home, counts, text):
    shells, monitors = counts

    async def scenario(chat, app) -> None:
        inbox = chat.tasks.current.inbox
        for n in range(shells):
            inbox.add_shell(Shell(f"p{n}", "sleep 60", 0.0, lambda: None if app.is_running else 0, lambda _n: "",
                                  lambda: None))
        for n in range(monitors):
            inbox.schedule_wakeup(60, f"note {n}")
        app._refresh_bottom()
        await asyncio.sleep(0.2)
        assert _counted(_screen(app)) == ([text] if text else [])

        # At work without another agent beside the lead: a line of its own
        lead = Running(flow="code", step="code", name="code", is_agent=True, depth=0, started=time.monotonic())
        activity = chat.tasks.current.activity = Activity(chat.console)
        activity.running = [lead]
        app._refresh_bottom()
        await asyncio.sleep(0.2)
        screen = _screen(app)
        assert _counted(screen) == ([text] if text else []) and "agents (" not in screen

        # With one: at the end of the agents bar
        activity.running = [lead, Running(flow="code", step="code", name="explore", is_agent=True, depth=1,
                                          started=time.monotonic())]
        app._refresh_bottom()
        await asyncio.sleep(0.2)
        [bar] = [line for line in _screen(app).splitlines() if "agents (" in line]
        assert "explore" in bar and _behind(bar) == text
        chat.tasks.current.activity = None

    _in_a_chat(scenario)


@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize(("counts", "text"), BAR)
def test_the_attached_viewer_shows_the_counts_and_follows_them(counts, text, read_only):
    shells, monitors = counts
    snapshot = _snap()
    snapshot["tasks"][0].update(shell_count=shells, monitor_count=monitors)
    conn = FakeConn(snapshot)

    async def run() -> None:
        app = AttachApp(conn, read_only=read_only)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.2)
            assert _counted(_screen(app)) == ([text] if text else [])
            conn.inbox.put({"type": "tasks", "tasks": [{**snapshot["tasks"][0], "shell_count": 3, "monitor_count": 0}]})
            assert await _soon(lambda: _counted(_screen(app)) == ["· 3 shells"])

    asyncio.run(run())
