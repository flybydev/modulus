# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Passes on what a step answered, or its error: to the steps that come next, to on_max_rounds, or out of the flow."""
import sys
import traceback
from typing import Any, cast

from modulus.core.invariants import invariant
from modulus.core.models.flow import EXIT, EdgeConfig
from modulus.core.resources.agent.records import MAX_ANSWER
from modulus.core.resources.agent.stopping import Stopped
from modulus.core.resources.flow.arrivals import Arrival
from modulus.core.resources.flow.graph import take_edges
from modulus.core.resources.flow.outcome import EXPECTED_ERRORS, FlowError, error_text
from modulus.core.resources.flow.routing import pick_route
from modulus.core.resources.flow.run import FinalAnswer, FlowRun
from modulus.core.resources.flow.steps import StepDone
from modulus.core.resources.human import Waiting

# step_done events carry the start of the step's output, for watching a run
PREVIEW_CHARS = 300


def finish_step(run: FlowRun, done: StepDone) -> str | None:
    """
    Put a step that ran in the trace, and pass on its answer or its error. Returns the flow's output when the step went
    to @exit. Ending the flow is left to the batch, where a step before this one may have failed.
    """
    flow, name, entry, failure = run.flow, done.name, done.entry, done.failure
    invariant(
        not any(e.get("step") == name and e.get("round") == entry["round"] for e in run.trace),
        "flow step finished twice in the same round",
        lambda: f"step '{name}' of flow '{flow.name}' round {entry['round']}",
    )
    if done.shared_agent is not None and done.agent is not None:
        done.shared_agent.adopt(done.agent)
    if isinstance(failure, Waiting):
        if failure.step is None:
            failure.step = name
        raise failure
    run.runs[name] = run.runs.get(name, 0) + 1
    run.in_batch.discard(name)
    run.trace.append(entry)
    if isinstance(failure, Stopped):
        entry.update(error="Stopped", output="")
        _tell_done(run, done, error="Stopped")
        raise FlowError(f"Stopped during step '{name}' of flow '{flow.name}'", flow.name, name, run.trace, stopped=True)
    if failure is not None:
        return _pass_on_error(run, done, failure)
    return _pass_on_answer(run, done)


def _pass_on_error(run: FlowRun, done: StepDone, failure: Exception) -> str | None:
    flow, name, entry, on_error = run.flow, done.name, done.entry, done.step.on_error
    message = error_text(failure)
    if not isinstance(failure, EXPECTED_ERRORS):
        print(f"[modulus] flow {flow.name}, step {name} failed:", file=sys.stderr)
        traceback.print_exception(type(failure), failure, failure.__traceback__, file=sys.stderr)
    entry.update(error=message, output="")
    if on_error is None:
        _tell_done(run, done, error=message)
        raise FlowError(f"Step '{name}' of flow '{flow.name}' failed: {message}", flow.name, name, run.trace)
    error = f"Step '{name}' failed: {message}"
    if on_error == EXIT:
        entry["exit"] = True
        _tell_done(run, done, error=message)
        return error
    entry["next"] = _deliver(run, done, [on_error], error, error=True)
    _tell_done(run, done, next_shown=_next_shown(run, done), error=message)
    if not entry["next"]:
        run.results.append((name, error))
    return None


