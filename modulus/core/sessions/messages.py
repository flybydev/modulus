# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The messages a session was sent, kept on disk until the turn that got them has ended.

Each session has a folder ``<MODULUS_HOME>/.modulus/messages/<session id>`` with one file per message (owner-only). The
session that gets a message writes it there before it tells the sender ok, so a chat that restarts or crashes takes it up
again. The sender makes the id: the same id a second time is the same message, and isn't run again.

    keep(session, Message(id, type, task, text))   # None, or the message that is there with this id already
    start(session, id, run)                        # a turn has it from now on
    settle(session, id, DONE)                      # over: its text goes, its state stays for a while
    unsettled(session)                             # what to take up again after a restart, oldest first
    move(session, to)                              # what isn't over goes along to the chat's next session
    status(session, id)                            # what a sender is told
    withdraw(session, id, sender)                  # taken back by who sent it, if nothing has it yet

Every change is a compare-and-swap on the file's state, so of two processes that want a message only one gets it.
docs/protocol.md is the spec. Reports, the other way round, are in modulus/core/sessions/reports.py.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from collections.abc import Callable, Collection
from dataclasses import MISSING, asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any

from modulus.core.sessions import protocol
from modulus.core.sessions.bus import live_dir
from modulus.core.state.store import Conflict, LocalStateStore

QUEUED = "queued"
STARTED = "started"
DONE = "done"
# It never ran, and won't: `why` says what happened to it
DROPPED = "dropped"
# Its sender took it back before anything had it
WITHDRAWN = "withdrawn"
# It's in another session's folder now (`moved_to`). A sender is told how it stands there
MOVED = "moved"
STATES = (QUEUED, STARTED, DONE, DROPPED, WITHDRAWN)
# What a sender is told of an id that isn't there
UNKNOWN = "unknown"

# When a message has its turn. Without one: a request after what is queued, and a message to a running agent at its next step
NOW = "now"         # a message: at the running agent's next step; a request: the same as NEXT
NEXT = "next"       # after the running request, behind what the person queued and ahead of the rest
IDLE = "idle"       # once nothing else is queued
PRIORITIES = (NOW, NEXT, IDLE)

# How long a settled message is remembered, so that its id isn't run again
KEEP_SECONDS = 7 * 24 * 3600.0


@dataclass(frozen=True)
class Message:
    # Made by the sender; names the file
    id: str
    # "message" (information from another session) or "input" (a request, as if typed)
    type: str
    # The number of the task it's for
    task: int
    text: str
    # The `session` whose agent sent it and its `task`; empty for a person's
    sender: dict[str, Any] = field(default_factory=dict)
    state: str = QUEUED
    # The fields of the brief it came with (modulus/core/sessions/brief.py), if any
    brief: dict[str, Any] = field(default_factory=dict)
    # One of PRIORITIES, or ""
    priority: str = ""
    # The run that has it, once started, and whether that was going already and took it in on the way
    run: str = ""
    joined: bool = False
    # How often it was started
    tries: int = 0
    why: str = ""
    moved_to: str = ""
    created: float = field(default_factory=time.time)
    protocol: int = protocol.VERSION


_TYPES: dict[str, type | tuple[type, ...]] = {
    **dict.fromkeys(("id", "type", "text", "state", "priority", "run", "why", "moved_to"), str),
    "task": int, "sender": dict, "brief": dict, "joined": bool, "tries": int, "created": (int, float), "protocol": int}


def new_id() -> str:
    return secrets.token_hex(8)


