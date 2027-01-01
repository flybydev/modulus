# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A round of tool calls: running what the model asked for (together when the calls only look, else one by one), noticing when it
goes round in circles, and adding the results to the conversation. A call that waits for a person's answer ends the request
with its round saved, and finish_round carries on from there.
"""

import contextvars
import json
import threading
import time
from collections import Counter
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from modulus.core.resources.agent.checkpoint import save_checkpoint
from modulus.core.resources.agent.records import DIFF_CHARS, EVENT_CHARS, ToolCallRecord, clip_result, tool_event
from modulus.core.resources.agent.stopping import ToolLimit, ToolTimedOut
from modulus.core.resources.agent.with_results import give_again
from modulus.core.resources.human import Waiting, asking_together, drain_interjections, pause_on_ask, steer_requested
from modulus.core.resources.llm.messages import Message, ToolCall, ToolResult

if TYPE_CHECKING:
    from modulus.core.resources.agent.agent import Agent
    from modulus.core.resources.agent.run import AgentRun

# The same tool call, with the same result, this many times in one step: probably going round in circles.
# The model is told so (not just the person watching), and after REPEAT_STOP times it has to answer.
REPEAT_WARNING = 3
REPEAT_STOP = 5
REPEAT_NOTE = ("\n\n[modulus: this is the {n}th time you've made exactly this call and got exactly this result. "
               "Doing it again won't change anything: read the result above, and fix what it says needs fixing "
               "somewhere else, or try another approach.]")
# Tool calls failing one after another, each a little different (an edit whose old text never matches, a command
# retried with new flags): no repeat above catches it, so after this many the model is told to step back
FAILURE_STREAK = 6
FAILURE_NOTE = ("\n\n[modulus: your last {n} tool calls all failed. Stop and rethink rather than trying another "
                "variation: read the file or the error again, check your assumptions, or ask the person.]")
# The most calls of one round that run at the same time
MOST_TOGETHER = 8

# A call's arguments as its tool takes them, and the purpose the model gave for it (see Agent._split_purpose)
Given = tuple[dict[str, Any] | None, str | None]


class ToolCalls:
    """Runs one request's tool calls, round after round."""

    def __init__(self, run: "AgentRun"):
        self._run = run
        # The tool whose call was repeated REPEAT_STOP times: the model has to answer now
        self.stuck: str | None = None
        self._repeated: Counter[str] = Counter()
        self._failed_in_a_row = 0
        # When the newest call started, or the newest round that ran together
        self._started = time.monotonic()

    def do(self, calls: list[ToolCall]) -> None:
        """Run one round of calls, and add their results to the conversation, then what the person said meanwhile."""
        run, agent = self._run, self._run.agent
        given = [agent._split_purpose(c.name, c.arguments) for c in calls]
        ran = self._run_together(calls, given) if self._can_run_together(calls) else None
        results: list[ToolResult] = []
        taken: list[str] = []       # what the person interrupted these calls with: it goes after their results
        for i, call in enumerate(calls):
            run.guard.check()
            own = given[i][0]
            arguments = json.dumps(own, ensure_ascii=False) if own is not None else call.raw_arguments
            if ran is not None:
                result = ran[i]
            # Interrupted for nothing (they selected that message, to edit it), the calls go on
            elif taken or steer_requested() and (taken := drain_interjections()):
                result = ToolResult(call.id, call.name, "Skipped: user interjected with a new message.", is_error=True)
            else:
                result = self._run_one(call, given[i], arguments, results, calls)
            results.append(result)
            run.emit({"event": "tool_done", "name": call.name, "is_error": result.is_error,
                      "result": clip_result(result.content, EVENT_CHARS), "elapsed": round(time.monotonic() - self._started, 3),
                      **({"diff": result.diff[:DIFF_CHARS]} if result.diff else {})})
            self._notice_circles(call, arguments, result)
        _record(agent, results, given)
        run.messages.append(Message(role="tool", tool_results=results))
        run.unsent = results
        run.interject(taken)
        if agent._restate:
            give_again(run.messages, run.start)
            agent._restate = "told"

    def _can_run_together(self, calls: list[ToolCall]) -> bool:
        """Several calls that only look (reading files, searching) or run in isolated worktrees."""
        tools = [self._run.agent.tools.get(c.name) for c in calls]
        return len(calls) > 1 and all(getattr(t, "read_only", False) or getattr(t, "isolation", None) == "worktree"
                                      for t in tools)

    def _run_together(self, calls: list[ToolCall], given: list[Given]) -> list[ToolResult]:
        run, agent, guard = self._run, self._run.agent, self._run.guard
        guard.check()
        guard.touch(f"tools:{','.join(c.name for c in calls)}")
        for call, (own, purpose) in zip(calls, given):
            run.emit(tool_event(call.name, own, json.dumps(own), purpose))
        self._started = time.monotonic()
        # Daemon threads (bounded by a semaphore) rather than ThreadPoolExecutor, because
        # concurrent.futures._python_exit joins all pool worker threads at interpreter shutdown
        # and would hang quitting on a stuck tool.
        slots = threading.Semaphore(MOST_TOGETHER)
        done = [threading.Event() for _ in calls]
        finished: dict[int, ToolResult] = {}
        failed: dict[int, BaseException] = {}

        def work(i: int, context: contextvars.Context) -> None:
            with slots:
                try:
                    finished[i] = context.run(agent._run_tool, calls[i])
                except BaseException as error:
                    failed[i] = error
                finally:
                    done[i].set()

        limit = self._time_limit()
        with pause_on_ask(limit), asking_together():
            for i in range(len(calls)):
                threading.Thread(target=work, args=(i, contextvars.copy_context()), daemon=True).start()
        guard.wait(done, limit)
        results: list[ToolResult] = []
        for i, call in enumerate(calls):
            if not done[i].is_set():
                results.append(self._timed_out(call))
            elif i in failed:
                error = failed[i]
                if isinstance(error, Waiting):
                    self._save_waiting(call, error, results, calls)
                raise error
            else:
                results.append(finished[i])
        guard.touch("processing")
        return results

    def _run_one(self, call: ToolCall, given: Given, arguments: str | None, results: list[ToolResult],
                 calls: list[ToolCall]) -> ToolResult:
        """Run a call after those of its round (`calls`) that gave `results`."""
        run, guard = self._run, self._run.guard
        own, purpose = given
        guard.touch(f"tool:{call.name}")
        run.emit(tool_event(call.name, own, arguments, purpose))
        self._started = time.monotonic()
        try:
            result = guard.run(run.agent._run_tool, call, limit=self._time_limit())
        except ToolTimedOut:
            result = self._timed_out(call)
        except Waiting as wait:
            self._save_waiting(call, wait, results, calls)
            raise
        guard.touch("processing")
        return result

    def _time_limit(self) -> ToolLimit | None:
        seconds = self._run.agent.tool_timeout
        return ToolLimit(seconds) if seconds and seconds > 0 else None

    def _timed_out(self, call: ToolCall) -> ToolResult:
        return ToolResult(call.id, call.name, f"Error: tool '{call.name}' timed out after {self._run.agent.tool_timeout:g}s",
                          is_error=True)

    def _notice_circles(self, call: ToolCall, arguments: str | None, result: ToolResult) -> None:
        """Tell the person and the model when it repeats a call that changes nothing, or when call after call fails."""
        key = f"{call.name} {arguments} -> {result.content}"
        self._repeated[key] += 1
        times = self._repeated[key]
        if times == REPEAT_WARNING:
            self._run.warn(f"called {call.name}({clip_result(arguments or '', 80)}) {REPEAT_WARNING} times with the same result")
        if times >= REPEAT_WARNING:
            result.content += REPEAT_NOTE.format(n=times)
        if times >= REPEAT_STOP:
            self.stuck = call.name
        self._failed_in_a_row = self._failed_in_a_row + 1 if result.is_error else 0
        if self._failed_in_a_row == FAILURE_STREAK:
            self._run.warn(f"{FAILURE_STREAK} tool calls failed in a row: it may be stuck")
            result.content += FAILURE_NOTE.format(n=FAILURE_STREAK)

    def _save_waiting(self, call: ToolCall, wait: Waiting, results: list[ToolResult], calls: list[ToolCall]) -> None:
        run = self._run
        arguments = {c.id: c.arguments for c in calls}
        # Its place in the round is after the results, which are those of the calls before it
        left = [{"id": c.id, "name": c.name, "arguments": c.arguments} for c in calls[len(results) + 1:]]
        save_checkpoint(run.agent, run.messages, run.start, run.system,
                        pending_wait=_waiting_round(call, wait, results, arguments, left))


