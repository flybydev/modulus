# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import importlib
import io
import threading
from types import SimpleNamespace

from rich.console import Console

from modulus.core.resources.runtime.terminal import Activity
from tests.tui_helpers import _chat, _get_kb_handlers, _render_activity_to_text

run_cmd = importlib.import_module("modulus.cli.commands.run")


def test_prompt_session_survives_missing_private_vt100_cache(monkeypatch):
    import sys
    import types

    # Fake prompt_toolkit modules so this runs whether or not prompt_toolkit is installed,
    # while simulating a future version that removed _IS_PREFIX_OF_LONGER_MATCH_CACHE.
    fake_pt = types.ModuleType("prompt_toolkit")

    class FakeSession:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    fake_pt.PromptSession = FakeSession
    fake_comp = types.ModuleType("prompt_toolkit.completion")
    fake_comp.Completer = object
    fake_comp.Completion = lambda *a, **kw: (a, kw)
    fake_hist = types.ModuleType("prompt_toolkit.history")
    fake_hist.FileHistory = lambda p: p
    fake_hist.InMemoryHistory = lambda: []
    fake_kb = types.ModuleType("prompt_toolkit.key_binding")

    class FakeKB:
        def add(self, *keys):
            return lambda fn: fn

    fake_kb.KeyBindings = FakeKB
    fake_keys = types.ModuleType("prompt_toolkit.keys")
    fake_keys.Keys = SimpleNamespace(ControlJ="c-j")
    fake_styles = types.ModuleType("prompt_toolkit.styles")
    fake_styles.Style = SimpleNamespace(from_dict=lambda d: d)
    fake_input = types.ModuleType("prompt_toolkit.input")
    fake_ansi = types.ModuleType("prompt_toolkit.input.ansi_escape_sequences")
    fake_ansi.ANSI_SEQUENCES = {}
    # vt100_parser without _IS_PREFIX_OF_LONGER_MATCH_CACHE
    fake_vt = types.ModuleType("prompt_toolkit.input.vt100_parser")

    for name, mod in {
        "prompt_toolkit": fake_pt,
        "prompt_toolkit.completion": fake_comp,
        "prompt_toolkit.history": fake_hist,
        "prompt_toolkit.key_binding": fake_kb,
        "prompt_toolkit.keys": fake_keys,
        "prompt_toolkit.styles": fake_styles,
        "prompt_toolkit.input": fake_input,
        "prompt_toolkit.input.ansi_escape_sequences": fake_ansi,
        "prompt_toolkit.input.vt100_parser": fake_vt,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)

    chat, _ = _chat()
    session = chat._prompt_session()
    assert isinstance(session, FakeSession)


def test_workspace_files_respects_gitignore(tmp_path):
    import subprocess

    from modulus.core.resources.runtime.terminal import _workspace_files

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("ignored.txt\nbuild/\n")
    (tmp_path / "tracked.py").write_text("x = 1\n")
    (tmp_path / "untracked.py").write_text("y = 2\n")
    (tmp_path / "ignored.txt").write_text("secret\n")
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "out.bin").write_text("bin\n")

    files = _workspace_files(str(tmp_path))
    assert "tracked.py" in files
    assert "untracked.py" in files
    assert "ignored.txt" not in files
    assert "build/out.bin" not in files


