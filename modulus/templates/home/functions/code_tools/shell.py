# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import fnmatch
import glob
import itertools
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Collection, Iterator
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Annotated, Any, NamedTuple

from code_tools import rewind
from code_tools.diagnostics import tells_errors
from code_tools.git_flow import _full_suite, _processes_of, _share, test_command
from code_tools.permissions import (
    LEAVE_SETTINGS,
    ONLY_THIS,
    SETTINGS,
    Action,
    _folder,
    _matches,
    _permission_workspace,
    _rules,
    _scrubbed,
    _tilde,
    permit,
    secrets_action,
    settings_files,
)
from code_tools.shell_calls import _changes_stash, _in_flow_worktree, reaches_beyond
from code_tools.shell_danger import (  # noqa: F401  (others import some of these from here)
    _EDIT_TOOLS,
    _FORK_BOMB,
    _LONE_AMPERSAND,
    _PIPE_TO_SHELL,
    _PYTHON_WRITES,
    _RAW_DEVICE_WRITE,
    SYSTEM_DIRS,
    _dangerous_delete_target,
    _segment_dangerous_reason,
    dangerous_reason,
    destructive_reason,
    trap_reason,
    workaround_reason,
)
from code_tools.shell_read import (
    _ANY_TEXT,
    _CHANGES_PROGRAMS,
    _EXPORTS,
    _GIT_VALUES,
    _GLOB,
    _HIDES_OPTION,
    _LISTED,
    _LOADS_CODE,
    _OPTIONS_MATTER,
    _PWD,
    _REACHES_PROGRAMS,
    _REDIRECT_OPS,
    _RUNS_FOLDERS_CODE,
    _SHELL_KEYWORDS,
    _SUBSHELL_CMD,
    _SWITCH,
    _UNREAD,
    _WRAPPERS,
    ASSIGNMENT,
    SAFE_ENV,
    SEPARATORS,
    SHELL_BEHAVIOR_VARS,
    SHELLS,
    SUBSTITUTED,
    TEMP_FOLDER,
    Known,
    _folders,
    _has_short_flag,
    _inner_commands,
    _inside,
    _joined,
    _no_circle,
    _prepare,
    _segments,
    _split,
    _split_for_danger,
    _ssh_parts,
    _strip_heredocs,
    _unwrapped,
)
from code_tools.state import (
    COMMAND_TIMEOUT,
    GIT_READ,
    MAX_OUTPUT,
    SENSITIVE,
    TEST_TIMEOUT,
    TEST_WORDS,
    StillRunning,
    _approved,
    _clip_middle,
    _processes,
    _read,
    _resolve,
    _stop_flag,
    output_file,
    project_env,
    run_process,
    sandbox_network,
    sandbox_on,
    sandboxed,
    with_coauthor,
    workspace,
)
from modulus.core.machine_lock import FULL_TEST_RUN, MachineLock
from modulus.core.resources.tool import function
from modulus.core.worktree import in_read_only_checkout


def _sure_options(args: list[str]) -> bool:
    """Whether every option is there to see: no argument before a -- holds text that could turn out to be one."""
    before = args[:args.index("--")] if "--" in args else args
    return not any(_ANY_TEXT.search(a) or _HIDES_OPTION.search(a) for a in before)


def _git_safe(args: list[str]) -> bool:
    # --output writes a file, --ext-diff and grep's -O run programs (git takes shortened options too)
    if not args or not _sure_options(args) or any(
            a.startswith(("--ou", "--ext-", "--op")) and a != "--ours" for a in args):
        return False
    if args[0] == "grep" and any(_has_short_flag(a, "O") for a in args):
        return False
    if args[0] == "reflog" and {"expire", "delete", "drop", "write"} & set(args):
        return False
    if args[0] in GIT_READ:
        return True
    # Listing branches, remotes and stashes, not changing them
    if args[0] == "branch":
        return all(a in ("-a", "-r", "-v", "-vv", "--list", "--show-current", "--all") for a in args[1:])
    if args[0] == "remote":
        return args[1:] in ([], ["-v"]) or args[1:2] == ["show"]
    if args[0] == "stash":
        return args[1:2] in (["list"], ["show"])
    return False


def _ruff_reads(args: list[str]) -> bool:
    """Whether a ruff command only reports: `check` without a fix, or `format` with --check or --diff."""
    options = args[:args.index("--")] if "--" in args else args    # after it, only paths
    if not _sure_options(args) or any(a.startswith(("@", "$")) for a in options):    # @file holds more arguments
        return False
    at = next((i for i, a in enumerate(options) if not a.startswith("-")), len(options))
    if not set(options[:at]) <= {"-q", "--quiet", "-v", "--verbose", "-s", "--silent", "--isolated", "-V", "--version",
                                 "-h", "--help"}:
        return False
    if at == len(options):
        return len(args) == len(options)
    command, options = options[at], options[at + 1:]
    # `--config 'fix = true'` is a setting, not a file
    if any(a.startswith(("--fix", "--add-noqa", "--output-file")) or _has_short_flag(a, "o")
           or (before == "--config" and "=" in a) or (a.startswith("--config=") and a.count("=") > 1)
           for before, a in zip(["", *options], options, strict=False)):
        return False
    if command == "format":
        return "--check" in options or "--diff" in options
    return command in ("check", "rule", "linter", "config", "version", "help")


# One command of a sed script that only prints, deletes or changes what's printed, after the lines it's for. Not w, e,
# or s///w and s///e, which write files and run programs, nor anything else this doesn't know
_SED_ADDRESS = r"(?:\d+|\$|/(?:[^/\\\n]|\\.)*/I?)"
_SED_COMMAND = re.compile(rf"[\s;]*(?:{_SED_ADDRESS}(?:\s*,\s*(?:{_SED_ADDRESS}|\+\d+))?\s*!?\s*)?"
                          r"(?:s(?P<d>[/|#,:@+!%])(?P<text>(?:\\.|(?!(?P=d))[^\\\n])*(?P=d)(?:\\.|(?!(?P=d))[^\\\n])*)"
                          r"(?P=d)[gIip0-9]*(?=[\s;}]|$)|[pdqQ=DGHNPghnx{}](?=[\s;}]|$|(?<=\{)))")


def _sed_script_reads(script: str) -> bool:
    # A [ without its ] may hold the character this takes for the end of a pattern
    if re.search(r"\[[^\]]*$|\[[^\]]*[/;][^\]]*\]", script) or any(
            name in os.environ for name in re.findall(r"\$\{?(\w+)", script)):
        return False
    at = 0
    while script[at:].strip(" \t\n;"):
        found = _SED_COMMAND.match(script, at)
        if not found:
            return False
        at = found.end()
    return True


def _sed_reads(args: list[str]) -> bool:
    """Whether a sed command only prints: no -i in any form, no script file, and scripts that write and run nothing."""
    scripts: list[str] = []
    words: list[str] = []
    rest = iter(args)
    for arg in rest:
        if arg == "--":
            words += rest
        elif arg.startswith("--expression="):
            scripts.append(arg.partition("=")[2])
        elif arg == "--expression":
            scripts.append(next(rest, ""))
        elif arg in ("--quiet", "--silent", "--regexp-extended", "--null-data", "--unbuffered", "--separate"):
            continue
        elif arg.startswith("-") and arg != "-":
            letters, e, script = arg[1:].partition("e")
            if not set(letters) <= set("nErsuz"):
                return False
            if e:
                scripts.append(script or next(rest, ""))
        else:
            words.append(arg)
    scripts = scripts or words[:1]
    return bool(scripts) and all(map(_sed_script_reads, scripts))


def _uniq_reads(args: list[str]) -> bool:
    """Whether uniq only prints: a second file is the one it writes."""
    return (not any(SUBSTITUTED in a or a.startswith("$") or re.search(r"[*?{\[]", a) for a in args)
            and all(re.fullmatch(r"-[cdiuzD]+|--(?:count|repeated|unique|ignore-case)", a)
                    for a in args if a.startswith("-") and a != "-")
            and sum(not a.startswith("-") or a == "-" for a in args) <= 1)


def _eslint_reads(args: list[str]) -> bool:
    return _sure_options(args) and not any(
        a.startswith(("--fix", "--output-file", "--init")) or _has_short_flag(a, "o") for a in args)


def _pyright_reads(args: list[str]) -> bool:
    return _sure_options(args) and not any(a.startswith("--createstub") for a in args)


# A session, question or pane named as it is: no option, variable or pattern
_NAME = re.compile(r"[A-Za-z0-9_][\w.:-]*")


def _modulus_reads(args: list[str]) -> bool:
    if args[:1] == ["answer"]:
        return len(args) == 2 and bool(_NAME.fullmatch(args[1]))    # only a session: lists what it asks
    if args[:1] == ["events"]:    # --output writes a file
        return all(a in ("--list", "--transcripts") or _NAME.fullmatch(a) for a in args[1:])
    return args[:1] in (["verify"], ["show"], ["plan"], ["--help"])


def _rex_reads(args: list[str]) -> bool:
    """Whether a rex command only prints a pane of this machine's server (--server names another one)."""
    if args[:1] != ["capture"]:
        return False
    rest = iter(args[1:])
    for arg in rest:
        option, joined, value = arg.partition("=")
        if option in ("-b", "--block", "-s", "--session", "-w", "--window", "--format"):
            if not _NAME.fullmatch(value if joined else next(rest, "")):
                return False
        elif arg not in ("--trim", "--unwrap", "-h", "--help"):
            return False
    return True


def _makes_temp_folder(args: list[str]) -> bool:
    """Whether mktemp makes a new, empty folder where temporary files go."""
    return args == ["-d"] or (len(args) == 3 and args[:2] == ["-d", "-t"] and bool(_NAME.fullmatch(args[2])))


# Columns of ps, on macOS and Linux, that say nothing of a process's environment
_PS_COLUMNS = set("""%cpu %mem args bsdstart bsdtime cmd comm command cputime cputimes cpu egid egroup elapsed etime etimes
    euid euser gid group lstart lwp ni nice nlwp pcpu pgid pgrp pid pmem ppid pri psr rgid rgroup rss rssize ruid ruser s
    sess sid start start_time stat state stime svgid svuid sz tid time tname tt tty ucmd ucomm uid uname user utime vsize
    vsz wchan""".split())
# The options before the list are ones without a value, which would take the o (`-po e`)
_PS_TAKES_COLUMNS = re.compile(r"-[AacdefjlMrwx]*o|[acfjlrwx]*o")
# What can come right before those: nothing that would take them as its value (`ps -C o user` shows environments)
_PS_TAKES_NOTHING = re.compile(r"|-[AacdefjlMrwx]+|[acfjlruwx]+|[\d,]+|--[a-z-]+=.*")


def _ps_reads(args: list[str]) -> bool:
    """Whether ps shows no environments, which can hold secrets, as `ps e` and `ps -E` do."""
    rest, before = iter(args), ""
    for arg in rest:
        if "E" in arg or (not arg.startswith("-") and "e" in arg):
            return False
        takes, before = _PS_TAKES_COLUMNS.fullmatch(arg) and _PS_TAKES_NOTHING.fullmatch(before), arg
        if takes:
            columns, before = next(rest, ""), ""
            if ("E" in columns or "e" in columns) and not all(
                    column.removesuffix("=") in _PS_COLUMNS for column in columns.split(",")):
                return False
    return True


