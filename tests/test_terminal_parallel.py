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

    def render_out() -> str:
        buf = io.StringIO()
        c = Console(file=buf, force_terminal=False, color_system=None, width=100)
        act = Activity(
            c,
            input_box=lambda: (
                chat._draft,
                list(chat._queued),
                chat._selected_queued,
                {
                    "cursor": chat._cursor,
                    "slash_idx": chat._slash_idx,
                    "parallel": chat._parallel_snapshot(),
                    "selected_parallel": chat._selected_parallel,
                    "viewing_parallel": chat._viewing_parallel,
                },
            ),
        )
        c.print(act._render())
        return buf.getvalue()

    # Parallel tasks appear below the input box
    initial = render_out()
    assert "parallel tasks:" in initial
    assert "#2" in initial
    assert "refactor parser" in initial
    assert "running read_file" in initial
    assert "#3" in initial
    assert "write docs" in initial
    assert initial.index("> ") < initial.index("parallel tasks:")

    # Down arrow selects #2, then #3; Up arrow goes back to #2 then unfocuses
    chat._feed_key("\x1b[B")
    assert chat._selected_parallel == 2
    assert "▸ ● #2" in render_out()

    chat._feed_key("\x1b[B")
    assert chat._selected_parallel == 3

    # Enter switches to #3's view and clears list selection so typing works normally
    chat._feed_key("\r")
    assert chat._viewing_parallel == 3
    assert chat._selected_parallel is None
    viewed = render_out()
    assert "write docs" in viewed
    assert "Updated docs/cli.md cleanly." in viewed
    assert "parallel #3" not in viewed
    assert "esc main" not in viewed
    # Shared input chrome stays intact below the swapped content pane
    assert "parallel tasks:" in viewed
    assert "[viewing]" in viewed
    assert viewed.index("Updated docs/cli.md cleanly.") < viewed.index("parallel tasks:")

    # Esc returns to main view
    chat._feed_key("\x1b")
    assert chat._viewing_parallel is None
    assert chat._selected_parallel is None

    # Select #2 and press x to stop it
    chat._feed_key("\x1b[B")
    assert chat._selected_parallel == 2
    chat._feed_key("x")
    assert cancel1.is_set()
    assert chat.tasks.tasks[2].status == "stopped"

    # Press d to dismiss stopped #2
    chat._feed_key("d")
    assert 2 not in chat.tasks.tasks
    assert chat._selected_parallel == 3

    # Typing a normal character unfocuses and enters the draft
    chat._feed_key("h")
    assert chat._selected_parallel is None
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

    # Enter parallel view #2
    chat._feed_key("\x1b[B")
    chat._feed_key("\r")
    assert chat._viewing_parallel == 2
    assert chat._selected_parallel is None

    # Left/right arrows swap parallel views when draft is empty
    chat._feed_key("\x1b[C")
    assert chat._viewing_parallel == 3
    assert chat._selected_parallel is None

    # Typing 'x' or 'd' enters the draft instead of stopping/dismissing a task
    chat._feed_key("xd")
    assert chat._draft == "xd"
    assert not cancel1.is_set()
    assert 3 in chat.tasks.tasks

    # Left/right arrows move the cursor inside the draft instead of swapping views
    chat._feed_key("\x1b[D")
    assert chat._viewing_parallel == 3
    assert chat._cursor == 1

    # Split bracketed paste end marker across two _feed_key calls
    chat._draft = ""
    chat._cursor = 0
    chat._feed_key("\x1b[200~hello world\x1b[20")
    assert chat._in_paste is True
    chat._feed_key("1~!")
    assert chat._in_paste is False
    assert chat._draft == "hello world!"

    # Activity buffers main-agent console prints while viewing a parallel task and flushes on return
    buf = io.StringIO()
    c = Console(file=buf, force_terminal=False, color_system=None, width=100)
    act = Activity(
        c,
        input_box=lambda: (
            chat._draft,
            list(chat._queued),
            chat._selected_queued,
            {
                "cursor": chat._cursor,
                "slash_idx": chat._slash_idx,
                "parallel": chat._parallel_snapshot(),
                "selected_parallel": chat._selected_parallel,
                "viewing_parallel": chat._viewing_parallel,
            },
        ),
    )
    act._print(0, ("main step output", ""))
    assert buf.getvalue() == ""
    assert len(act._buffered_prints) == 1

    chat._viewing_parallel = None
    act.flush_buffered()
    assert "main step output" in buf.getvalue()
    assert act._buffered_prints == []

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

    # Idle bottom toolbar includes parallel tasks
    import pytest
    pytest.importorskip("prompt_toolkit")
    toolbar = str(chat._box_bottom().value)
    assert "parallel tasks" in toolbar
    assert "#2" in toolbar
    assert "#3" in toolbar

    # /parallel #3 prints detail
    chat.parallel_command("#3")
    assert "all finished" in buf.getvalue()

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

    # Even with multiple foreground subagents active, Down arrow reaches parallel tasks
    act = Activity(chat.console)
    act.running = [
        Running("1", "s1", "a1", True, 0, time.monotonic()),
        Running("2", "s2", "a2", True, 0, time.monotonic()),
    ]
    chat._active_activity = act
    chat._draft = "wip"
    chat._cursor = 3

    chat._feed_key("\x1b[B")
    assert chat._selected_parallel == 2

    # Idle _box_bottom shows selection indicator and contextual hint
    import pytest
    pytest.importorskip("prompt_toolkit")
    toolbar = str(chat._box_bottom().value)
    assert "▸" in toolbar
    assert "enter view" in toolbar

    # Backspace unfocuses parallel selection without mutating _draft
    chat._feed_key("\x7f")
    assert chat._selected_parallel is None
    assert chat._draft == "wip"

    # Re-select and press x/d with non-empty _draft
    chat._feed_key("\x1b[B")
    assert chat._selected_parallel == 2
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
    # Idle mode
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

    # First two Downs advance through history to the draft without selecting parallel
    handlers[("down",)](event)
    assert buf.working_index == 1
    assert idle_chat._selected_parallel is None

    handlers[("down",)](event)
    assert buf.working_index == 2
    assert idle_chat._selected_parallel is None

    # Now at draft, Down selects the first parallel run
    handlers[("down",)](event)
    assert idle_chat._selected_parallel == 2

    # Busy mode
    busy_chat, _ = _chat()
    busy_chat._history = ["h1", "h2"]
    t_busy = busy_chat.tasks.new("task")
    t_busy.status = "running"
    busy_chat._feed_key("\x1b[A\x1b[A")
    assert busy_chat._history_idx == 0
    assert busy_chat._selected_parallel is None

    busy_chat._feed_key("\x1b[B")
    assert busy_chat._history_idx == 1
    assert busy_chat._selected_parallel is None

    busy_chat._feed_key("\x1b[B")
    assert busy_chat._history_idx is None
    assert busy_chat._selected_parallel is None

    busy_chat._feed_key("\x1b[B")
    assert busy_chat._selected_parallel == 2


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

    def render_out() -> str:
        buf = io.StringIO()
        c = Console(file=buf, force_terminal=False, color_system=None, width=100, height=200)
        act = Activity(c, input_box=lambda: (
            chat._draft, list(chat._queued), chat._selected_queued,
            {"parallel": chat._parallel_snapshot(), "viewing_parallel": chat._viewing_parallel},
        ))
        c.print(act._render())
        return buf.getvalue()

    chat._viewing_parallel = 2
    out = render_out()
    # Older lines than the live tail are kept, and so is text still streaming
    assert "> step s2" in out and "line 2-0" in out and "line 2-39" in out and "streaming 2" in out
    assert "line 3-0" not in out

    chat._feed_key("\x1b[C")
    assert chat._viewing_parallel == 3
    out = render_out()
    assert "line 3-0" in out and "line 2-0" not in out

    chat._feed_key("\x1b[D")
    assert chat._viewing_parallel == 2
    chat._feed_key("\x1b[D")
    assert chat._viewing_parallel == 3


