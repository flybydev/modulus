# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Runs one step of a flow, an agent, another flow or a node, with its retries, its lock and its time limit. What it
answered isn't passed on here: steps may run at the same time, and their answers are taken one at a time (delivery.py).
"""
import contextvars
import hashlib
import os
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from modulus.core.approvals.scope import persons_words
from modulus.core.budget import budget_scope, charge_step_budget, check_step_budget
from modulus.core.crash import scrub_value
from modulus.core.models.flow import StepConfig
from modulus.core.nodes import NodeContext, NodeError
from modulus.core.reply import current_reply_to
from modulus.core.resources.agent.stopping import Stopped
from modulus.core.resources.agent.structured import load_schema
from modulus.core.resources.flow.arrivals import INPUT, Arrival, compose, feedback, node_input
from modulus.core.resources.flow.outcome import FlowError, error_text
from modulus.core.resources.flow.routing import route_prompt
from modulus.core.resources.flow.run import FlowRun
from modulus.core.resources.human import PausableClock, Waiting, asking_as, pause_on_ask, replaying
from modulus.core.state.locks import step_lock

if TYPE_CHECKING:
    from modulus.core.resources.agent import Agent
    from modulus.core.resources.flow.engine import Flow


@dataclass
class StepDone:
    """A step that ran: what it answered, or how it failed."""
    name: str
    step: StepConfig
    # What its events say of it: the flow, the step, its agent and the round
    where: dict[str, Any]
    # Its entry in the trace
    entry: dict[str, Any]
    # The flow's agent, and the copy of it that ran: the same agent may be working in another step at the same time
    shared_agent: "Agent | None"
    agent: "Agent | None"
    reply: str = ""
    failure: Exception | None = None


def run_step(run: FlowRun, name: str, inbox: list[Arrival]) -> StepDone:
    """Run one step on what it received, and note in its trace entry what that took."""
    started = time.monotonic()
    done = _start(run, name, inbox)
    step, entry = done.step, done.entry
    lock = (step_lock(run.checkpoint.record.store, step.lock, run.checkpoint.record.id, step.lock_ttl, name)
            if step.lock and run.checkpoint is not None else nullcontext())
    try:
        # Only nodes that can call a model wait for the monthly budget: a reply that sends what was
        # already paid for, or a function, still runs
        if step.is_agent or step.is_flow:
            check_step_budget(name)
        with lock, asking_as(done.where["agent"], name):
            _run_with_retries(run, done, inbox)
    except Waiting as w:
        done.failure = w
    if done.agent is not None:
        _note_agents_work(entry, done.agent)
        if done.agent.last_cost:
            entry["cost"] = round(done.agent.last_cost, 6)
            charge_step_budget(run.flow.name, name, entry["round"], done.agent.last_cost)
    entry["elapsed"] = round(time.monotonic() - started, 3)
    return done


def _start(run: FlowRun, name: str, inbox: list[Arrival]) -> StepDone:
    flow, step = run.flow, run.flow.config.steps[name]
    agent = flow.agents.get(step.agent) if step.is_agent else None
    about = {"step": name, "agent": agent.name if agent else None, "type": step.type, "round": run.runs.get(name, 0) + 1}
    # Only for showing: everything else goes by the names above
    title = flow.title_of(step)
    titled = {} if title is None else {"title": title}
    where = {"flow": flow.name, **about}
    run.emit_from_step({"event": "step", **where, **titled, "from": [a.source for a in inbox if a.source != INPUT],
                        **({"subflow": step.flow} if step.is_flow else {})})
    entry = {**about, **titled, "model": agent.llm.get_model() if agent else None,
             "tool_calls": [], "memory": [], "route": None, "next": [], "skipped": [], "dropped": [], "exit": False}
    if step.is_flow:
        entry.update(flow=step.flow, trace=[])
    return StepDone(name, step, where, entry, agent, agent.fork() if agent is not None else None)


def _run_with_retries(run: FlowRun, done: StepDone, inbox: list[Arrival]) -> None:
    """Run the step until it answers, or fails for good: `retries` times more, each after twice the last one's wait."""
    step, attempts = done.step, 0
    while True:
        attempts += 1
        if attempts > 1:
            done.entry["attempts"] = attempts
        try:
            done.reply = _reply_of(run, done, inbox)
            done.failure = None
            return
        except (Stopped, Waiting) as e:
            done.failure = e
            return
        except Exception as e:
            done.failure = e
            if attempts > step.retries or not getattr(e, "retry", True):
                return
            delay = step.retry_delay * (2 ** (attempts - 1))
            run.emit_from_step({"event": "retry", **done.where, "attempt": attempts + 1, "error": error_text(e), "delay": delay})
            if run.cancel is None:
                time.sleep(delay)
            elif run.cancel.wait(delay):
                done.failure = Stopped()
                return