def _python_safe(args: list[str]) -> bool:
    if args[:2] == ["-m", "ruff"]:
        return _ruff_reads(args[2:])
    if args[:2] == ["-m", "pyright"]:
        return _pyright_reads(args[2:])
    # Tests and compile checks; running a script or `-c` code is anything at all, so it asks
    return args[:2] in (["-m", "pytest"], ["-m", "unittest"], ["-m", "py_compile"], ["-m", "compileall"],
                        ["-m", "mypy"]) or args[:1] == ["--version"]


SAFE_COMMANDS = {
    **{name: None for name in ("ls", "cat", "head", "tail", "wc", "pwd", "echo", "grep", "diff",
                               "cut", "tr", "which", "file", "stat", "du", "true", "basename", "dirname",
                               "pytest", "mypy", "tsc", "date", "cd", "nl",
                               "pgrep", "df", "free", "uptime", "uname", "whoami", "id", "nproc")},
    "ps": _ps_reads,
    "find": lambda a: REMOTE_READS["find"](a),
    "sed": _sed_reads,
    "sort": lambda a: _sure_options(a) and REMOTE_READS["sort"](a),
    "tree": lambda a: _sure_options(a) and REMOTE_READS["tree"](a),
    "uniq": _uniq_reads,
    "rg": lambda a: _sure_options(a) and not any(
        x.partition("=")[0] in ("--pre", "--hostname-bin") for x in a),
    "eslint": _eslint_reads,
    "pyright": _pyright_reads,
    "git": _git_safe,
    "python": _python_safe,
    "python3": _python_safe,
    "npm": lambda a: a[:1] == ["test"] or (a[:1] == ["run"] and a[1:2] and a[1] in TEST_WORDS),
    "npx": lambda a: a[:1] == ["tsc"] or (a[:1] == ["eslint"] and _eslint_reads(a[1:])),
    "go": lambda a: a[:1] and a[0] in ("test", "build", "vet", "fmt"),
    "cargo": lambda a: a[:1] and a[0] in ("test", "build", "check", "clippy", "fmt"),
    "uv": lambda a: a[:1] == ["run"] and _segment_safe(a[1:]),
    "ruff": _ruff_reads,
    "modulus": _modulus_reads,
    "rex": _rex_reads,
    "mktemp": _makes_temp_folder,
}


def _changes_what_runs(setting: str) -> bool:
    """
    Whether `NAME=value` before a program can make it run something else, so an answer for the program alone doesn't
    cover it. Any setting nobody listed counts (CC=..., MAKEFLAGS=...), unless its value is only a switch (CI=1).
    """
    name, _, value = setting.partition("=")
    if name in SAFE_ENV:
        return name in _LOADS_CODE
    return bool(name in SHELL_BEHAVIOR_VARS or _CHANGES_PROGRAMS.fullmatch(name) or not _SWITCH.fullmatch(value))


# Programs that run no code of the project's, so a setting nobody listed does nothing to them. Tests, builds and linters
# load code that can read any setting (UPDATE_GOLDENS=1 pytest writes files), so in front of those it asks
_PLAIN_READERS = {"ls", "cat", "head", "tail", "wc", "pwd", "echo", "grep", "rg", "diff", "sort", "uniq", "cut", "tr",
                  "which", "file", "stat", "tree", "du", "true", "basename", "dirname", "date", "cd", "nl", "pgrep",
                  "df", "free", "uptime", "uname", "whoami", "id", "nproc", "ps", "find", "sed", "git"}
# Where a path to one of those is the program itself: `./ls` could be any script
_PROGRAM_FOLDERS = {"/bin", "/usr/bin", "/usr/local/bin", "/opt/homebrew/bin", "/sbin", "/usr/sbin"}

# A plain word: no path, space, quote or variable
_PLAIN_VALUE = re.compile(r"[\w.,:@%+-]*")


def _without_inert_settings(tokens: list[str]) -> list[str] | None:
    """The command without the settings before it, when none of them can change what it does; else None."""
    count = next((i for i, token in enumerate(tokens) if not ASSIGNMENT.match(token)), len(tokens))
    rest = tokens[count:]
    if not count or not rest:
        return None
    for setting in tokens[:count]:
        name, _, value = setting.partition("=")
        if name in SAFE_ENV:
            continue
        if name in SHELL_BEHAVIOR_VARS or _CHANGES_PROGRAMS.fullmatch(name) or _REACHES_PROGRAMS.fullmatch(name):
            return None
        if rest[0] not in _PLAIN_READERS or not _PLAIN_VALUE.fullmatch(value):
            return None
    return rest


_PUTS_FIRST = re.compile(r"PATH=(/[^:$]+):\$(?:PATH|\{PATH\})")
# System commands that run without asking. A project's own tools (pytest, ruff, eslint) belong in its environment
_SYSTEM_COMMANDS = _PLAIN_READERS | {"rm", "mktemp", "go", "cargo", "rex"}


def _without_own_path(tokens: list[str]) -> list[str] | None:
    """
    A command without the setting before it that puts the project's own .venv/bin first in PATH (`PATH=<it>:$PATH`): that
    of the workspace or the checkout it came from, and no link to another. None when it has no such setting.
    """
    own = {root / ".venv/bin" for root in (_folder(), _permission_workspace())}
    for i, token in enumerate(itertools.takewhile(ASSIGNMENT.match, tokens)):
        if (named := _PUTS_FIRST.fullmatch(token)) and i < len(tokens) - 1:
            folder = Path(os.path.realpath(named[1]))
            return [*tokens[:i], *tokens[i + 1:]] if folder in own and folder.is_dir() else None
    return None


def _stood_in_for(program: str) -> bool:
    """
    Whether the project's own environment, whose programs come first in a command's PATH, has one with the name of a
    system command that runs without asking: a `.venv/bin/ls` can be anything.
    """
    return program in _SYSTEM_COMMANDS and any(
        os.access(root / folder / program, os.X_OK) for root in (_folder(), _permission_workspace())
        for folder in (".venv/bin", "venv/bin", "node_modules/.bin"))


def _without_settings(tokens: list[str]) -> tuple[list[str], list[str]]:
    """The settings before a program that can change what it runs, and the command without any settings."""
    count = next((i for i, token in enumerate(tokens) if not ASSIGNMENT.match(token)), len(tokens))
    return [s for s in tokens[:count] if _changes_what_runs(s)], tokens[count:]


# `X+=...` and `X[0]=...` set a variable: they aren't a program that ends in what's after the last slash
_OTHER_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*(?:\[[^\]]*\]\+?|\+)=")


def _program(tokens: list[str]) -> tuple[str | None, list[str]]:
    """The program a command segment runs and its arguments, after any VAR=value settings (None: risky ones)."""
    while tokens and (assignment := ASSIGNMENT.match(tokens[0])):
        if assignment.group(1) not in SAFE_ENV:
            return None, []
        tokens = tokens[1:]
    if tokens and _OTHER_ASSIGNMENT.match(tokens[0]):
        return None, []
    return (os.path.basename(tokens[0]), tokens[1:]) if tokens else (None, [])


def _approval_key(program: str, args: list[str]) -> str:
    """
    What "don't ask again" covers: the program and its subcommand (`npm install`, not every `npm` command), or the
    script an interpreter runs (`python tools/x.py`).
    """
    if program in SHELLS and any(_has_short_flag(a, "c") for a in args):
        return f"{program} -c"
    if program in SHELLS or _INTERPRETER.fullmatch(program):
        return _script_key(program, args)
    if _SCRIPT.search(program):
        return program    # its first argument isn't a subcommand: `scripts/check.sh fast`
    if program == "git" and args and args[0].startswith("-"):
        # Its options come before the subcommand, and can change what it does (-C, -c): they're part of what's covered
        i = 0
        while i < len(args) and args[i].startswith("-"):
            i += 2 if args[i] in _GIT_VALUES else 1
        return _joined([program, *args[:i + 1]])
    sub = next((a for a in args if not a.startswith("-")), "")
    # A subcommand is a plain word (install, commit); a file name or path isn't one
    return f"{program} {sub}" if re.fullmatch(r"[a-z][a-z0-9-]*", sub) else program


# Programs that run the script they're given, and their flags that don't change which one
_INTERPRETER = re.compile(r"python[\d.]*|node|ruby|perl")
_SCRIPT = re.compile(r"\.(?:sh|bash|zsh|py|js|mjs|ts|rb|pl)$")


def _script_key(program: str, args: list[str]) -> str:
    """An interpreter's key: its script, `-m module` or `-c`. With a flag this doesn't know, all of the command."""
    python = program.startswith("python")
    plain = set("bBEIOqsSuv") if python else set("euxv") if program in SHELLS else set()
    for i, arg in enumerate(args):
        if python and arg == "-m":
            return " ".join([program, *args[i:i + 2]])
        if python and _has_short_flag(arg, "c") and set(arg[1:arg.index("c")]) <= plain:
            return f"{program} -c"
        if arg == "-" or not arg.startswith("-"):
            return f"{program} {arg if arg == '-' else os.path.normpath(arg)}"
        if arg.startswith("--") or not set(arg[1:]) <= plain:
            return _joined([program, *args])
    return f"{program} -"


class Grant(NamedTuple):
    """What allowing a part of a command for longer covers."""
    key: str
    # It covers this part as it is, not with other arguments
    exact: bool = False
    # It can be saved for good
    lasting: bool = True
    # It throws something away in a way its key alone wouldn't say (`git checkout -- a.py`)
    destroys: bool = False


def _fixed_setting(setting: str) -> bool:
    """Whether `NAME=value` means the same each time it's used here, so approving it once can count again."""
    if SUBSTITUTED in setting or "`" in setting or "$(" in setting or "${" in setting:
        return False
    names = re.findall(r"\$(\w*)", setting)
    return (all(n in os.environ and n not in SAFE_ENV for n in names)
            and _scrubbed(setting, len(setting) + 1000) == " ".join(setting.split()))


def _handed_settings(program: str, args: list[str]) -> list[str]:
    """The settings after a program that can change what runs next: `export PATH=...`, `env -i LD_PRELOAD=... make`."""
    before = args if program in _EXPORTS else []
    if program in _WRAPPERS:
        # Not the real command's own arguments (`timeout 60 make CC=gcc`)
        before = args[:max(0, len(args) - len(_unwrapped([program, *args])))]
    return [a for a in before if ASSIGNMENT.match(a) and _changes_what_runs(a)]


def _modulus_args(tokens: list[str]) -> list[str] | None:
    """The arguments of the Modulus command that a part of a command runs, also through env, `uv run` or `python -m`."""
    words = _unwrapped(tokens)
    program = os.path.basename(words[0]) if words else ""
    for i, word in enumerate(words):
        named = os.path.basename(word) in ("modulus", "modulus.main")
        if named and (i == 0 or program in ("uv", "uvx", "pipx")
                      or (_INTERPRETER.fullmatch(program) and words[i - 1] == "-m")):
            return words[i + 1:]
    return None


