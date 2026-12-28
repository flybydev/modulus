# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The attach view (`AttachApp`) and `modulus attach`: interactive and read-only, with UI goldens."""
from __future__ import annotations

import asyncio
import os
import queue
import time
from typing import Any

import pytest
from rich.console import Console

from modulus.core.resources.runtime.terminal.attach_app import AttachApp

from .test_ui_contract import SIZES, _assert_golden
from .tui_helpers import until


class FakeConn:
    def __init__(self, snapshot: dict[str, Any]) -> None:
        self.snapshot = snapshot
        self.inbox: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.inputs: list[tuple[int, str]] = []
        self.answers: list[tuple[str, str]] = []
        self.closed = False

    def messages(self):
        while True:
            msg = self.inbox.get()
            if msg is None:
                return
            yield msg

    def send_input(self, task_id: int, text: str) -> None:
        self.inputs.append((task_id, text))

    def answer(self, qid: str, text: str) -> None:
        self.answers.append((qid, text))

    def close(self) -> None:
        self.closed = True
        self.inbox.put(None)


def _snap(questions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "session_id": "sess-1", "folder": "/work/demo", "focused": 1,
        "tasks": [{"id": 1, "status": "running", "title": "fix the bug"}],
        "transcripts": {"1": ["> fix the bug", "working on it"]},
        "questions": questions or [],
    }


def _screen(app) -> str:
    with open(os.devnull, "w", encoding="utf-8") as devnull:
        c = Console(width=app.size.width, height=app.size.height, record=True, force_terminal=True, file=devnull)
        c.print(app.screen._compositor)
    return c.export_text()


async def _settle(pilot) -> None:
    await pilot.pause(0.2)


def test_interactive_view_sends_input_and_answers():
    conn = FakeConn(_snap())

    async def run():
        app = AttachApp(conn, read_only=False)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.press(*"hello", "enter")
            await until(lambda: conn.inputs, "the message is sent")
            assert conn.inputs == [(1, "hello")]
            conn.inbox.put({"type": "question", "id": "q1", "task_id": 1, "question": "Pick one",
                            "choices": ["a", "b"]})
            await until(lambda: "Pick one" in _screen(app), "the question shows")
            await pilot.press("2")
            await until(lambda: conn.answers, "the answer is sent")
            assert conn.answers == [("q1", "b")]
            conn.inbox.put({"type": "question_answered", "id": "q1"})
            await until(lambda: "Pick one" not in _screen(app), "the answered question goes")

    asyncio.run(run())


def test_a_kept_question_shows_between_turns_and_ignores_the_first_key(monkeypatch):
    from modulus.core.resources.runtime.terminal import textual_app

    monkeypatch.setattr(textual_app, "KEPT_QUESTION_PAUSE", 0.0)
    conn = FakeConn(_snap([{"id": "q1", "task_id": 1, "question": "Pick one", "choices": ["a", "b"], "kept": True}]))

    def status(now: str) -> None:
        conn.inbox.put({"type": "tasks", "tasks": [{"id": 1, "status": now, "title": "fix the bug"}]})

    async def run():
        app = AttachApp(conn, read_only=False)
        async with app.run_test(size=(100, 30)) as pilot:
            await until(lambda: "enter sends" in _screen(app), "the prompt shows while a turn runs")
            assert "Pick one" not in _screen(app)
            status("done")
            await until(lambda: "Pick one" in _screen(app), "the question shows once the turn ended")
            await pilot.press("2")
            assert conn.answers == []
            await pilot.press("2")
            await until(lambda: conn.answers, "the answer is sent")
            assert conn.answers == [("q1", "b")]
            # The next one follows their answer: they're reading, so its first key counts
            conn.inbox.put({"type": "question_answered", "id": "q1"})
            conn.inbox.put({"type": "question", "id": "q2", "task_id": 1, "question": "And then", "choices": ["c", "d"],
                            "kept": True})
            await until(lambda: "And then" in _screen(app), "the next question shows")
            await pilot.press("1")
            await until(lambda: len(conn.answers) == 2, "the second answer is sent")
            assert conn.answers[1] == ("q2", "c")

    asyncio.run(run())


