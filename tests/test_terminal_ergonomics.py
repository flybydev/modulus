# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for terminal chat ergonomics: !command, /compact, /sessions, and session picking."""
import importlib
import io
import json
import threading
import time
from types import SimpleNamespace

from rich.console import Console

from modulus.core.resources.memory.conversation import LocalConversationMemory
from modulus.core.resources.runtime.terminal import DONE, Activity, TerminalChat, append_log

run_cmd = importlib.import_module("modulus.cli.commands.run")


def _chat(memories=None, deployment_name="coder", session_id="sess1"):
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, color_system=None)
    deployment = SimpleNamespace(name=deployment_name, memories=memories or {}, config=SimpleNamespace(nodes={}))
    chat = TerminalChat(SimpleNamespace(deployment=deployment), "chat", session_id=session_id, console=console)
    return chat, buf


def test_bang_runs_shell_command_in_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    (tmp_path / "hello.txt").write_text("hi")
    chat, buf = _chat()
    assert chat.handle("!echo from-shell") is True
    assert "from-shell" in buf.getvalue()

    buf.truncate(0)
    buf.seek(0)
    assert chat.handle("!exit 3") is True
    assert "exit 3" in buf.getvalue()


def test_bang_prints_rich_markup_literally_and_times_out(tmp_path, monkeypatch):
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    chat, buf = _chat()
    assert chat.handle("!printf '[/x] [bold]hi[/bold]\\n'") is True
    out = buf.getvalue()
    assert "[/x]" in out and "[bold]hi[/bold]" in out

    buf.truncate(0)
    buf.seek(0)
    chat.run_shell("sleep 5", timeout=0.2)
    assert "Timed out" in buf.getvalue()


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


def test_compact_summarizes_older_turns_and_keeps_recent():
    from modulus.core.resources.memory.memory import Turn
    mem = LocalConversationMemory("conv", max_turns=10)
    for i in range(4):
        mem.append("s1", "agent", Turn(f"question {i}", f"answer {i}"))
    chat, buf = _chat(memories={"agent": {"conv": mem}}, session_id="s1")
    assert chat.handle("/compact") is True
    assert "Compacted 2 older turns" in buf.getvalue()
    turns = mem.history("s1", "agent")
    assert len(turns) == 3
    assert turns[0].user == "[compacted earlier conversation]"
    assert "question 0" in turns[0].reply and "question 1" in turns[0].reply
    assert turns[1].user == "question 2" and turns[2].user == "question 3"


def test_sessions_list_switch_and_legacy_format(tmp_path, monkeypatch):
    monkeypatch.setattr(run_cmd, "SESSIONS", tmp_path / "sessions")
    ws = str(tmp_path / "proj")
    monkeypatch.setenv("MODULUS_CWD", ws)

    # Legacy string format still loads cleanly
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions" / "coder.json").write_text(json.dumps({ws: "legacy01"}))
    assert run_cmd.session_for("coder", ws, carry_on=True) == "legacy01"

    # Creating a new session prepends to the list
    s2 = run_cmd.session_for("coder", ws, carry_on=False)
    assert s2 != "legacy01"
    entries = run_cmd.list_sessions("coder", ws)
    assert [e["id"] for e in entries] == [s2, "legacy01"]

    chat, buf = _chat(deployment_name="coder", session_id=s2)
    assert chat.handle("/sessions") is True
    out = buf.getvalue()
    assert s2 in out and "(current)" in out and "legacy01" in out

    assert chat.handle("/sessions 2") is True
    assert chat.session_id == "legacy01"


def test_progress_bar_fills_green_proportionally():
    from rich.text import Text

    line = Text()
    append_log(line, "." * 72 + " [ 74%]", width=94)
    assert line.plain == "\n  " + "." * 72 + " [ 74%]"
    # 74% of 72 dots = 53 green, 19 dim, then " [ 74%]" dim
    green_spans = [s for s in line.spans if s.style == DONE]
    assert len(green_spans) == 1
    assert green_spans[0].end - green_spans[0].start == 53

    # 0% has no green span; 100% fills the whole bar
    zero = Text()
    append_log(zero, ".......... [  0%]", width=40)
    assert not [s for s in zero.spans if s.style == DONE]

    full = Text()
    append_log(full, ".......... [100%]", width=40)
    full_green = [s for s in full.spans if s.style == DONE]
    assert len(full_green) == 1 and full_green[0].end - full_green[0].start == 10

    # Ordinary log lines stay dim italic
    plain = Text()
    append_log(plain, "collecting 12 items", width=40)
    assert plain.plain == "\n  collecting 12 items"
    assert any(s.style == "dim italic" for s in plain.spans)


def test_new_and_resume_update_session_order_and_snippets(tmp_path, monkeypatch):
    import importlib
    run_cmd = importlib.import_module("modulus.cli.commands.run")

    monkeypatch.setattr(run_cmd, "SESSIONS", tmp_path / "sessions")
    ws = str(tmp_path / "repo")
    monkeypatch.setenv("MODULUS_CWD", ws)

    chat, buf = _chat()
    dep_name = chat.deployment.name
    s1 = run_cmd.session_for(dep_name, ws, carry_on=False)
    run_cmd.record_session(dep_name, ws, s1, snippet="fix the parser bug")
    # Second snippet doesn't overwrite the first
    run_cmd.record_session(dep_name, ws, s1, snippet="follow up question")

    chat.session_id = s1
    # /new records the new session so --continue picks it
    assert chat.handle("/new") is True
    s2 = chat.session_id
    assert s2 != s1
    assert run_cmd.session_for(dep_name, ws, carry_on=True) == s2

    # /sessions displays the snippet and switching moves s1 back to the top
    buf.truncate(0)
    buf.seek(0)
    assert chat.handle("/sessions") is True
    assert "fix the parser bug" in buf.getvalue()
    assert chat.handle(f"/sessions {s1[:4]}") is True
    assert chat.session_id == s1
    assert run_cmd.session_for(dep_name, ws, carry_on=True) == s1