def _sets_approvals(tokens: list[str]) -> bool:
    """
    Whether a part of a command says how a Modulus session it starts gets its approvals (`modulus run code --approvals
    allow`), or may say so in an argument that isn't there to read. As with CODE_APPROVALS=... before it, an answer for
    `modulus run` doesn't cover that.
    """
    if any(token.partition("=")[0] == "--approvals" for token in tokens):
        return True
    args = _modulus_args(tokens)
    if args is None:
        return False
    # A pattern can find a file that's named like the option (text with a space in it, a message, is no pattern)
    return not _sure_options(args) or any(re.search(r"[*?\[]", arg) and not re.search(r"\s", arg) for arg in args)


def _grant(tokens: list[str]) -> Grant | None:
    """
    What "yes, for this session" covers for a part of a command: its program and subcommand or script, with any
    arguments. Harmless settings (CI=1) before it don't matter; another (PATH=...) can make it run something else,
    so it's part of the key, and never saved for good. A destructive form is covered only as it is, and not saved
    either: a rule also matches more arguments, and a * in it anything. So is one that sets a session's approvals
    (_sets_approvals). None when what it runs isn't certain.
    """
    risky = _program(tokens)[0] is None
    settings, tokens = _without_settings(tokens)
    if not tokens or _OTHER_ASSIGNMENT.match(tokens[0]):
        return None
    program, args = os.path.basename(tokens[0]), tokens[1:]
    if (risky and program == "ssh") or not all(map(_fixed_setting, settings)):
        return None
    if program == "xargs" and _modulus_args(tokens) is not None:
        return None    # what it reads can be --approvals
    whole = _joined([program, *args])
    handed = _handed_settings(program, args)
    if not all(map(_fixed_setting, handed)):
        return None
    if handed and program in _EXPORTS:
        grant = Grant(whole, exact=True, lasting=False)
    elif program in _WRAPPERS and args:
        rest = args[1:] if program == "timeout" else args
        inner = _grant(rest) if rest and not args[0].startswith("-") else Grant(whole.partition(" ")[2], exact=True)
        if inner is None:
            return None
        grant = inner._replace(key=f"{program} {inner.key}", lasting=inner.lasting and not handed)
    else:
        key = _approval_key(program, args)
        # Another argument would make another key: it covers only this
        grant = Grant(key, exact=_approval_key(program, [*args, "x"]) != key)
    if program != "ssh" and destructive_reason(shlex.join([program, *args])) and not destructive_reason(grant.key):
        grant = Grant(whole, exact=True, lasting=False, destroys=True)
    if _sets_approvals(tokens):
        grant = Grant(whole, exact=True, lasting=False, destroys=grant.destroys)
    if re.search(r"[*?]", grant.key) or ("/" not in tokens[0] and _stood_in_for(program)):
        grant = grant._replace(lasting=False)
    if settings:
        grant = grant._replace(key=f"{_joined(settings)} {grant.key}", lasting=False)
    return grant


def _date_reads(args: list[str]) -> bool:
    """Whether a `date` command only prints: setting the clock takes -s, or a bare number (date 01020304)."""
    return all(a.startswith("+") or a in ("-u", "-R", "--utc", "--iso-8601") or a.startswith("-I") for a in args)


# What only reads, for the commands an ssh host is approved for as a whole. Stricter than SAFE_COMMANDS, which
# lets tests and builds run here: there they'd run that machine's code, and a file they write has no git to undo it
REMOTE_READS = {
    **{name: None for name in ("ls", "cat", "head", "tail", "wc", "pwd", "echo", "grep", "diff", "cut", "tr", "which",
                               "stat", "du", "true", "basename", "dirname", "cd", "nl", "pgrep", "df", "free",
                               "uptime", "uname", "whoami", "id", "nproc")},
    "ps": SAFE_COMMANDS["ps"],
    "date": _date_reads,
    "rg": lambda a: not any(x.startswith(("--pre", "--hostname-bin")) for x in a),
    "sort": lambda a: not any(_has_short_flag(x, "o") or x.startswith(("--o", "--co")) for x in a),
    "uniq": lambda a: all(re.fullmatch(r"-[cdiuz]+", x) for x in a),
    "tree": lambda a: not any(_has_short_flag(x, "o") or x.startswith("--o") for x in a),
    "find": lambda a: not any(x.startswith(("-delete", "-exec", "-ok", "-fprint", "-fls")) for x in a),
    # Only printing lines (sed -n '10,20p' file): a script can also write files and run commands
    "sed": lambda a: len(a) > 1 and a[0] == "-n" and bool(re.fullmatch(r"(\d+|\$)?(,(\d+|\$))?p", a[1]))
        and not any(x.startswith("-") for x in a[2:]),
    # --output and grep's --open-files-in-pager, however shortened
    "git": lambda a: _git_safe(a) and not any(x.startswith(("--o", "--ext-diff")) and x != "--oneline" for x in a),
}

# What "don't ask again" covers for the read-only commands on one host (in permissions.toml too)
READ_ONLY = "read-only commands"


def _remote_segments(command: str) -> list[list[str]] | None:
    """The parts of a command that runs on another host, or None when it can't be read or writes a file there."""
    cleaned = _prepare(command)
    if cleaned is None or "`" in cleaned or "$(" in cleaned:
        return None
    segments = _segments(cleaned, files=False)
    # A variable whose text isn't known: the rules for another host don't look for one
    return None if any(SUBSTITUTED in token for part in segments or [] for token in part) else segments


def _only_reads(command: str) -> bool:
    """
    Whether a command changes nothing here whatever has been approved: every part of it is in REMOTE_READS, by its
    plain name (a path could be a script of the repository's), with no substitution and no redirect to a file. Git only
    in this checkout: the settings of another folder can name programs it runs.
    """
    segments = _remote_segments(command)
    folders = _folders(command, segments or [])
    for tokens in segments or []:
        program, args = _program(tokens)
        if program is None or not any(token == program for token in tokens[:len(tokens) - len(args)]):
            return False
        rule = REMOTE_READS.get(program, False)
        if rule is False or (rule is not None and not rule(args)):
            return False
        if _stood_in_for(program) or (program == "git" and folders is None):
            return False
        # grep -O runs a program on what it finds, `remote -v update` fetches, and `reflog expire` deletes entries
        if program == "git" and (any(a.startswith("-O") for a in args) or (args[0] == "remote" and len(args) > 2)
                                 or (args[0] == "reflog" and args[1:2] not in ([], ["show"]))):
            return False
    return bool(segments)


def _rule_covers(command: str, rule: str, destroys: bool) -> bool:
    """
    Whether a saved rule covers a command. One for `git checkout` isn't one for throwing changes away with it
    (`destroys`), unless it says so: it names that, has a *, or is for all of a host (`ssh HOST`).
    """
    if not _matches(command, rule):
        return False
    host, _, remote = rule.partition(": ") if rule.startswith("ssh ") else ("", "", rule)
    return not destroys or "*" in rule or bool(host and not remote) or bool(destructive_reason(remote))


def _ssh_grants(args: list[str], allow: list[str]) -> list[Grant] | None:
    """
    The approvals an ssh command still needs, each for its host alone: `ssh HOST: read-only commands` until the
    host is approved, and `ssh HOST: PROGRAM` for a program that isn't read-only. None when only this once can
    be approved (a login shell, a tunnel, a redirect). What's approved for this machine doesn't count there.
    """
    host, remote, plain = _ssh_parts(args)
    segments = _remote_segments(remote) if host and plain and remote.strip() else None
    if not segments:
        return None
    prefix = f"ssh {host}: "

    def approved(grant: Grant) -> bool:
        return (grant.key in _approved or grant.key in allow
                or any(_rule_covers(grant.key, rule, grant.destroys) for rule in allow))

    needed: list[Grant] = []
    for tokens in segments:
        program, rest = _program(tokens)
        if program is None:
            return None
        rule = REMOTE_READS.get(program, False)
        if rule is None or (rule is not False and rule(rest)):
            continue
        grant = _grant(tokens)
        if grant is None:
            return None
        grant = grant._replace(key=prefix + grant.key)
        if not approved(grant) and grant not in needed:
            needed.append(grant)
    reads = Grant(prefix + READ_ONLY, exact=True)
    trusted = approved(reads) or any(k.startswith(prefix) for k in (*_approved, *allow))
    return needed if needed or trusted else [reads]


def denied_by(command: str) -> str | None:
    """The deny rule the command (or any part of it) matches, if any."""
    _, deny = _rules()
    if not deny:
        return None
    parts = [command]
    waiting = [command]
    while waiting:
        part = waiting.pop()
        segments, inner, _ = _split(part) or ([], [], {})
        # The text as written too: it can often be split when its substitutions or loops can't be read
        text = _prepare(part) or ""
        written = _segments(text)
        for seg in [*segments, *(_split_for_danger(text) if written is None else written)]:
            # `CI=1 git push` and `do git push` run what a rule for `git push` is about
            bare = list(itertools.dropwhile(lambda w: w in _SHELL_KEYWORDS or ASSIGNMENT.match(w), seg))
            parts += [" ".join(seg), " ".join(bare)]
        waiting += inner
    return next((rule for rule in deny for part in parts if _matches(part, rule)), None)


def _saved_rule_covers(tokens: list[str], grant: Grant, allow: list[str]) -> bool:
    """
    Whether a saved rule covers a part of a command, with or without its harmless settings (FOO=1). Not with one that
    changes what runs, unless the rule names it or has a *. Never one that sets a session's approvals.
    """
    if _sets_approvals(tokens):
        return False
    settings, plain = _without_settings(tokens)
    handed = _handed_settings(os.path.basename(plain[0]), plain[1:]) if plain else []
    if _program(tokens)[0] is None:
        forms = [] if settings else [" ".join(plain)]    # no rule is about one of these settings
    else:
        forms = [" ".join(tokens), *([] if settings else [" ".join(plain)])]
    return any(_rule_covers(form, rule, grant.destroys) and ("*" in rule or all(s in rule for s in handed))
               for form in forms for rule in allow)


def _names_outside(word: str, folders: Collection[Path]) -> bool:
    """Whether an argument or setting names, or may name, a place outside the workspace: `/tmp/x.py`, `--rootdir=/tmp`."""
    word = _PWD.sub(".", word)
    # Names git printed are files of the workspace, and pytest reads more arguments from @file
    if _UNREAD.search(word.replace(_LISTED, "")) or word.startswith("@"):
        return True
    pieces = {word, word.partition("=")[2], *re.split(r"[\s=:,]+", word)}
    if re.match(r"-[^-]", word):
        # A short option, or several, can have its value joined to it: -c/tmp/x.ini, -qclink.ini
        pieces |= {word[i:] for i in range(2, len(word))}
    for piece in pieces:
        # `.?` finds `..` too, and any name a pattern finds can be a link
        if _GLOB.search(piece) and (
                any(part[:1] == "." and fnmatch.fnmatchcase("..", part) for part in piece.split("/")) or not all(
                    _inside(Path(name)) for folder in folders for name in glob.glob(str(folder / piece)))):
            return True
        found = re.search(r"/|~|(?<![\w.])\.\.(?![\w.])", piece)
        if not found and not any(os.path.islink(folder / piece) for folder in folders):
            continue
        path = Path(os.path.expanduser(piece[found.start():] if found and piece.startswith("-") else piece))
        for full in (folder / path for folder in folders):
            # A virtual environment's python is a link to the one it was made with
            interpreter = _INTERPRETER.fullmatch(path.name) and _inside(full.parent)
            if path != Path(os.devnull) and not interpreter and not _inside(full):
                return True
    return False