def _question(qid: str, choices: list[str] | None = None) -> dict[str, Any]:
    return {"id": qid, "task_id": 1, "question": f"Is it {qid}?", "choices": choices}


YES_NO = ["yes", "no"]
WITHDRAWN = {"withdrawn": True, "reason": "not needed"}


@pytest.fixture
def long_pause(monkeypatch):
    from modulus.core.resources.runtime.terminal import textual_app

    monkeypatch.setattr(textual_app, "KEPT_QUESTION_PAUSE", 3600.0)
    # As on a machine that has just started, where the clock is still near 0
    clock, started = time.monotonic, time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: clock() - started)


@pytest.mark.parametrize("waits", [False, True], ids=["arrives after", "waits already"])
@pytest.mark.parametrize("how", [WITHDRAWN, {}], ids=["withdrawn", "answered elsewhere"])
def test_a_key_doesnt_answer_the_question_that_takes_the_place_of_one_that_just_went(long_pause, how, waits):
    conn = FakeConn(_snap([_question("q1", YES_NO), *([_question("q2", YES_NO)] if waits else [])]))

    async def run():
        app = AttachApp(conn, read_only=False)
        async with app.run_test(size=(100, 30)) as pilot:
            await until(lambda: "Is it q1?" in _screen(app), "the first question shows")
            conn.inbox.put({"type": "question_answered", "id": "q1", **how})
            await until(lambda: "q1" not in app.questions, "the first question went")
            went = time.monotonic()
            if not waits:
                conn.inbox.put({"type": "question", **_question("q2", YES_NO)})
            await until(lambda: "Is it q2?" in _screen(app), "the next question shows")
            since = app.questions["q2"].get("put_at")
            await pilot.press("1")
            assert conn.answers == []
            assert since is not None and since <= went      # the pause counts from when the first went

    asyncio.run(run())


@pytest.mark.parametrize("change", [
    {"type": "question_answered", "id": "q2"}, {"type": "question_answered", "id": "q2", **WITHDRAWN},
    {"type": "question", **_question("q3")},
], ids=["answered elsewhere", "withdrawn", "another arrives"])
def test_a_change_further_down_the_queue_leaves_the_answer_being_typed(long_pause, change):
    conn = FakeConn(_snap([_question("q1"), _question("q2")]))

    async def run():
        app = AttachApp(conn, read_only=False)
        async with app.run_test(size=(100, 30)) as pilot:
            before = set(app.questions)
            await pilot.press(*"he")
            conn.inbox.put(change)
            await until(lambda: set(app.questions) != before, "the queue changed")
            await pilot.press(*"y", "enter")
            assert conn.answers == [("q1", "hey")]

    asyncio.run(run())


def test_several_own_answers_in_a_row_start_no_pause(long_pause):
    """Also when someone else's answer won: the key went with the question it was for."""
    conn = FakeConn(_snap([_question("q1", YES_NO), _question("q2", YES_NO)]))

    async def run():
        app = AttachApp(conn, read_only=False)
        async with app.run_test(size=(100, 30)) as pilot:
            for n, accepted in ((1, True), (2, False), (3, True)):
                if n == 3:
                    conn.inbox.put({"type": "question", **_question("q3", YES_NO)})
                await until(lambda: f"Is it q{n}?" in _screen(app), "the next question shows")
                await pilot.press("1")
                assert conn.answers[-1] == (f"q{n}", "yes") and len(conn.answers) == n
                conn.inbox.put({"type": "question_answered", "id": f"q{n}"})
                conn.inbox.put({"type": "answer_result", "id": f"q{n}", "accepted": accepted})
                await until(lambda: f"q{n}" not in app.questions, "the answered question went")

    asyncio.run(run())


def test_a_question_withdrawn_as_it_was_answered_starts_the_pause(long_pause):
    conn = FakeConn(_snap([_question("q1", YES_NO), _question("q2", YES_NO)]))

    async def run():
        app = AttachApp(conn, read_only=False)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.press("1")
            conn.inbox.put({"type": "question_answered", "id": "q1", **WITHDRAWN})
            await until(lambda: "Is it q2?" in _screen(app), "the next question shows")
            await pilot.press("1")
            assert conn.answers == [("q1", "yes")]

    asyncio.run(run())


