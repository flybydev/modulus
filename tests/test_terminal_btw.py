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

