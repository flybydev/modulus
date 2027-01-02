# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The agent's plan in the full-screen chat: the checklist under the status line, the dim line, and the box of /plan."""

import io
import re
import threading
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

from modulus.terminal.screen import listening
from modulus.terminal.screen.activity import Activity
from modulus.terminal.screen.textual_app import ModulusTerminalApp
from tests.support.tui import make_demo_chat, resized, screen_text, until

pytestmark = pytest.mark.slow

LONG = "Approvals: show who answered (worker s-3a1b, owns code_tools/approvals/, core/approvals/) " * 4


def _plan(marks, text="", name="Step"):
    """A plan with a step for each of `marks`: x done, > in progress, . to do."""
    status = {"x": "done", ">": "doing", ".": "todo"}
    return {"items": [{"text": f"{name} {n}", "status": status[mark]} for n, mark in enumerate(marks, 1)], "text": text}


def _request(app, written=None):
    """A request that runs in the shown task, whose agent has written a plan."""
    act = app.chat.tasks.current.activity = Activity(app.chat.console, input_box=app._snapshot_input)
    act.on_event({"event": "step", "step": "code", "agent": "code", "type": "agent", "depth": 0})
    if written is not None:
        act.on_event({"event": "plan", **written})
    return act


def _kept(chat, **plans):
    """What the chat's flow says of its conversations' plans, without the thread that asks it."""
    chat.listening = SimpleNamespace(plans=plans, names={}, wake=lambda: None, stop=lambda: None)


@asynccontextmanager
async def _open(width=100, height=30):
    chat = make_demo_chat(width, height)
    app = ModulusTerminalApp(chat)
    async with app.run_test(size=(width, height)) as pilot:
        yield chat, app, pilot


async def _shown(app, text, gone=None):
    """The screen's rows once `text` is on it, and `gone` isn't."""
    def there():
        app._refresh_bottom()
        screen = screen_text(app)
        return text in screen and not (gone and gone in screen)
    await until(there, f"{text!r} is on screen, without {gone!r}")
    await app.query_one("#live-area").wait_for_refresh()    # its new height reaches the screen a refresh later
    return [row.rstrip() for row in screen_text(app).splitlines()]


async def test_the_checklist_changes_in_place_under_the_status_line():
    async with _open() as (chat, app, _):
        task = chat.tasks.current
        act, before = _request(app), len(task.transcript)
        act.on_event({"event": "current_step", "step": "code", "depth": 0, "text": "Step 2"})
        await _shown(app, "code · Step 2")
        act.on_event({"event": "plan", **_plan("x>..")})
        rows = await _shown(app, "● 2. Step 2", gone="code · Step 2")       # it's in the list, so not on the line too
        at = next(n for n, row in enumerate(rows) if "ctrl+c to stop" in row)
        assert rows[at + 1:at + 5] == ["  ✓ 1 done", "  ● 2. Step 2", "  ○ 3. Step 3", "  ○ 4. Step 4"]
        act.on_event({"event": "plan", **_plan("xx>.")})
        await _shown(app, "● 3. Step 3", gone="Step 2")
        # Beside an agent chosen with the arrow keys it would read as that agent's
        act._selected = act.entries()[0][-1]
        await _shown(app, "ctrl+c to stop", gone="Step 3")
        act._selected = None
        await _shown(app, "● 3. Step 3")
        act.on_event({"event": "plan", **_plan("xxxx")})
        assert not any("done" in row for row in await _shown(app, "ctrl+c to stop", gone="Step 3"))
        assert len(task.transcript) == before


def test_the_checklist_fits_its_rows_and_width_and_keeps_the_order():
    from modulus.terminal.screen import plan

    long = {"items": [{"text": LONG, "status": "doing"}] * 3, "text": ""}
    cases = {
        "all": (_plan("x>.."), 80, 9, ["  ✓ 1 done", "  ● 2. Step 2", "  ○ 3. Step 3", "  ○ 4. Step 4"]),
        "at most six rows": (_plan("xx>......"), 80, 20, ["  ✓ 2 done", "  ● 3. Step 3", "  ○ 4. Step 4", "  ○ 5. Step 5",
                                                          "  ○ 6. Step 6", "  … 3 more to do · /plan"]),
        "in progress first": (_plan(".....>.>"), 80, 4, ["  ○ 1. Step 1", "  ● 6. Step 6", "  ● 8. Step 8",
                                                         "  … 5 more to do · /plan"]),
        "two rows": (_plan("x.>."), 80, 2, ["  ● 3. Step 3", "  … 2 more to do · /plan"]),
        "one row is too few": (_plan("x>"), 80, 1, []),
        "one row for one step": (_plan(">"), 80, 1, ["  ● 1. Step 1"]),
        "no room": (_plan(">"), 80, 0, []),
        "all done": (_plan("xx"), 80, 9, []),
        "no plan": (_plan(""), 80, 9, []),
    }
    wrong = {name: rows for name, (given, width, room, expected) in cases.items()
             if (rows := [row.plain for row in plan.checklist(given, width, room)]) != expected}
    assert not wrong
    for width in (20, 80, 120):
        rows = plan.checklist(long, width, 6)
        assert [row.plain[:13] for row in rows] == [f"  ● {n}. Approv" for n in (1, 2, 3)]
        assert all(row.cell_len <= width and row.plain.endswith("…") for row in rows)


