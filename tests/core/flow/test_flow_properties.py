# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Property-based tests for the flow engine (parsing, scheduling, error handling, cancellation)."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from typing import Any

from hypothesis import example, given, settings
from hypothesis import strategies as st

from modulus.core.models.flow import EXIT, FlowConfig, StepConfig
from modulus.core.parser import TomlParser
from modulus.core.resources.agent import Agent
from modulus.core.resources.flow import Flow, FlowError
from modulus.core.resources.llm import LLM, LLMResponse
from modulus.core.resources.memory import LocalConversationMemory
from tests.support.faults import assert_returns_within, cancel_after


@dataclass(frozen=True)
class _StepSpec:
    name: str
    behavior: str  # "json", "raise", "wait", "delay"
    ok: bool
    delay_ms: int
    retries: int
    next_edges: tuple[tuple[str, str | None], ...]  # (target, json_cond_or_None)
    on_error: str | None


@dataclass(frozen=True)
class _FlowSpec:
    steps: tuple[_StepSpec, ...]
    max_rounds: int
    loop_edge: tuple[str, str] | None  # (from_step, to_step)


@st.composite
def flow_specs(draw: st.DrawFn) -> _FlowSpec:
    n = draw(st.integers(min_value=1, max_value=8))
    names = [f"s{i}" for i in range(n)]
    max_rounds = draw(st.integers(min_value=1, max_value=3))

    # Build forward DAG edges
    edges: dict[int, list[tuple[str, str | None]]] = {i: [] for i in range(n)}
    for i in range(n):
        for j in range(i + 1, n):
            if draw(st.booleans()):
                cond = draw(st.sampled_from([None, None, "ok"]))
                edges[i].append((names[j], cond))

    # Optionally add one loop-back edge
    loop_edge: tuple[str, str] | None = None
    if n >= 2 and draw(st.booleans()):
        hi = draw(st.integers(min_value=1, max_value=n - 1))
        lo = draw(st.integers(min_value=0, max_value=hi - 1))
        loop_edge = (names[hi], names[lo])
        if not any(t == names[lo] for t, _ in edges[hi]):
            cond = draw(st.sampled_from([None, "ok"]))
            edges[hi].append((names[lo], cond))

    steps: list[_StepSpec] = []
    for i in range(n):
        behavior = draw(st.sampled_from(["json", "json", "raise", "wait", "delay"]))
        ok = draw(st.booleans())
        delay_ms = draw(st.integers(min_value=1, max_value=12))
        retries = draw(st.integers(min_value=0, max_value=2))
        on_error_choices: list[str | None] = [None, EXIT]
        if i + 1 < n:
            on_error_choices.append(names[i + 1])
        on_error = draw(st.sampled_from(on_error_choices))
        steps.append(
            _StepSpec(
                name=names[i],
                behavior=behavior,
                ok=ok,
                delay_ms=delay_ms,
                retries=retries,
                next_edges=tuple(edges[i]),
                on_error=on_error,
            )
        )

    return _FlowSpec(steps=tuple(steps), max_rounds=max_rounds, loop_edge=loop_edge)


def _render_flow_toml(spec: _FlowSpec) -> str:
    lines = [
        "[flow]",
        f"max_rounds = {spec.max_rounds}",
        'start = ["s0"]',
        "",
    ]
    for s in spec.steps:
        lines.append(f"[node.{s.name}]")
        lines.append('type = "function"')
        lines.append(f'function = "{s.name}"')
        if s.retries:
            lines.append(f"retries = {s.retries}")
            lines.append("retry_delay = 0.001")
        if s.on_error is not None:
            lines.append(f'on_error = "{s.on_error}"')
        if s.next_edges:
            rendered = []
            for target, cond in s.next_edges:
                if cond is None:
                    rendered.append(f'"{target}"')
                else:
                    rendered.append(f'{{ to = "{target}", if = {{ json = "{cond}" }} }}')
            lines.append(f"next = [{', '.join(rendered)}]")
        lines.append("")
    return "\n".join(lines)


class _FakeFunctionNodeType:
    def __init__(self, spec: _FlowSpec, lock: threading.Lock, events_log: list[tuple[str, str]]):
        self._by_name = {s.name: s for s in spec.steps}
        self._lock = lock
        self._events_log = events_log

    def run(self, input_text: str, params: dict[str, Any], ctx: Any) -> str:
        s = self._by_name[ctx.step]
        with self._lock:
            self._events_log.append(("start", s.name))
        if s.behavior == "raise":
            raise RuntimeError(f"boom in {s.name}")
        if s.behavior == "wait":
            ev = threading.Event()
            ev.wait(timeout=s.delay_ms / 1000.0)
        elif s.behavior == "delay":
            time.sleep(s.delay_ms / 1000.0)
        with self._lock:
            self._events_log.append(("end", s.name))
        return json.dumps({"ok": s.ok, "step": s.name})


