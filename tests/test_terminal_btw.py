# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import importlib
import io
import json
import threading
import time
from types import SimpleNamespace

from rich.console import Console

from modulus.core.resources.memory.conversation import LocalConversationMemory
from modulus.core.resources.runtime.terminal import DONE, Activity, TerminalChat, append_log
from tests.tui_helpers import _chat, _get_kb_handlers, _render_activity_to_text

run_cmd = importlib.import_module("modulus.cli.commands.run")


def test_btw_command_runs_in_isolated_session_and_prints_reply():
    chat, buf = _chat()
    seen = []
    done = threading.Event()

    def _push(node, text, session_id, on_event, event):
        seen.append((text, session_id))
        event.response = f"answer:{text}"
        done.set()

    chat.deployment.push = _push

    assert chat.handle("/btw what is 2+2?") is True
    assert done.wait(timeout=5)
    # Give the worker thread a moment to print the reply after setting event.response
    for _ in range(50):
        if "answer:what is 2+2?" in buf.getvalue():
            break
        time.sleep(0.01)

    assert len(seen) == 1
    assert seen[0][0] == "what is 2+2?"
    assert seen[0][1] != chat.session_id
    assert seen[0][1].startswith(f"{chat.session_id}-btw-")
    assert "answer:what is 2+2?" in buf.getvalue()


def test_btw_bottom_subwindow_and_esc_dismiss():
    chat, _ = _chat()
    chat._in_watch = True

    chat.btw_command("quick q")
    assert chat._btw_panel is not None
    assert chat._btw_panel["question"] == "quick q"

    activity = Activity(
        chat.console,
        input_box=lambda: (chat._draft, list(chat._queued), chat._selected_queued, {"btw": dict(chat._btw_panel) if chat._btw_panel else None}),
    )
    render_buf = io.StringIO()
    render_console = Console(file=render_buf, force_terminal=False, color_system=None, width=80)
    render_console.print(activity._render())
    out = render_buf.getvalue()
    assert "esc to dismiss" in out
    assert "quick q" in out

    chat._feed_key("\x1b")
    assert chat._btw_panel is None


def test_btw_renders_wrapped_and_adaptive_height():
    from modulus.core.resources.runtime.terminal.view_state import TerminalViewState

    state = TerminalViewState()
    state.open_btw(1, "long answer")
    lines = [f"line {i}: " + ("x" * 20) for i in range(12)]
    state.update_btw(1, status="done", answer="\n".join(lines), elapsed=1.2)

    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, color_system=None, width=80, height=40)
    activity = Activity(
        console,
        input_box=lambda: ("", [], None, {"btw": state.btw_snapshot()}),
    )
    console.print(activity._render())
    out = buf.getvalue()
    # On a 40-row terminal, max_lines is 20, so all 12 lines should be visible (not capped at 6)
    assert "line 0:" in out
    assert "line 11:" in out
    assert state.dismiss_btw() is True
    assert state.btw_panel is None


def test_main_view_render_is_bounded_to_console_height():
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, color_system=None, width=60, height=12)
    btw = {"id": 1, "question": "q", "status": "done", "answer": "\n".join(f"ans {i}" for i in range(25)), "elapsed": 0.5}
    activity = Activity(
        console,
        input_box=lambda: ("draft", [], None, {"btw": btw}),
    )
    for i in range(30):
        activity.on_event({"type": "tool_call", "name": f"tool_{i}", "args": {}})
    rendered = activity._render()
    rendered_lines = console.render_lines(rendered, console.options.update(width=60), pad=False)
    assert len(rendered_lines) <= 12


def test_esc_dismisses_btw_before_exiting_parallel_view():
    from modulus.core.resources.runtime.terminal import TerminalChat
    chat = TerminalChat(object(), "chat", console=Console(file=io.StringIO(), force_terminal=False, color_system=None))
    chat._view.open_parallel(1)
    chat._view.open_btw(1, "side question")
    # First Esc dismisses the /btw overlay while staying in parallel view
    chat._feed_key("\x1b")
    assert chat._btw_panel is None
    assert chat._viewing_parallel == 1
    # Second Esc exits parallel view
    chat._feed_key("\x1b")
    assert chat._viewing_parallel is None


