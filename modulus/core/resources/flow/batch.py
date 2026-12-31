# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Runs the steps of a flow that are ready together, at the same time, and passes on their answers one after another, in the
order the steps would have run in. When the request is stopped meanwhile, what finished is kept for the resume.
"""
import contextvars
import sys
import threading
import time
from typing import NoReturn

from modulus.core.resources.agent.stopping import Stopped
from modulus.core.resources.flow.arrivals import Arrival
from modulus.core.resources.flow.delivery import finish_step
from modulus.core.resources.flow.outcome import FlowError, FlowResult
from modulus.core.resources.flow.run import FlowRun
from modulus.core.resources.flow.steps import StepDone, run_step

# Steps that may run at the same time in one flow
MAX_PARALLEL_STEPS = 8
# How long a stopped flow waits for the steps still running to finish, before it abandons them
CANCEL_GRACE_SECONDS = 2.0


class _ParallelStep:
    """A step on a thread of its own, a daemon: a stuck step can't hold up a stop, or the program's exit."""

    def __init__(self, run: FlowRun, name: str, inbox: list[Arrival], slots: threading.Semaphore):
        self.name = name
        self.inbox = inbox
        self.ended = threading.Event()
        # What came of it, once it ended: neither when the request was stopped before its turn
        self.done: StepDone | None = None
        self.error: BaseException | None = None
        threading.Thread(target=contextvars.copy_context().run, args=(self._work, run, slots), daemon=True,
                         name=f"flow-{run.flow.name}-{name}").start()

    def _work(self, run: FlowRun, slots: threading.Semaphore) -> None:
        with slots:
            try:
                if not run.stopped:
                    self.done = run_step(run, self.name, self.inbox)
            except BaseException as e:  # what run_step doesn't keep as the step's own failure
                self.error = e
            finally:
                self.ended.set()


def run_batch(run: FlowRun, inboxes: list[tuple[str, list[Arrival]]]) -> list[StepDone]:
    """Run each step on what it received. Raises FlowError when the request is stopped while several run."""
    if len(inboxes) == 1:
        return [run_step(run, *inboxes[0])]
    slots = threading.Semaphore(MAX_PARALLEL_STEPS)
    steps = [_ParallelStep(run, name, inbox, slots) for name, inbox in inboxes]
    if not _all_ended(run, steps):
        _stop_batch(run, steps)
    for step in steps:
        if step.error is not None:
            raise step.error
    return [step.done for step in steps if step.done is not None]


def _all_ended(run: FlowRun, steps: list[_ParallelStep]) -> bool:
    """Wait for the steps to end; False as soon as the request is stopped."""
    for step in steps:
        while not step.ended.wait(timeout=0.05):
            if run.stopped:
                return False
    return not run.stopped


def _stop_batch(run: FlowRun, steps: list[_ParallelStep]) -> NoReturn:
    """Give the steps a moment to finish, pass on what those that did answered, and leave the others for the resume."""
    deadline = time.monotonic() + CANCEL_GRACE_SECONDS
    for step in steps:
        step.ended.wait(timeout=max(0.0, deadline - time.monotonic()))

    halted, abandoned = {}, []
    for step in steps:
        ended, done = step.ended.is_set(), step.done
        if not ended or step.error is not None or done is None:
            run.pending[step.name] = step.inbox
            if not ended:
                abandoned.append(step.name)
        elif isinstance(done.failure, Stopped) or (isinstance(done.failure, FlowError) and done.failure.stopped):
            run.pending[step.name] = step.inbox
            if isinstance(done.failure, Stopped) and done.agent is not None:
                halted[step.name] = (done.agent, done.entry)
        else:
            try:
                finish_step(run, done)
            except FlowError:
                if done.agent is not None:
                    halted[step.name] = (done.agent, done.entry)

    run.save_progress()
    run.remember(halted, stopped=True)
    flow = run.flow.name
    if not abandoned:
        raise FlowError(f"Stopped after parallel steps of flow '{flow}'", flow, None, run.trace, stopped=True)
    names = ", ".join(abandoned)
    print(f"[modulus] warning: stopped flow '{flow}' while parallel step(s) {names} were still running after "
          f"{CANCEL_GRACE_SECONDS:.1f}s grace period; they may run again on resume", file=sys.stderr)
    raise FlowError(f"Stopped during parallel steps of flow '{flow}' (abandoned: {names})", flow, abandoned[0],
                    run.trace, stopped=True)


def finish_batch(run: FlowRun, batch: list[StepDone]) -> FlowResult | None:
    """
    Pass on what each step answered, in the order the steps would have run in one after another: the first that exits or
    fails ends the flow. A failed flow has the other steps' answers in its record too. Memories are saved before the run
    is marked done, once: a run that ends in between is resumed, and a done one never saves any again.
    """
    run.in_batch = {done.name for done in batch}
    halted, first_error = {}, None
    for done in batch:
        try:
            output = finish_step(run, done)
        except FlowError as e:
            if done.agent is not None:
                halted[done.name] = (done.agent, done.entry)
            first_error = first_error or e
            continue
        if output is not None and first_error is None:
            run.remember()
            return run.finished(output)
    run.in_batch.clear()
    if first_error is not None:
        run.remember(halted, first_error.stopped)
        raise first_error
    return None
