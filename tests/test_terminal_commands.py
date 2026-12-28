# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import importlib
import io
import json
import os
import time
from types import SimpleNamespace

import pytest
from rich.console import Console

from modulus.core.resources.memory.conversation import LocalConversationMemory
from modulus.core.resources.runtime.terminal import DONE, Activity, TerminalChat, append_log
from tests.tui_helpers import _chat, _render_activity_to_text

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
    assert chat.conversation == "legacy01"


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
    s2 = chat.conversation
    assert s2 != s1
    assert run_cmd.session_for(dep_name, ws, carry_on=True) == s2

    # /sessions displays the snippet and switching moves s1 back to the top
    buf.truncate(0)
    buf.seek(0)
    assert chat.handle("/sessions") is True
    assert "fix the parser bug" in buf.getvalue()
    assert chat.handle(f"/sessions {s1[:4]}") is True
    assert chat.conversation == s1
    assert run_cmd.session_for(dep_name, ws, carry_on=True) == s1


def test_pick_session_reprompts_on_invalid_input(tmp_path, monkeypatch, capsys):
    import importlib
    run_cmd = importlib.import_module("modulus.cli.commands.run")

    monkeypatch.setattr(run_cmd, "SESSIONS", tmp_path / "sessions")
    ws = str(tmp_path / "repo")
    s1 = run_cmd.session_for("demo", ws, carry_on=False)
    run_cmd.session_for("demo", ws, carry_on=False)

    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    # Neither can be the start of a session id (hex), which a number like 99 sometimes is
    answers = iter(["9999999999999", "bogus", "2"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))

    picked = run_cmd.pick_session("demo", ws)
    assert picked == s1
    out = capsys.readouterr().out
    assert "No session matching '9999999999999'" in out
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
    memory = LocalConversationMemory("conv")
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
    assert chat.conversation != s1
    assert [e["id"] for e in run_cmd.list_sessions("coder", ws)] == [chat.conversation]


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
    from io import StringIO
    from types import SimpleNamespace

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


FLOW_STEP = {"flow": "code", "step": "coding", "agent": None, "type": "flow", "depth": 0}
LEAD = {"flow": "coding", "step": "lead", "agent": "code", "type": "agent", "depth": 1}


def _helper(name, id):
    return {"flow": "coding", "step": name, "agent": name, "type": "agent", "depth": 2, "helper": id}


def _lead_running():
    """A chat whose request runs the lead agent of a flow that a flow step runs."""
    chat, _ = _chat()
    activity = chat._active_activity = Activity(chat.console)
    activity.on_event({"event": "step", **FLOW_STEP, "subflow": "coding"})
    activity.on_event({"event": "step", **LEAD})
    return chat, activity


def _bar(activity):
    lines = [line.strip() for line in _render_activity_to_text(activity).splitlines()]
    return next((line for line in lines if line.startswith("agents (")), None)


def test_the_lead_alone_shows_no_agents_bar_and_down_switches_nothing():
    chat, activity = _lead_running()
    shown = _render_activity_to_text(activity)
    assert "switch" not in shown and "1:" not in shown and "2:" not in shown
    assert "code is waiting for its model" in shown
    assert activity.cycle_agent() is False
    chat._feed_key("\x1b[B")
    assert activity.view_index == 0


def test_the_leads_chain_is_one_entry_and_the_agents_beside_it_are_numbered():
    _, activity = _lead_running()
    activity.on_event({"event": "step", **_helper("explore", "h1")})
    activity.on_event({"event": "step", **_helper("worker", "h2")})
    assert _bar(activity) == "agents (↓ switch): [coding › code]  2: explore  3: worker"
    # The chain is the request: its lead is what the status line follows
    assert "code is waiting for its model" in _render_activity_to_text(activity)


def test_a_flow_in_a_flow_and_its_agent_are_one_breadcrumb():
    _, activity = _lead_running()
    activity.on_event({"event": "step_done", **LEAD})
    activity.on_event({"event": "step", "flow": "coding", "step": "fixing", "subflow": "fix", "type": "flow", "depth": 1})
    activity.on_event({"event": "step", "flow": "fix", "step": "lead", "agent": "fixer", "type": "agent", "depth": 2})
    assert _bar(activity) is None
    activity.on_event({"event": "step", "flow": "fix", "step": "explore", "agent": "explore", "depth": 3, "helper": "h1"})
    assert _bar(activity) == "agents (↓ switch): [coding › fixing › fixer]  2: explore"


def test_flows_running_side_by_side_keep_their_own_agents():
    activity = Activity(_chat()[0].console)
    for flow in ("left", "right"):
        activity.on_event({"event": "step", "flow": "f", "step": flow, "subflow": flow, "type": "flow", "depth": 0})
    # The second flow's agent starts first
    for flow in ("right", "left"):
        activity.on_event({"event": "step", "flow": flow, "step": "work", "agent": f"{flow}_agent", "depth": 1})
    assert _bar(activity) == "agents (↓ switch): [left › left_agent]  2: right › right_agent"


def test_a_function_running_beside_the_lead_is_not_an_agent_to_switch_to():
    activity = Activity(_chat()[0].console)
    activity.on_event({"event": "step", "flow": "f", "step": "lint", "type": "function", "depth": 0})
    assert "lint is running" in _render_activity_to_text(activity)
    activity.on_event({"event": "step", "flow": "f", "step": "lead", "agent": "code", "depth": 0})
    assert _bar(activity) is None and activity.cycle_agent() is False
    assert "code is waiting for its model" in _render_activity_to_text(activity)


