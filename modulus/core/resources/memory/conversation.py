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

What is kept and what an agent sees of it are apart: memories made with the same `store` hold one set of
sessions, and each shows its agent the newest turns within its own `max_turns` and `max_history_chars`. The
store keeps as many turns as the memory that shows the most of them.

With `persist = true`, each session's history is also kept in a file (a folder per memory, a file per
session), and read back when the session is next used, so a conversation survives a restart.
"""
import hashlib
import json
import re
import threading
import time
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import Any

from modulus.core.resources.llm.messages import Image
from modulus.core.resources.memory.memory import ConversationMemory, Turn

_EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}

# The history's key in a shared memory, in place of an agent's name
SHARED = "*"
# What `compact` leaves in place of the older turns
COMPACTED = "[compacted earlier conversation]"


class ConversationStore:
    """The sessions of one conversation memory, or of several that share it."""

    def __init__(self):
        self.lock = threading.Lock()
        self.turns: dict[tuple[str, str], deque[Turn]] = {}
        self.last_used: dict[str, float] = {}
        # Turns kept per session: the most that any memory on this store shows
        self.keep = 0


class LocalConversationMemory(ConversationMemory):
    type = "conversation"

    def __init__(self, name: str, max_turns: int = 20, ttl_minutes: float = 60, shared: bool = False,
                 tool_result_chars: int = 300, path: str | None = None, max_history_chars: int | None = None,
                 store: ConversationStore | None = None):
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
        self.store = store or ConversationStore()
        self.store.keep = max(self.store.keep, max_turns)
        self.lock = self.store.lock
        self._turns = self.store.turns
        self._last_used = self.store.last_used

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

    def _key(self, session_id: str, agent: str) -> tuple[str, str]:
        return (session_id, SHARED if self.shared else agent)

    def _file(self, key: tuple[str, str]) -> Path | None:
        if self.path is None:
            return None
        # Session ids come from callers: a name that's safe as a file name, unique by its hash
        session, who = key
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", session)[:40]
        digest = hashlib.sha256(f"{session}\0{who}".encode()).hexdigest()[:12]
        return self.path / f"{safe}-{digest}.json"

    def _load(self, key: tuple[str, str]) -> None:
        """A persisted session's turns, read back the first time it's used (unless it's been idle past ttl)."""
        file = self._file(key)
        if key in self._turns or file is None or not file.is_file():
            return
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        turns = [Turn(t.get("user", ""), t.get("reply", ""), t.get("tools", []), t.get("at", 0.0),
                      self._read_images(t.get("images", [])), t.get("helpers", []), t.get("session"))
                 for t in data.get("turns", [])]
        if turns and turns[-1].at >= time.time() - self.ttl:
            self._turns[key] = deque(turns[max(0, len(turns) - self.store.keep):])
            self._last_used[key[0]] = turns[-1].at

    def _read_images(self, refs: list[dict[str, Any]]) -> list[Image]:
        """A saved turn's images, from the files it refers to; one that's gone is left out."""
        images = []
        if self.path is None:
            return images
        for ref in refs:
            try:
                data = (self.path / "images" / ref["file"]).read_bytes()
            except (OSError, KeyError, TypeError):
                continue
            images.append(Image(ref.get("media_type", "image/png"), data, ref.get("name", "")))
        return images

    def _write_turn(self, turn: Turn) -> dict[str, Any]:
        """A turn for the session file, its images stored as files beside it and referred to by name."""
        entry = turn.to_dict()
        if turn.images and self.path is not None:
            folder = self.path / "images"
            folder.mkdir(parents=True, exist_ok=True)
            refs = []
            for image in turn.images:
                file = f"{hashlib.sha256(image.data).hexdigest()[:16]}{_EXTENSIONS.get(image.media_type, '.png')}"
                if not (folder / file).is_file():
                    (folder / file).write_bytes(image.data)
                refs.append({"file": file, "media_type": image.media_type, "name": image.name})
            entry["images"] = refs
        return entry

    def history(self, session_id: str, agent: str) -> list[Turn]:
        with self.lock:
            self._expire()
            key = self._key(session_id, agent)
            self._load(key)
            turns = list(self._turns.get(key, ()))
        turns = turns[max(0, len(turns) - self.max_turns):]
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
            turns = self._turns.setdefault(key, deque())
            turns.append(turn)
            while len(turns) > self.store.keep:
                turns.popleft()
            self._last_used[session_id] = time.time()
            file = self._file(key)
            if file is not None:
                file.parent.mkdir(parents=True, exist_ok=True)
                temporary = file.with_suffix(".tmp")
                temporary.write_text(json.dumps({"session_id": session_id, "turns": [self._write_turn(t) for t in self._turns[key]]}),
                                     encoding="utf-8")
                temporary.replace(file)

    def sessions(self) -> list[dict[str, Any]]:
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
                self._turns[key] = deque(kept)
                file = self._file(key)
                if file is not None and file.is_file():
                    file.write_text(json.dumps({"session_id": session_id, "turns": [self._write_turn(t) for t in kept]}),
                                    encoding="utf-8")
            if forgotten:
                self._prune_images()
            return forgotten

    def _prune_images(self) -> None:
        """Delete image files no saved turn refers to any more (files are shared by content hash)."""
        if self.path is None or not (self.path / "images").is_dir():
            return
        used = set()
        for file in self.path.glob("*.json"):
            try:
                for turn in json.loads(file.read_text(encoding="utf-8")).get("turns", []):
                    used.update(ref.get("file") for ref in turn.get("images", []))
            except (OSError, ValueError, AttributeError):
                return
        for image in (self.path / "images").iterdir():
            if image.name not in used:
                image.unlink(missing_ok=True)

    def compact(self, session_id: str, keep: int = 2) -> int:
        """Collapse older turns for `session_id` into one short summary turn, keeping the last `keep` turns intact."""
        with self.lock:
            compacted = 0
            for key in [k for k in self._turns if k[0] == session_id]:
                turns = list(self._turns[key])
                if len(turns) <= keep:
                    continue
                older, recent = turns[:-keep], turns[-keep:]
                # Nothing new to shorten: /compact asks each memory, and several can share this store
                if len(older) == 1 and older[0].user == COMPACTED:
                    continue
                compacted += len(older)
                lines = []
                for t in older:
                    u = " ".join(t.user.split())[:120]
                    if t.images:
                        u += f" [{len(t.images)} image(s), not kept]"
                    a = " ".join(t.reply.split())[:160]
                    lines.append(f"- User: {u}\n  Assistant: {a}")
                summary = Turn(
                    user=COMPACTED,
                    reply="Earlier turns:\n" + "\n".join(lines),
                    at=older[-1].at,
                )
                # A provider's own session still holds the older turns whole
                kept = [summary] + [replace(t, session=None) for t in recent]
                self._turns[key] = deque(kept)
                file = self._file(key)
                if file is not None and file.is_file():
                    file.write_text(json.dumps({"session_id": session_id, "turns": [self._write_turn(t) for t in kept]}),
                                    encoding="utf-8")
            return compacted

    def describe(self) -> dict[str, Any]:
        with self.lock:
            self._expire()
            return {"name": self.name, "type": self.type, "sessions": len(self._last_used),
                    "max_turns": self.max_turns, "ttl_minutes": self.ttl / 60}
