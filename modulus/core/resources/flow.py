# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Runs a flow: agents, nodes (http, function, template, ...) and other flows wired into a graph, with
branches, joins and loops.

Steps with `next` pass their output to every step listed whose condition holds: entries without
an `if` always, `if = {...}` entries when the output passes the test, and `else = true` entries
when none of the conditional ones did. Steps with `routes` pass it to exactly one: a route whose
condition holds, else the one the agent picked by ending its reply with "ROUTE: <label>", else a
fallback. A route to "@exit" ends the flow.

A step that fails is tried again `retries` times. If it still fails, its error goes to its
`on_error` step (or ends the flow, with "@exit"); a step without `on_error` fails the flow.

Edges that lead back to a step that's still upstream (found by a depth-first walk from the start
steps) are loops; each may be followed at most max_rounds - 1 times. The other edges form a DAG,
and a step only runs once no other pending step can still reach it through them, so a step that
several branches lead to waits for all of them. Steps that are ready together (none can still reach
another) run at the same time, each with its own copy of its agent, and their answers are passed on
in topological order, so the result doesn't depend on which finished first.

A `flow` step runs another flow of the project on what it receives, and its output is that flow's.
With an agent step whose routes lead to flow steps, an agent can choose which flow handles a request.
"""
import contextvars
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from modulus.core.models.flow import EXIT, ConditionConfig, EdgeConfig, FlowConfig, RouteConfig, StepConfig
from modulus.core.nodes import NodeContext, NodeError, NodeTypes, TemplateError
from modulus.core.nodes.text import as_text, json_path, loads_loose
from modulus.core.resources.agent import Agent, Budget, Conversation, Stopped

MAX_STEP_RUNS = 200
# Steps that may run at the same time in one flow
MAX_PARALLEL_STEPS = 8
# step_done events carry the start of the step's output, for watching a run
PREVIEW_CHARS = 300
# How deep flow steps may nest (a flow running a flow running a flow ...)
MAX_FLOW_DEPTH = 8
INPUT = "@input"
# "ROUTE: approved", also inside the Markdown models like to add (**ROUTE: approved**, `ROUTE: approved`)
ROUTE_LINE = re.compile(r"^[\s>*_`#-]*ROUTE\s*:\s*[*_`\"']*([A-Za-z0-9_-]+)[*_`\"'.]*\s*$", re.IGNORECASE | re.MULTILINE)


@dataclass
class FlowResult:
    output: str
    trace: List[Dict[str, Any]] = field(default_factory=list)


class FlowError(Exception):
    """A step failed and nothing handles its error (it has no `on_error`)."""

    def __init__(self, message: str, flow: str, step: Optional[str], trace: List[Dict[str, Any]],
                 stopped: bool = False):
        super().__init__(message)
        self.flow = flow
        self.step = step
        self.trace = trace
        self.stopped = stopped   # it didn't fail: someone stopped it


# Errors that explain themselves: shown as their message, without a traceback
EXPECTED_ERRORS = (NodeError, TemplateError, TimeoutError)


def error_text(error: BaseException) -> str:
    if isinstance(error, EXPECTED_ERRORS):
        return str(error)
    return f"{type(error).__name__}: {error}"


# ----------------------------
# Conditions
# ----------------------------

# Condition functions by (path, file modification time), so an edited file is loaded again
_functions: Dict[Tuple[str, float], Callable] = {}


def _condition_function(path: str) -> Callable:
    from modulus.core.build import load_function
    module = path.rsplit(".", 1)[0] + ".py"
    key = (path, os.path.getmtime(module) if os.path.isfile(module) else 0.0)
    if key not in _functions:
        _functions[key] = load_function(path)
    return _functions[key]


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


def condition_holds(condition: ConditionConfig, output: str) -> bool:
    """Whether a step's output passes a condition (every test in it must hold)."""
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
    held = all(results)
    return not held if condition.negate else held


def starts_of(flow: FlowConfig) -> List[str]:
    """The steps the flow's input goes to: `start`, or every step nothing points to."""
    if flow.start:
        return list(flow.start)
    targets = {t for s in flow.steps.values() for t in edge_targets(s)} | {flow.on_max_rounds}
    return [name for name in flow.steps if name not in targets]


def edge_targets(step: StepConfig) -> List[str]:
    """Steps this one can pass its output (or its error) to (not @exit), in file order."""
    names = [e.to for e in step.next] + [r.to for r in step.routes] + ([step.on_error] if step.on_error else [])
    return [n for n in dict.fromkeys(names) if n != EXIT]


def token_totals(turns: List[Dict[str, Any]], llm) -> Optional[Dict[str, Any]]:
    """A step's token use: all requests' input and output, and how full its context got."""
    counted = [t for t in turns if t.get("input_tokens") is not None]
    if not counted:
        return None
    context = llm.context_window() if hasattr(llm, "context_window") else None
    return {"input": sum(t["input_tokens"] for t in counted),
            "output": sum(t.get("output_tokens") or 0 for t in counted),
            "context_used": max(t["input_tokens"] for t in counted), "context": context}


def take_edges(edges: List[EdgeConfig], output: str) -> Tuple[List[str], List[str]]:
    """The steps `next` sends this output to, and the ones whose condition didn't hold."""
    taken, skipped = [], []
    matched = False
    for edge in edges:
        if edge.conditional:
            if condition_holds(edge.condition, output):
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


