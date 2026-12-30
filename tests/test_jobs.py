# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tests for a job's status apart from its requests', at three levels: a director (BOSS), a manager that reports to it and
hands the work on (MANAGER), and the manager's worker (WORKER).
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import threading
import time
from collections import Counter

import pytest

from modulus.core import merge_queue, reports
from modulus.core.resources.human import ask_user
from modulus.core.resources.runtime.terminal import addressing, jobs, reporting
from modulus.core.session_bus import AttachConnection, list_live_sessions, live_dir
from tests.test_outcomes import Gate, boss_chat, send, soon, worker_chat
from tests.test_reports_to import BOSS, WORKER, entry_of, running
from tests.test_reports_to import live as live
from tests.test_session_bus import short_home as short_home

MANAGER = "mmmm77778888"
# How often each session has looked at its jobs
LOOKS = Counter()


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(reporting, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(reporting, "SETTLE_SECONDS", 0.2)
    monkeypatch.setattr(jobs, "LOOK_SECONDS", 0.1)
    look = jobs.Jobs.look

    def counted(self):
        before = self._looked
        look(self)
        LOOKS[self.session] += self._looked != before
    monkeypatch.setattr(jobs.Jobs, "look", counted)


def read(text):
    """
    A manager reads `text` before it answers. A worker's report comes before its entry says that it's idle, and a model
    takes far longer to answer than that does. One that answers at once has to wait for it.
    """
    told, until = set(re.findall(r"Report from session (\w+), task", text)), time.monotonic() + 10
    while time.monotonic() < until and any(
            e["session_id"] in told and e["tasks"][0].get("state") == "running" for e in list_live_sessions()):
        time.sleep(0.02)


def manager_chat(turns, parts=(), left=lambda: ""):
    """A manager that hands `parts` to its worker, one per request it gets, and says what it was told."""
    parts = list(parts)

    def answer(text, _event, _on_event):
        read(text)
        turns.append(text)
        if parts:
            send(parts.pop(0))
            return "handed out"
        return "all checked"
    chat = worker_chat(answer, reports_to=BOSS, session=MANAGER)
    chat._hook = lambda name: (lambda _session: left()) if name == "job_left" else None
    return chat


def worker(answer):
    return worker_chat(answer, reports_to=MANAGER)


def gates(*names):
    """A worker's answer that waits for the gate of each request."""
    found = {name: Gate() for name in names}
    return found, lambda text, event, on_event: found[text](text, event, on_event)


def job_of(session):
    return entry_of(session)["tasks"][0].get("job")


async def settled(got, count):
    """`got` has `count` messages, and the manager has nothing to add in several more looks at its jobs."""
    enough = LOOKS[MANAGER] + 5
    assert await soon(lambda: LOOKS[MANAGER] >= enough and not reports.pending(BOSS))
    assert len(got) == count, got


def test_a_job_is_open_while_a_worker_is_at_it_and_done_once(live):
    parts, answer = gates("part 1", "part 2")
    turns, (boss, got) = [], boss_chat()
    manager = manager_chat(turns, ["part 1", "part 2"])

    async def _run():
        async with running(boss), running(manager), running(worker(answer)):
            send("the job", MANAGER)
            assert await soon(lambda: got)
            assert await soon(lambda: job_of(MANAGER))
            assert job_of(MANAGER) == {"state": "open", "running": 1, "merging": 0, "blocked": 0, "waits_for": []}
            assert entry_of(WORKER)["tasks"][0]["state"] == "running"
            connection = AttachConnection(MANAGER, interactive=False)
            connection.close()
            assert connection.snapshot["tasks"][0]["job"] == job_of(MANAGER)
            # The manager hands out the next part when it hears of the first: nothing the director would act on
            parts["part 1"].go.set()
            assert await soon(parts["part 2"].started.is_set)
            await settled(got, 1)
            parts["part 2"].go.set()
            assert await soon(lambda: len(got) == 2)
            await settled(got, 2)
            assert job_of(MANAGER) is None and reports.job_note(MANAGER, 1) is None
    asyncio.run(_run())
    first, last = got
    assert 'request finished (done), but its job is still open: "the job"' in first and "1 worker running" in first
    assert "Idle" not in first and "Job done" not in first
    assert "Job done: no worker is at work on it" in last and last.endswith("Result:\nall checked")
    assert len(turns) == 3


def test_the_fields_of_an_outcome_say_what_its_text_says(live):
    """Read from the mailbox of a director that isn't running."""
    merged = {"merged": True, "commit": "abcdef1234567890", "branch": "main"}

    def answer(text, _event, on_event):
        on_event({"event": "merge", "step": "merge", **merged})
        return f"did {text}"
    gate = Gate()

    async def _run():
        async with running(manager_chat([], ["part 1"])), running(worker(gate)):
            send("the job", MANAGER)
            assert await soon(lambda: reports.pending(BOSS))
            [told] = reports.pending(BOSS)
            assert told.data.pop("result")["answer"] == "handed out"
            assert told.data == {"task": 1, "status": "done", "job": {
                "state": "open", "running": 1, "merging": 0, "blocked": 0, "waits_for": []}}
            reports.close(BOSS, told.id)
            gate.go.set()
            assert await soon(lambda: reports.pending(BOSS))
            [told] = reports.pending(BOSS)
            assert told.data["job"]["state"] == "done" and told.data["status"] == "done"
            reports.close(BOSS, told.id)
        # A session without workers has no job, and its merge is there as fields
        async with running(worker_chat(answer)):
            send("add g")
            assert await soon(lambda: reports.pending(BOSS))
            [told] = reports.pending(BOSS)
            assert told.data.pop("result")["answer"] == "did add g"
            assert told.data == {"task": 1, "status": "done", "merge": merged}
    asyncio.run(_run())


def test_a_question_at_the_end_of_an_automatic_turn_goes_up_once_while_the_job_is_open(live):
    """Three parts are out. The manager asks something after the first, and only notes the second."""
    second, third = "wwww33335555", "wwww33336666"
    gates, (boss, got), turns = {who: Gate() for who in (WORKER, second, third)}, boss_chat(), []
    says = ["handed out", "Part 1 changed the API.\nKeep the old name?\n- yes\n- no", "noted", "all checked"]

    def answer(text, _event, _on_event):
        read(text)
        turns.append(text)
        if len(turns) == 1:
            for who in gates:
                send("a part", who)
        return says[len(turns) - 1]
    manager = worker_chat(answer, reports_to=BOSS, session=MANAGER)
    workers = [worker_chat(gate, reports_to=MANAGER, session=who) for who, gate in gates.items()]

    async def _run():
        async with running(boss), running(manager), running(workers[0]), running(workers[1]), running(workers[2]):
            send("the job", MANAGER)
            assert await soon(lambda: got)
            gates[WORKER].go.set()
            assert await soon(lambda: len(got) == 2)
            gates[second].go.set()
            assert await soon(lambda: len(turns) == 3)
            await settled(got, 2)
            gates[third].go.set()
            assert await soon(lambda: len(got) == 3)
            await settled(got, 3)
    asyncio.run(_run())
    assert "request finished (done) with a question, but its job is still open" in got[1]
    assert "2 workers running" in got[1] and "Keep the old name?" in got[1]
    assert "Job done" in got[2] and "Keep the old name?" not in got[2]


def test_a_job_that_was_told_as_done_is_not_told_again_while_its_request_is_still_ending(live, monkeypatch):
    """The reports a request read are closed only after its outcome is told. A slow machine looks at the job in between."""
    gate, turns, (boss, got) = Gate(), [], boss_chat()
    manager, ended = manager_chat(turns, ["part 1"]), reporting.Reporting.turn_ended

    def late(self, task, *args, **kwargs):
        if self.session == MANAGER and self._reading.get(task.id):
            looks = LOOKS[MANAGER] + 3
            while LOOKS[MANAGER] < looks and not self._stopped.wait(0.02):
                pass
        ended(self, task, *args, **kwargs)
    monkeypatch.setattr(reporting.Reporting, "turn_ended", late)

    async def _run():
        async with running(boss), running(manager), running(worker(gate)):
            send("the job", MANAGER)
            assert await soon(lambda: got)
            gate.go.set()
            assert await soon(lambda: len(got) == 2)
            await settled(got, 2)
            assert job_of(MANAGER) is None and reports.job_note(MANAGER, 1) is None
    asyncio.run(_run())
    # Two reports can come in one message
    assert "".join(got).count("Job done") == 1 and "all checked" in got[1]


def test_a_look_that_began_before_a_job_was_told_as_done_doesnt_open_it_again(live, monkeypatch):
    """The look has read which reports are handled (none yet), and gets no further until the job is told and over."""
    gate, turns, (boss, got) = Gate(), [], boss_chat()
    taken, held, over, on_look = threading.Event(), threading.Event(), threading.Event(), threading.local()
    pending, look, take = reports.pending, jobs.Jobs.look, reporting.Reporting.take
    at_end, was_told = reporting.Reporting.job_at_end, jobs.Jobs.was_told

    def looking(self):
        on_look.at = self.session == MANAGER
        try:
            look(self)
        finally:
            on_look.at = False

    def slow(session, *args, **kwargs):
        found = pending(session, *args, **kwargs)
        if getattr(on_look, "at", False) and taken.is_set() and not held.is_set():
            held.set()
            over.wait(10)
        return found

    def taking(self, task):
        text = take(self, task)
        if self.session == MANAGER and text:
            taken.set()
        return text

    def ending(self, task, handled):
        if self.session == MANAGER and self._reading.get(task.id):
            assert held.wait(10)
        return at_end(self, task, handled)

    def told(self, task, job):
        was_told(self, task, job)
        if self.session == MANAGER and job.state == "done":
            over.set()
    monkeypatch.setattr(jobs.Jobs, "look", looking)
    monkeypatch.setattr(reports, "pending", slow)
    monkeypatch.setattr(reporting.Reporting, "take", taking)
    monkeypatch.setattr(reporting.Reporting, "job_at_end", ending)
    monkeypatch.setattr(jobs.Jobs, "was_told", told)

    async def _run():
        async with running(boss), running(manager_chat(turns, ["part 1"])), running(worker(gate)):
            send("the job", MANAGER)
            assert await soon(lambda: got)
            gate.go.set()
            assert await soon(over.is_set)
            await settled(got, 2)
            assert job_of(MANAGER) is None and reports.job_note(MANAGER, 1) is None
    asyncio.run(_run())
    # Two reports can come in one message
    assert held.is_set() and "".join(got).count("Job done") == 1


def test_a_look_that_began_before_a_job_was_left_behind_doesnt_open_it_again(live, monkeypatch):
    """The look has read a report that waits. Before it gets further, that one is handled and /new leaves the job."""
    left = ["2 items of its plan not done"]
    chat = manager_chat([], left=lambda: "".join(left))
    task, look = chat.tasks.tasks[1], jobs.Jobs(chat, MANAGER, BOSS)
    waiting = [reports.Report("outcome-1", "outcome", MANAGER, WORKER, "did part 1")]
    reports.note_job(MANAGER, 1, {"since": 1.0, "told": "", "up": BOSS})

    def pending(session, *_args, **_kwargs):
        found = list(waiting) if session == MANAGER else []
        if found:
            waiting.clear()
            assert look.left_behind(task, "") == left.pop()
        return found
    monkeypatch.setattr(reports, "pending", pending)
    assert look.of(task) is None and reports.job_note(MANAGER, 1) is None
    assert not waiting and not left


def test_reports_of_a_request_that_fails_after_its_outcome_hold_the_job_open(live):
    """They're given again later, so the job has news waiting once the task isn't busy any more."""
    chat = manager_chat([])
    task, look = chat.tasks.tasks[1], jobs.Jobs(chat, MANAGER, BOSS)
    reports.post(reports.Report("outcome-1", "outcome", MANAGER, WORKER, "did part 1"))
    task.status = "running"
    assert look.of(task, {"outcome-1"}) is None and look.of(task) is None
    task.status = "idle"
    job = look.of(task)
    assert job is not None and job.state == "open"


def test_a_job_is_done_once_when_its_manager_restarts_in_between(live):
    gate, turns, (boss, got) = Gate(), [], boss_chat()
    first = manager_chat(turns, ["part 1"])

    async def _run():
        async with running(boss), running(worker(gate)):
            async with running(first):
                send("the job", MANAGER)
                assert await soon(lambda: got)
                first.restart_argv = ["modulus", "--resume", MANAGER]
            # Not live for a moment, and not gone: whoever looks at the director's job still counts it
            assert reports.restarting(BOSS) == {MANAGER}
            gate.go.set()
            assert await soon(lambda: reports.pending(MANAGER))
            async with running(manager_chat(turns)):
                assert await soon(lambda: len(got) == 2)
                await settled(got, 2)
                assert reports.restarting(BOSS) == set()
            async with running(manager_chat(turns)):
                await settled(got, 2)
    asyncio.run(_run())
    assert "Job done" in got[1] and "all checked" in got[1] and len(turns) == 2


def test_a_manager_that_closes_with_its_job_open_says_so(live):
    gate, (boss, got) = Gate(), boss_chat()

    async def _run():
        async with running(boss), running(worker(gate)):
            async with running(manager_chat([], ["part 1"])):
                send("the job", MANAGER)
                assert await soon(lambda: got)
            assert await soon(lambda: len(got) == 2)
            gate.go.set()
            # Back, its worker's report opens the job again
            async with running(manager_chat([])):
                assert await soon(lambda: len(got) == 3)
                await settled(got, 3)
    asyncio.run(_run())
    assert "while its job was open" in got[1] and "1 worker running" in got[1] and "Job done" in got[2]


def full_disk(monkeypatch, name):
    """`reports.<name>` fails for the manager's own while the list returned isn't empty."""
    do, full = getattr(reports, name), []

    def write(what, *args, **more):
        if full and MANAGER in (what, getattr(what, "worker", None)):
            raise OSError("No space left on device")
        return do(what, *args, **more)
    monkeypatch.setattr(reports, name, write)
    return full


def noted():
    """What the manager's first task said that its job's note on disk still has."""
    return (reports.job_note(MANAGER, 1) or {}).get("notes")


def test_a_manager_that_closes_on_a_full_disk_tells_of_its_job_when_it_is_back(live, monkeypatch):
    gate, (boss, got), full = Gate(), boss_chat(), full_disk(monkeypatch, "post")
    manager = manager_chat([], ["part 1"])

    async def _run():
        async with running(boss), running(worker(gate)):
            async with running(manager):
                send("the job", MANAGER)
                assert await soon(lambda: got)
                assert manager._keep_note(manager.tasks.tasks[1], "said meanwhile")
                full.append(True)
            assert len(got) == 1 and noted()
            full.clear()
            gate.go.set()
            async with running(manager_chat([])):
                assert await soon(lambda: "Job done" in got[-1])
                assert reports.job_note(MANAGER, 1) is None
    asyncio.run(_run())
    assert "".join(got).count("said meanwhile") == 1
    assert "couldn't be told how the job of task #1 stands" in "".join(manager._untold_at_close)


def test_a_job_left_at_another_address_on_a_full_disk_is_told_once_there_is_room(live, monkeypatch):
    gate, (boss, got), full = Gate(), boss_chat(), full_disk(monkeypatch, "post")

    async def _run():
        async with running(boss), running(worker(gate)):
            manager = manager_chat([], ["part 1"])
            async with running(manager):
                send("the job", MANAGER)
                assert await soon(lambda: got)
                assert manager._keep_note(manager.tasks.tasks[1], "said meanwhile")
                full.append(True)
                addressing._change_address(manager, manager.tasks.tasks[1], "0123456789ab")
                assert manager.session_id != MANAGER and len(got) == 1
                full.clear()
                assert await soon(lambda: len(got) == 2)
                await asyncio.sleep(0.5)
            gate.go.set()
    asyncio.run(_run())
    assert "while its job was open" in got[1] and "".join(got).count("said meanwhile") == 1


def test_an_outcome_whose_note_cant_be_written_is_told_once_and_holds_up_no_other(live, monkeypatch):
    """The coordinator has it: only the job's note on disk doesn't say so yet."""
    manager = manager_chat([], left=lambda: "1 item of its plan not done")
    task, full = manager.tasks.tasks[1], full_disk(monkeypatch, "note_job")
    reports.note_job(MANAGER, 1, {"since": 1.0, "told": "stalled", "up": BOSS})

    async def _run():
        async with running(manager):
            assert manager._keep_note(task, "said meanwhile")
            full.append(True)
            assert manager._push(task, "first") and manager._push(task, "second")
            assert noted()
            full.clear()
            assert await soon(lambda: not noted())
            told = [r.text for r in reports.pending(BOSS)]
            assert [text.splitlines()[-1] for text in told][1] == "second" and "first" in told[0]
            assert "".join(told).count("said meanwhile") == 1 and len(told) == 2
    asyncio.run(_run())


def test_a_worker_that_closes_while_it_works_does_not_make_the_job_done(live):
    gate, turns, (boss, got) = Gate(), [], boss_chat()

    async def _run():
        async with running(boss), running(manager_chat(turns, ["part 1"], left=lambda: "1 item of its plan not done")):
            async with running(worker(gate)):
                send("the job", MANAGER)
                assert await soon(lambda: got)
            assert await soon(lambda: len(got) == 2)
            await settled(got, 2)
            gate.go.set()
    asyncio.run(_run())
    assert "The session closed while this ran" in turns[1]
    assert "nothing is at work on it: 1 item of its plan not done" in got[1] and "Job done" not in got[1]


def crash(session, reports_to, **task):
    """What a session that crashed leaves behind: its registry entry."""
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    file = live_dir() / f"{session}.json"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps({"session_id": session, "pid": gone.pid, "reports_to": reports_to, "socket": "/nowhere",
                                "tasks": [{"id": 1, "title": "", **task}]}))
    return file


