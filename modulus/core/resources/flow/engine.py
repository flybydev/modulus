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
import sys
import threading
import time
import traceback
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any, cast

from modulus.core.git.worktree import _flow_worktree, _read_only_checkout, in_flow_worktree
from modulus.core.invariants import invariant
from modulus.core.models.flow import EXIT, EdgeConfig, FlowConfig, StepConfig
from modulus.core.nodes import NodeTypes
from modulus.core.resources.agent import Agent, Budget, Stopped
from modulus.core.resources.agent.subagent import MAX_ANSWER
from modulus.core.resources.flow.arrivals import Arrival
from modulus.core.resources.flow.graph import (
    back_edges,
    edge_targets,
    forward_reach,
    starts_of,
    take_edges,
)
from modulus.core.resources.flow.outcome import EXPECTED_ERRORS, FlowError, FlowResult, error_text
from modulus.core.resources.flow.routing import pick_route
from modulus.core.resources.flow.run import FinalAnswer, FlowRun
from modulus.core.resources.flow.steps import StepDone, run_step
from modulus.core.resources.human import Waiting

MAX_STEP_RUNS = 200
# Steps that may run at the same time in one flow
MAX_PARALLEL_STEPS = 8
# Bounded grace period to wait for running parallel steps to finish on cancel before abandoning them
CANCEL_GRACE_SECONDS = 2.0
# step_done events carry the start of the step's output, for watching a run
PREVIEW_CHARS = 300
# How deep flow steps may nest (a flow running a flow running a flow ...)
MAX_FLOW_DEPTH = 8