def test_parallel_view_renders_identical_activity_formatting():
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
        return event

    chat.deployment.push = _push
    chat.parallel_command("plan modularization")
    assert saw_tool.wait(timeout=2.0)

    chat._viewing_parallel = 2

    def _snap():
        with chat._input_lock:
            return (
                "",
                [],
                None,
                {"parallel": chat._parallel_snapshot(), "viewing_parallel": chat._viewing_parallel},
            )

    host = Activity(Console(file=io.StringIO(), width=100, force_terminal=False), input_box=_snap)
    buf = io.StringIO()
    Console(file=buf, width=100, force_terminal=False).print(host._render())
    running_out = buf.getvalue()

    # Formatted Activity output, not raw "> step ..." / "> tool ..." lines
    assert "> step rules" not in running_out
    assert "> tool run_command" not in running_out
    assert "⏺ rules" in running_out
    assert "⏺ coder" in running_out
    assert "run_command" in running_out
    assert "rules ✓" in running_out

    gate.set()
    chat.tasks.tasks[2].thread.join(timeout=2.0)

    buf2 = io.StringIO()
    Console(file=buf2, width=100, force_terminal=False).print(host._render())
    done_out = buf2.getvalue()

    assert "⏺" in done_out
    assert "Plan complete." in done_out
    assert "500 tokens sent" in done_out
    assert "120 written" in done_out
    assert "$0.02" in done_out