def test_pick_session_reprompts_on_invalid_input(tmp_path, monkeypatch, capsys):
    import importlib
    run_cmd = importlib.import_module("modulus.cli.commands.run")

    monkeypatch.setattr(run_cmd, "SESSIONS", tmp_path / "sessions")
    ws = str(tmp_path / "repo")
    s1 = run_cmd.session_for("demo", ws, carry_on=False)
    s2 = run_cmd.session_for("demo", ws, carry_on=False)

    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    answers = iter(["99", "bogus", "2"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))

    picked = run_cmd.pick_session("demo", ws)
    assert picked == s1
    out = capsys.readouterr().out
    assert "No session matching '99'" in out
    assert "No session matching 'bogus'" in out
    # Picking s1 moves it to the top for --continue
    assert run_cmd.session_for("demo", ws, carry_on=True) == s1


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


def test_profile_command_interactive_menu_selects_profile():
    chat, buf = _chat()
    chat.interactive = True
    switched = []

    class _Source:
        profile = None

        def profiles(self):
            return {"fast": {"model": "haiku"}, "deep": {"model": "opus"}}

        def set_profile(self, name):
            switched.append(name)
            self.profile = name
            return {"ok": True}

    chat.source = _Source()
    chat._choose = lambda choices, allow_other=True: next(c for c in choices if c.startswith("fast"))

    chat.profile_command([])
    assert switched == ["fast"]
    assert "Switched to profile 'fast'" in buf.getvalue()


def test_rename_and_delete_sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(run_cmd, "SESSIONS", tmp_path / "sessions")
    ws = str(tmp_path / "repo")
    monkeypatch.setenv("MODULUS_CWD", ws)
    memory = LocalConversationMemory("conv", {})
    chat, buf = _chat(memories={"agent": {"conv": memory}})
    s1 = run_cmd.session_for("coder", ws, carry_on=False)
    run_cmd.record_session("coder", ws, s1, snippet="first message")
    chat.session_id = s1

    # /rename names the current session, and the name survives later messages
    assert chat.handle("/rename parser fix") is True
    run_cmd.record_session("coder", ws, s1, snippet="more")
    assert run_cmd.list_sessions("coder", ws)[0]["name"] == "parser fix"
    buf.truncate(0)
    buf.seek(0)
    chat.handle("/sessions")
    assert "parser fix" in buf.getvalue()

    # another session can be renamed by number, and deleted by id
    s2 = run_cmd.session_for("coder", ws, carry_on=False)
    chat.handle("/sessions rename 2 old one")
    assert [e.get("name") for e in run_cmd.list_sessions("coder", ws)] == [None, "old one"]
    chat.handle(f"/sessions delete {s2[:4]}")
    assert [e["id"] for e in run_cmd.list_sessions("coder", ws)] == [s1]

    # deleting the current session starts a new one
    chat.handle("/sessions delete 1")
    assert chat.session_id != s1
    assert [e["id"] for e in run_cmd.list_sessions("coder", ws)] == [chat.session_id]


def test_delete_runs_in_terminal(tmp_path, monkeypatch):
    from modulus.core.runs import RunStore
    monkeypatch.chdir(tmp_path)
    store = RunStore(tmp_path, "dep")
    first = store.create("aaaa1111", "chat", "one", None)
    store.create("bbbb2222", "chat", "two", None).set(status="paused")
    first.set(status="failed")
    chat, buf = _chat()
    chat.deployment.run_store = store

    chat.handle("/runs delete aaaa")
    assert store.get("aaaa1111") is None and store.get("bbbb2222") is not None
    chat.handle("/runs delete all")
    assert store.list() == []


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


def test_parallel_command_runs_in_background_and_lists_status():
    chat, buf = _chat()

    def _push(node, text, session_id, on_event, event):
        event.response = f"reply:{text}"

    chat.deployment.push = _push

    assert chat.handle("/parallel hello world") is True
    assert 1 in chat._parallel_runs
    chat._parallel_runs[1]["thread"].join(timeout=5)

    assert chat._parallel_runs[1]["status"] == "done"
    assert chat._parallel_runs[1]["result"] == "reply:hello world"

    buf.truncate(0)
    buf.seek(0)
    assert chat.handle("/parallel") is True
    out = buf.getvalue()
    assert "#1" in out
    assert "done" in out
    assert "hello world" in out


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


def test_profile_command_lists_without_picker_while_busy():
    from types import SimpleNamespace
    from io import StringIO
    from rich.console import Console

    switched = []
    source = SimpleNamespace(
        profile=None,
        profiles=lambda: {"claude": {"model": "claude-sonnet"}, "fast": {"model": "gemini-flash"}},
        set_profile=lambda target: (switched.append(target), {"ok": True})[1],
    )
    buf = StringIO()
    chat = TerminalChat(source, node="chat", console=Console(file=buf, force_terminal=False))
    chat.interactive = True
    chat._in_watch = True
    chat._choose = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("_choose must not run while busy"))

    chat.profile_command([])
    out = buf.getvalue()
    assert "Active profile: default" in out
    assert "claude" in out
    assert "fast" in out
    assert switched == []


def test_drain_immediate_commands_runs_commands_and_syncs_thinking():
    chat, buf = _chat()
    activity = Activity(chat.console, show_thinking=True)
    chat._feed_key("/thinking\r/cost\r")
    assert list(chat._queued) == []

    chat._drain_immediate_commands(activity)
    assert list(chat._immediate_commands) == []
    assert chat.show_thinking is False
    assert activity.show_thinking is False
    assert "Thinking is summarised" in buf.getvalue()


