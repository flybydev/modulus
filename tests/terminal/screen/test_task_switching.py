# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tasks side by side in the full-screen chat: each has its own transcript, activity and queued messages."""
import sys
import threading
import time

import pytest
from rich.console import Console

from modulus.terminal import Activity
from modulus.terminal.screen.textual_app import ModulusTerminalApp
from tests.support.tui import make_demo_chat, run_with_timeout, screen_text, type_text

pytestmark = pytest.mark.slow


def _richlog_text(app: ModulusTerminalApp) -> str:
    from textual.widgets import RichLog

    log = app.query_one("#transcript", RichLog)
    return "\n".join(strip.text for strip in log.lines)


def test_textual_task_switching_repaints_transcript_and_restores_exact_text():
    """Switching to task 2 shows only task 2's transcript; switching back restores task 1 exactly."""
    from rich.text import Text

    from modulus.terminal.tasks.task import _TaskConsole

    async def _run():
        chat = make_demo_chat(120, 28)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 28)) as pilot:
            await pilot.pause(0.05)

            t1 = chat.tasks.tasks[1]
            t2 = chat.tasks.new("audit auth module")
            c1 = _TaskConsole(chat, t1)
            c2 = _TaskConsole(chat, t2)

            c1.print(Text("> fix login bug"))
            c1.print(Text("  ✓ read_file auth.py"))
            c1.print(Text("Fixed login bug in auth.py."))
            await pilot.pause(0.05)

            t1_before = _richlog_text(app)
            assert "fix login bug" in t1_before
            assert "read_file auth.py" in t1_before
            assert "Fixed login bug in auth.py." in t1_before

            # Populate task 2 while unfocused
            c2.print(Text("> audit auth module"))
            c2.print(Text("  ✓ search token_verify"))
            c2.print(Text("Auth audit complete: no issues."))
            await pilot.pause(0.05)

            # Switch to task 2 via alt+right
            await pilot.press("alt+right")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 2

            t2_text = _richlog_text(app)
            assert "audit auth module" in t2_text
            assert "search token_verify" in t2_text
            assert "Auth audit complete: no issues." in t2_text
            assert "fix login bug" not in t2_text
            assert "Fixed login bug in auth.py." not in t2_text

            # Switch back to task 1 via alt+left and compare exact rendered text
            await pilot.press("alt+left")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 1
            assert _richlog_text(app) == t1_before

    run_with_timeout(_run, timeout=10.0)


def test_textual_unfocused_task_output_never_reaches_richlog_until_focused():
    """Output for an unfocused task must not write to #transcript until that task is focused."""
    from rich.text import Text
    from textual.widgets import RichLog

    from modulus.terminal.tasks.task import _TaskConsole

    async def _run():
        chat = make_demo_chat(120, 28)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 28)) as pilot:
            await pilot.pause(0.05)

            t2 = chat.tasks.new("background stream")
            c2 = _TaskConsole(chat, t2)

            log = app.query_one("#transcript", RichLog)
            writes_while_unfocused = 0
            orig_write = log.write

            def _counting_write(*args, **kwargs):
                nonlocal writes_while_unfocused
                writes_while_unfocused += 1
                return orig_write(*args, **kwargs)

            log.write = _counting_write  # type: ignore[method-assign]
            try:
                for i in range(5):
                    c2.print(Text(f"bg-stream-line-{i}"))
                await pilot.pause(0.05)
                assert writes_while_unfocused == 0
                assert "bg-stream-line-0" not in _richlog_text(app)
            finally:
                log.write = orig_write  # type: ignore[method-assign]

            # Focus task 2 via /task 2 and verify the buffered transcript appears
            assert chat.handle("/task 2") is True
            await pilot.pause(0.05)
            assert chat.tasks.focused == 2
            rendered = _richlog_text(app)
            for i in range(5):
                assert f"bg-stream-line-{i}" in rendered

    run_with_timeout(_run, timeout=10.0)