def test_question_on_another_task_shows_only_after_switching():
    snap = _snap()
    snap["tasks"].append({"id": 2, "status": "running", "title": "other"})
    conn = FakeConn(snap)

    async def run():
        app = AttachApp(conn, read_only=False)
        async with app.run_test(size=(100, 30)) as pilot:
            conn.inbox.put({"type": "question", "id": "q2", "task_id": 2, "question": "Task two asks"})
            await until(lambda: "q2" in app.questions, "the question has come")
            await _settle(pilot)
            assert "Task two asks" not in _screen(app)
            await pilot.press(*"hey", "enter")
            await _settle(pilot)
            assert conn.inputs == [(1, "hey")] and conn.answers == []
            await pilot.press("tab")
            await until(lambda: "Task two asks" in _screen(app), "task 2's question shows")
            await pilot.press(*"ok", "enter")
            await until(lambda: conn.answers, "the answer is sent")
            assert conn.answers == [("q2", "ok")]

    asyncio.run(run())


@pytest.mark.parametrize("read_only", [False, True])
def test_shift_tab_only_switches_task(read_only: bool):
    from modulus.core import settings

    snap = _snap([{"id": "q1", "task_id": 1, "question": "Pick one", "choices": None}])
    snap["tasks"].append({"id": 2, "status": "running", "title": "other"})
    conn = FakeConn(snap)

    async def run():
        app = AttachApp(conn, read_only=read_only)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.press("shift+tab")
            await _settle(pilot)
            assert app.focus_task == 2 and "Pick one" not in _screen(app)
            await pilot.press("shift+tab")
            await _settle(pilot)
            assert app.focus_task == 1 and "Pick one" in _screen(app)
            assert conn.inputs == [] and conn.answers == [] and settings.all_vars() == {}

    asyncio.run(run())


@pytest.mark.parametrize("read_only", [False, True])
def test_the_view_says_who_listens_to_the_task_it_shows(read_only: bool):
    snap = _snap()
    snap["tasks"][0]["listening"] = "coordinator"
    snap["tasks"].append({"id": 2, "status": "done", "title": "other"})
    conn = FakeConn(snap)

    async def run():
        app = AttachApp(conn, read_only=read_only)
        async with app.run_test(size=(100, 30)) as pilot:
            await _settle(pilot)
            assert "coordinator · attached" in _screen(app)
            await pilot.press("tab")
            await _settle(pilot)
            assert "coordinator" not in _screen(app)
            await pilot.press("tab")
            await until(lambda: "coordinator · attached" in _screen(app), "the first task is shown again")
            conn.inbox.put({"type": "tasks", "tasks": _snap()["tasks"]})
            await until(lambda: "coordinator" not in _screen(app), "the view no longer names it")
            assert "attached" in _screen(app)

    asyncio.run(run())


def test_the_view_takes_tool_events_with_and_without_a_purpose():
    conn = FakeConn(_snap())

    async def run():
        app = AttachApp(conn, read_only=False)
        async with app.run_test(size=(100, 30)):
            for purpose in ({"purpose": "Find the parser"}, {}):
                conn.inbox.put({"type": "event", "task": 1, "event": {"event": "tool", "name": "look", **purpose}})
            conn.inbox.put({"type": "line", "task": 1, "ansi": "still here"})
            await until(lambda: "still here" in _screen(app), "the line after the tool events shows")

    asyncio.run(run())


def test_read_only_view_ignores_typing():
    conn = FakeConn(_snap([{"id": "q1", "task_id": 1, "question": "Pick one", "choices": ["a"]}]))

    async def run():
        app = AttachApp(conn, read_only=True)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.press(*"hi", "enter", "1")
            await _settle(pilot)
            assert conn.inputs == [] and conn.answers == []
            assert "read-only" in _screen(app)

    asyncio.run(run())


