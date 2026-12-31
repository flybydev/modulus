# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Deletes whose targets can't all be read from the command (`rm -r "$OLD_DATA"`): the person is asked about those, never a
model, which can't tell either (`classify` in permissions.py). Only text is read, with the parts of shell/parsing.py, and
what counts as a delete is what delete_targets.py and shell/dangers.py know as one.
"""

import os
import re
import shlex
from dataclasses import dataclass, field, replace

from code_tools.approvals.classifier_facts import _uncommented
from code_tools.approvals.delete_targets import _DELETERS, _RUNS_NOTHING, _targets
from code_tools.shell.dangers import destructive_reason
from code_tools.shell.parsing import (
    _EXPORTS,
    _FROM_TEXT,
    _MAX_NESTING,
    _QUOTED_DOLLAR,
    _SETS_VARIABLES,
    _SUBSHELL_CMD,
    _VARIABLE,
    ASSIGNMENT,
    SHELLS,
    SUBSTITUTED,
    TEMP_FOLDER,
    _has_short_flag,
    _mark_quoted,
    _split_for_danger,
    _ssh_parts,
    _strip_heredocs,
    _unwrapped,
)
from modulus.core.text import start_of

# What only running the command fills in. Not a brace list or a pattern, which can be read
_FILLED_BY_RUNNING = re.compile(rf"[${_QUOTED_DOLLAR}][\w{{(@*!?#$-]|`|{SUBSTITUTED}")
_EXPANSION = re.compile(rf"[${_QUOTED_DOLLAR}](?:\{{[^}}]*\}}|\w+|[@*!?#$-])")
# A new file or folder of the command's own
_MAKES_TEMP = re.compile(r"\s*mktemp(?:\s+-d)?(?:\s+-t\s+[A-Za-z0-9_][\w.-]*)?\s*")
# `env -C x`, `sudo -D x`, `sudo --chroot=x`: where the command after it runs
_RUNS_IN = re.compile(r"(?s)(?:-\w*[CDR]|--(?:chdir|chroot)=?)(.*)")
# What a program that isn't known may be given to run
_RUNS_DELETES = {*_DELETERS, *SHELLS, "find", "rsync", "eval"}
# `X+=a` and `X[0]=a`
_CHANGES_VARIABLE = re.compile(r"([A-Za-z_]\w*)(?:\[[^\]]*\])?\+?=")
_MOST_SHOWN = 80
# A longer value counts as unread: `x=$x$x` over and over doubles it each time
_LONGEST_VALUE = 1000
# Reading commands that a find runs in each other takes twice as long for each one more
_MOST_RUN_BY_FIND = 8


@dataclass
class _Shell:
    """What is known where a part of a command runs."""
    # The text each variable was set to, or None when that can't be read
    known: dict[str, str | None] = field(default_factory=lambda: {"HOME": "~", "PWD": "."})
    piped: bool = False    # it gets its last arguments from another command's output
    adrift: str = ""    # the folder it went to, when that can't be read
    at_exit: list[str] = field(default_factory=list)    # what `trap` was given, which runs after all the rest


def unclear_delete(command: str) -> str:
    """Why nobody can tell from a command all that it deletes, in a sentence for the person, or ""."""
    what = _in_text(command, _Shell(), 0)
    return f"It can't be told from the command what {what} will delete." if what else ""


def _in_text(text: str, shell: _Shell, depth: int) -> str:
    """The first target in a shell's text that can't be read, as the question names it, or ""."""
    if depth > 4:
        return ""
    inner: list[str] = []

    def take(match: re.Match[str]) -> str:
        body = match[1] or match[2]
        if body.strip() == "pwd":
            return "$PWD"
        inner.append(body)
        return TEMP_FOLDER if _MAKES_TEMP.fullmatch(body) else SUBSTITUTED

    text = _uncommented(text)
    text = _strip_heredocs(text) or text
    for _ in range(_MAX_NESTING):
        text, found = _SUBSHELL_CMD.subn(take, text)
        if not found:
            break
    text = text.replace("$(", f"{SUBSTITUTED}(")
    marked = _mark_quoted(text) or text
    for segment in _split_for_danger(marked):
        if what := _in_segment([_filled(word, shell) for word in segment], marked, shell, depth):
            return what
    while shell.at_exit:
        if what := _handed_on([shell.at_exit.pop()], shell, depth):
            return what
    return next((what for body in inner if (what := _in_text(body, _Shell(dict(shell.known), adrift=shell.adrift),
                                                             depth + 1))), "")


def _in_segment(words: list[str], text: str, shell: _Shell, depth: int) -> str:
    """The same for one command, after noting what it sets and where it goes."""
    run = _unwrapped(words)
    program = os.path.basename(run[0]) if run else ""
    if not run or program in _EXPORTS:
        for word in run[1:] or words:
            if ASSIGNMENT.match(word):
                name, _, value = word.partition("=")
                _set(shell, name, None if f"{name}=(" in text else value)
        return ""
    if program == "for":
        values = run[3:] if run[2:3] == ["in"] else [SUBSTITUTED]
        _set(shell, run[1] if len(run) > 1 else "", next(filter(_unread, values), values[-1] if values else ""))
        return ""
    if changed := _CHANGES_VARIABLE.match(run[0]):
        _set(shell, changed[1], None)
        return ""
    if program in _SETS_VARIABLES:
        for word in run[1:]:    # read X, printf -v X, unset X
            _set(shell, word, None)
    if program in ("cd", "pushd"):
        to = next((word for word in run[1:] if not word.startswith("-")), "~")
        if _unread(to):
            shell.adrift = to
        elif to.startswith(("/", "~", TEMP_FOLDER)):
            shell.adrift = ""
        return ""
    before = words[:max(len(words) - len(run), 0)]
    piped = shell.piped or "xargs" in map(os.path.basename, before)
    return _in_run(run, _moved(before, shell), piped, depth)


def _moved(before: list[str], shell: _Shell) -> _Shell:
    """The shell for one command, which the wrappers before it may run in a folder that can't be read."""
    for word, following in zip(before, [*before[1:], ""], strict=False):
        if (option := _RUNS_IN.fullmatch(word)) and _unread(to := option[1] or following):
            return replace(shell, adrift=to)
    return shell