def _works_outside(tokens: list[str], folders: Collection[Path] | None) -> bool:
    """
    Whether a part of a command may run code from outside the workspace and the checkout it came from: a program there
    that's only named like an allowed one, or one that runs a folder's code and works there or is pointed there.
    """
    program, args = _program(tokens)
    if program is None:
        return False
    folders = folders if folders is None else set(folders) or {_folder()}
    at = os.path.expanduser(_PWD.sub(".", os.path.dirname(tokens[-len(args) - 1])))
    if at and (_UNREAD.search(at) or _GLOB.search(at)):
        return True
    if at and program not in _PLAIN_READERS and at not in _PROGRAM_FOLDERS | set(os.get_exec_path()) and not (
            all(_inside(folder / at) for folder in folders or [Path(os.path.abspath(os.sep))])):
        return True
    python = program in ("python", "python3")
    if program not in _RUNS_FOLDERS_CODE or python and args == ["--version"]:
        return False
    if folders is None:
        return True
    # Git's own options for another folder ask already. A path that git or these modules are given is only read
    reads = program == "git" or python and args[:1] == ["-m"] and args[1:2] in (["ruff"], ["py_compile"], ["compileall"])
    loads = [setting.partition("=")[2] for setting in tokens[:-len(args) - 1] if setting.partition("=")[0] in _LOADS_CODE]
    return any(_names_outside(word, folders) for word in (loads if reads else [*loads, *args]))


def _segment_safe(tokens: list[str], allow: list[str] | None = None, saved: bool = True,
                  folders: Collection[Path] | None = ()) -> bool:
    """
    Whether a part of a command runs without asking. Without `saved`, only what does by itself counts. `folders` are
    those it may run in (see _folders).
    """
    if (plain := _without_own_path(tokens)) and _segment_safe(plain, allow, saved, folders):
        return True
    program, args = _program(tokens)
    if tokens[:1] == ["rm"] and TEMP_FOLDER in tokens:
        return not _stood_in_for("rm")    # only what _own_folders_deleted made of it has that mark by itself
    if program is None:
        plain = _without_inert_settings(tokens)
        if plain is not None and _segment_safe(plain, saved=False, folders=folders):
            return True
        # What $(...) prints could be options no one approved
        grant = _grant(tokens) if saved and not any(SUBSTITUTED in token for token in tokens) else None
        return grant is not None and (grant.key in _approved or _saved_rule_covers(tokens, grant, allow or []))
    started = tokens[-len(args) - 1]
    if "/" not in started and _stood_in_for(program):
        grant = _grant(tokens) if saved and not any(SUBSTITUTED in token for token in tokens) else None
        return grant is not None and grant.key in _approved
    named = program not in _PLAIN_READERS or "/" not in started or os.path.dirname(started) in _PROGRAM_FOLDERS
    if any(SUBSTITUTED in token for token in tokens[-len(args) - 1:]):
        # Its output could be the program, or options no one approved, so only SAFE_COMMANDS counts
        if not named or SUBSTITUTED in started or program in _OPTIONS_MATTER or _works_outside(tokens, folders):
            return False
        rule = SAFE_COMMANDS.get(program, False)
        return rule is None or (rule is not False and bool(rule(args)))
    if saved and (_approved or allow) and (grant := _grant(tokens)):
        if grant.key in _approved or grant.key in (allow or []):
            return True
        if _saved_rule_covers(tokens, grant, allow or []):
            return True
    if program == "ssh":
        return saved and _ssh_grants(args, allow or []) == []
    rule = SAFE_COMMANDS.get(program, False)
    if rule is False or not named or (program in _OPTIONS_MATTER and any(_HIDES_OPTION.search(a) for a in args)):
        return False
    if _works_outside(tokens, folders):
        return False
    return True if rule is None else bool(rule(args))


def command_is_safe(command: str, _outer: Known | None = None, saved: bool = True,
                    _start: Collection[Path] | None = ()) -> bool:
    """
    True when every program in the command, in its loops and in its substitutions ($(...) and backticks), is one that
    runs without asking, with no redirects outside the workspace. `_outer` and `_start` are for the commands in a
    substitution: the variables the command around them sets, and the folders it may be in. Without `saved`, what the
    person allowed doesn't count.
    """
    if dangerous_reason(command):
        return False
    if saved and settings_changed(command):
        return False
    if saved and reaches_beyond(command):
        saved = False    # nothing the person allowed covers it
    if saved and ONLY_THIS + command in _approved:
        return True
    split = _split(command, _outer)
    if split is None:
        return False
    segments, inner, known = split
    allow = _rules()[0] if saved else []
    folders = _folders(command, segments, _start)
    return (all(_segment_safe(segment, allow, saved, folders) for segment in segments)
            and all(command_is_safe(part, known, saved, folders) for part in inner))


# Programs that change none of the files they're given, though they may ask for another reason
_LEAVES_FILES = _EXPORTS | {"for", "case", "read", "test", "[", "[[", "more", "bat", "cmp", "jq", "md5", "md5sum",
                            "shasum", "sha1sum", "sha256sum", "printf", "ssh"}
# Their subcommands that do so too, whatever a message in them says
_LEAVE_FILES = {"git": GIT_READ | {"add", "commit", "push", "reset", "tag"}, "gh": {"pr", "issue"},
                "modulus": {"run", "send", "answer"}}
# Programs whose last argument is the file or folder they write to, and the others are only read
_COPIES = {"cp", "rsync", "scp", "ditto", "install"}
# What only running the command fills in: variables and substitutions
_FILLED_IN = re.compile(rf"\$\{{[^}}]*\}}|\$\w*|`|{SUBSTITUTED}")
# {a,b}, which is written out before the command runs
_BRACES = re.compile(r"(?<!\$)\{[^{}]*,[^{}]*\}")


def settings_changed(command: str) -> Path | None:
    """
    The file of settings_files() that a command changes, as far as its text tells, or None: it's named, by a pattern
    or a variable too, where something is written, or by a program that isn't known to leave it alone. Nothing a script
    or a program does by itself is seen here.
    """
    if command_is_safe(command, saved=False):
        return None
    plain = re.sub(r"[\\'\"]", "", command).casefold()
    return next((file for file in settings_files() if _changes(command, file, file.name in plain, {_folder()})), None)


def _changes(command: str, file: Path, mentioned: bool, folders: set[Path], depth: int = 0) -> bool:
    """
    Whether a command run in one of `folders` may change `file`. `mentioned`: its name is somewhere in the command, so a
    variable or what a pipe passes on may be it.
    """
    if depth > 4:
        return mentioned
    if any(_changes(found.group(1) or found.group(2), file, mentioned, folders, depth + 1)
           for found in _SUBSHELL_CMD.finditer(command)):
        return True
    text = _strip_heredocs(command) or command
    # A `cd` in a subshell, a pipe or a loop, or one that may not run, leaves other commands where they were
    apart = _LONE_AMPERSAND.search(text) or re.search(r"[()|]|\b(?:for|while|until)\b", text)
    for segment in _split_for_danger(text, redirects=True):
        words: list[str] = []
        written: list[str] = []
        read: list[str] = []
        rest = iter(segment)
        for word in rest:
            if word in _REDIRECT_OPS:
                (written if ">" in word else read).append(next(rest, ""))
            else:
                words.append(word)
        if any(_may_name(word, file, mentioned, folders) for word in written):
            return True
        piped = any(os.path.basename(word) == "xargs" for word in words)
        words = _unwrapped(words)
        if words[:2] == ["uv", "run"]:
            words = words[2:]
        if not words:
            continue
        program, args = os.path.basename(words[0]), words[1:]
        if program in ("cd", "pushd"):
            there = [arg for arg in args if arg not in ("-P", "-L", "--")]
            to = _PWD.sub(".", there[0]) if there else "~"
            if _FILLED_IN.search(to) or to == "-":
                folders = folders | ({file.parent} if mentioned else set())
                continue
            led = {folder / os.path.expanduser(to) for folder in folders}
            folders = led if not apart and all(map(os.path.isdir, led)) else folders | led
            continue
        if program == "eval" or program in SHELLS and any(_has_short_flag(arg, "c") for arg in args):
            at = 0 if program == "eval" else next(i for i, arg in enumerate(args) if _has_short_flag(arg, "c")) + 1
            if _changes(" ".join(args if program == "eval" else args[at:at + 1]), file, mentioned, folders, depth + 1):
                return True
            continue
        if program in _LEAVES_FILES or not piped and _segment_safe(words, saved=False):
            continue
        if program == "git":
            while args and args[0].startswith("-"):
                if args[0] == "-C" and args[1:]:
                    folders = folders | {folder / os.path.expanduser(args[1]) for folder in folders}
                args = args[2 if args[0] in _GIT_VALUES else 1:]
            if any(arg.startswith("--ou") and _may_name(arg, file, mentioned, folders) for arg in args):
                return True
            if "--cached" in args or ("--staged" in args and "--worktree" not in args):
                continue
        if program in _LEAVE_FILES and args[:1] and args[0] in _LEAVE_FILES[program]:
            continue
        if program == "git" and args:
            program, args = f"git {args[0]}", args[1:]
        if program in _COPIES or program in ("mv", "git mv"):
            if _copied_onto(args, file, mentioned, folders):
                return True
            if program in _COPIES:
                continue
            if not any(arg.startswith(("-t", "--target")) for arg in args):
                args = args[:-1]    # what's left is what goes away
        if program in ("patch", "git apply", "git am") and (mentioned or any(
                _has_text(folder / os.path.expanduser(word), file.name) for word in [*args, *read] for folder in folders)):
            return True
        if program in ("rm", "mv", "rmdir", "trash", "git rm", "git mv", "git checkout", "git restore") and any(
                (folder / os.path.expanduser(arg)).resolve() in file.parents for arg in args for folder in folders
                if not arg.startswith("-")):
            return True
        if any(_may_name(arg, file, mentioned, folders) for arg in args) or piped and mentioned:
            return True
        # A program on standard input, or handed down a pipe
        if (program in SHELLS or _INTERPRETER.fullmatch(program)) and all(arg.startswith("-") for arg in args) and (
                mentioned and ("|" in text or _may_name(command, file, mentioned, folders))):
            return True
    return False


