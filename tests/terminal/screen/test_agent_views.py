# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Choosing an agent in the agents bar shows its own transcript, in the chat and in the attached viewer."""
from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any

import pytest
from rich.text import Text

from modulus.core.resources.agent import Agent, AgentTool
from modulus.core.resources.tool import Function
from modulus.terminal.screen.activity import Activity
from modulus.terminal.screen.textual_app import ModulusTerminalApp
from modulus.terminal.screen.views import AgentLine, trim, whole
from modulus.terminal.tasks.task import _TaskConsole
from tests.support.fakes import ScriptedLLM, tool_call
from tests.support.helper_views import FIRST, LEAD, SECOND, SIZE, attached, call, helper, start_helpers, transcript_text
from tests.support.tui import make_demo_chat, run_with_timeout, screen_text, until


def _end(chat) -> None:
    chat.tasks.current.activity = None
    chat.tasks.current.status = "done"


def _in_chat(check, chat=None) -> None:
    async def run():
        used = chat or make_demo_chat(*SIZE)
        app = ModulusTerminalApp(used)
        async with app.run_test(size=SIZE) as pilot:
            await pilot.pause(0.05)
            await check(used, app, pilot)

    run_with_timeout(run)


def test_the_whole_request_comes_back_in_order_and_once_with_what_arrived_meanwhile():
    async def check(chat, app, pilot):
        activity = start_helpers(chat)
        await pilot.pause(0.1)
        before = transcript_text(app)
        await pilot.press("down")
        # From the request's own thread, as in a real one: some of it is still on its way when the view changes
        worker = threading.Thread(target=lambda: [
            call(activity, who, name, f"{name} result")
            for who, name in ((LEAD, "late_lead"), (FIRST, "late_one"), (SECOND, "late_two"))])
        worker.start()
        worker.join(timeout=5)
        await until(lambda: "late_one" in transcript_text(app), "what the chosen helper does shows as it comes")
        await pilot.pause(0.1)
        assert "late_lead" not in transcript_text(app) and "late_two" not in transcript_text(app)
        await pilot.press("down", "down")
        await pilot.pause(0.1)
        shown = transcript_text(app)
        assert shown.startswith(before)
        added = shown.removeprefix(before)
        order = [added.index(f"{name}(") for name in ("late_lead", "late_one", "late_two")]
        assert order == sorted(order)
        assert all(shown.count(f"{name} result") == 1 for name in ("late_lead", "late_one", "late_two"))
        assert "back to the whole request" not in screen_text(app)

    _in_chat(check)


def test_a_chosen_helper_shows_only_what_it_did_and_stays_marked_as_finished_until_the_person_moves():
    async def check(chat, app, pilot):
        activity = start_helpers(chat)
        await pilot.press("down", "down")
        await pilot.pause(0.05)
        shown = transcript_text(app)
        assert all(part in shown for part in ("tool_two", "result two", "reply two"))
        # Nor what the other helper of the same tool did
        assert not any(part in shown for part in ("lead_tool", "lead result", "tool_one", "result one", "reply one"))
        screen = screen_text(app)
        assert "explore (h2) · ↓ back to the whole request" in screen and "[3: explore]" in screen
        activity.on_event({"event": "step_done", **FIRST})
        activity.on_event({"event": "step_done", **SECOND, "answer": "the final answer"})
        await until(lambda: "[explore · finished]" in screen_text(app), "the bar marks the helper as finished")
        screen = screen_text(app)
        assert "tool_two" in transcript_text(app) and "the final answer" in transcript_text(app)
        assert "explore (h2) · finished · ↓ back to the whole request" in screen
        assert "[explore · finished]" in screen
        await pilot.press("down")
        await pilot.pause(0.05)
        assert "lead_tool" in transcript_text(app) and "tool_two" in transcript_text(app)
        # The whole request says that it answered, as before, not what
        assert "the final answer" not in transcript_text(app)
        assert "agents (" not in screen_text(app)

    _in_chat(check)


def test_the_view_outlasts_the_request_and_down_shows_its_answer():
    async def check(chat, app, pilot):
        start_helpers(chat)
        await pilot.press("down")
        await pilot.pause(0.05)
        _end(chat)
        _TaskConsole(chat, chat.tasks.current).print("the lead's answer")
        await pilot.pause(0.2)
        assert "tool_one" in transcript_text(app) and "the lead's answer" not in transcript_text(app)
        await pilot.press("down")
        await pilot.pause(0.05)
        assert "lead_tool" in transcript_text(app) and transcript_text(app).count("the lead's answer") == 1

    _in_chat(check)