def test_textual_dock_shows_focused_task_activity_spinner_and_status():
    """The bottom dock renders the focused task's Activity spinner/status, not another task's."""
    from textual.widgets import Static

    from modulus.terminal.tasks.task import _TaskConsole

    async def _run():
        chat = make_demo_chat(120, 28)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 28)) as pilot:
            await pilot.pause(0.05)

            t2 = chat.tasks.new("run tests")
            t2.status = "running"
            act2 = Activity(_TaskConsole(chat, t2), show_thinking=False, input_box=app._snapshot_input)
            act2.on_event({"event": "tool", "tool": "run_tests", "detail": "pytest -q"})
            t2.activity = act2

            def _dock_text() -> str:
                live = app.query_one("#live-area", Static)
                c = Console(width=120, force_terminal=False)
                with c.capture() as cap:
                    c.print(live.content)
                return cap.get()

            # Task 1 is focused and idle: dock must not show task 2's spinner/status
            app._refresh_bottom()
            await pilot.pause(0.05)
            dock1 = _dock_text()
            assert "ctrl+c to stop" not in dock1
            assert "Working" not in dock1

            # Focus task 2: dock must show task 2's Activity spinner and status
            await pilot.press("alt+right")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 2
            dock2 = _dock_text()
            assert "ctrl+c to stop" in dock2
            assert "Working" in dock2

            # Switch back to task 1: dock returns to idle chrome
            await pilot.press("alt+left")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 1
            dock1_again = _dock_text()
            assert "ctrl+c to stop" not in dock1_again
            assert "Working" not in dock1_again

    run_with_timeout(_run, timeout=10.0)


def _calls_made(fn) -> int:
    """How many function calls fn makes on this thread: its work, whatever else the machine is doing."""
    calls = 0

    def _count(_frame, event, _arg):
        nonlocal calls
        if event in ("call", "c_call"):
            calls += 1

    before = sys.getprofile()
    sys.setprofile(_count)
    try:
        fn()
    finally:
        sys.setprofile(before)
    return calls


def test_focus_task_repaints_2000_items_quickly():
    """Switching to a task draws each line of its transcript once, and the work grows with the lines, not their square."""
    from rich.text import Text
    from textual.widgets import RichLog

    async def _run():
        chat = make_demo_chat(120, 36)
        tasks = {}
        for size in (500, 2000):
            tasks[size] = chat.tasks.new(f"{size} lines")
            tasks[size].transcript = [Text(f"line {i} sample output from tool execution") for i in range(size)]
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause(0.05)
            log = app.query_one("#transcript", RichLog)
            work = {}
            for size, task in tasks.items():
                work[size] = _calls_made(lambda task=task: app.focus_task(task.id))
                assert chat.tasks.current is task
                assert len(log.lines) == size

            def _draw_once():
                # Textual's own write, so that one of ours that does more counts against the repaint
                RichLog.clear(log)
                for item in tasks[2000].transcript:
                    RichLog.write(log, item, width=app._transcript_width(), scroll_end=False)

            once = _calls_made(_draw_once)
            assert work[2000] < 1.5 * once, f"{work[2000]} calls, and {once} to draw the lines once"
            assert work[2000] < 5 * work[500], f"4 times the lines took {work[2000] / work[500]:.1f} times the calls"

    run_with_timeout(_run)


def test_focus_task_while_streaming_shows_every_line_exactly_once():
    """Streaming into a task from a worker thread while switching to it neither drops nor duplicates lines."""
    from rich.text import Text

    from modulus.terminal.tasks.task import _TaskConsole

    async def _run():
        chat = make_demo_chat(120, 28)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 28)) as pilot:
            await pilot.pause(0.05)

            t2 = chat.tasks.new("streaming task")
            c2 = _TaskConsole(chat, t2)
            # Deterministic race: a worker prints to focused task 2 (appending to
            # task.transcript and queuing _TranscriptWrite on Textual's message queue),
            # then focus_task repaints BEFORE the queued _TranscriptWrite is handled.
            # Without generation filtering, STALE-RACE-LINE would appear twice.
            app.focus_task(t2.id)
            await pilot.pause(0.05)
            race_posted = threading.Event()

            def _post_race_line():
                c2.print(Text("STALE-RACE-LINE"))
                race_posted.set()

            race_th = threading.Thread(target=_post_race_line, daemon=True)
            race_th.start()
            assert race_posted.wait(timeout=2.0)
            race_th.join(timeout=2.0)
            # Repaint immediately before awaiting pilot.pause(), while _TranscriptWrite is still queued
            app.focus_task(t2.id)
            await pilot.pause(0.05)
            assert _richlog_text(app).count("STALE-RACE-LINE") == 1

            total = 80
            started = threading.Event()
            done = threading.Event()

            def _stream():
                started.set()
                for i in range(total):
                    c2.print(Text(f"STREAM-TOKEN-{i:03d}"))
                    if i % 5 == 0:
                        time.sleep(0.001)
                done.set()

            worker = threading.Thread(target=_stream, daemon=True)
            worker.start()
            assert started.wait(timeout=2.0)

            # Switch to task 2 mid-stream, and switch away and back to exercise generation filtering
            app.focus_task(t2.id)
            await pilot.pause(0.01)
            app.focus_task(1)
            await pilot.pause(0.01)
            app.focus_task(t2.id)

            assert done.wait(timeout=5.0)
            worker.join(timeout=2.0)
            await pilot.pause(0.1)

            rendered = _richlog_text(app)
            for i in range(total):
                token = f"STREAM-TOKEN-{i:03d}"
                assert rendered.count(token) == 1, f"{token} appeared {rendered.count(token)} times"

    run_with_timeout(_run, timeout=15.0)


