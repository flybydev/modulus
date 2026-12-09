# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for the V8 fault-injection harness and concurrency fixes."""

import io
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from modulus.core.models.deployment import DeploymentConfig, NodeConfig
from modulus.core.resources.deployment import Deployment, Event
from modulus.core.resources.runtime.terminal_protocols import TerminalReports
from modulus.core.runs import RunRecord
from tests.faults import (
    FaultyLLM,
    FaultyNode,
    FaultyTool,
    assert_returns_within,
    cancel_after,
)


def test_assert_returns_within_success_and_error():
    assert assert_returns_within(lambda: 42, 1.0) == 42

    def boom():
        raise ValueError("expected")

    with pytest.raises(ValueError, match="expected"):
        assert_returns_within(boom, 1.0)


def test_assert_returns_within_reports_thread_stacks_on_hang():
    release = threading.Event()
    try:
        with pytest.raises(AssertionError) as exc_info:
            assert_returns_within(release.wait, 0.05)
        msg = str(exc_info.value)
        assert "assert_returns_within" in msg
        assert "release.wait" in msg or "wait" in msg
    finally:
        release.set()


def test_cancel_after_sets_event():
    ev = threading.Event()
    timer = cancel_after(ev, 0.02)
    try:
        assert assert_returns_within(lambda: ev.wait(timeout=1.0), 1.0) is True
    finally:
        timer.cancel()


def test_faulty_fakes_hang_raise_delay_and_malformed():
    release = threading.Event()
    llm = FaultyLLM("hi", hang=release)
    cancel_after(release, 0.02)
    resp = assert_returns_within(lambda: llm.chat([]), 1.0)
    assert resp.text == "hi"
    assert llm.started.is_set()

    with pytest.raises(RuntimeError, match="llm fail"):
        FaultyLLM(error=RuntimeError("llm fail")).chat([])

    bad = FaultyLLM(malformed=True).chat([])
    assert bad.stop_reason == "malformed"

    tool = FaultyTool(result="done", delay=0.01)
    t0 = time.monotonic()
    assert tool.as_tool().run({"text": "x"}) == "done"
    assert time.monotonic() - t0 >= 0.008

    with pytest.raises(RuntimeError, match="node fail"):
        FaultyNode(error=RuntimeError("node fail"))("in")


def test_terminal_reports_status_spawns_at_most_one_timer_thread():
    class FakeTTY(io.StringIO):
        def isatty(self) -> bool:
            return True

    reports = TerminalReports(stream=FakeTTY(), title="test")
    reports.on = True
    try:
        before = {t.ident for t in threading.enumerate()}
        reports.status("working", "step 0")
        for i in range(1, 100):
            reports.status("working", f"step {i}")
        new_timers = [
            t for t in threading.enumerate()
            if t.ident not in before and isinstance(t, threading.Timer) and t.is_alive()
        ]
        assert len(new_timers) <= 1
    finally:
        reports.clear_status()


def test_run_record_concurrent_saves_leave_valid_json(tmp_path):
    path = tmp_path / "run.json"
    record = RunRecord(path, {"id": "abc", "status": "running", "count": 0})
    errors: list[BaseException] = []
    barrier = threading.Barrier(10)

    def worker(idx: int) -> None:
        try:
            barrier.wait()
            for j in range(10):
                record.set(count=idx * 10 + j)
        except BaseException as exc:
            errors.append(exc)

    def run_all() -> None:
        with ThreadPoolExecutor(max_workers=10) as pool:
            futs = [pool.submit(worker, i) for i in range(10)]
            for f in futs:
                f.result()

    assert_returns_within(run_all, 5.0)
    assert errors == []
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["id"] == "abc"
    assert loaded["status"] == "running"


def test_deployment_file_node_concurrent_writes_lose_no_lines(tmp_path):
    out_file = tmp_path / "out.log"
    file_node = NodeConfig(
        name="log",
        type="file",
        params={"path": str(out_file), "append": True},
    )
    config = DeploymentConfig(name="dep", nodes={"log": file_node})
    dep = Deployment(config=config, flows={}, root=tmp_path)
    barrier = threading.Barrier(10)

    def worker(idx: int) -> None:
        barrier.wait()
        for j in range(20):
            ev = Event(origin="api")
            dep._receive(file_node, f"t{idx}-m{j}", ev, 0)

    def run_all() -> None:
        with ThreadPoolExecutor(max_workers=10) as pool:
            futs = [pool.submit(worker, i) for i in range(10)]
            for f in futs:
                f.result()

    assert_returns_within(run_all, 5.0)
    lines = out_file.read_text(encoding="utf-8").splitlines()
    expected = {f"t{idx}-m{j}" for idx in range(10) for j in range(20)}
    assert len(lines) == 200
    assert set(lines) == expected