def test_workspace_files_keeps_names_with_accents_and_spaces(tmp_path):
    import subprocess

    from modulus.core.resources.runtime.terminal import _workspace_files

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    # git's default, whatever the machine's own configuration says
    subprocess.run(["git", "-C", str(tmp_path), "config", "core.quotePath", "true"], check=True)
    for name in ("café.py", "my notes.md"):
        (tmp_path / name).write_text("x\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "café.py"], check=True)

    assert sorted(_workspace_files(str(tmp_path))) == ["café.py", "my notes.md"]


def test_input_history_uses_modulus_home(tmp_path, monkeypatch):
    import pytest
    pytest.importorskip("prompt_toolkit")
    monkeypatch.setenv("MODULUS_HOME", str(tmp_path / "custom_home"))
    chat, _ = _chat()
    session = chat._prompt_session()
    assert session is not None
    assert str(tmp_path / "custom_home" / "history") in str(session.history.filename)


def test_multiline_input_keybindings(tmp_path, monkeypatch):
    import pytest
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.input.defaults import create_pipe_input
    from prompt_toolkit.output.defaults import DummyOutput

    monkeypatch.setenv("MODULUS_HOME", str(tmp_path / "home"))
    chat, _ = _chat()
    session = chat._prompt_session()
    assert session is not None

    with create_pipe_input() as pipe:
        session.app.input = pipe
        session.app.output = DummyOutput()

        # Enter submits
        pipe.send_text("hello\r")
        assert session.prompt() == "hello"

        # Trailing backslash + Enter inserts a newline instead of submitting
        pipe.send_text("line1\\\rline2\r")
        assert session.prompt() == "line1\nline2"

        # Ctrl+C clears non-empty input, then next text submits cleanly
        pipe.send_text("discard me\x03kept\r")
        assert session.prompt() == "kept"


def test_feed_key_queues_messages_and_edits_draft():
    chat, _ = _chat()
    chat._feed_key("helx\x7flo\r")
    assert list(chat._queued) == ["hello"]
    assert chat._draft == ""

    chat._feed_key("oops\x15second\x1b[C\npart")
    assert list(chat._queued) == ["hello", "second"]
    assert chat._draft == "part"


def test_feed_key_selects_edits_and_deletes_queued_messages():
    chat, _ = _chat()
    chat._feed_key("first\rsecond\rwip")
    assert list(chat._queued) == ["first", "second"]
    assert chat._draft == "wip"

    # Up arrow selects the last queued message and saves the draft
    chat._feed_key("\x1b[A")
    assert chat._selected_queued == 1
    assert chat._draft == "second"

    # Edit it and press Enter to save and restore the draft
    chat._feed_key(" edited\r")
    assert list(chat._queued) == ["first", "second edited"]
    assert chat._selected_queued is None
    assert chat._draft == "wip"

    # Up twice reaches the first queued message; Escape cancels without changing it
    chat._feed_key("\x1b[A\x1b[A nope")
    assert chat._selected_queued == 0
    chat._feed_key("\x1b")
    assert list(chat._queued) == ["first", "second edited"]
    assert chat._selected_queued is None
    assert chat._draft == "wip"

    # Clearing a selected queued message and pressing Enter removes it
    chat._feed_key("\x1b[A\x15\r")
    assert list(chat._queued) == ["first"]
    assert chat._selected_queued is None
    assert chat._draft == "wip"


def test_feed_key_reorders_queued_messages_with_ctrl_and_alt_arrows():
    chat, _ = _chat()
    chat._feed_key("commit and push\rrun tests\rfix lint\r")
    assert list(chat._queued) == ["commit and push", "run tests", "fix lint"]

    # Select "commit and push" (index 0) and move it to the end with Ctrl+Down
    chat._feed_key("\x1b[A\x1b[A\x1b[A")
    assert chat._selected_queued == 0
    chat._feed_key("\x1b[1;5B\x1b[1;5B")
    assert list(chat._queued) == ["run tests", "fix lint", "commit and push"]
    assert chat._selected_queued == 2

    # Move it back up one slot with Alt+Up (CSI and DECCKM double-ESC)
    chat._feed_key("\x1b[1;3A")
    assert list(chat._queued) == ["run tests", "commit and push", "fix lint"]
    assert chat._selected_queued == 1
    chat._feed_key("\x1b\x1bOA")
    assert list(chat._queued) == ["commit and push", "run tests", "fix lint"]
    assert chat._selected_queued == 0

    # Pressing Down past the end exits selection
    chat._feed_key("\x1b[B\x1b[B\x1b[B")
    assert chat._selected_queued is None


def test_drain_and_loop_preserve_selection_and_saved_draft():
    chat, _ = _chat()
    chat._feed_key("first\rsecond\rwip")
    # Select "first" and start editing it
    chat._feed_key("\x1b[A\x1b[A edited")
    assert chat._selected_queued == 0
    assert chat._draft == "first edited"
    assert chat._saved_draft == "wip"

    # Background drain must not yank queued messages while the user is editing/reordering
    assert chat._drain_interjections() == []
    assert list(chat._queued) == ["first", "second"]
    assert chat._selected_queued == 0
    assert chat._draft == "first edited"

    # When _loop drains the queue, it commits the edit and restores the saved draft
    seen = []
    chat.handle = lambda text: seen.append(text) or True
    chat.read = lambda: None
    assert chat._loop() is True
    assert seen == ["first edited", "second"]
    assert chat._selected_queued is None
    assert chat._draft == "wip"
    assert chat._saved_draft == ""


def test_activity_renders_selected_queued_message():
    from modulus.core.resources.runtime.terminal import Activity

    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, color_system=None, width=80)
    activity = Activity(console, input_box=lambda: ("editing", ["first", "second"], 1))
    console.print(activity._render())
    out = buf.getvalue()
    assert "▸ queued: second" in out
    assert "edit [2/2]> editing" in out
    assert "ctrl/alt+↑/↓ reorder" in out


