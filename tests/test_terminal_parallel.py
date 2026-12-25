# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import importlib
import io
import threading
import time
from types import SimpleNamespace

from rich.console import Console

from modulus.core.resources.runtime.terminal import Activity
from tests.tui_helpers import _chat, _get_kb_handlers

run_cmd = importlib.import_module("modulus.cli.commands.run")


def test_parallel_command_runs_in_background_and_lists_status():
    chat, buf = _chat()

    def _push(node, text, session_id, on_event, event):
        event.response = f"reply:{text}"

    chat.deployment.push = _push

    assert chat.handle("/parallel hello world") is True
    assert 2 in chat.tasks.tasks
    chat.tasks.tasks[2].thread.join(timeout=5)

    assert chat.tasks.tasks[2].status == "done"
    assert chat.tasks.tasks[2].result == "reply:hello world"

    buf.truncate(0)
    buf.seek(0)
    assert chat.handle("/parallel") is True
    out = buf.getvalue()
    assert "#2" in out
    assert "done" in out
    assert "hello world" in out


def test_parallel_tasks_list_below_input_and_view_switching():
    chat, _ = _chat()
    cancel1 = threading.Event()
    t1 = chat.tasks.new("refactor parser")
    t1.status = "running"
    t1.started = time.monotonic() - 4.0
    t1.event = SimpleNamespace(cancel=cancel1)
    t1.doing = "running read_file"
    t1.spent = {"cost": 0.01, "requests": 1, "input": 1200, "output": 300}

    t2 = chat.tasks.new("write docs")
    t2.status = "done"
    t2.started = time.monotonic() - 10.0
    t2.elapsed = 6.0
    t2.result = "Updated docs/cli.md cleanly."
    t2.doing = "done"
    t2.spent = {"cost": 0.0, "requests": 1, "input": 500, "output": 100}

    snap = chat.tasks.snapshot()
    assert [item["id"] for item in snap] == [1, 2, 3]
    assert snap[1]["doing"] == "running read_file"
    assert snap[2]["title"] == "write docs"

    def render_out() -> str:
        c = Console(file=io.StringIO(), width=100, force_terminal=False, color_system=None)
        act = Activity(
            c,
            input_box=lambda: (
                chat._draft,
                list(chat._queued),
                chat._selected_queued,
                {
                    "cursor": chat._cursor,
                    "tasks": chat.tasks.snapshot(),
                    "selected_task": chat._selected_task,
                    "focused_task": chat.tasks.focused,
                },
            ),
        )
        c.print(act._render())
        return c.file.getvalue()

    initial = render_out()
    assert "tasks:" in initial
    assert "#2" in initial
    assert "refactor parser" in initial
    assert "running read_file" in initial
    assert "#3" in initial
    assert "write docs" in initial
    assert initial.index("> ") < initial.index("tasks:")

    # Down arrow selects #1, then #2, then #3
    chat._feed_key("\x1b[B")
    assert chat._selected_task == 1
    chat._feed_key("\x1b[B")
    assert chat._selected_task == 2
    selected_out = render_out()
    assert "▸ ● #2" in selected_out

    chat._feed_key("\x1b[B")
    assert chat._selected_task == 3

    # Enter focuses #3 and clears list selection so typing works normally
    chat._feed_key("\r")
    assert chat.tasks.focused == 3
    assert chat._selected_task is None
    focused_out = render_out()
    assert "[focused]" in focused_out

    # Select #2 and press x to stop it
    chat._feed_key("\x1b[B")
    assert chat._selected_task == 1
    chat._feed_key("\x1b[B")
    assert chat._selected_task == 2
    chat._feed_key("x")
    assert cancel1.is_set()
    assert chat.tasks.tasks[2].status == "stopped"

    # Press d to dismiss stopped #2
    chat._feed_key("d")
    assert 2 not in chat.tasks.tasks
    assert chat._selected_task == 3

    # Typing a normal character unfocuses and enters the draft
    chat._feed_key("h")
    assert chat._selected_task is None
    assert chat._draft == "h"


