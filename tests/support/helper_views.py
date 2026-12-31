# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The view of an agent's helpers in an attached terminal."""
import json
from types import SimpleNamespace
from typing import Any

from modulus.terminal.screen.activity import Activity
from modulus.terminal.screen.attach_app import AttachApp
from modulus.terminal.tasks.task import _TaskConsole
from tests.support.tui import FakeConn, make_demo_chat, run_with_timeout


def helper(name: str, id: str, **more: Any) -> dict[str, Any]:
    return {"flow": "coding", "step": name, "agent": name, "type": "agent", "depth": 1, "helper": id, **more}


SIZE = (110, 40)
LEAD = {"flow": "coding", "step": "lead", "agent": "code", "type": "agent", "depth": 0}
FIRST, SECOND = helper("explore", "h1"), helper("explore", "h2")


class FakeBus:
    """The session bus, with one viewer: what's published goes into its connection as the JSON it would get."""

    attached = 1

    def __init__(self) -> None:
        self.conn: FakeConn | None = None

    def publish(self, message: dict[str, Any]) -> None:
        if self.conn is not None:
            self.conn.inbox.put(json.loads(json.dumps(message)))


def call(activity: Activity, who: dict[str, Any], name: str, result: str, **more: Any) -> None:
    activity.on_event({"event": "tool", **who, "name": name, "arguments": "{}", **more})
    activity.on_event({"event": "tool_done", **who, "name": name, "result": result, **more})


def start_helpers(chat) -> Activity:
    """The focused task's request, as run_request sets it up, with the lead and two helpers of one tool working."""
    task = chat.tasks.current
    task.status = "running"
    task.activity = activity = Activity(_TaskConsole(chat, task))
    activity.on_event({"event": "step", **LEAD})
    call(activity, LEAD, "lead_tool", "lead result")
    for who, n in ((FIRST, "one"), (SECOND, "two")):
        activity.on_event({"event": "step", **who, "from": ["code"]})
        call(activity, who, f"tool_{n}", f"result {n}")
        activity.on_event({"event": "turn_done", **who, "text": f"reply {n}"})
    return activity


def attached(monkeypatch, check, read_only: bool, start=start_helpers) -> None:
    chat = make_demo_chat(*SIZE)
    chat.console = SimpleNamespace(width=SIZE[0], height=SIZE[1], is_terminal=True, print=lambda *a, **k: None)
    bus = FakeBus()
    monkeypatch.setattr(chat, "_attach_bus", lambda: bus)
    activity = start(chat)
    bus.conn = FakeConn(json.loads(json.dumps({"session_id": "s", "folder": "/work/demo", **chat.attach_snapshot()})))

    async def run():
        app = AttachApp(bus.conn, read_only=read_only)
        async with app.run_test(size=SIZE) as pilot:
            await pilot.pause(0.1)
            await check(chat, activity, app, pilot)
            assert bus.conn.inputs == [] and activity.view() is None     # the session never notices

    run_with_timeout(run)


def transcript_text(app) -> str:
    return "\n".join(line.text.rstrip() for line in app.query_one("#transcript").lines)
