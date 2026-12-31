# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for where open_terminal places a pane: beside any pane, and a coordinator's workers in one column."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from modulus.core.sessions.bus import with_session_context
from tests.core.sessions.test_bus import short_home as short_home
from tests.core.sessions.test_reports_to import BOSS, WORKER
from tests.core.sessions.test_reports_to import live as live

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
    from code_tools.coordination import rex

    fake = FakeRex()
    fake.sessions = [{"session_id": BOSS}]
    fake.asked = []
    monkeypatch.setenv("REX_BLOCK", OWN)
    monkeypatch.setattr("modulus.core.sessions.bus.list_live_sessions", lambda home=None: fake.sessions)
    monkeypatch.setattr(rex, "_rex_available", lambda: "rex")
    monkeypatch.setattr(rex, "_run", fake.run)
    monkeypatch.setattr(rex, "_rex_panes", set())
    monkeypatch.setattr(rex, "_worker_panes", [])
    monkeypatch.setattr(rex, "permit", lambda action: fake.asked.append(action))
    with with_session_context(BOSS, 1, str(live)):
        yield fake


def open_terminal(*args, **options):
    from code_tools.coordination import rex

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
    from code_tools.coordination import rex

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
    from code_tools.coordination import rex

    open_terminal(WORK)
    monkeypatch.setattr(rex, "_rex_panes", set())
    monkeypatch.setattr(rex, "_worker_panes", [])
    # A worker the person started in a pane of their own is left alone
    fake.sessions += [{"session_id": WORKER, "reports_to": BOSS, "rex_block": "block:new-1"},
                      {"session_id": "persons", "reports_to": BOSS, "rex_block": OTHER}]
    open_terminal(WORK)
    assert fake.splits == [("right", OWN), ("below", "block:new-1")]
    assert fake.heights()["block:new-1"] == fake.heights()["block:new-2"] == 0.5