def test_sending_a_message_goes_back_to_the_whole_request():
    async def check(chat, app, pilot):
        chat.handle = lambda text, task=None: True
        start_helpers(chat)
        await pilot.press("down")
        await pilot.pause(0.05)
        _end(chat)
        await pilot.press(*"next", "enter")
        await pilot.pause(0.1)
        assert "lead_tool" in transcript_text(app) and transcript_text(app).count("> next") == 1

    _in_chat(check)


def test_with_several_tasks_down_still_leaves_a_helpers_view():
    async def check(chat, app, pilot):
        activity = start_helpers(chat)
        await pilot.press("down", "down")
        chat.tasks.new("another task")
        await pilot.press("down")
        await pilot.pause(0.05)
        assert activity.view() is None and "lead_tool" in transcript_text(app)
        assert chat._selected_task is None

    _in_chat(check)


def test_each_task_keeps_the_view_it_was_left_in():
    async def check(chat, app, pilot):
        start_helpers(chat)
        await pilot.press("down")
        other = chat.tasks.new("another task")
        _TaskConsole(chat, other).print("other task's line")
        await pilot.press("alt+right")
        await pilot.pause(0.05)
        assert transcript_text(app) == "other task's line" and "explore (h1)" not in screen_text(app)
        await pilot.press("alt+left")
        await pilot.pause(0.05)
        assert "tool_one" in transcript_text(app) and "lead_tool" not in transcript_text(app)

    _in_chat(check)


def test_with_nobody_beside_the_lead_down_leaves_the_transcript_alone():
    async def check(chat, app, pilot):
        task = chat.tasks.current
        task.status = "running"
        task.activity = activity = Activity(_TaskConsole(chat, task))
        activity.on_event({"event": "step", **LEAD})
        call(activity, LEAD, "lead_tool", "lead result")
        await pilot.pause(0.05)
        before, drawn = transcript_text(app), app._transcript_gen
        await pilot.press("down")
        await pilot.pause(0.05)
        assert transcript_text(app) == before and app._transcript_gen == drawn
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
        await until(lambda: "building" in transcript_text(app) and "shell p1" in screen_text(app),
                    "the entry's heading and its own lines are shown")
        assert transcript_text(app) == "building"
        console.print("more of the request")
        chat.tasks.current.view = Output("building", "built")
        await until(lambda: "built" in transcript_text(app), "its new line is shown")
        assert transcript_text(app) == "building\nbuilt"
        await pilot.press("down")
        await pilot.pause(0.05)
        assert transcript_text(app).endswith("the request\nmore of the request")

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
    chat = make_demo_chat(*SIZE)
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


def test_what_a_helper_does_shows_in_its_view_and_in_the_whole_request_unless_its_in_the_background():
    request, views = _views_of(background=True)
    assert "explorer" in request and "in the background" in request and "answered" in request
    assert "peek" not in request and "42 lines" not in request and "the finding" not in request
    assert all(part in views["explorer"] for part in ("peek", "42 lines", "the finding", "answered"))
    assert "wait" not in views["explorer"]

    request, views = _views_of(background=False)
    assert "peek" in request and "42 lines" in request
    assert "peek" in views["explorer"] and "the finding" in views["explorer"]


def test_the_end_of_a_background_helper_names_it_so_it_isnt_taken_for_the_leads_own():
    async def check(chat, app, pilot):
        activity = start_helpers(chat)
        for who in (helper("explore", "h3"), helper("review", "h4")):
            activity.on_event({"event": "step", **who, "from": ["code"], "background": True})
        activity.on_event({"event": "tool", **LEAD, "name": "late_lead", "arguments": "{}"})
        activity.on_event({"event": "step_done", **helper("review", "h4"), "background": True})
        activity.on_event({"event": "step_done", **helper("explore", "h3"), "background": True, "error": "it broke"})
        await pilot.pause(0.1)
        after = transcript_text(app).split("late_lead")[1]
        assert "⎿  review (h4) answered" in after and "⎿  explore (h3) ✕ it broke" in after

    _in_chat(check)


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