def test_format_live_line_bold_and_inline_code():
    from modulus.core.resources.runtime.terminal import _format_live_line

    t1 = _format_live_line("**Adding input history**", "dim italic")
    assert t1.plain == "Adding input history"
    assert any("bold" in str(s.style) and "dim" not in str(s.style) for s in t1.spans)

    t2 = _format_live_line("run `pytest -q` now", "dim")
    assert t2.plain == "run pytest -q now"
    code_spans = [s for s in t2.spans if t2.plain[s.start:s.end] == "pytest -q"]
    assert code_spans and "bold cyan" in str(code_spans[0].style)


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


def test_subagent_view_switching_with_down_arrow():
    from modulus.core.resources.runtime.terminal import Running

    chat, _ = _chat()
    activity = Activity(chat.console)
    activity.running = [
        Running("1", "s1", "coder", True, 0, time.monotonic()),
        Running("2", "s2", "explore", True, 1, time.monotonic()),
    ]

    render_buf = io.StringIO()
    render_console = Console(file=render_buf, force_terminal=False, color_system=None, width=100)
    render_console.print(activity._render())
    assert "agents (↓ switch):" in render_buf.getvalue()

    chat._active_activity = activity
    chat._feed_key("\x1b[B")
    assert activity.view_index == 0
    chat._feed_key("\x1b[B")
    assert activity.view_index == 1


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


def test_activity_render_narrow_console_does_not_raise():
    from modulus.core.resources.runtime.terminal import Running

    narrow_buf = io.StringIO()
    narrow_console = Console(file=narrow_buf, force_terminal=False, color_system=None, width=18)
    activity = Activity(narrow_console)
    activity.running = [Running("1", "s1", "coder", True, 0, time.monotonic())]
    rendered = activity._render()
    narrow_console.print(rendered)
    assert narrow_buf.getvalue()


def test_parallel_tasks_list_below_input_and_view_switching():
    chat, _ = _chat()
    cancel1 = threading.Event()
    chat._parallel_runs = {
        1: {
            "prompt": "refactor parser",
            "status": "running",
            "started": time.monotonic() - 4.0,
            "elapsed": None,
            "result": None,
            "error": None,
            "thread": None,
            "cancel": cancel1,
            "doing": "running read_file",
            "live_text": "Reading parser.py...",
            "events": ["step coder", "tool read_file"],
            "input_tokens": 1200,
            "output_tokens": 300,
            "cost": 0.01,
        },
        2: {
            "prompt": "write docs",
            "status": "done",
            "started": time.monotonic() - 10.0,
            "elapsed": 6.0,
            "result": "Updated docs/cli.md cleanly.",
            "error": None,
            "thread": None,
            "cancel": threading.Event(),
            "doing": "done",
            "live_text": "",
            "events": ["step coder"],
            "input_tokens": 500,
            "output_tokens": 100,
            "cost": 0.0,
        },
    }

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
    assert "#1" in initial
    assert "refactor parser" in initial
    assert "running read_file" in initial
    assert "#2" in initial
    assert "write docs" in initial
    assert initial.index("> ") < initial.index("parallel tasks:")

    # Down arrow selects #1, then #2; Up arrow goes back to #1 then unfocuses
    chat._feed_key("\x1b[B")
    assert chat._selected_parallel == 1
    assert "▸ ● #1" in render_out()

    chat._feed_key("\x1b[B")
    assert chat._selected_parallel == 2

    # Enter switches to #2's view and clears list selection so typing works normally
    chat._feed_key("\r")
    assert chat._viewing_parallel == 2
    assert chat._selected_parallel is None
    viewed = render_out()
    assert "write docs" in viewed
    assert "Updated docs/cli.md cleanly." in viewed
    assert "parallel #2" not in viewed
    assert "esc main" not in viewed
    # Shared input chrome stays intact below the swapped content pane
    assert "parallel tasks:" in viewed
    assert "[viewing]" in viewed
    assert viewed.index("Updated docs/cli.md cleanly.") < viewed.index("parallel tasks:")

    # Esc returns to main view
    chat._feed_key("\x1b")
    assert chat._viewing_parallel is None
    assert chat._selected_parallel is None

    # Select #1 and press x to stop it
    chat._feed_key("\x1b[B")
    assert chat._selected_parallel == 1
    chat._feed_key("x")
    assert cancel1.is_set()
    assert chat._parallel_runs[1]["status"] == "stopped"

    # Press d to dismiss stopped #1
    chat._feed_key("d")
    assert 1 not in chat._parallel_runs
    assert chat._selected_parallel == 2

    # Typing a normal character unfocuses and enters the draft
    chat._feed_key("h")
    assert chat._selected_parallel is None
    assert chat._draft == "h"


