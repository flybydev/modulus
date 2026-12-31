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

`history` gives the turns as they were, `replayed` what an agent's model is sent of them. Once they no longer fit in
`max_history_chars`, what was said comes before what tools returned (see `_shorten`), and the result is kept and only
added to until it's full again: a provider's prompt cache then covers it from one request to the next. (`max_turns` is
exact, so once it's what ends the history, each request starts a turn later.)

With `persist = true`, each session's history is also kept in a file (a folder per memory, a file per
session), and read back when the session is next used, so a conversation survives a restart.
"""
import contextlib
import hashlib
import json
import os
import re
import threading
import time
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import Any

from modulus.core.resources.inbox import is_automatic
from modulus.core.resources.llm.messages import Image
from modulus.core.resources.memory.memory import ConversationMemory, Turn
from modulus.core.state.files import write_atomic

_EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}

# An image file no saved turn refers to stays this many seconds: another session may be about to save its turn
UNUSED_IMAGE_AGE = 3600

# The history's key in a shared memory, in place of an agent's name
SHARED = "*"
# What `compact` leaves in place of the older turns
COMPACTED = "[compacted earlier conversation]"
# When turns are shortened: the person's last exchanges keep this much of each answer, older turns less, and of a
# message nobody wrote (a wake-up, a worker's report) only the start stays
LAST_EXCHANGES = 2
LAST_CHARS, OLDER_CHARS, AUTOMATIC_CHARS = 8000, 3000, 300
# Room for what a turn's note says (`_noted`)
NOTE_ROOM = 100


def clip(text: str, limit: int) -> str:
    """
    The start of a text that's too long, with how long it was: the model has to know what it doesn't see, where a "..."
    (core/text.py) could be the text's own.
    """
    if len(text) <= limit:
        return text
    mark = f" [cut: {len(text)} characters in all]"
    return text[:limit - len(mark)] + mark if limit > len(mark) else text[:max(0, limit)]


def _call_size(call: dict[str, Any]) -> int:
    return len(str(call.get("result", ""))) + len(str(call.get("arguments", "")))


def _size(turn: Turn) -> int:
    return len(turn.user) + len(turn.reply) + len(turn.said) + sum(map(_call_size, turn.tools))


def _by_person(turn: Turn) -> bool:
    return turn.user != COMPACTED and not is_automatic(turn.user) and not turn.user.startswith("[agent-started")


def _last_exchanges(turns: list[Turn], count: int) -> list[int]:
    """Where the person's last `count` messages are, newest first: one that was handed over has a turn per agent."""
    found: list[int] = []
    messages: list[str] = []
    for i in range(len(turns) - 1, -1, -1):
        if not _by_person(turns[i]):
            continue
        if not messages or turns[i].user != messages[-1]:
            if len(messages) == count:
                break
            messages.append(turns[i].user)
        found.append(i)
    return found


def _noted(turn: Turn, *notes: str) -> Turn:
    """The turn with notes after the person's text: in the reply, models would copy them."""
    said = "; ".join(note for note in notes if note)
    return replace(turn, user=f"{turn.user}\n\n({said})") if said else turn


def _as_seen_by(turn: Turn, agent: str) -> Turn:
    """
    Another agent's turn says so, and names no provider session: that one holds what the other agent was sent of the
    conversation, which can be less than this one is.
    """
    if turn.agent in ("", agent):
        return turn
    return _noted(replace(turn, session=None), f"answered by {turn.agent}")


