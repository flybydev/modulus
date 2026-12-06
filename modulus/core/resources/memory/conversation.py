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

With `persist = true`, each session's history is also kept in a file (a folder per memory, a file per
session), and read back when the session is next used, so a conversation survives a restart.
"""
import hashlib
import json
import re
import threading
import time
from pathlib import Path
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

from modulus.core.resources.memory.memory import ConversationMemory, Turn

# The history's key in a shared memory, in place of an agent's name
SHARED = "*"


class LocalConversationMemory(ConversationMemory):
    type = "conversation"

    def __init__(self, name: str, max_turns: int = 20, ttl_minutes: float = 60, shared: bool = False,
                 tool_result_chars: int = 300, path: Optional[str] = None, max_history_chars: Optional[int] = None):
        super().__init__(name)
        # Where sessions are kept on disk, when the memory persists
        self.path = Path(path) if path else None
        self.shared = shared
        # How much of each tool call's result a turn keeps, for the agent to see in later requests
        self.tool_result_chars = tool_result_chars
        # The most of the session an agent is sent again, in characters: the newest turns that fit. Every request
        # resends its history, so a long chat would otherwise make each one cost more than the last
        self.max_history_chars = max_history_chars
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
            file = self._file(key)
            if file is not None and file.is_file():
                file.unlink()
        return self._last_used.pop(session_id, None) is not None or bool(keys)

    def _key(self, session_id: str, agent: str) -> Tuple[str, str]:
        return (session_id, SHARED if self.shared else agent)

    def _file(self, key: Tuple[str, str]) -> Optional[Path]:
        if self.path is None:
            return None
        # Session ids come from callers: a name that's safe as a file name, unique by its hash
        session, who = key
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", session)[:40]
        digest = hashlib.sha256(f"{session}\0{who}".encode()).hexdigest()[:12]
        return self.path / f"{safe}-{digest}.json"

    def _load(self, key: Tuple[str, str]) -> None:
        """A persisted session's turns, read back the first time it's used (unless it's been idle past ttl)."""
        file = self._file(key)
        if key in self._turns or file is None or not file.is_file():
            return
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        turns = [Turn(t.get("user", ""), t.get("reply", ""), t.get("tools", []), t.get("at", 0.0))
                 for t in data.get("turns", [])]
        if turns and turns[-1].at >= time.time() - self.ttl:
            self._turns[key] = deque(turns, maxlen=self.max_turns)
            self._last_used[key[0]] = turns[-1].at

    def history(self, session_id: str, agent: str) -> List[Turn]:
        with self.lock:
            self._expire()
            key = self._key(session_id, agent)
            self._load(key)
            turns = list(self._turns.get(key, ()))
        if not self.max_history_chars:
            return turns
        kept, size = [], 0
        for turn in reversed(turns):
            size += len(turn.user) + len(turn.reply) + sum(len(str(t.get("result", ""))) + len(str(t.get("arguments", "")))
                                                         for t in turn.tools)
            if kept and size > self.max_history_chars:
                break
            kept.append(turn)
        return list(reversed(kept))

    def append(self, session_id: str, agent: str, turn: Turn) -> None:
        with self.lock:
            key = self._key(session_id, agent)
            self._load(key)
            self._turns.setdefault(key, deque(maxlen=self.max_turns)).append(turn)
            self._last_used[session_id] = time.time()
            file = self._file(key)
            if file is not None:
                file.parent.mkdir(parents=True, exist_ok=True)
                temporary = file.with_suffix(".tmp")
                temporary.write_text(json.dumps({"session_id": session_id, "turns": [t.to_dict() for t in self._turns[key]]}),
                                     encoding="utf-8")
                temporary.replace(file)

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

    def forget_since(self, session_id: str, since: float) -> int:
        with self.lock:
            forgotten = 0
            for key in [k for k in self._turns if k[0] == session_id]:
                kept = [t for t in self._turns[key] if t.at < since]
                forgotten += len(self._turns[key]) - len(kept)
                self._turns[key] = deque(kept, maxlen=self.max_turns)
                file = self._file(key)
                if file is not None and file.is_file():
                    file.write_text(json.dumps({"session_id": session_id, "turns": [t.to_dict() for t in kept]}),
                                    encoding="utf-8")
            return forgotten

    def compact(self, session_id: str, keep: int = 2) -> int:
        """Collapse older turns for `session_id` into one short summary turn, keeping the last `keep` turns intact."""
        with self.lock:
            compacted = 0
            for key in [k for k in self._turns if k[0] == session_id]:
                turns = list(self._turns[key])
                if len(turns) <= keep:
                    continue
                older, recent = turns[:-keep], turns[-keep:]
                compacted += len(older)
                lines = []
                for t in older:
                    u = " ".join(t.user.split())[:120]
                    a = " ".join(t.reply.split())[:160]
                    lines.append(f"- User: {u}\n  Assistant: {a}")
                summary = Turn(
                    user="[compacted earlier conversation]",
                    reply="Earlier turns:\n" + "\n".join(lines),
                    at=older[-1].at,
                )
                kept = [summary] + recent
                self._turns[key] = deque(kept, maxlen=self.max_turns)
                file = self._file(key)
                if file is not None and file.is_file():
                    file.write_text(json.dumps({"session_id": session_id, "turns": [t.to_dict() for t in kept]}),
                                    encoding="utf-8")
            return compacted

    def describe(self) -> Dict[str, Any]:
        with self.lock:
            self._expire()
            return {"name": self.name, "type": self.type, "sessions": len(self._last_used),
                    "max_turns": self.max_turns, "ttl_minutes": self.ttl / 60}
