# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Choosing an agent in the agents bar shows its own transcript, in the chat and in the attached viewer."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from rich.text import Text

from modulus.core.resources.agent import Agent, AgentTool
from modulus.core.resources.runtime.terminal.activity import Activity
from modulus.core.resources.runtime.terminal.attach_app import AttachApp
from modulus.core.resources.runtime.terminal.task import _TaskConsole
from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp
from modulus.core.resources.runtime.terminal.views import AgentLine, trim, whole
from modulus.core.resources.tool import Function
from tests.fakes import ScriptedLLM, tool_call
from tests.test_attach_app import FakeConn
from tests.test_textual_ui import _export_screen_text, _make_demo_chat, _run_with_timeout
from tests.tui_helpers import until

SIZE = (110, 40)
LEAD = {"flow": "coding", "step": "lead", "agent": "code", "type": "agent", "depth": 0}


def _helper(name: str, id: str, **more: Any) -> dict[str, Any]:
    return {"flow": "coding", "step": name, "agent": name, "type": "agent", "depth": 1, "helper": id, **more}


FIRST, SECOND = _helper("explore", "h1"), _helper("explore", "h2")


def _call(activity: Activity, who: dict[str, Any], name: str, result: str, **more: Any) -> None:
    activity.on_event({"event": "tool", **who, "name": name, "arguments": "{}", **more})
    activity.on_event({"event": "tool_done", **who, "name": name, "result": result, **more})


def _start(chat) -> Activity:
    """The focused task's request, as run_request sets it up, with the lead and two helpers of one tool working."""
    task = chat.tasks.current
    task.status = "running"
    task.activity = activity = Activity(_TaskConsole(chat, task))
    activity.on_event({"event": "step", **LEAD})
    _call(activity, LEAD, "lead_tool", "lead result")
    for who, n in ((FIRST, "one"), (SECOND, "two")):
        activity.on_event({"event": "step", **who, "from": ["code"]})
        _call(activity, who, f"tool_{n}", f"result {n}")
        activity.on_event({"event": "turn_done", **who, "text": f"reply {n}"})
    return activity


def _end(chat) -> None:
    chat.tasks.current.activity = None
    chat.tasks.current.status = "done"


def _shown(app) -> str:
    return "\n".join(line.text.rstrip() for line in app.query_one("#transcript").lines)


def _in_chat(check, chat=None) -> None:
    async def run():
        used = chat or _make_demo_chat(*SIZE)
        app = ModulusTerminalApp(used)
        async with app.run_test(size=SIZE) as pilot:
            await pilot.pause(0.05)
            await check(used, app, pilot)

    _run_with_timeout(run)


def test_choosing_a_helper_shows_only_what_it_did_also_beside_another_of_the_same_tool():
    async def check(chat, app, pilot):
        _start(chat)
        await pilot.press("down", "down")
        await pilot.pause(0.05)
        shown = _shown(app)
        assert all(part in shown for part in ("tool_two", "result two", "reply two"))
        assert not any(part in shown for part in ("lead_tool", "lead result", "tool_one", "result one", "reply one"))
        screen = _export_screen_text(app)
        assert "explore (h2) · ↓ back to the whole request" in screen
        assert "[3: explore]" in screen

    _in_chat(check)


def test_the_whole_request_comes_back_in_order_and_once_with_what_arrived_meanwhile():
    async def check(chat, app, pilot):
        activity = _start(chat)
        await pilot.pause(0.1)
        before = _shown(app)
        await pilot.press("down")
        # From the request's own thread, as in a real one: some of it is still on its way when the view changes
        worker = threading.Thread(target=lambda: [
            _call(activity, who, name, f"{name} result")
            for who, name in ((LEAD, "late_lead"), (FIRST, "late_one"), (SECOND, "late_two"))])
        worker.start()
        worker.join(timeout=5)
        await pilot.press("down", "down")
        await pilot.pause(0.1)
        shown = _shown(app)
        assert shown.startswith(before)
        added = shown.removeprefix(before)
        order = [added.index(f"{name}(") for name in ("late_lead", "late_one", "late_two")]
        assert order == sorted(order)
        assert all(shown.count(f"{name} result") == 1 for name in ("late_lead", "late_one", "late_two"))
        assert "back to the whole request" not in _export_screen_text(app)

    _in_chat(check)