class _SimpleNodeType:
    def __init__(self, fn):
        self._fn = fn

    def run(self, input_text: str, params: dict[str, Any], ctx: Any) -> str:
        return self._fn(input_text, params, ctx)


@settings(deadline=None)
@example(
    spec=_FlowSpec(
        steps=(
            _StepSpec(name="s0", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(("s2", None), ("s6", None)), on_error=None),
            _StepSpec(name="s1", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(), on_error=None),
            _StepSpec(name="s2", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(("s3", None),), on_error=None),
            _StepSpec(name="s3", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(("s6", None),), on_error=None),
            _StepSpec(name="s4", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(), on_error=None),
            _StepSpec(name="s5", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(), on_error=None),
            _StepSpec(name="s6", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(("s0", None),), on_error=None),
        ),
        max_rounds=2,
        loop_edge=("s6", "s0"),
    )
)
@example(
    spec=_FlowSpec(
        steps=(
            _StepSpec(name="s0", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(("s6", None),), on_error=None),
            _StepSpec(name="s1", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(), on_error=None),
            _StepSpec(name="s2", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(), on_error=None),
            _StepSpec(name="s3", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(("s4", None),), on_error=None),
            _StepSpec(name="s4", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(("s5", None), ("s6", None)), on_error=None),
            _StepSpec(name="s5", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(("s6", None),), on_error=None),
            _StepSpec(name="s6", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(("s3", None),), on_error=None),
        ),
        max_rounds=2,
        loop_edge=("s6", "s3"),
    )
)
@example(
    spec=_FlowSpec(
        steps=(
            _StepSpec(name="s0", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(("s1", None), ("s4", None)), on_error=None),
            _StepSpec(name="s1", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(("s3", None),), on_error=None),
            _StepSpec(name="s2", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(("s3", None), ("s4", None)), on_error=None),
            _StepSpec(name="s3", behavior="raise", ok=False, delay_ms=1, retries=0, next_edges=(("s5", None),), on_error="s4"),
            _StepSpec(name="s4", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(("s5", None),), on_error=None),
            _StepSpec(name="s5", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(("s2", None),), on_error=None),
        ),
        max_rounds=3,
        loop_edge=("s5", "s2"),
    )
)
@example(
    spec=_FlowSpec(
        steps=(
            _StepSpec(name="s0", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(("s2", None), ("s4", None)), on_error=None),
            _StepSpec(name="s1", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(), on_error=None),
            _StepSpec(name="s2", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(("s3", None), ("s4", None)), on_error=None),
            _StepSpec(name="s3", behavior="raise", ok=False, delay_ms=1, retries=0, next_edges=(), on_error="s4"),
            _StepSpec(name="s4", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(("s5", None),), on_error=None),
            _StepSpec(name="s5", behavior="json", ok=False, delay_ms=1, retries=0, next_edges=(("s2", None),), on_error=None),
        ),
        max_rounds=2,
        loop_edge=("s5", "s2"),
    )
)
@given(spec=flow_specs())
def test_flow_engine_properties(spec: _FlowSpec):
    toml_text = _render_flow_toml(spec)
    config = TomlParser().parse_flow_text("prop_flow", toml_text)

    lock = threading.Lock()
    events_log: list[tuple[str, str]] = []
    node_types: Any = {"function": _FakeFunctionNodeType(spec, lock, events_log)}
    flow = Flow(config, agents={}, node_types=node_types)

    err: FlowError | None = None
    result = None

    def run_flow():
        return flow.run("go")

    try:
        result = assert_returns_within(run_flow, 5.0)
    except FlowError as exc:
        err = exc

    trace = err.trace if err is not None else result.trace  # type: ignore[union-attr]
    by_name = {s.name: s for s in spec.steps}

    # 1. Rounds never exceed max_rounds, and each step appears in trace once per round it ran.
    counts: dict[str, int] = {}
    for entry in trace:
        step_name = entry.get("step")
        if step_name is None:
            continue
        counts[step_name] = counts.get(step_name, 0) + 1
        assert entry["round"] == counts[step_name]
        assert counts[step_name] <= spec.max_rounds

    # 2. No step runs before all of its join inputs have finished (in trace order).
    #    Every `from` source listed on a trace entry must have appeared earlier in the trace.
    seen_steps: set[str] = set()
    for entry in trace:
        step_name = entry.get("step")
        if step_name is None:
            continue
        for src in entry.get("from", []):
            if src != "input":
                assert src in seen_steps, f"{step_name} ran before predecessor {src}"
        seen_steps.add(step_name)

    # 3. Error handling invariants.
    if err is not None:
        assert err.step is not None
        assert err.step in str(err)
        failed_spec = by_name[err.step]
        assert failed_spec.on_error is None
        # Any step that completed in the same batch must still be present in err.trace.
        completed_in_log = {name for kind, name in events_log if kind == "end"}
        trace_steps = {entry.get("step") for entry in trace}
        assert completed_in_log <= trace_steps, (
            f"Completed steps {completed_in_log - trace_steps} missing from FlowError.trace"
        )
    else:
        for entry in trace:
            step_name = entry.get("step")
            if step_name is None or not entry.get("error"):
                continue
            failed_spec = by_name[step_name]
            assert failed_spec.on_error is not None
            if failed_spec.on_error == EXIT:
                assert entry.get("exit") is True
            else:
                assert (
                    failed_spec.on_error in entry.get("next", [])
                    or failed_spec.on_error in entry.get("dropped", [])
                )


