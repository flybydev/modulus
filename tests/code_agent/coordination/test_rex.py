# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The terminal pane tools, with a stand-in for the rex command."""
import json

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.resources.human import asking
from tests.support.tool_parts import code


def test_rex_terminal_panes_require_permission_and_run_rex_cli(repo, monkeypatch):
    g = code("open_terminal").__globals__
    # Outside Rex, open_terminal fails cleanly
    monkeypatch.delenv("REX_BLOCK", raising=False)
    monkeypatch.delenv("REX_SERVER", raising=False)
    monkeypatch.setenv("TERM_PROGRAM", "other")
    with pytest.raises(ValueError, match="Rex terminal is not available"):
        code("open_terminal")("echo hi")

    # Inside Rex with a fake rex CLI
    monkeypatch.setenv("REX_BLOCK", "block:anchor")
    monkeypatch.setattr(g["shutil"], "which", lambda name: "/usr/local/bin/rex" if name == "rex" else None)

    calls = []
    def fake_run(args, timeout=30):
        calls.append(args)
        if args[1] == "split":
            return 0, '{"block_ids": ["block:new-1"]}'
        if args[1] == "capture":
            return 0, "hello from rex\n"
        if args[1] == "send":
            return 0, ""
        if args[1] == "send-key":
            return 0, ""
        if args[1] == "block" and args[2] == "close":
            return 0, ""
        if args[1:3] == ["block", "inspect"] and args[-1] == "demo":
            return 0, '{"session_id": "s", "block": {"block_id": "block:new-1", "label": "demo"}}'
        return 1, "unexpected"

    monkeypatch.setitem(g, "_run", fake_run)
    g["_rex_panes"].clear()
    g["_approved"].discard("rex:open")

    # Declined by user
    with asking(lambda q, c: "no"):
        with pytest.raises(ValueError, match="declined"):
            code("open_terminal")("echo hi")
    assert calls == []

    # Approved by user: splits relative to REX_BLOCK, captures, and closes without re-asking
    asked = []
    with asking(lambda q, c: asked.append(q) or "yes"):
        out = code("open_terminal")("echo hi", direction="below", label="demo")
    assert "block:new-1" in out
    assert asked and "echo hi" in asked[0]
    assert calls[0][:5] == ["/usr/local/bin/rex", "split", "--split=below", "--cwd", str(repo)]
    assert "-b" in calls[0] and "block:anchor" in calls[0]
    assert "--label" in calls[0] and "demo" in calls[0]
    assert calls[0][-4:] == ["--shell=none", "--", "bash", "-lc", "echo hi"][-4:]

    assert code("read_terminal")("block:new-1") == "hello from rex"
    assert code("read_terminal")("demo") == "hello from rex"

    # send_terminal: safe text and keys work on known pane without asking
    assert "sent text" in code("send_terminal")("block:new-1", text="echo hi")
    assert calls[-2:] == [
        ["/usr/local/bin/rex", "send", "-b", "block:new-1", "--", "echo hi"],
        ["/usr/local/bin/rex", "send-key", "-b", "block:new-1", "enter"],
    ]
    assert "sent text" in code("send_terminal")("block:new-1", text="echo hi", enter=False)
    assert calls[-1] == ["/usr/local/bin/rex", "send", "-b", "block:new-1", "--", "echo hi"]
    assert "sent key ctrl-c" in code("send_terminal")("block:new-1", key="ctrl-c")
    assert calls[-1] == ["/usr/local/bin/rex", "send-key", "-b", "block:new-1", "ctrl-c"]

    # send_terminal: unsafe command on known pane asks for approval
    with asking(lambda q, c: "no"):
        with pytest.raises(ValueError, match="declined"):
            code("send_terminal")("block:new-1", text="npm run dev")

    # send_terminal: unknown pane asks for approval
    with asking(lambda q, c: "no"):
        with pytest.raises(ValueError, match="declined"):
            code("send_terminal")("block:other", text="echo hi")
        with pytest.raises(ValueError, match="declined"):
            code("send_terminal")("block:other", key="ctrl-c")

    assert code("close_terminal")("block:new-1") == "closed Rex pane block:new-1"

    # Reading or closing an unknown pane asks permission
    with asking(lambda q, c: "no"):
        with pytest.raises(ValueError, match="declined"):
            code("read_terminal")("block:other")
        with pytest.raises(ValueError, match="declined"):
            code("close_terminal")("block:other")

    # Unsafe command with "don't ask again" approves both rex:open and the command key
    g["_approved"].clear()
    asked.clear()
    with asking(lambda q, c: asked.append((q, c)) or c[1]):
        code("open_terminal")("npm install x")
    assert len(asked) == 1
    assert "yes, always in this workspace" in asked[0][1] and "yes, always in every project" in asked[0][1]
    assert "Needs your approval: opening Rex panes, `npm install`" in asked[0][0]
    # Second call with same unsafe command runs without asking again
    with asking(lambda q, c: (_ for _ in ()).throw(AssertionError("should not ask again"))):
        code("open_terminal")("npm install x")