def _shorten(turns: list[Turn], agent: str, limit: int) -> list[Turn]:
    """
    The turns in half of `limit` characters, so the next ones fit too: the last turn and the person's last exchanges
    first (they may take all of it), then what was said in the newest others, then the newest tool calls, each with its
    result or not at all.
    """
    newest = len(turns) - 1
    first = [newest, *(i for i in _last_exchanges(turns, LAST_EXCHANGES) if i != newest)]
    kept: dict[int, Turn] = {}
    used = 0
    for i in [*first, *(i for i in range(newest, -1, -1) if i not in first)]:
        turn = turns[i]
        most = LAST_CHARS if (i in first and _by_person(turn)) or turn.user == COMPACTED else OLDER_CHARS
        room = (limit if i in first else limit // 2) - used - (NOTE_ROOM if kept else 0)
        user = clip(turn.user, most if _by_person(turn) else AUTOMATIC_CHARS)
        reply, said = clip(turn.reply, most), clip(turn.said, OLDER_CHARS)
        if len(user) + len(reply) + len(said) > room:
            if i not in first:
                break
            if kept and room < 2 * AUTOMATIC_CHARS:
                continue
            user = clip(user, max(room // 2, room - len(reply)))
            reply = clip(reply, room - len(user))
            said = clip(said, room - len(user) - len(reply))
        kept[i] = replace(turn, user=user, reply=reply, said=said, tools=[])
        used += _size(kept[i]) + (NOTE_ROOM if len(kept) > 1 else 0)
    room, full = limit // 2 - used, False
    for i in sorted(kept, reverse=True):
        calls = turns[i].tools
        start = len(calls)
        while start and not full:
            full = _call_size(calls[start - 1]) > room
            if not full:
                start -= 1
                room -= _call_size(calls[start])
        kept[i] = replace(kept[i], tools=calls[start:])
    total = sum(map(_size, kept.values()))
    shown: list[Turn] = []
    before = 0
    for i in sorted(kept):
        turn, gone, missed = kept[i], len(turns[i].tools) - len(kept[i].tools), i - before
        noted = _noted(replace(turn, session=turn.session if turn.agent in ("", agent) else None),
                       f"answered by {turn.agent}" if turn.agent not in ("", agent) else "",
                       f"{gone} tool calls left out" if gone else "",
                       f"{missed} turns before this one left out" if missed else "")
        total += len(noted.user) - len(turn.user)
        if total > limit:       # a limit too small for notes
            total -= len(noted.user) - len(turn.user)
            noted = replace(noted, user=turn.user)
        shown.append(noted)
        before = i + 1
    return shown


class ConversationStore:
    """The sessions of one conversation memory, or of several that share it."""

    def __init__(self):
        self.lock = threading.Lock()
        self.turns: dict[tuple[str, str], deque[Turn]] = {}
        self.last_used: dict[str, float] = {}
        # Turns kept per session: the most that any memory on this store shows
        self.keep = 0
        # What agents were last sent of a history that was shortened, by the memory's limits and the agent: the newest
        # turn it was made from, and the turns as shortened
        self.views: dict[tuple[str, str], dict[tuple[Any, ...], tuple[Turn, list[Turn]]]] = {}

    def changed(self, key: tuple[str, str], at: int) -> None:
        """The turns from position `at` on are about to change: forget what was made from them."""
        before = {id(turn) for turn in list(self.turns.get(key, ()))[:at]}
        self.views[key] = {who: view for who, view in self.views.get(key, {}).items() if id(view[0]) in before}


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
            self.store.views.pop(key, None)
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
                      self._read_images(t.get("images", [])), t.get("helpers", []), t.get("session"),
                      t.get("agent", ""), t.get("said", ""), t.get("run", ""), t.get("stopped", False))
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
                try:
                    # One that's there already may be old: from now on _prune_images passes over it, as over a new one
                    os.utime(folder / file)
                except FileNotFoundError:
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

    def replayed(self, session_id: str, agent: str) -> list[Turn]:
        with self.lock:
            self._expire()
            key = self._key(session_id, agent)
            self._load(key)
            turns = list(self._turns.get(key, ()))
            views = self.store.views.setdefault(key, {}) if turns else {}
            who = (agent, self.max_turns, self.max_history_chars)
            last, shown = views.get(who, (None, []))
            at = next((i for i, turn in enumerate(turns) if turn is last), None)
            if at is None:
                shown = [_as_seen_by(turn, agent) for turn in turns[max(0, len(turns) - self.max_turns):]]
            else:
                shown = shown + [_as_seen_by(turn, agent) for turn in turns[at + 1:]]
            if turns and self.max_history_chars and sum(map(_size, shown)) > self.max_history_chars:
                shown = _shorten(turns[max(0, len(turns) - self.max_turns):], agent, self.max_history_chars)
                views[who] = (turns[-1], shown)
            return shown[max(0, len(shown) - self.max_turns):]

    def append(self, session_id: str, agent: str, turn: Turn) -> None:
        with self.lock:
            key = self._key(session_id, agent)
            self._load(key)
            turns = self._turns.setdefault(key, deque())
            # This request was stopped before, and carried on: its last turn is the whole one. After one that failed,
            # the steps that had answered are saved again as they were
            before = next((i for i, t in enumerate(turns)
                           if t.run and t.run == turn.run and (t.stopped or t.at == turn.at)), None)
            if before is not None:
                self.store.changed(key, before)
                # A checkpoint doesn't hold the request's images
                turn.images = turn.images or turns[before].images
                del turns[before]
            # In the order they were answered: whoever handed a request over is saved after the one who took it
            place = len(turns)
            while turn.at and place and turns[place - 1].at > turn.at:
                place -= 1
            if place < len(turns):
                self.store.changed(key, place)
            turns.insert(place, turn)
            while len(turns) > self.store.keep:
                turns.popleft()
            self._last_used[session_id] = time.time()
            file = self._file(key)
            if file is not None:
                file.parent.mkdir(parents=True, exist_ok=True)
                turns = [self._write_turn(t) for t in self._turns[key]]
                write_atomic(file, json.dumps({"session_id": session_id, "turns": turns}))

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
                self.store.views.pop(key, None)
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
        """Delete image files no saved turn refers to any more (files are shared by content hash), but no recent ones."""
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
            with contextlib.suppress(FileNotFoundError):    # another session's pruning was first
                if image.name not in used and image.stat().st_mtime < time.time() - UNUSED_IMAGE_AGE:
                    image.unlink()

    def compact(self, session_id: str, keep: int = 2) -> int:
        """
        Collapse older turns for `session_id` into one short summary turn, keeping the last `keep` turns and the
        person's last `keep` exchanges intact.
        """
        with self.lock:
            compacted = 0
            for key in [k for k in self._turns if k[0] == session_id]:
                turns = list(self._turns[key])
                if len(turns) <= keep:
                    continue
                stay = {*range(len(turns) - keep, len(turns)), *_last_exchanges(turns, keep)}
                older = [t for i, t in enumerate(turns) if i not in stay]
                recent = [t for i, t in enumerate(turns) if i in stay]
                if not older:
                    continue
                # Nothing new to shorten: /compact asks each memory, and several can share this store
                if len(older) == 1 and older[0].user == COMPACTED:
                    continue
                compacted += len(older)
                lines = []
                for t in older:
                    if t.user == COMPACTED:
                        lines.append(t.reply.removeprefix("Earlier turns:\n"))
                        continue
                    u = clip(" ".join(t.user.split()), 120)
                    if t.images:
                        u += f" [{len(t.images)} image(s), not kept]"
                    a = clip(" ".join(t.reply.split()), 160)
                    lines.append(f"- User: {u}\n  {t.agent or 'Assistant'}: {a}")
                said = "\n".join(lines)
                if len(said) > LAST_CHARS - 100:     # compacted again and again: the newest lines stay
                    said = f"[cut: {len(said)} characters in all]\n{said[100 - LAST_CHARS:]}"
                summary = Turn(
                    user=COMPACTED,
                    reply="Earlier turns:\n" + said,
                    # Before the turns that stay, or /undo would take it back with them
                    at=max((t.at for t in older if t.at < recent[0].at), default=older[0].at),
                )
                # A provider's own session still holds the older turns whole
                kept = [summary] + [replace(t, session=None) for t in recent]
                self._turns[key] = deque(kept)
                self.store.views.pop(key, None)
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