def test_down_goes_round_the_chain_and_the_agents_beside_it():
    chat, activity = _lead_running()
    activity.on_event({"event": "step", **_helper("explore", "h1")})
    activity.on_event({"event": "step", **_helper("worker", "h2")})
    seen = []
    for _ in range(3):
        chat._feed_key("\x1b[B")
        seen.append(_bar(activity).removeprefix("agents (↓ switch): "))
    assert seen == ["coding › code  [2: explore]  3: worker", "coding › code  2: explore  [3: worker]",
                    "[coding › code]  2: explore  3: worker"]


def test_the_selection_stays_on_its_agent_also_once_it_has_ended_until_down_goes_back_to_the_chain():
    chat, activity = _lead_running()
    explore, worker = _helper("explore", "h1"), _helper("worker", "h2")
    activity.on_event({"event": "step", **explore})
    activity.on_event({"event": "step", **worker})
    chat._feed_key("\x1b[B")
    chat._feed_key("\x1b[B")
    # Another agent ending doesn't move it
    activity.on_event({"event": "step_done", **explore})
    assert _bar(activity) == "agents (↓ switch): coding › code  [2: worker]"
    activity.on_event({"event": "step_done", **worker})
    assert _bar(activity) == "agents (↓ switch): coding › code  [worker · finished]"
    assert "worker finished" in _render_activity_to_text(activity)
    chat._feed_key("\x1b[B")
    assert _bar(activity) is None and activity.view_index == 0
    # The next agent beside the lead isn't selected by itself
    activity.on_event({"event": "step", **_helper("review", "h3")})
    assert _bar(activity) == "agents (↓ switch): [coding › code]  2: review"


def test_two_helpers_with_the_same_name_are_two_entries_with_their_own_text():
    chat, activity = _lead_running()
    first, second = _helper("explore", "h1"), _helper("explore", "h2")
    activity.on_event({"event": "step", **first})
    activity.on_event({"event": "step", **second})
    activity.on_event({"event": "delta", **first, "kind": "text", "text": "looking in docs"})
    activity.on_event({"event": "delta", **second, "kind": "text", "text": "looking in tests"})
    chat._feed_key("\x1b[B")
    chat._feed_key("\x1b[B")
    assert _bar(activity) == "agents (↓ switch): coding › code  2: explore  [3: explore]"
    assert "looking in tests" in _render_activity_to_text(activity)
    # The one that ends is the one that goes
    activity.on_event({"event": "step_done", **first})
    assert _bar(activity) == "agents (↓ switch): coding › code  [2: explore]"
    assert "looking in tests" in _render_activity_to_text(activity)


def test_a_background_helper_is_in_the_bar_while_the_tab_status_follows_the_lead():
    said = []
    activity = Activity(_chat()[0].console, reports=SimpleNamespace(status=lambda state, msg="": said.append(msg)))
    activity.on_event({"event": "step", **FLOW_STEP, "subflow": "coding"})
    activity.on_event({"event": "step", **LEAD})
    activity.on_event({"event": "step", **_helper("explore", "h1"), "background": True})
    activity.on_event({"event": "tool", **LEAD, "name": "run_tests", "arguments": "{}"})
    assert _bar(activity) == "agents (↓ switch): [coding › code]  2: explore"
    assert said[-1] == "code is calling run_tests"


def test_a_background_helper_left_running_is_not_said_to_have_answered():
    chat, buf = _chat()
    activity = Activity(chat.console)
    explore = {**_helper("explore", "h1"), "background": True}
    activity.on_event({"event": "step", **LEAD})
    activity.on_event({"event": "step", **explore})
    activity.on_event({"event": "step_done", **explore, "elapsed": 3, "still_running": True})
    said = buf.getvalue()
    assert "explore  in the background" in said and "left running" in said and "answered" not in said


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
    monkeypatch.setattr(chat, "_restore_tasks", lambda: None)
    monkeypatch.setattr(chat, "_loop", lambda: False)

    chat.run()

    assert order == ["clear", "banner"]


# ---------- Step 6: Per-task and chat-wide command scoping ----------

def test_new_command_is_per_task_and_only_task_1_records_session(tmp_path, monkeypatch):
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    recorded: list[tuple[str, str, str]] = []
    import modulus.core.sessions as sessions_mod
    monkeypatch.setattr(sessions_mod, "record_session", lambda dep, ws, sid, **kw: recorded.append((dep, ws, sid)))

    chat, _ = _chat()
    t1 = chat.tasks.tasks[1]
    t1_orig_sid = t1.session_id
    t2 = chat.tasks.new("second task")
    t2_orig_sid = t2.session_id

    # /new on task 2 only changes task 2's session_id; chat.session_id and record_session untouched
    chat.tasks.focus(t2.id)
    chat.handle("/new")
    assert t2.session_id != t2_orig_sid
    assert t1.session_id == t1_orig_sid
    assert chat.session_id == t1_orig_sid
    assert recorded == []

    # /new on task 1 updates task 1, chat.conversation, and records the folder's last session
    chat.tasks.focus(1)
    chat.handle("/new")
    assert t1.session_id != t1_orig_sid
    assert chat.conversation == t1.session_id
    assert chat.session_id == t1_orig_sid
    assert len(recorded) == 1
    assert recorded[0][2] == t1.session_id


def test_rename_command_renames_focused_task_and_only_task_1_renames_session(tmp_path, monkeypatch):
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    renamed: list[tuple[str, str]] = []
    import modulus.core.sessions as sessions_mod
    monkeypatch.setattr(sessions_mod, "record_session", lambda *a, **kw: None)
    monkeypatch.setattr(sessions_mod, "rename_session", lambda dep, ws, sid, name: renamed.append((sid, name)))

    chat, _ = _chat()
    t1 = chat.tasks.tasks[1]
    t2 = chat.tasks.new("initial title")

    # /rename on task 2 updates task 2's title only
    chat.tasks.focus(t2.id)
    chat.handle("/rename refactor parser")
    assert t2.title == "refactor parser"
    assert renamed == []

    # /rename on task 1 updates task 1's title and renames the saved session
    chat.tasks.focus(1)
    chat.handle("/rename main work")
    assert t1.title == "main work"
    assert renamed == [(chat.session_id, "main work")]