@pytest.mark.parametrize("found_by", ["the coordinator", "anyone"])
def test_a_worker_that_crashes_is_told_to_its_coordinator_once(live, found_by):
    from modulus.core.session_bus import list_live_sessions

    turns, (boss, got) = [], boss_chat()

    async def _run():
        async with running(boss), running(manager_chat(turns)):
            file = crash(WORKER, MANAGER, state="running")
            if found_by == "anyone":
                list_live_sessions()
            assert await soon(lambda: got)
            await settled(got, 1)
            assert not file.exists() and len(turns) == 1
    asyncio.run(_run())
    assert f"Report from session {WORKER}" in turns[0] and "a request in task #1" in turns[0]
    assert "Job done" in got[0]


@pytest.mark.parametrize("found_by", ["the coordinator", "anyone"])
def test_a_crash_that_cant_be_written_is_told_once_it_can(live, monkeypatch, found_by):
    from modulus.core.session_bus import list_live_sessions

    look = list_live_sessions if found_by == "anyone" else lambda: reports.workers_by_task(MANAGER)
    file, post = crash(WORKER, MANAGER, state="running"), reports.post

    def full(*_args):
        raise OSError("No space left on device")
    monkeypatch.setattr(reports, "post", full)
    look()
    assert file.exists() and reports.pending(MANAGER) == []
    # Until then its coordinator's job isn't done
    assert reports.job_open(MANAGER)
    monkeypatch.setattr(reports, "post", post)
    look()
    assert [r.data["status"] for r in reports.pending(MANAGER)] == ["died"] and not file.exists()