@pytest.mark.parametrize("width", [34, 120])
async def test_the_checklist_gives_way_first_in_a_small_terminal(width):
    """Whatever the size, what's under the transcript is as it would be without a plan, but for the checklist's rows."""
    listed = {}
    async with _open(width) as (_, app, pilot):
        act = _request(app)
        for height in (30, 14, 12, 10, 8):
            await pilot.resize_terminal(width, height)
            await resized(app, width, height)
            act.plan, act.started = None, time.monotonic() + 60     # the time it shows stays 0s
            without = [row for row in await _shown(app, "stop") if row]
            act.on_event({"event": "plan", "items": [{"text": LONG, "status": "doing"}] * 4 + _plan("....")["items"]})
            app._refresh_bottom()
            await pilot.pause(0.1)
            rows = [row for row in await _shown(app, "stop") if row]
            steps = [row for row in rows if row.startswith(("  ● ", "  ○ ")) or "more to do" in row]
            assert all(len(row) <= width for row in rows)
            # The last five rows are the input box and the keys, and the status is right above the steps
            assert [row for row in rows if row not in steps][-5:] == without[-5:], f"{width}x{height}"
            listed[height] = len(steps)
    counts = list(listed.values())
    assert counts[0] == 6 and counts == sorted(counts, reverse=True) and counts[-1] == 0, listed


async def test_a_question_takes_the_place_of_the_checklist():
    async with _open() as (_, app, pilot):
        _request(app, _plan(">."))
        await _shown(app, "● 1. Step 1")
        asked = {"question": "Which port?", "choices": ["8000", "9000"], "done": threading.Event(), "answer": ""}
        app._pending_question = asked
        await _shown(app, "Which port?", gone="Step 1")
        await pilot.press("1")
        await until(asked["done"].is_set, "the question is answered")
        await _shown(app, "● 1. Step 1", gone="Which port?")


async def test_an_earlier_plan_is_one_dim_line_until_the_request_writes_it():
    async with _open() as (chat, app, _):
        idle = await _shown(app, "enter sends")
        _kept(chat, sess1=_plan("xx>....", name="Old"))
        rows = await _shown(app, "  plan 2/7 · /plan")
        # Nothing else changes
        assert [row for row in rows if row and "/plan" not in row] == [row for row in idle if row]
        act = _request(app)
        rows = await _shown(app, "ctrl+c to stop")
        assert "  plan 2/7 · /plan" in rows and not any("Old" in row for row in rows)
        act.on_event({"event": "plan", **_plan(">.")})
        await _shown(app, "● 1. Step 1", gone="plan 2/7")
        # Finished, or none: nothing stays behind
        chat.tasks.current.activity = None
        for kept in ({"sess1": _plan("xx")}, {}):
            _kept(chat, **kept)
            rows = [row for row in await _shown(app, "enter sends", gone="/plan") if row]
            assert rows[-5] == "⏺ code" and rows[-4:] == [row for row in idle if row][-4:]


async def test_a_resumed_conversations_plan_shows_before_any_request(monkeypatch, capfd):
    monkeypatch.setattr(listening, "POLL_SECONDS", 0.02)
    asked = []

    def broken(session):
        asked.append(session)
        raise OSError("no disk")
    async with _open() as (chat, app, _):
        hooks: dict[str, Any] = {"plan": lambda session: _plan("x>.") if session == "sess1" else None}
        monkeypatch.setattr(chat, "_hook", hooks.get)
        monkeypatch.setattr(listening.settings_commands, "chat_node_settings", lambda chat: {"plan": "its function"})
        chat.listening = listening.start(chat)
        await _shown(app, "  plan 1/3 · /plan")
        # When the plan can't be read, who listens still shows, and it's said once
        hooks.update(listening=lambda session, running: "coordinator", plan=broken)
        await until(lambda: len(asked) > 2, "it's asked again")
        await _shown(app, "coordinator", gone="plan 1/3")
    assert capfd.readouterr().err.count("no disk") == 1


async def test_each_task_shows_its_own_plan_and_a_new_conversation_none():
    async with _open() as (chat, app, _):
        first, other = chat.tasks.current, chat.tasks.new("second task")
        _kept(chat, sess1=_plan(">.", name="First"), **{other.session_id: _plan("x..", name="Second")})
        chat.tasks.focus(first.id)
        _request(app, _plan(">.", name="First"))
        await _shown(app, "● 1. First 1", gone="Second")
        chat.tasks.focus(other.id)
        await _shown(app, "plan 1/3 · /plan", gone="First 1")
        chat.handle("/plan")
        await _shown(app, "○ 2. Second 2")
        chat.tasks.focus(first.id)
        await _shown(app, "● 1. First 1", gone="Second 2")      # the open box follows
        chat._view.dismiss_btw()
        chat.tasks.focus(other.id)
        chat.handle("/new")
        await _shown(app, "enter sends", gone="plan 1/3")


