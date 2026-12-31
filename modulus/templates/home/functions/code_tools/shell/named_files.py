# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The files a command names that whoever approves it should know of: those that may hold secrets, and the scripts it runs
from outside the workspace.
"""

import ast
import io
import os
import re
import shlex
import token
import tokenize
from pathlib import Path
from typing import Any

from code_tools.approvals.secret_names import SENSITIVE
from code_tools.shell.parsing import SHELLS, _has_short_flag, _split_for_danger, _strip_heredocs, _unwrapped
from code_tools.state import workspace

# What separates the words of a Python snippet that can name files: quotes and commas too
PYTHON_BETWEEN = r"[\s'\"(),=]+"


def _without_attributes(code: str) -> str:
    """
    Python code with its attributes blanked out: outside a string, the `.key` of `grant.key` can't be a file's ending.
    Strings (f-strings whole, whatever is in them) and comments stay as they are, and so does code that doesn't parse.
    """
    if "\r" in code or "\f" in code:
        return code     # lines and columns that aren't counted alike everywhere
    try:
        ast.parse(code)
        tokens = list(tokenize.generate_tokens(io.StringIO(code).readline))
    except (SyntaxError, ValueError, RecursionError, MemoryError, tokenize.TokenError):
        return code
    lines = code.split("\n")
    strings = 0     # how many f-strings the token is in, from Python 3.12: before, one is a single token
    for dot, name in zip(tokens, tokens[1:]):
        kind = token.tok_name[dot.type]
        strings += kind.endswith("STRING_START") - kind.endswith("STRING_END")
        if strings or dot.type != token.OP or dot.string != "." or name.type != token.NAME:
            continue
        for part in (dot, name):
            (row, start), (_, end) = part.start, part.end
            line = lines[row - 1]
            lines[row - 1] = line[:start] + " " * (end - start) + line[end:]
    return "\n".join(lines)


def _python_snippet(command: str) -> tuple[str, str] | None:
    """The program and the code of a command that is `python -c '<code>'` and nothing else, as run_python writes it."""
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if len(words) != 3 or words[1] != "-c" or not re.fullmatch(r"python[\d.]*", os.path.basename(words[0])):
        return None
    # Only when nothing in it is the shell's to read, which shlex wouldn't show ($(cat x) in double quotes)
    program, _, code = words
    return (program, code) if command == f"{shlex.quote(program)} -c {shlex.quote(code)}" else None


def _secrets_in(text: str, between: str = r"[\s=()`<;|&]+") -> str:
    """The files a command names that may hold secrets (the first three), or "". `between` separates its words."""
    snippet = _python_snippet(text)
    if snippet:
        text = f"{snippet[0]} -c {_without_attributes(snippet[1])}"
    return ", ".join([t for t in re.split(between, text) if SENSITIVE.search(os.path.expanduser(t.strip("'\"")))][:3])


# Programs that run the file they're given
_RUNS_FILES = re.compile(r"(ba|z|da|k|c|tc)?sh|source|\.|python[\d.]*|node|deno|bun|ruby|perl|php|lua|Rscript|osascript")
# The most of a script's text an approval carries
SCRIPT_CHARS = 20_000
# The most of a script that's read: a file can be of any size
_SCRIPT_BYTES = 1_000_000


def _shell_text(args: list[str]) -> int | None:
    """Where the text of a shell's -c is in its arguments. None when it runs a file, whose own arguments come after it."""
    at = 0
    while at < len(args) and args[at][:1] in ("-", "+") and args[at] not in ("-", "--"):
        if _has_short_flag(args[at], "c"):
            return at + 1
        takes_value = args[at] in ("--rcfile", "--init-file") or re.fullmatch(r"[-+][A-Za-z]*[oO]", args[at])
        at += 2 if takes_value else 1
    return None


def _scripts_outside(command: str) -> list[dict[str, Any]]:
    """
    The script files a command runs from outside the workspace (the session folder, /tmp), which no diff shows: `path`
    and `text`, with how many characters are `cut` from its end, or a `note` on why the text isn't there.
    """
    root = workspace().resolve()
    found: dict[Path, dict[str, Any]] = {}

    def walk(text: str, folder: Path, depth: int) -> None:
        for tokens in _split_for_danger(_strip_heredocs(text) or text):
            tokens = _unwrapped(tokens)
            if tokens[:2] == ["uv", "run"]:
                tokens = tokens[2:]
            if not tokens:
                continue
            program, args = tokens[0], tokens[1:]
            name = os.path.basename(program)
            if name in ("cd", "pushd"):
                there = [arg for arg in args if not arg.startswith("-")]
                folder = folder / os.path.expanduser(there[0]) if there else Path.home()
                continue
            inner = _shell_text(args) if name in SHELLS else None
            if inner is not None:
                if depth < 4:
                    walk(" ".join(args[inner:inner + 1]), folder, depth + 1)
                continue
            named = [program] if "/" in program else []
            if _RUNS_FILES.fullmatch(name):
                for arg in args:
                    if arg in ("-c", "-m", "-e"):
                        break
                    if not arg.startswith("-") and (folder / os.path.expanduser(arg)).is_file():
                        named.append(arg)
                        break
            for script in named:
                path = (folder / os.path.expanduser(script)).resolve()
                if path not in found and path.is_file() and root not in path.parents:
                    if (shown := _script_text(path)) is not None:
                        found[path] = {"path": str(path), **shown}

    try:
        walk(command, root, 0)
    except (OSError, ValueError, RuntimeError):
        pass    # a path that can't be looked at: the approval shows the command, as it always does
    return list(found.values())


def _script_text(path: Path) -> dict[str, Any] | None:
    if SENSITIVE.search(path.as_posix()):
        return {"note": "it may hold secrets, so its text isn't here"}
    try:
        # `path` has its links followed already. One put there since could lead to a file with secrets, so it isn't opened
        with open(path, "rb", opener=lambda name, flags: os.open(name, flags | getattr(os, "O_NOFOLLOW", 0))) as file:
            data = file.read(_SCRIPT_BYTES)
            unread = max(0, os.fstat(file.fileno()).st_size - len(data))
    except OSError as e:
        return {"note": f"its text couldn't be read ({e.strerror or e})"}
    if b"\0" in data[:4096]:
        return None    # a program, not a script
    text = data.decode("utf-8", errors="replace").replace("\r\n", "\n")
    return {"text": text[:SCRIPT_CHARS], "cut": max(0, len(text) - SCRIPT_CHARS) + unread}
