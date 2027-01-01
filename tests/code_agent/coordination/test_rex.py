# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The terminal pane tools, with a stand-in for the rex command, and where open_terminal places a pane."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from code_tools.coordination import rex

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.resources.human import asking
from modulus.core.sessions.bus import with_session_context
from tests.support.sessions import BOSS, WORKER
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

    monkeypatch.setitem(g, "run_program", fake_run)
    g["rex_panes"].clear()
    g["approved_keys"].discard("rex:open")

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
    g["approved_keys"].clear()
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

    monkeypatch.setitem(g, "run_program", fake_run)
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
    g["rex_panes"].clear()
    g["rex_panes"].add("block:known")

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
    monkeypatch.setitem(g, "run_program", lambda args, timeout=15: (0, next(screens)))
    with asking(lambda q, c: (_ for _ in ()).throw(AssertionError("known pane should not ask"))):
        out = code("watch_terminal")("block:known", until_pattern=r"ALL DONE", timeout=5)
    assert "matched /ALL DONE/" in out and "ALL DONE" in out

    # Stops when idle for until_idle_seconds
    monkeypatch.setitem(g, "run_program", lambda args, timeout=15: (0, "steady output\n"))
    out = code("watch_terminal")("block:known", until_idle_seconds=0.02, timeout=5)
    assert "idle for 0.02s" in out and "steady output" in out

    # Polls stop flag so Ctrl+C cancels it
    monkeypatch.setitem(g, "stop_flag", lambda: (lambda: True))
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


# Where open_terminal places a pane: beside any pane, and a coordinator's workers in one column.

OWN, OTHER = "block:own", "block:other"
WORK = "modulus run code"


class FakeRex:
    """`rex` with one window, its panes in a tree of splits as Rex keeps them."""

    def __init__(self):
        self.labels = {OWN: "lead", OTHER: "editor"}
        self.layout = self.join("horizontal", {"block_id": OTHER}, {"block_id": OWN})
        self.splits: list[tuple[str, str]] = []
        self.resizes = 0

    @staticmethod
    def join(direction, before, after):
        return {"split": {"direction": direction, "ratio": 0.5, "before": before, "after": after}}

    def leaves(self, node):
        if "split" not in node:
            return [node["block_id"]]
        return self.leaves(node["split"]["before"]) + self.leaves(node["split"]["after"])

    def replace(self, node, block, change):
        if "split" not in node:
            return change(node) if node["block_id"] == block else node
        sides = {side: self.replace(node["split"][side], block, change) for side in ("before", "after")}
        if None in sides.values():
            return sides["before"] or sides["after"]
        return {"split": {**node["split"], **sides}}

    def close(self, block):
        self.layout = self.replace(self.layout, block, lambda node: None)
        del self.labels[block]

    def find(self, target):
        return next((b for b, label in self.labels.items() if target in (b, b.removeprefix("block:"), label)), None)

    def heights(self, node=None, height=1.0):
        node = node or self.layout
        if "split" not in node:
            return {node["block_id"]: round(height, 2)}
        split = node["split"]
        stacked = split["direction"] == "vertical"
        return {**self.heights(split["before"], height * split["ratio"] if stacked else height),
                **self.heights(split["after"], height * (1 - split["ratio"]) if stacked else height)}

    def widths(self, node=None, width=1.0):
        node = node or self.layout
        if "split" not in node:
            return {node["block_id"]: width}
        half = width / 2 if node["split"]["direction"] == "horizontal" else width
        return {**self.widths(node["split"]["before"], half), **self.widths(node["split"]["after"], half)}

    def resize(self, node, args):
        split = node["split"]
        for side in ("before", "after"):
            if {args["before_block_id"], args["after_block_id"]} <= set(self.leaves(split[side])):
                return self.resize(split[side], args)
        assert split["direction"] == args["direction"] and args["before_block_id"] in self.leaves(split["before"])
        split["ratio"] = args["ratio"]
        self.resizes += 1

    def run(self, args, timeout=30):
        if args[1] == "split":
            target = args[args.index("-b") + 1]
        elif args[1:3] == ["block", "inspect"]:
            target = args[-1]
        elif args[1:4] == ["api", "call", "session.view"]:
            return 0, json.dumps({"windows": [{"layers": [{"layout": None}, {"layout": self.layout}]}]})
        else:
            assert args[1:4] == ["api", "call", "session.resize_pane"]
            self.resize(self.layout, json.loads(args[4]))
            return 0, "{}"
        block = self.find(target)
        if block is None:
            return 3, f'Error: block target "{target}" not found'
        if args[1] == "block":
            return 0, json.dumps({"session_id": "session:1", "block": {"block_id": block, "label": self.labels[block]}})
        direction = args[2].removeprefix("--split=")
        new = f"block:new-{len(self.splits) + 1}"
        self.splits.append((direction, block))
        self.labels[new] = "shell"

        def beside(node):
            pair = [node, {"block_id": new}]
            if direction in ("left", "above"):
                pair.reverse()
            return self.join("horizontal" if direction in ("left", "right") else "vertical", *pair)
        self.layout = self.replace(self.layout, block, beside)
        return 0, json.dumps({"block_ids": [new]})


@pytest.fixture
def fake(live, monkeypatch):
    """A fake Rex around a live coordinator, whose approvals are kept in `fake.asked` and all given."""
    fake = FakeRex()
    fake.sessions = [{"session_id": BOSS}]
    fake.asked = []
    monkeypatch.setenv("REX_BLOCK", OWN)
    monkeypatch.setattr("modulus.core.sessions.bus.list_live_sessions", lambda home=None: fake.sessions)
    monkeypatch.setattr(rex, "rex_available", lambda: "rex")
    monkeypatch.setattr(rex, "run_program", fake.run)
    monkeypatch.setattr(rex, "rex_panes", set())
    monkeypatch.setattr(rex, "_worker_panes", [])
    monkeypatch.setattr(rex, "permit", lambda action: fake.asked.append(action))
    with with_session_context(BOSS, 1, str(live)):
        yield fake