def test_textual_interjection_goes_to_focused_task_2_not_task_1():
    """Typing and steering while task 2 runs and is focused interjects into task 2, never task 1."""
    from modulus.core.resources.human import drain_interjections, steer_requested

    t1_started = threading.Event()
    t2_started = threading.Event()
    t2_steered = threading.Event()
    t2_enter_interjected = threading.Event()
    release_t1 = threading.Event()
    t1_interjections: list[str] = []
    t2_interjections: list[str] = []
    unexpected_pushes: list[str] = []

    def _push(node, text, session_id, on_event, event):
        if text == "run task 1":
            t1_started.set()
            release_t1.wait(timeout=5.0)
            t1_interjections.extend(drain_interjections())
            event.response = "t1 done"
        elif text == "run task 2":
            t2_started.set()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not t2_enter_interjected.is_set():
                if not t2_steered.is_set() and steer_requested():
                    got = drain_interjections()
                    if got:
                        t2_interjections.extend(got)
                        t2_steered.set()
                elif t2_steered.is_set():
                    got = drain_interjections()
                    if got:
                        t2_interjections.extend(got)
                        t2_enter_interjected.set()
                time.sleep(0.01)
            event.response = "t2 done"
        else:
            unexpected_pushes.append(text)
            event.response = f"unexpected: {text}"

    async def _run():
        chat = make_demo_chat(120, 30)
        chat.source.deployment.push = _push
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause(0.05)

            # Start task 1 running via Enter on task 1
            await type_text(app, "run task 1")
            await pilot.press("enter")
            assert t1_started.wait(timeout=3.0)

            # Start task 2 via /parallel and focus task 2
            chat.parallel_command("run task 2")
            assert t2_started.wait(timeout=3.0)
            await pilot.press("alt+right")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 2

            # Shared input history: pressing Up on task 2 recalls task 1's submitted prompt
            await pilot.press("up")
            await pilot.pause(0.02)
            assert chat._draft == "run task 1"
            await pilot.press("down")
            await pilot.pause(0.02)
            assert chat._draft == ""

            # Type an interjection while task 2 is focused and both tasks run, then steer with ctrl+o
            await type_text(app, "steer task two")
            await pilot.press("ctrl+o")
            await pilot.pause(0.05)

            assert t2_steered.wait(timeout=3.0)
            assert t2_interjections == ["steer task two"]

            # Release task 1 so task 1 becomes idle; verify it never received task 2's interjection
            release_t1.set()
            deadline = time.monotonic() + 3.0
            while chat.tasks.tasks[1].status == "running" and time.monotonic() < deadline:
                await pilot.pause(0.02)
            assert t1_interjections == []

            # Task 1 is now idle while task 2 is still running: Enter must queue onto task 2
            # and deliver via drain_interjections() without launching a concurrent push
            await type_text(app, "enter interject t2")
            await pilot.press("enter")
            await pilot.pause(0.05)
            assert t2_enter_interjected.wait(timeout=3.0)
            assert t2_interjections == ["steer task two", "enter interject t2"]
            assert unexpected_pushes == []

    run_with_timeout(_run, timeout=15.0)