def test_new_lines_of_the_chosen_helper_show_as_they_come_and_the_others_dont():
    async def check(chat, app, pilot):
        activity = _start(chat)
        await pilot.press("down")
        for who, name in ((LEAD, "late_lead"), (FIRST, "late_one"), (SECOND, "late_two")):
            _call(activity, who, name, "ok")
        await pilot.pause(0.1)
        shown = _shown(app)
        assert "late_one" in shown and "late_lead" not in shown and "late_two" not in shown

    _in_chat(check)


def test_a_helper_that_finishes_stays_on_screen_marked_until_the_person_moves():
    async def check(chat, app, pilot):
        activity = _start(chat)
        await pilot.press("down", "down")
        activity.on_event({"event": "step_done", **FIRST})
        activity.on_event({"event": "step_done", **SECOND, "answer": "the final answer"})
        await until(lambda: "[explore · finished]" in _export_screen_text(app), "the bar marks the helper as finished")
        screen = _export_screen_text(app)
        assert "tool_two" in _shown(app) and "the final answer" in _shown(app)
        assert "explore (h2) · finished · ↓ back to the whole request" in screen
        assert "[explore · finished]" in screen
        await pilot.press("down")
        await pilot.pause(0.05)
        assert "lead_tool" in _shown(app) and "tool_two" in _shown(app)
        # The whole request says that it answered, as before, not what
        assert "the final answer" not in _shown(app)
        assert "agents (" not in _export_screen_text(app)

    _in_chat(check)


def test_the_view_outlasts_the_request_and_down_shows_its_answer():
    async def check(chat, app, pilot):
        _start(chat)
        await pilot.press("down")
        await pilot.pause(0.05)
        _end(chat)
        _TaskConsole(chat, chat.tasks.current).print("the lead's answer")
        await pilot.pause(0.2)
        assert "tool_one" in _shown(app) and "the lead's answer" not in _shown(app)
        await pilot.press("down")
        await pilot.pause(0.05)
        assert "lead_tool" in _shown(app) and _shown(app).count("the lead's answer") == 1

    _in_chat(check)


def test_sending_a_message_goes_back_to_the_whole_request():
    async def check(chat, app, pilot):
        chat.handle = lambda text, task=None: True
        _start(chat)
        await pilot.press("down")
        await pilot.pause(0.05)
        _end(chat)
        await pilot.press(*"next", "enter")
        await pilot.pause(0.1)
        assert "lead_tool" in _shown(app) and _shown(app).count("> next") == 1

    _in_chat(check)


def test_with_several_tasks_down_still_leaves_a_helpers_view():
    async def check(chat, app, pilot):
        activity = _start(chat)
        await pilot.press("down", "down")
        chat.tasks.new("another task")
        await pilot.press("down")
        await pilot.pause(0.05)
        assert activity.view() is None and "lead_tool" in _shown(app)
        assert chat._selected_task is None

    _in_chat(check)


def test_each_task_keeps_the_view_it_was_left_in():
    async def check(chat, app, pilot):
        _start(chat)
        await pilot.press("down")
        other = chat.tasks.new("another task")
        _TaskConsole(chat, other).print("other task's line")
        await pilot.press("alt+right")
        await pilot.pause(0.05)
        assert _shown(app) == "other task's line" and "explore (h1)" not in _export_screen_text(app)
        await pilot.press("alt+left")
        await pilot.pause(0.05)
        assert "tool_one" in _shown(app) and "lead_tool" not in _shown(app)

    _in_chat(check)


