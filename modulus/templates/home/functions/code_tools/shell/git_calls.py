# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The git calls in a command, and which of them reach beyond a flow's worktree or change the stash (git_reach.py has the
list by git command).
"""

import itertools
import os
import re
import shlex
from collections.abc import Collection, Iterator
from pathlib import Path
from typing import NamedTuple

from code_tools.approvals.saved_rules import rules_in_force, workspace_or_start
from code_tools.shell.git_reach import reach
from code_tools.shell.parsing import (
    GIT_VALUES,
    LISTED_OUTPUT,
    PWD,
    SHELL_KEYWORDS,
    SHELL_READS_HEREDOC,
    SHELLS,
    SUBSHELL_CMD,
    SUBSTITUTED,
    UNREAD,
    folders_run_in,
    has_short_flag,
    lists_names,
    no_circle,
    split_command,
    split_for_danger,
    strip_heredocs,
    take_substitutions,
    unwrapped,
)
from modulus.core.text import one_line


class _GitCall(NamedTuple):
    """A git command found in the text of a command."""
    # From its subcommand on
    args: list[str]
    # As a rule that names it exactly would say it
    written: str
    # Whether a `cd` may have led out of the worktree before it
    elsewhere: bool
    # Whether its own options, or settings around it, point it at another repository or say what its commands mean
    pointed: bool
    # Whether such settings are apart from it, so what's `written` doesn't show them
    set_apart: bool


# Settings that say which repository git works on, that can hold an alias, or that `git init` copies hooks from
_GIT_PLACES = re.compile(r"(GIT_(?:DIR|WORK_TREE|COMMON_DIR|INDEX_FILE|OBJECT_DIRECTORY|TEMPLATE_DIR|CONFIG\w*))\+?=(.*)",
                         re.DOTALL)
# Those `git -c` can give with the same effect, or that have a command reach further than it reads
_REACHING_SETTINGS = re.compile(r"alias\.|core\.worktree|include(?:if)?\.|rebase\.(?:updaterefs|autostash)|merge\.autostash|"
                                r"init\.templatedir|core\.sharedrepository",
                                re.IGNORECASE)
_RUNS_AFTER = {"-exec", "-execdir", "-ok", "-okdir"}


def _led_to(places: Collection[Path] | None, to: str) -> set[Path] | None:
    """Where a path leads from each of some folders, or None when that can't be told."""
    to = PWD.sub(".", to)
    return None if places is None or UNREAD.search(to) else {place / os.path.expanduser(to) for place in places}


def _all_here(places: Collection[Path] | None) -> bool:
    """Whether these are surely all in the workspace itself (the checkout a worktree came from is another place)."""
    if places is None:
        return False
    try:
        root = workspace_or_start().resolve()
        return all(path == root or root in path.parents for path in (no_circle(p).resolve() for p in places))
    except (OSError, RuntimeError, ValueError):
        return False


def _git_calls(command: str, depth: int = 0, start: Collection[Path] | None = (), pointed: bool = False) -> Iterator[_GitCall]:
    """
    Every git command in the text of a command, also in a loop, a substitution, a shell it starts, `eval` and `find
    -exec`. `start` and `pointed` are for one inside another: the folders it may start in, and whether settings around it
    point git elsewhere.
    """
    if depth > 4:
        if "git" in command:
            yield _GitCall([command], command, True, True, True)
        return
    text = command if SHELL_READS_HEREDOC.search(command) else strip_heredocs(command) or command
    text = text.replace("\\\n", "")
    # In single quotes, $(...) and backticks are only text
    if found := take_substitutions(text):
        text, inner = found[:2]
        marks = iter([LISTED_OUTPUT if lists_names(part) else SUBSTITUTED for part in inner])
        text = re.sub(SUBSTITUTED, lambda mark: next(marks, SUBSTITUTED), text)
    else:
        inner = [m.group(1) or m.group(2) for m in SUBSHELL_CMD.finditer(text)]
    parts = split_for_danger(text)
    folders = folders_run_in(text, parts, start)
    # With what variables hold filled in too: `for c in push; do git $c; done`
    filled = split_command(command)
    parts += [part for part in (filled[0] if filled else []) if part not in parts]

    def points(words: list[str]) -> bool:
        return any(m and m[2] != os.devnull and m[1] != "GIT_CONFIG_NOSYSTEM"
                   and (m[1].startswith(("GIT_CONFIG", "GIT_TEMPLATE")) or not _all_here(_led_to(folders, m[2])))
                   for m in map(_GIT_PLACES.fullmatch, words))
    set_in = [points(words) for words in parts]
    for i, part in enumerate(parts):
        words = unwrapped(part)
        program, args = (os.path.basename(words[0]), words[1:]) if words else ("", [])
        if program == "eval":
            inner.append(" ".join(args))
        elif program in SHELLS:
            at = next((i for i, arg in enumerate(args) if has_short_flag(arg, "c")), len(args))
            inner += args[at + 1:at + 2]
        elif program == "find":
            inner += [shlex.join(args[at + 1:]) for at, arg in enumerate(args) if arg in _RUNS_AFTER]
        elif program == "git":
            bare = list(itertools.dropwhile(SHELL_KEYWORDS.__contains__, part))
            written = " ".join(["git", *args] if len(bare) == len(words) else bare)
            before = part[:max(0, len(part) - len(words))]
            if any(os.path.basename(word) == "xargs" for word in before):
                args = [*args, "$1"]    # what it reads can be an option
            places = None if any(word.startswith(("-C", "--chdir")) for word in before) else folders
            elsewhere = not _all_here(places)
            points_out = False
            while args and args[0].startswith("-"):
                option, given, value = args[0].partition("=")
                takes_next = option in GIT_VALUES and not given
                value, args = ("".join(args[1:2]), args[2:]) if takes_next else (value, args[1:])
                if option in ("-C", "--git-dir", "--work-tree"):
                    led = _led_to(places, value)
                    points_out = points_out or not _all_here(led)
                    places = led if option == "-C" else places
                elif option in ("-c", "--config-env"):
                    points_out = points_out or bool(_REACHING_SETTINGS.match(value) or UNREAD.match(value)
                                                    or re.match(r"\{[^}]*,", value))
            if args[:2] == ["bisect", "run"]:
                inner.append(shlex.join(args[2:]))
            apart = pointed or any(set_in[:i] + set_in[i + 1:])
            yield _GitCall(args, written, elsewhere, points_out or apart or set_in[i], apart)
    for part in inner:
        yield from _git_calls(part, depth + 1, folders, pointed or any(set_in))