def test_a_crash_with_nothing_going_on_wakes_no_one(live):
    for number, task in enumerate(({"state": "idle"}, {})):       # the second is from 0.59, which doesn't say
        crash(f"{WORKER}{number}", MANAGER, **task)
    assert not reports.job_open(MANAGER) and reports.pending(MANAGER) == []
    assert list(live_dir().glob("*.json")) == []


def test_a_job_that_is_stalled_is_told_and_done_once_nothing_is_left(live):
    """The last worker is done, but the flow says that parts of the plan aren't."""
    gate, left, (boss, got) = Gate(), ["2 items of its plan not done"], boss_chat()

    async def _run():
        async with running(boss), running(manager_chat([], ["part 1"], left=lambda: left[0])), running(worker(gate)):
            send("the job", MANAGER)
            assert await soon(lambda: got)
            gate.go.set()
            assert await soon(lambda: len(got) == 2)
            await settled(got, 2)
            assert job_of(MANAGER)["state"] == "stalled"
            # Without a request: the next look finds it
            left[0] = ""
            assert await soon(lambda: len(got) == 3)
            await settled(got, 3)
    asyncio.run(_run())
    assert "nothing is at work on it: 2 items of its plan not done" in got[1]
    assert "Job done" in got[2] and "finished" not in got[2]