def test_with_nobody_beside_the_lead_down_leaves_the_transcript_alone():
    async def check(chat, app, pilot):
        task = chat.tasks.current
        task.status = "running"
        task.activity = activity = Activity(_TaskConsole(chat, task))
        activity.on_event({"event": "step", **LEAD})
        _call(activity, LEAD, "lead_tool", "lead result")
        await pilot.pause(0.05)
        before, drawn = _shown(app), app._transcript_gen
        await pilot.press("down")
        await pilot.pause(0.05)
        assert _shown(app) == before and app._transcript_gen == drawn
        assert not app.query_one("#view-line").display

    _in_chat(check)


def test_an_entry_that_isnt_an_agent_can_show_lines_of_its_own():
    class Output:
        """A background command's output, which isn't in the task's transcript."""

        def __init__(self, *lines: str) -> None:
            self.output = lines
            self.key = ("shell", len(lines))

        def lines(self, transcript: list[Any]) -> list[Any]:
            return [Text(line) for line in self.output]

        def shows(self, item: Any) -> bool:
            return False

        def heading(self, cut: set[int]) -> Text:
            return Text("  shell p1")

    async def check(chat, app, pilot):
        console = _TaskConsole(chat, chat.tasks.current)
        console.print("the request")
        chat.tasks.current.view = Output("building")
        await until(lambda: "building" in _shown(app) and "shell p1" in _export_screen_text(app),
                    "the entry's heading and its own lines are shown")
        assert _shown(app) == "building"
        console.print("more of the request")
        chat.tasks.current.view = Output("building", "built")
        await until(lambda: "built" in _shown(app), "its new line is shown")
        assert _shown(app) == "building\nbuilt"
        await pilot.press("down")
        await pilot.pause(0.05)
        assert _shown(app).endswith("the request\nmore of the request")

    _in_chat(check)


# ---------- the events a real helper sends ----------

def _run_helpers(on_event, background: bool, nested: bool = False) -> None:
    """A lead that hands `explore` a task: it calls a tool (or an agent of its own that does), then answers."""
    done = threading.Event()
    peek = Function("peek", lambda: "42 lines")
    if nested:
        inner = AgentTool("search", "searcher", read_only=True)
        inner.agent = Agent("searcher", ScriptedLLM(tool_call("peek"), "searched"), tools={"peek": peek})
        explorer = Agent("explorer", ScriptedLLM(tool_call("search", task="deeper"), "the finding"), tools={"search": inner})
    else:
        explorer = Agent("explorer", ScriptedLLM(tool_call("peek"), "the finding"), tools={"peek": peek})
    explore = AgentTool("explore", "explorer", read_only=True, background=True)
    explore.agent = explorer

    def wait() -> str:
        assert done.wait(timeout=5)
        return "waited"

    lead = Agent("code", ScriptedLLM(tool_call("explore", task="look", background=background), tool_call("wait"), "ok"),
                 tools={"explore": explore, "wait": Function("wait", wait)})

    def follow(event: dict[str, Any]) -> None:
        on_event({**LEAD, **event})
        # The lead waits for the explorer itself, not for its helper, which ends first when nested.
        if event["event"] == "step_done" and event.get("agent") == "explorer":
            done.set()

    on_event({"event": "step", **LEAD})
    lead.on_event = follow
    lead.message("go")


def _views_of(background: bool, nested: bool = False) -> tuple[str, dict[str, str]]:
    """The whole request's transcript, and each helper's own, by its agent's name."""
    chat = _make_demo_chat(*SIZE)
    chat.console = SimpleNamespace(width=SIZE[0], height=SIZE[1], is_terminal=True, print=lambda *a, **k: None)
    task = chat.tasks.current
    activity = Activity(_TaskConsole(chat, task))
    ids: dict[str, int] = {}

    def on_event(event: dict[str, Any]) -> None:
        activity.on_event(event)
        if event["event"] == "step":
            ids[activity.running[-1].name] = activity.running[-1].id

    _run_helpers(on_event, background, nested)

    def text(items: list[Any]) -> str:
        return "\n".join(chat.render_ansi(i, SIZE[0]) for i in items)

    return text(whole(task.transcript)), {
        name: text([i.renderable for i in task.transcript if isinstance(i, AgentLine) and id in i.agents])
        for name, id in ids.items()}