def _handed_on(words: list[str], shell: _Shell, depth: int) -> str:
    """The same for words that another shell reads as its text."""
    text = " ".join(words)
    # In `bash -c "rm '$X'"` this shell fills in $X, though the quotes would keep the inner one from it
    return _in_text(text.translate(_FROM_TEXT), shell, depth + 1) or (
        _in_text(_EXPANSION.sub(SUBSTITUTED, text).translate(_FROM_TEXT), shell, depth + 1) if _EXPANSION.search(text) else "")


def _in_run(run: list[str], shell: _Shell, piped: bool, depth: int) -> str:
    """The same for a program and its arguments."""
    program, *args = run
    program = os.path.basename(program)
    plain = [arg.translate(_FROM_TEXT) for arg in args]
    if program == "eval":
        return _handed_on(args, shell, depth)
    if program == "trap":
        shell.at_exit += [arg for arg in args if not arg.startswith("-")][:1]
        return ""
    if program == "ssh":
        return _in_text(_ssh_parts(plain)[1], _Shell(piped=piped), depth + 1)
    if program in SHELLS:
        at = next((i for i, arg in enumerate(plain) if _has_short_flag(arg, "c")), len(plain))
        there = _Shell(piped=piped, adrift=shell.adrift)
        for i, arg in enumerate(args[at + 2:]):
            _set(there, str(i), arg)    # $0, $1, ...
        return _handed_on(args[at + 1:at + 2], there, depth)
    if program == "find":
        runs = [i for i, arg in enumerate(plain) if re.fullmatch(r"-(?:exec|ok)(?:dir)?", arg)]
        if len(runs) > _MOST_RUN_BY_FIND:
            return _shown(program)
        for i in runs:
            end = next((j for j in range(i + 1, len(plain)) if plain[j] in (";", "+")), len(plain))
            started = _unwrapped(args[i + 1:end])
            before = args[i + 1:max(end - len(started), i + 1)]
            if started and (what := _in_run(started, _moved(before, shell), piped, depth)):
                return what
    targets = args if program == "trash" else _targets(program, plain)
    if program == "git" and targets is None and _git_deletes(plain):
        # Untracked files are deleted from where it runs; branches and the like are in no folder
        targets = ["."] if "clean" in plain else []
    if targets is None:
        return ""
    if program not in {*_DELETERS, *_RUNS_NOTHING, "trash", "find", "rsync"}:
        # Another program that runs a delete it's given: `caffeinate rm -rf x`
        names = [os.path.basename(arg) for arg in plain]
        for known in (_RUNS_DELETES, _DELETERS):    # both, for `docker exec sh rm x`
            at = next((i for i, name in enumerate(names) if name in known), None)
            if at is not None:
                fed = piped or program == "parallel" or "xargs" in names[:at]
                if what := _in_run(args[at:], _moved(args[:at], shell), fed, depth):
                    return what
        return ""
    if piped:
        return "the names from another command's output"
    if (unread := next(filter(_unread, args), None)) is not None:
        return _shown(unread)
    if shell.adrift and (loose := next((t for t in targets if t and not t.startswith(("/", "~", "-", TEMP_FOLDER))), "")):
        return f"{_shown(loose)} in {_shown(shell.adrift)}"
    return ""


def _git_deletes(args: list[str]) -> bool:
    """Whether a git command deletes branches, stashed changes, untracked files or what was pushed."""
    reason = destructive_reason(shlex.join(["git", *args])) or ""
    return reason.startswith("deletes") and (
        "push" not in args or any(arg == "--delete" or arg.startswith(":") for arg in args))


def _set(shell: _Shell, name: str, value: str | None) -> None:
    """Note what a variable is set to. Once that couldn't be read it stays so: which setting counts isn't followed."""
    if value is None or len(value) > _LONGEST_VALUE or _unread(value) or name in shell.known and shell.known[name] is None:
        shell.known[name] = None
    else:
        shell.known[name] = value


def _filled(word: str, shell: _Shell) -> str:
    def text(match: re.Match[str]) -> str:
        value = shell.known.get(match[1] or match[2])
        return match[0] if value is None else value
    return _VARIABLE.sub(text, word)


def _unread(word: str) -> bool:
    return bool(_FILLED_BY_RUNNING.search(word))


def _shown(word: str) -> str:
    word = word.translate(_FROM_TEXT).replace(SUBSTITUTED, "$(...)").replace(TEMP_FOLDER, "$(mktemp -d)")
    return f"`{start_of(word, _MOST_SHOWN)}`"
