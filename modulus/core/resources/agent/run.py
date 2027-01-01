# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""One request on its way through the agent's loop: what its steps read and change, and telling the person and the model."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from modulus.core.resources.agent.request import CURRENT_REQUEST, Request
from modulus.core.resources.agent.rounds import Rounds
from modulus.core.resources.agent.stopping import Guard
from modulus.core.resources.agent.with_results import Questions
from modulus.core.resources.human import drain_interjections
from modulus.core.resources.llm.messages import Message, ToolResult
from modulus.core.resources.tool import ToolSpec

if TYPE_CHECKING:
    from modulus.core.resources.agent.agent import Agent


@dataclass
class AgentRun:
    """What a request has beyond its agent's settings and its record (`Agent.last_*`)."""

    agent: "Agent"
    # The whole conversation, earlier turns included. The request is the message at `start`, and its work comes after it
    messages: list[Message]
    system: str | None
    start: int
    # The agent adds to it when the model loads a tool (see deferred.py)
    tool_specs: list[ToolSpec]
    rounds: Rounds
    # The newest round's results, until the model is sent them
    unsent: list[ToolResult] = field(default_factory=list)
    # Whether the model that answered last keeps its own context (a fallback may not)
    manages_context: bool = False
    questions: Questions = field(default_factory=Questions)

    def __post_init__(self) -> None:
        llm = self.agent.llm
        self.emit: Callable[[dict[str, Any]], None] = self.agent.on_event or (lambda event: None)
        self.context: int | None = llm.context_window() if hasattr(llm, "context_window") else None
        self.guard = Guard(self.agent, self.warn)

    @property
    def max_turns(self) -> int:
        """The most model calls it makes: one for each round, and one to answer without tools."""
        return self.rounds.limit + 1

    def warn(self, text: str) -> None:
        """Tell the person, once."""
        if text not in self.agent.last_warnings:
            self.agent.last_warnings.append(text)
            self.emit({"event": "warning", "text": text})

    def tell(self, note: str) -> None:
        """
        Tell the model, with the newest thing it hasn't seen rather than in the system prompt: the provider's prompt cache
        stays valid. After a pass without tool calls that's a user message: the person's, a hook's or a correction.
        """
        newest = self.unsent[-1] if self.unsent else self.messages[-1]
        newest.content += note

    def interject(self, taken: Sequence[str] = ()) -> bool:
        """Add what the person said while it worked to the conversation: `taken`, and what waits. False: there's nothing."""
        queued = [*taken, *drain_interjections()]
        if not queued:
            return False
        text = "\n\n".join(queued)
        self.messages.append(Message(role="user", content=text))
        # It counts as their latest message (a helper's come from its caller)
        for said in queued if self.agent.depth == 0 else []:
            before = CURRENT_REQUEST.get()
            CURRENT_REQUEST.set(Request(said, (*before.earlier, ("user", before.text)), before.session_id)
                         if before is not None else Request(said))
        self.emit({"event": "interject", "text": text})
        return True