def test_list_terminals_lists_panes_with_programs_without_approval(repo, monkeypatch):
    g = code("list_terminals").__globals__
    monkeypatch.setenv("REX_BLOCK", "block:self-1")
    monkeypatch.setattr(g["shutil"], "which", lambda name: "/usr/local/bin/rex" if name == "rex" else None)

    def fake_run(args, timeout=30):
        if args[1:4] == ["block", "list", "--json"]:
            return 0, json.dumps({
                "blocks": [
                    {"block_id": "block:self-1", "label": "lead", "window_id": "window:w1"},
                    {"block_id": "block:other-2", "label": "worker", "window_id": "window:w2"},
                    {"block_id": "block:err-3", "label": "shell", "window_id": "window:w2"},
                ]
            })
        if args[1:5] == ["block", "call", "-b", "block:self-1"]:
            return 0, json.dumps({
                "foreground": {
                    "name": "Python",
                    "script": "/opt/homebrew/bin/modulus",
                    "cwd": "/Users/micky/Documents/modulus",
                    "pid": 100,
                }
            })
        if args[1:5] == ["block", "call", "-b", "block:other-2"]:
            return 0, json.dumps({"foreground": {"name": "claude", "cwd": "/tmp/other", "pid": 200}})
        if args[1:5] == ["block", "call", "-b", "block:err-3"]:
            return 1, "not found"
        return 1, "unexpected"

    monkeypatch.setitem(g, "_run", fake_run)
    # Must not ask for approval
    with asking(lambda q, c: (_ for _ in ()).throw(AssertionError("list_terminals should not ask"))):
        out = code("list_terminals")()

    lines = out.splitlines()
    assert len(lines) == 3
    assert "block:self-1" in lines[0] and "label='lead'" in lines[0] and "window=window:w1" in lines[0]
    assert "program=modulus" in lines[0] and "cwd=/Users/micky/Documents/modulus" in lines[0] and "(this pane)" in lines[0]
    assert "block:other-2" in lines[1] and "program=claude" in lines[1] and "cwd=/tmp/other" in lines[1] and "(this pane)" not in lines[1]
    assert "block:err-3" in lines[2] and "program=unknown" in lines[2]


def test_environment_includes_rex_block_when_set(repo, monkeypatch):
    rex_g = code("open_terminal").__globals__
    monkeypatch.setattr(rex_g["shutil"], "which", lambda name: "/usr/local/bin/rex" if name == "rex" else None)

    monkeypatch.setenv("REX_BLOCK", "block:self-99")
    assert "this pane: block:self-99" in code("place")() and "this pane: block:self-99" in code("now")()
    # Each session has its own: in the system prompt, it would keep sessions from sharing the provider's cache of it
    assert "block:self-99" not in code("environment")()

    monkeypatch.delenv("REX_BLOCK", raising=False)
    monkeypatch.setenv("REX_SERVER", "1")
    env_without = code("place")()
    assert "Terminal: Rex" in env_without
    assert "this pane:" not in env_without


def test_watch_terminal_matches_pattern_idle_approval_and_cancel(repo, monkeypatch):
    from modulus.core.resources.agent import Stopped

    g = code("watch_terminal").__globals__
    monkeypatch.setenv("REX_BLOCK", "block:self-1")
    monkeypatch.setattr(g["shutil"], "which", lambda name: "/usr/local/bin/rex" if name == "rex" else None)
    monkeypatch.setitem(g, "_WATCH_POLL_INTERVAL", 0.01)
    g["_rex_panes"].clear()
    g["_rex_panes"].add("block:known")

    # Validation
    with pytest.raises(ValueError, match="until_pattern or until_idle_seconds"):
        code("watch_terminal")("block:known")
    with pytest.raises(ValueError, match="invalid regex"):
        code("watch_terminal")("block:known", until_pattern="[bad")

    # Unknown pane requires approval
    with asking(lambda q, c: "no"):
        with pytest.raises(ValueError, match="declined"):
            code("watch_terminal")("block:other", until_pattern="done")

    # Matches pattern on second capture without asking on known pane
    screens = iter(["building...\n", "building...\nALL DONE\n"])
    monkeypatch.setitem(g, "_run", lambda args, timeout=15: (0, next(screens)))
    with asking(lambda q, c: (_ for _ in ()).throw(AssertionError("known pane should not ask"))):
        out = code("watch_terminal")("block:known", until_pattern=r"ALL DONE", timeout=5)
    assert "matched /ALL DONE/" in out and "ALL DONE" in out

    # Stops when idle for until_idle_seconds
    monkeypatch.setitem(g, "_run", lambda args, timeout=15: (0, "steady output\n"))
    out = code("watch_terminal")("block:known", until_idle_seconds=0.02, timeout=5)
    assert "idle for 0.02s" in out and "steady output" in out

    # Polls stop flag so Ctrl+C cancels it
    monkeypatch.setitem(g, "_stop_flag", lambda: (lambda: True))
    with pytest.raises(Stopped):
        code("watch_terminal")("block:known", until_pattern="never", timeout=5)


def test_code_template_wires_rex_awareness_and_account_skill_dirs(tmp_path, monkeypatch):
    from modulus.core.skills import available

    root = HOME_TEMPLATE
    prompt = (root / "prompts/code.prompt").read_text()
    assert "list_terminals" in prompt and "modulus" in prompt and "ask before reading" in prompt

    code_toml = (root / "agents/code.toml").read_text()
    assert '"list_terminals"' in code_toml and '"watch_terminal"' in code_toml
    assert "[tool.list_terminals]" in code_toml and "[tool.watch_terminal]" in code_toml

    for name in ("code.toml", "code_ask.toml", "code_quick.toml", "code_worker.toml"):
        text = (root / "agents" / name).read_text()
        assert '"~/.agents/skills"' in text and '"~/.claude/skills"' in text

    # ~ in skill_dirs expands to the user's home folder
    fake_home = tmp_path / "home"
    rex_skill = fake_home / ".claude" / "skills" / "rex"
    rex_skill.mkdir(parents=True)
    (rex_skill / "SKILL.md").write_text("---\nname: rex\ndescription: Rex terminal skill\n---\nUse rex.\n")
    monkeypatch.setenv("HOME", str(fake_home))
    found = available(tmp_path, ["~/.agents/skills", "~/.claude/skills"])
    assert "rex" in found and found["rex"].description == "Rex terminal skill"