async def test_the_box_has_the_whole_plan_and_stays_current():
    from textual import events
    from textual.widgets import Static

    async with _open(80) as (chat, app, pilot):
        _kept(chat)
        chat.handle("/plan")
        assert chat._view.btw_panel is None
        await _shown(app, "No plan yet: an agent writes one for work with several steps")
        written = "# Split the parser\n\n1. **Move** the tokens to their own module\n\n" + "\n\n".join(
            f"Paragraph {n}" for n in range(5))
        long = {"items": [{"text": "word " * 40 + "end", "status": "doing"}, *_plan("xxxxxxxxx")["items"]], "text": written}
        _kept(chat, sess1=long)
        sent = chat.deliver_attached_input(1, "/plan")      # a viewer or a program is answered with text
        assert "Split the parser" in sent["output"] and chat._view.btw_panel is None
        chat.handle("/plan")
        rows = await _shown(app, "plan 9/10")
        text = "\n".join(rows)
        assert "Split the parser" in text and "Move the tokens" in text and "**" not in text and "lines 1-" in text
        # A notice under the prompt takes its rows from the box, whose last row stays in view
        app._update_notice = "A newer Modulus is installed: /restart to use it. " * 3
        assert "esc to dismiss" in (await _shown(app, "A newer Modulus"))[-1]
        layout = app._btw_layout
        assert layout is not None

        def scrolled():
            return (chat._view.btw_panel or {})["scroll"]

        async def wheel(turned):
            y = app.query_one("#live-area", Static).region.bottom - 2
            app.screen._forward_event(turned(None, 2, y, 0, 1, 0, False, False, False, 2, y))
            await pilot.pause(0.05)

        await wheel(events.MouseScrollDown)
        assert scrolled() > 0
        await wheel(events.MouseScrollUp)
        for _ in range(layout["total"]):
            await pilot.press("shift+down")
        # It stops at the end, where every step is in full, wrapped under its own start
        rows = await _shown(app, f"-{layout['total']} of {layout['total']}")
        assert scrolled() == layout["total"] - layout["window"]
        at = next(n for n, row in enumerate(rows) if "end" in row and "word" in row)
        assert re.match(r"│ {7}word", rows[at]) and "✓ 10. Step 9" in "\n".join(rows[at:])
        for _ in range(layout["total"]):
            await pilot.press("shift+up")
        await _shown(app, "lines 1-")
        assert scrolled() == 0
        # While it's open it shows what the request writes, and the status line stays in view
        act = _request(app, _plan("x>.", name="New"))
        rows = await _shown(app, "● 2. New 2", gone="Split the parser")
        assert any("ctrl+c to stop" in row for row in rows) and "plan 1/3" in "\n".join(rows)
        act.on_event({"event": "plan", **_plan("xx>", name="New")})
        await _shown(app, "● 3. New 3")
        await pilot.press("escape")
        assert chat._view.btw_panel is None
        await _shown(app, "✓ 2 done")
        app._busy_tasks.add(1)      # also while the request runs, which goes on as it was
        before, sent = (dict(act.plan or {}), list(chat._queued)), chat.deliver_attached_input(1, "/plan")
        assert sent["queued"] is False and "● 3. New 3" in sent["output"] and chat._view.btw_panel is None
        assert (act.plan, list(chat._queued)) == before and chat.tasks.current.activity is act and 1 in app._busy_tasks


async def test_what_a_model_writes_in_a_plan_is_drawn_as_text():
    step = "[bold red]Fix[/] \x1b[2J\x1b]0;title\x07the\n [link=x]parser"
    async with _open() as (chat, app, _):
        act = _request(app, {"items": [{"text": step, "status": "odd"}, "no step"], "text": "[red]A\x1b[31mB"})
        rows = await _shown(app, "○ 1. [bold red]Fix[/] ]0;titlethe [link=x]parser")
        chat.handle("/plan")
        rows = await _shown(app, "[red]AB")
        assert any("○ 1. [bold red]Fix[/] ]0;titlethe [link=x]parser" in row for row in rows)
        assert "\x1b" not in str(act.plan)


def test_the_line_by_line_chat_prints_the_plan(monkeypatch):
    chat = make_demo_chat(80, 30)
    printed = io.StringIO()
    chat.console = Console(file=printed, width=80)
    monkeypatch.setattr(chat, "_hook", lambda name: lambda session: _plan("x>") if session == "sess1" else None)
    chat.handle("/plan")
    assert "✓ 1. Step 1" in printed.getvalue() and chat._view.btw_panel is None

    def broken(session):
        raise OSError("no disk")
    monkeypatch.setattr(chat, "_hook", lambda name: broken)
    chat.handle("/plan")
    assert "Couldn't show the plan: no disk" in printed.getvalue()