def test_a_worker_that_waits_for_an_answer_is_blocked_and_one_that_merges_holds_the_job_open(live, monkeypatch):
    turns, (boss, got), merges = [], boss_chat(), []
    manager = manager_chat(turns, ["part 1"])
    asking = worker(lambda *_: ask_user("Which color?"))

    async def _run():
        async with running(boss), running(manager):
            async with running(asking):
                send("the job", MANAGER)
                assert await soon(lambda: entry_of(WORKER)["tasks"][0]["state"] == "blocked")
                assert await soon(lambda: (job_of(MANAGER) or {}).get("blocked") == 1)
                assert job_of(MANAGER)["running"] == 0
                assert await soon(lambda: got) and "its job is still open" in got[0]
                # Its merge goes on after the request
                merges.append(object())
                monkeypatch.setattr(merge_queue, "going", lambda: merges)
                monkeypatch.setattr(merge_queue, "going_line", lambda _merges: "")
                assert await soon(lambda: entry_of(WORKER)["merging"] == 1)
                asking._textual_app._resolve_pending_question("blue")
                assert await soon(lambda: (job_of(MANAGER) or {}).get("running") == 0 and job_of(MANAGER)["merging"])
                assert not any("Job done" in text for text in got)
                merges.clear()
                assert await soon(lambda: "Job done" in got[-1])
                assert sum("Job done" in text for text in got) == 1
    asyncio.run(_run())