def test_trace_undo_compact_act_on_focused_task():
    class _Mem:
        def __init__(self):
            self.forgotten: list[tuple[str, float]] = []
            self.compacted: list[str] = []

        def forget_since(self, sid: str, since: float) -> int:
            self.forgotten.append((sid, since))
            return 2

        def compact(self, sid: str) -> int:
            self.compacted.append(sid)
            return 3

    chat, buf = _chat()
    mem = _Mem()
    chat.deployment.memories = {"a": {"m": mem}}
    chat.deployment.config = SimpleNamespace(nodes={})

    t1 = chat.tasks.tasks[1]
    t2 = chat.tasks.new("task two")
    t1.last = SimpleNamespace(started=10.0, trace=[{"flow": "flow_one", "steps": []}])
    t2.last = SimpleNamespace(started=20.0, trace=[{"flow": "flow_two", "steps": []}])
    chat.last = t1.last

    chat.tasks.focus(t2.id)
    chat.handle("/trace")
    out = buf.getvalue()
    assert "flow_two" in out
    assert "flow_one" not in out

    chat.handle("/compact")
    assert mem.compacted == [t2.session_id]

    chat.handle("/undo")
    assert mem.forgotten == [(t2.session_id, 20.0)]
    assert t2.last is None
    assert t1.last is not None
    assert chat.last is None
    chat.tasks.focus(1)
    assert chat.last is t1.last


def test_cost_command_shows_total_and_per_task_breakdown():
    chat, buf = _chat()
    t1 = chat.tasks.tasks[1]
    t2 = chat.tasks.new("bg task")
    t1.spent["requests"] = 1
    t1.spent["cost"] = 0.12
    t2.spent["requests"] = 2
    t2.spent["cost"] = 0.34
    chat.spent["requests"] = 3
    chat.spent["cost"] = 0.46
    chat.spent["input"] = 1000
    chat.spent["output"] = 500
    chat.spent["agents"] = {"coder": 0.46}

    chat.handle("/cost")
    out = buf.getvalue()
    assert "By task:" in out
    assert "#1 " in out
    assert "#2 bg task" in out


def test_profile_command_refused_while_any_task_running():
    chat, buf = _chat()
    switched: list[str | None] = []
    chat.source = SimpleNamespace(
        profile=None,
        profiles=lambda: {"fast": {}},
        set_profile=lambda name: (switched.append(name), {"ok": True})[1],
    )

    t2 = chat.tasks.new("running bg")
    t2.status = "running"

    # Task 1 is focused and idle, but task 2 is running -> must refuse
    chat.tasks.focus(1)
    chat.handle("/profile fast")
    assert switched == []
    assert "Cannot switch profiles while a task is running" in buf.getvalue()

    # Once task 2 finishes, switching succeeds
    t2.status = "done"
    chat.handle("/profile fast")
    assert switched == ["fast"]


def test_task_new_and_parallel_list_and_focus():
    chat, buf = _chat()
    chat.handle("/task new write docs")
    assert len(chat.tasks.tasks) == 2
    assert chat.tasks.focused == 2
    assert chat.tasks.tasks[2].title == "write docs"
    assert chat.tasks.tasks[2].status == "idle"

    # /parallel with no arg lists all tasks (including task 1 and task 2)
    buf.seek(0)
    buf.truncate(0)
    chat.handle("/parallel")
    out = buf.getvalue()
    assert "#1 " in out
    assert "#2 " in out
    assert "write docs" in out

    # /parallel #1 and /parallel view #2 switch focus
    chat.handle("/parallel #1")
    assert chat.tasks.focused == 1
    chat.handle("/parallel view #2")
    assert chat.tasks.focused == 2
    chat.handle("/task 1")
    assert chat.tasks.focused == 1


def test_shell_command_output_goes_to_focused_task_transcript():
    chat, _ = _chat()

    class _FakeApp:
        _transcript_gen = 0

        def write_transcript_only(self, renderable, gen=None):
            pass

    chat._textual_app = _FakeApp()
    t1 = chat.tasks.tasks[1]
    t2 = chat.tasks.new("shell task")
    chat.tasks.focus(t2.id)

    chat.handle("!echo step6-shell-output")
    t2_text = "\n".join(str(x) for x in t2.transcript)
    t1_text = "\n".join(str(x) for x in t1.transcript)
    assert "step6-shell-output" in t2_text
    assert "step6-shell-output" not in t1_text


def test_memory_command_lists_and_forgets_with_confirm(tmp_path, monkeypatch):
    from modulus.core.resources.memory.notes import NotesMemory

    mem = NotesMemory("notes", path=str(tmp_path / "notes"), scope="global")
    mem.save("use_uv", "Prefer uv for venvs", "user", "Run uv venv instead of python -m venv.")

    chat, buf = _chat(memories={"code": {"notes": mem}})

    # /memory lists saved notes.
    assert chat.handle("/memory") is True
    out = buf.getvalue()
    assert "use_uv" in out
    assert "Prefer uv for venvs" in out

    # /memory forget <name> cancels when declined.
    buf.truncate(0)
    buf.seek(0)
    monkeypatch.setattr(chat, "_confirm", lambda prompt: False)
    assert chat.handle("/memory forget use_uv") is True
    assert "Cancelled" in buf.getvalue()
    assert mem.read("use_uv") is not None

    # /memory forget <name> deletes when confirmed.
    buf.truncate(0)
    buf.seek(0)
    monkeypatch.setattr(chat, "_confirm", lambda prompt: True)
    assert chat.handle("/memory forget use_uv") is True
    assert "Forgot note 'use_uv'" in buf.getvalue()
    assert mem.read("use_uv") is None