def test_loop_drains_queued_messages_before_reading():
    chat, buf = _chat()
    seen = []
    chat.handle = lambda text: seen.append(text) or True
    chat.read = lambda: None
    chat._queued.extend(["first", "second"])

    assert chat._loop() is True
    assert seen == ["first", "second"]
    assert "> first" in buf.getvalue() and "> second" in buf.getvalue()


def test_activity_renders_input_box_and_queued_messages():
    from modulus.core.resources.runtime.terminal import Activity

    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, color_system=None, width=80)
    activity = Activity(console, input_box=lambda: ("typing now", ["next one", "after that"]))
    console.print(activity._render())
    out = buf.getvalue()
    assert "queued: next one" in out
    assert "queued: after that" in out
    assert "> typing now" in out
    assert "enter queues message" in out


def test_ctrl_o_flushes_draft_and_sets_steer_now():
    chat, _ = _chat()
    chat._feed_key("urgent fix\x0f")
    assert list(chat._queued) == ["urgent fix"]
    assert chat._draft == ""
    assert chat._steer_now.is_set()

    # Slash commands stay in _queued for the terminal loop; non-commands are drained for the agent
    chat._queued.append("/cost")
    drained = chat._drain_interjections()
    assert drained == ["urgent fix"]
    assert list(chat._queued) == ["/cost"]
    assert not chat._steer_now.is_set()


def test_agent_interjects_queued_messages_naturally_and_on_ctrl_o():
    import threading

    from modulus.core.resources.agent import Agent
    from modulus.core.resources.human import steering
    from modulus.core.resources.llm.llm import LLM
    from modulus.core.resources.llm.messages import LLMResponse

    seen_messages = []
    queued = ["also check edge cases"]
    steer_now = threading.Event()

    class _FakeLLM(LLM):
        def __init__(self):
            self.calls = 0

        def get_model(self):
            return "fake"

        def chat(self, messages, system=None, tools=None, on_delta=None, **kwargs):
            self.calls += 1
            seen_messages.append([m.content for m in messages if m.role == "user"])
            if self.calls == 1 and on_delta is not None:
                steer_now.set()
                on_delta("text", "partial")
            return LLMResponse(text=f"reply-{self.calls}", stop_reason="end_turn")

    def drain():
        out = list(queued)
        queued.clear()
        steer_now.clear()
        return out

    events = []
    agent = Agent("coder", _FakeLLM())
    agent.on_event = events.append
    with steering(drain, steer_now):
        reply = agent.message("start task", save=False)

    assert reply == "reply-2"
    assert seen_messages == [["start task"], ["start task", "also check edge cases"]]
    assert any(e.get("event") == "interject" and "also check edge cases" in e.get("text", "") for e in events)


def test_paste_store_collapses_and_expands():
    from modulus.core.resources.runtime.terminal import PASTE_MIN_CHARS, _PasteStore

    store = _PasteStore()
    assert store.store("short text") == "short text"

    multi = "line1\nline2\nline3"
    p1 = store.store(multi)
    assert p1 == "[Pasted text #1 +3 lines]"
    assert store.expand(p1) == multi

    long_line = "x" * PASTE_MIN_CHARS
    p2 = store.store(long_line)
    assert p2 == f"[Pasted text #2 ({PASTE_MIN_CHARS} chars)]"
    assert store.expand(p2) == long_line

    combined = f"before {p1} middle {p2} after"
    assert store.expand(combined) == f"before {multi} middle {long_line} after"


