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


def _render_transcript(items: list) -> str:
    import io

    from rich.console import Console

    buf = io.StringIO()
    c = Console(file=buf, width=100, force_terminal=False)
    for item in items:
        c.print(item)
    return buf.getvalue()


def _make_dep(agent):
    from modulus.core.parser import TomlParser
    from modulus.core.resources.deployment import Deployment
    from modulus.core.resources.flow import Flow

    parser = TomlParser()
    flows = {"code": Flow(parser.parse_flow_text("code", '[node.main]\nagent = "coder"'), {"coder": agent})}
    config = parser.parse_deployment_text("code", '[terminal.term]\ninput = "code"\n[flow.code]\ninput = "term"')

    class Source:
        deployment = Deployment(config, flows)

    return Source()


def test_snapshot_under_input_lock_does_not_deadlock():
    from tests.faults import assert_returns_within
    from tests.tui_helpers import _chat

    chat, _ = _chat()
    chat.tasks.new("second")

    def _call():
        with chat._input_lock:
            snap = chat.tasks.snapshot()
            chat.tasks.focus(2)
            chat.tasks.focus(1)
            return snap

    snap = assert_returns_within(_call, 2.0)
    assert [row["id"] for row in snap] == [1, 2]


def test_parallel_task_approval_question_waits_and_is_answerable():
    """A /parallel task calling ask_user waits for an answer in the question panel instead of failing with NoOneToAsk."""
    import io

    from rich.console import Console

    from modulus.core.resources.agent import Agent
    from modulus.core.resources.human import ask_user
    from modulus.core.resources.runtime.terminal import TerminalChat
    from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp
    from modulus.core.resources.tool import Function
    from tests.fakes import ScriptedLLM, tool_call
    from tests.faults import assert_returns_within

    def approve_action(command: str) -> str:
        """Ask the person to approve a command."""
        ans = ask_user(f"Allow `{command}`?", choices=["yes", "no"])
        return f"approved:{ans}"

    llm = ScriptedLLM(
        tool_call("approve_action", command="rm -rf /tmp/demo"),
        "Command was approved and completed.",
    )
    agent = Agent("coder", llm, tools={"approve_action": Function("approve_action", approve_action)})
    dep = _make_dep(agent)

    buf = io.StringIO()
    chat = TerminalChat(dep, "term", console=Console(file=buf, width=100, force_terminal=False))

    # Attach a lightweight ModulusTerminalApp instance so request_user_answer queues into the panel.
    app = ModulusTerminalApp.__new__(ModulusTerminalApp)
    app.chat = chat
    app._main_thread_id = threading.get_ident()
    app._question_lock = threading.Lock()
    app._question_buf = ""
    app._transcript_gen = 0
    app._refresh_bottom = lambda: None
    app.post_message = lambda _msg: None
    app.write_transcript_only = lambda _r, gen=None: None
    chat._textual_app = app

    assert chat.handle("/parallel run dangerous command") is True
    task = chat.tasks.tasks[2]

    def _wait_for_question():
        while not task.questions:
            if task.thread is not None and not task.thread.is_alive():
                break
            threading.Event().wait(0.01)
        return task.questions[0] if task.questions else None

    asked = assert_returns_within(_wait_for_question, 5.0)
    assert asked is not None, f"Expected pending question, got task status={task.status}, error={task.error}"
    assert "Allow `rm -rf /tmp/demo`?" in asked["question"]
    assert task.status == "waiting"
    # Unfocused task's question does not hijack task 1's panel
    assert app._pending_question is None

    # Focusing task 2 exposes its question in the panel; answering unblocks it.
    chat.tasks.focus(task.id)
    assert app._pending_question is asked
    app._resolve_pending_question("yes")
    assert_returns_within(lambda: task.thread.join(timeout=5.0), 5.0)
    assert task.status == "done"
    assert "approved" in (task.result or "") or "Command was approved" in (task.result or "")


