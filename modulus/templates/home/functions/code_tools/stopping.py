# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Whether the work under way was stopped (the step a person stops, and a merge that ends before its limit does), and where its
progress is shown.
"""

import contextvars
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager

from modulus.core.resources.human import PausableClock, clocks_paused, pause_on_ask

# What tells the tests a flow step's request was stopped (check, baseline and merge set it from their ctx)
_step_stopped: dict[str, Callable[[], bool]] = {}
# A flow step's log (ctx.log), set by the steps that run commands (check), for their progress
_step_log: dict[str, Callable[[str], None]] = {}
# Set in work that goes on after its request (a queued merge): the step running now is another request's
after_request: contextvars.ContextVar[bool] = contextvars.ContextVar("modulus_code_after_request", default=False)


def stop_flag() -> Callable[[], bool] | None:
    """Whether the request running this tool was stopped (Ctrl+C), when a tool call is running."""
    from modulus.core.resources.agent import running_agent
    agent = running_agent()
    cancel = agent.cancel if agent is not None else None
    return cancel.is_set if cancel is not None else None


def progress_reporter() -> Callable[[str], None] | None:
    """Where a long command's latest output line goes: the running agent's progress (watchdog + log event), or the flow step's log."""
    from modulus.core.resources.agent import report_progress, running_agent
    agent = running_agent()
    if agent is not None:
        return lambda text: report_progress(text, agent=agent)
    return None if after_request.get() else _step_log.get("now")


def watch_step(ctx) -> None:
    """Let what a flow step runs stop with its request, and show its progress in the step's log."""
    if ctx is not None and hasattr(ctx, "stopped"):
        _step_stopped["now"] = ctx.stopped
    else:
        _step_stopped.pop("now", None)
    if ctx is not None and hasattr(ctx, "log"):
        _step_log["now"] = ctx.log


# The merge step's own stop flag (see merge_in_time), for this merge only: _step_stopped is shared by every task of
# the chat, and one task's merge running out of time must not stop another's check
_merge_stopped: contextvars.ContextVar[Callable[[], bool] | None] = contextvars.ContextVar(
    "modulus_merge_stopped", default=None)


def stop_check() -> Callable[[], bool] | None:
    """What tells a command run now to stop: the merge's request or limit, the running agent's request, or the step's."""
    return _merge_stopped.get() or stop_flag() or _step_stopped.get("now")


# How long before the merge step's time limit the merge stops itself, at most (seconds): a stop is seen between git
# commands, and each takes a moment. Cleaning up isn't in it, since the clock stands still for that
MERGE_STOPS_EARLY = 30


@contextmanager
def merge_in_time(ctx) -> Iterator[None]:
    """
    Stop what the merge runs a little before the step's time limit. The flow engine can only walk away from a step
    that runs out of time, leaving it to go on unseen: its tests running, its worktrees there, and the change still
    to be applied. Stopping itself, the merge cleans up and says where the work is, however long that takes: the
    step's clock stands still from then on.
    """
    limit = getattr(ctx, "timeout", None)
    if not limit:
        yield
        return
    clock, late = PausableClock(), False
    request_stopped = getattr(ctx, "stopped", lambda: False)
    with ExitStack() as cleaning_up:
        def stopped() -> bool:
            nonlocal late
            if not late and clock.elapsed() >= limit - min(MERGE_STOPS_EARLY, limit / 4):
                late = True
                cleaning_up.enter_context(clocks_paused())
            return late or request_stopped()

        token = _merge_stopped.set(stopped)
        try:
            with pause_on_ask(clock):
                yield
        finally:
            _merge_stopped.reset(token)
