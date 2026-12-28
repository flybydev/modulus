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
import hashlib
import json
import os
import sys
import threading
import time
import traceback
from collections.abc import Callable
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from modulus.core.budget import budget_scope, charge_step_budget, check_step_budget
from modulus.core.crash import scrub_secrets, scrub_value
from modulus.core.invariants import invariant
from modulus.core.locks import step_lock
from modulus.core.models.flow import EXIT, FlowConfig, StepConfig
from modulus.core.nodes import NodeContext, NodeError, NodeTypes, TemplateError
from modulus.core.reply import current_reply_to
from modulus.core.resources.agent import Agent, Budget, Conversation, Stopped
from modulus.core.resources.agent.structured import load_schema
from modulus.core.resources.agent.subagent import MAX_ANSWER
from modulus.core.resources.flow.graph import (
    back_edges,
    edge_targets,
    forward_reach,
    starts_of,
    take_edges,
)
from modulus.core.resources.flow.routing import pick_route, route_prompt
from modulus.core.resources.human import PausableClock, Waiting, asking_as, pause_on_ask, replaying
from modulus.core.resources.llm.messages import Message
from modulus.core.resources.memory.conversation import clip
from modulus.core.scope import persons_words
from modulus.core.worktree import _flow_worktree, _read_only_checkout, in_flow_worktree

MAX_STEP_RUNS = 200
# How much of an error a failed agent's turn keeps in the conversation
MAX_ERROR_CHARS = 500
# Steps that may run at the same time in one flow
MAX_PARALLEL_STEPS = 8
# Bounded grace period to wait for running parallel steps to finish on cancel before abandoning them
CANCEL_GRACE_SECONDS = 2.0
# step_done events carry the start of the step's output, for watching a run
PREVIEW_CHARS = 300
# How deep flow steps may nest (a flow running a flow running a flow ...)
MAX_FLOW_DEPTH = 8
INPUT = "@input"


@dataclass
class FlowResult:
    output: str
    trace: list[dict[str, Any]] = field(default_factory=list)


