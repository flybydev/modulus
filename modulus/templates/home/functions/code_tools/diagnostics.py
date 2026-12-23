# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What an edit broke, said in the edit's own result, so the agent fixes it in the same turn instead of finding out
at the check (or not at all, for a file the tests don't import).

Two kinds, both fast enough to run on every edit: the file's syntax (Python compiled, JSON and TOML parsed, no
tools needed), and ruff, when the repository's static checks include it, on the file before and after the edit.
Only what the edit introduced is reported. Slower checkers (pyright, mypy, tsc) stay at the check step.
EDIT_DIAGNOSTICS = "off" turns it off.
"""

import json
import re
import shlex
import subprocess
from collections import Counter
from pathlib import Path

from code_tools.state import _var, workspace

RUFF_LINE = re.compile(r"^.+?:(\d+):\d+: (\S+)(?: \[\*\])? (.*)$")
PYTHON = {".py", ".pyi"}


def _syntax(path: str, text: str) -> list[str]:
    """The file's syntax error, as `line N: message`, or [] (for Python, JSON and TOML; other files aren't read)."""
    suffix = Path(path).suffix.lower()
    try:
        if suffix in PYTHON:
            compile(text, path, "exec", dont_inherit=True)
        elif suffix == ".json":
            json.loads(text)
        elif suffix == ".toml":
            import tomllib
            tomllib.loads(text)
    except SyntaxError as e:
        return [f"line {e.lineno}: syntax error: {e.msg}"]
    except json.JSONDecodeError as e:
        return [f"line {e.lineno}: invalid JSON: {e.msg}"]
    except ValueError as e:      # tomllib.TOMLDecodeError
        return [f"invalid TOML: {e}"]
    return []


def _ruff_command() -> str | None:
    """The ruff executable when the repository's static checks use ruff."""
    from code_tools.git_flow import _check_tool_kind, check_commands

    for command in check_commands()[0]:
        if _check_tool_kind(command) == "ruff":
            return shlex.split(command)[0]
    return None


def _ruff(ruff: str, path: str, text: str) -> list[tuple[int, str, str]]:
    """Ruff's findings on `text` as the file `path`: (line, code, message)."""
    try:
        done = subprocess.run([ruff, "check", "--output-format=concise", "--stdin-filename", path, "-"],
                              cwd=workspace(), input=text, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    found = []
    for line in done.stdout.splitlines():
        m = RUFF_LINE.match(line)
        if m:
            found.append((int(m.group(1)), m.group(2), m.group(3)))
    return found


def after_edit(path: str, before: str | None, after: str) -> str:
    """What the edit of `path` from `before` (None: a new file) to `after` introduced, as text to append, or ""."""
    if (_var("EDIT_DIAGNOSTICS") or "on").lower() == "off":
        return ""
    problems = [p for p in _syntax(path, after) if before is None or p not in _syntax(path, before)]
    if not problems and Path(path).suffix.lower() in PYTHON:
        ruff = _ruff_command()
        if ruff:
            had = Counter((code, message) for _, code, message in (_ruff(ruff, path, before) if before else []))
            for line, code, message in _ruff(ruff, path, after):
                if had[(code, message)] > 0:
                    had[(code, message)] -= 1
                    continue
                problems.append(f"line {line}: {code} {message}")
    if not problems:
        return ""
    shown = problems[:8] + ([f"and {len(problems) - 8} more"] if len(problems) > 8 else [])
    return "\n\nThis edit introduced problems in " + path + " (fix them now):\n" + "\n".join(f"  {p}" for p in shown)
