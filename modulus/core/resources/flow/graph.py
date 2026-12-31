# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import os
import re
import threading
from collections.abc import Callable, Collection
from typing import Any

from modulus.core.models.flow import EXIT, ConditionConfig, EdgeConfig, FlowConfig, StepConfig
from modulus.core.nodes.text import as_text, json_path, loads_loose

# Condition functions by (path, file modification time), so an edited file is loaded again
_FUNCTIONS_MAX = 256
_functions: dict[tuple[str, float], Callable] = {}
_functions_lock = threading.Lock()


def _condition_function(path: str) -> Callable:
    from modulus.core.functions import load_function
    module = path.rsplit(".", 1)[0] + ".py"
    key = (path, os.path.getmtime(module) if os.path.isfile(module) else 0.0)
    with _functions_lock:
        fn = _functions.get(key)
    if fn is not None:
        return fn
    loaded = load_function(path)
    with _functions_lock:
        if len(_functions) >= _FUNCTIONS_MAX and key not in _functions:
            _functions.pop(next(iter(_functions)))
        return _functions.setdefault(key, loaded)


def _compare(actual: Any, op: str, expected: Any) -> bool:
    if op == "exists":
        return True
    if op in ("==", "!="):
        if isinstance(expected, (int, float)) and not isinstance(expected, bool):
            try:
                same = float(actual) == float(expected)
            except (TypeError, ValueError):
                same = False
        elif isinstance(expected, str) and isinstance(actual, str):
            same = actual.strip().lower() == expected.strip().lower()
        else:
            same = actual == expected
        return same if op == "==" else not same
    if op in (">", ">=", "<", "<="):
        try:
            a, b = float(actual), float(expected)
        except (TypeError, ValueError):
            return False
        return {">": a > b, ">=": a >= b, "<": a < b, "<=": a <= b}[op]
    if op == "contains":
        if isinstance(actual, list):
            return expected in actual
        return str(expected).lower() in as_text(actual).lower()
    if op == "in":
        return isinstance(expected, list) and actual in expected
    raise ValueError(f"unknown op '{op}'")


def condition_holds(condition: ConditionConfig, output: str, called: Collection[str] = ()) -> bool:
    """
    Whether a step's output passes a condition (every test in it must hold). `called` names the tools its agent
    called without an error.
    """
    results = []
    if condition.contains is not None:
        results.append(condition.contains.lower() in output.lower())
    if condition.regex is not None:
        results.append(re.search(condition.regex, output, re.IGNORECASE) is not None)
    if condition.json is not None:
        op = condition.op or ("==" if condition.value is not None else "exists")
        try:
            actual = json_path(loads_loose(output), condition.json)
            results.append(_compare(actual, op, condition.value))
        except (ValueError, KeyError):
            results.append(False)   # not JSON, or no such field
    if condition.function is not None:
        results.append(bool(_condition_function(condition.function)(output)))
    if condition.tool is not None:
        results.append(condition.tool in called)
    held = all(results)
    return not held if condition.negate else held


def starts_of(flow: FlowConfig) -> list[str]:
    """The steps the flow's input goes to: `start`, or every step nothing points to."""
    if flow.start:
        return list(flow.start)
    targets = {t for s in flow.steps.values() for t in edge_targets(s)} | {flow.on_max_rounds}
    return [name for name in flow.steps if name not in targets]


def edge_targets(step: StepConfig) -> list[str]:
    """Steps this one can pass its output (or its error) to (not @exit), in file order."""
    names = [e if isinstance(e, str) else e.to for e in step.next] + [r.to for r in step.routes] + ([step.on_error] if step.on_error else [])
    return [n for n in dict.fromkeys(names) if n != EXIT]


def take_edges(edges: list[EdgeConfig], output: str, called: Collection[str] = ()) -> tuple[list[str], list[str]]:
    """The steps `next` sends this output to, and the ones whose condition didn't hold (see condition_holds)."""
    taken, skipped = [], []
    matched = False
    for edge in edges:
        if edge.conditional and edge.condition is not None:
            if condition_holds(edge.condition, output, called):
                taken.append(edge.to)
                matched = True
            else:
                skipped.append(edge.to)
    for edge in edges:
        if edge.otherwise:
            (skipped if matched else taken).append(edge.to)
        elif not edge.conditional:
            taken.append(edge.to)
    order = [e.to for e in edges]
    return sorted(dict.fromkeys(taken), key=order.index), [s for s in dict.fromkeys(skipped) if s not in taken]


def back_edges(flow: FlowConfig, starts: list[str]) -> set[tuple[str, str]]:
    """
    Edges (from, to) that close a loop. First the edges that lead back nearer the start, to a step that
    leads here: in plan → [a, b] → gate, with gate sending a or b back, gate → a and gate → b close the
    loops and a → gate and b → gate stay forward, so the gate waits for both (a depth-first walk would
    decide by which branch it saw first). Any loop that's left closes where a depth-first walk meets it.
    """
    targets = {name: [t for t in edge_targets(step) if t in flow.steps] for name, step in flow.steps.items()}
    depth: dict[str, int] = {}
    layer = [name for name in starts if name in flow.steps]
    for name in layer:
        depth[name] = 0
    while layer:
        following = []
        for name in layer:
            for target in targets[name]:
                if target not in depth:
                    depth[target] = depth[name] + 1
                    following.append(target)
        layer = following

    def reaches(start: str, goal: str, skip: set[tuple[str, str]]) -> bool:
        seen, stack = {start}, [start]
        while stack:
            src = stack.pop()
            for target in targets[src]:
                if (src, target) in skip:
                    continue
                if target == goal:
                    return True
                if target not in seen:
                    seen.add(target)
                    stack.append(target)
        return False

    # Process edges leading closest to start first, skipping already-found back-edges so a forward
    # join edge (e.g. s3 -> s6 when s0 -> s6 and s6 -> s0) is not misclassified as a second loop.
    candidates = sorted(
        (
            (name, target)
            for name in targets
            for target in targets[name]
            if name in depth and target in depth and depth[target] < depth[name]
        ),
        key=lambda edge: (depth[edge[1]], depth[edge[0]]),
    )
    found: set[tuple[str, str]] = set()
    for name, target in candidates:
        if reaches(target, name, found):
            found.add((name, target))
    done: set[str] = set()
    on_path: set[str] = set()

    def visit(name: str) -> None:
        on_path.add(name)
        for target in targets[name]:
            if (name, target) in found:
                continue
            if target in on_path:
                found.add((name, target))
            elif target not in done:
                visit(target)
        on_path.discard(name)
        done.add(name)

    for name in [*starts, *flow.steps]:
        if name in flow.steps and name not in done:
            visit(name)
    return found


def forward_reach(flow: FlowConfig, loops: set[tuple[str, str]]) -> dict[str, set[str]]:
    """For each step, the steps it can reach without following a loop edge."""
    reach: dict[str, set[str]] = {}

    def visit(name: str) -> set[str]:
        if name in reach:
            return reach[name]
        reach[name] = set()
        result: set[str] = set()
        for target in edge_targets(flow.steps[name]):
            if target in flow.steps and (name, target) not in loops:
                result |= {target} | visit(target)
        reach[name] = result
        return result

    for name in flow.steps:
        visit(name)
    return reach