def back_edges(flow: FlowConfig, starts: List[str]) -> Set[Tuple[str, str]]:
    """
    Edges (from, to) that close a loop. First the edges that lead back nearer the start, to a step that
    leads here: in plan → [a, b] → gate, with gate sending a or b back, gate → a and gate → b close the
    loops and a → gate and b → gate stay forward, so the gate waits for both (a depth-first walk would
    decide by which branch it saw first). Any loop that's left closes where a depth-first walk meets it.
    """
    targets = {name: [t for t in edge_targets(step) if t in flow.steps] for name, step in flow.steps.items()}
    depth: Dict[str, int] = {}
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

    def reaches(start: str, goal: str) -> bool:
        seen, stack = {start}, [start]
        while stack:
            for target in targets[stack.pop()]:
                if target == goal:
                    return True
                if target not in seen:
                    seen.add(target)
                    stack.append(target)
        return False

    found: Set[Tuple[str, str]] = {(name, target) for name in targets for target in targets[name]
                                   if name in depth and target in depth and depth[target] < depth[name]
                                   and reaches(target, name)}
    done: Set[str] = set()
    on_path: Set[str] = set()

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


def forward_reach(flow: FlowConfig, loops: Set[Tuple[str, str]]) -> Dict[str, Set[str]]:
    """For each step, the steps it can reach without following a loop edge."""
    reach: Dict[str, Set[str]] = {}

    def visit(name: str) -> Set[str]:
        if name in reach:
            return reach[name]
        reach[name] = set()
        result: Set[str] = set()
        for target in edge_targets(flow.steps[name]):
            if target in flow.steps and (name, target) not in loops:
                result |= {target} | visit(target)
        reach[name] = result
        return result

    for name in flow.steps:
        visit(name)
    return reach


def route_prompt(routes: List[RouteConfig]) -> Optional[str]:
    """Instructions for picking a route, if any route is up to the agent."""
    choices = [r for r in routes if r.when]
    if not choices:
        return None
    lines = "\n".join(f"- {r.label}: {r.when}" for r in choices)
    return ("## What happens next\n\n"
            "After your answer, decide what should happen next. End your reply with one final line in "
            "exactly this form:\n\nROUTE: <label>\n\nwhere <label> is one of:\n" + lines)


def pick_route(routes: List[RouteConfig], reply: str) -> Tuple[RouteConfig, str, str]:
    """
    Returns the route taken, the reply without its ROUTE line, and how the route was chosen
    ("matched", "agent" or "fallback").
    """
    chosen = [m.group(1) for m in ROUTE_LINE.finditer(reply)]
    output = ROUTE_LINE.sub("", reply).strip() if chosen else reply.strip()

    for route in routes:
        if route.condition is not None and condition_holds(route.condition, output):
            return route, output, "matched"

    if chosen:
        by_label = {r.label.lower(): r for r in routes}
        route = by_label.get(chosen[-1].lower())
        if route is not None:
            return route, output, "agent"

    open_routes = [r for r in routes if not r.deterministic]
    return (open_routes or routes)[0], output, "fallback"


@dataclass
class Arrival:
    """Something a step receives: the flow's input, another step's output, or another step's error."""
    source: str
    text: str
    error: bool = False


_MERGE_THREAD_LOCK = threading.Lock()