def test_parallel_view_typing_paste_and_buffering():
    chat, _ = _chat()
    cancel1 = threading.Event()
    chat._parallel_runs = {
        1: {
            "prompt": "task one",
            "status": "running",
            "started": time.monotonic(),
            "elapsed": None,
            "result": None,
            "error": None,
            "thread": None,
            "cancel": cancel1,
            "doing": "working",
            "live_text": "",
            "events": [],
            "history": [],
            "input_tokens": 0,
            "output_tokens": 0,
            "cost": 0.0,
        },
        2: {
            "prompt": "task two",
            "status": "done",
            "started": time.monotonic(),
            "elapsed": 1.0,
            "result": "all good",
            "error": None,
            "thread": None,
            "cancel": threading.Event(),
            "doing": "done",
            "live_text": "",
            "events": [],
            "history": [],
            "input_tokens": 0,
            "output_tokens": 0,
            "cost": 0.0,
        },
    }

    # Enter parallel view #1
    chat._feed_key("\x1b[B")
    chat._feed_key("\r")
    assert chat._viewing_parallel == 1
    assert chat._selected_parallel is None

    # Left/right arrows swap parallel views when draft is empty
    chat._feed_key("\x1b[C")
    assert chat._viewing_parallel == 2
    assert chat._selected_parallel is None

    # Typing 'x' or 'd' enters the draft instead of stopping/dismissing a task
    chat._feed_key("xd")
    assert chat._draft == "xd"
    assert not cancel1.is_set()
    assert 2 in chat._parallel_runs

    # Left/right arrows move the cursor inside the draft instead of swapping views
    chat._feed_key("\x1b[D")
    assert chat._viewing_parallel == 2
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
    chat._parallel_runs = {
        1: {
            "prompt": "task one",
            "status": "running",
            "started": time.monotonic() - 2.0,
            "elapsed": None,
            "result": None,
            "error": None,
            "thread": None,
            "cancel": cancel1,
            "doing": "thinking",
            "live_text": "working...",
            "events": ["step coder"],
            "input_tokens": 0,
            "output_tokens": 0,
            "cost": 0.0,
        },
        2: {
            "prompt": "task two",
            "status": "done",
            "started": time.monotonic() - 5.0,
            "elapsed": 3.0,
            "result": "all finished",
            "error": None,
            "thread": None,
            "cancel": threading.Event(),
            "doing": "done",
            "live_text": "",
            "events": [],
            "input_tokens": 0,
            "output_tokens": 0,
            "cost": 0.0,
        },
    }

    # Idle bottom toolbar includes parallel tasks
    toolbar = str(chat._box_bottom().value)
    assert "parallel tasks" in toolbar
    assert "#1" in toolbar
    assert "#2" in toolbar

    # /parallel #2 prints detail
    chat.parallel_command("#2")
    assert "all finished" in buf.getvalue()

    # /parallel stop #1 cancels #1
    chat.parallel_command("stop #1")
    assert cancel1.is_set()
    assert chat._parallel_runs[1]["status"] == "stopped"

    # /parallel clear removes finished tasks
    chat.parallel_command("clear")
    assert chat._parallel_runs == {}


def test_parallel_keys_with_draft_subagents_and_idle_selection():
    from modulus.core.resources.runtime.terminal import HELP, Running

    chat, buf = _chat()
    cancel1 = threading.Event()
    chat._parallel_runs = {
        1: {
            "prompt": "bg task",
            "status": "running",
            "started": time.monotonic() - 1.0,
            "elapsed": None,
            "result": None,
            "error": None,
            "thread": None,
            "cancel": cancel1,
            "doing": "thinking",
            "live_text": "hello",
            "events": ["step coder"],
            "input_tokens": 0,
            "output_tokens": 0,
            "cost": 0.0,
        },
    }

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
    assert chat._selected_parallel == 1

    # Idle _box_bottom shows selection indicator and contextual hint
    toolbar = str(chat._box_bottom().value)
    assert "▸" in toolbar
    assert "enter view" in toolbar

    # Backspace unfocuses parallel selection without mutating _draft
    chat._feed_key("\x7f")
    assert chat._selected_parallel is None
    assert chat._draft == "wip"

    # Re-select and press x/d with non-empty _draft
    chat._feed_key("\x1b[B")
    assert chat._selected_parallel == 1
    chat._feed_key("x")
    assert cancel1.is_set()
    assert chat._parallel_runs[1]["status"] == "stopped"
    assert chat._draft == "wip"

    chat._feed_key("d")
    assert 1 not in chat._parallel_runs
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
        info = chat._parallel_runs[1]
        assert info["doing"] == "running read_file"
        assert "step coder" in info["events"]
        assert "tool read_file" in info["events"]

    gate.set()
    chat._parallel_runs[1]["thread"].join(timeout=2.0)

    with chat._input_lock:
        info = chat._parallel_runs[1]
        assert info["status"] == "done"
        assert info["doing"] == "done"
        assert "All done." in info["live_text"]
        assert info["input_tokens"] == 500
        assert info["output_tokens"] == 120
        assert info["cost"] == 0.02