def test_what_a_background_helper_does_shows_in_its_view_and_not_in_the_whole_request():
    request, views = _views_of(background=True)
    assert "explorer" in request and "in the background" in request and "answered" in request
    assert "peek" not in request and "42 lines" not in request and "the finding" not in request
    assert all(part in views["explorer"] for part in ("peek", "42 lines", "the finding", "answered"))
    assert "wait" not in views["explorer"]


def test_the_end_of_a_background_helper_names_it_so_it_isnt_taken_for_the_leads_own():
    async def check(chat, app, pilot):
        activity = _start(chat)
        for who in (_helper("explore", "h3"), _helper("review", "h4")):
            activity.on_event({"event": "step", **who, "from": ["code"], "background": True})
        activity.on_event({"event": "tool", **LEAD, "name": "late_lead", "arguments": "{}"})
        activity.on_event({"event": "step_done", **_helper("review", "h4"), "background": True})
        activity.on_event({"event": "step_done", **_helper("explore", "h3"), "background": True, "error": "it broke"})
        await pilot.pause(0.1)
        after = _shown(app).split("late_lead")[1]
        assert "⎿  review (h4) answered" in after and "⎿  explore (h3) ✕ it broke" in after

    _in_chat(check)


def test_a_helper_the_lead_waits_for_shows_in_the_whole_request_as_before():
    request, views = _views_of(background=False)
    assert "peek" in request and "42 lines" in request
    assert "peek" in views["explorer"] and "the finding" in views["explorer"]


@pytest.mark.parametrize("background", [False, True])
def test_a_helpers_own_helper_is_part_of_its_view(background):
    request, views = _views_of(background, nested=True)
    assert "42 lines" in views["searcher"] and "42 lines" in views["explorer"]
    assert "the finding" in views["explorer"] and "the finding" not in views["searcher"]
    assert ("42 lines" in request) is not background


def test_a_busy_background_helper_doesnt_push_the_request_out_of_the_transcript():
    items = [AgentLine("lead", (1,)), *(AgentLine(str(n), (1, 2), quiet=True) for n in range(5)), "note"]
    assert trim(items, 3) == {1, 2}
    assert whole(items) == ["lead", "note"]
    assert [i.renderable for i in items if isinstance(i, AgentLine) and i.quiet] == ["2", "3", "4"]


# ---------- the attached viewer ----------

class _Bus:
    """The session bus, with one viewer: what's published goes into its connection as the JSON it would get."""

    attached = 1

    def __init__(self) -> None:
        self.conn: FakeConn | None = None

    def publish(self, message: dict[str, Any]) -> None:
        if self.conn is not None:
            self.conn.inbox.put(json.loads(json.dumps(message)))


def _attached(monkeypatch, check, read_only: bool, start=_start) -> None:
    chat = _make_demo_chat(*SIZE)
    chat.console = SimpleNamespace(width=SIZE[0], height=SIZE[1], is_terminal=True, print=lambda *a, **k: None)
    bus = _Bus()
    monkeypatch.setattr(chat, "_attach_bus", lambda: bus)
    activity = start(chat)
    bus.conn = FakeConn(json.loads(json.dumps({"session_id": "s", "folder": "/work/demo", **chat.attach_snapshot()})))

    async def run():
        app = AttachApp(bus.conn, read_only=read_only)
        async with app.run_test(size=SIZE) as pilot:
            await pilot.pause(0.1)
            await check(chat, activity, app, pilot)
            assert bus.conn.inputs == [] and activity.view() is None     # the session never notices

    _run_with_timeout(run)


