# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Unit tests for Task and TaskManager in modulus.core.resources.runtime.terminal.task."""

import threading
from types import SimpleNamespace

from modulus.core.resources.runtime.terminal.task import Task, TaskManager


def test_task_manager_ids_and_session_ids():
    mgr = TaskManager("sess123")
    t1 = mgr.new()
    t2 = mgr.new("investigate bug")
    t3 = mgr.new("write   a   very " + "long " * 20 + "prompt")

    assert (t1.id, t2.id, t3.id) == (1, 2, 3)
    assert t1.session_id == "sess123"
    assert t2.session_id == "sess123-p2"
    assert t3.session_id == "sess123-p3"
    assert t1.title == ""
    assert t2.title == "investigate bug"
    assert len(t3.title) <= 60 and t3.title.endswith("...")
    assert mgr.focused == 1
    assert mgr.current is t1


def test_task_manager_focus_next_previous_wrap():
    mgr = TaskManager("abc")
    t1 = mgr.new("one")
    t2 = mgr.new("two")
    t3 = mgr.new("three")

    assert mgr.focus(2) is t2
    assert mgr.focused == 2
    assert mgr.focus(999) is None
    assert mgr.focused == 2

    # Forward wrap: 2 -> 3 -> 1
    assert mgr.next() is t3
    assert mgr.next() is t1
    assert mgr.next() is t2

    # Backward wrap: 2 -> 1 -> 3
    assert mgr.previous() is t1
    assert mgr.previous() is t3
    assert mgr.previous() is t2


def test_task_manager_stop_rules():
    mgr = TaskManager("abc")
    t1 = mgr.new("idle task")
    t2 = mgr.new("running task")
    t3 = mgr.new("waiting task")

    # Idle or missing task cannot be stopped
    assert mgr.stop(t1.id) is False
    assert mgr.stop(999) is False

    # Running task: sets cancel event, activity.stopping, and status
    cancel = threading.Event()
    activity = SimpleNamespace(stopping=False)
    t2.status = "running"
    t2.event = SimpleNamespace(cancel=cancel)
    t2.activity = activity

    assert mgr.stop(t2.id) is True
    assert cancel.is_set()
    assert activity.stopping is True
    assert t2.status == "stopped"

    # Waiting task can also be stopped
    t3.status = "waiting"
    assert mgr.stop(t3.id) is True
    assert t3.status == "stopped"


def test_task_manager_dismiss_rules():
    mgr = TaskManager("abc")
    t1 = mgr.new("one")

    # Cannot dismiss the last remaining task
    assert mgr.dismiss(t1.id) is False
    assert list(mgr.tasks) == [1]

    t2 = mgr.new("two")
    t3 = mgr.new("three")

    # Cannot dismiss running or waiting tasks
    t2.status = "running"
    assert mgr.dismiss(t2.id) is False
    t2.status = "waiting"
    assert mgr.dismiss(t2.id) is False

    # Dismissing a done focused task moves focus to a remaining task
    t2.status = "done"
    mgr.focus(t2.id)
    assert mgr.dismiss(t2.id) is True
    assert t2.id not in mgr.tasks
    assert mgr.focused == t1.id

    # Next/previous still wrap cleanly over the remaining [1, 3]
    assert mgr.next() is t3
    assert mgr.next() is t1

    # Dismissing missing id returns False
    assert mgr.dismiss(999) is False


def test_task_manager_snapshot_fields():
    mgr = TaskManager("abc")
    t1 = mgr.new("first")
    t2 = mgr.new("second")
    t2.status = "waiting"
    t2.elapsed = 12.5
    t2.doing = "waiting for approval"
    t2.spent["input"] = 100
    t2.spent["output"] = 50
    t2.spent["cost"] = 0.0123
    t2.questions.append({"question": "Allow?", "done": threading.Event()})
    t2.questions.append({"question": "Confirm?", "done": threading.Event()})
    mgr.focus(t2.id)

    snap = mgr.snapshot()
    assert [row["id"] for row in snap] == [1, 2]

    expected_keys = {
        "id",
        "title",
        "prompt",
        "session_id",
        "status",
        "focused",
        "elapsed",
        "doing",
        "live_text",
        "events",
        "history",
        "result",
        "error",
        "input_tokens",
        "output_tokens",
        "cost",
        "activity",
        "questions_waiting",
    }
    for row in snap:
        assert expected_keys.issubset(row.keys())

    assert snap[0]["focused"] is False
    assert snap[0]["questions_waiting"] == 0
    assert snap[1]["focused"] is True
    assert snap[1]["status"] == "waiting"
    assert snap[1]["elapsed"] == 12.5
    assert snap[1]["doing"] == "waiting for approval"
    assert snap[1]["input_tokens"] == 100
    assert snap[1]["output_tokens"] == 50
    assert snap[1]["cost"] == 0.0123
    assert snap[1]["questions_waiting"] == 2
    assert isinstance(t1, Task)