def test_parallel_view_typing_paste_and_buffering():
    chat, _ = _chat()
    cancel1 = threading.Event()
    t1 = chat.tasks.new("task one")
    t1.status = "running"
    t1.started = time.monotonic()
    t1.event = SimpleNamespace(cancel=cancel1)
    t1.doing = "working"

    t2 = chat.tasks.new("task two")
    t2.status = "done"
    t2.started = time.monotonic()
    t2.elapsed = 1.0
    t2.result = "all good"
    t2.doing = "done"

    # Select and focus task #2
    chat._feed_key("\x1b[B")
    chat._feed_key("\x1b[B")
    chat._feed_key("\r")
    assert chat.tasks.focused == 2
    assert chat._selected_task is None

    # Typing 'x' or 'd' enters the draft instead of stopping/dismissing a task
    chat._feed_key("xd")
    assert chat._draft == "xd"
    assert not cancel1.is_set()
    assert 3 in chat.tasks.tasks

    # Left/right arrows move the cursor inside the draft
    chat._feed_key("\x1b[D")
    assert chat.tasks.focused == 2
    assert chat._cursor == 1

    # Split bracketed paste end marker across two _feed_key calls
    chat._draft = ""
    chat._cursor = 0
    chat._feed_key("\x1b[200~hello world\x1b[20")
    assert chat._in_paste is True
    chat._feed_key("1~!")
    assert chat._in_paste is False
    assert chat._draft == "hello world!"

    # _drain_immediate_commands expands paste placeholders before calling handle()
    seen: list[str] = []
    chat.handle = lambda cmd: seen.append(cmd) or True
    token = chat._pastes.store("line1\nline2\nline3\nline4")
    chat._immediate_commands.append(f"/btw {token}")
    chat._drain_immediate_commands()
    assert seen == ["/btw line1\nline2\nline3\nline4"]


def test_parallel_subcommands_view_stop_clear_and_idle_toolbar():
    chat, buf = _chat()
    cancel1 = threading.Event()
    t1 = chat.tasks.new("task one")
    t1.status = "running"
    t1.started = time.monotonic() - 2.0
    t1.event = SimpleNamespace(cancel=cancel1)
    t1.doing = "thinking"

    t2 = chat.tasks.new("task two")
    t2.status = "done"
    t2.started = time.monotonic() - 5.0
    t2.elapsed = 3.0
    t2.result = "all finished"
    t2.doing = "done"

    # Legacy loop (Decision 7): /parallel prints that it needs the full-screen chat
    chat._in_legacy_loop = True
    chat.parallel_command("hello")
    assert "full-screen chat" in buf.getvalue()
    chat._in_legacy_loop = False
    buf.truncate(0)
    buf.seek(0)

    # /parallel #3 focuses task #3
    chat.parallel_command("#3")
    assert chat.tasks.focused == 3

    # /parallel stop #2 cancels #2
    chat.parallel_command("stop #2")
    assert cancel1.is_set()
    assert chat.tasks.tasks[2].status == "stopped"

    # /parallel clear removes finished tasks
    chat.parallel_command("clear")
    assert [tid for tid in chat.tasks.tasks if tid != 1] == []


