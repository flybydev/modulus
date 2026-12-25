# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What an edit broke, said in the edit's own result, so the agent fixes it in the same turn instead of finding out
at the check (or not at all, for a file the tests don't import).

Two kinds, both fast enough to run on every edit: the file's syntax (Python compiled, JSON and TOML parsed, no
tools needed), and ruff, when the repository's static checks include it, on the file before and after the edit.
Only what the edit introduced is reported. A slower type checker the static checks use (pyright or mypy) runs on
the edited Python file in the background, and the errors on the lines the edit changed come with the agent's next
edit or read_file result, instead of failing the check step a round later. EDIT_DIAGNOSTICS = "off" turns it off.
"""

import difflib
import hashlib
import json
import re
import shlex
import subprocess
import threading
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


# Errors on the lines the type checker found: pyright's text output, and mypy's
TYPE_LINE = re.compile(r"^\s*(?P<file>.+?):(?P<line>\d+)(?::\d+)?(?: - |: )error: (?P<message>.*)$")
TYPE_TIMEOUT = 120
# Finished background type checks not yet told: (path, checker, problems)
_found: list[tuple[str, str, list[str]]] = []
_found_lock = threading.Lock()


def _type_checker() -> list[str] | None:
    """The type checker the repository's static checks run (pyright or mypy), as the start of a command line."""
    from code_tools.git_flow import _check_tool_kind, check_commands

    for command in check_commands()[0]:
        kind = _check_tool_kind(command)
        if kind in ("pyright", "mypy"):
            parts = shlex.split(command)
            at = next((i for i, p in enumerate(parts) if Path(p).name == kind), 0)
            return parts[:at + 1]
    return None


def _changed_lines(before: str | None, after: str) -> set[int]:
    """The 1-based lines of `after` that the edit added or changed (every line, for a new file)."""
    new = after.splitlines()
    if before is None:
        return set(range(1, len(new) + 1))
    changed: set[int] = set()
    for tag, _, _, j1, j2 in difflib.SequenceMatcher(None, before.splitlines(), new, autojunk=False).get_opcodes():
        if tag in ("replace", "insert"):
            changed.update(range(j1 + 1, j2 + 1))
        elif tag == "delete":
            changed.update({j1, j1 + 1})
    return changed


def _type_check(checker: list[str], root: Path, path: str, after: str, lines: set[int]) -> None:
    """Run the type checker on one file; keep the errors on `lines`, if the file is still what was checked."""
    try:
        done = subprocess.run([*checker, path], cwd=root, capture_output=True, text=True, timeout=TYPE_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return
    try:
        if hashlib.sha256((root / path).read_bytes()).digest() != hashlib.sha256(after.encode()).digest():
            return    # edited again since: that edit's check reports instead
    except OSError:
        return
    problems = []
    for line in done.stdout.splitlines():
        m = TYPE_LINE.match(line)
        if m and Path(m.group("file")).name == Path(path).name and int(m.group("line")) in lines:
            problems.append(f"line {m.group('line')}: {m.group('message').strip()}")
    if problems:
        with _found_lock:
            _found.append((path, Path(checker[-1]).name, problems))


def found_since() -> str:
    """What background type checks found since the agent was last told, as text to append to a result, or ""."""
    with _found_lock:
        found, _found[:] = list(_found), []
    if not found:
        return ""
    lines = []
    for path, checker, problems in found:
        shown = problems[:8] + ([f"and {len(problems) - 8} more"] if len(problems) > 8 else [])
        lines.append(f"{checker} on {path}, after your edit:\n" + "\n".join(f"  {p}" for p in shown))
    return "\n\nType errors on lines you changed (fix them now):\n" + "\n".join(lines)


# Per file being checked: the newest text to check next and the lines changed since its last check, or None
_queued: dict[tuple[Path, str], tuple[str, set[int]] | None] = {}


def _start_type_check(path: str, before: str | None, after: str) -> None:
    """One check at a time per file: edits made while it runs are checked together once it's done."""
    checker = _type_checker()
    lines = _changed_lines(before, after)
    if not checker or not lines:
        return
    root = workspace()
    key = (root, path)
    with _found_lock:
        if key in _queued:
            waiting = _queued[key]
            _queued[key] = (after, (waiting[1] if waiting else set()) | lines)
            return
        _queued[key] = None

    def work(text: str, changed: set[int]) -> None:
        while True:
            _type_check(checker, root, path, text, changed)
            with _found_lock:
                waiting = _queued.get(key)
                if waiting is None:
                    _queued.pop(key, None)
                    return
                _queued[key] = None
            text, changed = waiting

    threading.Thread(target=work, args=(after, lines), daemon=True).start()


def syntax_problems(path: str, before: str | None, after: str) -> str:
    """after_edit for a file outside the workspace, which the project's linter and type checker have no say in."""
    if (_var("EDIT_DIAGNOSTICS") or "on").lower() == "off":
        return ""
    had = _syntax(path, before) if before is not None else []
    problems = [p for p in _syntax(path, after) if p not in had]
    return (f"\n\nThis edit introduced problems in {path} (fix them now):\n"
            + "\n".join(f"  {p}" for p in problems[:8])) if problems else ""


def after_edit(path: str, before: str | None, after: str) -> str:
    """What the edit of `path` from `before` (None: a new file) to `after` introduced, as text to append, or ""."""
    if (_var("EDIT_DIAGNOSTICS") or "on").lower() == "off":
        return ""
    earlier = found_since()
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
    if Path(path).suffix.lower() in PYTHON and not _syntax(path, after):
        _start_type_check(path, before, after)
    if not problems:
        return earlier
    shown = problems[:8] + ([f"and {len(problems) - 8} more"] if len(problems) > 8 else [])
    return (earlier + "\n\nThis edit introduced problems in " + path + " (fix them now):\n"
            + "\n".join(f"  {p}" for p in shown))