def finish_round(agent: "Agent", saved: dict[str, Any], messages: list[Message]) -> None:
    """
    Finish the round of a saved request in which a call waited for a person's answer: the answer is that call's result, and
    the calls after it still have to run. One of them can wait in turn.
    """
    waiting = saved["pending_wait"]
    answers = agent._checkpoint.record.data.get("wait_answers", {}) if agent._checkpoint is not None else {}
    results: list[ToolResult] = []
    arguments: dict[str, Any] = {}
    for r in waiting.get("completed_results", []):
        results.append(ToolResult(r["id"], r["name"], r["content"], r.get("is_error", False)))
        arguments[r["id"]] = r.get("arguments", {})
    results.append(ToolResult(waiting["call_id"], waiting["call_name"], answers.get(waiting.get("wait_key", ""), "")))
    arguments[waiting["call_id"]] = waiting.get("call_arguments", {})
    left = list(waiting.get("remaining_calls", []))
    while left:
        following = left.pop(0)
        call = ToolCall(following["id"], following["name"], following.get("arguments", {}))
        try:
            result = agent._run_tool(call)
        except Waiting as wait:
            save_checkpoint(agent, messages, saved["start"], saved.get("system"),
                            pending_wait=_waiting_round(call, wait, results, arguments, left))
            raise
        results.append(result)
        arguments[call.id] = call.arguments
    _record(agent, results, [agent._split_purpose(r.name, arguments.get(r.tool_call_id, {})) for r in results])
    messages.append(Message(role="tool", content="\n".join(r.content for r in results), tool_results=results))


def _waiting_round(call: ToolCall, wait: Waiting, results: list[ToolResult], arguments: dict[str, Any],
                   left: list[dict[str, Any]]) -> dict[str, Any]:
    """
    A round as its checkpoint keeps it, for finish_round: the call that waits, the results before it (with the arguments of
    their calls, by id) and the calls left to run.
    """
    return {
        "call_id": call.id, "call_name": call.name, "call_arguments": call.arguments, "wait_key": wait.wait_key,
        "completed_results": [
            {"id": r.tool_call_id, "name": r.name, "arguments": arguments.get(r.tool_call_id, {}), "content": r.content,
             "is_error": r.is_error} for r in results],
        "remaining_calls": left,
    }


def _record(agent: "Agent", results: list[ToolResult], given: Sequence[Given]) -> None:
    """Keep a round's calls for the trace, in the turn that made them."""
    for result, (own, purpose) in zip(results, given):
        if agent.last_turns:
            agent.last_turns[-1].setdefault("calls", []).append(len(agent.last_tool_calls))
        agent.last_tool_calls.append(ToolCallRecord(result.name, own, result.content, result.is_error,
                                                    *agent._timings.pop(result.tool_call_id, (None, None)),
                                                    purpose=purpose))