def test_feed_key_bracketed_paste_expands_on_drain_and_loop():
    chat, _ = _chat()
    chat._feed_key("\x1b[200~line1\nline2\nline3\x1b[201~")
    assert chat._draft == "[Pasted text #1 +3 lines]"
    chat._feed_key("\r")
    assert list(chat._queued) == ["[Pasted text #1 +3 lines]"]
    assert chat._drain_interjections() == ["line1\nline2\nline3"]

    chat2, buf2 = _chat()
    seen = []
    chat2.handle = lambda text: seen.append(text) or True
    chat2.read = lambda: None
    chat2._feed_key("\x1b[200~alpha\n")
    chat2._feed_key("beta\x1b[201~")
    assert chat2._draft == "[Pasted text #1 +2 lines]"
    chat2._feed_key("\r")
    assert list(chat2._queued) == ["[Pasted text #1 +2 lines]"]

    assert chat2._loop() is True
    assert seen == ["alpha\nbeta"]
    assert "> [Pasted text #1 +2 lines]" in buf2.getvalue()


def test_feed_key_runs_non_interfering_commands_immediately_and_queues_rest():
    chat, buf = _chat()
    # Non-interfering commands go to _immediate_commands, not _queued
    chat._feed_key("/btw quick question\r/cost\r/thinking\r/sessions\r/profile\r/profile fast\r!echo hi\r")
    assert list(chat._queued) == []
    assert list(chat._immediate_commands) == [
        "/btw quick question",
        "/cost",
        "/thinking",
        "/sessions",
        "/profile",
        "/profile fast",
        "!echo hi",
    ]

    # Interfering commands and normal messages stay in _queued
    chat._feed_key("/new\r/compact\r/undo\r/resume\r/quit\r/sessions 2\rnormal msg\r")
    assert list(chat._queued) == [
        "/new",
        "/compact",
        "/undo",
        "/resume",
        "/quit",
        "/sessions 2",
        "normal msg",
    ]


def test_format_live_line_bold_and_inline_code():
    from modulus.core.resources.runtime.terminal import _format_live_line

    t1 = _format_live_line("**Adding input history**", "dim italic")
    assert t1.plain == "Adding input history"
    assert any("bold" in str(s.style) and "dim" not in str(s.style) for s in t1.spans)

    t2 = _format_live_line("run `pytest -q` now", "dim")
    assert t2.plain == "run pytest -q now"
    code_spans = [s for s in t2.spans if t2.plain[s.start:s.end] == "pytest -q"]
    assert code_spans and "bold cyan" in str(code_spans[0].style)


def test_slash_autocomplete_matching_popup_and_tab_completion():
    from modulus.core.resources.runtime.terminal import _match_slash_commands

    matches = _match_slash_commands("/he")
    assert matches
    assert matches[0][0] == "/help"
    assert (matches[0][2], matches[0][3]) == (0, 3)

    sub_matches = _match_slash_commands("/ew")
    assert any(cmd == "/new" for cmd, _, _, _ in sub_matches)

    chat, _ = _chat()
    chat._draft = "/he"
    chat._cursor = len(chat._draft)

    activity = Activity(
        chat.console,
        input_box=lambda: (chat._draft, list(chat._queued), chat._selected_queued, {"cursor": chat._cursor, "slash_idx": chat._slash_idx}),
    )
    render_buf = io.StringIO()
    render_console = Console(file=render_buf, force_terminal=False, color_system=None, width=80)
    render_console.print(activity._render())
    assert "/help" in render_buf.getvalue()

    chat._feed_key("\t")
    assert chat._draft == "/help"
    assert chat._cursor == len("/help")


