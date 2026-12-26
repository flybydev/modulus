# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Allow rules for actions that need approval: how a rule matches a command, and which rules the log of decisions
suggests, because the person said yes to the same thing each time. Suggesting is all this does: a rule is only saved
when the person chooses it.
"""
from __future__ import annotations

import fnmatch
import os
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# A rule is suggested after this many approvals, in this many sessions or on this many days
MIN_APPROVALS = 3
MIN_SPREAD = 2

# Patterns that would allow any code at all: a program that runs what it's given, without saying what
_ANYTHING = re.compile(r"(?:python[\d.]*|node|deno|ruby|perl|(?:ba|z|da|k|c|tc)?sh|git|env|sudo|doas|xargs|eval|exec|time|"
                       r"timeout|nice|nohup)(?: -\w*)?")


def matches(command: str, pattern: str) -> bool:
    """
    Whether a rule covers a command. A pattern without * matches the command and the command with more arguments;
    * matches anything. A pattern names the program by its last path part (`check.sh` covers `scripts/check.sh`,
    `./check.sh`), unless it has a path itself, which matches as written.
    """
    command, pattern = " ".join(command.split()), " ".join(pattern.split())
    head, _, rest = command.partition(" ")
    if "/" in head and "/" not in pattern.split(" ")[0]:
        command = os.path.basename(head) + (" " + rest if rest else "")
    if "*" in pattern or "?" in pattern:
        return fnmatch.fnmatchcase(command, pattern)
    return command == pattern or command.startswith(pattern + " ")


@dataclass
class Suggestion:
    """A rule the person's answers suggest."""
    pattern: str
    count: int = 0
    # The one workspace (its path) it was allowed in, or None when there were several: the rule is for everywhere
    workspace: str | None = None
    sessions: set[str] = field(default_factory=set)
    days: set[str] = field(default_factory=set)

    @property
    def where(self) -> str | None:
        """The workspace as a person knows it: its folder's name."""
        return Path(self.workspace).name if self.workspace else None

    @property
    def spread(self) -> str:
        """`in 2 sessions`, or `on 2 days` when that's what there is."""
        n, what = (len(self.sessions), "session") if len(self.sessions) >= MIN_SPREAD else (len(self.days), "day")
        return f"{'in' if what == 'session' else 'on'} {n} {what}{'' if n == 1 else 's'}"

    def to_dict(self) -> dict[str, Any]:
        return {"pattern": self.pattern, "count": self.count, "sessions": len(self.sessions), "days": len(self.days),
                "workspace": self.workspace}


def _day(at: Any) -> str | None:
    """The day of a logged time, or None for one that isn't a time."""
    try:
        return time.strftime("%Y-%m-%d", time.localtime(float(at)))
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def suggestions(decisions: Iterable[dict[str, Any]],
                covered: Callable[[str, str | None], bool] = lambda pattern, workspace: False) -> list[Suggestion]:
    """
    The rules a log of decisions suggests, the most used first: what the person allowed at least MIN_APPROVALS times,
    in MIN_SPREAD sessions or on as many days, and never declined. Yeses to hard limits and to destructive actions
    don't count, nor do those that can't be saved. `covered(pattern, workspace)` says a saved rule allows it already.
    A workspace is its whole path. Logs from before 0.52 have only the folder's name, which several can share, so a yes
    in them doesn't count (a no still does).
    """
    found: dict[str, Suggestion] = {}
    where: dict[str, set[str]] = {}
    declined: set[str] = set()
    for line in decisions:
        person = line.get("person")
        keys = line.get("keys")
        if not person or not isinstance(keys, list):
            continue
        # A cut or scrubbed key doesn't say what was allowed
        keys = {k for k in keys if isinstance(k, str) and k and "<redacted>" not in k and not k.endswith("...")}
        if not str(person).startswith("yes") or line.get("outcome") != "allowed":
            declined |= keys
            continue
        # Logs from before `lasting` was written: a terminal pane's id means nothing tomorrow
        if (line.get("hard_limit") or line.get("destructive")
                or not line.get("lasting", line.get("kind") != "terminal")):
            continue
        workspace, day = str(line.get("workspace") or ""), _day(line.get("at"))
        if not os.path.isabs(workspace) or day is None:
            continue
        for key in keys:
            if _ANYTHING.fullmatch(key):
                continue
            item = found.setdefault(key, Suggestion(key))
            item.count += 1
            if line.get("session"):
                item.sessions.add(str(line["session"]))
            item.days.add(day)
            where.setdefault(key, set()).add(workspace)
    result = []
    for key, item in found.items():
        if key in declined or item.count < MIN_APPROVALS or max(len(item.sessions), len(item.days)) < MIN_SPREAD:
            continue
        item.workspace = next(iter(where[key])) if len(where[key]) == 1 else None
        if not covered(key, item.workspace):
            result.append(item)
    return sorted(result, key=lambda s: (-s.count, s.pattern))


def covered_by(file: Path) -> Callable[[str, str | None], bool]:
    """
    Whether the rules in a permissions.toml cover a pattern, for `suggestions` where the workspace isn't open: its
    [workspace."<root>"] rules count for a pattern from that workspace.
    """
    import tomlkit
    try:
        data = tomlkit.parse(file.read_text(encoding="utf-8")).unwrap() if file.is_file() else {}
    except Exception:
        data = {}
    scoped = data.get("workspace")
    scoped = scoped if isinstance(scoped, dict) else {}

    def covered(pattern: str, workspace: str | None) -> bool:
        tables = [data, scoped.get(workspace) if workspace else None]
        return any(rule == pattern or matches(pattern, str(rule))
                   for table in tables if isinstance(table, dict) for rule in table.get("allow") or [])
    return covered