def as_the_last_release_writes(session):
    """Take out of a live session's entry what 0.59 doesn't write."""
    file = live_dir() / f"{session}.json"
    entry = json.loads(file.read_text())
    for field in ("protocol", "capabilities", "merging"):
        entry.pop(field, None)
    entry["tasks"] = [{k: v for k, v in task.items() if k not in ("state", "job")} for task in entry["tasks"]]
    file.write_text(json.dumps(entry))


def test_a_worker_of_the_last_release_holds_the_job_open_until_it_closes(live, monkeypatch):
    (boss, got), old = boss_chat(), worker_chat(reports_to=MANAGER)
    monkeypatch.setattr(old, "_notify_session_bus_tasks", lambda: None)

    async def _run():
        async with running(boss), running(manager_chat([], ["part 1"])):
            async with running(old):
                as_the_last_release_writes(WORKER)
                send("the job", MANAGER)
                assert await soon(lambda: got)
                # The part is done and handled, but its entry doesn't say that it's idle
                assert await soon(lambda: old.tasks.current.last_done and reports.pending(MANAGER) == [])
                await settled(got, 1)
                assert job_of(MANAGER)["running"] == 1
            assert await soon(lambda: len(got) == 2)
            await settled(got, 2)
    asyncio.run(_run())
    assert "Job done" in got[1]