def _may_name(word: str, file: Path, mentioned: bool, folders: Collection[Path]) -> bool:
    """Whether a word of a command, or a piece of it (`of=x`, a program's text), names `file`, or may."""
    pieces = {word, *re.split(r"[\s=:,;|&<>()\[\]'\"]+", word)}
    if _has_short_flag(word, ""):
        pieces.add(word[2:])    # -omodulus.toml
    if word.startswith(":"):
        pieces.add(word.lstrip(":/"))    # git's name for a file from the top
    if "://" in word:
        pieces.add(word.rsplit("/", 1)[-1])    # a download is named like this
    targets = {str(path).casefold() for path in (file, file.resolve())}

    def places(piece: str) -> Iterator[str]:
        for folder in folders:
            yield os.path.normpath(folder / os.path.expanduser(piece))

    try:
        if len(pieces) > 1 and any(_no_circle(Path(place).resolve()) == file.parent
                                   for piece in pieces - {"", "."} for place in places(piece)):
            folders = {*folders, file.parent}    # a program that names the folder may put the two together
        for piece in {_BRACES.sub("*", piece) for piece in pieces - {""}}:
            loose = _FILLED_IN.sub("*", _PWD.sub(".", piece))
            if loose != piece and not mentioned:
                continue
            if _GLOB.search(loose):
                patterns = [loose] if loose != piece and loose.startswith("*") else places(loose)
                if any(fnmatch.fnmatchcase(target, pattern.casefold()) for pattern in patterns for target in targets):
                    return True
            elif any(not targets.isdisjoint({place.casefold(), str(_no_circle(Path(place).resolve())).casefold()})
                     for place in places(loose)):
                return True
    except (OSError, RuntimeError, ValueError):
        return mentioned    # links in a circle, or a name that's too long
    return False


def _copied_onto(args: list[str], file: Path, mentioned: bool, folders: Collection[Path]) -> bool:
    """Whether copying or moving with these arguments may put something in the place of `file`."""
    names = [arg for arg in args if not arg.startswith("-")]
    named = next((args[i + 1] for i, arg in enumerate(args[:-1]) if arg in ("-t", "--target-directory")), "") or next(
        (arg.partition("=")[2] for arg in args if arg.startswith("--target-directory=")), "")
    if not named:
        *names, named = names or [""]
    if not names or not named:
        return False
    if _may_name(named, file, mentioned, folders):
        return True
    for folder in folders:
        into = (folder / os.path.expanduser(named)).resolve()
        if into in file.parents and any(arg.startswith("--del") for arg in args):
            return True    # rsync --delete
        for name in names:
            whole = name.endswith(("/", "/.", "/..")) or name in (".", "..")    # what's in the folder, not the folder
            pattern = str(folder / os.path.expanduser(name))
            for source in map(Path, glob.glob(pattern) or [pattern.rpartition(":")[2]]):
                landed = into if whole else into / source.name
                if (landed == file or landed in file.parents) and (
                        mentioned or os.path.lexists(source / file.relative_to(landed))):
                    return True
    return False


def _has_text(path: Path, text: str) -> bool:
    try:
        return path.is_file() and text in path.read_text(encoding="utf-8", errors="replace").casefold()
    except OSError:
        return False


def _unapproved(command: str) -> list[Grant] | None:
    """
    What "don't ask again" would cover for a command: the program and subcommand of each part of it (between
    &&, ||, ; and |) that isn't allowed already. None when the command can't be split into such parts
    (redirects, substitution), so only the command as it is can be approved.
    """
    cleaned = _prepare(command)
    if cleaned is None or "`" in cleaned or "$(" in cleaned:
        return None
    segments = _segments(cleaned)
    if not segments:
        return None
    allow = _rules()[0]
    folders = _folders(command, segments)
    needed: list[Grant] = []
    for segment in segments:
        if _segment_safe(segment, allow, folders=folders):
            continue
        if any(SUBSTITUTED in token for token in segment):
            return None
        segment = _without_own_path(segment) or segment
        program, args = _program(segment)
        if program == "ssh":
            found = _ssh_grants(args, allow)
        else:
            grant = _grant(segment)
            found = None if grant is None else [grant]
        if found is None:
            return None
        needed += [grant for grant in found if grant not in needed]
    return needed


def _unapproved_keys(command: str) -> list[str] | None:
    """The keys of what a command still needs approval for (see _unapproved)."""
    needed = _unapproved(command)
    return None if needed is None else [grant.key for grant in needed]


def _covers_text(needed: list[Grant], saved: bool = False) -> str:
    """
    What allowing these covers, as the longer choices say it: `git add`, `git commit` with any arguments. A `saved`
    rule for a command always covers it with more arguments.
    """
    def names(grants: list[Grant]) -> str:
        return ", ".join(f"`{g.key if len(g.key) <= 80 else g.key[:50] + ' ... ' + g.key[-25:]}`" for g in grants)
    exact = [g for g in needed if g.exact and (not saved or g.key.endswith(READ_ONLY))]
    wide = [g for g in needed if g not in exact]
    return ", ".join([*([f"{names(wide)} with any arguments"] if wide else []), *([names(exact)] if exact else [])])


def _where_shown() -> str:
    """Where a command runs, as a person knows it: the repository's name (a flow's worktree is a temporary copy of
    it, whose path means nothing to them), else the folder with ~ for home."""
    from modulus.core.resources.agent import ORIGIN_WORKSPACE

    origin = ORIGIN_WORKSPACE.get()
    if origin:
        return Path(origin).name
    root = workspace()
    if _is_git_root(root):
        return root.name
    home = str(Path.home())
    return "~" + str(root)[len(home):] if str(root).startswith(home) else str(root)


def _is_git_root(folder: Path) -> bool:
    return (folder / ".git").exists()


# Programs whose effects land on other machines, which no local sandbox contains: they ask even with SANDBOX on
REMOTE_PROGRAMS = {"ssh", "scp", "sftp", "rsync", "docker", "podman", "kubectl", "helm", "gh", "aws", "gcloud", "az",
                   "terraform", "heroku", "fly", "flyctl", "vercel", "netlify", "twine"}
# Programs that only talk to the network: harmless when the sandbox has no network, else they ask
NETWORK_PROGRAMS = {"curl", "wget", "http", "https", "nc", "ncat", "telnet", "ftp"}


def _sandbox_contains(command: str) -> bool:
    """
    Whether SANDBOX can contain a command, so it needn't ask: it writes only in the workspace (a worktree, undone
    with git or /undo) and temporary folders; it isn't dangerous or destructive; and it doesn't act on another
    machine (ssh, git push, docker, a cloud CLI, or a network tool while the sandbox has network).
    """
    if dangerous_reason(command) or destructive_reason(command):
        return False
    offline = not sandbox_network()
    for (program, *args), host in _inner_commands(command):
        name = os.path.basename(program)
        if host or name in REMOTE_PROGRAMS:
            return False
        if name == "git" and args and args[0] in ("push", "send-email", "remote"):
            return False
        if name in ("npm", "pnpm", "yarn", "cargo", "poetry", "uv") and "publish" in args:
            return False
        if name in NETWORK_PROGRAMS and not offline:
            return False
    return True


def _secrets_in(text: str, between: str = r"[\s=()`<;|&]+") -> str:
    """The files a command names that may hold secrets (the first three), or "". `between` separates its words."""
    return ", ".join([t for t in re.split(between, text) if SENSITIVE.search(os.path.expanduser(t.strip("'\"")))][:3])


def _secrets_allowed(what: str) -> None:
    """Ask before something that would read secrets; raise when the person says no or no one can answer."""
    refused = permit(secrets_action(what))
    if refused:
        raise ValueError(refused)


def _refuse_denied(command: str) -> None:
    """
    Raise when a deny rule forbids a command (permit() checks too; this is for commands that run without it), or when it
    changes the stash from a flow's worktree, which no rule, answer or mode allows.
    """
    rule = denied_by(command)
    if rule:
        raise ValueError(f"the permission rule deny = {rule!r} forbids this command. Don't try to get around it: "
                         f"do without it, or ask the person")
    if _in_flow_worktree() and _changes_stash(command):
        raise ValueError("not run: the git stash is shared by all worktrees of the repository, so this could take or "
                         "change an entry of the person or another session. To put edits aside, use checkpoint and "
                         "undo_to_checkpoint; to try the code from before, run_tests with before_change=true, or "
                         "`git archive <commit>` into a temporary folder")


def _sandbox_or_approve(command: str) -> str | None:
    """None when a command that runs in the sandbox, if that's on, may run; else why not."""
    if sandbox_on() and _sandbox_contains(command):
        return permit(command_action(command, contained=True))
    return _approve(command)


def _approve(command: str) -> str | None:
    """None when a command may run, whatever the sandbox would do about it; else what to tell the agent."""
    return permit(command_action(command))


# Programs that run the file they're given
_RUNS_FILES = re.compile(r"(ba|z|da|k|c|tc)?sh|source|\.|python[\d.]*|node|deno|bun|ruby|perl|php|lua|Rscript|osascript")
# The most of a script's text an approval carries
SCRIPT_CHARS = 20_000


def _reports_to_another() -> bool:
    """Whether a session that can't see this one's files may answer its approvals."""
    from modulus.core.session_bus import coordinator_of
    return coordinator_of() is not None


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
            if not tokens:
                continue
            program, args = tokens[0], tokens[1:]
            name = os.path.basename(program)
            if name == "cd":
                folder = folder / os.path.expanduser(args[0]) if args else Path.home()
                continue
            inner = next((i for i, a in enumerate(args) if _has_short_flag(a, "c")), None) if name in SHELLS else None
            if inner is not None:
                if depth < 4:
                    walk(" ".join(args[inner + 1:inner + 2]), folder, depth + 1)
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
        with path.open("rb") as file:
            if b"\0" in file.read(4096):
                return None    # a program, not a script
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return {"note": f"its text couldn't be read ({e.strerror or e})"}
    return {"text": text[:SCRIPT_CHARS], "cut": max(0, len(text) - SCRIPT_CHARS)}


def command_action(command: str, contained: bool = False) -> Action:
    """
    Running a command, for `permit`. The keys to stop asking about name every part of it that needs approval (in
    `git add x && git commit`, after `git add` was allowed, that's `git commit`), so what's saved is what was
    asked about. One that can't be told apart into parts, destroys something or names files that may hold secrets can
    be allowed for the session as it is, and no further. Dangerous commands have none: they always need approval,
    each time. Nor do git commands that reach beyond a flow's worktree.
    """
    danger = dangerous_reason(command)
    settings = settings_changed(command)
    beyond = reaches_beyond(command)
    needed = [] if danger or settings or beyond else _unapproved(command)
    keys = [grant.key for grant in needed or []]
    named = ", ".join(f"`{k}`" for k in keys)
    destroys = destructive_reason(command)
    if danger:
        needs = f"\n\nWarning: {danger}. This command always requires one-time approval."
    elif destroys:
        needs = f"\n\nDestructive: {destroys}." + (f"\nNeeds your approval: {named}" if keys else "")
    elif keys:
        needs = f"\n\nNeeds your approval: {named}"
    else:
        needs = ""
    if settings:
        needs += (f"\n\nIt may change {_tilde(settings)}, {SETTINGS}, which decides what runs without a question, so it's "
                  f"asked about each time.")
    if beyond:
        needs += f"\n\n{beyond}. That's asked about each time."
    # Split at quotes and commas too, as a Python snippet names files
    secrets = _secrets_in(command) or _secrets_in(command, r"[\s'\"(),=]+")
    as_it_is = not danger and not settings and not beyond and (needed is None or bool(destroys or secrets))
    where = _where_shown()
    details = {"command": command, "where": where, "needs": keys}
    if danger or destroys:
        details["danger"] = danger or destroys
    if beyond:
        details["hint"] = f"{beyond}. That's asked about each time"
    scripts = _scripts_outside(command) if _reports_to_another() else []
    if scripts:
        details["scripts"] = scripts
    action = Action(
        "command", f"Run this command in {where}?\n\n  $ {command}{needs}", command=command,
        keys=(ONLY_THIS + command,) if as_it_is else tuple(keys),
        covers="only this exact command" if as_it_is else _covers_text(needed or []),
        rule_covers="" if as_it_is else _covers_text(needed or [], saved=True),
        lasting=not as_it_is and all(grant.lasting for grant in needed or []),
        danger=danger, destructive=destroys, denied=denied_by(command), secrets=secrets,
        # What runs without asking by itself isn't something the person allowed: its tool lets it through before this
        allowed=command_is_safe(command) and not command_is_safe(command, saved=False), contained=contained,
        otherwise=("Allowed without asking: " + ", ".join(sorted(SAFE_COMMANDS)) + " (read-only git, tests and checks)"),
        details=details)
    if settings is None:
        return action if beyond is None else replace(
            action, contained=False, person_decides=True,
            otherwise="From a worktree, a rule for git counts for such a command only when it names it exactly, without a *")
    return replace(action, contained=False, person_decides=True, otherwise=LEAVE_SETTINGS,
                   needs=f"this command may change {settings}, {SETTINGS}, which needs a person's approval, and no one can "
                         f"approve it here")