def _reply_of(run: FlowRun, done: StepDone, inbox: list[Arrival]) -> str:
    if done.agent is not None:
        return _run_agent(run, done, done.agent, inbox)
    if done.step.is_flow:
        with budget_scope(f"{done.name}#{done.entry['round']}"):
            return _run_subflow(run, done, inbox)
    with _replaying(run, done):
        return _run_node(run, done, inbox)


# ----------------------------
# A step that runs an agent
# ----------------------------

def _run_agent(run: FlowRun, done: StepDone, agent: "Agent", inbox: list[Arrival]) -> str:
    step, watched = done.step, run.watched
    keeps_context = step.params.get("keep_context")
    resume = run.conversations.get(done.name) if keeps_context else None
    if resume is not None:
        # Carrying on: it has the request and its own work already, so it gets only what's new
        message = feedback(inbox)
    else:
        # In a loop an agent sees its previous answer, unless each round is a new piece of work
        previous = run.last_output.get(done.name) if step.params.get("previous_answer", True) else None
        message = compose(run.input_text, inbox, previous)
    # Only when someone is watching: it also makes the agent stream its reply
    # The event's own step and agent win: an agent it hands a task to reports under its own name
    agent.on_event = (lambda event: watched({**done.where, **event})) if watched else None
    agent.cancel = run.cancel
    agent.parent_budget = run.budget
    if step.params.get("output_schema"):
        # The node's own shape for the answer wins over the agent's (this is the node's copy of the agent)
        agent.output_schema = load_schema(step.params["output_schema"], run.flow.root)
    usual = agent.llm
    _move_to_stronger_model(run, done, agent)
    try:
        reply = agent.message(message, injected_prompt=route_prompt(step.routes) or "", session_id=run.session_id,
                              query=run.query, save=False, timeout=step.timeout, resume=resume,
                              checkpoint=run.checkpoint.agent(done.name) if run.checkpoint is not None else None)
    finally:
        agent.llm = usual
        agent.on_event = None
        agent.cancel = None
        agent.parent_budget = None
    if keeps_context and agent.last_conversation is not None:
        run.conversations[done.name] = agent.last_conversation
    return reply


def _move_to_stronger_model(run: FlowRun, done: StepDone, agent: "Agent") -> None:
    """A step sent back `escalate_after` times already runs this round on its agent's stronger model, same conversation."""
    after, round_ = done.step.params.get("escalate_after"), done.where["round"]
    if agent.escalate_llm is None or not isinstance(after, int) or round_ <= after:
        return
    agent.llm = agent.escalate_llm
    if run.watched:
        run.watched({**done.where, "event": "warning",
                     "text": f"{agent.name}: round {round_} runs on {agent.llm.get_model()} (sent back {after} times)"})


def _note_agents_work(entry: dict[str, Any], agent: "Agent") -> None:
    entry["tool_calls"] = scrub_value([r.to_trace() for r in agent.last_tool_calls])
    entry["memory"] = [vars(e) for e in agent.last_memory_events]
    if agent.last_thinking:
        entry["thinking"] = "\n\n".join(agent.last_thinking)
    entry["turns"] = scrub_value([dict(t) for t in agent.last_turns])
    if agent.last_subagents:
        entry["subagents"] = list(agent.last_subagents)
    entry["warnings"] = list(agent.last_warnings)
    if agent.last_cut_short:
        entry["cut_short"] = agent.last_cut_short
    entry["tokens"] = token_totals(agent.last_turns, agent.llm)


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


# ----------------------------
# A step that runs another flow
# ----------------------------

def _run_subflow(run: FlowRun, done: StepDone, inbox: list[Arrival]) -> str:
    """
    Run the flow a flow step names. It gets what an agent step would (the request, and what led
    here), or its `input` template filled in; the query (what memories save) stays the user's.
    """
    step, watched = done.step, run.watched
    flow = run.flow.flows.get(step.flow)
    if flow is None:
        raise NodeError(f"there's no flow '{step.flow}' (flows/{step.flow}.toml)", retry=False)
    template = step.params.get("input")
    text = (compose(run.input_text, inbox, run.last_output.get(step.name)) if template is None
            else _node_context(run, step, inbox).render(str(template)))
    nested = (lambda event: watched({**event, "depth": event.get("depth", 0) + 1})) if watched else None
    workspace = _workspace_of(run.flow, step)
    checkpoint = run.checkpoint.child(done.name, done.entry["round"]) if run.checkpoint is not None else None

    def answer(stop: threading.Event | None) -> str:
        try:
            result = flow.run(text, session_id=run.session_id, query=run.query, on_event=nested, cancel=stop,
                              depth=run.depth + 1, checkpoint=checkpoint, budget=run.budget, workspace=workspace)
        except FlowError as e:
            done.entry["trace"] = e.trace
            if e.stopped:
                raise Stopped() from None
            raise NodeError(str(e)) from None
        done.entry["trace"] = result.trace
        return result.output

    if step.timeout is None:
        return answer(run.cancel)
    # The flow stops at its next step (or token) once its time is up, or the request is stopped
    stop = threading.Event()
    call = _TimedCall(lambda: answer(stop))
    while call.thread.is_alive() and call.clock.elapsed() < step.timeout:
        if run.stopped:
            stop.set()
        call.thread.join(0.05)
    if call.thread.is_alive():
        stop.set()
        raise TimeoutError(f"timed out after {step.timeout:g}s")
    return call.result()