def test_cursor_movement_home_end_delete_and_input_history():
    chat, _ = _chat()
    chat._feed_key("ac")
    chat._feed_key("\x1b[D")
    chat._feed_key("b")
    assert chat._draft == "abc"

    chat._feed_key("\x1b[H")
    chat._feed_key("\x1b[3~")
    assert chat._draft == "bc"

    chat._record_history("first")
    chat._record_history("second")

    chat._feed_key("\x1b[A")
    assert chat._draft == "second"
    chat._feed_key("\x1b[A")
    assert chat._draft == "first"
    chat._feed_key("\x1b[B")
    assert chat._draft == "second"
    chat._feed_key("\x1b[B")
    assert chat._draft == "bc"


def test_history_indicator_busy_and_idle():
    # Busy mode
    chat, _ = _chat()
    chat._history = ["first cmd", "second cmd"]
    chat._draft = "wip"
    chat._cursor = 3

    # Snapshot helper mirrors _snapshot_input() meta["history_pos"]
    def _meta():
        hist_pos = (
            (chat._history_idx + 1, len(chat._history))
            if chat._history_idx is not None
            else None
        )
        return {
            "cursor": chat._cursor,
            "history_pos": hist_pos,
            "slash_idx": chat._slash_idx,
            "slash_dismissed": chat._slash_dismissed,
        }

    act = Activity(
        chat.console,
        input_box=lambda: (chat._draft, list(chat._queued), chat._selected_queued, _meta()),
    )

    assert _meta()["history_pos"] is None
    assert "History " not in _render_activity_to_text(act)

    chat._feed_key("\x1b[A")
    assert _meta()["history_pos"] == (2, 2)
    assert "History 2/2" in _render_activity_to_text(act)

    chat._feed_key("\x1b[A")
    assert _meta()["history_pos"] == (1, 2)
    assert "History 1/2" in _render_activity_to_text(act)

    # Return to draft
    chat._feed_key("\x1b[B\x1b[B")
    assert _meta()["history_pos"] is None
    assert "History " not in _render_activity_to_text(act)

    # Idle mode: chat._box_top(buf)
    import pytest
    pytest.importorskip("prompt_toolkit")
    buf_hist_1 = SimpleNamespace(working_index=0, working_lines=["one", "two", ""])
    top_1 = chat._box_top(buf_hist_1).value
    assert "History 1/2" in top_1

    buf_hist_2 = SimpleNamespace(working_index=1, working_lines=["one", "two", ""])
    top_2 = chat._box_top(buf_hist_2).value
    assert "History 2/2" in top_2

    buf_draft = SimpleNamespace(working_index=2, working_lines=["one", "two", ""])
    top_draft = chat._box_top(buf_draft).value
    assert "History " not in top_draft


def test_command_menu_esc_dismiss_and_history_arrows():
    # Busy mode
    chat, _ = _chat()
    chat._history = ["old one", "old two"]
    act = Activity(
        chat.console,
        input_box=lambda: (
            chat._draft,
            list(chat._queued),
            chat._selected_queued,
            {
                "cursor": chat._cursor,
                "slash_idx": chat._slash_idx,
                "slash_dismissed": chat._slash_dismissed,
            },
        ),
    )

    chat._feed_key("/he")
    assert chat._slash_dismissed is False
    assert chat._slash_idx == 0
    assert "/help" in _render_activity_to_text(act)

    # Up/Down moves _slash_idx when menu is active
    chat._feed_key("\x1b[B")
    assert chat._slash_idx >= 0
    assert chat._history_idx is None

    # Esc dismisses slash menu so Up/Down scrolls _history and render hides menu
    chat._feed_key("\x1b")
    assert chat._slash_dismissed is True
    assert "/help" not in _render_activity_to_text(act)

    chat._feed_key("\x1b[A")
    assert chat._history_idx == 1
    assert chat._draft == "old two"

    # Typing another char re-enables the slash menu
    chat._feed_key("\x1b[B")  # back to "/he"
    chat._feed_key("l")
    assert chat._slash_dismissed is False
    assert "/help" in _render_activity_to_text(act)

    # Idle mode
    idle_chat, _ = _chat()
    handlers = _get_kb_handlers(idle_chat)
    calls = []

    class FakeBuf:
        def __init__(self):
            self.complete_state = object()
            self.working_index = 1
            self.working_lines = ["prev", ""]
            self.document = SimpleNamespace(on_last_line=True)

        def complete_previous(self):
            calls.append("complete_previous")

        def complete_next(self):
            calls.append("complete_next")

        def cancel_completion(self):
            calls.append("cancel_completion")
            self.complete_state = None

        def auto_up(self):
            calls.append("auto_up")

        def auto_down(self):
            calls.append("auto_down")

    buf = FakeBuf()
    event = SimpleNamespace(current_buffer=buf, app=SimpleNamespace(invalidate=lambda: None))

    handlers[("up",)](event)
    handlers[("down",)](event)
    assert calls == ["complete_previous", "complete_next"]

    handlers[("escape",)](event)
    assert calls[-1] == "cancel_completion"
    assert buf.complete_state is None

    handlers[("up",)](event)
    handlers[("down",)](event)
    assert calls[-2:] == ["auto_up", "auto_down"]


