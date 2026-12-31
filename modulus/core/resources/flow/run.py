# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""One run of a flow: what it was asked, how far it has come, and how that is saved, carried on and remembered."""
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from modulus.core.crash import scrub_secrets
from modulus.core.resources.agent.budget import Budget
from modulus.core.resources.agent.conversation import Conversation
from modulus.core.resources.agent.records import ToolCallRecord
from modulus.core.resources.flow.arrivals import INPUT, Arrival
from modulus.core.resources.flow.outcome import FlowResult
from modulus.core.resources.llm.messages import Message
from modulus.core.resources.memory.conversation import clip

if TYPE_CHECKING:
    from modulus.core.resources.agent import Agent
    from modulus.core.resources.flow.engine import Flow
    from modulus.core.runs import Checkpoint

# How much of an error a failed agent's turn keeps in the conversation
MAX_ERROR_CHARS = 500


@dataclass
class FinalAnswer:
    """An agent step's latest answer, saved to its agent's memory when the flow ends."""
    agent: "Agent"
    output: str
    answered: bool
    tool_calls: list[ToolCallRecord]
    # Its entry in the trace, which says what was saved
    entry: dict[str, Any]


class FlowRun:
    """A run of `flow`. Its steps read it, and only the thread that runs the flow changes its progress (more_rounds aside)."""

    def __init__(self, flow: "Flow", input_text: str, *, query: str, session_id: str | None,
                 on_event: Callable[[dict[str, Any]], None] | None, cancel: threading.Event | None, depth: int,
                 checkpoint: "Checkpoint | None", budget: Budget):
        self.flow = flow
        self.input_text = input_text
        # What memories save as the request: the person's words, also in a flow that a flow step runs
        self.query = query
        self.session_id = session_id
        self.emit = on_event or (lambda event: None)
        self._emit_lock = threading.Lock()
        # None when nobody is watching: agents stream their replies only for someone
        self.watched = self.emit_from_step if on_event else None
        self.cancel = cancel
        # How many flows this one runs in
        self.depth = depth
        self.checkpoint = checkpoint
        self.budget = budget

        # What each step that is still to run has received
        self.pending: dict[str, list[Arrival]] = {name: [Arrival(INPUT, input_text)] for name in flow.starts}
        self.last_output: dict[str, str] = {}
        # How often each step has run, and each loop edge was followed
        self.runs: dict[str, int] = {}
        self.loop_counts: dict[tuple[str, str], int] = {}
        # The outputs that went to no other step: together they are the flow's
        self.results: list[tuple[str, str]] = []
        self.trace: list[dict[str, Any]] = []
        self.final: dict[str, FinalAnswer] = {}
        # The step whose dropped edge went to on_max_rounds: only the first one does, until more rounds are granted
        self.gave_up: list[str] = []
        # Steps that called ctx.more_rounds(): each allows every loop max_rounds more
        self.extra_rounds: list[str] = []
        # Agent steps with keep_context: their conversation from the last round, to carry on from (in this run only)
        self.conversations: dict[str, Conversation] = {}
        # Steps that ran in the current batch and whose answer hasn't been passed on yet
        self.in_batch: set[str] = set()

    def emit_from_step(self, event: dict[str, Any]) -> None:
        """Tell whoever watches, one event at a time: steps may be running at the same time."""
        with self._emit_lock:
            self.emit(event)

    @property
    def stopped(self) -> bool:
        return self.cancel is not None and self.cancel.is_set()

    @property
    def max_rounds(self) -> int:
        return self.flow.config.max_rounds * (1 + len(self.extra_rounds))

    def more_rounds(self, name: str) -> None:
        self.extra_rounds.append(name)
        self.gave_up.clear()

    # ----------------------------
    # Its checkpoint
    # ----------------------------

    def save_progress(self) -> None:
        """Save everything a run needs to carry on from here, as JSON."""
        if self.checkpoint is None:
            return
        self.checkpoint.save({
            "done": False,
            "pending": {name: [[a.source, a.text, a.error] for a in arrivals] for name, arrivals in self.pending.items()},
            "last_output": self.last_output, "runs": self.runs,
            "loop_counts": [[a, b, n] for (a, b), n in self.loop_counts.items()],
            "results": self.results, "trace": self.trace, "gave_up": self.gave_up,
            "extra_rounds": self.extra_rounds,
            "final": {name: {"agent": last.agent.name, "output": last.output, "answered": last.answered,
                             "tool_calls": [vars(c) for c in last.tool_calls], "at": last.agent.answered_at,
                             "session": last.agent._provider_session(),
                             "entry": next((i for i, e in enumerate(self.trace) if e is last.entry), None)}
                      for name, last in self.final.items()},
        })

    def carry_on_from(self, saved: dict[str, Any]) -> None:
        """Take up what save_progress() saved. Steps that are no longer in the flow are left out."""
        self.trace = list(saved.get("trace", []))
        self.pending = {name: [Arrival(*a) for a in arrivals] for name, arrivals in saved.get("pending", {}).items()
                        if name in self.flow.config.steps}
        self.last_output = dict(saved.get("last_output", {}))
        self.runs = dict(saved.get("runs", {}))
        self.loop_counts = {(a, b): n for a, b, n in saved.get("loop_counts", [])}
        self.results = [tuple(r) for r in saved.get("results", [])]
        self.gave_up = list(saved.get("gave_up", []))
        self.extra_rounds = list(saved.get("extra_rounds", []))
        for name, last in saved.get("final", {}).items():
            agent, index = self.flow.agents.get(last.get("agent")), last.get("entry")
            if agent is not None and index is not None and index < len(self.trace):
                self.final[name] = self._final_answer(agent, last, self.trace[index])

    @staticmethod
    def _final_answer(agent: "Agent", last: dict[str, Any], entry: dict[str, Any]) -> FinalAnswer:
        # A fork: the agent itself remembers the last conversation of whichever request it answered
        fork = agent.fork()
        fork.answered_at = last.get("at")
        # What its turn is saved with, besides the reply and the calls
        fork.last_turns = entry.get("turns", [])
        fork.last_subagents = entry.get("subagents", [])
        if last.get("session"):
            fork.last_conversation = Conversation(
                [Message(role="assistant", content=last["output"], raw=last["session"])], 0, None)
        return FinalAnswer(fork, last["output"], last["answered"], [ToolCallRecord(**c) for c in last["tool_calls"]], entry)

    def finished(self, output: str) -> FlowResult:
        """The run's result, saved so that a run resumed after this returns it without running anything again."""
        if self.checkpoint is not None:
            self.checkpoint.save({"done": True, "output": output, "trace": self.trace})
        return FlowResult(output, self.trace)

    # ----------------------------
    # Its agents' memories
    # ----------------------------

    def remember(self, halted: "dict[str, tuple[Agent, dict[str, Any]]] | None" = None, stopped: bool = False) -> None:
        """
        Save each step's final answer, so rounds of a loop don't each become a memory. When the request was `stopped`
        or failed, `halted` has the agents that were at work ({step: (agent, entry)}): what they had said is saved too,
        and replaced when the request is carried on.
        """
        halted = halted or {}
        answers = {name: last for name, last in self.final.items() if name not in halted}
        for name, (agent, entry) in halted.items():
            answers[name] = self._cut_off_answer(name, agent, entry)
        for name, last in answers.items():
            if last.agent.memories:
                turn = f"{self.checkpoint.record.id}/{self.checkpoint.key}/{name}" if self.checkpoint is not None else ""
                last.entry["memory"] += [vars(e) for e in last.agent.save(
                    self.query, last.output, self.session_id, last.answered, last.tool_calls, turn, stopped or name in halted)]

    def _cut_off_answer(self, name: str, agent: "Agent", entry: dict[str, Any]) -> FinalAnswer:
        """What an agent that was stopped or failed leaves: its answer of an earlier round, what it did, and how it ended."""
        error = entry.get("error") or "Stopped"
        # Models read it, and an error may name what it was refused with
        ended = ("stopped by the person" if error == "Stopped"
                 else f"failed: {clip(' '.join(scrub_secrets(error).split()), MAX_ERROR_CHARS)}")
        earlier = self.final.get(name)
        output, tool_calls = (earlier.output, earlier.tool_calls) if earlier else ("", [])
        return FinalAnswer(agent, f"{output}\n\n[{ended}]".strip(), False, [*tool_calls, *agent.last_tool_calls], entry)