def test_two_tasks_run_concurrently_with_separate_transcripts():
    """Two tasks running at once write their replies to their own transcripts without cross-talk."""
    import io

    from rich.console import Console

    from modulus.core.resources.agent import Agent
    from modulus.core.resources.llm.messages import LLMResponse
    from modulus.core.resources.runtime.terminal import TerminalChat
    from tests.faults import assert_returns_within

    both_started = threading.Barrier(2, timeout=1.5)

    class ConcurrentLLM:
        def get_model(self):
            return "concurrent-fake"

        def chat(self, messages, system=None, tools=None, on_delta=None, timeout=None):
            text = str(messages[-1].content) if messages else ""
            both_started.wait()
            return LLMResponse(text=f"REPLY_FOR:{text}")

    agent = Agent("coder", ConcurrentLLM())
    dep = _make_dep(agent)

    buf = io.StringIO()
    chat = TerminalChat(dep, "term", console=Console(file=buf, width=100, force_terminal=False))

    # Start task 2 via /parallel, then run task 1 concurrently on a worker thread.
    assert chat.handle("/parallel alpha_work") is True
    t2 = chat.tasks.tasks[2]
    t1 = chat.tasks.tasks[1]

    t1_thread = threading.Thread(target=chat.send, args=("beta_work",), daemon=True)
    t1_thread.start()

    assert_returns_within(lambda: (t1_thread.join(timeout=5.0), t2.thread.join(timeout=5.0)), 6.0)

    assert t1.status == "done"
    assert t2.status == "done"

    t1_text = _render_transcript(t1.transcript)
    t2_text = _render_transcript(t2.transcript)
    assert "REPLY_FOR:beta_work" in t1_text
    assert "REPLY_FOR:alpha_work" not in t1_text
    assert "REPLY_FOR:alpha_work" in t2_text
    assert "REPLY_FOR:beta_work" not in t2_text


def test_parallel_task_cost_counted_and_session_budget_stops_it():
    """A /parallel task's cost is added to chat.spent and task.spent, and a session budget stops it."""
    import io

    from rich.console import Console

    from modulus.core.resources.agent import Agent
    from modulus.core.resources.runtime.terminal import TerminalChat
    from tests.fakes import ScriptedLLM
    from tests.faults import assert_returns_within

    class PricedLLM(ScriptedLLM):
        price = {"input": 1.0, "output": 10.0, "cached_input": 0.1}

        def chat(self, *args, **kwargs):
            resp = super().chat(*args, **kwargs)
            resp.input_tokens = 100_000
            resp.output_tokens = 50_000
            return resp

    llm = PricedLLM("first reply", "second reply")
    agent = Agent("coder", llm)
    dep = _make_dep(agent)

    buf = io.StringIO()
    chat = TerminalChat(dep, "term", console=Console(file=buf, width=100, force_terminal=False))

    # Run first /parallel task: its cost must appear in both chat.spent and task.spent.
    assert chat.handle("/parallel first paid task") is True
    t2 = chat.tasks.tasks[2]
    assert_returns_within(lambda: t2.thread.join(timeout=5.0), 5.0)
    assert t2.status == "done"
    assert chat.spent["cost"] > 0
    assert t2.spent["cost"] > 0
    assert chat.spent["requests"] == 1

    # Now set a session budget already exhausted by chat.spent["cost"]: next /parallel task is stopped.
    chat.session_limit = chat.spent["cost"]
    assert chat.handle("/parallel over budget task") is True
    t3 = chat.tasks.tasks[3]
    assert_returns_within(lambda: t3.thread.join(timeout=5.0), 5.0)
    assert t3.status == "error"
    assert "budget" in _render_transcript(t3.transcript).lower()


def test_parallel_task_does_not_record_p_suffix_session(tmp_path, monkeypatch):
    """Background /parallel tasks must not record <session>-pN in .modulus/sessions/."""
    import io

    from rich.console import Console

    from modulus.core.resources.agent import Agent
    from modulus.core.resources.llm.messages import LLMResponse
    from modulus.core.resources.runtime.terminal.chat import TerminalChat
    from modulus.core.sessions import list_sessions
    from tests.fakes import ScriptedLLM
    from tests.faults import assert_returns_within

    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    llm = ScriptedLLM(LLMResponse(text="background ok"))
    dep = _make_dep(Agent("coder", llm=llm))
    buf = io.StringIO()
    chat = TerminalChat(dep, "term", console=Console(file=buf, width=100, force_terminal=False))

    assert chat.handle("/parallel background work") is True
    t2 = chat.tasks.tasks[2]
    assert_returns_within(lambda: t2.thread.join(timeout=5.0), 5.0)
    assert t2.status == "done"

    sessions = list_sessions(dep.deployment.name, str(tmp_path))
    assert sessions
    assert sessions[0]["id"] == chat.session_id
    assert all("-p" not in entry["id"] for entry in sessions)