def test_history_scrolling_through_slash_commands_and_exit_on_edit():
    chat, _ = _chat()
    chat._history = ["first", "/memory", "last"]
    chat._draft = "wip"
    chat._cursor = 3

    def _meta():
        hist_pos = (
            (chat._history_idx + 1, len(chat._history))
            if chat._history_idx is not None
            else None
        )
        return {
            "cursor": chat._cursor,
            "history_pos": hist_pos,
            "slash_idx": chat._slash_idx,
            "slash_dismissed": chat._slash_dismissed,
        }

    act = Activity(
        chat.console,
        input_box=lambda: (chat._draft, list(chat._queued), chat._selected_queued, _meta()),
    )

    # Up enters history scrolling and moves past "/memory" without getting stuck
    chat._feed_key("\x1b[A")
    assert chat._draft == "last"
    assert chat._history_idx == 2

    chat._feed_key("\x1b[A")
    assert chat._draft == "/memory"
    assert chat._history_idx == 1
    assert "History 2/3" in _render_activity_to_text(act)
    assert "Inspect or forget memories" not in _render_activity_to_text(act)

    chat._feed_key("\x1b[A")
    assert chat._draft == "first"
    assert chat._history_idx == 0

    # Down moves back through "/memory" and past newest entry to the saved draft
    chat._feed_key("\x1b[B")
    assert chat._draft == "/memory"
    assert chat._history_idx == 1

    chat._feed_key("\x1b[B")
    assert chat._draft == "last"
    assert chat._history_idx == 2

    chat._feed_key("\x1b[B")
    assert chat._draft == "wip"
    assert chat._history_idx is None

    # Editing a recalled entry leaves the history scrolling state
    chat._feed_key("\x1b[A")  # "last"
    chat._feed_key("\x1b[A")  # "/memory"
    assert chat._history_idx == 1

    chat._feed_key("\x7f")  # backspace -> "/memor"
    assert chat._draft == "/memor"
    assert chat._history_idx is None
    assert chat._slash_dismissed is False
    assert "History " not in _render_activity_to_text(act)

    # Now that we've left history scrolling, Up/Down controls the slash menu again
    chat._feed_key("\x1b[B")
    assert chat._history_idx is None
    assert chat._draft == "/memor"

    # Typing, Delete, Ctrl-U, and paste also leave history scrolling state
    chat._draft = ""
    chat._cursor = 0
    chat._feed_key("\x1b[A")  # "last"
    assert chat._history_idx == 2
    chat._feed_key("!")
    assert chat._draft == "last!"
    assert chat._history_idx is None

    chat._feed_key("\x1b[A")  # "last"
    chat._feed_key("\x1b[H")  # Home (cursor move does NOT edit)
    assert chat._history_idx == 2
    chat._feed_key("\x1b[3~")  # Delete -> "ast"
    assert chat._draft == "ast"
    assert chat._history_idx is None

    chat._feed_key("\x1b[A")  # "last"
    assert chat._history_idx == 2
    chat._feed_key("\x15")  # Ctrl-U
    assert chat._draft == ""
    assert chat._history_idx is None

    chat._feed_key("\x1b[A")  # "last"
    assert chat._history_idx == 2
    chat._feed_key("\x1b[200~hi\x1b[201~")  # bracketed paste
    assert chat._draft == "lasthi"
    assert chat._history_idx is None