def test_parallel_keys_with_draft_subagents_and_idle_selection():
    from modulus.core.resources.runtime.terminal import HELP, Running

    chat, buf = _chat()
    cancel1 = threading.Event()
    t1 = chat.tasks.new("bg task")
    t1.status = "running"
    t1.started = time.monotonic() - 1.0
    t1.event = SimpleNamespace(cancel=cancel1)
    t1.doing = "thinking"

    # Even with multiple foreground subagents active, Down arrow reaches task selection
    act = Activity(chat.console)
    act.running = [
        Running("1", "s1", "a1", True, 0, time.monotonic()),
        Running("2", "s2", "a2", True, 0, time.monotonic()),
    ]
    chat._active_activity = act
    chat._draft = "wip"
    chat._cursor = 3

    chat._feed_key("\x1b[B")
    assert chat._selected_task == 1
    chat._feed_key("\x1b[B")
    assert chat._selected_task == 2

    # Backspace unfocuses task selection without mutating _draft
    chat._feed_key("\x7f")
    assert chat._selected_task is None
    assert chat._draft == "wip"

    # Re-select #2 and press x/d with non-empty _draft
    chat._feed_key("\x1b[B")
    chat._feed_key("\x1b[B")
    assert chat._selected_task == 2
    chat._feed_key("x")
    assert cancel1.is_set()
    assert chat.tasks.tasks[2].status == "stopped"
    assert chat._draft == "wip"

    chat._feed_key("d")
    assert 2 not in chat.tasks.tasks
    assert chat._draft == "wip"

    # HELP documents the new /parallel subcommands
    parallel_help = dict(HELP)["/parallel"]
    assert "#id" in parallel_help
    assert "stop" in parallel_help
    assert "clear" in parallel_help


def test_parallel_command_updates_progress_from_real_events():
    gate = threading.Event()
    saw_tool = threading.Event()
    chat, _ = _chat()

    def _push(node, text, session_id, on_event, event):
        on_event({"event": "step", "step": "coder", "agent": "coder"})
        on_event({"event": "turn", "turn": 1, "max": 10})
        on_event({"event": "delta", "kind": "thinking", "text": "planning"})
        on_event({"event": "tool", "name": "read_file"})
        saw_tool.set()
        gate.wait(timeout=2.0)
        on_event({"event": "tool_done", "name": "read_file", "result": "ok"})
        on_event({"event": "delta", "kind": "text", "text": "All done."})
        on_event({"event": "turn_done", "input_tokens": 500, "output_tokens": 120, "cost": 0.02})
        event.response = "All done."
        return event

    chat.deployment.push = _push
    chat.parallel_command("check status")
    assert saw_tool.wait(timeout=2.0)

    with chat._input_lock:
        info = chat.tasks.tasks[2]
        assert info.doing == "running read_file"

    gate.set()
    chat.tasks.tasks[2].thread.join(timeout=2.0)

    with chat._input_lock:
        info = chat.tasks.tasks[2]
        assert info.status == "done"
        assert info.doing == "done"
        assert info.spent["input"] == 500
        assert info.spent["output"] == 120
        assert info.spent["cost"] == 0.02


def test_history_before_parallel_selection_on_down_arrow():
    # Idle legacy mode: Down arrow advances through history without selecting any task
    idle_chat, _ = _chat()
    t_idle = idle_chat.tasks.new("task")
    t_idle.status = "running"
    handlers = _get_kb_handlers(idle_chat)

    class FakeHistBuf:
        def __init__(self):
            self.complete_state = None
            self.working_index = 0
            self.working_lines = ["old1", "old2", ""]
            self.document = SimpleNamespace(on_last_line=True)
            self.auto_down_calls = 0

        def auto_down(self):
            self.auto_down_calls += 1
            if self.working_index < len(self.working_lines) - 1:
                self.working_index += 1

    buf = FakeHistBuf()
    event = SimpleNamespace(current_buffer=buf, app=SimpleNamespace(invalidate=lambda: None))

    handlers[("down",)](event)
    assert buf.working_index == 1
    assert idle_chat._selected_task is None

    handlers[("down",)](event)
    assert buf.working_index == 2
    assert idle_chat._selected_task is None

    # Legacy idle mode is one task only: Down does not select a task
    handlers[("down",)](event)
    assert idle_chat._selected_task is None

    # Busy mode: Down advances through history to the draft before selecting a task
    busy_chat, _ = _chat()
    busy_chat._history = ["h1", "h2"]
    t_busy = busy_chat.tasks.new("task")
    t_busy.status = "running"
    busy_chat._feed_key("\x1b[A\x1b[A")
    assert busy_chat._history_idx == 0
    assert busy_chat._selected_task is None

    busy_chat._feed_key("\x1b[B")
    assert busy_chat._history_idx == 1
    assert busy_chat._selected_task is None

    busy_chat._feed_key("\x1b[B")
    assert busy_chat._history_idx is None
    assert busy_chat._selected_task is None

    busy_chat._feed_key("\x1b[B")
    assert busy_chat._selected_task == 1