def _workspace_of(flow: "Flow", step: StepConfig) -> str | None:
    """The folder a flow step's `workspace` names, for the flow to work in; None without one."""
    setting = step.params.get("workspace")
    if setting is None:
        return None
    folder = str(setting)
    for prefix, values, kind in (("@var:", flow.vars, "var"), ("@env:", os.environ, "env var")):
        if folder.startswith(prefix):
            name = folder.removeprefix(prefix)
            if values.get(name) is None:
                raise NodeError(f"workspace references undefined {kind} '{name}'", retry=False)
            folder = str(values[name])
            break
    path = (flow.root / Path(folder).expanduser()).resolve()
    if not path.is_dir():
        raise NodeError(f"workspace '{folder}' isn't an existing folder", retry=False)
    return str(path)


# ----------------------------
# A step that runs a node
# ----------------------------

def _run_node(run: FlowRun, done: StepDone, inbox: list[Arrival]) -> str:
    step = done.step
    node_type = run.flow.node_types.get(step.type)
    if node_type is None:
        raise NodeError(f"there's no node type '{step.type}'")
    ctx = _node_context(
        run, step, inbox, timeout=step.timeout, emit=lambda event: run.emit_from_step({**event, **done.where}),
        cancel=run.cancel, more_rounds=lambda: run.more_rounds(done.name),
        tool_calls={e["step"]: e.get("tool_calls") or [] for e in run.trace if e.get("step")},
        trace=list(run.trace), titles=run.flow.titles())
    if step.timeout is None:
        return node_type.run(ctx.input, step.params, ctx)
    # A node can't be stopped from outside, so one that runs out of time is left to finish on its own
    call = _TimedCall(lambda: node_type.run(ctx.input, step.params, ctx))
    while call.thread.is_alive():
        if run.stopped:
            raise Stopped()
        remaining = step.timeout - call.clock.elapsed()
        if remaining <= 0:
            raise TimeoutError(f"timed out after {step.timeout:g}s")
        call.thread.join(min(0.1, remaining))
    return call.result()


def _node_context(run: FlowRun, step: StepConfig, inbox: list[Arrival], **more: Any) -> NodeContext:
    """What a node, or a flow step's `input` template, can use of the run."""
    return NodeContext(flow=run.flow.name, step=step.name, request=persons_words(run.input_text),
                       inputs=[(a.source, a.text) for a in inbox], outputs=dict(run.last_output),
                       session_id=run.session_id, root=run.flow.root, vars=run.flow.vars, input=node_input(inbox),
                       reply_to=current_reply_to(), **more)


def _replaying(run: FlowRun, done: StepDone):
    """A node step that asks a durable question gets its answer when the run resumes (human.replaying)."""
    if run.checkpoint is None:
        return nullcontext()
    record = run.checkpoint.record
    where = f"{record.id}|{run.checkpoint.key}/{done.name}#{done.where['round']}"
    return replaying(f"node-{hashlib.sha256(where.encode()).hexdigest()[:24]}", record.data.get("wait_answers") or {})


class _TimedCall:
    """A call on a thread of its own, so that whoever waits for it can give up on it, by a clock that doesn't count the
    time spent waiting for the person's answer (a merge's "commit these files?")."""

    def __init__(self, call: Callable[[], str]):
        self.clock = PausableClock()
        self._call = call
        self._output = ""
        self._error: BaseException | None = None
        # With a copy of the context, so tools in it can still ask the person running the request (human.py)
        self.thread = threading.Thread(target=contextvars.copy_context().run, args=(self._work,), daemon=True)
        self.thread.start()

    def _work(self) -> None:
        try:
            with pause_on_ask(self.clock):
                self._output = self._call()
        except BaseException as e:
            self._error = e

    def result(self) -> str:
        """What it returned or raised, once its thread has ended."""
        if self._error is not None:
            raise self._error
        return self._output