def test_a_manager_of_the_last_release_is_at_work_for_as_long_as_it_is_open(live, monkeypatch):
    """It says "finished" when its parts are handed out, as it always did; the director's own job stays open."""
    top, turns = "tttt99990000", []
    director = worker_chat(lambda text, *_: turns.append(text) or "ok", reports_to=top, session=BOSS)
    old = worker_chat(reports_to=BOSS, session=MANAGER)
    monkeypatch.setattr(old, "_notify_session_bus_tasks", lambda: None)

    async def _run():
        async with running(director):
            async with running(old):
                as_the_last_release_writes(MANAGER)
                reports.post(reports.Report("outcome-1", "outcome", BOSS, MANAGER, "finished (done)\nIdle, with nothing queued.",
                                            data={"task": 1}))
                assert await soon(lambda: reports.pending(top))
                assert reports.pending(top)[0].data["job"]["state"] == "open"
            assert await soon(lambda: len(reports.pending(top)) == 2)
            assert [r.data["job"]["state"] for r in reports.pending(top)] == ["open", "done"]
    asyncio.run(_run())


def test_a_director_of_the_last_release_is_told_in_words(live):
    """It reads the fields it knows and gives its agent the text, so the text says it all."""
    gate = Gate()

    async def _run():
        async with running(manager_chat([], ["part 1"])), running(worker(gate)):
            send("the job", MANAGER)
            assert await soon(lambda: reports.pending(BOSS))
            file = next((reports.folder() / BOSS).glob("*.json"))
            known = {"id", "kind", "coordinator", "worker", "text", "summary", "standing", "left", "pane", "pid",
                     "created", "data"}
            written = json.loads(file.read_text())
            assert known <= set(written) and written["kind"] == "outcome" and written["data"]["task"] == 1
            assert "its job is still open" in written["text"] and "Job open, not done: 1 worker running." in written["text"]
            gate.go.set()
    asyncio.run(_run())