def test_stopping_waiting_parallel_task_unblocks_worker_and_clears_question():
    """Stopping a /parallel task waiting on ask_user exits its worker and clears app._pending_question."""
    import io
    import time

    from rich.console import Console

    from modulus.core.resources.agent import Agent
    from modulus.core.resources.human import ask_user
    from modulus.core.resources.llm.messages import LLMResponse, ToolCall
    from modulus.core.resources.runtime.terminal.chat import TerminalChat
    from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp
    from modulus.core.resources.tool import Function
    from tests.fakes import ScriptedLLM
    from tests.faults import assert_returns_within

    def need_approval(action: str) -> str:
        """Ask for approval before running an action."""
        return ask_user(f"Approve {action}?", choices=["Yes", "No"])

    llm = ScriptedLLM(
        LLMResponse(
            text="",
            tool_calls=[ToolCall(id="c1", name="need_approval", arguments={"action": "deploy"})],
            stop_reason="tool_use",
        ),
        LLMResponse(text="done"),
    )
    dep = _make_dep(Agent("coder", llm=llm, tools={"need_approval": Function("need_approval", need_approval)}))
    buf = io.StringIO()
    chat = TerminalChat(dep, "term", console=Console(file=buf, width=100, force_terminal=False))

    app = ModulusTerminalApp.__new__(ModulusTerminalApp)
    app.chat = chat
    app._main_thread_id = threading.get_ident()
    app._question_lock = threading.Lock()
    app._question_buf = ""
    app._transcript_gen = 0
    app._refresh_bottom = lambda: None
    app.post_message = lambda _msg: None
    app.write_transcript_only = lambda _r, gen=None: None
    chat._textual_app = app

    assert chat.handle("/parallel deploy release") is True
    t2 = chat.tasks.tasks[2]

    def wait_for_question():
        while not t2.questions:
            time.sleep(0.01)

    assert_returns_within(wait_for_question, 5.0)
    assert app._pending_question is None
    assert chat.tasks.snapshot()[1]["questions_waiting"] == 1
    chat.tasks.focus(t2.id)
    assert app._pending_question is not None

    assert chat.tasks.stop(t2.id) is True
    assert_returns_within(lambda: t2.thread.join(timeout=5.0), 5.0)
    assert not t2.thread.is_alive()
    assert not t2.questions
    assert app._pending_question is None


def test_background_parallel_task_does_not_overwrite_terminal_reports():
    """Unfocused /parallel tasks must not emit OSC 7501 status reports."""
    import io

    from rich.console import Console

    from modulus.core.resources.agent import Agent
    from modulus.core.resources.llm.messages import LLMResponse
    from modulus.core.resources.runtime.terminal.chat import TerminalChat
    from tests.fakes import ScriptedLLM
    from tests.faults import assert_returns_within

    llm = ScriptedLLM(LLMResponse(text="background done"))
    dep = _make_dep(Agent("coder", llm=llm))
    buf = io.StringIO()
    chat = TerminalChat(dep, "term", console=Console(file=buf, width=100, force_terminal=False))

    recorded: list[tuple[str, str]] = []
    chat.reports.status = lambda state, text="", force=False: recorded.append((state, text))

    assert chat.handle("/parallel quiet background") is True
    t2 = chat.tasks.tasks[2]
    assert_returns_within(lambda: t2.thread.join(timeout=5.0), 5.0)
    assert t2.status == "done"
    assert recorded == []


def _render_transcript(items: list) -> str:
    import io

    from rich.console import Console

    buf = io.StringIO()
    con = Console(file=buf, width=100, force_terminal=False)
    for item in items:
        con.print(item)
    return buf.getvalue()