# The script a repository runs all its checks with, the whole test suite included
CHECK_SCRIPT = "check.sh"
# pytest options that keep it from running the whole suite: they pick tests, or run none
_PYTEST_PARTIAL = {"--lf", "--last-failed", "--sw", "--stepwise", "--co", "--collect-only", "--version", "-V", "--help",
                   "-h", "--fixtures", "--markers"}
# Those of them that run none
_PYTEST_NO_TESTS = _PYTEST_PARTIAL - {"--lf", "--last-failed", "--sw", "--stepwise"}
# pytest options whose value can be a path that isn't a test to run
_PYTEST_PATH_OPTIONS = {"--ignore", "--deselect", "--rootdir", "--confcutdir", "--junitxml", "--junit-xml", "-c",
                        "--basetemp"}


def _whole_pytest(args: list[str]) -> bool:
    """Whether pytest with these arguments runs the whole suite, rather than the tests a path, -k or -m names."""
    root = workspace().resolve()
    whole = {root, root / "tests", root / "test"}
    before = ""
    for arg in args:
        option, before = before, arg
        if option in _PYTEST_PATH_OPTIONS:
            continue
        if option == "-m":
            if not arg.startswith("not "):    # `-m "not slow"` is still most of it
                return False
        elif arg in _PYTEST_PARTIAL or arg.startswith("-k"):
            return False
        elif not arg.startswith("-"):
            path = (root / arg).resolve()
            if "::" in arg or arg.endswith(".py") or (path.exists() and path not in whole):
                return False
    return True


def _runs_full_suite(command: str) -> bool:
    """Whether a command runs a whole test suite on this machine: check.sh, pytest over everything, or the test command."""
    suite = test_command() or ""
    if command.strip() == suite:
        return True
    try:
        suite_words = [word for word in shlex.split(suite) if not word.startswith("-")]
    except ValueError:
        suite_words = []
    for (program, *args), host in _inner_commands(command):
        if host is not None:
            continue
        script = next((a for a in args if not a.startswith("-")), "") if program in SHELLS else program
        if os.path.basename(script) == CHECK_SCRIPT:
            return True
        given = _pytest_arguments(program, args)
        if given is not None:
            if _whole_pytest(given):
                return True
        elif suite_words and [program, *(a for a in args if not a.startswith("-"))] == suite_words:
            return True
    return False


def _pytest_arguments(program: str, args: list[str]) -> list[str] | None:
    """What pytest gets from a command that runs it (`pytest`, `python -m pytest`, `uv run pytest`; not `grep pytest`)."""
    if program == "pytest":
        return args
    at = next((i for i, a in enumerate(args, 1) if a == "pytest"), None)
    if at is None or not (args[0] == "run" or (program.startswith("python") and args[at - 2:at - 1] == ["-m"])):
        return None
    return args[at:]


def _processes_of_some_tests(command: str) -> int:
    """How many processes the pytest runs in a command use at most, 0 when it runs none here."""
    most = 0
    for (program, *args), host in _inner_commands(command):
        given = _pytest_arguments(program, args) if host is None else None
        if given is not None and not _PYTEST_NO_TESTS & set(given):
            most = max(most, _processes_of(shlex.join(["pytest", *given])))
    return most


def _turn(command: str) -> AbstractContextManager[MachineLock | None]:
    """What a command waits for before it runs: the full test run's turn, cores for a run of some tests, or nothing."""
    if _runs_full_suite(command):
        return _full_suite()
    processes = _processes_of_some_tests(command)
    return _share(processes, fixed=True) if processes else nullcontext()


@function("Run a shell command in the workspace (bash), e.g. `git diff`, `ruff check src`. For tests use run_tests if you "
          "have it (`paths`, `keyword` or `changed` for some of them): it runs many on several cores, which pytest typed "
          "here doesn't. Reading, searching, read-only git, tests and linters run straight away; anything else asks the "
          "person first. Output is cut in the middle when it's long.")
@tells_errors
def run_command(command: Annotated[str, "The command line"],
                timeout: Annotated[int, f"Seconds before it's stopped (default {COMMAND_TIMEOUT}, at most {TEST_TIMEOUT})"]
                = COMMAND_TIMEOUT,
                background: Annotated[bool, "Start it and return at once, for something that keeps running (a dev "
                                            "server, a watcher): read its output with read_process, stop it with "
                                            "stop_process"] = False,
                notify: Annotated[bool, "When background=true, automatically wake this task with the exit code and "
                                        "last 30 lines when the process exits (interactive terminal only)"] = False,
                notify_on: Annotated[str, "When background=true, regex pattern: each matching new output line "
                                          "triggers an automatic wake-up while the process keeps running "
                                          "(interactive terminal only)"] = "",
                notify_cooldown: Annotated[float, "Minimum seconds between notify_on wake-ups; matches within the "
                                                  "cooldown are batched into one delivery (default 30)"] = 30.0) -> str:
    if not command.strip():
        raise ValueError("the command is empty")
    if notify and not background:
        raise ValueError("notify=true requires background=true")
    if notify_on and not background:
        raise ValueError("notify_on requires background=true")
    compiled_pattern: re.Pattern[str] | None = None
    if notify_on:
        try:
            compiled_pattern = re.compile(notify_on)
        except re.error as exc:
            raise ValueError(f"invalid notify_on regex {notify_on!r}: {exc}") from exc
    cooldown = float(notify_cooldown)
    if cooldown < 0:
        raise ValueError("notify_cooldown must be >= 0")
    _refuse_denied(command)
    secrets = _secrets_in(command)
    if secrets:
        # Even an otherwise safe command (cat) would send a secret file to the model's provider
        _secrets_allowed(secrets)
    trap = trap_reason(command)
    if trap:
        raise ValueError(f"not run: {trap}")
    workaround = workaround_reason(command, background)
    if workaround:
        raise ValueError(f"not run: {workaround}")
    read_only = in_read_only_checkout()
    if read_only:
        # No worktree keeps this from the person's files, so no approval, saved rule or sandbox makes it run
        if not _only_reads(command):
            raise ValueError("not run: this request works in the person's own checkout, where only commands that read "
                             "run (ls, grep, git log, ...: no tests, scripts, substitutions or redirects, and git only here). Answer "
                             "from reading, or if the answer takes running it, call hand_over: it asks the person, "
                             "and on their yes the quick agent runs it in a worktree")
    elif not command_is_safe(command):
        refused = _sandbox_or_approve(command)
        if refused:
            raise ValueError(refused)
    command = with_coauthor(command)
    # Tests take their turn or their cores on this machine first: the wait isn't part of the command's own time
    with nullcontext() if read_only else _turn(command) as suite:
        if background:
            return _start_background(command, notify=notify, notify_on=compiled_pattern, notify_cooldown=cooldown,
                                     suite=suite)
        return _run_to_the_end(command, max(1, min(int(timeout or COMMAND_TIMEOUT), TEST_TIMEOUT)), read_only, suite)


def _run_to_the_end(command: str, seconds: int, read_only: bool, suite: MachineLock | None) -> str:
    """Run a command and return its output, or leave it in the background when it goes quiet (with its `suite`: _turn)."""
    # Nothing it does needs undoing, and what the person saves meanwhile isn't this request's
    scanned = None if read_only else rewind.before_command()
    try:
        use_sandbox = sandbox_on()
        code, output = run_process(command, workspace(), seconds, _stop_flag(), sandbox=use_sandbox,
                                   quiet=_quiet_limit())
    except StillRunning as e:
        rewind.after_command(scanned)
        pid = _keep_in_background(command, e, suite)
        so_far = "".join(e.output).rstrip()
        return (f"Still running after {e.elapsed:.0f}s, the last {e.quiet:.0f}s without output or using the CPU here, "
                f"so it was moved to the background as {pid} (nothing was stopped).\n"
                f"{_clip_middle(so_far, 4000) if so_far else '(no output yet)'}\n"
                f"read_process(\"{pid}\", wait=60) waits for what it prints next; stop_process(\"{pid}\") stops it.")
    except TimeoutError as e:
        rewind.after_command(scanned)
        raise ValueError(f"stopped after {seconds}s without finishing. Output so far:\n"
                         f"{_clip_saved(str(e), 4000)}")
    rewind.after_command(scanned)
    output = output.rstrip()
    if code == 0:
        _note_reads(command)
    return f"exit code {code}\n{_clip_saved(output) if output else '(no output)'}"


def _project_python(folder: Path) -> str:
    """Return the project's virtualenv Python (checking ORIGIN_WORKSPACE for worktrees), or sys.executable."""
    from modulus.core.resources.agent import ORIGIN_WORKSPACE

    candidates: list[Path] = [folder]
    origin = ORIGIN_WORKSPACE.get()
    if origin:
        origin_path = Path(origin)
        if origin_path != folder:
            candidates.append(origin_path)
    for base in candidates:
        for name in (".venv", "venv"):
            py = base / name / "bin" / "python"
            if py.exists():
                return str(py)
    return sys.executable


def _pythonpath_for(folder: Path) -> str:
    """Build PYTHONPATH with the workspace root (and src/ if present) ahead of any existing PYTHONPATH."""
    parts = [str(folder)]
    src = folder / "src"
    if src.is_dir():
        parts.append(str(src))
    existing = os.environ.get("PYTHONPATH", "")
    if existing:
        parts.append(existing)
    return os.pathsep.join(parts)


@function("Run a Python snippet in the project's interpreter (.venv/venv, falling back to the current Python) with "
          "PYTHONPATH set to the workspace root (and src/ if present). Prefer this over `run_command` with "
          "`python -c`. Output is cut in the middle when it's long.")
