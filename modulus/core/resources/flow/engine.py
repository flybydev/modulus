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

Flow.run() below goes from batch to batch of ready steps. What one run has done so far is a FlowRun
(run.py); batch.py runs a batch, steps.py one step, and delivery.py passes on what a step answered.
"""
import threading
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from modulus.core.context import bound
from modulus.core.git.flow_worktree import open_flow_worktree, read_only_checkout, saved_worktree
from modulus.core.invariants import invariant
from modulus.core.models.flow import FlowConfig, StepConfig
from modulus.core.nodes import NodeTypes
from modulus.core.resources.agent import WORKSPACE_OVERRIDE, Agent, Budget
from modulus.core.resources.flow.arrivals import Arrival
from modulus.core.resources.flow.batch import finish_batch, run_batch
from modulus.core.resources.flow.graph import back_edges, edge_targets, forward_reach, starts_of
from modulus.core.resources.flow.outcome import FlowError, FlowResult
from modulus.core.resources.flow.run import FlowRun

MAX_STEP_RUNS = 200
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
        with bound(WORKSPACE_OVERRIDE, workspace or WORKSPACE_OVERRIDE.get()), ExitStack() as workspaces:
            isolate = None
            # Also for a flow run as a node, in another isolated flow too: its own worktree, from the folder it starts in
            if self.config.isolation == "worktree":
                isolate = self._isolation(workspaces, checkpoint, on_event)
            limit = self.config.params.get("max_cost") if max_cost is None else max_cost
            self.last_budget = Budget(limit, budget, owner=f"the flow {self.name}")
            self._check_can_run(depth)
            run = FlowRun(self, input_text, query=query if query is not None else input_text, session_id=session_id,
                          on_event=on_event, cancel=cancel, depth=depth, checkpoint=checkpoint, budget=self.last_budget)
            over = ""
            if checkpoint is not None and (saved := checkpoint.load()):
                over = checkpoint.carry(saved, run.budget, outermost=depth == 0)
                if saved.get("done"):
                    # It finished before the run stopped: its answer, without running it again
                    return FlowResult(saved.get("output", ""), saved.get("trace", []))
                run.carry_on_from(saved)
                run.emit({"event": "resumed", "flow": self.name, "done": len(run.trace), "pending": list(run.pending)})
            return self._run_steps(run, over, isolate)

    def _isolation(self, workspaces: ExitStack, checkpoint, on_event) -> Callable[[], None] | None:
        """
        Start an isolated run in its worktree, or, when some steps don't need one (isolation = "none"), in the
        person's checkout, read-only: then this returns what makes the worktree, to call before the first step that
        needs it. A flow that has a worktree already (it's resumed, or carries on from work its session's last
        request left unmerged) starts in that one, so every step sees that work and the record keeps it. One that
        had finished before the run stopped gets none.
        """
        def enter() -> None:
            workspaces.close()
            workspaces.enter_context(open_flow_worktree(self.name, checkpoint=checkpoint, on_event=on_event))

        has_one = checkpoint is not None and saved_worktree(checkpoint)
        if not has_one and checkpoint is not None and (checkpoint.load() or {}).get("done"):
            return None
        if has_one or all(map(self._needs_worktree, self.config.steps.values())):
            enter()
            return None
        workspaces.enter_context(read_only_checkout(checkpoint))
        return enter

    def _needs_worktree(self, step: StepConfig) -> bool:
        """Whether a step of this isolated flow does: also one that runs an isolated flow, whose work lands in it."""
        return step.isolation != "none" or self._runs_isolated(step, ())

    def _runs_isolated(self, step: StepConfig, seen: tuple[str, ...]) -> bool:
        flow = self.flows.get(step.flow) if step.is_flow and not step.params.get("workspace") else None
        return flow is not None and flow.name not in seen and (flow.config.isolation == "worktree" or any(
            flow._runs_isolated(inner, (*seen, flow.name)) for inner in flow.config.steps.values()))

    def _check_can_run(self, depth: int) -> None:
        if not self.starts:
            what = "has no steps: add an agent to it" if not self.config.steps else "has no start step"
            raise FlowError(f"Flow '{self.name}' {what} (flows/{self.name}.toml)", self.name, None, [])
        if depth > MAX_FLOW_DEPTH:
            raise FlowError(f"Flow '{self.name}' is nested more than {MAX_FLOW_DEPTH} flows deep: "
                            f"do its flow steps run each other in a circle?", self.name, None, [])

    def _run_steps(self, run: FlowRun, over: str, isolate: Callable[[], None] | None) -> FlowResult:
        """
        Run what is pending, batch by batch, until nothing is. `over` says that the budget was used up before the run
        was resumed (or is empty): no step that calls a model runs then. `isolate` makes the worktree (_isolation).
        """
        steps_run = 0
        while run.pending and steps_run < MAX_STEP_RUNS:
            run.save_progress()
            batch = self._ready(run.pending)
            if run.stopped:
                run.remember(stopped=True)
                raise FlowError(f"Stopped before step '{batch[0]}' of flow '{self.name}'", self.name, None, run.trace, stopped=True)
            if self.config.params.get("parallel", True) is False:
                batch = batch[:1]
            batch = batch[:MAX_STEP_RUNS - steps_run]
            steps = [self.config.steps[name] for name in batch]
            if over and any(step.is_agent or step.is_flow for step in steps):
                raise FlowError(over, self.name, None, run.trace)
            if isolate is not None and any(map(self._needs_worktree, steps)):
                isolate()
                isolate = None
            steps_run += len(batch)
            result = finish_batch(run, run_batch(run, self._take(run, batch)))
            if result is not None:
                return result
        if run.pending:
            run.trace.append({"step": None, "error": f"stopped after {MAX_STEP_RUNS} steps"})

        run.remember()
        if not run.results:
            return run.finished(run.trace[-1].get("output", "") if run.trace else "")
        if len(run.results) == 1:
            return run.finished(run.results[0][1])
        return run.finished("\n\n".join(f"## {name}\n\n{text}" for name, text in run.results))

    def _ready(self, pending: dict[str, list[Arrival]]) -> list[str]:
        """Every pending step that no other pending step can still reach, in topological order (at least one)."""
        candidates = sorted(pending, key=lambda n: self.rank.get(n, 0))
        ready = [name for name in candidates
                 if not any(name in self.reach.get(other, ()) for other in pending if other != name)]
        return ready or candidates[:1]

    def _take(self, run: FlowRun, batch: list[str]) -> list[tuple[str, list[Arrival]]]:
        """Each step of the batch with what it received, which is no longer pending."""
        active = set(run.pending) | set(batch)
        inboxes = [(name, run.pending.pop(name)) for name in batch]
        for name, inbox in inboxes:
            invariant(bool(inbox), "flow step ran with no inputs",
                      lambda name=name: f"step '{name}' of flow '{self.name}'")
            invariant(not any(name in self.reach.get(other, ()) for other in active if other != name),
                      "join step ran with upstream step still pending",
                      lambda name=name: f"step '{name}' of flow '{self.name}'")
        return inboxes
