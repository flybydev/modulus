# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Memory an agent can use.

- `VectorMemory`: long-term notes, searched by meaning (embeddings). Agents recall the most
  relevant notes before answering and, by default, save each exchange afterwards.
- `ConversationMemory`: the recent turns of one session, in order, so follow-ups like
  "go back to where you were" make sense.
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from modulus.core.resources.llm.messages import Image


@dataclass
class MemoryItem:
    id: str
    text: str
    metadata: dict[str, Any] = field(default_factory=dict)
    created: float = 0.0
    # Similarity to the query (cosine, -1..1), only set on search results
    score: float | None = None

    def to_dict(self) -> dict[str, Any]:
        out = {"id": self.id, "text": self.text, "metadata": self.metadata, "created": self.created}
        if self.score is not None:
            out["score"] = round(self.score, 4)
        return out


@dataclass
class Turn:
    """One exchange in a conversation: what the user sent, which tools ran, and the reply."""
    user: str
    reply: str
    # {"name", "arguments", "result", "is_error"} per tool call, so the turn can be replayed
    tools: list[dict[str, Any]] = field(default_factory=list)
    at: float = 0.0
    # Images the person attached to the request
    images: list[Image] = field(default_factory=list)
    # What helper agents did for this turn ({"agent", "tool", "calls"}): kept for looking back (modulus
    # insights), never replayed to the model, whose history holds only its own calls
    helpers: list[dict[str, Any]] = field(default_factory=list)
    # The reply's Message.raw when it names a session its provider keeps (Claude Code), for a later request to resume
    session: dict[str, Any] | None = None
    # Who answered, in a conversation several agents share ("" in turns saved before 0.63)
    agent: str = ""
    # What it wrote before its tool calls, which the person saw too
    said: str = ""
    # Which step of which run answered. A turn whose request was stopped, or failed at it, gives way to the whole one,
    # which has the same, when the request is carried on
    run: str = ""
    stopped: bool = False

    def to_dict(self) -> dict[str, Any]:
        out = {"user": self.user, "reply": self.reply, "tools": self.tools, "at": self.at}
        if self.helpers:
            out["helpers"] = self.helpers
        if self.session:
            out["session"] = self.session
        for key in ("agent", "said", "run", "stopped"):
            if getattr(self, key):
                out[key] = getattr(self, key)
        return out


class Memory(ABC):
    type: str = ""

    def __init__(self, name: str):
        self.name = name

    @abstractmethod
    def describe(self) -> dict[str, Any]:
        """Summary for the editor's memory inspector."""


class VectorMemory(Memory):
    def __init__(self, name: str, top_k: int = 4, min_score: float = 0.3, read_only: bool = False):
        super().__init__(name)
        self.top_k = top_k
        self.min_score = min_score
        # Read-only memories (e.g. a knowledge base loaded from `sources`) are searched but agents
        # don't save exchanges into them
        self.read_only = read_only

    @abstractmethod
    def add(self, text: str, metadata: dict[str, Any] | None = None) -> str:
        """Store `text` and return its id."""

    @abstractmethod
    def search(self, query: str, k: int | None = None, min_score: float | None = None) -> list[MemoryItem]:
        """The items most similar to `query`, best first."""

    @abstractmethod
    def items(self, offset: int = 0, limit: int = 50) -> tuple[list[MemoryItem], int]:
        """Stored items, newest first, and the total count."""

    @abstractmethod
    def delete(self, item_id: str) -> bool:
        pass

    @abstractmethod
    def count(self) -> int:
        pass


class ConversationMemory(Memory):
    @abstractmethod
    def history(self, session_id: str, agent: str) -> list[Turn]:
        """Earlier turns of this session with this agent, oldest first."""

    def replayed(self, session_id: str, agent: str) -> list[Turn]:
        """The earlier turns as this agent's model is sent them, which a memory can shorten to fit its limits."""
        return self.history(session_id, agent)

    @abstractmethod
    def append(self, session_id: str, agent: str, turn: Turn) -> None:
        pass

    @abstractmethod
    def sessions(self) -> list[dict[str, Any]]:
        """Live sessions, most recently active first."""

    @abstractmethod
    def clear(self, session_id: str) -> bool:
        pass

    def forget_since(self, session_id: str, since: float) -> int:
        """Forget this session's turns from `since` (a time) on, for /undo. Returns how many were forgotten."""
        return 0