def test_dashboard_renders_machine_models_and_navigates_tasks():
    from types import SimpleNamespace
    from modulus.core.resources.runtime.dashboard import (
        DashboardState,
        apply_dashboard_action,
        collect_machine_info,
        collect_provider_model_info,
    )
    from modulus.core.resources.runtime.terminal import HELP, Running

    # Machine info returns standard fields without crashing
    m = collect_machine_info()
    assert m["host"]
    assert m["cpus"] >= 1
    assert "ip" in m

    chat, buf = _chat()
    # Attach a fake agent with provider/model/pricing and spent stats
    fake_provider = SimpleNamespace(config=SimpleNamespace(type="anthropic"))
    fake_llm = SimpleNamespace(
        provider=fake_provider,
        params={},
        get_model=lambda: "claude-sonnet-5-5",
    )
    fake_agent = SimpleNamespace(llm=fake_llm)
    chat.deployment.flows = {"main": SimpleNamespace(agents={"coder": fake_agent})}
    chat.deployment.prices = {}
    chat.spent = {"cost": 0.15, "requests": 2, "input": 10000, "output": 2000, "agents": {"coder": 0.15}}

    # Add an active agent + subagent
    act = Activity(chat.console)
    act.running = [
        Running("code", "lead", "coder", True, 0, time.monotonic() - 5.0, tool="read_file", text="Reading main.py"),
        Running("code", "explore", "explorer", True, 1, time.monotonic() - 2.0, text="Searching tests"),
    ]
    chat._active_activity = act

    # Add a running parallel task
    cancel1 = threading.Event()
    chat._parallel_runs = {
        1: {
            "prompt": "audit security",
            "status": "running",
            "started": time.monotonic() - 3.0,
            "elapsed": None,
            "result": None,
            "error": None,
            "thread": None,
            "cancel": cancel1,
            "doing": "running search",
            "live_text": "Checking auth handlers...",
            "events": ["tool search"],
            "input_tokens": 800,
            "output_tokens": 150,
            "cost": 0.01,
        }
    }

    pm = collect_provider_model_info(chat)
    assert len(pm["rows"]) == 1
    assert pm["rows"][0]["provider"] == "anthropic"
    assert pm["rows"][0]["model"] == "claude-sonnet-5-5"
    assert pm["rows"][0]["price"]["input"] == 2.0
    assert pm["total_cost"] >= 0.16

    state = DashboardState(chat)
    # Items: agent coder, subagent explorer, parallel #1
    assert len(state.items) == 3
    assert state.items[0]["kind"] == "agent"
    assert state.items[1]["kind"] == "agent"
    assert state.items[2]["kind"] == "parallel"
    assert "Checking auth handlers" in state.items[2]["snippet"]

    # Render to string and verify all sections appear
    out_buf = io.StringIO()
    c = Console(file=out_buf, force_terminal=False, color_system=None, width=120)
    c.print(state.render(width=120, height=40))
    rendered = out_buf.getvalue()
    assert "Modulus Dashboard" in rendered
    assert "Machine" in rendered
    assert "Providers & Models" in rendered
    assert "anthropic" in rendered
    assert "claude-sonnet-5-5" in rendered
    assert "audit security" in rendered
    assert "Checking auth handlers" in rendered

    # Navigate down to subagent explorer (index 1) and press Enter
    assert state.handle_key("\x1b[B") is None
    assert state.selected == 1
    action = state.handle_key("\r")
    assert action == {"action": "open", "item": state.items[1]}
    assert apply_dashboard_action(chat, action) == "agent"
    assert act.view_index == 1

    # Navigate down to parallel #1 (index 2) and press Enter
    assert state.handle_key("\x1b[B") is None
    assert state.selected == 2
    action_p = state.handle_key("\r")
    assert action_p["action"] == "open"
    assert action_p["item"]["kind"] == "parallel"
    assert apply_dashboard_action(chat, action_p) == "parallel_active"
    assert chat._viewing_parallel == 1

    # Press 'x' to stop parallel #1, then 'd' to dismiss it
    state.handle_key("x")
    assert cancel1.is_set()
    assert chat._parallel_runs[1]["status"] == "stopped"
    state.handle_key("d")
    assert 1 not in chat._parallel_runs

    # Esc / q exits
    assert state.handle_key("q") == {"action": "exit"}
    assert state.handle_key("\x1b") == {"action": "exit"}

    # /dashboard command works in handle() and is in HELP
    assert "/dashboard" in dict(HELP)
    buf.truncate(0)
    buf.seek(0)
    assert chat.handle("/dashboard") is True
    assert "Modulus Dashboard" in buf.getvalue()


def test_dashboard_subagents_subflows_read_key_and_idle_parallel_view(monkeypatch):
    import os
    import sys
    from types import SimpleNamespace
    from modulus.core.resources.runtime import dashboard as dash_mod

    chat, _ = _chat()

    # Subagent attached via AgentTool and agent inside a nested subflow
    sub_llm = SimpleNamespace(
        provider=SimpleNamespace(config=SimpleNamespace(type="google")),
        params={},
        get_model=lambda: "gemini-2.5-flash",
    )
    sub_agent = SimpleNamespace(name="explorer", llm=sub_llm, tools=[])
    subflow_llm = SimpleNamespace(
        provider=SimpleNamespace(config=SimpleNamespace(type="openai")),
        params={},
        get_model=lambda: "gpt-4o-mini",
    )
    subflow_agent = SimpleNamespace(name="helper", llm=subflow_llm, tools=[])
    lead_llm = SimpleNamespace(
        provider=SimpleNamespace(config=SimpleNamespace(type="anthropic")),
        params={},
        get_model=lambda: "claude-sonnet-5-5",
    )
    lead_agent = SimpleNamespace(name="coder", llm=lead_llm, tools=[SimpleNamespace(name="explore", agent=sub_agent)])
    subflow = SimpleNamespace(agents={"helper": subflow_agent}, subflows={})
    chat.deployment.flows = {"main": SimpleNamespace(agents={"coder": lead_agent}, subflows={"sub": subflow})}
    chat.deployment.prices = {}

    pm = dash_mod.collect_provider_model_info(chat)
    by_name = {r["agent"]: r for r in pm["rows"]}
    assert by_name["coder"]["provider"] == "anthropic"
    assert by_name["explorer"]["provider"] == "google"
    assert by_name["explorer"]["model"] == "gemini-2.5-flash"
    assert by_name["helper"]["provider"] == "openai"
    assert by_name["helper"]["model"] == "gpt-4o-mini"

    # _read_key: full CSI sequence (>3 bytes), SS3 arrow, and EOF
    r_fd, w_fd = os.pipe()
    try:
        os.write(w_fd, b"\x1b[5~\x1bOB")
        assert dash_mod._read_key(r_fd, timeout=0.5) == "\x1b[5~"
        assert dash_mod._read_key(r_fd, timeout=0.5) == "\x1bOB"
        os.close(w_fd)
        w_fd = -1
        assert dash_mod._read_key(r_fd, timeout=0.5) == "\x04"
    finally:
        os.close(r_fd)
        if w_fd != -1:
            os.close(w_fd)

    # Idle parallel_view path + _watch_parallel_view without crashing
    chat._active_activity = None
    chat._parallel_runs = {
        1: {
            "prompt": "check lint",
            "status": "running",
            "started": time.monotonic() - 1.0,
            "elapsed": None,
            "result": None,
            "error": None,
            "thread": None,
            "cancel": threading.Event(),
            "doing": "running ruff",
            "live_text": "ok",
            "events": [],
            "input_tokens": 0,
            "output_tokens": 0,
            "cost": 0.0,
        }
    }
    state = dash_mod.DashboardState(chat)
    # SS3 Down keeps parallel #1 selected at index 0
    assert state.handle_key("\x1bOB") is None
    assert state.selected == 0
    action = state.handle_key("\r")
    assert dash_mod.apply_dashboard_action(chat, action) == "parallel_view"
    assert chat._viewing_parallel == 1
    # EOF exits cleanly
    assert state.handle_key("\x04") == {"action": "exit"}

    # run_dashboard pauses and restores an outer Live when invoked while busy
    events_log = []

    class FakeOuterLive:
        def stop(self):
            events_log.append("outer_stop")

        def start(self):
            events_log.append("outer_start")

    outer = FakeOuterLive()
    chat.console._live_stack.append(outer)
    r_fd, w_fd = os.pipe()
    try:
        os.write(w_fd, b"q")
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(sys.stdin, "fileno", lambda: r_fd)
        import termios
        import tty
        monkeypatch.setattr(termios, "tcgetattr", lambda fd: [])
        monkeypatch.setattr(termios, "tcsetattr", lambda fd, when, attrs: None)
        monkeypatch.setattr(tty, "setcbreak", lambda fd: None)
        res = dash_mod.run_dashboard(chat)
        assert res == {"action": "exit"}
        assert events_log == ["outer_stop", "outer_start"]
    finally:
        chat.console._live_stack.remove(outer)
        os.close(r_fd)
        os.close(w_fd)

    # _watch_parallel_view runs cleanly in TTY mode and exits on Esc
    chat._viewing_parallel = 1
    r_fd, w_fd = os.pipe()
    try:
        os.write(w_fd, b"\x1b")
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(sys.stdin, "fileno", lambda: r_fd)
        chat._watch_parallel_view()
        assert chat._viewing_parallel is None
    finally:
        os.close(r_fd)
        os.close(w_fd)


