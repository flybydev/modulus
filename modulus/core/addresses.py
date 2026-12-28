# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The two ids of a terminal chat, and its name.

- Its *address* is what other sessions reach it by: the socket, the registry entry, the mailbox, the messages it was sent
  and the links between a worker and its coordinator go by it. It stays the same for as long as the chat runs, and when
  its conversation is resumed.
- Its *conversation* is what the agents remember: runs, memory, the session folder and the list of /sessions go by it.
  /new begins another one.

An address belongs to the last conversation that was held at it (sessions.record_session keeps that), and to one running
chat at a time, which holds a lock on it (`claim`). One from before 0.63 has no address saved: its conversation's id is
its address, so links that were made to it still hold.

A name (`modulus --name worker-b`) is for people and agents to type in place of the address. Neither says anything about
whom to trust: that's for the link to a coordinator (`reports_to`).
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import secrets
from collections.abc import Iterable
from pathlib import Path
from typing import IO, Any

from modulus.core.session_bus import _registry_entry, list_live_sessions, live_dir, session_alive

# Without the characters that are taken for each other
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
_ADDRESS = re.compile(rf"s-[{_ALPHABET}]{{6}}")
MAX_NAME = 24


def new_address(home: Path | None = None) -> str:
    """An address no session has or had."""
    kept = live_dir(home).parent
    while True:
        address = "s-" + "".join(secrets.choice(_ALPHABET) for _ in range(6))
        if not any((kept / folder / address).exists() for folder in ("messages", "reports")) \
                and not (live_dir(home) / f"{address}.json").exists():
            return address


def name_problem(name: str, home: Path | None = None) -> str:
    """Why a chat can't get this name now, or "" when it can."""
    if not re.fullmatch(rf"[A-Za-z0-9_-]{{1,{MAX_NAME}}}", name):
        return f"a name has letters, digits, - and _, and at most {MAX_NAME} of them: {name!r}"
    if name.lower().startswith("s-") or name.isdigit() or re.fullmatch(r"[0-9a-f]{8,}", name):
        return f"{name!r} looks like a session's id: give it a name that can't be taken for one"
    if taken := next((e for e in list_live_sessions(home) if e.get("name") == name), None):
        return f"session {taken.get('session_id')} has the name {name} already"
    return ""


class Claim:
    """An address this process has, until it's released or the process ends, however it ends."""

    def __init__(self, address: str, path: Path, held: IO[bytes] | None):
        self.address, self._path, self._held = address, path, held

    def release(self) -> None:
        held, self._held = self._held, None
        if held is not None:
            # While it's still held: who opened the file meanwhile sees that it's another one now (claim)
            with contextlib.suppress(OSError):
                self._path.unlink()
            held.close()


def claim(address: str, home: Path | None = None) -> Claim | None:
    """
    Take an address for a chat that starts. None when a running chat has it, also one of a version that takes no lock.
    OSError when it can't be locked (a full disk, a home folder on a network disk): `claim_unlocked` goes without.
    """
    path = live_dir(home) / f"{address}.lock"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    while True:
        held = open(path, "ab")
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.fstat(held.fileno()).st_ino != path.stat().st_ino:
                raise FileNotFoundError
        except FileNotFoundError:
            held.close()        # released and removed after it was opened: again, with the file that counts
            continue
        except BlockingIOError:
            held.close()
            return None
        except OSError:
            held.close()
            raise
        taken = Claim(address, path, held)
        if is_live(address, home):
            taken.release()
            return None
        return taken


def claim_unlocked(address: str, home: Path | None = None) -> Claim | None:
    """The same without the lock, going by the registry alone, as before 0.63: two chats that start at once can both get it."""
    return None if is_live(address, home) else Claim(address, live_dir(home) / f"{address}.lock", None)


def is_live(address: str, home: Path | None = None) -> bool:
    entry = _registry_entry(address, home)
    return bool(entry) and session_alive(entry)


def match(entries: Iterable[dict[str, Any]], wanted: str) -> list[dict[str, Any]]:
    """
    The live sessions (registry entries) that `wanted` can mean: one, or several when it isn't clear. What's written out
    whole comes before the start of an id: an address, a name, then the conversation held there now or before.
    """
    entries = list(entries)
    if not wanted:
        return []

    def held(entry: dict[str, Any]) -> list[str]:
        return [str(one) for one in (entry.get("conversation"), *(entry.get("was") or [])) if one]

    ways = (lambda e: e.get("session_id") == wanted, lambda e: e.get("name") == wanted,
            lambda e: e.get("conversation") == wanted, lambda e: wanted in held(e),
            lambda e: any(one.startswith(wanted) for one in (str(e.get("session_id") or ""), *held(e))))
    return next((found for way in ways if (found := [e for e in entries if way(e)])), [])