@pytest.mark.parametrize("read_only", [False, True])
def test_an_attached_viewer_switches_between_the_agents_and_back(monkeypatch, read_only):
    async def check(chat, activity, app, pilot):
        before = _shown(app)
        assert "lead_tool" in before and "tool_two" in before
        assert "agents (↓ switch): [code]  2: explore  3: explore" in _export_screen_text(app)
        await pilot.press("down", "down")
        await pilot.pause(0.05)
        shown = _shown(app)
        assert "tool_two" in shown and "reply two" in shown and "tool_one" not in shown and "lead_tool" not in shown
        assert "explore (h2) · ↓ back to the whole request" in _export_screen_text(app)
        # Attached in the middle of the request, and still following it
        for who, name in ((LEAD, "late_lead"), (FIRST, "late_one"), (SECOND, "late_two")):
            _call(activity, who, name, f"{name} result")
        activity.on_event({"event": "turn", **SECOND, "turn": 3, "max": 9})
        chat.publish_agents()
        # What the agents do is published last
        await until(lambda: "turn 3/9" in _export_screen_text(app), "the viewer has all that was published")
        shown = _shown(app)
        assert "late_two" in shown and "late_one" not in shown and "late_lead" not in shown
        assert "turn 3/9" in _export_screen_text(app)
        await pilot.press("down")
        await pilot.pause(0.05)
        shown = _shown(app)
        assert shown.startswith(before)
        assert all(shown.count(f"{name} result") == 1 for name in ("late_lead", "late_one", "late_two"))

    _attached(monkeypatch, check, read_only)


@pytest.mark.parametrize("read_only", [False, True])
def test_an_attached_viewer_keeps_a_finished_agents_view_until_it_moves(monkeypatch, read_only):
    async def check(chat, activity, app, pilot):
        await pilot.press("down")
        for who in (FIRST, SECOND):
            activity.on_event({"event": "step_done", **who, "answer": f"answer of {who['helper']}"})
        chat.publish_agents()
        await until(lambda: "· finished ·" in _export_screen_text(app), "the view says that its agent finished")
        assert "tool_one" in _shown(app) and "answer of h1" in _shown(app)
        assert "explore (h1) · finished · ↓ back to the whole request" in _export_screen_text(app)
        await pilot.press("down")
        await pilot.pause(0.05)
        assert "lead_tool" in _shown(app) and "answer of h1" not in _shown(app)
        assert "agents (" not in _export_screen_text(app)

    _attached(monkeypatch, check, read_only)


def test_a_viewer_sees_a_background_helpers_view_from_before_it_attached_and_whats_missing(monkeypatch):
    behind = _helper("worker", "h7")

    def start(chat) -> Activity:
        activity = _start(chat)
        activity.on_event({"event": "step", **behind, "from": ["code"], "background": True})
        for n in range(150):       # two lines each: more than a snapshot holds
            _call(activity, behind, f"quiet_{n}", "ok", in_background=True)
        return activity

    async def check(chat, activity, app, pilot):
        assert "quiet_" not in _shown(app) and "worker" in _shown(app)
        await pilot.press("down")
        assert "earlier lines are missing" not in _export_screen_text(app)
        await pilot.press("down", "down")
        _call(activity, behind, "quiet_last", "ok", in_background=True)
        await until(lambda: "quiet_last" in _shown(app), "the viewer has the helper's last call")
        shown = _shown(app)
        assert "quiet_149" in shown and "quiet_last" in shown and "quiet_0(" not in shown and "lead_tool" not in shown
        assert "worker (h7) · ↓ back to the whole request · earlier lines are missing" in _export_screen_text(app)
        await pilot.press("down")
        await pilot.pause(0.05)
        assert "quiet_" not in _shown(app) and "lead_tool" in _shown(app)

    _attached(monkeypatch, check, read_only=True, start=start)


def test_down_does_nothing_in_a_viewer_with_nobody_beside_the_lead(monkeypatch):
    def start(chat) -> Activity:
        task = chat.tasks.current
        task.activity = activity = Activity(_TaskConsole(chat, task))
        activity.on_event({"event": "step", **LEAD})
        return activity

    async def check(chat, activity, app, pilot):
        before = _shown(app)
        await pilot.press("down")
        await pilot.pause(0.05)
        assert _shown(app) == before and app.views == {}
        assert not app.query_one("#agents").display and not app.query_one("#view-line").display

    _attached(monkeypatch, check, read_only=False, start=start)