def test_parallel_view_clips_to_terminal_height_preserving_tail_and_chrome():
    console = Console(file=io.StringIO(), width=80, height=24, force_terminal=False)
    p_act = Activity(console, capture=True)
    p_act.on_event({"event": "step", "flow": "code", "step": "lead", "agent": "coder", "depth": 0})
    p_act.on_event({"event": "turn", "flow": "code", "step": "lead", "turn": 1, "max": 5})
    p_act.on_event({"event": "delta", "flow": "code", "step": "lead", "kind": "thinking",
                    "text": "\n".join(f"thought line {i}" for i in range(15))})
    p_act.on_event({"event": "turn_done", "flow": "code", "step": "lead",
                    "input_tokens": 1200, "output_tokens": 300, "cost": 0.05})
    p_act.on_event({"event": "step_done", "flow": "code", "step": "lead", "agent": "coder", "depth": 0})

    long_md = "\n\n".join(f"Paragraph {i}: details for section {i}." for i in range(1, 25))
    task = {
        "id": 1,
        "prompt": "plan modularization",
        "status": "done",
        "elapsed": 12.0,
        "result": long_md,
        "error": None,
        "doing": "done",
        "live_text": "",
        "events": [],
        "history": [],
        "input_tokens": 1200,
        "output_tokens": 300,
        "cost": 0.05,
        "activity": p_act,
    }

    def _snap():
        return ("", [], None, {"parallel": [task], "viewing_parallel": 1})

    host = Activity(console, input_box=_snap)
    renderable = host._render()
    opts = console.options.update(width=80)
    lines = console.render_lines(renderable, opts, pad=False)
    assert len(lines) <= 24

    rendered = "\n".join("".join(seg.text for seg in ln if not seg.control) for ln in lines)
    assert "earlier lines" in rendered
    assert "Paragraph 24: details for section 24." in rendered
    assert "$0.05" in rendered
    assert "esc return to main" in rendered


def test_print_parallel_detail_uses_activity_and_markdown_formatting():
    chat, out = _chat()
    p_act = Activity(chat.console, capture=True)
    p_act.on_event({"event": "step", "flow": "code", "step": "rules", "type": "function", "depth": 0})
    p_act.on_event({"event": "step_done", "flow": "code", "step": "rules", "type": "function", "depth": 0})
    p_act.on_event({"event": "turn_done", "flow": "code", "step": "rules", "input_tokens": 100, "output_tokens": 50, "cost": 0.01})
    t = chat.tasks.new("check")
    t.status = "done"
    t.started = time.monotonic() - 2.0
    t.elapsed = 2.0
    t.result = "All **good**."
    t.doing = "done"
    t.spent = {"cost": 0.01, "requests": 1, "input": 100, "output": 50}
    t.activity = p_act
    chat._print_parallel_detail(t.id)
    text = out.getvalue()
    assert "⏺ rules" in text
    assert "All good." in text
    assert "$0.01" in text