def test_a_pane_that_starts_a_worker_holds_the_job_open_and_any_other_pane_does_not(live):
    told = []
    manager = worker_chat(lambda *_: "opened it", reports_to=BOSS, session=MANAGER)

    async def _run():
        async with running(manager):
            for pane, starts in (("block:shell", False), ("block:worker", True)):
                reports.remember_pane(MANAGER, pane, 1, worker=starts)
                send("open a pane", MANAGER)
                assert await soon(lambda: reports.pending(BOSS))
                [report] = reports.pending(BOSS)
                told.append(report)
                reports.close(BOSS, report.id)
    asyncio.run(_run())
    assert "job" not in told[0].data and "Idle, with nothing queued." in told[0].text
    assert told[1].data["job"]["waits_for"] == ["a worker starting"]


def test_a_job_without_a_coordinator_above_is_shown_and_told_to_no_one(live):
    gate = Gate()
    alone = manager_chat([], ["part 1"])
    alone.reports_to = None

    async def _run():
        async with running(alone), running(worker(gate)):
            threading.Thread(target=send, args=("the job", MANAGER), daemon=True).start()
            assert await soon(lambda: job_of(MANAGER))
            gate.go.set()
            assert await soon(lambda: job_of(MANAGER) is None and reports.job_note(MANAGER, 1) is None)
            assert not (reports.folder() / BOSS).exists()
    asyncio.run(_run())