def test_session_resume_restores_all_tasks_titles_and_transcripts(tmp_path, monkeypatch):
    """Resuming a session restores tasks 1..3 with their ids, titles, session ids, and transcripts."""
    import io
    import time

    from rich.console import Console

    from modulus.core.resources.agent import Agent
    from modulus.core.resources.llm.messages import LLMResponse
    from modulus.core.resources.memory.conversation import LocalConversationMemory
    from modulus.core.resources.memory.memory import Turn
    from modulus.core.resources.runtime.terminal.chat import TerminalChat
    from modulus.core.sessions import list_sessions, session_for
    from tests.fakes import ScriptedLLM

    monkeypatch.setenv("MODULUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path / "ws"))

    mem_dir = tmp_path / "mem"
    mem1 = LocalConversationMemory("conv", shared=True, path=str(mem_dir))
    dep1 = _make_dep(Agent("coder", llm=ScriptedLLM(LLMResponse(text="reply one"), LLMResponse(text="reply two"))))
    dep1.deployment.memories = {"coder": {"conv": mem1}}

    chat1 = TerminalChat(dep1, "term", session_id="sess-step8", console=Console(file=io.StringIO(), width=100))
    # Task 1 runs a turn
    chat1.tasks.tasks[1].title = "first task"
    mem1.append("sess-step8", "coder", Turn(user="hello task 1", reply="reply from task 1", at=time.time()))
    # Task 2 has a -p2 session id and a turn in conversation memory
    t2 = chat1.tasks.new("second task")
    assert t2.id == 2 and t2.session_id == "sess-step8-p2"
    mem1.append(t2.session_id, "coder", Turn(user="hello task 2", reply="reply from task 2", at=time.time()))
    # Task 3 is an idle/empty task with a custom title
    assert chat1.handle("/task new empty third task") is True
    assert 3 in chat1.tasks.tasks

    # Only chat1's session id is recorded as the folder's last session; tasks live inside that entry.
    ws = str(tmp_path / "ws")
    assert session_for(dep1.deployment.name, ws, carry_on=True) == "sess-step8"
    entries = list_sessions(dep1.deployment.name, ws)
    assert [e["id"] for e in entries] == ["sess-step8"]
    assert [t["id"] for t in entries[0]["tasks"]] == [1, 2, 3]

    # Resume in a brand new TerminalChat with a fresh memory instance pointing at the same disk dir
    mem2 = LocalConversationMemory("conv", shared=True, path=str(mem_dir))
    dep2 = _make_dep(Agent("coder", llm=ScriptedLLM()))
    dep2.deployment.memories = {"coder": {"conv": mem2}}
    chat2 = TerminalChat(dep2, "term", session_id="sess-step8", console=Console(file=io.StringIO(), width=100))
    chat2._restore_tasks()

    assert sorted(chat2.tasks.tasks.keys()) == [1, 2, 3]
    assert chat2.tasks.tasks[1].title == "first task"
    assert chat2.tasks.tasks[1].session_id == "sess-step8"
    assert chat2.tasks.tasks[2].title == "second task"
    assert chat2.tasks.tasks[2].session_id == "sess-step8-p2"
    assert chat2.tasks.tasks[3].title == "empty third task"
    assert chat2.tasks.tasks[3].session_id == "sess-step8-p3"

    t1_text = _render_transcript(chat2.tasks.tasks[1].transcript)
    assert "hello task 1" in t1_text and "reply from task 1" in t1_text
    t2_text = _render_transcript(chat2.tasks.tasks[2].transcript)
    assert "hello task 2" in t2_text and "reply from task 2" in t2_text
    assert chat2.tasks.tasks[3].transcript == []


def test_session_resume_handles_legacy_entries_and_pre_step8_parallel_runs(tmp_path, monkeypatch):
    """Old session entries without a task list restore task 1, plus any -pN runs from run_store."""
    import io

    from rich.console import Console

    from modulus.core.resources.agent import Agent
    from modulus.core.resources.runtime.terminal.chat import TerminalChat
    from modulus.core.sessions import record_session
    from tests.fakes import ScriptedLLM

    monkeypatch.setenv("MODULUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path / "ws"))

    dep = _make_dep(Agent("coder", llm=ScriptedLLM()))
    store = dep.deployment.run_store

    # Write a legacy session entry (no tasks key)
    record_session(dep.deployment.name, str(tmp_path / "ws"), "legacy-sess", snippet="old chat")

    # Add a pre-Step-8 completed -p2 run record
    rec = store.create("run-legacy-p2", "term", "legacy parallel prompt", "legacy-sess-p2")
    rec.finish(output="legacy parallel answer", cost=0.0, trace=[])

    chat = TerminalChat(dep, "term", session_id="legacy-sess", console=Console(file=io.StringIO(), width=100))
    chat._restore_tasks()

    assert sorted(chat.tasks.tasks.keys()) == [1, 2]
    assert chat.tasks.tasks[2].session_id == "legacy-sess-p2"
    assert chat.tasks.tasks[2].status == "done"
    t2_text = _render_transcript(chat.tasks.tasks[2].transcript)
    assert "legacy parallel prompt" in t2_text and "legacy parallel answer" in t2_text


def test_resumed_unfinished_task_2_can_ask_question_and_get_answer(tmp_path, monkeypatch):
    """An unfinished task 2 resumed via _restore_parallel_runs gets its asker and can ask/receive answers."""
    import io

    from rich.console import Console

    from modulus.core.resources.agent import Agent
    from modulus.core.resources.human import ask_user, drain_interjections
    from modulus.core.resources.runtime.terminal.chat import TerminalChat
    from tests.fakes import ScriptedLLM
    from tests.faults import assert_returns_within

    monkeypatch.setenv("MODULUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path / "ws"))

    dep = _make_dep(Agent("coder", llm=ScriptedLLM()))
    store = dep.deployment.run_store

    rec = store.create("run-ask-p2", "term", "unfinished background job", "sess-ask-p2")
    rec.data["status"] = "interrupted"
    rec.save()

    steering_active: list[bool] = []

    def fake_resume(run_id, on_event=None, event=None):
        steering_active.append(drain_interjections() == [])
        ans = ask_user("Approve resumed step?", ["yes", "no"])
        if event is not None:
            event.response = f"resumed with {ans}"
        return f"resumed with {ans}"

    dep.deployment.resume = fake_resume

    chat = TerminalChat(dep, "term", session_id="sess-ask", console=Console(file=io.StringIO(), width=100))
    pending: list[dict] = []
    ready = threading.Event()

    class _FakeApp:
        def request_user_answer(self, asked: dict, task_id: int | None = None) -> None:
            pending.append(asked)
            ready.set()

    chat._textual_app = _FakeApp()
    chat._restore_tasks()

    assert 2 in chat.tasks.tasks
    t2 = chat.tasks.tasks[2]
    assert_returns_within(lambda: ready.wait(timeout=5.0), 5.0)
    assert len(pending) == 1
    assert pending[0]["question"] == "Approve resumed step?"
    assert pending[0]["task_id"] == 2
    assert t2.status == "waiting"

    # Answer the question and verify task 2 completes with the answer
    pending[0]["answer"] = "yes"
    pending[0]["done"].set()
    assert_returns_within(lambda: t2.thread.join(timeout=5.0), 5.0)
    assert t2.status == "done"
    assert t2.result == "resumed with yes"
    assert steering_active == [True]


def test_restored_finished_task_elapsed_shows_real_duration_or_omits_time(tmp_path, monkeypatch):
    """Restored finished tasks show their real elapsed time from the run record, or omit time instead of 0s."""
    from io import StringIO

    from rich.console import Console

    from modulus.core.resources.runtime.terminal.activity import Activity
    from modulus.core.resources.runtime.terminal.chat import TerminalChat
    from modulus.core.runs import RunStore
    from modulus.core.sessions import record_session

    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    monkeypatch.setenv("MODULUS_HOME", str(tmp_path / "home"))

    store = RunStore(tmp_path, "coder")
    base_sid = "sess-elapsed"
    record_session(
        "coder",
        str(tmp_path),
        base_sid,
        "main",
        tasks=[
            {"id": 1, "session_id": base_sid, "title": "main"},
            {"id": 2, "session_id": f"{base_sid}-p2", "title": "twelve sec task"},
            {"id": 3, "session_id": f"{base_sid}-p3", "title": "zero sec task"},
        ],
    )

    # Task 2: finished in 12s
    r2 = store.create("run-elapsed-2", "chat", "twelve sec task", f"{base_sid}-p2")
    r2.set(status="done", output="ok 2", started=1000.0, finished=1012.0, updated=1012.0)

    # Task 3: finished with no duration (started == finished)
    r3 = store.create("run-elapsed-3", "chat", "zero sec task", f"{base_sid}-p3")
    r3.set(status="done", output="ok 3", started=1000.0, finished=1000.0, updated=1000.0)

    class _Dep:
        name = "coder"
        run_store = store

        def new_event(self, node):
            return SimpleNamespace(cancel=threading.Event(), max_cost=None, error=None, response=None)

    chat = TerminalChat(SimpleNamespace(deployment=_Dep()), node="chat")
    chat.session_id = base_sid
    chat.tasks.tasks[1].session_id = base_sid
    chat._restore_tasks()

    t2 = chat.tasks.tasks[2]
    t3 = chat.tasks.tasks[3]
    assert t2.status == "done"
    assert t2.elapsed == 12.0
    assert t3.status == "done"
    assert t3.elapsed is None

    buf = StringIO()
    con = Console(file=buf, width=100, force_terminal=False, color_system=None)
    act = Activity(con)
    for part in act._render_input_chrome(
        ("", [], None, {"tasks": chat.tasks.snapshot(), "focused_task": 1})
    ):
        con.print(part)
    rendered = buf.getvalue()
    assert "[done 12s]" in rendered
    assert "[done] " in rendered
    assert "[done 0s]" not in rendered


def test_queued_message_runs_when_queued_just_as_worker_finishes(tmp_path, monkeypatch):
    from collections import deque

    from modulus.core.resources.runtime.terminal.chat import TerminalChat
    from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp
    from modulus.core.runs import RunStore

    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    monkeypatch.setenv("MODULUS_HOME", str(tmp_path / "home"))

    store = RunStore(tmp_path, "coder")

    class _Dep:
        name = "coder"
        run_store = store

        def new_event(self, node):
            return SimpleNamespace(cancel=threading.Event(), max_cost=None, error=None, response=None)

    handled: list[str] = []
    done_event = threading.Event()

    chat = TerminalChat(SimpleNamespace(deployment=_Dep()), node="chat")

    def _fake_handle(msg, task=None):
        handled.append(msg)
        if len(handled) >= 2:
            done_event.set()
        return True

    chat.handle = _fake_handle
    app = ModulusTerminalApp(chat)
    app.write_transcript = lambda *a, **kw: None
    app._refresh_bottom = lambda *a, **kw: None
    app.post_message = lambda *a, **kw: None

    task = chat.tasks.current

    # Simulate a message being queued right after the drain loop sees an empty
    # queue, just before finally clears _busy_tasks.
    class _RacyDeque(deque):
        def __init__(self):
            super().__init__()
            self._injected = False

        def __bool__(self):
            if not self._injected and len(handled) == 1:
                self._injected = True
                self.append("second")
                return False
            return len(self) > 0

    task.queued = _RacyDeque()
    app._dispatch_text("first", task=task)

    assert done_event.wait(timeout=2.0), f"queued message never ran; handled={handled}, queued={list(task.queued)}"
    assert handled == ["first", "second"]
    assert list(task.queued) == []


def test_idle_enter_runs_queued_message_for_idle_task(tmp_path, monkeypatch):
    from modulus.core.resources.runtime.terminal.chat import TerminalChat
    from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp
    from modulus.core.runs import RunStore

    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    monkeypatch.setenv("MODULUS_HOME", str(tmp_path / "home"))

    store = RunStore(tmp_path, "coder")

    class _Dep:
        name = "coder"
        run_store = store

        def new_event(self, node):
            return SimpleNamespace(cancel=threading.Event(), max_cost=None, error=None, response=None)

    handled: list[str] = []
    done_event = threading.Event()

    chat = TerminalChat(SimpleNamespace(deployment=_Dep()), node="chat")

    def _fake_handle(msg, task=None):
        handled.append(msg)
        done_event.set()
        return True

    chat.handle = _fake_handle
    app = ModulusTerminalApp(chat)
    app.write_transcript = lambda *a, **kw: None
    app._refresh_bottom = lambda *a, **kw: None
    app.post_message = lambda *a, **kw: None

    task = chat.tasks.current
    task.queued.append("queued-while-idle")
    chat._draft = ""

    app._handle_idle_enter()

    assert done_event.wait(timeout=2.0), f"queued message never ran; handled={handled}, queued={list(task.queued)}"
    assert handled == ["queued-while-idle"]
    assert list(task.queued) == []




def _restorable_chat(tmp_path, monkeypatch, tasks: list[dict]):
    from modulus.core.resources.runtime.terminal.chat import TerminalChat
    from modulus.core.runs import RunStore
    from modulus.core.sessions import record_session

    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    monkeypatch.setenv("MODULUS_HOME", str(tmp_path / "home"))
    store = RunStore(tmp_path, "coder")
    record_session("coder", str(tmp_path), "sess", "main", tasks=tasks)

    class _Dep:
        name = "coder"
        run_store = store

        def new_event(self, node):
            return SimpleNamespace(cancel=threading.Event(), max_cost=None, error=None, response=None)

    chat = TerminalChat(SimpleNamespace(deployment=_Dep()), node="chat")
    chat.session_id = "sess"
    chat.tasks.tasks[1].session_id = "sess"
    return chat, store


def test_a_dismissed_task_stays_dismissed_when_the_session_is_resumed(tmp_path, monkeypatch):
    """Dismissing task 2 drops it from the saved list; its finished runs must not bring it back on --resume."""
    chat, store = _restorable_chat(tmp_path, monkeypatch, [{"id": 1, "session_id": "sess", "title": "main"}])
    store.create("run-1", "chat", "first", "sess").set(status="done", output="one", started=1000.0, finished=1001.0)
    store.create("run-2", "chat", "dismissed one", "sess-p2").set(status="done", output="two", started=1002.0,
                                                                  finished=1003.0)
    store.create("run-3", "chat", "never saved", "sess-p3").set(status="interrupted", started=1004.0)

    chat._restore_tasks()

    assert 2 not in chat.tasks.tasks
    # An unfinished run still comes back, to be carried on
    assert 3 in chat.tasks.tasks
    # and a new task doesn't reuse the dismissed task's number, or its conversation
    assert chat.tasks.next_id > 3


def test_the_focused_task_gets_its_history_back_after_the_banner(tmp_path, monkeypatch):
    """The banner is printed into task 1's transcript first; task 1's earlier requests must still be restored."""
    from rich.text import Text

    from modulus.core.resources.runtime.terminal.task import _TaskConsole

    chat, store = _restorable_chat(tmp_path, monkeypatch, [{"id": 1, "session_id": "sess", "title": "main"},
                                                          {"id": 2, "session_id": "sess-p2", "title": "other"}])
    store.create("run-1", "chat", "what is new", "sess").set(status="done", output="here is what is new",
                                                              started=1000.0, finished=1001.0, cost=0.5)
    store.create("run-2", "chat", "other question", "sess-p2").set(status="done", output="other answer",
                                                                   started=1002.0, finished=1003.0, cost=0.25)
    _TaskConsole(chat, chat.tasks.tasks[1]).print(Text("Code banner"))

    chat._restore_tasks()

    t1 = _render_transcript(chat.tasks.tasks[1].transcript)
    assert "Code banner" in t1 and "what is new" in t1 and "here is what is new" in t1
    assert t1.index("Code banner") < t1.index("what is new")
    assert "other answer" in _render_transcript(chat.tasks.tasks[2].transcript)
    # Restoring again (another /sessions switch) doesn't draw the history twice
    chat._restore_tasks()
    assert _render_transcript(chat.tasks.tasks[1].transcript).count("here is what is new") == 1


def test_a_finished_task_shows_what_it_cost_in_the_task_list(tmp_path, monkeypatch):
    """The reply's footer scrolls away; the task's row keeps its cost, also after a resume."""
    from io import StringIO

    from rich.console import Console

    from modulus.core.resources.runtime.terminal.activity import Activity

    chat, store = _restorable_chat(tmp_path, monkeypatch, [{"id": 1, "session_id": "sess", "title": "main"},
                                                          {"id": 2, "session_id": "sess-p2", "title": "other"}])
    store.create("run-1", "chat", "a", "sess").set(status="done", output="x", started=1000.0, finished=1012.0, cost=1.5)
    store.create("run-1b", "chat", "b", "sess").set(status="done", output="y", started=1020.0, finished=1030.0,
                                                     cost=0.75)
    store.create("run-2", "chat", "c", "sess-p2").set(status="done", output="z", started=1002.0, finished=1003.0)

    chat._restore_tasks()

    buf = StringIO()
    con = Console(file=buf, width=100, force_terminal=False, color_system=None)
    for part in Activity(con)._render_input_chrome(("", [], None, {"tasks": chat.tasks.snapshot(), "focused_task": 1})):
        con.print(part)
    rendered = buf.getvalue()
    assert "[done 10s · $2.25]" in rendered
    # Nothing known, nothing shown
    assert "[done 1s]" in rendered