def valid_id(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[\w-][\w.-]{0,99}", value, re.ASCII) is not None


def folder(home: Path | None = None) -> Path:
    return live_dir(home).parent / "messages"


def _key(session: str, message_id: str) -> str:
    for part in (session, message_id):
        if not valid_id(part):
            raise ValueError(f"{part!r} can't name a message or a session")
    return f"{session}/{message_id}.json"


def _raw(message: Message) -> bytes:
    data = asdict(message)
    data["from"] = data.pop("sender")
    return json.dumps(data).encode("utf-8")


def _load(raw: bytes) -> Message | None:
    """The message in a file, without a newer version's extra fields. None when it can't be read."""
    try:
        found = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(found, dict):
        return None
    found["sender"] = found.pop("from", {})
    values = {f.name: found[f.name] for f in fields(Message) if f.name in found}
    if any(f.name not in values for f in fields(Message) if f.default is MISSING and f.default_factory is MISSING):
        return None
    if any(not isinstance(value, _TYPES[name]) for name, value in values.items()):
        return None
    return Message(**values)


def keep(session: str, message: Message, home: Path | None = None) -> Message | None:
    """Keep a new message. None when it is now, or the one that was there with its id already."""
    root = folder(home)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        LocalStateStore(root).put(_key(session, message.id), _raw(message), if_generation=None)
    except Conflict:
        there = find(session, message.id, home)
        if there is None:
            raise ValueError(f"message id {message.id} is taken by a file that can't be read") from None
        return there
    return None


def find(session: str, message_id: str, home: Path | None = None) -> Message | None:
    entry = LocalStateStore(folder(home)).get(_key(session, message_id))
    return _load(entry.data) if entry is not None else None


def _change(session: str, message_id: str, states: tuple[str, ...], change: Callable[[Message], Message],
            home: Path | None) -> Message | None:
    """Change a message that is in one of `states`. None when it isn't (any more)."""
    store, key = LocalStateStore(folder(home)), _key(session, message_id)
    while (entry := store.get(key)) is not None:
        message = _load(entry.data)
        if message is None or message.state not in states:
            return None
        changed = change(message)
        try:
            store.put(key, _raw(changed), if_generation=entry.generation)
            return changed
        except Conflict:
            continue
    return None


def start(session: str, message_id: str, run: str = "", joined: bool = False, home: Path | None = None) -> bool:
    """A turn has the message from now on. False when it isn't queued."""
    return _change(session, message_id, (QUEUED,), lambda m: replace(
        m, state=STARTED, run=run, joined=joined, tries=m.tries + 1), home) is not None


def queue_again(session: str, message_id: str, home: Path | None = None) -> bool:
    """The turn that had it is gone, and nothing carries on with it. False when it isn't started."""
    return _change(session, message_id, (STARTED,), lambda m: replace(m, state=QUEUED, run="", joined=False),
                   home) is not None


def settle(session: str, message_id: str, state: str = DONE, why: str = "", home: Path | None = None) -> bool:
    """The message is over. The first to say so counts. Only its state stays, for a sender that asks or sends again."""
    return _change(session, message_id, (QUEUED, STARTED), lambda m: replace(
        m, state=state, why=why, text="", brief={}), home) is not None


def withdraw(session: str, message_id: str, sender: str, home: Path | None = None) -> dict[str, Any]:
    """
    Take back a message that `sender` (a session, or "" for a person) sent, and say how it stands: WITHDRAWN when it won't
    run. An id that isn't there is kept as withdrawn, so the message doesn't run if it still comes. ValueError when it's
    another sender's.
    """
    who = {"session": sender} if sender else {}
    there = find(session, message_id, home) or keep(session, Message(message_id, "message", 0, "", who, WITHDRAWN), home)
    if there is not None:
        if str(there.sender.get("session") or "") != sender:
            raise ValueError(f"message {message_id} is from another sender: only who sent it can take it back")
        at = holder(session, message_id, home)
        _change(at, message_id, (QUEUED,), lambda m: replace(m, state=WITHDRAWN, text="", brief={}), home)
    return status(session, message_id, home)


def unsettled(session: str, home: Path | None = None) -> list[Message]:
    """A session's messages that aren't over, in the order they came."""
    store = LocalStateStore(folder(home))
    entries = [store.get(key) for key in store.list(f"{session}/")]
    found = [_load(entry.data) for entry in entries if entry is not None]
    return sorted((m for m in found if m is not None and m.state in (QUEUED, STARTED)), key=lambda m: (m.created, m.id))


def move(session: str, to: str, leave: Collection[str] = (), home: Path | None = None) -> None:
    """
    Give what isn't over to another session, except the ids in `leave`. A crash in between can't lose one. One that can't
    be moved (a full disk) holds up no other: the error is raised after the rest, and the same call again moves it.
    """
    failed: OSError | ValueError | None = None
    for message in unsettled(session, home):
        if message.id not in leave and session != to:
            try:
                if keep(to, message, home) is not None:
                    # It was there before: what says so gives way to the message itself
                    _change(to, message.id, (MOVED,), lambda _, back=message: back, home)
                _change(session, message.id, (QUEUED, STARTED),
                        lambda m: replace(m, state=MOVED, moved_to=to, text="", brief={}), home)
            except (OSError, ValueError) as exc:
                failed = exc
    if failed is not None:
        raise failed


def status(session: str, message_id: str, home: Path | None = None) -> dict[str, Any]:
    """How a message stands: its `id`, `state`, `task` and `priority`, and `why` when it was dropped. UNKNOWN when it isn't there."""
    found = find(holder(session, message_id, home), message_id, home)
    if found is None:
        return {"id": message_id, "state": UNKNOWN}
    return told(found)


def holder(session: str, message_id: str, home: Path | None = None) -> str:
    """The session that has a message now: `session`, or the one it went along to."""
    been = {session}
    while (found := find(session, message_id, home)) is not None and found.state == MOVED and found.moved_to not in been:
        session = found.moved_to
        been.add(session)
    return session


def told(message: Message) -> dict[str, Any]:
    known = {"task": message.task, "priority": message.priority, "why": message.why}
    return {"id": message.id, "state": message.state, **{key: value for key, value in known.items() if value}}


def forget(session: str, home: Path | None = None) -> None:
    """The session is deleted: so are its messages."""
    store = LocalStateStore(folder(home))
    for key in store.list(f"{session}/"):
        store.delete(key)


def prune(home: Path | None = None, now: float | None = None) -> None:
    """Delete messages of any session that were settled more than KEEP_SECONDS ago. One that waits stays."""
    before = (time.time() if now is None else now) - KEEP_SECONDS
    store = LocalStateStore(folder(home))
    for file in folder(home).glob("*/*.json"):
        try:
            if file.stat().st_mtime >= before:
                continue
        except OSError:
            continue        # gone meanwhile
        key = f"{file.parent.name}/{file.name}"
        entry = store.get(key)
        message = _load(entry.data) if entry is not None else None
        if entry is not None and message is not None and message.state not in (QUEUED, STARTED):
            try:
                store.delete(key, if_generation=entry.generation)
            except Conflict:
                continue
