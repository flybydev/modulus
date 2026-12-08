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


def test_activity_render_narrow_console_does_not_raise():
    from modulus.core.resources.runtime.terminal import Running

    narrow_buf = io.StringIO()
    narrow_console = Console(file=narrow_buf, force_terminal=False, color_system=None, width=18)
    activity = Activity(narrow_console)
    activity.running = [Running("1", "s1", "coder", True, 0, time.monotonic())]
    rendered = activity._render()
    narrow_console.print(rendered)
    assert narrow_buf.getvalue()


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