def test_attach_command_passes_read_only(monkeypatch: pytest.MonkeyPatch):
    import sys

    from typer.testing import CliRunner

    import modulus.cli.commands  # noqa: F401
    from modulus.cli import main as cli_main

    attach_cmd = sys.modules["modulus.cli.commands.attach"]

    seen: dict[str, Any] = {}

    class Conn(FakeConn):
        def __init__(self, session_id: str, interactive: bool = True) -> None:
            super().__init__(_snap())
            seen["interactive"] = interactive

    class FakeApp:
        def __init__(self, conn, read_only=False) -> None:
            seen["read_only"] = read_only

        def run(self) -> None:
            pass

    monkeypatch.setattr(attach_cmd, "find_live_session", lambda s: ({"session_id": "sess-1"}, None))
    monkeypatch.setattr(attach_cmd, "AttachConnection", Conn)
    monkeypatch.setattr("modulus.core.resources.runtime.terminal.attach_app.AttachApp", FakeApp)
    runner = CliRunner()
    assert runner.invoke(cli_main.app, ["attach", "sess-1", "--read-only"]).exit_code == 0
    assert seen == {"interactive": False, "read_only": True}
    assert runner.invoke(cli_main.app, ["attach", "sess-1"]).exit_code == 0
    assert seen == {"interactive": True, "read_only": False}


@pytest.mark.slow
@pytest.mark.parametrize("width,height", SIZES)
@pytest.mark.parametrize("mode", ["read_only", "interactive"])
def test_attach_view_golden(mode: str, width: int, height: int):
    questions = [{"id": "q1", "task_id": 1, "question": "Run rm -rf build?", "choices": ["yes", "no"]}]

    async def run():
        results = []
        for qs in ([], questions):
            conn = FakeConn(_snap(qs))
            app = AttachApp(conn, read_only=mode == "read_only")
            async with app.run_test(size=(width, height)) as pilot:
                await pilot.pause(0.3)
                results.append(_screen(app))
        return results

    idle, asking = asyncio.run(run())
    _assert_golden(f"attach_{mode}_idle_{width}x{height}.txt", idle)
    _assert_golden(f"attach_{mode}_question_{width}x{height}.txt", asking)


@pytest.mark.slow
def test_live_session_attach_answer_detach_keeps_running(tmp_path):
    import subprocess
    import sys
    import tempfile
    import time
    from pathlib import Path

    from modulus.core.session_bus import AttachConnection

    deadline = time.monotonic() + 90    # for the whole test: well under the limit that ends pytest itself

    def wait(pred, what):
        while time.monotonic() < deadline:
            assert proc.poll() is None, f"the session ended (exit code {proc.returncode}) before: {what}"
            got = pred()
            if got:
                return got
            time.sleep(0.02)
        log = snapshot(home)
        raise AssertionError(f"not in time: {what}. The session was: {log}")

    def snapshot(home):
        c = connect(home)
        if c is None:
            return None
        c.close()
        return {k: c.snapshot.get(k) for k in ("tasks", "questions", "transcript")}

    def connect(home):
        try:
            return AttachConnection("live-attach-sub", home=home)
        except OSError:
            return None

    with tempfile.TemporaryDirectory(dir="/tmp", prefix="mlive-") as d:
        home = Path(d)
        work = home / "work"
        work.mkdir()
        env = {**os.environ, "MODULUS_HOME": str(home)}
        env.pop("MODULUS_DISABLE_SESSION_BUS", None)
        proc = subprocess.Popen([sys.executable, "-m", "tests.live_attach_session", str(work), str(os.getpid())], env=env,
                                cwd=Path(__file__).resolve().parent.parent)
        try:
            wait(lambda: (work / "ready").exists(), "the session starts")
            conn = wait(lambda: connect(home), "a viewer attaches")
            conn.send_input(1, "build")
            conn.close()
            asked = wait(lambda: (snapshot(home) or {}).get("questions"), "the message sent before detaching asks")[0]
            assert "Approve build?" in asked["question"]
            conn = connect(home)
            assert conn is not None
            conn.answer(asked["id"], "yes")
            wait(lambda: (work / "answers").exists() and (work / "answers").read_text() == "build=yes\n",
                 "the answer reaches the request")
            conn.close()
            assert proc.poll() is None
            again = connect(home)
            assert again is not None
            again.close()
        finally:
            (work / "stop").write_text("1", encoding="utf-8")
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