def test_dashboard_machine_alignment_and_live_network_rates(monkeypatch):
    from modulus.core.resources.runtime import dashboard as dash_mod

    samples = iter([
        {
            "host": "workstation",
            "os": "Darwin 24.0.0 (arm64)",
            "python": "3.12.0",
            "cpus": 8,
            "load": (1.6, 1.4, 1.2),
            "cpu_pct": 20.0,
            "ram_used": 8 * 1024**3,
            "ram_total": 16 * 1024**3,
            "ram_pct": 50.0,
            "disk_used": 100 * 1024**3,
            "disk_total": 500 * 1024**3,
            "disk_pct": 20.0,
            "ip": "192.168.1.42",
            "rx_bytes": 1_000_000,
            "tx_bytes": 500_000,
        },
        {
            "host": "workstation",
            "os": "Darwin 24.0.0 (arm64)",
            "python": "3.12.0",
            "cpus": 8,
            "load": (1.6, 1.4, 1.2),
            "cpu_pct": 20.0,
            "ram_used": 8 * 1024**3,
            "ram_total": 16 * 1024**3,
            "ram_pct": 50.0,
            "disk_used": 100 * 1024**3,
            "disk_total": 500 * 1024**3,
            "disk_pct": 20.0,
            "ip": "192.168.1.42",
            "rx_bytes": 1_000_000 + 204_800,  # +200 KB in 2s -> 100.0 KB/s
            "tx_bytes": 500_000 + 51_200,     # +50 KB in 2s -> 25.0 KB/s
        },
    ])
    now = [100.0]
    monkeypatch.setattr(dash_mod, "collect_machine_info", lambda: dict(next(samples)))
    monkeypatch.setattr(dash_mod.time, "monotonic", lambda: now[0])

    chat, _ = _chat()
    state = dash_mod.DashboardState(chat, machine_ttl=1.0)
    assert state._machine["rx_bps"] is None
    assert state._machine["tx_bps"] is None

    # Advance clock by 2 seconds and refresh to compute live download/uplink rates
    now[0] = 102.0
    state.refresh()
    assert state._machine["rx_bps"] == 102_400.0
    assert state._machine["tx_bps"] == 25_600.0

    buf = io.StringIO()
    c = Console(file=buf, force_terminal=False, color_system=None, width=80)
    c.print(state._render_machine_panel())
    rendered = buf.getvalue()

    assert "online" in rendered
    assert "↓ 100.0 KB/s" in rendered
    assert "↑ 25.0 KB/s" in rendered
    assert "RX" in rendered and "TX" in rendered

    # CPU, RAM, and Disk '%' signs must all line up at the exact same column
    pct_cols = [line.index("%") for line in rendered.splitlines() if "%" in line]
    assert len(pct_cols) == 3
    assert len(set(pct_cols)) == 1