@contextmanager
def _git_merge_lock(repo_root: str):
    """Serialize merges into `repo_root` across both threads and separate OS processes."""
    common = subprocess.run(
        ["git", "-C", repo_root, "rev-parse", "--git-common-dir"],
        capture_output=True, text=True,
    )
    lock_dir = Path(common.stdout.strip()) if common.returncode == 0 else Path(repo_root) / ".git"
    if not lock_dir.is_absolute():
        lock_dir = Path(repo_root) / lock_dir
    lock_path = lock_dir / "modulus-merge.lock"
    with _MERGE_THREAD_LOCK:
        try:
            import fcntl
        except ImportError:
            fcntl = None
        if fcntl is None:
            yield
            return
        lock_dir.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def merge_flow_branch(
    origin_workspace: str,
    origin_branch: str,
    branch: str,
    worktree: Optional[str] = None,
    delete_branch: bool = True,
) -> tuple[bool, str]:
    """
    Safely merge an isolated flow branch back into `origin_branch` in `origin_workspace`.

    Acquires a cross-process lock so concurrent sessions and /parallel tasks don't race on
    .git/index.lock. If `origin_workspace` has uncommitted changes, temporarily stashes them
    around the merge and restores them afterwards; if the stash pop or merge conflicts, rolls
    back cleanly and leaves `branch` intact for manual resolution. When `delete_branch` is True,
    deletes `branch` after a successful merge.
    """
    with _git_merge_lock(origin_workspace):
        cur = subprocess.run(
            ["git", "-C", origin_workspace, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True,
        )
        current_branch = cur.stdout.strip() if cur.returncode == 0 else ""
        if origin_branch and origin_branch != "HEAD" and current_branch != origin_branch:
            return (
                False,
                f"Origin checkout ({origin_workspace}) is on '{current_branch}', not '{origin_branch}'. "
                f"Kept branch {branch}.",
            )

        head = subprocess.run(
            ["git", "-C", origin_workspace, "rev-parse", "HEAD"],
            capture_output=True, text=True,
        )
        pre_merge_head = head.stdout.strip() if head.returncode == 0 else ""

        status = subprocess.run(
            ["git", "-C", origin_workspace, "status", "--porcelain"],
            capture_output=True, text=True,
        )
        stashed = False
        if status.returncode == 0 and status.stdout.strip():
            before_stash = subprocess.run(
                ["git", "-C", origin_workspace, "rev-parse", "--verify", "-q", "refs/stash"],
                capture_output=True, text=True,
            ).stdout.strip()
            stash = subprocess.run(
                ["git", "-C", origin_workspace, "stash", "push", "--include-untracked",
                 "-m", f"modulus-auto-stash-{branch}"],
                capture_output=True, text=True,
            )
            if stash.returncode != 0:
                err = (stash.stderr or stash.stdout).strip()
                return (
                    False,
                    f"Could not stash uncommitted changes in {origin_workspace}: {err}. Kept branch {branch}.",
                )
            after_stash = subprocess.run(
                ["git", "-C", origin_workspace, "rev-parse", "--verify", "-q", "refs/stash"],
                capture_output=True, text=True,
            ).stdout.strip()
            stashed = bool(after_stash and after_stash != before_stash)

        merge = subprocess.run(
            ["git", "-C", origin_workspace, "merge", "--no-edit", branch],
            capture_output=True, text=True,
        )
        if merge.returncode != 0:
            err = (merge.stderr or merge.stdout).strip()
            subprocess.run(["git", "-C", origin_workspace, "merge", "--abort"], capture_output=True)
            if stashed:
                subprocess.run(["git", "-C", origin_workspace, "stash", "pop"], capture_output=True)
            return (
                False,
                f"Merge conflict merging {branch} into {origin_branch}: {err}. "
                f"Aborted merge and kept branch {branch}.",
            )

        if stashed:
            pop = subprocess.run(
                ["git", "-C", origin_workspace, "stash", "pop"],
                capture_output=True, text=True,
            )
            if pop.returncode != 0:
                if pre_merge_head:
                    subprocess.run(
                        ["git", "-C", origin_workspace, "reset", "--hard", pre_merge_head],
                        capture_output=True,
                    )
                # Remove untracked files that the failed stash pop already unpacked so the
                # recovery stash pop doesn't abort with "already exists, no checkout".
                untracked = subprocess.run(
                    ["git", "-C", origin_workspace, "ls-tree", "-r", "-z", "--name-only", "stash@{0}^3"],
                    capture_output=True,
                )
                if untracked.returncode == 0 and untracked.stdout:
                    root_path = Path(origin_workspace).resolve()
                    for raw_name in untracked.stdout.split(b"\x00"):
                        if not raw_name:
                            continue
                        rel = Path(raw_name.decode("utf-8", errors="surrogateescape"))
                        if rel.is_absolute() or ".." in rel.parts:
                            continue
                        target = root_path / rel
                        parent = target.parent.resolve()
                        if parent != root_path and root_path not in parent.parents:
                            continue
                        if target.is_symlink() or (target.exists() and not target.is_dir()):
                            target.unlink(missing_ok=True)
                recovery = subprocess.run(
                    ["git", "-C", origin_workspace, "stash", "pop"],
                    capture_output=True, text=True,
                )
                if recovery.returncode == 0:
                    return (
                        False,
                        f"Uncommitted changes in {origin_workspace} conflict with {branch}. "
                        f"Restored your working tree and kept branch {branch}; merge it once those edits "
                        f"are committed or stashed.",
                    )
                return (
                    False,
                    f"Uncommitted changes in {origin_workspace} conflict with {branch}. "
                    f"Rolled back the merge and kept branch {branch}, but could not auto-pop stash@{{0}}; "
                    f"your uncommitted edits are preserved in `git stash list`.",
                )

        if delete_branch:
            if worktree:
                subprocess.run(["git", "-C", worktree, "checkout", "--detach"], capture_output=True)
            subprocess.run(["git", "-C", origin_workspace, "branch", "-d", branch], capture_output=True)
            return (True, f"Merged {branch} into {origin_branch} and deleted {branch}.")
        return (True, f"Merged {branch} into {origin_branch}.")


@contextmanager
def _flow_worktree(flow_name: str):
    """
    Run a flow in its own git worktree and branch so concurrent flow runs (or multiple terminal
    instances) don't collide on the working tree. Subagents with isolation = "worktree" inherit
    WORKSPACE_OVERRIDE and automatically branch from this flow's branch.
    """
    from modulus.core.resources.agent import ORIGIN_BRANCH, ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
    base = WORKSPACE_OVERRIDE.get() or os.environ.get("MODULUS_CWD") or os.getcwd()
    top = subprocess.run(["git", "-C", base, "rev-parse", "--show-toplevel"],
                         capture_output=True, text=True)
    if top.returncode != 0:
        yield
        return
    repo_root = top.stdout.strip()
    orig_br = subprocess.run(["git", "-C", repo_root, "rev-parse", "--abbrev-ref", "HEAD"],
                             capture_output=True, text=True)
    origin_branch = orig_br.stdout.strip() if orig_br.returncode == 0 else "HEAD"
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", flow_name).strip("-") or "flow"
    branch = f"modulus/{safe_name}-{secrets.token_hex(4)}"
    wt_dir = tempfile.mkdtemp(prefix=f"modulus-flow-{safe_name}-")
    add = subprocess.run(["git", "-C", repo_root, "worktree", "add", "-b", branch, wt_dir, "HEAD"],
                         capture_output=True, text=True)
    if add.returncode != 0:
        shutil.rmtree(wt_dir, ignore_errors=True)
        yield
        return
    tok_ws = WORKSPACE_OVERRIDE.set(wt_dir)
    tok_orig_ws = ORIGIN_WORKSPACE.set(repo_root)
    tok_orig_br = ORIGIN_BRANCH.set(origin_branch)
    try:
        yield
    finally:
        WORKSPACE_OVERRIDE.reset(tok_ws)
        ORIGIN_WORKSPACE.reset(tok_orig_ws)
        ORIGIN_BRANCH.reset(tok_orig_br)
        subprocess.run(["git", "-C", repo_root, "worktree", "remove", "--force", wt_dir],
                       capture_output=True)
        shutil.rmtree(wt_dir, ignore_errors=True)
        # Clean up the branch if it has no unmerged commits relative to the origin branch (or HEAD)
        ref = origin_branch if origin_branch else "HEAD"
        ahead = subprocess.run(
            ["git", "-C", repo_root, "rev-list", "--count", f"{ref}..{branch}"],
            capture_output=True, text=True,
        )
        if ahead.returncode == 0 and ahead.stdout.strip() == "0":
            subprocess.run(["git", "-C", repo_root, "branch", "-D", branch], capture_output=True)


class Flow:
    def __init__(self, config: FlowConfig, agents: Dict[str, Agent], node_types: Optional[NodeTypes] = None,
                 root: Path = Path("."), vars: Optional[Dict[str, Any]] = None,
                 flows: Optional[Dict[str, "Flow"]] = None):
        """
        `agents` maps the agent names the steps use to built agents; `node_types` has the node steps'
        types, and `flows` the flows that flow steps run (it may be filled in after this one is built).
        """
        self.name = config.name
        self.config = config
        self.agents = agents
        self.flows = flows if flows is not None else {}
        self.node_types = node_types or NodeTypes()
        self.root = root
        self.vars = vars or {}
        self.starts = starts_of(config)
        self.loops = back_edges(config, self.starts)
        self.reach = forward_reach(config, self.loops)
        order = self._topological_order()
        self.rank = {name: i for i, name in enumerate(order)}

    def _topological_order(self) -> List[str]:
        """Steps ordered so each comes after the steps that lead to it (loop edges aside)."""
        order: List[str] = []
        seen: Set[str] = set()

        def visit(name: str) -> None:
            if name in seen:
                return
            seen.add(name)
            # Visited back to front, so that after the final reversal siblings keep their file order
            for target in reversed(edge_targets(self.config.steps[name])):
                if target in self.config.steps and (name, target) not in self.loops:
                    visit(target)
            order.append(name)

        for name in reversed([*self.starts, *self.config.steps]):
            visit(name)
        return list(reversed(order))

    def agent_names(self, seen: Optional[Set[str]] = None) -> List[str]:
        """The agents the steps run, including the ones in flows that flow steps run."""
        seen = (seen or set()) | {self.name}
        names = []
        for step in self.config.steps.values():
            if step.is_agent:
                names.append(step.agent)
            elif step.is_flow and step.flow in self.flows and step.flow not in seen:
                names.extend(self.flows[step.flow].agent_names(seen))
        return list(dict.fromkeys(names))

    def run(self, input_text: str, session_id: Optional[str] = None, query: Optional[str] = None,
            on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
            cancel: Optional[threading.Event] = None, depth: int = 0, checkpoint=None,
            budget: Optional[Budget] = None, max_cost: Optional[float] = None) -> FlowResult:
        """
        Run the flow on `input_text`. `on_event` is called as it goes: {"event": "step"} when a
        step starts, "tool" when its agent calls a tool, "retry" when it failed and runs again,
        and "step_done" with where its answer (or error) went. Events from a flow that a flow step
        runs come through too, with "depth" set to how deeply it's nested.

        Raises FlowError when a step fails and has no `on_error`, or (with stopped=True) when
        `cancel` is set: the flow stops between steps, or inside an agent at its next token.

        With a `checkpoint` (modulus.core.runs), the flow's progress is saved before each step, and a flow
        that was stopped carries on from where it was: from the step that was running when it stopped.

        `max_cost` under [flow] limits what one run's model calls may cost, in dollars (the `max_cost`
        argument replaces it for this run); `budget` is the budget of whatever runs this flow (a flow
        step, or the chat's session limit), which this run spends from too.
        """
        if self.config.isolation == "worktree" and depth == 0:
            with _flow_worktree(self.name):
                return self._run_impl(input_text, session_id=session_id, query=query,
                                      on_event=on_event, cancel=cancel, depth=depth,
                                      checkpoint=checkpoint, budget=budget, max_cost=max_cost)
        return self._run_impl(input_text, session_id=session_id, query=query,
                              on_event=on_event, cancel=cancel, depth=depth,
                              checkpoint=checkpoint, budget=budget, max_cost=max_cost)

    def _run_impl(self, input_text: str, session_id: Optional[str] = None, query: Optional[str] = None,
                  on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
                  cancel: Optional[threading.Event] = None, depth: int = 0, checkpoint=None,
                  budget: Optional[Budget] = None, max_cost: Optional[float] = None) -> FlowResult:
        query = query if query is not None else input_text
        budget = Budget(max_cost if max_cost is not None else self.config.params.get("max_cost"), budget)
        self.last_budget = budget
        emit = on_event or (lambda event: None)
        if not self.starts:
            what = "has no steps: add an agent to it" if not self.config.steps else "has no start step"
            raise FlowError(f"Flow '{self.name}' {what} (flows/{self.name}.toml)", self.name, None, [])
        if depth > MAX_FLOW_DEPTH:
            raise FlowError(f"Flow '{self.name}' is nested more than {MAX_FLOW_DEPTH} flows deep: "
                            f"do its flow steps run each other in a circle?", self.name, None, [])
        pending: Dict[str, List[Arrival]] = {name: [Arrival(INPUT, input_text)] for name in self.starts}
        last_output: Dict[str, str] = {}
        # Agent steps with keep_context: their conversation from the last round, to carry on from (in this run only)
        conversations: Dict[str, Conversation] = {}
        runs: Dict[str, int] = {}
        loop_counts: Dict[Tuple[str, str], int] = {}
        results: List[Tuple[str, str]] = []
        trace: List[Dict[str, Any]] = []
        # Each agent step's latest run, saved to its agent's memory when the flow ends
        final: Dict[str, Tuple[Agent, str, bool, list, Dict[str, Any]]] = {}

        gave_up = []
        if checkpoint is not None:
            saved = checkpoint.load()
            if saved and saved.get("done"):
                # It finished before the run stopped: its answer, without running it again
                return FlowResult(saved.get("output", ""), saved.get("trace", []))
            if saved:
                pending, last_output, runs, loop_counts, results, trace, final, gave_up = self._restore(saved)
                emit({"event": "resumed", "flow": self.name, "done": len(trace), "pending": list(pending)})

        def deliver(name: str, targets: List[str], text: str, entry: Dict[str, Any], error: bool = False) -> List[str]:
            delivered = []
            for target in targets:
                if target not in self.config.steps:
                    continue
                if (name, target) in self.loops:
                    count = loop_counts.get((name, target), 0)
                    if count + 1 >= self.config.max_rounds:
                        entry["dropped"].append(target)
                        # The first loop to run out of rounds goes to on_max_rounds, if the flow has one
                        fallback = self.config.on_max_rounds
                        if fallback in self.config.steps and not gave_up and fallback != name:
                            gave_up.append(name)
                            pending.setdefault(fallback, []).append(Arrival(name, text))
                            delivered.append(fallback)
                            entry["gave_up"] = fallback
                        continue
                    loop_counts[(name, target)] = count + 1
                pending.setdefault(target, []).append(Arrival(name, text, error))
                delivered.append(target)
            return delivered

        # Progress events can come from steps running at the same time: one at a time to whoever watches
        emit_lock = threading.Lock()

        def emit_one(event: Dict[str, Any]) -> None:
            with emit_lock:
                emit(event)
        watched = emit_one if on_event else None

        def execute(name: str, inbox: List[Arrival]) -> Dict[str, Any]:
            """Run one step (with its retries): what it answered or how it failed, and its trace entry."""
            step = self.config.steps[name]
            agent = self.agents.get(step.agent) if step.is_agent else None
            # A copy for this run: the same agent may be working in another step at the same time
            ran = agent.fork() if agent is not None else None
            started = time.monotonic()
            where = {"flow": self.name, "step": name, "agent": agent.name if agent else None, "type": step.type,
                     "round": runs.get(name, 0) + 1}
            emit_one({"event": "step", **where, "from": [a.source for a in inbox if a.source != INPUT],
                      **({"subflow": step.flow} if step.is_flow else {})})
            entry: Dict[str, Any] = {
                "step": name, "type": step.type, "agent": agent.name if agent else None,
                "model": agent.llm.get_model() if agent else None, "round": runs.get(name, 0) + 1,
                "tool_calls": [], "memory": [], "route": None, "next": [], "skipped": [], "dropped": [], "exit": False,
            }
            if step.is_flow:
                entry.update(flow=step.flow, trace=[])

            reply, failure, attempts = None, None, 0
            while True:
                attempts += 1
                try:
                    if ran is not None:
                        # In a loop an agent sees its previous answer, unless each round is a new piece of work;
                        # with keep_context it carries on with its whole conversation from the last round
                        previous = last_output.get(name) if step.params.get("previous_answer", True) else None
                        resume = conversations.get(name) if step.params.get("keep_context") else None
                        reply = self._run_agent(ran, step, input_text, inbox, previous, session_id,
                                                query, watched, where, cancel, budget, resume)
                        if step.params.get("keep_context") and ran.last_conversation is not None:
                            conversations[name] = ran.last_conversation
                    elif step.is_flow:
                        reply = self._run_subflow(step, input_text, inbox, last_output, session_id, query,
                                                  watched, cancel, depth, entry,
                                                  checkpoint.child(name) if checkpoint is not None else None,
                                                  budget)
                    else:
                        reply = self._run_node(step, input_text, inbox, last_output, session_id, emit_one, where, cancel)
                    break
                except Stopped:
                    failure = Stopped()
                    break
                except Exception as e:
                    failure = e
                    if attempts > step.retries or not getattr(e, "retry", True):
                        break
                    delay = step.retry_delay * (2 ** (attempts - 1))
                    emit_one({"event": "retry", **where, "attempt": attempts + 1, "error": error_text(e), "delay": delay})
                    if cancel is not None and cancel.wait(delay):
                        failure = Stopped()
                        break
                    if cancel is None:
                        time.sleep(delay)
                    failure = None
            if attempts > 1:
                entry["attempts"] = attempts
            if ran is not None:
                entry["tool_calls"] = [{"name": r.name, "arguments": r.arguments, "result": r.result,
                                        "is_error": r.is_error} for r in ran.last_tool_calls]
                entry["memory"] = [vars(e) for e in ran.last_memory_events]
                if ran.last_thinking:
                    entry["thinking"] = "\n\n".join(ran.last_thinking)
                entry["turns"] = [dict(t) for t in ran.last_turns]
                entry["warnings"] = list(ran.last_warnings)
                entry["tokens"] = token_totals(ran.last_turns, ran.llm)
                if ran.last_cost:
                    entry["cost"] = round(ran.last_cost, 6)
            entry["elapsed"] = round(time.monotonic() - started, 3)
            return {"name": name, "step": step, "agent": ran, "shared_agent": agent if ran is not None else None,
                    "where": where, "entry": entry, "reply": reply, "failure": failure}

        def finish(done: Dict[str, Any]) -> Optional[FlowResult]:
            """Send a step's answer (or error) on, in the order steps would have run one at a time. A result ends the flow."""
            name, step, ran, where, entry = done["name"], done["step"], done["agent"], done["where"], done["entry"]
            if done.get("shared_agent") is not None and ran is not None:
                done["shared_agent"].adopt(ran)
            reply, failure = done["reply"], done["failure"]
            runs[name] = runs.get(name, 0) + 1
            trace.append(entry)

            if isinstance(failure, Stopped):
                entry.update(error="Stopped", output="")
                emit({"event": "step_done", **where, "elapsed": entry["elapsed"], "route": None, "next": [],
                      "dropped": [], "exit": False, "error": "Stopped"})
                raise FlowError(f"Stopped during step '{name}' of flow '{self.name}'", self.name, name, trace,
                                stopped=True)
            if failure is not None:
                message = error_text(failure)
                if not isinstance(failure, EXPECTED_ERRORS):
                    print(f"[modulus] flow {self.name}, step {name} failed:", file=sys.stderr)
                    traceback.print_exception(type(failure), failure, failure.__traceback__, file=sys.stderr)
                entry["error"] = message
                entry["output"] = ""
                if step.on_error is None:
                    emit({"event": "step_done", **where, "elapsed": entry["elapsed"], "route": None, "next": [],
                          "dropped": [], "exit": False, "error": message})
                    raise FlowError(f"Step '{name}' of flow '{self.name}' failed: {message}", self.name, name, trace)
                error = f"Step '{name}' failed: {message}"
                if step.on_error == EXIT:
                    entry["exit"] = True
                    emit({"event": "step_done", **where, "elapsed": entry["elapsed"], "route": None, "next": [],
                          "dropped": [], "exit": True, "error": message})
                    self._save(final, query, session_id)
                    return self._finished(FlowResult(error, trace), checkpoint)
                entry["next"] = deliver(name, [step.on_error], error, entry, error=True)
                emit({"event": "step_done", **where, "elapsed": entry["elapsed"], "route": None,
                      "next": entry["next"], "dropped": entry["dropped"], "exit": False, "error": message})
                if not entry["next"]:
                    results.append((name, error))
                return None

            if step.routes:
                route, output, how = pick_route(step.routes, reply)
                entry["route"] = {"label": route.label, "to": route.to, "how": how}
                targets = [route.to]
            else:
                output = reply.strip()
                targets, entry["skipped"] = take_edges(step.next, output)
            if runs[name] > 1 and last_output.get(name) is not None and output.strip() == last_output[name].strip():
                # Going round a loop without getting anywhere
                warning = f"same answer as its round {runs[name] - 1}: the loop isn't making progress"
                entry.setdefault("warnings", []).append(warning)
                emit({"event": "warning", **where, "text": warning})
            last_output[name] = output
            entry["output"] = output
            if ran is not None:
                if ran.last_stop_reason == "max_tokens":
                    # Reasoning models spend max_tokens on thinking too, and can run out before answering
                    entry["truncated"] = True
                final[name] = (ran, output, ran.last_answered, list(ran.last_tool_calls), entry)

            if EXIT in targets:
                entry["exit"] = True
                emit({"event": "step_done", **where, "elapsed": entry["elapsed"], "route": entry["route"],
                      "next": [], "dropped": [], "exit": True, "preview": output[:PREVIEW_CHARS]})
                self._save(final, query, session_id)
                return self._finished(FlowResult(output, trace), checkpoint)

            entry["next"] = deliver(name, targets, output, entry)
            emit({"event": "step_done", **where, "elapsed": entry["elapsed"], "route": entry["route"],
                  "next": entry["next"], "skipped": entry["skipped"], "dropped": entry["dropped"], "exit": False,
                  "preview": output[:PREVIEW_CHARS]})
            if not entry["next"]:
                results.append((name, output))
            return None

        # Steps that are ready together (none waits on another) run at the same time, unless parallel = false
        parallel = self.config.params.get("parallel", True) is not False
        steps_run = 0
        while pending and steps_run < MAX_STEP_RUNS:
            if checkpoint is not None:
                checkpoint.save(self._state(pending, last_output, runs, loop_counts, results, trace, final, gave_up))
            if cancel is not None and cancel.is_set():
                raise FlowError(f"Stopped before step '{self._next_ready(pending)}' of flow '{self.name}'",
                                self.name, None, trace, stopped=True)
            batch = self._ready(pending) if parallel else [self._next_ready(pending)]
            batch = batch[:MAX_STEP_RUNS - steps_run]
            inboxes = [(name, pending.pop(name)) for name in batch]
            steps_run += len(inboxes)
            if len(inboxes) == 1:
                outcomes = [execute(*inboxes[0])]
            else:
                with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL_STEPS, len(inboxes))) as pool:
                    futures = [pool.submit(contextvars.copy_context().run, execute, name, inbox)
                               for name, inbox in inboxes]
                    outcomes = [f.result() for f in futures]
            for done in outcomes:
                result = finish(done)
                if result is not None:
                    return result
        if pending:
            trace.append({"step": None, "error": f"stopped after {MAX_STEP_RUNS} steps"})

        self._save(final, query, session_id)
        if not results:
            return self._finished(FlowResult(trace[-1].get("output", "") if trace else "", trace), checkpoint)
        if len(results) == 1:
            return self._finished(FlowResult(results[0][1], trace), checkpoint)
        return self._finished(FlowResult("\n\n".join(f"## {name}\n\n{text}" for name, text in results), trace),
                              checkpoint)

    def _run_agent(self, agent: Agent, step: StepConfig, input_text: str, inbox: List[Arrival],
                   previous: Optional[str], session_id: Optional[str], query: str, emit, where,
                   cancel: Optional[threading.Event] = None, budget: Optional[Budget] = None,
                   resume: Optional[Conversation] = None) -> str:
        # Carrying on: it has the request and its own work already, so it gets only what's new
        message = self._feedback(inbox) if resume is not None else self._compose(input_text, inbox, previous)
        # Only when someone is watching: it also makes the agent stream its reply
        # The event's own step and agent win: an agent it hands a task to reports under its own name
        agent.on_event = (lambda event: emit({**where, **event})) if emit else None
        agent.cancel = cancel
        agent.parent_budget = budget
        try:
            return agent.message(message, injected_prompt=route_prompt(step.routes), session_id=session_id,
                                 query=query, save=False, timeout=step.timeout, resume=resume)
        finally:
            agent.on_event = None
            agent.cancel = None
            agent.parent_budget = None

    @staticmethod
    def _finished(result: FlowResult, checkpoint) -> FlowResult:
        if checkpoint is not None:
            checkpoint.save({"done": True, "output": result.output, "trace": result.trace})
        return result

    @staticmethod
    def _state(pending, last_output, runs, loop_counts, results, trace, final, gave_up) -> Dict[str, Any]:
        """Everything run() needs to carry on, as JSON."""
        return {
            "done": False,
            "pending": {name: [[a.source, a.text, a.error] for a in arrivals] for name, arrivals in pending.items()},
            "last_output": last_output, "runs": runs,
            "loop_counts": [[a, b, n] for (a, b), n in loop_counts.items()],
            "results": results, "trace": trace, "gave_up": gave_up,
            "final": {name: {"agent": agent.name, "output": output, "answered": answered,
                             "tool_calls": [vars(c) for c in calls],
                             "entry": next((i for i, e in enumerate(trace) if e is entry), None)}
                      for name, (agent, output, answered, calls, entry) in final.items()},
        }

    def _restore(self, saved: Dict[str, Any]):
        """run()'s state from _state(). Steps that are no longer in the flow are left out."""
        from modulus.core.resources.agent import ToolCallRecord
        steps = self.config.steps
        trace = list(saved.get("trace", []))
        pending = {name: [Arrival(*a) for a in arrivals] for name, arrivals in saved.get("pending", {}).items()
                   if name in steps}
        final = {}
        for name, f in saved.get("final", {}).items():
            agent, index = self.agents.get(f.get("agent")), f.get("entry")
            if agent is not None and index is not None and index < len(trace):
                final[name] = (agent, f["output"], f["answered"], [ToolCallRecord(**c) for c in f["tool_calls"]],
                               trace[index])
        return (pending, dict(saved.get("last_output", {})), dict(saved.get("runs", {})),
                {(a, b): n for a, b, n in saved.get("loop_counts", [])}, [tuple(r) for r in saved.get("results", [])],
                trace, final, list(saved.get("gave_up", [])))

    def _run_subflow(self, step: StepConfig, input_text: str, inbox: List[Arrival], outputs: Dict[str, str],
                     session_id: Optional[str], query: str, emit, cancel: Optional[threading.Event],
                     depth: int, entry: Dict[str, Any], checkpoint=None, budget: Optional[Budget] = None) -> str:
        """
        Run the flow a flow step names. It gets what an agent step would (the request, and what led
        here), or its `input` template filled in; `query` (what memories save) stays the user's.
        """
        flow = self.flows.get(step.flow)
        if flow is None:
            raise NodeError(f"there's no flow '{step.flow}' (flows/{step.flow}.toml)", retry=False)
        template = step.params.get("input")
        if template is not None:
            ctx = NodeContext(flow=self.name, step=step.name, request=input_text,
                              inputs=[(a.source, a.text) for a in inbox], outputs=dict(outputs),
                              session_id=session_id, root=self.root, vars=self.vars, input=self._node_input(inbox))
            text = ctx.render(str(template))
        else:
            text = self._compose(input_text, inbox, outputs.get(step.name))
        nested = (lambda event: emit({**event, "depth": event.get("depth", 0) + 1})) if emit else None

        def run(stop: Optional[threading.Event]) -> str:
            try:
                result = flow.run(text, session_id=session_id, query=query, on_event=nested, cancel=stop,
                                  depth=depth + 1, checkpoint=checkpoint, budget=budget)
            except FlowError as e:
                entry["trace"] = e.trace
                if e.stopped:
                    raise Stopped() from None
                raise NodeError(str(e)) from None
            entry["trace"] = result.trace
            return result.output

        if step.timeout is None:
            return run(cancel)
        # The flow stops at its next step (or token) once its time is up, or the request is stopped
        stop = threading.Event()
        result: Dict[str, Any] = {}

        def work():
            try:
                result["output"] = run(stop)
            except BaseException as e:
                result["error"] = e

        # With a copy of the context, so tools in it can still ask the person running the request (human.py)
        worker = threading.Thread(target=contextvars.copy_context().run, args=(work,), daemon=True)
        worker.start()
        deadline = time.monotonic() + step.timeout
        while worker.is_alive() and time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                stop.set()
            worker.join(0.05)
        if worker.is_alive():
            stop.set()
            raise TimeoutError(f"timed out after {step.timeout:g}s")
        if "error" in result:
            raise result["error"]
        return result["output"]

    def _run_node(self, step: StepConfig, input_text: str, inbox: List[Arrival], outputs: Dict[str, str],
                  session_id: Optional[str], emit, where, cancel: Optional[threading.Event] = None) -> str:
        node_type = self.node_types.get(step.type)
        if node_type is None:
            raise NodeError(f"there's no node type '{step.type}'")
        ctx = NodeContext(
            flow=self.name, step=step.name, request=input_text,
            inputs=[(a.source, a.text) for a in inbox], outputs=dict(outputs), session_id=session_id,
            root=self.root, vars=self.vars, timeout=step.timeout, emit=lambda event: emit({**event, **where}),
            input=self._node_input(inbox), cancel=cancel,
        )
        if step.timeout is None:
            return node_type.run(ctx.input, step.params, ctx)
        # A node can't be stopped from outside, so one that runs out of time is left to finish on its own
        result: Dict[str, Any] = {}

        def work():
            try:
                result["output"] = node_type.run(ctx.input, step.params, ctx)
            except BaseException as e:
                result["error"] = e

        # With a copy of the context, so tools in it can still ask the person running the request (human.py)
        worker = threading.Thread(target=contextvars.copy_context().run, args=(work,), daemon=True)
        worker.start()
        worker.join(step.timeout)
        if worker.is_alive():
            raise TimeoutError(f"timed out after {step.timeout:g}s")
        if "error" in result:
            raise result["error"]
        return result["output"]

    @staticmethod
    def _node_input(inbox: List[Arrival]) -> str:
        """A node's input: what arrived, or each arrival under its sender's name when several did."""
        if len(inbox) == 1:
            return inbox[0].text
        return "\n\n".join(f"## {'Error from' if a.error else 'From'} {a.source}\n\n{a.text}"
                           if a.source != INPUT else f"## Request\n\n{a.text}" for a in inbox)

    @staticmethod
    def _save(final, query: str, session_id: Optional[str]) -> None:
        """Save each step's final answer, so rounds of a loop don't each become a memory."""
        for agent, output, answered, tool_calls, entry in final.values():
            if agent.memories:
                entry["memory"] += [vars(e) for e in agent.save(query, output, session_id, answered, tool_calls)]

    def _ready(self, pending: Dict[str, List[Arrival]]) -> List[str]:
        """Every pending step that no other pending step can still reach, in topological order (at least one)."""
        candidates = sorted(pending, key=lambda n: self.rank.get(n, 0))
        ready = [name for name in candidates
                 if not any(name in self.reach.get(other, ()) for other in pending if other != name)]
        return ready or candidates[:1]

    def _next_ready(self, pending: Dict[str, List[Arrival]]) -> str:
        """The first pending step (in topological order) that no other pending step can still reach."""
        candidates = sorted(pending, key=lambda n: self.rank.get(n, 0))
        for name in candidates:
            if not any(name in self.reach.get(other, ()) for other in pending if other != name):
                return name
        return candidates[0]

    @staticmethod
    def _feedback(inbox: List[Arrival]) -> str:
        """What an agent carrying on its conversation is sent: what came back since its last answer."""
        parts = [f"## {'Error from' if a.error else 'From'} {a.source}\n\n{a.text}" for a in inbox
                 if a.source != INPUT and (a.error or a.text.strip())]
        return "\n\n".join(parts) or "Carry on."

    @staticmethod
    def _compose(input_text: str, inbox: List[Arrival], previous: Optional[str]) -> str:
        """What a step's agent is sent: the request alone, or the request with what led here."""
        # A step that answered with nothing (a router that only picked a route) adds nothing
        inbox = [a for a in inbox if a.source == INPUT or a.error or a.text.strip()]
        if previous is None and all(a.source == INPUT for a in inbox):
            return input_text
        parts = [f"## Request\n\n{input_text}"]
        if previous is not None:
            parts.append(f"## Your previous answer\n\n{previous}")
        for arrival in inbox:
            if arrival.source != INPUT:
                parts.append(f"## {'Error from' if arrival.error else 'From'} {arrival.source}\n\n{arrival.text}")
        return "\n\n".join(parts)


def plain_text(body: Any) -> str:
    """A request in plain words: a lone field's value rather than its JSON."""
    if isinstance(body, str):
        return body
    if isinstance(body, dict) and len(body) == 1 and isinstance(next(iter(body.values())), str):
        return next(iter(body.values()))
    return json.dumps(body)
