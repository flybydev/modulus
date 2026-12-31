# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for runtime invariants (modulus/core/invariants.py) and each invariant site."""

from __future__ import annotations

import pytest

from modulus.core import crash
from modulus.core.invariants import invariant, reset_warnings
from modulus.core.models.flow import FlowConfig, StepConfig
from modulus.core.resources.agent import Agent, Budget, Conversation
from modulus.core.resources.flow import Flow
from modulus.core.resources.llm.messages import Message, ToolCall, ToolResult
from modulus.core.runs import RunRecord
from tests.support.fakes import ScriptedLLM


def _run_both_modes(monkeypatch, tmp_path, capsys, trigger, expected_substr: str) -> None:
    """Verify that `trigger()` raises in strict mode and warns once + logs crash otherwise."""
    monkeypatch.setattr(crash, "crashes_dir", lambda project_root=None: tmp_path / "crashes")

    # 1. Strict mode (MODULUS_STRICT=1) raises AssertionError
    monkeypatch.setenv("MODULUS_STRICT", "1")
    with pytest.raises(AssertionError, match=expected_substr):
        trigger()

    # 2. Non-strict mode warns once per message and records in the crash log
    monkeypatch.delenv("MODULUS_STRICT", raising=False)
    reset_warnings()
    capsys.readouterr()

    trigger()
    first_err = capsys.readouterr().err
    assert "[modulus] warning: invariant failed:" in first_err
    assert expected_substr in first_err

    # Calling again with the same failing condition does not print a second warning
    trigger()
    second_err = capsys.readouterr().err
    assert second_err == ""

    crash_files = list((tmp_path / "crashes").glob("*.json"))
    assert len(crash_files) >= 1
    assert any(expected_substr in f.read_text() for f in crash_files)


def test_invariant_true_is_noop(capsys):
    invariant(True, "should never fire")
    assert capsys.readouterr().err == ""


def test_invariant_strict_and_nonstrict(monkeypatch, tmp_path, capsys):
    _run_both_modes(
        monkeypatch,
        tmp_path,
        capsys,
        lambda: invariant(False, "boom"),
        "boom",
    )