def test_textual_queued_message_for_task_1_survives_switching_and_renders_per_task():
    """Task 1's queued message survives switching to task 2 and back, renders only on task 1, and idle task 2 accepts Enter."""
    t1_started = threading.Event()
    release_t1 = threading.Event()
    t1_calls: list[str] = []
    t2_calls: list[str] = []
    t2_done = threading.Event()

    def _push(node, text, session_id, on_event, event):
        if text == "slow task 1":
            t1_calls.append(text)
            t1_started.set()
            release_t1.wait(timeout=5.0)
            event.response = "t1 first done"
        elif text == "queued for t1":
            t1_calls.append(text)
            event.response = "t1 queued done"
        elif text == "direct on t2":
            t2_calls.append(text)
            event.response = "t2 direct done"
            t2_done.set()
        else:
            event.response = f"other: {text}"

    async def _run():
        chat = make_demo_chat(120, 30)
        chat.source.deployment.push = _push
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause(0.05)

            # Start task 1 running
            await type_text(app, "slow task 1")
            await pilot.press("enter")
            assert t1_started.wait(timeout=3.0)

            # Queue a message on task 1 while it is running
            await type_text(app, "queued for t1")
            await pilot.press("enter")
            await pilot.pause(0.05)
            assert list(chat.tasks.tasks[1].queued) == ["queued for t1"]
            assert "queued for t1" in screen_text(app)

            # Leave a shared draft and switch to idle task 2
            await type_text(app, "direct on t2")
            await pilot.pause(0.05)
            chat.tasks.new("idle task 2")
            await pilot.press("alt+right")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 2

            # Task 1's queued message must not render on task 2, while the draft is shared
            assert "queued for t1" not in screen_text(app)
            assert chat._draft == "direct on t2"

            # Task 2 is idle: Enter submits immediately to task 2 even though task 1 is still running
            await pilot.press("enter")
            assert t2_done.wait(timeout=3.0)
            assert t2_calls == ["direct on t2"]

            # Switch back to task 1: queued message survived and renders again
            await pilot.press("alt+left")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 1
            assert list(chat.tasks.tasks[1].queued) == ["queued for t1"]
            assert "queued for t1" in screen_text(app)

            # Release task 1 and verify its queued follow-up runs on task 1
            release_t1.set()
            deadline = time.monotonic() + 3.0
            while len(t1_calls) < 2 and time.monotonic() < deadline:
                await pilot.pause(0.02)
            assert t1_calls == ["slow task 1", "queued for t1"]

    run_with_timeout(_run, timeout=15.0)


def test_textual_task_2_queued_followup_runs_in_same_session_without_recording_last_session(tmp_path, monkeypatch):
    """After task 2 finishes, its queued follow-up runs in task 2's session_id without overwriting last_session."""
    from modulus.core.sessions.store import list_sessions, record_session

    monkeypatch.setenv("MODULUS_HOME", str(tmp_path))
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))

    t2_first_started = threading.Event()
    release_t2_first = threading.Event()
    t2_followup_done = threading.Event()
    seen: list[tuple[str, str]] = []

    def _push(node, text, session_id, on_event, event):
        seen.append((session_id, text))
        if text == "first task 2 prompt":
            t2_first_started.set()
            release_t2_first.wait(timeout=5.0)
            event.response = "t2 turn 1 done"
        elif text == "followup for task 2":
            event.response = "t2 turn 2 done"
            t2_followup_done.set()
        else:
            event.response = f"other: {text}"

    async def _run():
        chat = make_demo_chat(120, 30)
        chat.source.deployment.name = "coder"
        chat.source.deployment.push = _push
        record_session("coder", str(tmp_path), chat.session_id, "main session")
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause(0.05)

            # Task 1 is idle; start task 2 via /parallel and focus task 2
            chat.parallel_command("first task 2 prompt")
            assert t2_first_started.wait(timeout=3.0)
            t2 = chat.tasks.tasks[2]
            assert t2.session_id != chat.session_id

            await pilot.press("alt+right")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 2

            # Task 2 is running (while task 1 is idle): Enter must queue on task 2
            await type_text(app, "followup for task 2")
            await pilot.press("enter")
            await pilot.pause(0.05)
            assert list(t2.queued) == ["followup for task 2"]

            # Release task 2's first turn: queued follow-up must run in task 2's same session_id
            release_t2_first.set()
            assert t2_followup_done.wait(timeout=3.0)
            assert seen == [
                (t2.session_id, "first task 2 prompt"),
                (t2.session_id, "followup for task 2"),
            ]

            # Session-recording rule: task 2 must NOT overwrite the folder's last session with t2.session_id
            recorded_ids = [e["id"] for e in list_sessions("coder", str(tmp_path))]
            assert recorded_ids == [chat.session_id]
            assert t2.session_id not in recorded_ids

    run_with_timeout(_run, timeout=15.0)