def test_double_esc_clear_and_reset(monkeypatch):
    # Busy mode: scrolling history -> double Esc clears draft and resets history_idx/cursor
    chat, _ = _chat()
    chat._history = ["first", "second"]
    chat._feed_key("\x1b[A")
    assert chat._history_idx == 1
    assert chat._draft == "second"

    chat._feed_key("\x1b\x1b")
    assert chat._draft == ""
    assert chat._history_idx is None
    assert chat._cursor == 0

    # Busy mode: normal text -> double Esc clears draft
    chat._feed_key("hello world")
    assert chat._draft == "hello world"
    chat._feed_key("\x1b\x1b")
    assert chat._draft == ""

    # Busy mode: task selected -> first Esc clears task selection (keeping draft), second Esc clears draft
    t = chat.tasks.new("bg task")
    chat._draft = "keep me"
    chat._cursor = len(chat._draft)
    chat._selected_task = t.id
    chat._feed_key("\x1b")
    assert chat._selected_task is None
    assert chat._draft == "keep me"
    chat._feed_key("\x1b\x1b")
    assert chat._draft == ""

    # Idle mode
    idle_chat, _ = _chat()
    handlers = _get_kb_handlers(idle_chat)
    now = [100.0]
    monkeypatch.setattr("modulus.core.resources.runtime.terminal.time.monotonic", lambda: now[0])

    class FakeResetBuf:
        def __init__(self, working_index=1):
            self.complete_state = None
            self.working_index = working_index
            self.working_lines = ["hist", ""]
            self.reset_calls = 0

        def reset(self):
            self.reset_calls += 1

    # Idle mode: scrolling history
    buf_hist = FakeResetBuf(working_index=0)
    ev_hist = SimpleNamespace(current_buffer=buf_hist, app=SimpleNamespace(invalidate=lambda: None))
    handlers[("escape",)](ev_hist)
    assert buf_hist.reset_calls == 0
    now[0] += 0.2
    handlers[("escape",)](ev_hist)
    assert buf_hist.reset_calls == 1

    # Idle mode: normal text
    buf_norm = FakeResetBuf(working_index=1)
    ev_norm = SimpleNamespace(current_buffer=buf_norm, app=SimpleNamespace(invalidate=lambda: None))
    handlers[("escape",)](ev_norm)
    assert buf_norm.reset_calls == 0
    now[0] += 0.2
    handlers[("escape",)](ev_norm)
    assert buf_norm.reset_calls == 1


def test_double_ctrl_c_detaches_from_stuck_worker(monkeypatch):
    from modulus.core.resources.deployment import Event

    chat, _ = _chat()
    event = Event(origin="chat")
    release = threading.Event()
    calls = 0

    def fake_join(self, timeout=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise KeyboardInterrupt
        assert event.cancel.is_set() is True
        raise KeyboardInterrupt

    monkeypatch.setattr(threading.Thread, "join", fake_join)

    def stuck_start(_activity):
        release.wait(timeout=5)

    try:
        chat._watch(event, stuck_start)
    finally:
        release.set()

    assert calls == 2
    assert event.cancel.is_set() is True
    assert event.error == {"stopped": True, "message": "Stopped by user"}


def test_handle_live_resize_clears_alternate_screen_and_resets_shape(monkeypatch):
    import sys

    from modulus.core.resources.runtime.terminal import _handle_live_resize

    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)

    class _FakeRender:
        _shape = (100, 20)

    class _FakeLive:
        _live_render = _FakeRender()

    class _FakeConsole:
        is_terminal = True
        width = 60
        height = 20

    live = _FakeLive()
    _handle_live_resize(live, _FakeConsole(), screen=True)
    assert buf.getvalue() == "\x1b[2J\x1b[H"
    assert live._live_render._shape is None


