# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Conversation memory: the last `max_turns` turns of each session, kept in RAM.

A session is whatever `session_id` the caller sends with a request. Each agent keeps its own
history within a session, so a flow of several agents doesn't mix their turns, unless the memory
is shared (`shared = "<name>"`): then every agent whose memory has that name sees one history, the
session's turns in order, whichever agent answered them. Sessions idle for longer than
`ttl_minutes` are forgotten.
"""
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Tuple

from modulus.core.resources.memory.memory import ConversationMemory, Turn

# The history's key in a shared memory, in place of an agent's name
SHARED = "*"


class LocalConversationMemory(ConversationMemory):
    type = "conversation"

    def __init__(self, name: str, max_turns: int = 20, ttl_minutes: float = 60, shared: bool = False,
                 tool_result_chars: int = 300):
        super().__init__(name)
        self.shared = shared
        # How much of each tool call's result a turn keeps, for the agent to see in later requests
        self.tool_result_chars = tool_result_chars
        self.max_turns = max_turns
        self.ttl = ttl_minutes * 60
        self.lock = threading.Lock()
        self._turns: Dict[Tuple[str, str], Deque[Turn]] = {}
        self._last_used: Dict[str, float] = {}

    def _expire(self) -> None:
        cutoff = time.time() - self.ttl
        for session in [s for s, t in self._last_used.items() if t < cutoff]:
            self._forget(session)

    def _forget(self, session_id: str) -> bool:
        keys = [k for k in self._turns if k[0] == session_id]
        for key in keys:
            del self._turns[key]
        return self._last_used.pop(session_id, None) is not None or bool(keys)

    def _key(self, session_id: str, agent: str) -> Tuple[str, str]:
        return (session_id, SHARED if self.shared else agent)

    def history(self, session_id: str, agent: str) -> List[Turn]:
        with self.lock:
            self._expire()
            return list(self._turns.get(self._key(session_id, agent), ()))

    def append(self, session_id: str, agent: str, turn: Turn) -> None:
        with self.lock:
            self._turns.setdefault(self._key(session_id, agent), deque(maxlen=self.max_turns)).append(turn)
            self._last_used[session_id] = time.time()

    def sessions(self) -> List[Dict[str, Any]]:
        with self.lock:
            self._expire()
            out = []
            for session, last in sorted(self._last_used.items(), key=lambda x: -x[1]):
                agents = {agent: [t.to_dict() for t in turns]
                          for (s, agent), turns in self._turns.items() if s == session}
                out.append({"session_id": session, "last_used": last, "agents": agents,
                            "turns": sum(len(t) for t in agents.values())})
            return out

    def clear(self, session_id: str) -> bool:
        with self.lock:
            return self._forget(session_id)

    def describe(self) -> Dict[str, Any]:
        with self.lock:
            self._expire()
            return {"name": self.name, "type": self.type, "sessions": len(self._last_used),
                    "max_turns": self.max_turns, "ttl_minutes": self.ttl / 60}
