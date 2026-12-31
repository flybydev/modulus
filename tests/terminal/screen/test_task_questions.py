# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Questions of tasks side by side in the full-screen chat, also of the ones in the background."""
import sys
import threading
import time

import pytest
from code_tools.shell.commands import run_command

from modulus.terminal.screen.textual_app import ModulusTerminalApp
from tests.support.tui import make_demo_chat, run_with_timeout, screen_text, until

pytestmark = pytest.mark.slow


def test_textual_two_tasks_asking_at_once_route_answers_independently():
    """Two tasks asking concurrently each receive their own answer."""
    async def _run():
        chat = make_demo_chat(120, 30)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause(0.05)

            t1 = chat.tasks.tasks[1]
            t1.status = "running"
            t2 = chat.tasks.new("second task")
            t2.status = "running"

            ans1: list[str] = []
            ans2: list[str] = []
            done1 = threading.Event()
            done2 = threading.Event()

            def _w1():
                ans1.append(chat._make_task_asker(t1)("Question for task 1?", ["Alpha", "Beta"]))
                done1.set()

            def _w2():
                ans2.append(chat._make_task_asker(t2)("Question for task 2?", ["Gamma", "Delta"]))
                done2.set()

            th1 = threading.Thread(target=_w1, daemon=True)
            th2 = threading.Thread(target=_w2, daemon=True)
            # Task 1 asks strictly first
            th1.start()
            await until(lambda: t1.status == "waiting", "task 1 is waiting")

            # Task 2 asks second while task 1 is focused
            th2.start()
            await until(lambda: t2.status == "waiting", "task 2 is waiting")
            await until(lambda: "Question for task 1?" in screen_text(app), "task 1's question is shown")
            await pilot.pause(0.05)

            # While task 1 is focused, task 1's question is shown and task 2's never appears
            screen1 = screen_text(app)
            assert "Question for task 1?" in screen1
            assert "Question for task 2?" not in screen1

            # Switch to task 2 and answer task 2 FIRST (out of arrival order)
            await pilot.press("alt+right")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 2
            assert "Question for task 2?" in screen_text(app)
            await pilot.press("1")
            await pilot.pause(0.05)
            assert done2.wait(timeout=2.0)
            assert ans2 == ["Gamma"]
            assert not done1.is_set()
            assert t1.status == "waiting"

            # Switch back to task 1 and answer task 1 ('2' -> "Beta")
            await pilot.press("alt+left")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 1
            assert "Question for task 1?" in screen_text(app)
            await pilot.press("2")
            await pilot.pause(0.05)
            assert done1.wait(timeout=2.0)
            assert ans1 == ["Beta"]
            th1.join(timeout=2.0)
            th2.join(timeout=2.0)

    run_with_timeout(_run, timeout=15.0)


def test_textual_run_command_approval_in_task_2(tmp_path, monkeypatch):
    """A real run_command approval prompt from code_tools in task 2 can be approved after switching."""

    from modulus.core.resources.human import asking

    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))

    async def _run():
        chat = make_demo_chat(120, 30)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause(0.05)

            t2 = chat.tasks.new("run python snippet")
            t2.status = "running"
            result_box: list[str] = []
            cmd_done = threading.Event()
            cmd = f'{sys.executable} -c "print(\'approved_ok\')"'

            def _worker():
                with asking(chat._make_task_asker(t2)):
                    result_box.append(run_command(cmd))
                cmd_done.set()

            th = threading.Thread(target=_worker, daemon=True)
            th.start()

            deadline = time.monotonic() + 3.0
            while t2.status != "waiting" and time.monotonic() < deadline:
                await pilot.pause(0.02)
            assert t2.status == "waiting"

            # Switch to task 2 and approve ('1' = Yes)
            await pilot.press("alt+right")
            await pilot.pause(0.05)
            await pilot.press("1")
            await pilot.pause(0.05)

            assert cmd_done.wait(timeout=5.0)
            th.join(timeout=2.0)
            assert result_box and "approved_ok" in result_box[0]

    run_with_timeout(_run, timeout=15.0)