def test_multiple_parallel_agents_full_history_and_view_swapping():
    chat, _ = _chat()
    chat.deployment.push = lambda node, text, session, on_event, event: None
    for _ in (1, 2):
        t = chat.tasks.new("task")
        t.title = f"task {t.id}"
        t.status = "running"
        t.started = time.monotonic()
        t.doing = "running"
        t.transcript = [f"> step s{t.id}"] + [f"line {t.id}-{n}" for n in range(40)] + [f"streaming {t.id}"]

    chat.tasks.focus(2)
    assert chat.tasks.current.id == 2
    assert "> step s2" in chat.tasks.current.transcript
    assert "line 2-0" in chat.tasks.current.transcript
    assert "line 3-0" not in chat.tasks.current.transcript

    chat.tasks.next()
    assert chat.tasks.focused == 3
    assert "line 3-0" in chat.tasks.current.transcript
    assert "line 2-0" not in chat.tasks.current.transcript

    chat.tasks.previous()
    assert chat.tasks.focused == 2
    chat.tasks.previous()
    assert chat.tasks.focused == 1


def test_parallel_view_renders_identical_activity_formatting(monkeypatch):
    # Every step, plumbing too, as /trace and MODULUS_SHOW_STEPS=1 show them
    monkeypatch.setenv("MODULUS_SHOW_STEPS", "1")
    gate = threading.Event()
    saw_tool = threading.Event()
    chat, _ = _chat()

    def _push(node, text, session_id, on_event, event):
        on_event({"event": "step", "flow": "code", "step": "rules", "type": "function", "depth": 0})
        on_event({"event": "step_done", "flow": "code", "step": "rules", "type": "function", "depth": 0})
        on_event({"event": "step", "flow": "code", "step": "lead", "agent": "coder", "depth": 0})
        on_event({"event": "turn", "flow": "code", "step": "lead", "turn": 1, "max": 10})
        on_event({"event": "delta", "flow": "code", "step": "lead", "kind": "text", "text": "Checking files."})
        on_event({"event": "tool", "flow": "code", "step": "lead", "name": "run_command", "arguments": {"command": "ls"}})
        saw_tool.set()
        gate.wait(timeout=2.0)
        on_event({"event": "tool_done", "flow": "code", "step": "lead", "name": "run_command", "result": "ok"})
        on_event({"event": "turn_done", "flow": "code", "step": "lead", "input_tokens": 500, "output_tokens": 120, "cost": 0.02})
        on_event({"event": "step_done", "flow": "code", "step": "lead", "agent": "coder", "depth": 0})
        event.response = "Plan complete."
        event.responded = True
        return event

    chat.deployment.push = _push
    chat.parallel_command("plan modularization")
    assert saw_tool.wait(timeout=2.0)

    def _render_task_transcript(tid: int) -> str:
        b = io.StringIO()
        c = Console(file=b, width=100, force_terminal=False, color_system=None)
        for item in chat.tasks.tasks[tid].transcript:
            c.print(item)
        return b.getvalue()

    running_out = _render_task_transcript(2)
    # Formatted Activity output, not raw "> step ..." / "> tool ..." lines
    assert "> step rules" not in running_out
    assert "> tool run_command" not in running_out
    assert "⏺ rules" in running_out
    assert "⏺ coder" in running_out
    assert "run_command" in running_out

    gate.set()
    chat.tasks.tasks[2].thread.join(timeout=2.0)

    done_out = _render_task_transcript(2)
    assert "⏺" in done_out
    assert "Plan complete." in done_out
    assert "500 tokens sent" in done_out
    assert "120 written" in done_out
    assert "$0.02" in done_out
    # When it finished, instead of the old "/trace for every step" hint
    import re
    assert re.search(r"done at \d\d:\d\d", done_out) and "/trace for every step" not in done_out