class _DelayedLLM(LLM):
    def __init__(self, reply: str | Exception, delay: float):
        self._reply = reply
        self._delay = delay

    def get_model(self) -> str:
        return "delayed-fake"

    def chat(self, messages, system=None, tools=None, on_delta=None, timeout=None, cancel=None):
        deadline = time.monotonic() + self._delay
        while time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                raise RuntimeError("cancelled")
            time.sleep(min(0.005, max(0.0, deadline - time.monotonic())))
        if isinstance(self._reply, Exception):
            raise self._reply
        return LLMResponse(text=self._reply)


@settings(deadline=None, max_examples=50)
@example(fail_first=False, fail_delay_ms=0, ok_delay_ms=0)
@given(
    fail_first=st.booleans(),
    fail_delay_ms=st.integers(min_value=0, max_value=10),
    ok_delay_ms=st.integers(min_value=0, max_value=10),
)
def test_parallel_batch_failure_preserves_siblings_and_memories(
    fail_first: bool, fail_delay_ms: int, ok_delay_ms: int
):
    """When one step in a parallel batch fails without on_error, finished siblings stay in trace and save memory."""
    mem = LocalConversationMemory("conv")
    failing = Agent("failing", _DelayedLLM(RuntimeError("boom"), fail_delay_ms / 1000.0))
    sibling = Agent("sibling", _DelayedLLM("sibling ok", ok_delay_ms / 1000.0), memories=[mem])

    start = ["failing", "sibling"] if fail_first else ["sibling", "failing"]
    cfg = FlowConfig(
        "parallel_err",
        start=start,
        steps={
            "failing": StepConfig("failing", "failing"),
            "sibling": StepConfig("sibling", "sibling"),
        },
    )
    flow = Flow(cfg, agents={"failing": failing, "sibling": sibling})

    err: FlowError | None = None
    try:
        assert_returns_within(lambda: flow.run("hi", session_id="s1"), 5.0)
    except FlowError as exc:
        err = exc

    assert err is not None
    assert err.step == "failing"
    assert "failing" in str(err)
    trace_steps = [e["step"] for e in err.trace]
    assert "failing" in trace_steps
    assert "sibling" in trace_steps
    history = mem.history("s1", "sibling")
    assert len(history) == 1
    assert history[0].user == "hi"
    assert history[0].reply == "sibling ok"


@settings(deadline=None, max_examples=40)
@given(
    kind=st.sampled_from(["function", "agent", "subflow"]),
    delay_ms=st.integers(min_value=5, max_value=30),
    cancel_ms=st.integers(min_value=0, max_value=35),
)
def test_cancel_returns_within_bound(kind: str, delay_ms: int, cancel_ms: int):
    """Setting cancel at any moment returns within 250 ms + longest single fake delay."""
    delay_s = delay_ms / 1000.0
    cancel_s = cancel_ms / 1000.0
    cancel = threading.Event()

    if kind == "function":
        def run_fn(input_text: str, params: dict[str, Any], ctx: Any) -> str:
            time.sleep(delay_s)
            return "done"

        node_types: Any = {"function": _SimpleNodeType(run_fn)}
        cfg = FlowConfig("c_fn", steps={"a": StepConfig("a", type="function", timeout=1.0)})
        flow = Flow(cfg, agents={}, node_types=node_types)
    elif kind == "agent":
        agent = Agent("a", _DelayedLLM("done", delay_s))
        cfg = FlowConfig("c_agent", steps={"a": StepConfig("a", "a")})
        flow = Flow(cfg, agents={"a": agent})
    else:
        sub_agent = Agent("inner", _DelayedLLM("done", delay_s))
        sub_cfg = FlowConfig("sub", steps={"inner": StepConfig("inner", "inner")})
        sub_flow = Flow(sub_cfg, agents={"inner": sub_agent})
        cfg = FlowConfig("c_sub", steps={"a": StepConfig("a", type="flow", flow="sub")})
        flow = Flow(cfg, agents={}, flows={"sub": sub_flow})

    timer = cancel_after(cancel, cancel_s)
    started = time.monotonic()
    try:
        try:
            assert_returns_within(lambda: flow.run("go", cancel=cancel), 2.0)
        except FlowError as exc:
            assert exc.stopped is True
    finally:
        timer.cancel()
    elapsed = time.monotonic() - started
    assert elapsed <= 0.25 + delay_s + cancel_s
