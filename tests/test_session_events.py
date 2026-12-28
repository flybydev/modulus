# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`modulus events` and `modulus answer`: another program watches and drives a live chat session
through its session socket, without reading or typing into its terminal."""

from __future__ import annotations

import asyncio
import json
import socket
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import modulus.cli.commands  # noqa: F401
from modulus.cli import main as cli_main
from modulus.core.resources.human import question_kind, question_summary
from modulus.core.session_bus import SessionBusServer

APPROVAL = {"id": "q1", "task_id": 1, "question": "Run this command?\n$ rm -rf build",
            "choices": ["Yes", "Yes, and always allow", "No"], "kind": "approval"}


@pytest.fixture
def short_home() -> Iterator[Path]:
    """Short temp directory so AF_UNIX socket paths stay under macOS's 104-byte limit."""
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="mev-") as d:
        yield Path(d)


@pytest.fixture(autouse=True)
def sockets_of_its_own(short_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A long home puts sockets in /tmp/modulus-<uid>, where tests run in parallel would replace each other's."""
    monkeypatch.setenv("MODULUS_HOME", str(short_home))


class FakeSession:
    """A session socket with one pending approval, answered the way the terminal chat answers."""

    def __init__(self, session_id: str = "sess-abc123") -> None:
        self.questions: dict[str, dict[str, Any]] = {APPROVAL["id"]: dict(APPROVAL)}
        self.answers: list[tuple[str, str]] = []
        self.bus = SessionBusServer(session_id=session_id, deployment="code", folder="/work",
                                    on_message=lambda *a: 1, snapshot=self.snapshot, on_answer=self.answer)

    def snapshot(self) -> dict[str, Any]:
        return {"tasks": [{"id": 1, "title": "review", "status": "waiting", "doing": "needs approval"}],
                "focused": 1, "questions": list(self.questions.values()),
                "transcript": ["\x1b[1mhello\x1b[0m"], "transcripts": {"1": ["\x1b[1mhello\x1b[0m"]}}

    def answer(self, qid: str, text: str, sender: str = "") -> bool:
        if qid not in self.questions:
            return False
        del self.questions[qid]
        self.answers.append((qid, text))
        self.bus.publish({"type": "question_answered", "id": qid})
        return True

    def __enter__(self) -> FakeSession:
        self.bus.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.bus.stop()


def _wait_attached(bus: SessionBusServer, count: int = 1) -> None:
    deadline = time.monotonic() + 5
    while bus.attached < count:
        assert time.monotonic() < deadline, "the client never attached"
        time.sleep(0.02)


def _invoke(args: list[str]) -> Any:
    return CliRunner().invoke(cli_main.app, args)


def _lines(output: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in output.splitlines() if line.strip()]


def test_question_kind_tells_approvals_from_questions():
    assert question_kind(["Yes", "No"]) == "approval"
    assert question_kind(["yes, always", "no"]) == "approval"
    assert question_kind(["Retry", "Stop"]) == "question"
    assert question_kind(None) == "question"


def test_a_long_question_has_a_one_line_summary():
    script = "\n".join(f"line {n}" for n in range(300))
    asked = f"Run this command in /repo?\n\n  $ python3 - <<'EOF'\n{script}\nEOF\n\nNeeds your approval: `python3`"
    assert question_summary(asked) == "Run this command in /repo? $ python3 - <<'EOF' (+301 more lines)"
    assert question_summary("Which database?") == "Which database?"
    assert len(question_summary("x" * 1000)) <= 200


def test_events_streams_json_lines_until_the_session_ends():
    with FakeSession() as session:
        def drive() -> None:
            _wait_attached(session.bus)
            session.bus.publish({"type": "event", "task": 1, "event": {"event": "tool", "name": "run_command"}})
            session.bus.publish({"type": "question", **APPROVAL})
            session.bus.publish({"type": "event", "task": 1, "event": {
                "event": "tool", "name": "run_command", "purpose": "Run the tests"}})
            session.bus.stop()

        threading.Thread(target=drive, daemon=True).start()
        result = _invoke(["events", "sess-abc"])
    assert result.exit_code == 0, result.output
    lines = _lines(result.output)
    first = lines[0]
    assert first["type"] == "snapshot" and first["session_id"] == "sess-abc123"
    assert first["questions"][0]["id"] == "q1"
    # Transcripts are ANSI text for people: left out unless asked for
    assert "transcript" not in first and "transcripts" not in first
    assert lines[1] == {"type": "event", "task": 1, "event": {"event": "tool", "name": "run_command"}}
    assert lines[2]["type"] == "question" and lines[2]["kind"] == "approval"
    assert lines[3]["event"] == {"event": "tool", "name": "run_command", "purpose": "Run the tests"}
    assert lines[-1]["type"] == "closed"


def test_events_can_keep_transcripts_and_write_to_a_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    with FakeSession() as session:
        threading.Thread(target=lambda: (_wait_attached(session.bus), session.bus.stop()), daemon=True).start()
        result = _invoke(["events", "sess-abc", "--transcripts", "--output", "events.jsonl"])
    assert result.exit_code == 0, result.output
    assert result.output == ""
    lines = _lines((tmp_path / "events.jsonl").read_text())
    assert lines[0]["transcripts"] == {"1": ["\x1b[1mhello\x1b[0m"]}
    assert lines[-1]["type"] == "closed"


def test_events_picks_the_only_live_session():
    with FakeSession() as session:
        threading.Thread(target=lambda: (_wait_attached(session.bus), session.bus.stop()), daemon=True).start()
        result = _invoke(["events"])
    assert result.exit_code == 0, result.output
    assert _lines(result.output)[0]["session_id"] == "sess-abc123"


def test_events_without_a_session_lists_them_when_there_are_several():
    with FakeSession("sess-one"), FakeSession("sess-two"):
        result = _invoke(["events"])
    assert result.exit_code == 2
    assert "sess-one" in result.output and "sess-two" in result.output


def test_events_list_prints_live_sessions_as_json():
    with FakeSession("sess-one"):
        result = _invoke(["events", "--list"])
    assert result.exit_code == 0, result.output
    [entry] = _lines(result.output)
    assert entry["session_id"] == "sess-one" and entry["folder"] == "/work" and entry["pid"] > 0


def test_events_with_no_live_session_fails():
    result = _invoke(["events", "nope"])
    assert result.exit_code == 1
    assert "No live session" in result.output


def test_answer_by_number_picks_the_choice():
    with FakeSession() as session:
        result = _invoke(["answer", "sess-abc", "q1", "1"])
        answers = list(session.answers)
    assert result.exit_code == 0, result.output
    assert answers == [("q1", "Yes")]
    assert _lines(result.output) == [{"id": "q1", "answer": "Yes", "accepted": True}]


def test_answer_with_free_text_is_passed_as_typed():
    with FakeSession() as session:
        result = _invoke(["answer", "sess-abc", "q1", "no, run the tests first"])
        answers = list(session.answers)
    assert result.exit_code == 0, result.output
    assert answers == [("q1", "no, run the tests first")]


def test_answering_a_question_that_is_not_pending_fails():
    with FakeSession() as session:
        result = _invoke(["answer", "sess-abc", "q9", "yes"])
        answers = list(session.answers)
    assert result.exit_code == 1
    assert answers == []
    [line] = _lines(result.output)
    assert line["accepted"] is False and "q9" in line["error"]


def test_answer_without_a_question_lists_pending_questions():
    with FakeSession():
        result = _invoke(["answer", "sess-abc"])
    assert result.exit_code == 0, result.output
    assert _lines(result.output) == [APPROVAL]


def test_a_second_answer_to_the_same_question_is_refused():
    with FakeSession() as session:
        assert _invoke(["answer", "sess-abc", "q1", "yes"]).exit_code == 0
        result = _invoke(["answer", "sess-abc", "q1", "no"])
        answers = list(session.answers)
    assert result.exit_code == 1
    assert answers == [("q1", "Yes")]


def test_a_live_chat_streams_the_question_kind_and_task_done(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import asyncio

    from modulus.core.resources.human import ask_user
    from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp
    from modulus.core.session_bus import AttachConnection

    from .test_session_bus import _attach_live, _wait_for, make_chat

    home = Path("/tmp") / f"mev-{tmp_path.name[-8:]}"
    home.mkdir(exist_ok=True)
    chat = make_chat(responder=lambda text: f"you said {ask_user('Run it?', ['Yes', 'No'])}")
    _attach_live(chat, home, monkeypatch, "live-events")
    fake_push = chat.deployment.push

    def push(node, text, session_id=None, on_event=None, event=None):
        # The real runtime puts the answer on the event; the shared fake only returns it
        reply = fake_push(node, text, session_id, on_event, event)
        event.response = reply
        return reply

    chat.deployment.push = push

    async def run() -> list[dict[str, Any]]:
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            conn = AttachConnection("live-events", home=home, interactive=False)
            seen: list[dict[str, Any]] = []
            try:
                app._dispatch_text("go")
                assert await _wait_for(lambda: chat.tasks.current.questions)
                qid = chat.tasks.current.questions[0]["id"]
                answer = AttachConnection("live-events", home=home)
                try:
                    assert answer.answer_and_wait(qid, "Yes") is True
                finally:
                    answer.close()
                conn._sock.settimeout(5)
                for msg in conn.messages():
                    seen.append(msg)
                    if msg.get("type") == "task_done":
                        break
            finally:
                conn.close()
            return seen

    try:
        seen = asyncio.run(run())
    finally:
        import shutil

        shutil.rmtree(home, ignore_errors=True)
    question = next(m for m in seen if m.get("type") == "question")
    assert question["kind"] == "approval" and question["choices"] == ["Yes", "No"]
    assert any(m.get("type") == "question_answered" for m in seen)
    done = seen[-1]
    assert done["type"] == "task_done" and done["status"] == "done" and done["result"] == "you said Yes"


# --- modulus send, and who is asking ---


def _send_from_a_program(name: str, *args: str) -> Any:
    return _invoke(["send", name, *args])


def _asking_chat(ask, answers: list[str], sent: list[str]):
    from tests.test_session_bus import make_chat

    def responder(text: str) -> str:
        sent.append(text)
        if text == "work":
            answers.append(ask())
        return "ok"
    return make_chat(responder=responder)


def test_send_waits_its_turn_and_never_answers_an_open_question(short_home: Path, monkeypatch: pytest.MonkeyPatch):
    from modulus.core.resources.human import ask_user, asking_as
    from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp
    from tests.test_session_bus import _attach_live, _wait_for

    answers: list[str] = []
    sent: list[str] = []

    def ask() -> str:
        with asking_as("code_worker", "delegate", helper_task="Fix the parser", caller="code"):
            return ask_user("Run this command?\n\n  $ rm -rf build", ["yes", "no"], danger="deletes files (rm)")
    chat = _asking_chat(ask, answers, sent)
    monkeypatch.setenv("MODULUS_HOME", str(short_home))
    _attach_live(chat, short_home, monkeypatch, "live-send-1")

    async def _run() -> None:
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            app._dispatch_text("work")
            task = chat.tasks.current
            assert await _wait_for(lambda: task.questions)
            result = await asyncio.to_thread(_send_from_a_program, "live-send-1", "yes")
            assert result.exit_code == 0, result.output
            [line] = _lines(result.output)
            assert line == {"task": 1, "accepted": True, "kept": True, "queued": True, "id": line["id"],
                            "state": "queued"}
            assert not answers and task.questions

            # A command runs at once, and says what it printed
            result = await asyncio.to_thread(_send_from_a_program, "live-send-1", "/budget off", "--task", "1")
            line = _lines(result.output)[0]
            assert line["queued"] is False and "Each reply may cost any amount" in line["output"]
            assert not answers and task.questions

            listed = await asyncio.to_thread(_invoke, ["answer", "live-send-1"])
            asked = _lines(listed.output)[0]
            assert {k: asked[k] for k in ("agent", "role", "helper_task", "caller", "destructive", "danger", "kind")} == {
                "agent": "code_worker", "role": "delegate", "helper_task": "Fix the parser", "caller": "code",
                "destructive": True, "danger": "deletes files (rm)", "kind": "approval"}
            assert asked["task_title"] == task.title and asked["task_title"]

            await asyncio.to_thread(_invoke, ["answer", "live-send-1", asked["id"], "no"])
            assert await _wait_for(lambda: answers == ["no"])
            assert await _wait_for(lambda: sent == ["work", "yes"])   # then the message, as the next request
    asyncio.run(_run())


def test_send_reports_what_the_session_refuses(short_home: Path, monkeypatch: pytest.MonkeyPatch):
    from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp
    from tests.test_session_bus import _attach_live, make_chat

    chat = make_chat()
    monkeypatch.setenv("MODULUS_HOME", str(short_home))
    _attach_live(chat, short_home, monkeypatch, "live-send-2")

    async def _run() -> None:
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            for args, error in ((("/quit",), "not allowed"), (("hi", "--task", "9"), "unknown task")):
                result = await asyncio.to_thread(_send_from_a_program, "live-send-2", *args)
                line = _lines(result.output)[0]
                assert result.exit_code == 1 and line["accepted"] is False and error in line["error"]
    asyncio.run(_run())
    assert _send_from_a_program("nope", "hi").exit_code == 1


def test_tool_events_say_which_agent_and_task(short_home: Path, monkeypatch: pytest.MonkeyPatch):
    from modulus.core.models import FlowConfig, StepConfig
    from modulus.core.resources.agent import Agent, AgentTool
    from modulus.core.resources.flow import Flow
    from modulus.core.resources.human import worker_info
    from modulus.core.resources.tool import Function
    from tests.fakes import ScriptedLLM, tool_call

    seen: list[dict[str, Any]] = []
    look = Function("look", lambda: seen.append(worker_info()) or "seen")
    helper = Agent("code_worker", ScriptedLLM(tool_call("look"), "done"), tools={"look": look})
    delegate = AgentTool("delegate", "code_worker")
    delegate.agent = helper
    lead = Agent("code", ScriptedLLM(tool_call("look"), tool_call("delegate", task="Fix the parser\nin a.py"), "ok"),
                 tools={"look": look, "delegate": delegate})
    flow = Flow(FlowConfig(name="f", steps={"lead": StepConfig("lead", "code")}), {"code": lead})
    flow.run("go")
    assert seen == [{"agent": "code", "role": "lead"},
                    {"agent": "code_worker", "role": "delegate", "helper_task": "Fix the parser", "caller": "code"}]


@pytest.mark.parametrize("wait", ["send", "answer"])
def test_a_busy_session_that_never_confirms_doesnt_hold_the_sender(wait: str):
    """A chat of an older version ignores the request to confirm, while its events keep coming."""
    from modulus.core.session_bus import AttachConnection

    ours, theirs = socket.socketpair()
    conn = object.__new__(AttachConnection)
    conn._sock, conn._buf, conn._send_lock = ours, b"", threading.Lock()
    conn.snapshot = {}      # an older version names no capabilities
    stop = threading.Event()

    def stream() -> None:
        # Whole events and half ones: neither restarts the clock
        until = time.monotonic() + 3
        while not stop.wait(0.02) and time.monotonic() < until:
            theirs.sendall(b'{"type": "event"}\n{"type": ')
            theirs.sendall(b'"event"}\n')
        theirs.close()
    streamer = threading.Thread(target=stream, daemon=True)
    streamer.start()
    try:
        with pytest.raises(OSError, match="may have been (delivered|taken)"):
            if wait == "send":
                conn.send_and_wait(1, "hello", timeout=0.3)
            else:
                conn.answer_and_wait("q1", "yes", timeout=0.3)
    finally:
        stop.set()
        streamer.join(5)
        conn.close()


def test_with_several_live_sessions_the_one_in_this_folder_is_picked(tmp_path, monkeypatch):
    import importlib

    attach = importlib.import_module("modulus.cli.commands.attach")

    here, there = tmp_path / "here", tmp_path / "there"
    here.mkdir()
    there.mkdir()
    sessions = [{"session_id": "aaa", "folder": str(there)}, {"session_id": "bbb", "folder": str(here)}]
    monkeypatch.setattr(attach, "list_live_sessions", lambda: sessions)
    monkeypatch.setenv("MODULUS_CWD", str(here))
    entry, code = attach._pick_live_session(None)
    assert code == 0 and entry["session_id"] == "bbb"
    sessions.append({"session_id": "ccc", "folder": str(here)})
    entry, code = attach._pick_live_session(None)
    assert entry is None and code == 2


def test_task_done_says_what_each_agent_cost_and_how_long_it_took():
    from tests.tui_helpers import _chat

    chat, _ = _chat()
    sent: list[dict] = []
    chat.publish_attach = sent.append
    task = chat.tasks.current
    task.status, task.result, task.elapsed = "done", "ok", 12.34
    chat._publish_task_done(task, cost=0.5, by_agent={"code": 0.41234567, "code_review": 0.0876})
    assert sent[0]["cost_by_agent"] == {"code": 0.412346, "code_review": 0.0876}
    assert sent[0]["elapsed"] == 12.3 and sent[0]["cost"] == 0.5


def _attach_module():
    import importlib
    return importlib.import_module("modulus.cli.commands.attach")


def test_start_runs_the_chat_without_a_terminal_and_prints_the_live_session(tmp_path, monkeypatch, capsys):
    import subprocess

    attach = _attach_module()
    launched = {}

    class Child:
        pid, returncode = 4242, None

        def poll(self):
            return None

    def popen(args, **kw):
        launched.update(args=args, **kw)
        return Child()
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(attach, "list_live_sessions", lambda: [{"session_id": "abc123", "pid": 4242}])
    assert attach.start("fix the test", folder=str(tmp_path), profile="cheap") == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["started"] and printed["session_id"] == "abc123" and printed["log"]
    args = launched["args"]
    assert "--headless" in args and args[args.index("--message") + 1] == "fix the test"
    assert args[args.index("--profile") + 1] == "cheap"
    assert launched["cwd"] == tmp_path.resolve() and launched["start_new_session"] is True


def test_start_reports_a_session_that_exited_with_its_output(tmp_path, monkeypatch, capsys):
    import subprocess

    attach = _attach_module()

    class Child:
        pid, returncode = 4243, 1

        def poll(self):
            return 1

    def popen(args, stdout=None, **kw):
        stdout.write(b"no providers configured\n")
        return Child()
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(attach, "list_live_sessions", lambda: [])
    assert attach.start(None, folder=str(tmp_path)) == 1
    printed = json.loads(capsys.readouterr().out)
    assert not printed["started"] and "no providers configured" in printed["output"]


def test_stop_ends_a_session_and_waits_for_it_to_leave(monkeypatch, capsys):
    attach = _attach_module()
    killed = []
    live = [[{"session_id": "abc123", "pid": 4242}], [{"session_id": "abc123", "pid": 4242}], []]
    monkeypatch.setattr(attach, "list_live_sessions", lambda: live.pop(0) if len(live) > 1 else live[0])
    monkeypatch.setattr(attach.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    assert attach.stop() == 0
    import signal
    # os.kill is patched for the whole process: another test's thread may probe a pid (signal 0) meanwhile
    assert [(pid, sig) for pid, sig in killed if sig != 0] == [(4242, signal.SIGTERM)]
    assert json.loads(capsys.readouterr().out) == {"session_id": "abc123", "stopped": True}


def test_notify_person_also_reaches_programs_following_the_session(monkeypatch):
    from modulus.core.resources import notify

    sent: list[dict] = []
    monkeypatch.setattr(notify, "deliver_notification", lambda *a, **k: None)
    notifier = notify.Notifier(publish=sent.append)
    ok, _ = notifier.notify_from_tool("The build finished: 2 tests fail", urgency="high")
    assert ok and sent == [{"type": "notification", "text": "The build finished: 2 tests fail", "urgency": "high"}]


def test_task_done_counts_the_questions_a_request_asked():
    from tests.tui_helpers import _chat

    chat, _ = _chat()
    sent: list[dict] = []
    chat.publish_attach = sent.append
    task = chat.tasks.current
    task.status, task.result = "done", "ok"
    chat._publish_task_done(task, cost=0.1, questions=3)
    assert sent[0]["questions"] == 3
    chat._publish_task_done(task, cost=0.1, questions=0)
    assert sent[1]["questions"] == 0