def test_dashboard_graphs_cpu_gpu_battery_and_network(monkeypatch):
    from modulus.core.resources.runtime import dashboard as dash_mod

    # Sparkline helper: empty, partial, and full-range
    assert dash_mod._sparkline([], width=6) == "······"
    s = dash_mod._sparkline([0.0, 50.0, 100.0], width=6, min_val=0.0, max_val=100.0)
    assert len(s) == 6
    assert s.startswith("···")
    assert s[3] == "▁"
    assert s[-1] == "█"

    # 1. Machine without GPU or battery: Graphs panel omits GPU and Battery rows
    base_sample = {
        "host": "server",
        "os": "Linux 6.8 (x86_64)",
        "python": "3.12.0",
        "cpus": 4,
        "load": (1.0, 0.8, 0.5),
        "cpu_pct": 25.0,
        "gpu_pct": None,
        "gpu_name": None,
        "battery_pct": None,
        "battery_charging": None,
        "battery_status": None,
        "ram_used": 4 * 1024**3,
        "ram_total": 16 * 1024**3,
        "ram_pct": 25.0,
        "disk_used": 50 * 1024**3,
        "disk_total": 200 * 1024**3,
        "disk_pct": 25.0,
        "ip": "10.0.0.5",
        "rx_bytes": 10_000,
        "tx_bytes": 5_000,
    }
    now = [200.0]
    monkeypatch.setattr(dash_mod, "collect_machine_info", lambda: dict(base_sample))
    monkeypatch.setattr(dash_mod.time, "monotonic", lambda: now[0])

    chat, _ = _chat()
    state = dash_mod.DashboardState(chat, machine_ttl=1.0)
    buf = io.StringIO()
    c = Console(file=buf, force_terminal=False, color_system=None, width=100)
    c.print(state._render_graphs_panel(100))
    rendered_no_hw = buf.getvalue()
    assert "Graphs" in rendered_no_hw
    assert "CPU" in rendered_no_hw
    assert "Net ↓" in rendered_no_hw
    assert "Net ↑" in rendered_no_hw
    assert "GPU" not in rendered_no_hw
    assert "Battery" not in rendered_no_hw

    # 2. Machine with GPU and battery: Graphs panel includes CPU, GPU, Battery, Net ↓, Net ↑
    hw_samples = iter([
        {
            **base_sample,
            "cpu_pct": 30.0,
            "gpu_pct": 40.0,
            "gpu_name": "Apple M3 Pro",
            "battery_pct": 85.0,
            "battery_charging": False,
            "battery_status": "batt",
            "rx_bytes": 100_000,
            "tx_bytes": 50_000,
        },
        {
            **base_sample,
            "cpu_pct": 65.0,
            "gpu_pct": 75.0,
            "gpu_name": "Apple M3 Pro",
            "battery_pct": 84.0,
            "battery_charging": False,
            "battery_status": "batt",
            "rx_bytes": 100_000 + 204_800,
            "tx_bytes": 50_000 + 102_400,
        },
        {
            **base_sample,
            "cpu_pct": 100.0,
            "gpu_pct": 100.0,
            "gpu_name": "Apple M3 Pro",
            "battery_pct": 83.0,
            "battery_charging": False,
            "battery_status": "batt",
            "rx_bytes": 100_000 + 409_600,
            "tx_bytes": 50_000 + 204_800,
        },
    ])
    monkeypatch.setattr(dash_mod, "collect_machine_info", lambda: dict(next(hw_samples)))
    now[0] = 300.0
    chat_hw, _ = _chat()
    state_hw = dash_mod.DashboardState(chat_hw, machine_ttl=1.0)
    now[0] = 302.0
    state_hw.refresh()

    assert list(state_hw._history["cpu"]) == [30.0, 65.0]
    assert list(state_hw._history["gpu"]) == [40.0, 75.0]
    assert list(state_hw._history["battery"]) == [85.0, 84.0]
    assert len(state_hw._history["net_rx"]) == 1
    assert len(state_hw._history["net_tx"]) == 1

    # Reopening DashboardState(chat_hw) preserves prior history and _prev_net
    now[0] = 304.0
    state_hw2 = dash_mod.DashboardState(chat_hw, machine_ttl=1.0)
    assert list(state_hw2._history["cpu"]) == [30.0, 65.0, 100.0]
    assert list(state_hw2._history["gpu"]) == [40.0, 75.0, 100.0]
    assert list(state_hw2._history["battery"]) == [85.0, 84.0, 83.0]
    assert len(state_hw2._history["net_rx"]) == 2
    assert len(state_hw2._history["net_tx"]) == 2

    # 80-column render must not crop the latest '█' bar alongside peak network labels
    buf2 = io.StringIO()
    c2 = Console(file=buf2, force_terminal=False, color_system=None, width=80)
    c2.print(state_hw2._render_graphs_panel(80))
    rendered_80 = buf2.getvalue()
    assert "Graphs" in rendered_80
    assert "CPU" in rendered_80
    assert "GPU" in rendered_80
    assert "100%" in rendered_80
    assert "Battery" in rendered_80
    assert "83% batt" in rendered_80
    assert "Net ↓" in rendered_80
    assert "Net ↑" in rendered_80
    assert "100.0 KB/s (pk 100.0 KB/s)" in rendered_80
    assert "50.0 KB/s (pk 50.0 KB/s)" in rendered_80
    net_rx_line = next(line for line in rendered_80.splitlines() if "Net ↓" in line)
    assert "█" in net_rx_line

    # 3. macOS _battery_stats() handles "not charging" as AC/not-charging rather than "chg"
    monkeypatch.setattr(dash_mod.sys, "platform", "darwin")
    monkeypatch.setattr(
        dash_mod.subprocess,
        "check_output",
        lambda *a, **kw: (
            b"Now drawing from 'AC Power'\n"
            b" -InternalBattery-0 (id=123)\t80%; AC attached; not charging present: true\n"
        ),
    )
    batt = dash_mod._battery_stats()
    assert batt == {"pct": 80.0, "charging": False, "status": "ac"}


def _render_activity_to_text(activity) -> str:
    buf = io.StringIO()
    c = Console(file=buf, force_terminal=False, color_system=None, width=100)
    c.print(activity._render())
    return buf.getvalue()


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
    buf_hist_1 = SimpleNamespace(working_index=0, working_lines=["one", "two", ""])
    top_1 = chat._box_top(buf_hist_1).value
    assert "History 1/2" in top_1

    buf_hist_2 = SimpleNamespace(working_index=1, working_lines=["one", "two", ""])
    top_2 = chat._box_top(buf_hist_2).value
    assert "History 2/2" in top_2

    buf_draft = SimpleNamespace(working_index=2, working_lines=["one", "two", ""])
    top_draft = chat._box_top(buf_draft).value
    assert "History " not in top_draft


def _get_kb_handlers(chat):
    session = chat._prompt_session()
    assert session is not None
    handlers = {}
    for binding in session.key_bindings.bindings:
        key_tuple = tuple(getattr(k, "value", k) for k in binding.keys)
        handlers[key_tuple] = binding.handler
    return handlers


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