def test_invariant_dedupes_by_key_with_lazy_detail(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(crash, "crashes_dir", lambda project_root=None: tmp_path / "crashes")
    calls = 0

    def lazy_detail(val: str):
        def _make() -> str:
            nonlocal calls
            calls += 1
            return val
        return _make

    # Passing condition never evaluates detail
    invariant(True, "stable-key", lazy_detail("unused"))
    assert calls == 0

    # Strict mode evaluates detail and includes it in AssertionError
    monkeypatch.setenv("MODULUS_STRICT", "1")
    with pytest.raises(AssertionError, match="stable-key: first-detail"):
        invariant(False, "stable-key", lazy_detail("first-detail"))
    assert calls == 1

    # Non-strict mode dedupes on key even when detail changes: warns once and writes 1 crash log
    monkeypatch.delenv("MODULUS_STRICT", raising=False)
    reset_warnings()
    capsys.readouterr()

    invariant(False, "stable-key", lazy_detail("detail-A"))
    err1 = capsys.readouterr().err
    assert "stable-key: detail-A" in err1

    invariant(False, "stable-key", lazy_detail("detail-B"))
    err2 = capsys.readouterr().err
    assert err2 == ""

    crash_files = list((tmp_path / "crashes").glob("*.json"))
    assert len(crash_files) == 1
    assert "stable-key: detail-A" in crash_files[0].read_text()


class _FakeCheckpoint:
    def __init__(self, state):
        self._state = state

    def load(self):
        return self._state

    def save(self, state):
        self._state = state

    def agent(self, step):
        return None

    def carry(self, saved, budget, outermost):
        return ""


def test_flow_invariant_step_finishes_twice_in_one_round(monkeypatch, tmp_path, capsys):
    cfg = FlowConfig("dup", start=["a"], steps={"a": StepConfig("a", "a")})

    def trigger():
        flow = Flow(cfg, {"a": Agent("a", ScriptedLLM("ok"))})
        # Corrupted resume state: trace already recorded round 1 of 'a', but runs['a'] is 0
        state = {
            "pending": {"a": [["input", "go", False]]},
            "last_output": {},
            "runs": {},
            "loop_counts": {},
            "results": [],
            "trace": [{"step": "a", "round": 1, "output": "old"}],
            "gave_up": [],
        }
        flow.run("go", checkpoint=_FakeCheckpoint(state))

    _run_both_modes(monkeypatch, tmp_path, capsys, trigger, "finished twice in the same round")


def test_flow_invariant_join_runs_with_missing_input(monkeypatch, tmp_path, capsys):
    cfg = FlowConfig(
        "fan",
        start=["left", "right"],
        steps={
            "left": StepConfig("left", "a", next=["join"]),
            "right": StepConfig("right", "a", next=["join"]),
            "join": StepConfig("join", "a"),
        },
    )

    class BrokenJoinFlow(Flow):
        def _ready(self, pending):
            # Buggy scheduler: runs 'join' even though upstream 'left' is still pending
            if "join" in pending:
                return ["join"]
            return super()._ready(pending)

    def trigger():
        flow = BrokenJoinFlow(cfg, {"a": Agent("a", ScriptedLLM("L", "R", "J"))})
        state = {
            "pending": {
                "left": [["input", "go", False]],
                "join": [["right", "R", False]],
            },
            "last_output": {"right": "R"},
            "runs": {"right": 1},
            "loop_counts": {},
            "results": [["right", "R"]],
            "trace": [{"step": "right", "round": 1, "output": "R"}],
            "gave_up": [],
        }
        flow.run("go", checkpoint=_FakeCheckpoint(state))

    _run_both_modes(monkeypatch, tmp_path, capsys, trigger, "upstream step still pending")

    # Also catch a buggy scheduler returning an upstream step and join in the same parallel batch
    class SameBatchJoinFlow(Flow):
        def _ready(self, pending):
            if "left" in pending and "join" in pending:
                return ["left", "join"]
            return super()._ready(pending)

    def trigger_same_batch():
        flow = SameBatchJoinFlow(cfg, {"a": Agent("a", ScriptedLLM("L", "R", "J"))})
        # Start with left and join both pending (no checkpoint needed: right already fed join)
        cfg_direct = FlowConfig(
            "fan_batch",
            start=["left", "join"],
            steps={
                "left": StepConfig("left", "a", next=["join"]),
                "join": StepConfig("join", "a"),
            },
        )
        flow = SameBatchJoinFlow(cfg_direct, {"a": Agent("a", ScriptedLLM("L", "J"))})
        flow.run("go")

    _run_both_modes(monkeypatch, tmp_path, capsys, trigger_same_batch, "upstream step still pending")


def test_flow_invariant_rounds_exceed_max_rounds(monkeypatch, tmp_path, capsys):
    class ShiftingMaxRoundsConfig(FlowConfig):
        def __init__(self):
            super().__init__(
                "loop",
                start=["a"],
                steps={"a": StepConfig("a", "a", next=["a"])},
                max_rounds=2,
            )
            self._reads = 0

        @property
        def max_rounds(self) -> int:
            self._reads += 1
            # First read (the guard) sees 5; second read (the invariant) sees 1
            return 5 if self._reads % 2 == 1 else 1

        @max_rounds.setter
        def max_rounds(self, value: int) -> None:
            pass

    def trigger():
        cfg = ShiftingMaxRoundsConfig()
        flow = Flow(cfg, {"a": Agent("a", ScriptedLLM("1", "2"))})
        flow.run("go")

    _run_both_modes(monkeypatch, tmp_path, capsys, trigger, "exceeded max_rounds")


def test_budget_invariant_negative_charge(monkeypatch, tmp_path, capsys):
    def trigger():
        b = Budget(limit=10.0)
        b.charge(-0.5)

    _run_both_modes(monkeypatch, tmp_path, capsys, trigger, "budget charge must not be negative")


def test_budget_invariant_parent_includes_child_spending(monkeypatch, tmp_path, capsys):
    def trigger():
        parent = Budget(limit=10.0)
        child = Budget(limit=5.0, parent=parent)
        child.spent = 2.0
        parent.spent = 0.0
        child.charge(0.5)

    _run_both_modes(monkeypatch, tmp_path, capsys, trigger, "parent budget spending")


def test_agent_loop_invariant_tool_call_results(monkeypatch, tmp_path, capsys):
    def trigger():
        bad_conv = Conversation(
            system="",
            messages=[
                Message(role="user", content="hi"),
                Message(role="assistant", tool_calls=[ToolCall(id="call_1", name="echo", arguments={})]),
                # Missing ToolResult for call_1 before the next model call
            ],
            start=0,
        )
        Agent("a", ScriptedLLM("ok")).message("continue", resume=bad_conv)

    _run_both_modes(monkeypatch, tmp_path, capsys, trigger, "do not have exactly one result each")

    # Properly paired tool calls pass cleanly through the agent loop
    monkeypatch.setenv("MODULUS_STRICT", "1")
    good_conv = Conversation(
        system="",
        messages=[
            Message(role="user", content="hi"),
            Message(role="assistant", tool_calls=[ToolCall(id="call_1", name="echo", arguments={})]),
            Message(role="tool", tool_results=[ToolResult(tool_call_id="call_1", name="echo", content="ok")]),
        ],
        start=0,
    )
    reply = Agent("a", ScriptedLLM("ok")).message("continue", resume=good_conv)
    assert reply == "ok"


def test_run_record_invariant_status_transitions(monkeypatch, tmp_path, capsys):
    def trigger():
        rec = RunRecord(tmp_path / "run.json", {"id": "r1", "status": "running", "pid": 0})
        rec.finish("done", 0.0, [])
        # 'done' is terminal: transitioning back to 'running' violates the invariant
        rec.set(status="running")

    _run_both_modes(monkeypatch, tmp_path, capsys, trigger, "invalid status transition")
