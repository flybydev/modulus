# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What a person lets one job do without asking, named at the start of its request:

    @scope read:~/notes/release claude:release-lead @task Prepare the release

`read:` is a folder whose files may be read (never changed), and `claude:` a Claude Code session that may be messaged,
by its name, pid, address or folder. A value with spaces goes in quotes.

Only the entrances a person's own words come through call `take`: a terminal chat's requests, and `-p`. Text an agent
wrote or read never gets there: automatic messages start with a mark of their own, and the chat refuses a scope that
another session's agent sent (`agent_session` in sessions/bus.py). Everything after that only sees the scope through
`current_scope()`, so words in a flow, a file or a tool's result grant nothing.
"""

from __future__ import annotations

import contextvars
import os
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# It may follow a word that picks a route (@task), as people start their requests with that
_START = re.compile(r"\s*(?P<route>@\w+\s+)?@scope\s+(?=(?:read|claude|write):\S)", re.IGNORECASE)
_WORD = re.compile(r"""(read|claude|write):("[^"]*"|'[^']*'|\S+)\s*""", re.IGNORECASE)


@dataclass(frozen=True)
class Scope:
    folders: tuple[Path, ...] = ()
    # Names, pids and uds: addresses as they were given, folders and socket paths resolved
    claude: tuple[str, ...] = ()

    def reads(self, path: Path) -> Path | None:
        """The folder that lets `path` be read, or None."""
        full = path.resolve()
        return next((folder for folder in self.folders if full == folder or folder in full.parents), None)

    def messages(self, session: Any) -> str | None:
        """What names this Claude session (a claude_peer.ClaudeSession), or None."""
        places = {os.path.realpath(place) for place in (session.cwd, session.socket_path) if place}
        names = {str(session.pid), session.name.lower()} - {""}
        return next((given for given in self.claude if given in places or given.lower() in names), None)

    def __str__(self) -> str:
        return "; ".join([*(f"read {folder}" for folder in self.folders),
                          *(f"message the Claude Code session {given}" for given in self.claude)])

    def to_dict(self) -> dict[str, list[str]]:
        return {"read": [str(folder) for folder in self.folders], "claude": list(self.claude)}


def from_dict(saved: Any) -> Scope | None:
    """A scope saved with `to_dict`, or None."""
    if not isinstance(saved, dict):
        return None
    folders, claude = (tuple(v for v in saved.get(key) or [] if isinstance(v, str)) for key in ("read", "claude"))
    return Scope(tuple(Path(f) for f in folders), claude) if folders or claude else None


_scope: contextvars.ContextVar[Scope | None] = contextvars.ContextVar("modulus_scope", default=None)
_said: contextvars.ContextVar[Sequence[str]] = contextvars.ContextVar("modulus_person_said", default=())


def current_scope() -> Scope | None:
    """The scope the person gave the job this runs in, or None."""
    return _scope.get()


def person_said() -> tuple[str, ...]:
    """
    The person's own last messages in the task this runs in, the latest last: what its job is, also in an automatic
    turn, where the request is a program's message or a task an agent wrote. Empty where nothing vouches for them.
    """
    return tuple(_said.get())


# Around what goes along with a person's request without being their words (terminal/tasks/held.py)
_ALSO, _ALSO_END = "<also-came>", "</also-came>"


def with_also(text: str, also: str) -> str:
    """A person's request, with something for the agent to read that they didn't write: `persons_words` leaves it out."""
    also = also.replace(_ALSO_END, "</also came>")
    return f"{text.rstrip()}\n\n{_ALSO}\n{also}\n{_ALSO_END}"


def persons_words(text: str) -> str:
    """
    A request without what `with_also` added: for whatever goes by the person's own words. Up to the last end mark, as
    what came along can have one in it; without any (the text was cut), nothing after the start counts as theirs.
    """
    asked, start, rest = text.partition(f"{_ALSO}\n")
    if not start:
        return text
    return asked.rstrip() + (rest.rpartition(_ALSO_END)[2] if _ALSO_END in rest else "")


@contextmanager
def with_scope(scope: Scope | None, said: Sequence[str] = ()) -> Iterator[None]:
    """
    Bind a job's scope, and what the person said of it (read when it's asked for, so a list can grow meanwhile). None
    too: what starts inside another job's turn doesn't have that one's.
    """
    token, words = _scope.set(scope), _said.set(said)
    try:
        yield
    finally:
        _said.reset(words)
        _scope.reset(token)


def split(text: str) -> tuple[list[tuple[str, str]], str]:
    """What the @scope at the start of a request names, as (kind, value), and the request without it."""
    named: list[tuple[str, str]] = []
    while start := _START.match(text):
        at = start.end()
        while word := _WORD.match(text, at):
            named.append((word.group(1).lower(), word.group(2).strip("\"'")))
            at = word.end()
        text = (start.group("route") or "") + text[at:]
    return named, text.strip() if named else text


def take(text: str, base: Path) -> tuple[str, Scope | None, list[str]]:
    """
    A person's request without its @scope, the scope, and what couldn't be granted, with why. Folders are relative to
    `base`. A request that's nothing but a scope is kept as it is.
    """
    named, rest = split(text)
    folders: list[Path] = []
    claude: list[str] = []
    problems: list[str] = []
    for kind, value in named:
        if kind == "write":
            problems.append(f"write:{value}: a scope only lets files be read")
        elif kind == "claude":
            address = value.removeprefix("uds:")
            claude.append(str((base / os.path.expanduser(address)).resolve())
                          if address.startswith(("/", "~", ".")) else value)
        else:
            folder, home = (base / os.path.expanduser(value)).resolve(), Path.home().resolve()
            if not folder.is_dir():
                problems.append(f"read:{value}: {'not a folder' if folder.exists() else 'there is no such folder'}")
            elif folder == home or folder in home.parents or folder == Path(folder.anchor):
                problems.append(f"read:{value}: too broad, it holds nearly everything")
            else:
                folders.append(folder)
    granted = Scope(tuple(dict.fromkeys(folders)), tuple(dict.fromkeys(claude))) if folders or claude else None
    return rest or text, granted, problems