def _pass_on_answer(run: FlowRun, done: StepDone) -> str | None:
    name, step, entry = done.name, done.step, done.entry
    called = {call["name"] for call in entry["tool_calls"] if not call["is_error"]}
    if step.routes:
        route, output, how = pick_route(step.routes, done.reply, called)
        entry["route"] = {"label": route.label, "to": route.to, "how": how}
        targets = [route.to]
    else:
        output = done.reply.strip()
        targets, entry["skipped"] = take_edges(cast(list[EdgeConfig], step.next), output, called)
    _note_answer(run, done, output)

    about = {"preview": output[:PREVIEW_CHARS]}
    if output and (step.is_agent or any(t in run.flow.config.steps and run.flow.config.steps[t].is_agent for t in targets)):
        # Beyond the preview, only an agent's answer and what an agent is sent to work on (why its last answer
        # came back, say): nobody reads the rest while the flow runs
        about["answer"] = output[:MAX_ANSWER]
    if entry.get("cut_short"):
        about["cut_short"] = entry["cut_short"]
    if EXIT in targets:
        entry["exit"] = True
        _tell_done(run, done, **about)
        return output
    entry["next"] = _deliver(run, done, targets, output)
    _tell_done(run, done, next_shown=_next_shown(run, done), skipped=entry["skipped"], **about)
    if not entry["next"]:
        run.results.append((name, output))
    return None


def _note_answer(run: FlowRun, done: StepDone, output: str) -> None:
    """Keep the step's answer for its next round, the steps after it, the trace and its agent's memory."""
    name, entry, agent = done.name, done.entry, done.agent
    previous, rounds = run.last_output.get(name), run.runs[name]
    if rounds > 1 and previous is not None and output.strip() == previous.strip():
        # Going round a loop without getting anywhere
        warning = f"same answer as its round {rounds - 1}: the loop isn't making progress"
        entry.setdefault("warnings", []).append(warning)
        run.emit({"event": "warning", **done.where, "text": warning})
    run.last_output[name] = output
    entry["output"] = output
    if agent is not None:
        if agent.last_stop_reason == "max_tokens":
            # Reasoning models spend max_tokens on thinking too, and can run out before answering
            entry["truncated"] = True
        run.final[name] = FinalAnswer(agent, output, agent.last_answered, list(agent.last_tool_calls), entry)


def _deliver(run: FlowRun, done: StepDone, targets: list[str], text: str, error: bool = False) -> list[str]:
    """Hand `text` to the steps in `targets` that have rounds left. Returns who received it."""
    flow, name, entry, max_rounds = run.flow, done.name, done.entry, run.max_rounds
    delivered = []
    for target in targets:
        if target not in flow.config.steps:
            continue
        edge = (name, target)
        followed = run.loop_counts.get(edge, 0) + 1 if edge in flow.loops else 0
        if _rounds_of(run, target) >= max_rounds or followed >= max_rounds:
            entry["dropped"].append(target)
            # The first edge to hit max_rounds goes to on_max_rounds, if the flow has one
            fallback = flow.config.on_max_rounds
            if (fallback in flow.config.steps and not run.gave_up and fallback != name
                    and _rounds_of(run, fallback) < max_rounds):
                run.gave_up.append(name)
                run.pending.setdefault(fallback, []).append(Arrival(name, text))
                delivered.append(fallback)
                entry["gave_up"] = fallback
            continue
        if followed:
            run.loop_counts[edge] = followed
            invariant(
                followed < run.max_rounds,
                "flow loop edge exceeded max_rounds",
                lambda edge=edge: f"({edge[0]} -> {edge[1]}) of flow '{flow.name}' "
                                  f"(max_rounds={flow.config.max_rounds}, extra={run.extra_rounds})",
            )
        run.pending.setdefault(target, []).append(Arrival(name, text, error))
        delivered.append(target)
    return delivered


def _rounds_of(run: FlowRun, name: str) -> int:
    """How often a step has run, also when it did in this batch and its answer is still to be passed on."""
    return run.runs.get(name, 0) + (name in run.in_batch)


def _next_shown(run: FlowRun, done: StepDone) -> list[str]:
    """Where a step's answer goes, for people: only steps whose own lines they see."""
    titles = run.flow.titles()
    return [titles[to] for to in done.entry["next"] if titles.get(to)]


def _tell_done(run: FlowRun, done: StepDone, **more: Any) -> None:
    entry = done.entry
    run.emit({"event": "step_done", **done.where, "elapsed": entry["elapsed"], "route": entry["route"],
              "next": entry["next"], "dropped": entry["dropped"], "exit": entry["exit"], **more})