def test_history_before_parallel_selection_on_down_arrow():
    # Idle mode
    idle_chat, _ = _chat()
    idle_chat._parallel_runs = {1: {"id": 1, "prompt": "task", "status": "running"}}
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
    assert idle_chat._selected_parallel == 1

    # Busy mode
    busy_chat, _ = _chat()
    busy_chat._history = ["h1", "h2"]
    busy_chat._parallel_runs = {1: {"id": 1, "prompt": "task", "status": "running"}}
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
    assert busy_chat._selected_parallel == 1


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

    # Busy mode: selecting /parallel -> first Esc exits parallel, second Esc clears draft
    chat._parallel_runs = {1: {"id": 1, "prompt": "task", "status": "running"}}
    chat._draft = "keep me"
    chat._selected_parallel = 1
    chat._feed_key("\x1b")
    assert chat._selected_parallel is None
    assert chat._draft == "keep me"
    chat._feed_key("\x1b")
    assert chat._draft == ""

    # Busy mode: normal text -> double Esc clears draft
    chat._feed_key("hello world")
    assert chat._draft == "hello world"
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

    # Idle mode: selecting /parallel (first Esc exits parallel, second Esc resets)
    idle_chat._parallel_runs = {1: {"id": 1, "prompt": "task", "status": "running"}}
    idle_chat._selected_parallel = 1
    buf_par = FakeResetBuf(working_index=1)
    ev_par = SimpleNamespace(current_buffer=buf_par, app=SimpleNamespace(invalidate=lambda: None))
    handlers[("escape",)](ev_par)
    assert idle_chat._selected_parallel is None
    assert buf_par.reset_calls == 0
    now[0] += 0.2
    handlers[("escape",)](ev_par)
    assert buf_par.reset_calls == 1


def test_multiple_parallel_agents_full_history_and_view_swapping():
    chat, _ = _chat()
    chat.deployment.push = lambda node, text, session, on_event, event: None
    for pid in (1, 2):
        chat._parallel_runs[pid] = {
            "prompt": f"task {pid}", "status": "running", "started": time.monotonic(),
            "elapsed": None, "result": None, "error": None, "thread": None,
            "cancel": threading.Event(), "doing": "running", "live_text": "", "events": [],
            "history": [f"> step s{pid}"] + [f"line {pid}-{n}" for n in range(40)],
            "partial": f"streaming {pid}", "input_tokens": 0, "output_tokens": 0, "cost": 0.0,
        }

    def render_out() -> str:
        buf = io.StringIO()
        c = Console(file=buf, force_terminal=False, color_system=None, width=100, height=200)
        act = Activity(c, input_box=lambda: (
            chat._draft, list(chat._queued), chat._selected_queued,
            {"parallel": chat._parallel_snapshot(), "viewing_parallel": chat._viewing_parallel},
        ))
        c.print(act._render())
        return buf.getvalue()

    chat._viewing_parallel = 1
    out = render_out()
    # Older lines than the live tail are kept, and so is text still streaming
    assert "> step s1" in out and "line 1-0" in out and "line 1-39" in out and "streaming 1" in out
    assert "line 2-0" not in out

    chat._feed_key("\x1b[C")
    assert chat._viewing_parallel == 2
    out = render_out()
    assert "line 2-0" in out and "line 1-0" not in out

    chat._feed_key("\x1b[D")
    assert chat._viewing_parallel == 1
    chat._feed_key("\x1b[D")
    assert chat._viewing_parallel == 2


def test_terminal_chat_clears_screen_on_start(monkeypatch):
    chat, _ = _chat()
    chat.deployment.root = "/tmp"
    order = []
    monkeypatch.setattr(chat.console, "clear", lambda: order.append("clear"))
    monkeypatch.setattr(chat, "banner", lambda: order.append("banner"))
    monkeypatch.setattr(chat, "_restore_parallel_runs", lambda: None)
    monkeypatch.setattr(chat, "_loop", lambda: False)

    chat.run()

    assert order == ["clear", "banner"]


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

    chat._viewing_parallel = 1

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
    chat._parallel_runs[1]["thread"].join(timeout=2.0)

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
    chat._parallel_runs[1] = {
        "prompt": "check",
        "status": "done",
        "started": time.monotonic() - 2.0,
        "elapsed": 2.0,
        "result": "All **good**.",
        "error": None,
        "doing": "done",
        "live_text": "",
        "events": ["step rules"],
        "history": ["> step rules"],
        "partial": "",
        "input_tokens": 100,
        "output_tokens": 50,
        "cost": 0.01,
        "activity": p_act,
    }
    chat._print_parallel_detail(1)
    text = out.getvalue()
    assert "⏺ rules" in text
    assert "All good." in text
    assert "$0.01" in text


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
    # old_h=6 -> 5 base rows up + 2 * (ceil(100/60) - 1) = 7 rows up
    assert out.count("\x1b[1A\x1b[2K") == 7
    assert out.endswith("\x1b[J")
    assert live._live_render._shape is None


def test_narrow_terminal_clips_hints_without_wrapping():
    import re
    chat, _ = _chat()
    chat.console = Console(file=io.StringIO(), width=30, height=20, force_terminal=False)

    # _box_bottom should clip hint to console width
    bottom = chat._box_bottom().value
    lines = bottom.splitlines()
    clean_hint = re.sub(r"\x1b\[[0-9;]*m", "", lines[1])
    assert len(clean_hint) <= 30

    # Activity._render_input_chrome should clip hint to console width
    act = Activity(chat.console, input_box=lambda: ("", [], None, {}))
    parts = act._render_input_chrome(("", [], None, {}), None)
    opts = chat.console.options.update(width=30)
    hint_part = parts[-1]
    rendered_hint_lines = chat.console.render_lines(hint_part, opts, pad=False)
    assert len(rendered_hint_lines) == 1