def test_parallel_approval_questions_are_queued_not_lost():
    """Concurrent request_user_answer calls queue cleanly so neither caller hangs."""
    from types import SimpleNamespace

    from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp

    app = ModulusTerminalApp.__new__(ModulusTerminalApp)
    app._main_thread_id = threading.get_ident()
    app._pending_question = None
    app._question_queue = __import__("collections").deque()
    app._question_lock = threading.Lock()
    app._question_buf = ""
    app._refresh_bottom = lambda: None
    app.post_message = lambda _msg: None

    q1 = {"question": "Approve tool A?", "choices": ["yes", "no"], "answer": None, "done": threading.Event()}
    q2 = {"question": "Approve tool B?", "choices": ["yes", "no"], "answer": None, "done": threading.Event()}
    barrier = threading.Barrier(2)

    def ask_in_thread(q):
        barrier.wait()
        app.request_user_answer(q)
        assert q["done"].wait(timeout=3.0), f"Question lost: {q['question']}"

    def run_both():
        t1 = threading.Thread(target=ask_in_thread, args=(q1,))
        t2 = threading.Thread(target=ask_in_thread, args=(q2,))
        t1.start()
        t2.start()

        # Wait until both questions are registered (one pending, one queued).
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with app._question_lock:
                if app._pending_question is not None and len(app._question_queue) == 1:
                    break
            time.sleep(0.01)
        assert app._pending_question is not None
        assert len(app._question_queue) == 1

        app._resolve_pending_question("yes")
        assert app._pending_question is not None
        app._resolve_pending_question("no")
        assert app._pending_question is None
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        assert not t1.is_alive() and not t2.is_alive()

    assert_returns_within(run_both, 5.0)
    assert {q1["answer"], q2["answer"]} == {"yes", "no"}

    # _begin_quit also cancels pending and queued questions so blocked callers wake up immediately.
    q3 = {"question": "Still waiting?", "choices": None, "answer": None, "done": threading.Event()}
    q4 = {"question": "Queued too?", "choices": None, "answer": None, "done": threading.Event()}
    app.request_user_answer(q3)
    app.request_user_answer(q4)
    app._active_event = SimpleNamespace(cancel=threading.Event())
    app._user_quit = False
    exited = []
    app.exit = lambda val=None: exited.append(val)
    app._begin_quit()
    assert app._user_quit is True
    assert app._active_event.cancel.is_set()
    assert q3["done"].is_set() and q3.get("cancelled") is True
    assert q4["done"].is_set() and q4.get("cancelled") is True
    assert exited == [True]


def test_quit_does_not_hang_on_stuck_parallel_tool_thread():
    """Parallel tool calls run on daemon threads, so a stuck tool never hangs interpreter exit."""
    import subprocess
    import sys

    script = """
import threading
from modulus.core.resources.agent import Agent
from modulus.core.resources.llm import LLMResponse, ToolCall
from modulus.core.resources.tool import Function
from tests.fakes import ScriptedLLM

stuck = threading.Event()
def hang_forever() -> str:
    \"\"\"Block forever.\"\"\"
    stuck.wait()
    return "never"

def quick() -> str:
    \"\"\"Return fast.\"\"\"
    return "ok"

llm = ScriptedLLM(
    LLMResponse(text="", tool_calls=[ToolCall("1", "hang_forever", {}), ToolCall("2", "quick", {})]),
    LLMResponse(text="done"),
)
agent = Agent(
    "a",
    llm,
    tools={"hang_forever": Function("hang_forever", hang_forever), "quick": Function("quick", quick)},
    tool_timeout=0.05,
)
res = agent.message("go")
assert res == "done", repr(res)
"""
    proc = subprocess.run([sys.executable, "-c", script], timeout=5, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_condition_function_cache_thread_safe_and_bounded(tmp_path):
    """Concurrent _condition_function calls are synchronized and the cache stays bounded."""
    from concurrent.futures import ThreadPoolExecutor

    from modulus.core.resources.flow import graph as flow_graph

    fn_file = tmp_path / "cond.py"
    fn_file.write_text("def check(x):\n    return True\n", encoding="utf-8")
    mod_path = f"{tmp_path / 'cond'}.check"

    flow_graph._functions.clear()
    # Pre-fill near the cap to exercise eviction under concurrency.
    for i in range(flow_graph._FUNCTIONS_MAX):
        flow_graph._functions[(f"dummy_{i}", 0.0)] = lambda x: True

    barrier = threading.Barrier(8)

    def worker(_i):
        barrier.wait()
        fn = flow_graph._condition_function(mod_path)
        assert fn("anything") is True

    def run_all():
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(worker, i) for i in range(8)]
            for f in futs:
                f.result()

    assert_returns_within(run_all, 5.0)
    assert len(flow_graph._functions) <= flow_graph._FUNCTIONS_MAX
    flow_graph._functions.clear()