def test_textual_quit_while_task_2_waits_raises_no_one_to_ask():
    """Quitting while task 2 is waiting cancels its question with NoOneToAsk and exits promptly."""
    from modulus.core.resources.human import NoOneToAsk

    async def _run():
        chat = make_demo_chat(120, 30)
        app = ModulusTerminalApp(chat)
        exc_box: list[BaseException] = []
        worker_done = threading.Event()

        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause(0.05)

            t2 = chat.tasks.new("waiting task")
            t2.status = "running"

            def _worker():
                try:
                    chat._make_task_asker(t2)("Approve dangerous action?", ["Yes", "No"])
                except BaseException as exc:
                    exc_box.append(exc)
                finally:
                    worker_done.set()

            th = threading.Thread(target=_worker, daemon=True)
            th.start()

            deadline = time.monotonic() + 5.0
            while t2.status != "waiting" and time.monotonic() < deadline:
                await pilot.pause(0.02)
            assert t2.status == "waiting"

            # Quit via Ctrl+Q while task 1 is focused and task 2 is waiting: promptly, not when the question times out
            # (seconds, not a tight bound: a CI runner with two cores and tests in parallel is slow)
            t0 = time.monotonic()
            await pilot.press("ctrl+q")
            await pilot.pause(0.05)

            assert worker_done.wait(timeout=5.0)
            th.join(timeout=5.0)
            assert time.monotonic() - t0 < 5.0
            assert len(exc_box) == 1 and isinstance(exc_box[0], NoOneToAsk)
        assert app.return_value is True and app._user_quit is True
        assert not app.is_running

    run_with_timeout(_run, timeout=20.0)


def test_textual_questions_of_a_background_task_need_approval_until_all_are_answered():
    """Task 2 asks while task 1 is focused: no panel there, but the task list and the terminal say so. Switching shows
    the first question, and answering it shows the second and keeps status='waiting'."""
    import io

    from modulus.terminal.screen.terminal_status import TerminalReports

    async def _run():
        chat = make_demo_chat(120, 30)
        osc_buf = io.StringIO()
        osc_buf.isatty = lambda: True  # type: ignore[method-assign]
        chat.reports = TerminalReports(stream=osc_buf, title="Modulus")
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause(0.05)

            t2 = chat.tasks.new("two-question task")
            t2.status = "running"
            ans_a: list[str] = []
            ans_b: list[str] = []
            done_a = threading.Event()
            done_b = threading.Event()

            def _qa():
                ans_a.append(chat._make_task_asker(t2)("First question?", ["Yes", "No"]))
                done_a.set()

            def _qb():
                ans_b.append(chat._make_task_asker(t2)("Second question?", ["Allow", "Deny"]))
                done_b.set()

            th_a = threading.Thread(target=_qa, daemon=True)
            th_b = threading.Thread(target=_qb, daemon=True)
            th_a.start()
            await until(lambda: len(t2.questions) == 1, "the first question is asked")
            await until(lambda: "needs approval" in screen_text(app), "the task list shows it")
            await until(lambda: "a task needs you" in osc_buf.getvalue(), "the terminal is told")
            assert t2.status == "waiting" and "First question?" not in screen_text(app)
            assert "\x1b]7501;" in osc_buf.getvalue() and "\x1b]0;" in osc_buf.getvalue()
            th_b.start()
            await until(lambda: len(t2.questions) == 2, "the second question is asked")

            # Focus task 2 and answer the first question
            await pilot.press("alt+right")
            await pilot.pause(0.05)
            assert chat.tasks.focused == t2.id
            assert "First question?" in screen_text(app)
            await pilot.press("1")
            await pilot.pause(0.05)
            assert done_a.wait(timeout=2.0)
            assert ans_a == ["Yes"]

            # Second question is still queued: task 2 must remain 'waiting'
            assert t2.status == "waiting"
            assert "Second question?" in screen_text(app)

            # Answer second question: task 2 transitions back to 'running'
            await pilot.press("2")
            await pilot.pause(0.05)
            assert done_b.wait(timeout=2.0)
            assert ans_b == ["Deny"]
            assert t2.status == "running"
            th_a.join(timeout=2.0)
            th_b.join(timeout=2.0)

    run_with_timeout(_run, timeout=15.0)


def test_textual_osc_blocked_survives_focused_activity_and_clears_on_bg_done():
    """OSC 'blocked' is not overwritten by focused task activity, and clears when bg task finishes."""
    import io

    from modulus.terminal.screen.terminal_status import TerminalReports

    chat = make_demo_chat(120, 30)
    osc_buf = io.StringIO()
    osc_buf.isatty = lambda: True  # type: ignore[method-assign]
    chat.reports = TerminalReports(stream=osc_buf, title="Modulus")

    t2 = chat.tasks.new("bg waiting")
    t2.status = "waiting"
    chat._update_task_reports()
    assert "a task needs you" in osc_buf.getvalue()

    # Focused task's Activity proxy must not overwrite 'blocked' while task 2 is waiting
    osc_buf.seek(0)
    osc_buf.truncate(0)
    proxy = chat._task_reports_proxy()
    proxy.status("working", "coder is working")
    assert osc_buf.getvalue() == ""

    # Once task 2 finishes and no tasks remain running/waiting, _update_task_reports emits idle
    t2.status = "done"
    chat._update_task_reports()
    assert "idle" in osc_buf.getvalue()