class FlowError(Exception):
    """A step failed and nothing handles its error (it has no `on_error`)."""

    def __init__(self, message: str, flow: str, step: str | None, trace: list[dict[str, Any]],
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



def token_totals(turns: list[dict[str, Any]], llm) -> dict[str, Any] | None:
    """A step's token use: all requests' input and output, and how full its context got."""
    counted = [t for t in turns if t.get("input_tokens") is not None]
    if not counted:
        return None
    context = llm.context_window() if hasattr(llm, "context_window") else None
    return {"input": sum(t["input_tokens"] for t in counted),
            "output": sum(t.get("output_tokens") or 0 for t in counted),
            "cached_input": sum(t.get("cached_input_tokens") or 0 for t in counted),
            "cache_write": sum(t.get("cache_write_tokens") or 0 for t in counted),
            "context_used": max(t["input_tokens"] for t in counted), "context": context}



@dataclass
class Arrival:
    """Something a step receives: the flow's input, another step's output, or another step's error."""
    source: str
    text: str
    error: bool = False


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
        emit = on_event or (lambda event: None)
        if not self.starts:
            what = "has no steps: add an agent to it" if not self.config.steps else "has no start step"
            raise FlowError(f"Flow '{self.name}' {what} (flows/{self.name}.toml)", self.name, None, [])
        if depth > MAX_FLOW_DEPTH:
            raise FlowError(f"Flow '{self.name}' is nested more than {MAX_FLOW_DEPTH} flows deep: "
                            f"do its flow steps run each other in a circle?", self.name, None, [])
        pending: dict[str, list[Arrival]] = {name: [Arrival(INPUT, input_text)] for name in self.starts}
        last_output: dict[str, str] = {}
        # Agent steps with keep_context: their conversation from the last round, to carry on from (in this run only)
        conversations: dict[str, Conversation] = {}
        runs: dict[str, int] = {}
        in_batch: set[str] = set()
        # The agents at work when the request was stopped or failed (_save)
        halted: dict[str, Any] = {}
        loop_counts: dict[tuple[str, str], int] = {}
        results: list[tuple[str, str]] = []
        trace: list[dict[str, Any]] = []
        # Each agent step's latest run, saved to its agent's memory when the flow ends
        final: dict[str, tuple[Agent, str, bool, list, dict[str, Any]]] = {}

        gave_up = []
        # Steps that called ctx.more_rounds(): each allows every loop max_rounds more
        extra: list[str] = []
        if checkpoint is not None:
            saved = checkpoint.load()
            if saved and saved.get("done"):
                # It finished before the run stopped: its answer, without running it again
                prior_cost = sum(float(entry.get("cost") or 0.0) for entry in saved.get("trace", []))
                if prior_cost:
                    budget.charge(prior_cost)
                return FlowResult(saved.get("output", ""), saved.get("trace", []))
            if saved:
                pending, last_output, runs, loop_counts, results, trace, final, gave_up, extra = self._restore(saved)
                prior_cost = sum(float(entry.get("cost") or 0.0) for entry in trace)
                if prior_cost:
                    budget.charge(prior_cost)
                emit({"event": "resumed", "flow": self.name, "done": len(trace), "pending": list(pending)})

        def deliver(name: str, targets: list[str], text: str, entry: dict[str, Any], error: bool = False) -> list[str]:
            delivered = []
            max_rounds = self.config.max_rounds * (1 + len(extra))
            for target in targets:
                if target not in self.config.steps:
                    continue
                # A sibling that already ran in this parallel batch hasn't called finish() yet,
                # so its run count is one behind until its turn to finish.
                target_runs = runs.get(target, 0) + (1 if target in in_batch else 0)
                is_loop = (name, target) in self.loops
                count = loop_counts.get((name, target), 0) if is_loop else 0
                if target_runs >= max_rounds or (is_loop and count + 1 >= max_rounds):
                    entry["dropped"].append(target)
                    # The first edge to hit max_rounds goes to on_max_rounds, if the flow has one
                    fallback = self.config.on_max_rounds
                    fallback_runs = runs.get(fallback, 0) + (1 if fallback in in_batch else 0) if fallback else 0
                    if fallback in self.config.steps and not gave_up and fallback != name and fallback_runs < max_rounds:
                        gave_up.append(name)
                        pending.setdefault(fallback, []).append(Arrival(name, text))
                        delivered.append(fallback)
                        entry["gave_up"] = fallback
                    continue
                if is_loop:
                    loop_counts[(name, target)] = count + 1
                    invariant(
                        loop_counts[(name, target)] < self.config.max_rounds * (1 + len(extra)),
                        "flow loop edge exceeded max_rounds",
                        lambda name=name, target=target: f"({name} -> {target}) of flow '{self.name}' (max_rounds={self.config.max_rounds}, extra={extra})",
                    )
                pending.setdefault(target, []).append(Arrival(name, text, error))
                delivered.append(target)
            return delivered

        def answer_of(step: StepConfig, output: str, targets: list[str]) -> dict[str, str]:
            """
            For step_done, the output beyond its preview: an agent's answer, and what a step sent an agent to work on
            (why its last answer came back, say). Not every step's: nobody reads the rest while the flow runs.
            """
            to_agent = any(t in self.config.steps and self.config.steps[t].is_agent for t in targets)
            return {"answer": output[:MAX_ANSWER]} if output and (step.is_agent or to_agent) else {}

        def more_rounds(name: str) -> None:
            extra.append(name)
            gave_up.clear()

        # Progress events can come from steps running at the same time: one at a time to whoever watches
        emit_lock = threading.Lock()

        def emit_one(event: dict[str, Any]) -> None:
            with emit_lock:
                emit(event)
        watched = emit_one if on_event else None

        def execute(name: str, inbox: list[Arrival]) -> dict[str, Any]:
            """Run one step (with its retries): what it answered or how it failed, and its trace entry."""
            step = self.config.steps[name]
            agent = self.agents.get(step.agent) if step.is_agent else None
            # A copy for this run: the same agent may be working in another step at the same time
            ran = agent.fork() if agent is not None else None
            started = time.monotonic()
            where = {"flow": self.name, "step": name, "agent": agent.name if agent else None, "type": step.type,
                     "round": runs.get(name, 0) + 1}
            # Only for showing: everything else goes by the names above
            title = self.title_of(step)
            titled = {} if title is None else {"title": title}
            emit_one({"event": "step", **where, **titled, "from": [a.source for a in inbox if a.source != INPUT],
                      **({"subflow": step.flow} if step.is_flow else {})})
            entry: dict[str, Any] = {
                "step": name, "type": step.type, "agent": agent.name if agent else None, **titled,
                "model": agent.llm.get_model() if agent else None, "round": runs.get(name, 0) + 1,
                "tool_calls": [], "memory": [], "route": None, "next": [], "skipped": [], "dropped": [], "exit": False,
            }
            if step.is_flow:
                entry.update(flow=step.flow, trace=[])

            reply, failure, attempts = None, None, 0
            lock_cm = (
                step_lock(checkpoint.record.store, step.lock, checkpoint.record.id, step.lock_ttl, name)
                if step.lock and checkpoint is not None
                else nullcontext()
            )
            try:
                # Only nodes that can call a model wait for the monthly budget: a reply that sends what was
                # already paid for, or a function, still runs
                if step.is_agent or step.is_flow:
                    check_step_budget(name)
                with lock_cm, asking_as(where["agent"], name):
                    while True:
                        attempts += 1
                        try:
                            if ran is not None:
                                # In a loop an agent sees its previous answer, unless each round is a new piece of work;
                                # with keep_context it carries on with its whole conversation from the last round
                                previous = last_output.get(name) if step.params.get("previous_answer", True) else None
                                resume = conversations.get(name) if step.params.get("keep_context") else None
                                reply = self._run_agent(ran, step, input_text, inbox, previous, session_id,
                                                        query, watched, where, cancel, budget, resume,
                                                        checkpoint.agent(name) if checkpoint is not None else None)
                                if step.params.get("keep_context") and ran.last_conversation is not None:
                                    conversations[name] = ran.last_conversation
                            elif step.is_flow:
                                with budget_scope(f"{name}#{entry['round']}"):
                                    reply = self._run_subflow(step, input_text, inbox, last_output, session_id, query,
                                                              watched, cancel, depth, entry,
                                                              checkpoint.child(name) if checkpoint is not None else None,
                                                              budget)
                            else:
                                with self._replaying(checkpoint, name, where["round"]):
                                    reply = self._run_node(step, input_text, inbox, last_output, session_id, emit_one,
                                                           where, cancel, lambda: more_rounds(name), trace)
                            break
                        except Stopped:
                            failure = Stopped()
                            break
                        except Waiting as w:
                            failure = w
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
            except Waiting as w:
                failure = w
            if attempts > 1:
                entry["attempts"] = attempts
            if ran is not None:
                entry["tool_calls"] = scrub_value([r.to_trace() for r in ran.last_tool_calls])
                entry["memory"] = [vars(e) for e in ran.last_memory_events]
                if ran.last_thinking:
                    entry["thinking"] = "\n\n".join(ran.last_thinking)
                entry["turns"] = scrub_value([dict(t) for t in ran.last_turns])
                if ran.last_subagents:
                    entry["subagents"] = list(ran.last_subagents)
                entry["warnings"] = list(ran.last_warnings)
                if ran.last_cut_short:
                    entry["cut_short"] = ran.last_cut_short
                entry["tokens"] = token_totals(ran.last_turns, ran.llm)
                if ran.last_cost:
                    entry["cost"] = round(ran.last_cost, 6)
                    charge_step_budget(self.name, name, entry["round"], ran.last_cost)
            entry["elapsed"] = round(time.monotonic() - started, 3)
            return {"name": name, "step": step, "agent": ran, "shared_agent": agent if ran is not None else None,
                    "where": where, "entry": entry, "reply": reply, "failure": failure}

        shown_names = self.titles()

        def next_shown(entry: dict[str, Any]) -> list[str]:
            """Where a step's answer goes, for people: only steps whose own lines they see."""
            return [shown_names[to] for to in entry["next"] if shown_names.get(to)]

        finished_rounds: set[tuple[str, int]] = {
            (e["step"], e["round"])
            for e in trace
            if e.get("step") is not None and e.get("round") is not None
        }

        def finish(done: dict[str, Any]) -> FlowResult | None:
            """Send a step's answer (or error) on, in the order steps would have run one at a time. A result ends the flow."""
            name, step, ran, where, entry = done["name"], done["step"], done["agent"], done["where"], done["entry"]
            step_round = (name, entry["round"])
            invariant(
                step_round not in finished_rounds,
                "flow step finished twice in the same round",
                lambda name=name, r=entry["round"]: f"step '{name}' of flow '{self.name}' round {r}",
            )
            finished_rounds.add(step_round)
            if done.get("shared_agent") is not None and ran is not None:
                done["shared_agent"].adopt(ran)
            reply, failure = done["reply"], done["failure"]
            if isinstance(failure, Waiting):
                if failure.step is None:
                    failure.step = name
                raise failure
            runs[name] = runs.get(name, 0) + 1
            in_batch.discard(name)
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
                    self._save(final, query, session_id, checkpoint)
                    return self._finished(FlowResult(error, trace), checkpoint)
                entry["next"] = deliver(name, [step.on_error], error, entry, error=True)
                emit({"event": "step_done", **where, "elapsed": entry["elapsed"], "route": None,
                      "next": entry["next"], "next_shown": next_shown(entry), "dropped": entry["dropped"],
                      "exit": False, "error": message})
                if not entry["next"]:
                    results.append((name, error))
                return None

            called = {call["name"] for call in entry["tool_calls"] if not call["is_error"]}
            if step.routes:
                route, output, how = pick_route(step.routes, reply, called)
                entry["route"] = {"label": route.label, "to": route.to, "how": how}
                targets = [route.to]
            else:
                output = reply.strip()
                targets, entry["skipped"] = take_edges(step.next, output, called)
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

            cut = {"cut_short": entry["cut_short"]} if entry.get("cut_short") else {}
            if EXIT in targets:
                entry["exit"] = True
                emit({"event": "step_done", **where, "elapsed": entry["elapsed"], "route": entry["route"],
                      "next": [], "dropped": [], "exit": True, "preview": output[:PREVIEW_CHARS],
                      **answer_of(step, output, targets), **cut})
                self._save(final, query, session_id, checkpoint)
                return self._finished(FlowResult(output, trace), checkpoint)

            entry["next"] = deliver(name, targets, output, entry)
            emit({"event": "step_done", **where, "elapsed": entry["elapsed"], "route": entry["route"],
                  "next": entry["next"], "next_shown": next_shown(entry), "skipped": entry["skipped"],
                  "dropped": entry["dropped"], "exit": False,
                  "preview": output[:PREVIEW_CHARS], **answer_of(step, output, targets), **cut})
            if not entry["next"]:
                results.append((name, output))
            return None

        # Steps that are ready together (none waits on another) run at the same time, unless parallel = false
        parallel = self.config.params.get("parallel", True) is not False
        steps_run = 0
        while pending and steps_run < MAX_STEP_RUNS:
            if checkpoint is not None:
                checkpoint.save(self._state(pending, last_output, runs, loop_counts, results, trace, final, gave_up, extra))
            if cancel is not None and cancel.is_set():
                self._save(final, query, session_id, checkpoint, stopped=True)
                raise FlowError(f"Stopped before step '{self._next_ready(pending)}' of flow '{self.name}'",
                                self.name, None, trace, stopped=True)
            batch = self._ready(pending) if parallel else [self._next_ready(pending)]
            batch = batch[:MAX_STEP_RUNS - steps_run]
            if isolate is not None and any(self.config.steps[name].isolation != "none" for name in batch):
                isolate()
                isolate = None
            active = set(pending) | set(batch)
            inboxes = [(name, pending.pop(name)) for name in batch]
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
                outcomes = [execute(*inboxes[0])]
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
                            slot_outcomes[idx] = ctx.run(execute, step_name, step_inbox)
                        except BaseException as exc:  # pragma: no cover - execute catches normal errors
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
                            failure = outcome.get("failure")
                            if isinstance(failure, Stopped) or (isinstance(failure, FlowError) and failure.stopped):
                                if isinstance(failure, Stopped) and outcome["agent"] is not None:
                                    halted[name] = (outcome["agent"], outcome["entry"])
                                pending[name] = inbox
                                continue
                            try:
                                finish(outcome)
                            except FlowError:
                                if outcome["agent"] is not None:
                                    halted[name] = (outcome["agent"], outcome["entry"])
                        else:
                            pending[name] = inbox
                            if not done_events[idx].is_set():
                                abandoned.append(name)

                    if checkpoint is not None:
                        checkpoint.save(
                            self._state(pending, last_output, runs, loop_counts, results, trace, final, gave_up, extra)
                        )
                    self._save(final, query, session_id, checkpoint, halted, stopped=True)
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
            in_batch.clear()
            in_batch.update(done["name"] for done in outcomes)
            first_error: FlowError | None = None
            for done in outcomes:
                try:
                    result = finish(done)
                except FlowError as exc:
                    if done["agent"] is not None:
                        halted[done["name"]] = (done["agent"], done["entry"])
                    if first_error is None:
                        first_error = exc
                    continue
                if result is not None and first_error is None:
                    in_batch.clear()
                    return result
            in_batch.clear()
            if first_error is not None:
                self._save(final, query, session_id, checkpoint, halted, first_error.stopped)
                raise first_error
        if pending:
            trace.append({"step": None, "error": f"stopped after {MAX_STEP_RUNS} steps"})

        self._save(final, query, session_id, checkpoint)
        if not results:
            return self._finished(FlowResult(trace[-1].get("output", "") if trace else "", trace), checkpoint)
        if len(results) == 1:
            return self._finished(FlowResult(results[0][1], trace), checkpoint)
        return self._finished(FlowResult("\n\n".join(f"## {name}\n\n{text}" for name, text in results), trace),
                              checkpoint)

    def _run_agent(self, agent: Agent, step: StepConfig, input_text: str, inbox: list[Arrival],
                   previous: str | None, session_id: str | None, query: str, emit, where,
                   cancel: threading.Event | None = None, budget: Budget | None = None,
                   resume: Conversation | None = None, checkpoint=None) -> str:
        # Carrying on: it has the request and its own work already, so it gets only what's new
        message = self._feedback(inbox) if resume is not None else self._compose(input_text, inbox, previous)
        # Only when someone is watching: it also makes the agent stream its reply
        # The event's own step and agent win: an agent it hands a task to reports under its own name
        agent.on_event = (lambda event: emit({**where, **event})) if emit else None
        agent.cancel = cancel  # type: ignore[assignment]  # Agent.cancel is initialized to None without annotation
        agent.parent_budget = budget
        usual = agent.llm
        if step.params.get("output_schema"):
            # The node's own shape for the answer wins over the agent's (this is the node's copy of the agent)
            agent.output_schema = load_schema(step.params["output_schema"], getattr(self, "root", None))
        after = step.params.get("escalate_after")
        stronger = getattr(agent, "escalate_llm", None)
        if stronger is not None and isinstance(after, int) and where.get("round", 1) > after:
            # Sent back `after` times already: this round runs on the agent's stronger model, same conversation
            agent.llm = stronger
            if emit:
                emit({**where, "event": "warning", "text": f"{agent.name}: round {where.get('round')} runs on "
                                                          f"{stronger.get_model()} (sent back {after} times)"})
        try:
            return agent.message(message, injected_prompt=route_prompt(step.routes) or "", session_id=session_id,
                                 query=query, save=False, timeout=step.timeout, resume=resume,
                                 checkpoint=checkpoint)
        finally:
            agent.llm = usual
            agent.on_event = None
            agent.cancel = None
            agent.parent_budget = None

    @staticmethod
    def _finished(result: FlowResult, checkpoint) -> FlowResult:
        if checkpoint is not None:
            checkpoint.save({"done": True, "output": result.output, "trace": result.trace})
        return result

    @staticmethod
    def _state(pending, last_output, runs, loop_counts, results, trace, final, gave_up, extra) -> dict[str, Any]:
        """Everything run() needs to carry on, as JSON."""
        return {
            "done": False,
            "pending": {name: [[a.source, a.text, a.error] for a in arrivals] for name, arrivals in pending.items()},
            "last_output": last_output, "runs": runs,
            "loop_counts": [[a, b, n] for (a, b), n in loop_counts.items()],
            "results": results, "trace": trace, "gave_up": gave_up,
            "extra_rounds": extra,
            "final": {name: {"agent": agent.name, "output": output, "answered": answered,
                             "tool_calls": [vars(c) for c in calls], "at": agent.answered_at,
                             "session": agent._provider_session(),
                             "entry": next((i for i, e in enumerate(trace) if e is entry), None)}
                      for name, (agent, output, answered, calls, entry) in final.items()},
        }

    def _restore(self, saved: dict[str, Any]):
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
                # A fork: the agent itself remembers the last conversation of whichever request it answered
                fork = agent.fork()
                fork.answered_at = f.get("at")
                # What its turn is saved with, besides the reply and the calls
                fork.last_turns = trace[index].get("turns", [])
                fork.last_subagents = trace[index].get("subagents", [])
                if f.get("session"):
                    fork.last_conversation = Conversation(
                        [Message(role="assistant", content=f["output"], raw=f["session"])], 0, None)
                final[name] = (fork, f["output"], f["answered"],
                               [ToolCallRecord(**c) for c in f["tool_calls"]], trace[index])
        return (pending, dict(saved.get("last_output", {})), dict(saved.get("runs", {})),
                {(a, b): n for a, b, n in saved.get("loop_counts", [])}, [tuple(r) for r in saved.get("results", [])],
                trace, final, list(saved.get("gave_up", [])), list(saved.get("extra_rounds", [])))

    def _run_subflow(self, step: StepConfig, input_text: str, inbox: list[Arrival], outputs: dict[str, str],
                     session_id: str | None, query: str, emit, cancel: threading.Event | None,
                     depth: int, entry: dict[str, Any], checkpoint=None, budget: Budget | None = None) -> str:
        """
        Run the flow a flow step names. It gets what an agent step would (the request, and what led
        here), or its `input` template filled in; `query` (what memories save) stays the user's.
        """
        flow = self.flows.get(step.flow)
        if flow is None:
            raise NodeError(f"there's no flow '{step.flow}' (flows/{step.flow}.toml)", retry=False)
        template = step.params.get("input")
        if template is not None:
            ctx = NodeContext(flow=self.name, step=step.name, request=persons_words(input_text),
                              inputs=[(a.source, a.text) for a in inbox], outputs=dict(outputs),
                              session_id=session_id, root=self.root, vars=self.vars, input=self._node_input(inbox),
                              reply_to=current_reply_to())
            text = ctx.render(str(template))
        else:
            text = self._compose(input_text, inbox, outputs.get(step.name))
        nested = (lambda event: emit({**event, "depth": event.get("depth", 0) + 1})) if emit else None
        workspace: str | None = None
        raw_ws = step.params.get("workspace")
        if raw_ws is not None:
            val = str(raw_ws)
            if val.startswith("@var:"):
                resolved = self.vars.get(val[5:])
                if resolved is None:
                    raise NodeError(f"workspace references undefined var '{val[5:]}'", retry=False)
                val = str(resolved)
            elif val.startswith("@env:"):
                resolved = os.environ.get(val[5:])
                if resolved is None:
                    raise NodeError(f"workspace references undefined env var '{val[5:]}'", retry=False)
                val = resolved
            ws_path = Path(val).expanduser()
            if not ws_path.is_absolute():
                ws_path = (self.root / ws_path).resolve()
            else:
                ws_path = ws_path.resolve()
            if not ws_path.is_dir():
                raise NodeError(f"workspace '{val}' isn't an existing folder", retry=False)
            workspace = str(ws_path)

        def run(stop: threading.Event | None) -> str:
            try:
                result = flow.run(text, session_id=session_id, query=query, on_event=nested, cancel=stop,
                                  depth=depth + 1, checkpoint=checkpoint, budget=budget, workspace=workspace)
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
        result: dict[str, Any] = {}

        # Time spent waiting for the person's answer doesn't count against the step's timeout
        clock = PausableClock()

        def work():
            try:
                with pause_on_ask(clock):
                    result["output"] = run(stop)
            except BaseException as e:
                result["error"] = e

        # With a copy of the context, so tools in it can still ask the person running the request (human.py)
        worker = threading.Thread(target=contextvars.copy_context().run, args=(work,), daemon=True)
        worker.start()
        while worker.is_alive() and clock.elapsed() < step.timeout:
            if cancel is not None and cancel.is_set():
                stop.set()
            worker.join(0.05)
        if worker.is_alive():
            stop.set()
            raise TimeoutError(f"timed out after {step.timeout:g}s")
        if "error" in result:
            raise result["error"]
        return result["output"]

    @staticmethod
    def _replaying(checkpoint, name: str, round_: int):
        """A node step that asks a durable question gets its answer when the run resumes (human.replaying)."""
        if checkpoint is None:
            return nullcontext()
        record = checkpoint.record
        digest = hashlib.sha256(f"{record.id}|{checkpoint.key}/{name}#{round_}".encode()).hexdigest()[:24]
        return replaying(f"node-{digest}", record.data.get("wait_answers") or {})

    def _run_node(self, step: StepConfig, input_text: str, inbox: list[Arrival], outputs: dict[str, str],
                  session_id: str | None, emit, where, cancel: threading.Event | None = None,
                  more_rounds: Callable[[], None] = lambda: None, trace: list[dict[str, Any]] | None = None) -> str:
        node_type = self.node_types.get(step.type)
        if node_type is None:
            raise NodeError(f"there's no node type '{step.type}'")
        ctx = NodeContext(
            flow=self.name, step=step.name, request=persons_words(input_text),
            inputs=[(a.source, a.text) for a in inbox], outputs=dict(outputs), session_id=session_id,
            root=self.root, vars=self.vars, timeout=step.timeout, emit=lambda event: emit({**event, **where}),
            input=self._node_input(inbox), cancel=cancel, reply_to=current_reply_to(),
            more_rounds=more_rounds,
            tool_calls={e["step"]: e.get("tool_calls") or [] for e in trace or [] if e.get("step")},
            trace=list(trace or []), titles=self.titles(),
        )
        if step.timeout is None:
            return node_type.run(ctx.input, step.params, ctx)
        # A node can't be stopped from outside, so one that runs out of time is left to finish on its own
        result: dict[str, Any] = {}

        # Time spent waiting for the person's answer (a merge's "commit these files?") doesn't count
        clock = PausableClock()

        def work():
            try:
                with pause_on_ask(clock):
                    result["output"] = node_type.run(ctx.input, step.params, ctx)
            except BaseException as e:
                result["error"] = e

        # With a copy of the context, so tools in it can still ask the person running the request (human.py)
        worker = threading.Thread(target=contextvars.copy_context().run, args=(work,), daemon=True)
        worker.start()
        while worker.is_alive():
            if cancel is not None and cancel.is_set():
                raise Stopped()
            remaining = step.timeout - clock.elapsed()
            if remaining <= 0:
                raise TimeoutError(f"timed out after {step.timeout:g}s")
            worker.join(min(0.1, remaining))
        if "error" in result:
            raise result["error"]
        return result["output"]

    @staticmethod
    def _node_input(inbox: list[Arrival]) -> str:
        """A node's input: what arrived, or each arrival under its sender's name when several did."""
        if len(inbox) == 1:
            return inbox[0].text
        return "\n\n".join(f"## {'Error from' if a.error else 'From'} {a.source}\n\n{a.text}"
                           if a.source != INPUT else f"## Request\n\n{a.text}" for a in inbox)

    @staticmethod
    def _save(final, query: str, session_id: str | None, checkpoint=None, halted: dict[str, Any] | None = None,
              stopped: bool = False) -> None:
        """
        Save each step's final answer, so rounds of a loop don't each become a memory. When the request was `stopped`
        or failed, `halted` has the agents that were at work ({step: (agent, entry)}): what they had said is saved too,
        and replaced when the request is carried on.
        """
        halted = halted or {}
        turns = {name: step for name, step in final.items() if name not in halted}
        for name, (agent, entry) in halted.items():
            error = entry.get("error") or "Stopped"
            # Models read it, and an error may name what it was refused with
            ended = ("stopped by the person" if error == "Stopped"
                     else f"failed: {clip(' '.join(scrub_secrets(error).split()), MAX_ERROR_CHARS)}")
            # With its answer of an earlier round, and what it did for that
            _, output, _, calls, _ = final.get(name) or (None, "", None, [], None)
            turns[name] = (agent, f"{output}\n\n[{ended}]".strip(), False,
                           [*calls, *agent.last_tool_calls], entry)
        for name, (agent, output, answered, tool_calls, entry) in turns.items():
            if agent.memories:
                run = f"{checkpoint.record.id}/{checkpoint.key}/{name}" if checkpoint is not None else ""
                entry["memory"] += [vars(e) for e in agent.save(query, output, session_id, answered, tool_calls, run,
                                                                stopped or name in halted)]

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

    @staticmethod
    def _feedback(inbox: list[Arrival]) -> str:
        """What an agent carrying on its conversation is sent: what came back since its last answer."""
        parts = [f"## {'Error from' if a.error else 'From'} {a.source}\n\n{a.text}" for a in inbox
                 if a.source != INPUT and (a.error or a.text.strip())]
        return "\n\n".join(parts) or "Carry on."

    @staticmethod
    def _compose(input_text: str, inbox: list[Arrival], previous: str | None) -> str:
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
