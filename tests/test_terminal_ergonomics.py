# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for terminal chat ergonomics: !command, /compact, /sessions, and session picking."""
import importlib
import io
import json
from types import SimpleNamespace

from rich.console import Console

from modulus.core.resources.memory.conversation import LocalConversationMemory
from modulus.core.resources.runtime.terminal import DONE, TerminalChat, append_log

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
