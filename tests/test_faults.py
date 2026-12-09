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
