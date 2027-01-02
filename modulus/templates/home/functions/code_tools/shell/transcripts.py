# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Whether a command reads Claude Code's transcripts (approvals/transcripts.py), as far as its text tells: a script that puts
the path together itself isn't seen here.
"""

import os
import re
from pathlib import Path

from code_tools.approvals.permissions import permit
from code_tools.approvals.saved_rules import workspace_or_start
from code_tools.approvals.transcripts import transcript_folders, transcripts_action, where
from code_tools.shell.dangers import LONE_AMPERSAND
from code_tools.shell.parsing import (
    PWD,
    REDIRECT_OPS,
    SHELLS,
    SUBSHELL_CMD,
    has_short_flag,
    read_by_shell,
    split_for_danger,
    strip_heredocs,
    unwrapped,
)
from code_tools.shell.rules import BRACES, FILLED_IN, INTERPRETER
from modulus.core.text import one_line

# Programs that go through all of a folder: those that do so in the folder they run in, those that need to be told a folder, and
# those that do with an option
_SEARCH = {"find", "rg", "fd", "fdfind", "ag", "ack", "tree", "du", "rgrep"}
# Programs whose first word, but for options, is what to look for, unless one of their options says it
_PATTERN_FIRST = {"rg", "ag", "ack", "grep", "egrep", "fgrep", "rgrep"}
_TAKE_ALL = {"tar", "zip", "rsync", "ditto", "cp", "scp", "mv", "ln"}
_WITH_OPTION = {"ls", "grep", "egrep", "fgrep", "diff"}


def transcripts_allowed(command: str, typed: bool = False) -> None:
    """Ask before a command that reads the transcripts; raise when it may not. `typed`: into a pane, whose folder isn't known."""
    folders = {workspace_or_start(), *([Path.home()] if typed else [])}
    if _reads(command, folders, typed) and (refused := permit(transcripts_action(f"`{one_line(command, 300)}`"))):
        raise ValueError(refused)


def _reads(command: str, folders: set[Path], typed: bool = False, depth: int = 0) -> bool:
    plain = re.sub(r"[\\'\"]", "", command)
    hinted = ".claude" in plain.casefold() or "CLAUDE_CONFIG_DIR" in plain
    spelled = hinted and "projects" in plain.casefold()
    if depth > 4:
        return hinted
    within = [found[1] or found[2] for found in SUBSHELL_CMD.finditer(command)]
    if any(_reads(text, folders, typed, depth + 1) for text in filter(None, [*within, read_by_shell(command)])):
        return True
    text = (strip_heredocs(command) or command).lstrip("! ")    # `!ls` is how a command is typed into a chat
    # A `cd` in a subshell, a pipe or a loop, or one that may not run, leaves other commands where they were
    apart = LONE_AMPERSAND.search(text) or re.search(r"[()|]|\b(?:for|while|until)\b", text)
    for segment in split_for_danger(text, redirects=True):
        words = [word for word in segment if word not in REDIRECT_OPS]
        program, *args = unwrapped(words) or [""]
        if program == "uv" and args[:1] == ["run"] and args[1:]:
            program, *args = args[1:]
        program = os.path.basename(program)
        if program == "ssh":
            continue    # another machine's files
        if program in ("cd", "pushd"):
            to = next((_filled_in(arg) for arg in args if arg not in ("-P", "-L", "--")), "~")
            led = {folder / os.path.expanduser(to) for folder in folders}
            if any(where(folder / "projects") == "in" for folder in led) or hinted and FILLED_IN.search(to):
                return True
            folders = led if not apart and all(map(os.path.isdir, led)) else folders | led
            continue
        inline = next((i + 1 for i, arg in enumerate(args) if has_short_flag(arg, "c")), None) if program in SHELLS else None
        if program == "eval" or inline is not None:
            if _reads(" ".join(args[inline or 0:][:None if program == "eval" else 1]), folders, typed, depth + 1):
                return True
            continue
        if spelled and (program in SHELLS or INTERPRETER.fullmatch(program)):
            return True    # its code can put the two names together
        flags = "".join(arg for arg in args if re.match(r"-\w", arg))
        whole = program in _SEARCH | _TAKE_ALL or program in _WITH_OPTION and (
            "r" in flags and program != "ls" or "R" in flags or any("recurs" in arg for arg in args)) or (
            program == "git" and "--no-index" in args)
        # What is looked for, a commit's message and where files are copied to are no places it reads
        given = [word for before, word in zip(["", *segment], segment) if before not in REDIRECT_OPS and word in args]
        plain = [word for word in given if not word.startswith("-")]
        if program in _PATTERN_FIRST and plain and not re.search("[ef]", flags) and not re.search("--(file|reg)", " ".join(args)):
            words.remove(plain[0])
        elif program == "git" and args[:1] == ["commit"]:
            words = [word for before, word in zip(["", *words], words) if before not in ("-m", "--message")]
        elif program in ("cp", "mv", "scp") and len(plain) > 1 and "t" not in flags and "--target" not in " ".join(args):
            whole = any("around" == _place(piece, folders, False) for word in plain[:-1] for piece in _pieces(word))
        found = {_place(piece, folders, spelled or hinted and whole) for word in words for piece in _pieces(word)}
        if whole and not typed and program not in _TAKE_ALL:
            found |= {where(folder) for folder in folders}
        if "in" in found or whole and "around" in found:
            return True
    return False


def _filled_in(word: str) -> str:
    """A word with the variables whose value is known."""
    word = re.sub(r"\$HOME\b|\$\{HOME\}", lambda _: str(Path.home()), PWD.sub(".", word))
    return re.sub(r"\$CLAUDE_CONFIG_DIR\b|\$\{CLAUDE_CONFIG_DIR\}", lambda _: str(transcript_folders()[-1].parent), word)


def _pieces(word: str) -> set[str]:
    """What in a word may be a path: all of it, `of=x`, `-Cx`, and the words of a quoted text."""
    joined = {word[2:]} if re.match(r"-\w.", word) else set()
    return {word, *joined, *re.split(r"[\s=:,;|&<>()\[\]'\"]+", BRACES.sub("*", word))} - {""}


def _place(piece: str, folders: set[Path], hinted: bool) -> str:
    piece = _filled_in(piece)
    if FILLED_IN.search(piece):
        return "in" if hinted else ""    # a variable that may hold the folder the command names elsewhere
    try:
        places = {where(folder / os.path.expanduser(piece)) for folder in folders}
    except (OSError, ValueError):
        return ""    # too long for a path
    return "in" if "in" in places else "around" if "around" in places else ""