def test_hook_runs_show_in_the_activity():
    chat, buf = _chat()
    activity = Activity(chat.console)
    activity.on_event({"event": "hook", "hook": "post_tool", "command": "ruff check --quiet .", "text": "ok", "warning": False})
    activity.on_event({"event": "hook", "hook": "pre_tool", "command": "gate", "text": "timed out", "warning": True})
    out = buf.getvalue()
    assert "hook post_tool: ruff check --quiet . (ok)" in out and "hook pre_tool: gate (timed out)" in out


def test_relative_image_paths_resolve_against_the_folder_modulus_started_in(tmp_path, monkeypatch):
    work, elsewhere = tmp_path / "work", tmp_path / "project"
    work.mkdir()
    elsewhere.mkdir()
    (work / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\npixels")
    monkeypatch.setenv("MODULUS_CWD", str(work))
    monkeypatch.chdir(elsewhere)
    chat, buf = _chat()

    assert chat.handle("/image shot.png") is True
    assert "will go with your next message" in buf.getvalue()
    assert len(chat._images.resolve("what is this?")[1]) == 1


def test_at_and_pasted_image_paths_use_the_start_folder(tmp_path, monkeypatch):
    import os
    from pathlib import Path

    from modulus.core.resources.attachments import ImageStore
    work, elsewhere = tmp_path / "work", tmp_path / "project"
    work.mkdir()
    elsewhere.mkdir()
    (work / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\npixels")
    monkeypatch.setenv("MODULUS_CWD", str(work))
    monkeypatch.chdir(elsewhere)
    base = Path(os.environ.get("MODULUS_CWD") or os.getcwd())
    store = ImageStore()
    assert store.paste("shot.png", base) is not None
    assert len(store.resolve("look at @shot.png", base)[1]) == 1


def test_image_command_holds_a_file_or_the_clipboard_for_the_next_message(tmp_path, monkeypatch):
    from modulus.core.resources import attachments
    from modulus.core.resources.llm.messages import Image
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\npixels")
    (tmp_path / "notes.txt").write_text("hi")
    monkeypatch.chdir(tmp_path)
    chat, buf = _chat()

    assert chat.handle(f"/image {shot}") is True
    assert "will go with your next message" in buf.getvalue()
    text, images, _ = chat._images.resolve("what is this?")
    assert [i.data for i in images] == [shot.read_bytes()]

    buf.truncate(0)
    buf.seek(0)
    assert chat.handle("/image notes.txt") is True
    assert "notes.txt is not an image file" in buf.getvalue()
    assert chat._images.resolve("again")[1] == []

    monkeypatch.setattr(attachments, "clipboard_image", lambda: Image("image/png", b"clip", "clipboard.png"))
    assert chat.handle("/image") is True
    assert [i.data for i in chat._images.resolve("and this?")[1]] == [b"clip"]

    def empty():
        raise attachments.ImageError(attachments.NO_CLIPBOARD_IMAGE)

    monkeypatch.setattr(attachments, "clipboard_image", empty)
    buf.truncate(0)
    buf.seek(0)
    assert chat.handle("/image") is True
    assert "no image on the clipboard" in buf.getvalue()


def test_a_chat_can_start_with_a_first_message():
    import io

    from rich.console import Console

    from modulus.core.parser import TomlParser
    from modulus.core.resources.agent import Agent
    from modulus.core.resources.deployment import Deployment
    from modulus.core.resources.flow import Flow
    from modulus.core.resources.runtime.terminal import TerminalChat
    from tests.fakes import ScriptedLLM

    llm = ScriptedLLM("Started on it")
    parser = TomlParser()
    flows = {"f": Flow(parser.parse_flow_text("f", '[node.a]\nagent = "a"'), {"a": Agent("a", llm)})}
    config = parser.parse_deployment_text("d", '[terminal.t]\ninput = "f"\n[flow.f]\ninput = "t"')

    class Source:
        deployment = Deployment(config, flows)

    out = io.StringIO()
    chat = TerminalChat(Source(), "t", console=Console(file=out, width=100, color_system=None),
                        read=lambda: None, first_message="fix the flaky test")
    chat.run()
    assert "fix the flaky test" in str(llm.messages[0])
    assert "Started on it" in out.getvalue()


def test_inline_markdown_draws_code_and_bold_without_the_marks():
    from modulus.core.resources.runtime.terminal.formatting import CODE_STYLE, inline_markdown

    text = inline_markdown("The bug is in `pkg/calc.py:2`: **add** subtracts.")
    assert text.plain == "The bug is in pkg/calc.py:2: add subtracts."
    styles = {text.plain[s.start:s.end]: str(s.style) for s in text.spans}
    assert styles["pkg/calc.py:2"] == CODE_STYLE and styles["add"] == "bold"
    assert inline_markdown("a ` b").plain == "a ` b"


def test_the_agents_notes_between_tool_calls_are_drawn_as_markdown():
    from modulus.core.resources.runtime.terminal.activity import Activity

    out = io.StringIO()
    console = Console(file=out, width=80, color_system=None)
    act = Activity(console, show_thinking=True, reports=None)
    printed = []
    act._emit = lambda *r: printed.extend(r)
    act.on_event({"event": "step", "flow": "code", "step": "coder", "agent": "coder", "depth": 0})
    act.on_event({"event": "turn_done", "flow": "code", "step": "coder",
                  "text": "The bug is in `pkg/calc.py:2`: **add** subtracts.", "input_tokens": 1, "output_tokens": 1})
    for r in printed:
        console.print(r)
    text = out.getvalue()
    assert "• The bug is in pkg/calc.py:2: add subtracts." in text and "`" not in text and "**" not in text


def _transcript_of(events, monkeypatch, show_steps=False):
    from modulus.core.resources.runtime.terminal.activity import Activity

    if show_steps:
        monkeypatch.setenv("MODULUS_SHOW_STEPS", "1")
    out = io.StringIO()
    console = Console(file=out, width=100, color_system=None)
    act = Activity(console, show_thinking=True, reports=None)
    printed = []
    act._emit = lambda *r: printed.extend(r)
    for e in events:
        act.on_event(e)
    for r in printed:
        console.print(r)
    return out.getvalue()


CODING_RUN = [
    {"event": "step", "flow": "coding", "step": "lead", "agent": "code", "depth": 0},
    {"event": "delta", "flow": "coding", "step": "lead", "kind": "text", "text": "Fixed the `add` bug."},
    {"event": "step_done", "flow": "coding", "step": "lead", "depth": 0, "next": ["check"], "elapsed": 3},
    {"event": "step", "flow": "coding", "step": "check", "type": "function", "depth": 0},
    {"event": "step_done", "flow": "coding", "step": "check", "depth": 0, "next": ["merge"], "elapsed": 1,
     "preview": '{"passed": true, "command": "pytest -q", "summary": "2 passed in 0.01s"}'},
    {"event": "step", "flow": "coding", "step": "merge", "type": "function", "depth": 0},
    {"event": "step_done", "flow": "coding", "step": "merge", "depth": 0, "next": ["answer"], "elapsed": 0,
     "preview": '{"verdict": "merged", "answer": "Fixed the add bug."}'},
    {"event": "step", "flow": "coding", "step": "answer", "type": "terminal.reply", "depth": 0},
    {"event": "step_done", "flow": "coding", "step": "answer", "depth": 0, "exit": True, "elapsed": 0,
     "preview": "Fixed the add bug."},
]


def test_flow_plumbing_is_left_out_of_the_chat_but_check_results_are_shown(monkeypatch):
    text = _transcript_of(CODING_RUN, monkeypatch)
    assert "code" in text
    assert "merge" not in text and "terminal.reply" not in text and "verdict" not in text and "{" not in text
    assert "✓ checks: 2 passed in 0.01s" in text
    # The lead's answer went on to plumbing only, so it isn't previewed: the final answer shows it once
    assert text.count("Fixed the") == 0


def test_a_failing_plumbing_step_is_still_shown(monkeypatch):
    events = CODING_RUN[:3] + [
        {"event": "step", "flow": "coding", "step": "merge", "type": "function", "depth": 0},
        {"event": "step_done", "flow": "coding", "step": "merge", "depth": 0, "error": "merge conflict in a.py",
         "elapsed": 0},
    ]
    assert "merge conflict in a.py" in _transcript_of(events, monkeypatch)


def test_every_step_can_be_shown(monkeypatch):
    text = _transcript_of(CODING_RUN, monkeypatch, show_steps=True)
    assert "merge" in text and "terminal.reply" in text


def test_a_tool_result_shows_its_last_line_where_test_runners_put_the_verdict(monkeypatch):
    run = [{"event": "step", "flow": "coding", "step": "lead", "agent": "code", "depth": 0},
           {"event": "tool", "flow": "coding", "step": "lead", "name": "run_tests", "arguments": {}},
           {"event": "tool_done", "flow": "coding", "step": "lead",
            "result": "$ pytest -q\n..F\nFAILED tests/test_calc.py::test_add\n\n1 failed, 2 passed in 0.03s\n"}]
    text = _transcript_of(run, monkeypatch)
    assert "$ pytest -q" in text and "1 failed, 2 passed in 0.03s" in text and "+2 lines" in text


def test_the_diff_command_shows_what_the_last_request_changed(monkeypatch):
    from tests.tui_helpers import _chat

    chat, buf = _chat()
    task = chat.tasks.current
    task.requests.append({"started": 100.0, "text": "fix add", "at": 100.0})
    seen = []
    monkeypatch.setattr(chat, "_changes_hook", lambda: (lambda since, sid=None: seen.append(since) or
                        "--- a/pkg/calc.py\n+++ b/pkg/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"))
    chat.handle("/diff", task=task)
    out = buf.getvalue()
    assert seen == [100.0]
    assert "pkg/calc.py" in out and "return a + b" in out and "+1" in out and "-1" in out


def test_a_diff_of_code_is_highlighted_and_keeps_its_change_colors():
    from modulus.core.resources.runtime.terminal.formatting import diff_lines

    diff = "--- a/pkg/calc.py\n+++ b/pkg/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"
    rows, added, removed = diff_lines(diff, 80)
    assert (added, removed) == (1, 1)
    assert [r.plain.strip() for r in rows] == ["1   def add(a, b):", "2 -     return a - b", "2 +     return a + b"]
    plus = rows[2]
    colors = {str(span.style) for span in plus.spans}
    assert len(colors) > 2                                        # keywords and names colored, not one style
    assert any("on #1e4d2b" in c for c in colors)                 # the added line's background is kept
    plain = diff_lines(diff.replace("calc.py", "notes.unknownext"), 80)[0]
    assert len({str(s.style) for s in plain[2].spans}) <= 2       # no lexer: as before


def test_the_context_command_shows_what_fills_each_agents_context():
    from types import SimpleNamespace

    from tests.tui_helpers import _chat

    chat, buf = _chat()
    report = {"system": 6100, "tools": 9800, "tool_count": 42, "deferred": 19, "history": 3200, "compact_at": 60000}
    agent = SimpleNamespace(name="code", context_report=lambda session=None: report)
    chat.deployment.flows = {"coding": SimpleNamespace(agents={"code": agent})}
    chat.handle("/context", task=chat.tasks.current)
    out = buf.getvalue()
    assert "code" in out and "6.1k" in out and "9.8k" in out and "42 tools" in out and "3.2k" in out
    assert "60.0k" in out or "60k" in out


def test_the_context_command_wraps_under_its_column_on_a_narrow_screen():
    from types import SimpleNamespace

    from tests.tui_helpers import _chat

    chat, buf = _chat()
    chat.console.width = 50
    report = {"system": 6100, "tools": 9800, "tool_count": 42, "deferred": 19, "history": 3200, "compact_at": 60000}
    agent = SimpleNamespace(name="code_review", context_report=lambda session=None: report)
    chat.deployment.flows = {"coding": SimpleNamespace(agents={"code_review": agent})}
    chat.handle("/context", task=chat.tasks.current)
    lines = [line for line in buf.getvalue().splitlines() if line.strip()]
    start = next(i for i, line in enumerate(lines) if "code_review" in line)
    column = lines[start].index("system")
    wrapped = lines[start + 1]
    assert wrapped[:column].strip() == "" and wrapped[column:].strip()   # continues under the details column
    assert all(line.startswith("  ") for line in lines)                  # nothing wraps to the left edge


TWO_HUNKS = ("--- a/pkg/calc.py\n+++ b/pkg/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n"
             "+    return a + b\n@@ -10,2 +10,2 @@\n def mul(a, b):\n-    return a\n+    return a * b\n")


def test_review_goes_hunk_by_hunk_and_takes_back_the_chosen_ones(monkeypatch):
    from tests.tui_helpers import _chat

    chat, buf = _chat()
    task = chat.tasks.current
    task.requests.append({"started": 100.0, "text": "fix add", "at": 100.0})
    reverted = []
    hooks = {"diff": lambda since, sid=None: TWO_HUNKS, "revert": lambda patch: reverted.append(patch) or "Took back 1"}
    monkeypatch.setattr(chat, "_hook", lambda name: hooks.get(name))
    monkeypatch.setattr(chat, "_changes_hook", lambda: hooks["diff"])
    answers = iter(["keep", "take back"])
    monkeypatch.setattr(chat, "_choose", lambda choices, **kw: next(answers))
    chat.handle("/review", task=task)
    out = buf.getvalue()
    assert "hunk 1 of 2" in out and "hunk 2 of 2" in out and "Took back 1" in out
    assert len(reverted) == 1 and "return a * b" in reverted[0] and "return a + b" not in reverted[0]


def test_review_with_a_number_still_sets_the_threshold(monkeypatch):
    from tests.tui_helpers import _chat

    chat, _ = _chat()
    called = []
    monkeypatch.setattr(chat, "_hook", lambda name: (lambda *a: "") if name == "revert" else None)
    monkeypatch.setattr(chat, "review_hunks", lambda task=None: called.append("review"))
    from modulus.core.resources.runtime.terminal import settings_commands
    monkeypatch.setattr(settings_commands, "handles", lambda chat, command: command == "/review")
    monkeypatch.setattr(settings_commands, "run", lambda chat, command, args: called.append(("set", args)))
    chat.handle("/review 200")
    chat.handle("/review")
    assert called == [("set", ["200"]), "review"]


def test_restart_starts_the_same_chat_again_with_its_conversation():
    from modulus.core.resources.runtime.terminal.commands import restart_argv

    argv = restart_argv("9384db9ebeed", ["/usr/bin/python3", "--resume", "old", "-m", "hi", "-c", "--profile", "local"])
    assert argv[-4:] == ["--profile", "local", "--resume", "9384db9ebeed"] and "hi" not in argv and "old" not in argv
    assert restart_argv(None, ["x", "run", "code"])[-3:] == ["run", "code", "--continue"]

    chat, buf = _chat()
    busy = SimpleNamespace(id=2, activity=object())
    chat.tasks.tasks[2] = busy
    assert chat.handle("/restart") is True and chat.restart_argv is None
    assert "Task #2 is running" in buf.getvalue()
    del chat.tasks.tasks[2]
    assert chat.handle("/restart") is False
    assert chat.restart_argv is not None and chat.restart_argv[-2:] == ["--resume", "sess1"] and not chat.update_first
    # /update: the same, after updating
    chat, buf = _chat()
    assert chat.handle("/update") is False and chat.update_first and chat.restart_argv[-2:] == ["--resume", "sess1"]
    assert "Updating Modulus" in buf.getvalue()


@pytest.mark.parametrize("command", ["/restart", "/update"])
@pytest.mark.parametrize("started_with, active, kept", [
    (["run", "code"], "cheap", ["run", "code", "--profile", "cheap"]),
    (["--profile", "local", "--no-open"], "cheap", ["--no-open", "--profile", "cheap"]),
    (["--profile=local"], "cheap", ["--profile", "cheap"]),
    (["--profile", "local"], None, []),          # /profile default, in a chat started on another
    (["run", "code"], None, ["run", "code"]),
])
def test_restart_and_update_keep_the_active_profile(monkeypatch, command, started_with, active, kept):
    monkeypatch.setattr("sys.argv", ["modulus-test", *started_with])
    chat, _ = _chat()
    chat.source.profile = active
    assert chat.handle(command) is False
    assert chat.restart_argv is not None and chat.restart_argv[3:] == [*kept, "--resume", "sess1"]


def test_a_restarted_chat_has_the_settings_changed_before_it(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from modulus.cli.main import app
    from modulus.core import settings

    (tmp_path / "modulus.toml").write_text('[vars]\nGREETING = "hi"\n[profile.formal]\nGREETING = "hello"\n')
    (tmp_path / "flows").mkdir()
    (tmp_path / "flows" / "app.toml").write_text(
        '[node.chat]\ntype = "terminal.chat"\nnext = ["say"]\n'
        '[node.say]\ntype = "template"\ntemplate = "{input}"\nnext = ["answer"]\n'
        '[node.answer]\ntype = "terminal.reply"\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    monkeypatch.setattr(run_cmd.signal, "signal", lambda *a: None)
    started, chats = [], []
    monkeypatch.setattr(run_cmd.os, "execv", lambda program, argv: started.append((argv, dict(os.environ))))

    def first(chat):
        chat.spent.update(cost=1.5, requests=2)
        for command in ("/profile formal", "/effort high", "/set NAME secret-value", "/set code.stall_timeout 600",
                        "/budget 3", "/budget session 20", "/thinking", "/restart"):
            chat.handle(command)
    monkeypatch.setattr(TerminalChat, "run", first)
    argv = ["--project", str(tmp_path), "run", "app"]
    monkeypatch.setattr("sys.argv", ["modulus-test", *argv])
    result = CliRunner().invoke(app, argv)
    assert result.exit_code == 0 and len(started) == 1, result.output
    argv, environment = started[0]
    assert "secret-value" not in " ".join(argv)      # `ps` shows a command line to every user

    # The new process: nothing in memory, only its command line and environment
    settings.clear()
    for name in set(environment) - set(os.environ):
        monkeypatch.setenv(name, environment[name])
    monkeypatch.setattr(TerminalChat, "run", lambda chat: chats.append((chat, dict(os.environ))))
    result = CliRunner().invoke(app, argv[3:])
    assert result.exit_code == 0 and len(chats) == 1, result.output
    chat, environment = chats[0]
    assert chat.source.profile == "formal" and chat.deployment.vars["GREETING"] == "hello"
    assert settings.effort() == "high" and chat.deployment.vars["EFFORT_STRONG"] == "high"
    assert settings.var("NAME") == "secret-value" and settings.agent_params("code")["stall_timeout"] == 600
    assert (chat.request_limit, chat.session_limit, chat.show_thinking) == (3, 20, False)
    assert chat.spent["cost"] == 1.5 and chat.spent["requests"] == 2      # so the session budget doesn't start over
    assert "secret-value" not in str(environment)    # not left for the commands the chat runs
    settings.set_effort("medium")                    # still an effort level, not separate changes
    assert settings.var("EFFORT_STRONG") is None and settings.var("NAME") == "secret-value"


@pytest.mark.parametrize("command", ["/restart", "/update"])
def test_a_restarted_chats_agents_use_the_kept_profiles_provider(tmp_path, monkeypatch, command):
    from typer.testing import CliRunner

    from modulus.cli.main import app
    from modulus.core import settings

    (tmp_path / "modulus.toml").write_text(
        '[vars]\nPROVIDER = "anthropic"\nPROVIDER_CHEAP = "@var:PROVIDER"\nMODEL_CHEAP = "claude-haiku-5-5"\n'
        '[profile.claude_code]\nPROVIDER = "claude_code"\nMODEL_CHEAP = "claude-opus-5-5"\n')
    for folder in ("flows", "agents"):
        (tmp_path / folder).mkdir()
    (tmp_path / "agents" / "triage.toml").write_text(
        '[agent]\nprompt = "Pick a route"\nllm = "cheap"\n'
        '[provider.main]\ntype = "@var:PROVIDER_CHEAP"\n'
        '[llm.cheap]\nprovider = "main"\nmodel = "@var:MODEL_CHEAP"\n')
    (tmp_path / "flows" / "app.toml").write_text(
        '[node.chat]\ntype = "terminal.chat"\nnext = ["triage"]\n'
        '[node.triage]\nagent = "triage"\nnext = ["answer"]\n'
        '[node.answer]\ntype = "terminal.reply"\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(run_cmd.signal, "signal", lambda *a: None)
    monkeypatch.setattr(importlib.import_module("modulus.cli.commands.update"), "update", lambda: True)
    started, used = [], []
    monkeypatch.setattr(run_cmd.os, "execv", lambda program, argv: started.append((argv, dict(os.environ))))

    def models(chat):
        return {(type(agent.llm.provider).__name__, agent.llm.get_model())
                for flow in chat.deployment.flows.values() for agent in flow.agents.values()}

    def first(chat):
        used.append(models(chat))
        for text in ("/profile claude_code", "/set NAME kept"):
            chat.handle(text)
        used.append(models(chat))
        chat.handle(command)
    monkeypatch.setattr(TerminalChat, "run", first)
    argv = ["--project", str(tmp_path), "run", "app"]
    monkeypatch.setattr("sys.argv", ["modulus-test", *argv])
    result = CliRunner().invoke(app, argv)
    assert result.exit_code == 0 and len(started) == 1, result.output

    # The new process: nothing in memory, only its command line and environment
    argv, environment = started[0]
    settings.clear()
    for name in set(environment) - set(os.environ):
        monkeypatch.setenv(name, environment[name])
    monkeypatch.setattr(TerminalChat, "run", lambda chat: used.append(models(chat)))
    result = CliRunner().invoke(app, argv[3:])
    assert result.exit_code == 0 and settings.var("NAME") == "kept", result.output
    switched = {("ClaudeCodeProvider", "claude-opus-5-5")}
    assert used == [{("AnthropicProvider", "claude-haiku-5-5")}, switched, switched]


@pytest.fixture
def modes(tmp_path, monkeypatch):
    """A project with a chat that has /approvals: modes(*args) runs `modulus run app` with them, and gives the result."""
    from typer.testing import CliRunner

    from modulus.cli.main import app

    (tmp_path / "modulus.toml").write_text('[vars]\nMODE = "auto"\n')
    (tmp_path / "flows").mkdir()
    chat = ('[node.chat]\ntype = "terminal.chat"\nnext = ["say"]\n{settings}'
            '[node.say]\ntype = "template"\ntemplate = "{{input}}"\nnext = ["answer"]\n'
            '[node.answer]\ntype = "terminal.reply"\n')
    (tmp_path / "flows" / "app.toml").write_text(chat.format(
        settings='[node.chat.settings]\napprovals = { var = "MODE", values = ["ask", "auto", "allow"] }\n'))
    (tmp_path / "flows" / "plain.toml").write_text(chat.format(settings=""))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    monkeypatch.setattr(run_cmd.signal, "signal", lambda *a: None)

    def run(*args, flow="app"):
        argv = ["--project", str(tmp_path), "run", flow, *args]
        monkeypatch.setattr("sys.argv", ["modulus-test", *argv])
        return CliRunner().invoke(app, argv)
    return run


def test_approvals_at_the_start_set_the_mode_of_that_session_only(modes, tmp_path, monkeypatch):
    from modulus.core import settings

    seen = []
    monkeypatch.setattr(TerminalChat, "run", lambda chat: seen.append((settings.var("MODE"), chat.deployment.vars["MODE"])))
    before = (tmp_path / "modulus.toml").read_text()
    for given in ("ask", "Allow"):
        assert modes("--approvals", given).exit_code == 0
        settings.clear()    # the process ends
    assert modes("--approvals", "default").exit_code == 0 and modes().exit_code == 0
    assert seen == [("ask", "ask"), ("allow", "allow"), (None, "auto"), (None, "auto")]
    assert (tmp_path / "modulus.toml").read_text() == before


@pytest.mark.parametrize("prompt", [[], ["-p", "hi"]])
def test_an_unknown_approvals_value_is_refused_with_the_valid_ones(modes, monkeypatch, prompt):
    from modulus.core import settings

    started = []
    monkeypatch.setattr(TerminalChat, "run", lambda chat: started.append(chat))
    monkeypatch.setattr(run_cmd, "headless_flow", lambda *a, **kw: started.append(a))
    for value in ("yolo", ""):
        refused = modes("--approvals", value, *prompt)
        assert refused.exit_code == 1 and "--approvals takes ask, auto, allow or default" in refused.output
    # Where it would set nothing, it isn't passed over either
    other = modes("--approvals", "ask", *prompt, flow="plain")
    assert other.exit_code == 1 and "no terminal chat with a /approvals setting" in other.output
    assert modes("--approvals", "ask", "--all").exit_code == 1
    assert started == [] and settings.all_vars() == {}


def test_approvals_before_the_command_is_refused():
    from typer.testing import CliRunner

    from modulus.cli.main import app

    refused = CliRunner().invoke(app, ["--approvals", "ask", "run", "app"])
    assert refused.exit_code == 2 and "it goes after the command" in refused.output


def test_a_single_request_runs_with_the_approvals_it_was_given(modes, monkeypatch):
    from modulus.core import settings

    seen = []
    monkeypatch.setattr(run_cmd, "headless_flow", lambda *a, **kw: seen.append(settings.var("MODE")) or True)
    assert modes("-p", "hi", "--approvals", "ask").exit_code == 0 and seen == ["ask"]


@pytest.mark.parametrize("typed, after", [([], "ask"), (["/approvals allow"], "allow"), (["/approvals default"], None)])
def test_a_restart_keeps_the_approvals_in_use(modes, monkeypatch, typed, after):
    from modulus.core import settings

    started, seen = [], []
    monkeypatch.setattr(run_cmd.os, "execv", lambda program, argv: started.append((argv, dict(os.environ))))

    def first(chat):
        for command in (*typed, "/restart"):
            chat.handle(command)
    monkeypatch.setattr(TerminalChat, "run", first)
    assert modes("--approvals", "ask").exit_code == 0
    argv, environment = started[0]
    settings.clear()    # the new process: only its command line and environment
    for name in set(environment) - set(os.environ):
        monkeypatch.setenv(name, environment[name])
    monkeypatch.setattr(TerminalChat, "run", lambda chat: seen.append(settings.var("MODE")))
    assert modes(*argv[argv.index("app") + 1:]).exit_code == 0 and seen == [after]


def test_the_approval_mode_stays_when_other_settings_stop_a_chat_from_starting():
    from modulus.core import settings

    settings.set_var("PROVIDER", "nonsense")
    settings.set_var("MODE", "ask")
    runner = SimpleNamespace(start=lambda name: {"ok": settings.var("PROVIDER") is None})
    assert run_cmd.start_flows(runner, ["app"], keep="MODE") == ["app"]
    assert settings.all_vars() == {"MODE": "ask"}


@pytest.mark.parametrize("raises", [False, True])
def test_settings_that_stop_a_restarted_chat_from_starting_are_dropped(capsys, raises):
    from modulus.core import settings

    def start(name):
        if settings.all_vars() and raises:
            raise TypeError("bad value")
        return {"ok": not settings.all_vars()}
    settings.set_var("PROVIDER", "nonsense")
    assert run_cmd.start_flows(SimpleNamespace(start=start), ["app"]) == ["app"]
    assert settings.all_vars() == {} and "settings" in capsys.readouterr().out


def test_the_terminal_is_put_back_before_a_restart_starts_the_new_chat():
    """/restart and /update replace the process: the keyboard protocol and modes the chat turned on are turned off."""
    import io

    from modulus.cli.commands.run import TERMINAL_RESET, reset_terminal

    class Tty(io.StringIO):
        def isatty(self):
            return True
    out = Tty()
    reset_terminal(out)
    assert out.getvalue() == TERMINAL_RESET and "\x1b[<99u" in TERMINAL_RESET and "\x1b[?1049l" in TERMINAL_RESET
    # Not a terminal (piped): nothing is written
    piped = io.StringIO()
    reset_terminal(piped)
    assert piped.getvalue() == ""