def in_flow_worktree() -> bool:
    from modulus.core.resources.agent import ORIGIN_BRANCH, ORIGIN_WORKSPACE
    return bool(ORIGIN_WORKSPACE.get() and ORIGIN_BRANCH.get())


# /connect and /permissions allow as a chat's command, and not the end of a path or an address
CONNECT = re.compile(r"(?<![\w./~-])/(?:connect\b|permissions\s+allow\s+\d)", re.IGNORECASE)
CONNECTS = ("`/connect` in a Modulus chat adds a server that runs as the person and can be given their keys, so only they "
            "decide to type it, as they do `/permissions allow`, which saves a rule")
# Programs that can type into a terminal, or start a chat with a message
_TYPES = {"rex", "tmux", "screen", "zellij", "wezterm", "kitty", "osascript", "expect", "modulus"}


def types_connect(command: str, depth: int = 0) -> bool:
    """Whether a command has a /connect line and a program that could type it. A script it runs isn't looked into."""
    if not CONNECT.search(command):
        return False
    for part in split_for_danger(command):
        words = unwrapped(part)
        program = os.path.basename(words[0]) if words else ""
        inner = " ".join(itertools.dropwhile(lambda word: word.startswith("-"), words[1:]))
        if program in _TYPES or (program.startswith("python") and _TYPES & set(re.findall(r"\w+", inner))):
            return True
        if (program in SHELLS or program == "eval") and depth < 4 and types_connect(inner, depth + 1):
            return True
    return False


def reaches_beyond(command: str) -> str | None:
    """
    What a command does that reaches beyond where it runs, or None: it's asked about each time, whatever is allowed. It
    types a /connect line, or in a flow's worktree changes more with git than that worktree. For git, a saved rule that
    names the command exactly, with no *, still counts. What a script or another program does isn't seen here.
    """
    if types_connect(command):
        return CONNECTS
    if not in_flow_worktree():
        return None
    for call in _git_calls(command):
        how = reach(call.args, workspace_or_start())
        shown = one_line(call.written, 80)
        if call.pointed:
            why = f"`{shown}` is pointed at another folder or repository, or given settings that can make it do anything"
        elif how == "beyond":
            why = (f"`{shown}` can change more than this worktree: branches, tags, settings or data that the whole repository "
                   f"shares, or another repository")
        elif call.elsewhere and how != "reads":
            why = f"`{shown}` may work outside this worktree, after a cd"
        else:
            continue
        if call.elsewhere or call.set_apart or not _named_exactly(call.written):
            return why
    return None


def _named_exactly(written: str) -> bool:
    """Whether a saved rule is this very command, and not one it's an example of."""
    return not UNREAD.search(written) and any(
        " ".join(rule.split()) == written and not re.search(r"[*?]", rule) for rule in rules_in_force()[0])


def changes_stash(command: str) -> bool:
    """Whether a command changes this repository's stash, also in a loop, a substitution or a shell it starts."""
    # Alone or with only options it's `push`
    return any(call.args[:1] == ["stash"] and call.args[1:2] not in (["list"], ["show"], ["create"], ["-h"], ["--help"])
               for call in _git_calls(command))