class Flow:
    def __init__(self, config: FlowConfig, agents: dict[str, Agent], node_types: NodeTypes | None = None,
                 root: Path = Path("."), vars: dict[str, Any] | None = None,
                 flows: dict[str, "Flow"] | None = None):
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

    def _topological_order(self) -> list[str]:
        """Steps ordered so each comes after the steps that lead to it (loop edges aside)."""
        order: list[str] = []
        seen: set[str] = set()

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

    def title_of(self, step: StepConfig) -> str | None:
        """The name the project gives the step for people, or its agent; None without one."""
        return step.title if step.title is not None else getattr(self.agents.get(step.agent), "title", None)

    def titles(self) -> dict[str, str]:
        """What people see each step called that runs an agent or a flow; "" for one that isn't shown itself."""
        named = {name: (self.title_of(step), step) for name, step in self.config.steps.items() if step.is_agent or step.is_flow}
        return {name: title if title is not None else step.agent or name for name, (title, step) in named.items()}

    def agent_names(self, seen: set[str] | None = None) -> list[str]:
        """The agents the steps run, including the ones in flows that flow steps run."""
        seen = (seen or set()) | {self.name}
        names = []
        for step in self.config.steps.values():
            if step.is_agent:
                names.append(step.agent)
            elif step.is_flow and step.flow in self.flows and step.flow not in seen:
                names.extend(self.flows[step.flow].agent_names(seen))
        return list(dict.fromkeys(names))

    def run(self, input_text: str, session_id: str | None = None, query: str | None = None,
            on_event: Callable[[dict[str, Any]], None] | None = None,
            cancel: threading.Event | None = None, depth: int = 0, checkpoint=None,
            budget: Budget | None = None, max_cost: float | None = None,
            workspace: str | None = None) -> FlowResult:
        """
        Run the flow on `input_text`. `on_event` is called as it goes: {"event": "step"} when a
        step starts, "tool" when its agent calls a tool, "retry" when it failed and runs again,
        and "step_done" with where its answer (or error) went. Events from a flow that a flow step
        runs come through too, with "depth" set to how deeply it's nested, and so do those of an agent
        that an agent handed a task to, with "helper" set to that call's id (a string) and "within" to the ids
        of the helpers it runs in, when a helper started it. What a background helper does between its "step"
        and its "step_done" has "in_background" set: the agent that started it carries on meanwhile.

        Raises FlowError when a step fails and has no `on_error`, or (with stopped=True) when
        `cancel` is set: the flow stops between steps, or inside an agent at its next token.

        With a `checkpoint` (modulus.core.runs), the flow's progress is saved before each step, and a flow
        that was stopped carries on from where it was: from the step that was running when it stopped.

        `max_cost` under [flow] limits what one run's model calls may cost, in dollars (the `max_cost`
        argument replaces it for this run); `budget` is the budget of whatever runs this flow (a flow
        step, or the chat's session limit), which this run spends from too.
        """
        def _execute() -> FlowResult:
            # A flow run as a node gets a worktree too, unless the flow running it already works in one
            if self.config.isolation == "worktree" and (depth == 0 or workspace is not None or not in_flow_worktree()):
                with ExitStack() as workspaces:
                    isolate = self._isolation(workspaces, checkpoint, on_event)
                    return self._run_impl(input_text, session_id=session_id, query=query,
                                          on_event=on_event, cancel=cancel, depth=depth,
                                          checkpoint=checkpoint, budget=budget, max_cost=max_cost, isolate=isolate)
            return self._run_impl(input_text, session_id=session_id, query=query,
                                  on_event=on_event, cancel=cancel, depth=depth,
                                  checkpoint=checkpoint, budget=budget, max_cost=max_cost)

        if workspace is not None:
            from modulus.core.resources.agent import WORKSPACE_OVERRIDE
            tok = WORKSPACE_OVERRIDE.set(workspace)
            try:
                return _execute()
            finally:
                WORKSPACE_OVERRIDE.reset(tok)
        return _execute()

    def _isolation(self, workspaces: ExitStack, checkpoint, on_event) -> Callable[[], None] | None:
        """
        Start an isolated run in its worktree, or, when some steps don't need one (isolation = "none"), in the
        person's checkout, read-only: then this returns what makes the worktree, to call before the first step that
        needs it. A run that has a worktree already (it's resumed, or carries on from work its session's last
        request left unmerged) starts in that one, so every step sees that work and the record keeps it.
        """
        def enter() -> None:
            workspaces.close()
            workspaces.enter_context(_flow_worktree(self.name, checkpoint=checkpoint, on_event=on_event))

        has_one = checkpoint is not None and checkpoint.record.data.get("worktree")
        if has_one or all(step.isolation != "none" for step in self.config.steps.values()):
            enter()
            return None
        workspaces.enter_context(_read_only_checkout(checkpoint))
        return enter

    def _run_impl(self, input_text: str, session_id: str | None = None, query: str | None = None,
                  on_event: Callable[[dict[str, Any]], None] | None = None,
                  cancel: threading.Event | None = None, depth: int = 0, checkpoint=None,
                  budget: Budget | None = None, max_cost: float | None = None,
                  isolate: Callable[[], None] | None = None) -> FlowResult:
        query = query if query is not None else input_text
        limit = self.config.params.get("max_cost") if max_cost is None else max_cost
        budget = Budget(limit, budget, owner=f"the flow {self.name}")
        self.last_budget = budget
        if not self.starts:
            what = "has no steps: add an agent to it" if not self.config.steps else "has no start step"
            raise FlowError(f"Flow '{self.name}' {what} (flows/{self.name}.toml)", self.name, None, [])
        if depth > MAX_FLOW_DEPTH:
            raise FlowError(f"Flow '{self.name}' is nested more than {MAX_FLOW_DEPTH} flows deep: "
                            f"do its flow steps run each other in a circle?", self.name, None, [])
        run = FlowRun(self, input_text, query=query, session_id=session_id, on_event=on_event, cancel=cancel,
                      depth=depth, checkpoint=checkpoint, budget=budget)
        emit, trace, runs = run.emit, run.trace, run.runs
        # The agents at work when the request was stopped or failed (FlowRun.remember)
        halted: dict[str, Any] = {}
        over = ""
        if checkpoint is not None:
            saved = checkpoint.load()
            over = checkpoint.carry(saved, budget, outermost=depth == 0) if saved else ""
            if saved and saved.get("done"):
                # It finished before the run stopped: its answer, without running it again
                return FlowResult(saved.get("output", ""), saved.get("trace", []))
            if saved:
                run.carry_on_from(saved)
                trace, runs = run.trace, run.runs
                emit({"event": "resumed", "flow": self.name, "done": len(trace), "pending": list(run.pending)})

        def deliver(name: str, targets: list[str], text: str, entry: dict[str, Any], error: bool = False) -> list[str]:
            delivered = []
            max_rounds = run.max_rounds
            for target in targets:
                if target not in self.config.steps:
                    continue
                # A sibling that already ran in this parallel batch hasn't called finish() yet,
                # so its run count is one behind until its turn to finish.
                target_runs = runs.get(target, 0) + (1 if target in run.in_batch else 0)
                is_loop = (name, target) in self.loops
                count = run.loop_counts.get((name, target), 0) if is_loop else 0
                if target_runs >= max_rounds or (is_loop and count + 1 >= max_rounds):
                    entry["dropped"].append(target)
                    # The first edge to hit max_rounds goes to on_max_rounds, if the flow has one
                    fallback = self.config.on_max_rounds
                    fallback_runs = runs.get(fallback, 0) + (1 if fallback in run.in_batch else 0) if fallback else 0
                    if fallback in self.config.steps and not run.gave_up and fallback != name and fallback_runs < max_rounds:
                        run.gave_up.append(name)
                        run.pending.setdefault(fallback, []).append(Arrival(name, text))
                        delivered.append(fallback)
                        entry["gave_up"] = fallback
                    continue
                if is_loop:
                    run.loop_counts[(name, target)] = count + 1
                    invariant(
                        run.loop_counts[(name, target)] < run.max_rounds,
                        "flow loop edge exceeded max_rounds",
                        lambda name=name, target=target: f"({name} -> {target}) of flow '{self.name}' (max_rounds={self.config.max_rounds}, extra={run.extra_rounds})",
                    )
                run.pending.setdefault(target, []).append(Arrival(name, text, error))
                delivered.append(target)
            return delivered

        def answer_of(step: StepConfig, output: str, targets: list[str]) -> dict[str, str]:
            """
            For step_done, the output beyond its preview: an agent's answer, and what a step sent an agent to work on
            (why its last answer came back, say). Not every step's: nobody reads the rest while the flow runs.
            """
            to_agent = any(t in self.config.steps and self.config.steps[t].is_agent for t in targets)
            return {"answer": output[:MAX_ANSWER]} if output and (step.is_agent or to_agent) else {}

        shown_names = self.titles()

        def next_shown(entry: dict[str, Any]) -> list[str]:
            """Where a step's answer goes, for people: only steps whose own lines they see."""
            return [shown_names[to] for to in entry["next"] if shown_names.get(to)]

        finished_rounds: set[tuple[str, int]] = {
            (e["step"], e["round"])
            for e in trace
            if e.get("step") is not None and e.get("round") is not None
        }

        def finish(done: StepDone) -> FlowResult | None:
            """Send a step's answer (or error) on, in the order steps would have run one at a time. A result ends the flow."""
            name, step, ran, where, entry = done.name, done.step, done.agent, done.where, done.entry
            step_round = (name, entry["round"])
            invariant(
                step_round not in finished_rounds,
                "flow step finished twice in the same round",
                lambda name=name, r=entry["round"]: f"step '{name}' of flow '{self.name}' round {r}",
            )
            finished_rounds.add(step_round)
            if done.shared_agent is not None and ran is not None:
                done.shared_agent.adopt(ran)
            reply, failure = done.reply, done.failure
            if isinstance(failure, Waiting):
                if failure.step is None:
                    failure.step = name
                raise failure
            runs[name] = runs.get(name, 0) + 1
            run.in_batch.discard(name)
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
                    run.remember()
                    return run.finished(error)
                entry["next"] = deliver(name, [step.on_error], error, entry, error=True)
                emit({"event": "step_done", **where, "elapsed": entry["elapsed"], "route": None,
                      "next": entry["next"], "next_shown": next_shown(entry), "dropped": entry["dropped"],
                      "exit": False, "error": message})
                if not entry["next"]:
                    run.results.append((name, error))
                return None

            called = {call["name"] for call in entry["tool_calls"] if not call["is_error"]}
            if step.routes:
                route, output, how = pick_route(step.routes, reply, called)
                entry["route"] = {"label": route.label, "to": route.to, "how": how}
                targets = [route.to]
            else:
                output = reply.strip()
                targets, entry["skipped"] = take_edges(cast(list[EdgeConfig], step.next), output, called)
            if runs[name] > 1 and run.last_output.get(name) is not None and output.strip() == run.last_output[name].strip():
                # Going round a loop without getting anywhere
                warning = f"same answer as its round {runs[name] - 1}: the loop isn't making progress"
                entry.setdefault("warnings", []).append(warning)
                emit({"event": "warning", **where, "text": warning})
            run.last_output[name] = output
            entry["output"] = output
            if ran is not None:
                if ran.last_stop_reason == "max_tokens":
                    # Reasoning models spend max_tokens on thinking too, and can run out before answering
                    entry["truncated"] = True
                run.final[name] = FinalAnswer(ran, output, ran.last_answered, list(ran.last_tool_calls), entry)

            cut = {"cut_short": entry["cut_short"]} if entry.get("cut_short") else {}
            if EXIT in targets:
                entry["exit"] = True
                emit({"event": "step_done", **where, "elapsed": entry["elapsed"], "route": entry["route"],
                      "next": [], "dropped": [], "exit": True, "preview": output[:PREVIEW_CHARS],
                      **answer_of(step, output, targets), **cut})
                run.remember()
                return run.finished(output)

            entry["next"] = deliver(name, targets, output, entry)
            emit({"event": "step_done", **where, "elapsed": entry["elapsed"], "route": entry["route"],
                  "next": entry["next"], "next_shown": next_shown(entry), "skipped": entry["skipped"],
                  "dropped": entry["dropped"], "exit": False,
                  "preview": output[:PREVIEW_CHARS], **answer_of(step, output, targets), **cut})
            if not entry["next"]:
                run.results.append((name, output))
            return None

        # Steps that are ready together (none waits on another) run at the same time, unless parallel = false
        parallel = self.config.params.get("parallel", True) is not False
        steps_run = 0
        while run.pending and steps_run < MAX_STEP_RUNS:
            run.save_progress()
            if run.stopped:
                run.remember(stopped=True)
                raise FlowError(f"Stopped before step '{self._next_ready(run.pending)}' of flow '{self.name}'",
                                self.name, None, trace, stopped=True)
            batch = self._ready(run.pending) if parallel else [self._next_ready(run.pending)]
            batch = batch[:MAX_STEP_RUNS - steps_run]
            if over and any(self.config.steps[name].is_agent or self.config.steps[name].is_flow for name in batch):
                raise FlowError(over, self.name, None, trace)
            if isolate is not None and any(self.config.steps[name].isolation != "none" for name in batch):
                isolate()
                isolate = None
            active = set(run.pending) | set(batch)
            inboxes = [(name, run.pending.pop(name)) for name in batch]
            for name, inbox in inboxes:
                invariant(
                    bool(inbox),
                    "flow step ran with no inputs",
                    lambda name=name: f"step '{name}' of flow '{self.name}'",
                )
                invariant(
                    not any(name in self.reach.get(other, ()) for other in active if other != name),
                    "join step ran with upstream step still pending",
                    lambda name=name: f"step '{name}' of flow '{self.name}'",
                )
            steps_run += len(inboxes)
            if len(inboxes) == 1:
                outcomes = [run_step(run, *inboxes[0])]
            else:
                # Run parallel steps on daemon threads bounded by a semaphore so a stuck step
                # cannot block cancel or hang interpreter exit (concurrent.futures._python_exit).
                sem = threading.Semaphore(min(MAX_PARALLEL_STEPS, len(inboxes)))
                slot_outcomes: list[Any] = [None] * len(inboxes)
                slot_errors: list[BaseException | None] = [None] * len(inboxes)
                done_events = [threading.Event() for _ in inboxes]

                def _run_parallel_step(idx: int, step_name: str, step_inbox: list[Arrival], ctx: contextvars.Context) -> None:
                    with sem:
                        try:
                            if cancel is not None and cancel.is_set():
                                return
                            slot_outcomes[idx] = ctx.run(run_step, run, step_name, step_inbox)
                        except BaseException as exc:  # pragma: no cover - run_step catches normal errors
                            slot_errors[idx] = exc
                        finally:
                            done_events[idx].set()

                for idx, (name, inbox) in enumerate(inboxes):
                    ctx = contextvars.copy_context()
                    t = threading.Thread(
                        target=_run_parallel_step,
                        args=(idx, name, inbox, ctx),
                        daemon=True,
                        name=f"flow-{self.name}-{name}",
                    )
                    t.start()

                cancelled = False
                for ev_done in done_events:
                    while not ev_done.wait(timeout=0.05):
                        if cancel is not None and cancel.is_set():
                            cancelled = True
                            break
                    if cancelled:
                        break
                if not cancelled and cancel is not None and cancel.is_set():
                    cancelled = True

                if cancelled:
                    # Give running siblings a bounded grace period to finish so their outcomes
                    # can be checkpointed instead of dropped and re-run on resume.
                    grace_deadline = time.monotonic() + CANCEL_GRACE_SECONDS
                    for ev_done in done_events:
                        remaining = grace_deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        if not ev_done.is_set():
                            ev_done.wait(timeout=remaining)

                    abandoned: list[str] = []
                    for idx, (name, inbox) in enumerate(inboxes):
                        outcome = slot_outcomes[idx]
                        if done_events[idx].is_set() and slot_errors[idx] is None and outcome is not None:
                            failure = outcome.failure
                            if isinstance(failure, Stopped) or (isinstance(failure, FlowError) and failure.stopped):
                                if isinstance(failure, Stopped) and outcome.agent is not None:
                                    halted[name] = (outcome.agent, outcome.entry)
                                run.pending[name] = inbox
                                continue
                            try:
                                finish(outcome)
                            except FlowError:
                                if outcome.agent is not None:
                                    halted[name] = (outcome.agent, outcome.entry)
                        else:
                            run.pending[name] = inbox
                            if not done_events[idx].is_set():
                                abandoned.append(name)

                    run.save_progress()
                    run.remember(halted, stopped=True)
                    if abandoned:
                        names_str = ", ".join(abandoned)
                        print(
                            f"[modulus] warning: stopped flow '{self.name}' while parallel step(s) {names_str} "
                            f"were still running after {CANCEL_GRACE_SECONDS:.1f}s grace period; "
                            "they may run again on resume",
                            file=sys.stderr,
                        )
                        raise FlowError(
                            f"Stopped during parallel steps of flow '{self.name}' (abandoned: {names_str})",
                            self.name,
                            abandoned[0],
                            trace,
                            stopped=True,
                        )
                    raise FlowError(
                        f"Stopped after parallel steps of flow '{self.name}'",
                        self.name,
                        None,
                        trace,
                        stopped=True,
                    )

                for idx in range(len(inboxes)):
                    if slot_errors[idx] is not None:
                        raise slot_errors[idx]  # type: ignore[misc]
                outcomes = slot_outcomes
            run.in_batch = {done.name for done in outcomes}
            first_error: FlowError | None = None
            for done in outcomes:
                try:
                    result = finish(done)
                except FlowError as exc:
                    if done.agent is not None:
                        halted[done.name] = (done.agent, done.entry)
                    if first_error is None:
                        first_error = exc
                    continue
                if result is not None and first_error is None:
                    return result
            run.in_batch.clear()
            if first_error is not None:
                run.remember(halted, first_error.stopped)
                raise first_error
        if run.pending:
            trace.append({"step": None, "error": f"stopped after {MAX_STEP_RUNS} steps"})

        run.remember()
        if not run.results:
            return run.finished(trace[-1].get("output", "") if trace else "")
        if len(run.results) == 1:
            return run.finished(run.results[0][1])
        return run.finished("\n\n".join(f"## {name}\n\n{text}" for name, text in run.results))

    def _ready(self, pending: dict[str, list[Arrival]]) -> list[str]:
        """Every pending step that no other pending step can still reach, in topological order (at least one)."""
        candidates = sorted(pending, key=lambda n: self.rank.get(n, 0))
        ready = [name for name in candidates
                 if not any(name in self.reach.get(other, ()) for other in pending if other != name)]
        return ready or candidates[:1]

    def _next_ready(self, pending: dict[str, list[Arrival]]) -> str:
        """The first pending step (in topological order) that no other pending step can still reach."""
        candidates = sorted(pending, key=lambda n: self.rank.get(n, 0))
        for name in candidates:
            if not any(name in self.reach.get(other, ()) for other in pending if other != name):
                return name
        return candidates[0]


def plain_text(body: Any) -> str:
    """A request in plain words: a lone field's value rather than its JSON."""
    if isinstance(body, str):
        return body
    if isinstance(body, dict) and len(body) == 1 and isinstance(next(iter(body.values())), str):
        return next(iter(body.values()))
    return json.dumps(body)