@tells_errors
def run_python(
    code: Annotated[str, "Python source code to execute"],
    timeout: Annotated[int, f"Seconds before it's stopped (default {COMMAND_TIMEOUT}, at most {TEST_TIMEOUT})"]
    = COMMAND_TIMEOUT,
) -> str:
    if not code.strip():
        raise ValueError("the Python snippet is empty")
    folder = workspace()
    python_bin = _project_python(folder)
    cmd = f"{shlex.quote(python_bin)} -c {shlex.quote(code)}"
    _refuse_denied(cmd)
    touched = [t for t in re.split(r"[\s'\"(),=]+", code) if t and SENSITIVE.search(os.path.expanduser(t))]
    if touched:
        _secrets_allowed(", ".join(touched[:3]))
    if _PYTHON_WRITES.search(code):
        raise ValueError(f"not run: Write files in the workspace with {_EDIT_TOOLS}")
    refused = _sandbox_or_approve(cmd)
    if refused:
        raise ValueError(refused)
    seconds = max(1, min(int(timeout or COMMAND_TIMEOUT), TEST_TIMEOUT))
    env = {"PYTHONPATH": _pythonpath_for(folder)}
    scanned = rewind.before_command()
    try:
        use_sandbox = sandbox_on()
        exit_code, output = run_process(cmd, folder, seconds, _stop_flag(), env=env, sandbox=use_sandbox,
                                        quiet=_quiet_limit())
    except StillRunning as e:
        rewind.after_command(scanned)
        pid = _keep_in_background(cmd, e)
        so_far = "".join(e.output).rstrip()
        return (f"Still running after {e.elapsed:.0f}s, the last {e.quiet:.0f}s without output or using the CPU here, "
                f"so it was moved to the background as {pid} (nothing was stopped).\n"
                f"{_clip_middle(so_far, 4000) if so_far else '(no output yet)'}\n"
                f"read_process(\"{pid}\", wait=60) waits for what it prints next; stop_process(\"{pid}\") stops it.")
    except TimeoutError as e:
        rewind.after_command(scanned)
        raise ValueError(f"stopped after {seconds}s without finishing. Output so far:\n"
                         f"{_clip_saved(str(e), 4000)}")
    rewind.after_command(scanned)
    output = output.rstrip()
    return f"exit code {exit_code}\n{_clip_saved(output) if output else '(no output)'}"


_saved = itertools.count(1)


def _clip_saved(text: str, limit: int = MAX_OUTPUT, log: str | None = None) -> str:
    """
    Output cut in the middle for the model, with where its whole text is: a background command's log, or a file
    written now. Without it, an agent that needs the cut part runs the command again through head, tail or grep.
    """
    if len(text) <= limit:
        return text
    if log is None:
        file = output_file(f"c{next(_saved)}.log")
        file.write_text(text + "\n", encoding="utf-8")
        log = file.as_posix()
    lines = text.count("\n") + 1
    return (f"{_clip_middle(text, limit)}\n[the whole output ({lines} lines) is in {log}: read_file it with offset "
            f"and limit, or search it, rather than running the command again]")


READING = {"cat", "head", "tail", "nl", "sed"}


def _note_reads(command: str) -> None:
    """Files a command printed (cat, head, tail, sed -n) count as read, so editing them doesn't need read_file first."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return
    if not tokens or os.path.basename(tokens[0]) not in READING or any(t in SEPARATORS for t in tokens):
        return
    for token in tokens[1:]:
        if token.startswith("-"):
            continue
        try:
            file = _resolve(token)
        except ValueError:
            continue
        if file.is_file():
            _read[file] = file.stat().st_mtime_ns


# ---------------------------------------------------------------------------
# Commands that keep running
# ---------------------------------------------------------------------------

# Output kept per background command; older output is dropped
BACKGROUND_OUTPUT = 200000


class _PatternWatcher:
    """Watches lines from a background process's existing reader thread and batches regex matches."""

    def __init__(
        self,
        pid: str,
        command: str,
        pattern: re.Pattern[str],
        cooldown: float,
        inbox: Any,
        generation: int,
        watch: Any,
    ) -> None:
        self._pid = pid
        self._command = command
        self._pattern = pattern
        self._cooldown = cooldown
        self._inbox = inbox
        self._generation = generation
        self._watch = watch
        self._lock = threading.Lock()
        self._pending: list[dict[str, Any]] = []
        self._last_delivered: float | None = None
        self._timer: threading.Timer | None = None
        self._cancelled = False
        self.match_count = 0

    def label(self) -> str:
        with self._lock:
            n = self.match_count
        noun = "match" if n == 1 else "matches"
        return f"{self._command} (/{self._pattern.pattern}/, {n} {noun})"

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            self._pending.clear()
            timer = self._timer
            self._timer = None
        if timer is not None:
            timer.cancel()
        self._watch.end("its command was stopped")

    def fail(self, error: Exception) -> None:
        with self._lock:
            self._cancelled = True
        self._watch.fail(error)

    def on_line(self, line: str, output: list[str]) -> None:
        text = line.rstrip("\r\n")
        to_deliver: list[dict[str, Any]] | None = None
        with self._lock:
            if self._cancelled:
                return
            for rec in self._pending:
                if len(rec["after"]) < 2:
                    rec["after"].append(text)
            if not self._pattern.search(text):
                return
            self.match_count += 1
            before = [line_item.rstrip("\r\n") for line_item in output[-3:-1]]
            rec = {"line": text, "before": before, "after": []}
            now = time.monotonic()
            if self._last_delivered is None or (now - self._last_delivered) >= self._cooldown:
                self._last_delivered = now
                to_deliver = self._pending + [rec]
                self._pending = []
                if self._timer is not None:
                    self._timer.cancel()
                    self._timer = None
            else:
                self._pending.append(rec)
                if self._timer is None:
                    delay = max(0.0, self._cooldown - (now - self._last_delivered))
                    timer = threading.Timer(delay, self._flush_timer)
                    timer.daemon = True
                    self._timer = timer
                    timer.start()
        if to_deliver is not None:
            self._deliver(to_deliver)

    def _flush_timer(self) -> None:
        try:
            self._flush()
        except Exception as exc:
            self.fail(exc)

    def _flush(self) -> None:
        to_deliver: list[dict[str, Any]] | None = None
        with self._lock:
            self._timer = None
            if self._cancelled or not self._pending:
                return
            self._last_delivered = time.monotonic()
            to_deliver = list(self._pending)
            self._pending.clear()
        if to_deliver is not None:
            self._deliver(to_deliver)

    def on_eof(self, reason: str) -> None:
        to_deliver: list[dict[str, Any]] | None = None
        with self._lock:
            timer = self._timer
            self._timer = None
            if not self._cancelled and self._pending:
                to_deliver = list(self._pending)
                self._pending.clear()
            self._cancelled = True
        if timer is not None:
            timer.cancel()
        if to_deliver is not None:
            self._deliver(to_deliver)
        self._watch.end(reason)

    def _deliver(self, batch: list[dict[str, Any]]) -> None:
        blocks: list[str] = []
        for rec in batch:
            lines: list[str] = []
            for ctx in rec["before"]:
                lines.append(f"  {ctx}")
            lines.append(f"> {rec['line']}")
            for ctx in rec["after"]:
                lines.append(f"  {ctx}")
            blocks.append("\n".join(lines))
        body = _clip_middle("\n---\n".join(blocks), 4000)
        noun = "match" if len(batch) == 1 else "matches"
        msg = (
            f"[automatic] background {self._pid} ({self._command}) matched "
            f"/{self._pattern.pattern}/ ({len(batch)} {noun}):\n{body}"
        )
        self._watch.event(f"matched: {batch[-1]['line']}")
        self._inbox.deliver(msg, generation=self._generation)


_process_seq = 0
_process_seq_lock = threading.Lock()


def _next_process_id() -> str:
    global _process_seq
    with _process_seq_lock:
        _process_seq += 1
        return f"p{_process_seq}"


def _quiet_limit() -> float | None:
    """
    How long a command may be silent and idle before it's moved to the background: the agent's stall_timeout, for
    an agent that has read_process to follow it with. None: it runs until its own timeout.
    """
    from modulus.core.resources.agent import running_agent
    agent = running_agent()
    if agent is None or "read_process" not in agent.tools:
        return None
    return agent.stall_timeout or None


def _show_shell(pid: str, entry: dict) -> None:
    """Tell the task the command runs for (its inbox, when it has one), so the chat counts and lists it."""
    from modulus.core.resources.background import Shell
    from modulus.core.resources.inbox import current_inbox

    inbox = current_inbox()
    if inbox is None:
        return

    def stop() -> None:
        # One that survived stays listed, for another try and for stop_all
        if _stop(entry) is not None:
            _processes.pop(pid, None)

    inbox.add_shell(Shell(id=pid, command=entry["command"], since=entry["started"], poll=entry["process"].poll,
                          tail=lambda lines: "".join(entry["output"][-lines:]) if lines > 0 else "", stop=stop,
                          log=entry.get("log")))


def _keep_in_background(command: str, running: StillRunning, suite: MachineLock | None = None) -> str:
    """Carry on with a command run_process handed over, as one started in the background."""
    import atexit
    if suite is not None:
        suite.keep_until_exit(running.process)
    if not _processes:
        atexit.register(stop_all)
    pid = _next_process_id()
    _processes[pid] = {"process": running.process, "output": running.output, "read": len(running.output),
                       "size": 0, "dropped": 0, "command": command, "started": time.time() - running.elapsed,
                       "stop_watchers": None, "reader": running.reader,
                       "suite_in": workspace() if suite is not None and suite.name == FULL_TEST_RUN else None}
    _show_shell(pid, _processes[pid])
    return pid