def open_terminal(*args, **options):
    return rex.open_terminal(*args, **options)


def test_workers_are_stacked_in_one_even_column(fake):
    before = fake.widths()[OWN]
    open_terminal(WORK)
    assert fake.splits == [("right", OWN)] and fake.resizes == 0
    with_first = fake.widths()[OWN]
    assert with_first == before / 2
    for _ in range(3):
        open_terminal(WORK)
    assert fake.splits[1:] == [("below", "block:new-1"), ("below", "block:new-2"), ("below", "block:new-3")]
    assert fake.heights() == {OTHER: 1, OWN: 1, **{f"block:new-{n}": 0.25 for n in range(1, 5)}}
    assert fake.widths()[OWN] == with_first


def test_workers_opened_at_the_same_time_are_stacked_too(fake, live):
    def start(_):
        with with_session_context(BOSS, 1, str(live)):
            open_terminal(WORK)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(start, range(4)))
    assert [where for where, _ in fake.splits] == ["right", "below", "below", "below"]
    assert set(fake.heights().values()) == {1, 0.25}


def test_a_closed_worker_leaves_the_column_even(fake):
    for _ in range(3):
        open_terminal(WORK)
    fake.close("block:new-2")
    open_terminal(WORK)
    assert fake.splits[-1] == ("below", "block:new-3")
    assert [fake.heights()[f"block:new-{n}"] for n in (1, 3, 4)] == [0.33, 0.33, 0.33]
    # The last one closed: below the one that is still open
    fake.close("block:new-4")
    open_terminal(WORK)
    assert fake.splits[-1] == ("below", "block:new-3")


def test_with_every_worker_closed_the_next_goes_beside_the_session(fake):
    open_terminal(WORK)
    fake.close("block:new-1")
    assert "(right)" in open_terminal(WORK)
    assert fake.splits == [("right", OWN), ("right", OWN)]


def test_evening_out_moves_no_border_of_another_pane(fake):
    open_terminal(WORK)
    open_terminal("htop", anchor="block:new-1", direction="below")
    open_terminal(WORK)
    # Below the first worker, in its half: the pane under them keeps its height
    assert fake.heights() == {OTHER: 1, OWN: 1, "block:new-1": 0.25, "block:new-3": 0.25, "block:new-2": 0.5}


def test_an_explicit_anchor_or_direction_wins(fake):
    open_terminal(WORK)
    open_terminal(WORK, direction="below")
    open_terminal(WORK, anchor="editor")
    open_terminal(WORK, anchor="other", direction="left")
    assert fake.splits[1:] == [("below", OWN), ("right", OTHER), ("left", OTHER)] and fake.resizes == 0


@pytest.mark.parametrize("command", ["", "npm run dev", "modulus -p hi", "modulus run code --reports-to abcd",
                                     f"echo --reports-to {BOSS}"])
def test_a_pane_without_a_worker_goes_beside_the_session(fake, command):
    open_terminal(WORK)
    open_terminal(command)
    open_terminal(WORK)
    assert fake.splits == [("right", OWN), ("right", OWN), ("below", "block:new-1")]


def test_a_link_the_agent_wrote_itself_makes_a_worker(fake):
    open_terminal(f"modulus run code --reports-to {BOSS[:6]}")
    open_terminal(f"modulus run code --reports-to={BOSS}")
    assert fake.splits == [("right", OWN), ("below", "block:new-1")]


def test_a_named_anchor_that_is_gone_is_an_error(fake, monkeypatch):
    with pytest.raises(ValueError, match="no Rex pane `block:gone`.*closed"):
        open_terminal("htop", anchor="block:gone")
    assert fake.asked == []
    # Closed while the person was asked
    monkeypatch.setattr(rex, "permit", lambda action: fake.close(OTHER))
    with pytest.raises(ValueError, match="no Rex pane `editor`.*closed"):
        open_terminal("htop", anchor="editor")
    assert fake.splits == []


def test_the_question_names_a_pane_the_session_didnt_open(fake):
    open_terminal("htop", anchor="editor", direction="below")
    foreign = fake.asked[-1]
    assert "(below pane block:other labeled 'editor', which this session didn't open)" in foreign.question
    assert "block:other" in foreign.summary and foreign.keys[0] == "rex:open"
    open_terminal("htop", anchor="lead")
    open_terminal("htop")
    open_terminal("htop", anchor="block:new-1")
    assert all("didn't open" not in action.question for action in fake.asked[1:])
    assert "(right)" in fake.asked[1].question and "(right)" in fake.asked[2].question


def test_a_restarted_coordinator_goes_on_with_its_column(fake, monkeypatch):
    open_terminal(WORK)
    monkeypatch.setattr(rex, "rex_panes", set())
    monkeypatch.setattr(rex, "_worker_panes", [])
    # A worker the person started in a pane of their own is left alone
    fake.sessions += [{"session_id": WORKER, "reports_to": BOSS, "rex_block": "block:new-1"},
                      {"session_id": "persons", "reports_to": BOSS, "rex_block": OTHER}]
    open_terminal(WORK)
    assert fake.splits == [("right", OWN), ("below", "block:new-1")]
    assert fake.heights()["block:new-1"] == fake.heights()["block:new-2"] == 0.5