def test_handle_live_resize_inline_shrink_erases_wrapped_rows(monkeypatch):
    import sys

    from modulus.core.resources.runtime.terminal import _handle_live_resize

    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)

    class _FakeRender:
        _shape = (100, 6)

    class _FakeLive:
        _live_render = _FakeRender()

    class _FakeConsole:
        is_terminal = True
        width = 60
        height = 24

    live = _FakeLive()
    _handle_live_resize(live, _FakeConsole(), screen=False)
    out = buf.getvalue()
    # old_h=6, wrap_factor=ceil(100/60)=2 -> est_h=12 -> 11 rows up
    assert out.count("\x1b[1A\x1b[2K") == 11
    assert out.endswith("\x1b[J")
    assert live._live_render._shape is None


def test_narrow_terminal_clips_hints_without_wrapping():
    import re

    import pytest
    chat, _ = _chat()
    chat.console = Console(file=io.StringIO(), width=30, height=20, force_terminal=False)

    # Activity._render_input_chrome should clip hint to console width
    act = Activity(chat.console, input_box=lambda: ("", [], None, {}))
    parts = act._render_input_chrome(("", [], None, {}))
    opts = chat.console.options.update(width=30)
    hint_part = parts[-1]
    rendered_hint_lines = chat.console.render_lines(hint_part, opts, pad=False)
    assert len(rendered_hint_lines) == 1

    # _box_bottom should clip hint to console width
    pytest.importorskip("prompt_toolkit")
    bottom = chat._box_bottom().value
    lines = bottom.splitlines()
    clean_hint = re.sub(r"\x1b\[[0-9;]*m", "", lines[1])
    assert len(clean_hint) <= 30


def test_history_isolated_from_real_home():
    """Default test fixtures isolate MODULUS_HOME so TerminalChat never touches ~/.modulus."""
    from pathlib import Path

    chat, _ = _chat()
    hist_path = chat._history_path()
    assert hist_path is not None
    assert not str(hist_path).startswith(str(Path.home() / ".modulus"))


def test_non_interactive_loop_does_not_persist_history():
    """Piped/scripted non-interactive loops must not write scripted inputs to disk history."""
    inputs = iter(["scripted msg", None])
    chat, _ = _chat()
    chat.read = lambda: next(inputs)
    chat.interactive = False
    chat._textual_app = None
    chat.handle = lambda text: True
    chat._loop()
    assert chat._history == ["scripted msg"]
    hist_path = chat._history_path()
    assert hist_path is not None
    assert not hist_path.exists()


def test_legacy_prompt_toolkit_does_not_duplicate_history(monkeypatch):
    """Legacy PromptSession(FileHistory) already appends to disk; _loop must not write a second copy."""
    import types

    chat, _ = _chat()
    chat.interactive = True
    hist_path = chat._history_path()
    assert hist_path is not None

    calls = iter(["hello legacy", None])

    def fake_read():
        val = next(calls)
        if val is not None:
            hist_path.parent.mkdir(parents=True, exist_ok=True)
            with hist_path.open("a", encoding="utf-8") as f:
                f.write(f"\n# 2026-01-01 00:00:00\n+{val}\n")
        return val

    chat._session = types.SimpleNamespace(history=types.SimpleNamespace(filename=str(hist_path)))
    monkeypatch.setattr(chat, "_read", fake_read)
    chat.read = chat._read
    chat.handle = lambda text: True
    chat._loop()

    content = hist_path.read_text(encoding="utf-8")
    assert content.count("+hello legacy") == 1




def test_switching_tasks_during_a_request_keeps_each_tasks_status_line():
    """The request's own task loses its status line when it ends, not whichever task is focused by then."""
    from modulus.core.resources.deployment import Event

    chat, _ = _chat()
    first = chat.tasks.current
    other = chat.tasks.new()
    others_status = Activity(chat.console, False, chat.reports)
    seen = {}

    def start(activity):
        seen["first"] = first.activity
        chat.tasks.focus(other.id)               # the person switches to another task, which is working too
        other.activity = others_status

    chat._watch(Event(origin="chat"), start)
    assert seen["first"] is not None and seen["first"] is not others_status
    assert first.activity is None                # the finished request's status is gone
    assert other.activity is others_status       # the other task still shows it's working