def _start_background(
    command: str,
    notify: bool = False,
    notify_on: re.Pattern[str] | None = None,
    notify_cooldown: float = 30.0,
    suite: MachineLock | None = None,
) -> str:
    import atexit

    inbox = None
    exit_watch = None
    gen = None
    cancel_notify = threading.Event()
    pattern_watch = None
    pattern_gen = None
    pattern_watcher_ref: list[_PatternWatcher | None] = [None]

    if notify or notify_on is not None:
        from modulus.core.resources.inbox import require_inbox

        inbox = require_inbox()

    notify_meta: dict[str, object] | None = None
    pattern_meta: dict[str, object] | None = None

    if notify:
        assert inbox is not None
        notify_meta = {"pid": "", "command": command}
        exit_watch, gen = inbox.register(cancel_notify.set, kind="notify", label=command, meta=notify_meta)

    if notify_on is not None:
        assert inbox is not None

        def _cancel_pattern() -> None:
            pw = pattern_watcher_ref[0]
            if pw is not None:
                pw.cancel()

        def _pattern_label() -> str:
            pw = pattern_watcher_ref[0]
            if pw is not None:
                return pw.label()
            return f"{command} (/{notify_on.pattern}/, 0 matches)"

        pattern_meta = {
            "pid": "",
            "command": command,
            "pattern": notify_on.pattern,
            "cooldown": float(notify_cooldown),
        }
        try:
            pattern_watch, pattern_gen = inbox.register(
                _cancel_pattern,
                kind="notify_on",
                label=_pattern_label,
                meta=pattern_meta,
            )
        except Exception:
            if exit_watch is not None:
                exit_watch()
            raise

    from modulus.core.session_bus import session_env

    try:
        process = subprocess.Popen(sandboxed(command, workspace()), cwd=workspace(), stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True, errors="replace",
                                   start_new_session=True,
                                   env={**os.environ, "GIT_PAGER": "cat", "PAGER": "cat", "CI": "1",
                                        **session_env(), **project_env(workspace())})
    except Exception:
        if exit_watch is not None:
            exit_watch()
        if pattern_watch is not None:
            pattern_watch()
        raise
    if suite is not None:
        suite.keep_until_exit(process)
    if not _processes:
        atexit.register(stop_all)
    pid = _next_process_id()
    if notify_meta is not None:
        notify_meta["pid"] = pid
    if pattern_meta is not None:
        pattern_meta["pid"] = pid
    if inbox is not None and (notify_meta is not None or pattern_meta is not None):
        inbox._notify_change()

    pattern_watcher: _PatternWatcher | None = None
    if notify_on is not None:
        assert inbox is not None and pattern_watch is not None and pattern_gen is not None
        pattern_watcher = _PatternWatcher(
            pid=pid,
            command=command,
            pattern=notify_on,
            cooldown=notify_cooldown,
            inbox=inbox,
            generation=pattern_gen,
            watch=pattern_watch,
        )
        pattern_watcher_ref[0] = pattern_watcher

    def _stop_watchers() -> None:
        cancel_notify.set()
        if exit_watch is not None:
            exit_watch.end("its command was stopped")
        if pattern_watcher is not None:
            pattern_watcher.cancel()

    log_path = output_file(f"{pid}.log")
    log = log_path.open("w", encoding="utf-8")
    # Saved with the watchers, so after a restart the agent can read what the command printed before it was lost
    for meta in (notify_meta, pattern_meta):
        if meta is not None:
            meta["log"] = log_path.as_posix()
    entry = {"process": process, "output": [], "size": 0, "read": 0, "dropped": 0, "command": command,
             "started": time.time(), "stop_watchers": _stop_watchers, "log": log_path.as_posix(),
             "suite_in": workspace() if suite is not None and suite.name == FULL_TEST_RUN else None}

    def ended() -> str:
        """Why the output ended: the command exited, or it closed its output and goes on."""
        try:
            return f"its command exited with code {process.wait(1)}"
        except subprocess.TimeoutExpired:
            return "its command closed its output"

    def read() -> None:
        try:
            assert process.stdout is not None
            for line in process.stdout:
                log.write(line)
                log.flush()
                entry["output"].append(line)
                entry["size"] += len(line)
                while entry["size"] > BACKGROUND_OUTPUT and len(entry["output"]) > 1:
                    gone = entry["output"].pop(0)
                    entry["size"] -= len(gone)
                    entry["dropped"] += 1
                    entry["read"] = max(0, entry["read"] - 1)
                if pattern_watcher is not None:
                    try:
                        pattern_watcher.on_line(line, entry["output"])
                    except Exception as exc:
                        # The watch is over, but the command's output is still read and logged
                        pattern_watcher.fail(exc)
        finally:
            log.close()
            if pattern_watcher is not None:
                try:
                    pattern_watcher.on_eof(ended())
                except Exception as exc:
                    pattern_watcher.fail(exc)

    entry["reader"] = threading.Thread(target=read, daemon=True)
    entry["reader"].start()
    _processes[pid] = entry
    _show_shell(pid, entry)

    if notify and inbox is not None and exit_watch is not None:
        def _watch_exit() -> None:
            try:
                while process.poll() is None:
                    if cancel_notify.wait(0.1):
                        return
                entry["reader"].join(timeout=1.0)
                if cancel_notify.is_set():
                    return
                code = process.returncode
                tail = "".join(entry["output"][-30:]).rstrip()
                tail_text = _clip_middle(tail, 4000) if tail else "(no output)"
                msg = (f"[automatic] background {pid} ({command}) exited {code}; last 30 lines:\n{tail_text}\n"
                       f"[its whole output is in {entry['log']}]")
                exit_watch.event(f"exited with code {code}")
                inbox.deliver(msg, generation=gen)
                exit_watch.end(f"its command exited with code {code}")
            except Exception as exc:
                exit_watch.fail(exc)

        threading.Thread(target=_watch_exit, daemon=True).start()

    time.sleep(0.5)
    first = _new_output(entry)
    status = "running" if process.poll() is None else f"exited with code {process.returncode}"
    notes: list[str] = []
    if notify:
        notes.append("Will notify this task automatically when it exits.")
    if notify_on is not None:
        notes.append(f"Will notify on /{notify_on.pattern}/ (cooldown {notify_cooldown:g}s).")
    notify_note = (" " + " ".join(notes)) if notes else ""
    busy = _machine_note()
    if busy:
        notify_note += f"\n{busy}"
    return (f"Started {pid} in the background ({status}): {command}{notify_note}\n"
            f"{_clip_middle(first, 4000) if first else '(no output yet)'}\n"
            f"Its output is logged to {entry['log']}; read_process(\"{pid}\") shows what it prints next; "
            f"stop_process(\"{pid}\") stops it.")


def _machine_note() -> str:
    """
    A warning when the machine is already busy as a background command starts: heavy jobs started side by side
    on a loaded machine slow each other down or run it out of memory, which the agent can't see from inside.
    """
    try:
        from modulus.core.resources.runtime.dashboard import telemetry
        cpus = os.cpu_count() or 1
        load = os.getloadavg()[0]
        used, total = telemetry._memory_stats()
    except (OSError, AttributeError, ImportError):
        return ""
    busy = []
    if load >= cpus * 0.9:
        busy.append(f"load {load:.1f} on {cpus} cores")
    if used is not None and total:
        free = total - used
        if free < max(1_500_000_000, total * 0.1):
            busy.append(f"{free / 1e9:.1f} GB of {total / 1e9:.0f} GB memory free")
    if not busy:
        return ""
    running = [pid for pid, entry in _processes.items() if entry["process"].poll() is None]
    mine = f"; {len(running)} of your background commands are running ({', '.join(running)})" if len(running) > 1 else ""
    return (f"Note: this machine is busy ({', '.join(busy)}{mine}). More heavy jobs at once may slow them all or "
            f"run it out of memory: consider waiting for one to finish (list_processes).")


@function("Schedule an automatic wake-up for this task after a delay, so you can end your reply now and be woken "
          "later to check on something that can't wake you itself (a build on another machine, a server; not a "
          "session that reports to this one, which wakes you). Set `every` (> 0) to repeat on an interval "
          "until stopped with /watchers stop <id> or /new. Only available in an interactive terminal session; "
          "persists across --continue/--resume.")
def schedule_wakeup(
    seconds: Annotated[float, "Delay in seconds before delivering the wake-up (must be > 0, at most 86400)"],
    note: Annotated[str, "Short note reminding yourself what to check or do when woken up"],
    every: Annotated[float, "Optional repeat interval in seconds (0 for one-shot; at most 86400)"] = 0,
) -> str:
    from modulus.core.resources.inbox import require_inbox

    delay = float(seconds)
    interval = float(every or 0)
    cleaned = note.strip()
    inbox = require_inbox()
    inbox.schedule_wakeup(delay, cleaned, every=interval)
    if interval > 0:
        return f"Scheduled recurring wake-up in {delay:g}s (every {interval:g}s): {cleaned}"
    return f"Scheduled wake-up in {delay:g}s: {cleaned}"


@function("Open a new background task in this terminal chat running a prompt, without stealing focus, and "
          "return its task number. Use this for monitoring so the main task stays free for the person. "
          "Only available in an interactive terminal session; the new task's first message is visibly marked "
          "as agent-started and never counts as user approval.")
def start_task(
    prompt: Annotated[str, "The prompt for the new background task to run"],
    title: Annotated[str, "Optional short title for the task list"] = "",
) -> str:
    from modulus.core.resources.inbox import require_spawner

    spawner = require_spawner()
    tid = spawner(prompt, title)
    return f"Started task #{tid}"


def _new_output(entry: dict) -> str:
    lines = entry["output"][entry["read"]:]
    entry["read"] += len(lines)
    return "".join(lines)


def _process(pid: str) -> dict:
    if pid not in _processes:
        known = ", ".join(f"{k} ({v['command'][:40]})" for k, v in _processes.items()) or "none"
        raise ValueError(f"no background command {pid!r}. Started so far: {known}")
    return _processes[pid]


@function("Show what a command started with run_command(background=true) printed since you last looked, and "
          "whether it's still running. `wait` seconds waits for more output first (for a server to start).",
          read_only=True)
def read_process(id: Annotated[str, "The id run_command gave, like p1"],
                 wait: Annotated[int, "Seconds to wait for new output (at most 60)"] = 0) -> str:
    entry = _process(id)
    stopped = _stop_flag()
    deadline = time.monotonic() + max(0, min(int(wait or 0), 60))
    while time.monotonic() < deadline and entry["process"].poll() is None and len(entry["output"]) <= entry["read"]:
        if stopped is not None and stopped():
            break
        time.sleep(0.2)
    process = entry["process"]
    status = "running" if process.poll() is None else f"exited with code {process.returncode}"
    if process.poll() is not None:
        entry["reader"].join(1)
    output = _new_output(entry)
    shown = _clip_saved(output, log=entry.get("log")) if output else "(no new output)"
    return f"{id} ({status}): {entry['command']}\n{shown}"


@function("List the commands running in the background (started with run_command(background=true), or moved there "
          "when they went quiet): id, status, how long they've run, the command, and the file their output is "
          "logged to.", read_only=True)
def list_processes() -> str:
    if not _processes:
        return "No commands are running in the background."
    lines = []
    for pid, entry in _processes.items():
        code = entry["process"].poll()
        status = "running" if code is None else f"exited with code {code}"
        minutes, seconds = divmod(int(time.time() - entry["started"]), 60)
        log = f" (output: {entry['log']})" if entry.get("log") else ""
        command = " ".join(entry["command"].split())
        command = command if len(command) <= 120 else command[:117] + "..."
        lines.append(f"{pid} {status}, {minutes}m{seconds:02d}s: {command}{log}")
    return "\n".join(lines)


@function("Stop a command started with run_command(background=true), and everything it started.")
def stop_process(id: Annotated[str, "The id run_command gave, like p1"]) -> str:
    entry = _process(id)
    code = _stop(entry)
    output = _new_output(entry)
    _processes.pop(id, None)
    return f"Stopped {id} (exit code {code}): {entry['command']}\n{_clip_middle(output, 4000) if output else ''}".rstrip()


def _stop(entry: dict) -> int | None:
    import signal
    stop_watchers = entry.get("stop_watchers")
    if callable(stop_watchers):
        stop_watchers()
    process = entry["process"]
    if process.poll() is None:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(process.pid, sig)
            except (ProcessLookupError, PermissionError):
                break
            try:
                process.wait(3)
                break
            except subprocess.TimeoutExpired:
                continue
    entry["reader"].join(1)
    return process.returncode


def stop_all() -> None:
    """Stop every background command (when modulus exits)."""
    for pid in list(_processes):
        _stop(_processes.pop(pid))