@pytest.mark.parametrize("read_only", [False, True])
def test_an_attached_viewer_switches_between_the_agents_and_keeps_the_view_of_one_that_finished(monkeypatch, read_only):
    async def check(chat, activity, app, pilot):
        before = transcript_text(app)
        assert "lead_tool" in before and "tool_two" in before
        assert "agents (↓ switch): [code]  2: explore  3: explore" in screen_text(app)
        await pilot.press("down", "down")
        await pilot.pause(0.05)
        shown = transcript_text(app)
        assert "tool_two" in shown and "reply two" in shown and "tool_one" not in shown and "lead_tool" not in shown
        assert "explore (h2) · ↓ back to the whole request" in screen_text(app)
        # Attached in the middle of the request, and still following it
        for who, name in ((LEAD, "late_lead"), (FIRST, "late_one"), (SECOND, "late_two")):
            call(activity, who, name, f"{name} result")
        activity.on_event({"event": "turn", **SECOND, "turn": 3, "max": 9})
        chat.publish_agents()
        # What the agents do is published last
        await until(lambda: "turn 3/9" in screen_text(app), "the viewer has all that was published")
        shown = transcript_text(app)
        assert "late_two" in shown and "late_one" not in shown and "late_lead" not in shown
        assert "turn 3/9" in screen_text(app)
        await pilot.press("down")
        await pilot.pause(0.05)
        shown = transcript_text(app)
        assert shown.startswith(before)
        assert all(shown.count(f"{name} result") == 1 for name in ("late_lead", "late_one", "late_two"))

        await pilot.press("down")
        for who in (FIRST, SECOND):
            activity.on_event({"event": "step_done", **who, "answer": f"answer of {who['helper']}"})
        chat.publish_agents()
        await until(lambda: "· finished ·" in screen_text(app), "the view says that its agent finished")
        assert "tool_one" in transcript_text(app) and "answer of h1" in transcript_text(app)
        assert "explore (h1) · finished · ↓ back to the whole request" in screen_text(app)
        await pilot.press("down")
        await pilot.pause(0.05)
        assert "lead_tool" in transcript_text(app) and "answer of h1" not in transcript_text(app)
        assert "agents (" not in screen_text(app)

    attached(monkeypatch, check, read_only)


def test_a_viewer_sees_a_background_helpers_view_from_before_it_attached_and_whats_missing(monkeypatch):
    behind = helper("worker", "h7")

    def start(chat) -> Activity:
        activity = start_helpers(chat)
        activity.on_event({"event": "step", **behind, "from": ["code"], "background": True})
        for n in range(150):       # two lines each: more than a snapshot holds
            call(activity, behind, f"quiet_{n}", "ok", in_background=True)
        return activity

    async def check(chat, activity, app, pilot):
        assert "quiet_" not in transcript_text(app) and "worker" in transcript_text(app)
        await pilot.press("down")
        assert "earlier lines are missing" not in screen_text(app)
        await pilot.press("down", "down")
        call(activity, behind, "quiet_last", "ok", in_background=True)
        await until(lambda: "quiet_last" in transcript_text(app), "the viewer has the helper's last call")
        shown = transcript_text(app)
        assert "quiet_149" in shown and "quiet_last" in shown and "quiet_0(" not in shown and "lead_tool" not in shown
        assert "worker (h7) · ↓ back to the whole request · earlier lines are missing" in screen_text(app)
        await pilot.press("down")
        await pilot.pause(0.05)
        assert "quiet_" not in transcript_text(app) and "lead_tool" in transcript_text(app)

    attached(monkeypatch, check, read_only=True, start=start)


def test_down_does_nothing_in_a_viewer_with_nobody_beside_the_lead(monkeypatch):
    def start(chat) -> Activity:
        task = chat.tasks.current
        task.activity = activity = Activity(_TaskConsole(chat, task))
        activity.on_event({"event": "step", **LEAD})
        return activity

    async def check(chat, activity, app, pilot):
        before = transcript_text(app)
        await pilot.press("down")
        await pilot.pause(0.05)
        assert transcript_text(app) == before and app.views == {}
        assert not app.query_one("#agents").display and not app.query_one("#view-line").display

    attached(monkeypatch, check, read_only=False, start=start)
