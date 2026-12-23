# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What agents did in past sessions, counted, so the code agent's prompts and tools can be tuned by
measurement instead of by impression.

Sessions are read from the conversations agents keep on disk (`persist = true`:
`.modulus/memory/conversations/<memory>/<agent or shared>/<session>-<hash>.json`), whose turns list
every tool call with its arguments and result. A command is matched against PATTERNS: the
workarounds an agent reaches for when it doesn't use a built-in way (`nohup ... &` and `sleep`
instead of a background command with a wake-up, `| tail` instead of reading saved output). The same
Report is used by `modulus eval` to score how a case was done, not only whether it passed.
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Where a command word can start: the beginning, after a separator, or inside a quoted remote command
_START = r"(?:^|[;&|(\n'\"]|\b(?:then|do|else)\b)\s*"

# name: (regex over the command, what to use instead)
PATTERNS: dict[str, tuple[str, str]] = {
    "nohup": (_START + r"nohup\b",
              "run_command(background=true, notify=true) keeps it running with an id, a log and a wake-up"),
    "background with &": (r"(?<![&>|<])&(?![&>])\s*(?:$|[;)\n'\"])",
                          "run_command(background=true) instead of a shell `&`"),
    "sleep": (_START + r"sleep\s+\d",
              "end the reply after starting a background command with notify=true, or schedule_wakeup"),
    "head/tail pipe": (r"\|\s*(?:head|tail)\b", "long output is saved to a file the agent can read in parts"),
    "tail of a file": (r"(?:^|[;&(\n'\"])\s*tail\s", "read_process for a background command's output, or read_file with offset"),
    "cut": (r"\bcut\s+-[cdf]", "long output is saved to a file the agent can read in parts"),
    "ssh": (r"(?:^|[;&|(\n\s'\"])ssh\s", "a host in modulus.toml, with its own approvals"),
    "copy to a host": (r"\b(?:rsync|scp)\b", "a host's code sync"),
    "script written by heredoc": (r"\bcat\s*>\s*\S+\s*<<", "edit_file or multi_edit, which need no approval"),
    "python -c or script": (r"\bpython3?\s+(?:-c\b|-\s*<<|/tmp/)", "edit tools for edits; run_tests for checks"),
}
_COMPILED = {name: re.compile(regex, re.MULTILINE) for name, (regex, _) in PATTERNS.items()}
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp")


def command_patterns(command: str) -> list[str]:
    """The PATTERNS a shell command matches, in PATTERNS' order."""
    return [name for name, regex in _COMPILED.items() if regex.search(command)]


def _example(command: str, pattern: str) -> str:
    """The part of a command around where it matches a pattern, on one line."""
    match = _COMPILED[pattern].search(command)
    if match is None:
        return ""
    start = max(0, match.start() - 60)
    text = " ".join(command[start:match.end() + 100].split())
    return ("..." if start else "") + text[:160]


@dataclass
class Report:
    """Tool calls and the workarounds among them, over any number of turns and sessions."""
    sessions: int = 0
    turns: int = 0
    commands: int = 0
    errors: int = 0
    denied: int = 0
    images_read: int = 0
    tools: Counter = field(default_factory=Counter)
    patterns: Counter = field(default_factory=Counter)
    examples: dict[str, str] = field(default_factory=dict)

    def add_tools(self, calls: list[dict[str, Any]]) -> None:
        for call in calls:
            name = str(call.get("name") or "")
            arguments = call.get("arguments") or {}
            result = str(call.get("result") or "")
            self.tools[name] += 1
            if call.get("is_error"):
                self.errors += 1
            if result.startswith("not run") or "denied" in result[:200].lower():
                self.denied += 1
            if name == "read_file" and str(arguments.get("path", "")).lower().endswith(IMAGE_SUFFIXES):
                self.images_read += 1
            if name == "run_command":
                self.commands += 1
                command = str(arguments.get("command") or "")
                if arguments.get("background"):
                    self.patterns["background=true"] += 1
                for pattern in command_patterns(command):
                    self.patterns[pattern] += 1
                    if pattern not in self.examples:
                        self.examples[pattern] = _example(command, pattern)
            # A helper's own calls, when they were recorded with the call that started it
            nested = call.get("calls")
            if isinstance(nested, list):
                self.add_tools(nested)

    def add_turns(self, turns: list[dict[str, Any]]) -> None:
        for turn in turns:
            self.turns += 1
            self.add_tools(turn.get("tools") or [])
            for helper in turn.get("helpers") or []:
                self.add_tools(helper.get("calls") or [])

    def to_dict(self) -> dict[str, Any]:
        per = {name: round(100 * n / self.commands, 1) for name, n in self.patterns.items()} if self.commands else {}
        return {"sessions": self.sessions, "turns": self.turns, "commands": self.commands, "errors": self.errors,
                "denied": self.denied, "images_read": self.images_read, "tools": dict(self.tools.most_common()),
                "patterns": dict(self.patterns.most_common()), "per_100_commands": per,
                "examples": self.examples}

    def summary(self) -> str:
        sessions = f"{self.sessions} session{'' if self.sessions == 1 else 's'}"
        lines = [f"{sessions}, {self.turns} requests, {sum(self.tools.values())} tool calls, "
                 f"{self.commands} commands ({self.errors} errors, {self.denied} denied)"]
        if self.tools:
            lines.append("")
            lines.append("Tools: " + ", ".join(f"{name} {n}" for name, n in self.tools.most_common(12)))
        lines.append("")
        lines.append("Workarounds (per 100 commands), and what to use instead:")
        shown = [(name, n) for name, n in self.patterns.most_common() if name in PATTERNS]
        if not shown:
            lines.append("  none")
        for name, n in shown:
            share = 100 * n / self.commands if self.commands else 0
            lines.append(f"  {name:<26} {n:>5}  {share:5.1f}   {PATTERNS[name][1]}")
            if self.examples.get(name):
                lines.append(f"  {'':<26}        e.g. {self.examples[name]}")
        lines.append(f"\nBuilt-in ways used: background=true {self.patterns['background=true']}, "
                     f"images read {self.images_read}")
        return "\n".join(lines)


@dataclass
class Session:
    session_id: str
    path: Path
    turns: list[dict[str, Any]]

    @property
    def last_at(self) -> float:
        return max((float(t.get("at") or 0) for t in self.turns), default=0.0)


def load_sessions(project: Path, since_days: float | None = None, session: str | None = None) -> list[Session]:
    """The project's saved conversations, newest first, optionally only recent ones or one session (by prefix)."""
    root = Path(project) / ".modulus" / "memory" / "conversations"
    found: list[Session] = []
    cutoff = time.time() - since_days * 86400 if since_days is not None else None
    for file in root.glob("*/*/*.json") if root.is_dir() else []:
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not isinstance(data.get("turns"), list):
            continue
        sid = str(data.get("session_id") or file.stem.rsplit("-", 1)[0])
        if session and not sid.startswith(session):
            continue
        item = Session(sid, file, [t for t in data["turns"] if isinstance(t, dict)])
        if cutoff is not None and item.last_at < cutoff:
            continue
        found.append(item)
    return sorted(found, key=lambda s: s.last_at, reverse=True)


def report_for(sessions: list[Session]) -> Report:
    report = Report()
    for item in sessions:
        report.sessions += 1
        report.add_turns(item.turns)
    return report