def test_parallel_view_clips_to_terminal_height_preserving_tail_and_chrome():
    console = Console(file=io.StringIO(), width=80, height=24, force_terminal=False)
    tasks = [
        {
            "id": 1,
            "title": "main",
            "status": "idle",
            "elapsed": 0.0,
            "doing": "",
            "waiting_question": False,
        },
        {
            "id": 2,
            "title": "plan modularization",
            "status": "running",
            "elapsed": 3.0,
            "doing": "thinking",
            "waiting_question": False,
        },
    ]

    def _snap():
        return ("", [], None, {"tasks": tasks, "selected_task": None, "focused_task": 2})

    host = Activity(console, input_box=_snap)
    for i in range(40):
        host.on_event({"event": "step", "flow": "code", "step": f"step_{i}", "type": "agent", "depth": 0})
        host.on_event({"event": "step_done", "flow": "code", "step": f"step_{i}", "type": "agent", "depth": 0})
    renderable = host._render()
    opts = console.options.update(width=80)
    lines = console.render_lines(renderable, opts, pad=False)
    assert len(lines) <= 24

    rendered = "\n".join("".join(seg.text for seg in ln if not seg.control) for ln in lines)
    assert ">" in rendered
    assert "tasks:" in rendered
    assert "plan modularization" in rendered
    assert "esc return to main" not in rendered


def test_legacy_loop_does_not_restore_or_spawn_background_tasks(tmp_path, monkeypatch):
    from modulus.core.runs import RunStore
    from modulus.core.sessions import record_session

    monkeypatch.setenv("MODULUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path / "ws"))
    monkeypatch.setenv("MODULUS_TUI_LEGACY", "1")

    chat, _ = _chat()
    chat.session_id = "legacy-sess"
    chat.tasks.tasks[1].session_id = "legacy-sess"
    record_session(
        chat.deployment.name,
        str(tmp_path / "ws"),
        "legacy-sess",
        tasks=[
            {"id": 1, "title": "main", "session_id": "legacy-sess"},
            {"id": 2, "title": "bg work", "session_id": "legacy-sess-p2"},
        ],
    )
    store = RunStore(tmp_path / "runs", chat.deployment.name)
    rec = store.create("run-legacy-p2", "term", "unfinished bg", "legacy-sess-p2")
    rec.data["status"] = "interrupted"
    rec.save()
    chat.deployment.run_store = store

    resumed_ids: list[str] = []
    chat.deployment.resume = lambda rid, *a, **kw: resumed_ids.append(rid)

    chat._restore_tasks()
    assert list(chat.tasks.tasks.keys()) == [1]
    assert resumed_ids == []


def test_print_parallel_detail_uses_activity_and_markdown_formatting(monkeypatch):
    # Every step, plumbing too, as /trace and MODULUS_SHOW_STEPS=1 show them
    monkeypatch.setenv("MODULUS_SHOW_STEPS", "1")
    from modulus.core.resources.runtime.terminal.task import _TaskConsole

    chat, _ = _chat()
    t = chat.tasks.new("check")
    task_console = _TaskConsole(chat, t)
    p_act = Activity(task_console)
    p_act.on_event({"event": "step", "flow": "code", "step": "rules", "type": "function", "depth": 0})
    p_act.on_event({"event": "step_done", "flow": "code", "step": "rules", "type": "function", "depth": 0})
    p_act.on_event({"event": "turn_done", "flow": "code", "step": "rules", "input_tokens": 100, "output_tokens": 50, "cost": 0.01})
    event = SimpleNamespace(response="All **good**.", error=None, cancel=threading.Event(), responded=True)
    chat.print_reply(event, p_act, console=task_console, report_status=False)

    buf = io.StringIO()
    c = Console(file=buf, width=100, force_terminal=False, color_system=None)
    for item in t.transcript:
        c.print(item)
    text = buf.getvalue()
    assert "⏺ rules" in text
    assert "All good." in text

