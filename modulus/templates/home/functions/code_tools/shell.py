# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import errno
import fnmatch
import glob
import itertools
import math
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Collection, Iterator, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated, Any, NamedTuple

from code_tools import rewind
from code_tools.diagnostics import tells_errors
from code_tools.git_flow import _full_suite, _processes_of, _share, test_command
from code_tools.git_reach import reach
from code_tools.permissions import (
    LEAVE_SETTINGS,
    ONLY_THIS,
    SETTINGS,
    Action,
    _folder,
    _matches,
    _one_line,
    _permission_workspace,
    _rules,
    _scrubbed,
    _tilde,
    decides_what_runs,
    permit,
    secrets_action,
    settings_files,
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
    readable_outside,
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

SEPARATORS = {"&&", "||", ";", "|", ";;"}


# Environment variables that change which code runs: a command setting them asks first
ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=")
# Settings a command may start with and still run without asking. Any other (GIT_EXTERNAL_DIFF, GIT_CONFIG_*,
# LD_PRELOAD, PATH, ...) can make an allowed program run something else, so the command asks
SAFE_ENV = {"PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "PYTHONUNBUFFERED", "CI", "NO_COLOR", "FORCE_COLOR", "TERM",
            "TZ", "LANG", "LC_ALL", "NODE_ENV", "RUST_BACKTRACE", "GOFLAGS", "PYTEST_ADDOPTS"}


SHELL_BEHAVIOR_VARS = {"IFS", "CDPATH", "BASH_ENV", "ENV", "PROMPT_COMMAND", "PS4", "SHELLOPTS", "BASHOPTS",
                       "GLOBIGNORE"}


# Of SAFE_ENV, the ones that can still load other code. A test run may start with them, but they aren't left out of
# what the person allows
_LOADS_CODE = {"PYTHONPATH", "PYTEST_ADDOPTS", "GOFLAGS"}
# Settings that change what runs whatever their value is
_CHANGES_PROGRAMS = re.compile(r"(?:LD|DYLD|BASH|GIT|PYTHON|NODE|RUBY|PERL|NPM_CONFIG)\w*|PATH|SHELL", re.IGNORECASE)
# A switch or a number names no program, file or option
_SWITCH = re.compile(r"\d*|true|false|yes|no|on|off", re.IGNORECASE)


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
# Names that can change what one of those runs, loads or writes, on top of _CHANGES_PROGRAMS: where programs, libraries
# and settings are found (GCONV_PATH, HOME, XDG_CONFIG_HOME, RIPGREP_CONFIG_PATH), programs others start (PAGER, EDITOR,
# SSH_ASKPASS, LESSOPEN), options added to a program's own, and logs the loader or allocator writes
_REACHES_PROGRAMS = re.compile(r"\w*(?:PATH|PAGER|EDITOR|ASKPASS|COMMAND|CMD|OPTIONS|OPTS|FLAGS|CONFIG|CONF|HOME|FILE|"
                               r"DIR|SHELL|(?i:PROXY))|VISUAL|BROWSER|LESS\w*|XDG_\w*|(?i:MALLOC)\w*|GLIBC\w*|"
                               r"OPENSSL\w*|PWD|OLDPWD|SSH\w*|COMMAND_MODE|TOOLCHAINS|SDKROOT|MAGIC|HOSTALIASES|"
                               r"POSIXLY_CORRECT")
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


SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "csh", "tcsh"}


def _has_short_flag(arg: str, flag: str) -> bool:
    return arg.startswith("-") and not arg.startswith("--") and flag in arg[1:]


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
_GIT_VALUES = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"}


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


def _joined(tokens: list[str]) -> str:
    """Tokens as a key, quoted where they hold spaces, so `a 'b c'` and `a b c` aren't the same one."""
    return " ".join(shlex.quote(token) if re.search(r"\s", token) else token for token in tokens)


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


# Shell words that set variables for the commands after them
_EXPORTS = {"export", "declare", "typeset", "readonly", "local"}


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


# ssh's options without a value, and with one, that don't run anything here or open a tunnel
_SSH_FLAGS = set("46anqTtvxCk")
_SSH_VALUES = set("pli")
_SSH_SETTINGS = {"batchmode", "connecttimeout", "connectionattempts", "loglevel", "requesttty",
                 "serveraliveinterval", "serveralivecountmax"}
_SSH_HOST = re.compile(r"[A-Za-z0-9_][\w.@:-]*")
# What "don't ask again" covers for the read-only commands on one host (in permissions.toml too)
READ_ONLY = "read-only commands"


def _ssh_parts(args: list[str]) -> tuple[str | None, str, bool]:
    """
    An ssh command's host (with the user and port, which it's approved for), the command it runs there, and
    whether every option is one that's fine to allow. The remote command is "" for a login shell.
    """
    plain, user, port = True, "", ""
    i = 0
    while i < len(args) and args[i].startswith("-") and args[i] != "--":
        letters = args[i][1:]
        i += 1
        while letters and letters[0] in _SSH_FLAGS:
            letters = letters[1:]
        if not letters:
            continue
        option, value = letters[0], letters[1:]
        if option not in "BbcDEeFIiJLlmOopQRSWw":
            plain = False    # an option this doesn't know, taken as one without a value
            continue
        if not value and i < len(args):
            value = args[i]
            i += 1
        if option == "o":
            name = re.split(r"[=\s]", value.strip(), maxsplit=1)[0].lower()
            plain = plain and name in _SSH_SETTINGS
        elif option in _SSH_VALUES:
            user = value if option == "l" else user
            port = value if option == "p" else port
        else:
            plain = False
    if i < len(args) and args[i] == "--":
        i += 1
    if i >= len(args) or not _SSH_HOST.fullmatch(args[i]):
        return None, " ".join(args[i + 1:]), False
    host = f"{user}@{args[i]}" if user else args[i]
    rest = args[i + 1:]
    if rest and rest[0].startswith("-"):
        plain = False    # ssh reads options after the host too
    return host + (f":{port}" if port else ""), " ".join(rest), plain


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


_HEREDOC = re.compile(r"<<(-?)[ \t]*(?:'([^'\n]+)'|\"([^\"\n]+)\"|(\\?)(\w+))")


def _strip_heredocs(command: str) -> str | None:
    """
    The command without its here-documents: `<<WORD` and the body up to the closing WORD line are removed,
    since the body is the program's input, not commands. None when one can't be read safely (no closing
    line, or an unquoted WORD whose body would run `$(...)` or backticks).
    """
    out: list[str] = []
    pending: list[tuple[str, bool, bool]] = []
    quote = ""
    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if quote:
            out.append(c)
            if c == "\\" and quote == '"' and i + 1 < n:
                out.append(command[i + 1])
                i += 2
                continue
            if c == quote:
                quote = ""
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            out.append(command[i:i + 2])
            i += 2
            continue
        if c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or command[i - 1] in _BEFORE_COMMENT) and "<<" in command[i:].partition("\n")[0]:
            return None    # in a comment it starts nothing, and the next lines are commands
        elif command.startswith("<<<", i):
            out.append("<<<")
            i += 3
            continue
        elif command.startswith("<<", i):
            m = _HEREDOC.match(command, i)
            if not m:
                return None
            word = m.group(2) or m.group(3) or m.group(5)
            pending.append((word, bool(m.group(1)), bool(m.group(2) or m.group(3) or m.group(4))))
            out.append(" ")
            i = m.end()
            continue
        elif c == "\n" and pending:
            out.append(c)
            i += 1
            for word, tabs, quoted in pending:
                body: list[str] = []
                while True:
                    if i >= n:
                        return None
                    end = command.find("\n", i)
                    end = n if end == -1 else end
                    line = command[i:end]
                    i = end + 1
                    if (line.lstrip("\t") if tabs else line) == word:
                        break
                    body.append(line)
                if not quoted and any("$(" in line or "`" in line for line in body):
                    return None
            pending = []
            continue
        out.append(c)
        i += 1
    return None if pending else "".join(out)


def _prepare(command: str) -> str | None:
    """The command as it is checked: here-documents removed and the harmless 2>&1 and 2>/dev/null dropped."""
    if _PRIVATE.search(command):
        return None    # it could pass for one of the marks below
    stripped = _strip_heredocs(command)
    if stripped is None:
        return None
    # As words of their own: `a2>&1x` writes the file 1x
    return re.sub(r"(?<![^\s;&|()])2>(?:&1|/dev/null)(?![^\s;&|()`])", " ", stripped)


# Stands in a command for the output of a $(...) or backticks in it, which can be any text
SUBSTITUTED = "\ue000"
# After SUBSTITUTED: it's the folder a `mktemp -d` just made. By itself, a variable holding that folder
TEMP_FOLDER = "\ue001"
# The output of a command that prints no option: names of files, commits or branches
_LISTED = SUBSTITUTED + "\ue002"
_ANY_TEXT = re.compile("\ue000(?!\ue002)")
_OPERATORS = "();<>|&\n"
# Stand for an operator, the $ of a variable or the = of a setting that quotes or a backslash make plain text
_AS_TEXT = {ord(c): 0xE100 + ord(c) for c in _OPERATORS + "$="}
# The $ of a variable in double quotes: its value stays one word there
_QUOTED_DOLLAR = "\ue200"
_FROM_TEXT = {**{mark: c for c, mark in _AS_TEXT.items()}, ord(_QUOTED_DOLLAR): "$"}
_PRIVATE = re.compile("[\ue000-\uf8ff]")
_BEFORE_COMMENT = " \t\r\n" + _OPERATORS
# Allowed programs that some options make write, delete or show secrets: their rules look for those options, which a
# substitution's output could hold (and ssh's arguments run on the other host)
_OPTIONS_MATTER = {"find", "sed", "ps", "ssh"}
# An argument that may turn into another option than it reads as: `$UNSET-delete`, `-$X`, `{-delete,x}`, `${X:--delete}`
_HIDES_OPTION = re.compile(r"^(?:\$(?:\w+|\{\w+\}|[@*!]))+-|^-[^=]*\$|^(?:-+\w*)?\{[^}]*,|\$\{(?!\w+\})")
_MAX_NESTING = 8


def _take_substitutions(text: str, start: int = 0, depth: int = 0,
                        inside: bool = False) -> tuple[str, list[str], int] | None:
    """
    The text with SUBSTITUTED in place of each $(...) and backticks, the commands inside those, and where it
    stopped: the end or, `inside` a $(...), its closing parenthesis. None when it can't be read for certain
    (unclosed, a comment, $'...', ${x:-...}, arithmetic, a subshell), so the command asks.
    """
    if depth > _MAX_NESTING:
        return None
    out: list[str] = []
    inner: list[str] = []
    quoted = False    # in double quotes, where substitutions still run
    i, n = start, len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            if text[i + 1:i + 2] in ("", "\n"):
                return None
            out.append(text[i:i + 2])
            i += 2
        elif c == "'" and not quoted:
            end = text.find("'", i + 1)
            if end == -1:
                return None
            out.append(text[i:end + 1])
            i = end + 1
        elif c == "`":
            m = re.compile(r"`((?:[^`\\]|\\.)*)`", re.DOTALL).match(text, i)
            if not m or (quoted and '\\"' in m.group(1)):
                return None
            contents = re.sub(r"\\([$`\\])", r"\1", m.group(1))
            if _take_substitutions(contents, 0, depth + 1) is None:
                return None
            inner.append(contents)
            out.append(SUBSTITUTED)
            i = m.end()
        elif text.startswith("$(", i):
            found = _take_substitutions(text, i + 2, depth + 1, inside=True)
            if found is None:
                return None
            inner.append(text[i + 2:found[2]])
            out.append(SUBSTITUTED)
            i = found[2] + 1
        elif text.startswith("$[", i) or (not quoted and text.startswith("$'", i)) or (
                text.startswith("${", i) and not re.compile(r"\$\{\w+\}").match(text, i)):
            return None
        elif c == "#" and not quoted and (i == start or text[i - 1] in " \t\r\n;&|()"):
            return None
        elif inside and not quoted and c == ")":
            return "".join(out), inner, i
        elif inside and not quoted and c == "(":
            return None
        else:
            if c == '"':
                quoted = not quoted
            out.append(c)
            i += 1
    return None if quoted or inside else ("".join(out), inner, n)


# What a variable may hold where it's used: every text it's set to ("" when it may not be set), or None for any text
Known = Mapping[str, set[str] | None]


def _split(command: str, outer: Known | None = None) -> tuple[list[list[str]], list[str], Known] | None:
    """
    A command's parts, as _parse gives them, the commands in its substitutions, and what the variables hold in those;
    None if it can't be read. `outer` is for a command in a substitution: the variables of the one around it.
    """
    cleaned = _prepare(command)
    if cleaned is None:
        return None
    inner: list[str] = []
    if "`" in cleaned or "$(" in cleaned:
        # Quotes nest in a substitution, which finding here-documents doesn't follow
        found = None if "<<" in command else _take_substitutions(cleaned)
        if found is None:
            return None
        cleaned, inner, _ = found
        marks = iter([SUBSTITUTED + TEMP_FOLDER if _MAKES_TEMP_FOLDER.fullmatch(part)
                      else "$PWD" if part.strip() == "pwd"
                      else _LISTED if _lists_names(part) else SUBSTITUTED for part in inner])
        cleaned = re.sub(SUBSTITUTED, lambda mark: next(marks), cleaned)
    parsed = _parse(cleaned, outer=outer)
    if parsed is None:
        return None
    segments, known = parsed
    # A file a substitution redirects to is in the folder the command is in by then
    if any(re.search("[<>]", _prepare(part) or ">") for part in inner) and not _stays_inside(segments):
        return None
    return segments, inner, known


# The git commands that print names, with the options they may have for that
_NAMES_PRINTED = {
    "diff": r"--name-only|--cached|--staged|--merge-base|--diff-filter=\w+",
    "ls-files": r"-[cmo]|--cached|--modified|--others|--exclude-standard",
    "merge-base": r"--all", "describe": r"--tags|--always|--abbrev=\d+", "branch": r"--show-current",
    "rev-parse": r"--short|--abbrev-ref|--verify", "log": r"--(?:format|pretty)=(?:format:)?%[hH]|-\d+|-n",
}
_NAMES_ONLY = {"diff": "--name-only", "branch": "--show-current", "log": "%"}
_NAME_FILTERS = {"grep": r"-[viEFw]+", "head": r"-\d+|-n", "tail": r"-\d+|-n", "sort": r"-u", "uniq": r"(?!)"}


def _lists_names(command: str) -> bool:
    """
    Whether a command prints only names of files, commits or branches, so none of its output is an option: one of git's
    commands for that, through nothing but filters that leave out whole lines.
    """
    lexed = _lex(_prepare(command) or "", files=True)
    if not lexed or not lexed[0] or lexed[1]:
        return False
    first, *filters = lexed[0]
    if any(re.search(rf"^[*?\[]|\{{|[${_QUOTED_DOLLAR}](?=[\w{{@*!?#$-])|[{SUBSTITUTED}`]", word)
           for part in lexed[0] for word in part.words):
        return False    # a variable or pattern could add options to these
    sub, args = first.words[1] if len(first.words) > 1 else "", first.words[2:]
    options = [a for a in args if a.startswith("-") and a != "--"]
    if (first.words[0] != "git" or sub not in _NAMES_PRINTED
            or not all(re.fullmatch(_NAMES_PRINTED[sub], a) for a in options)
            or not any(_NAMES_ONLY.get(sub, "") in a for a in [*options, ""])):
        return False
    for before, (program, *rest), _ in filters:
        words = [a for a in rest if not a.startswith("-")]
        if before != "|" or program not in _NAME_FILTERS or not all(
                re.fullmatch(_NAME_FILTERS[program], a) for a in rest if a.startswith("-")):
            return False
        # Anything more is a file, whose text it would print
        if (len(words) != 1 or re.search(r"[*?\[]", words[0])) if program == "grep" else (
                len(words) != rest.count("-n") or not all(map(str.isdigit, words))):
            return False
    return True


def _redirect_target_ok(target: str, writing: bool) -> bool:
    """
    A redirect target that is /dev/null or a plain path inside the workspace (never .git or .modulus), or, to read
    from, one that's read like it (what git ignores in the checkout a worktree was made from).
    """
    if target == "/dev/null":
        return True
    if not target or any(c in target for c in "$`*?[~{\\" + SUBSTITUTED) or target.startswith(("-", "!")):
        return False
    try:
        root = workspace().resolve()
        resolved = _no_circle(_no_circle(root / target).resolve())
        if not writing and readable_outside(resolved):
            return True
        inside = resolved.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return False
    return not (writing and (".modulus" in map(str.casefold, inside.parts) or decides_what_runs(resolved)))


def _mark_quoted(text: str) -> str | None:
    """
    The text with what quotes or a backslash make plain text marked (see _AS_TEXT), continued lines joined as the shell
    does, and the 2 of `2>` left out. None where shlex would find other words than the shell: an unclosed quote, a
    comment with a quote, operator or setting in it, $'...', and $[...], which also runs what its variables hold.
    """
    out: list[str] = []
    quoted = False
    whole = True    # nothing in this word was quoted so far: only then can it set a variable
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            if i + 1 == n:
                return None
            if text[i + 1] != "\n":
                out.append(c + text[i + 1].translate(_AS_TEXT))
                whole = False
            i += 2
            continue
        if c == "'" and not quoted:
            end = text.find("'", i + 1)
            if end == -1:
                return None
            out.append(text[i:end + 1].translate(_AS_TEXT))
            whole = False
            i = end + 1
            continue
        if text.startswith("$[", i) or (not quoted and text.startswith(("$'", '$"'), i)):
            return None
        if c == "#" and not quoted and (i == 0 or text[i - 1] in _BEFORE_COMMENT) and re.search(
                r"['\"\\`;&|<>()=]", text[i:].partition("\n")[0]):
            return None
        if c == '"':
            quoted, whole = not quoted, False
        elif not quoted and c in _BEFORE_COMMENT:
            whole = True
            if c in "<>":
                digits = len(list(itertools.takewhile(str.isdigit, reversed(out))))
                if digits and (digits == len(out) or out[-digits - 1] in _BEFORE_COMMENT):
                    del out[-digits:]
        if quoted:
            out.append(_QUOTED_DOLLAR if c == "$" else c.translate(_AS_TEXT))
        else:
            out.append(c if whole or c != "=" else c.translate(_AS_TEXT))
        i += 1
    return None if quoted else "".join(out)


class _Part(NamedTuple):
    """A command between two separators: the one before it (";" for a line break too) and the loops it's in."""
    before: str
    words: list[str]
    loops: tuple[int, ...] = ()


def _lex(command: str, files: bool) -> tuple[list[_Part], list[bool]] | None:
    """
    The command's parts, with marks for quoted operators still in them, and for each redirect other than /dev/null
    whether it writes the file. None when it can't be split, or a redirect or operator needs asking.
    """
    marked = _mark_quoted(command)
    if marked is None:
        return None
    try:
        lexer = shlex.shlex(marked, posix=True, punctuation_chars=_OPERATORS)
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        lexer.commenters = ""    # else a comment takes its line break with it, and hides the next command
        tokens = list(lexer)
    except ValueError:
        return None
    parts = [_Part(";", [])]
    redirects: list[bool] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        i += 1
        words = parts[-1].words
        if not token or token.strip(_OPERATORS):
            words.append(token)
            continue
        # Punctuation runs together into one token: ";\n", "&&\n\n"
        operator = token.replace("\n", "")
        if token in (">", ">>", "<"):
            target = tokens[i].translate(_FROM_TEXT) if i < len(tokens) else ""
            if not (_redirect_target_ok(target, token != "<") if files else target == "/dev/null"):
                return None
            if target != "/dev/null":
                redirects.append(token != "<")
        elif token == ">&" and i < len(tokens) and (tokens[i].isdigit() or tokens[i] == "-"):
            pass    # to another of its own outputs: echo x >&2
        elif operator in SEPARATORS or not operator:
            before = operator.replace(";;", ";") or ";"
            if words:
                parts.append(_Part(before, []))
            elif parts[-1].before == ";":    # a line break after && ends nothing
                parts[-1] = _Part(before, [])
            continue
        else:
            return None
        i += 1
    return [part for part in parts if part.words], redirects


@dataclass(frozen=True)
class _Set:
    """Where a variable gets a value: the part's number, the text (None: any) and, for a `for`, its loop."""
    name: str
    value: str | None
    at: int
    loop: int | None = None


# What a loop runs over: plain words, and patterns whose matches can't start with a -
_LOOP_WORD = re.compile(r"[\w./+:@,%=~-]+|[\w./~][\w./+:@,%=*?~-]*")


# Variables the shell itself fills in, whatever a command sets them to
_SHELL_FILLS_IN = re.compile(r"_|BASH\w*|FUNCNAME|GROUPS|DIRSTACK|PIPESTATUS|RANDOM|SRANDOM|SECONDS|LINENO|EPOCH\w*|"
                             r"E?UID|PPID|HISTCMD|OPTARG|OPTIND|SHLVL|HOSTNAME|HOSTTYPE|MACHTYPE|OSTYPE")


def _settable(name: str) -> bool:
    """Whether a loop may set this variable: one that no program or shell (zsh's `path` is PATH) takes notice of."""
    return bool(re.fullmatch(r"[A-Za-z_]\w*", name)) and not _SHELL_FILLS_IN.fullmatch(name) and name not in (
        os.environ.keys() | SHELL_BEHAVIOR_VARS | SAFE_ENV | {"path", "cdpath", "fpath"}) and not (
        name.isupper() and (_CHANGES_PROGRAMS.fullmatch(name) or _REACHES_PROGRAMS.fullmatch(name)))


def _read_names(words: list[str]) -> list[str] | None:
    """The variables a `read` in a loop's condition sets (`IFS= read -r line`), or None when it's anything else."""
    if words[0].startswith("IFS=") and not re.search(rf"[${_QUOTED_DOLLAR}{SUBSTITUTED}]", words[0]):
        words = words[1:]
    if words[:1] != ["read"]:
        return None
    names = words[1:]
    while names and names[0] in ("-r", "-d"):
        names = names[1 if names[0] == "-r" else 2:]
    return names if names and all(map(_settable, names)) else None


def _unloop(parts: list[_Part]) -> tuple[list[_Part], list[_Set]] | None:
    """
    The parts with `for`, `while` and `until` loops taken apart: only the commands in them are left, each with its
    loops, and what the loops set. A part that was only the loop's own words is left empty, so the separators stay in
    place. None for a loop that isn't written the usual way, and so is asked about as it is.
    """
    found: list[_Part] = []
    sets: list[_Set] = []
    open_loops: list[tuple[int, str, bool]] = []    # its number, for or while, and whether its `do` came
    numbers = itertools.count(1)
    for at, part in enumerate(parts):
        words = part.words
        while words:
            number, kind, body = open_loops[-1] if open_loops else (0, "", False)
            first = words is part.words
            if kind == "for" and not body and words[0] != "do":
                return None
            if words[0] in ("while", "until"):
                open_loops.append((next(numbers), "while", False))
                words = words[1:]
            elif words[0] == "for":
                if len(words) < 3 or words[2] != "in" or not _settable(words[1]):
                    return None
                open_loops.append((next(numbers), "for", False))
                known = all(word == _LISTED or _LOOP_WORD.fullmatch(word) for word in words[3:])
                sets += [_Set(words[1], word, at, open_loops[-1][0]) for word in (words[3:] if known else [None])]
                words = []
            elif words[0] == "do":
                if not kind or body or not first or part.before != ";":
                    return None
                open_loops[-1] = (number, kind, True)
                words = words[1:]
            elif words[0] == "done":
                if not body or not first or part.before != ";" or len(words) > 1:
                    return None
                open_loops.pop()
                words = []
            else:
                if kind == "while" and not body and (names := _read_names(words)):
                    sets += [_Set(name, None, at) for name in names]
                    words = []
                elif words in (["break"], ["continue"]) and any(loop[2] for loop in open_loops):
                    words = []
                break
        found.append(_Part(part.before, words, tuple(loop[0] for loop in open_loops)))
    return None if open_loops else (found, sets)


def _stays_inside(segments: list[list[str]]) -> bool:
    """Whether every `cd` goes to a folder of the workspace, so a redirect after it is still to a file in there."""
    return all(len(words) == 2 and ".." not in Path(words[1]).parts and _redirect_target_ok(words[1], writing=True)
               for words in map(_unwrapped, segments) if words and words[0] in ("cd", "pushd", "popd", "builtin"))


def _literal_settings(words: list[str], at: int) -> list[_Set] | None:
    """What a part that only sets variables sets, or None when it has to be asked about as it is."""
    sets = []
    for word in words:
        name, _, value = word.partition("=")
        literal = re.fullmatch(rf"[\w./+{_LISTED}{TEMP_FOLDER}-]+", value)
        # Shell-only variables change how later commands run, and one the environment has (PATH, ...) how programs do
        if name not in SAFE_ENV and (name in SHELL_BEHAVIOR_VARS or name in os.environ or not literal
                                     or _SHELL_FILLS_IN.fullmatch(name)):
            return None
        if name in _LOADS_CODE and name in os.environ:
            return None    # programs get it already, so they get the new value too
        # A folder of its own and a list of names keep their marks: the text isn't known, but what it is
        unknown = not literal or (SUBSTITUTED in value and value not in (SUBSTITUTED + TEMP_FOLDER, _LISTED))
        sets.append(_Set(name, None if unknown else value, at))
    return sets


# Shell commands that can set a variable in a way that isn't followed here
_SETS_VARIABLES = _EXPORTS | {"read", "printf", "eval", "source", ".", "let", "mapfile", "readarray", "getopts", "unset",
                              "set", "shopt", "alias", "trap", "hash", "enable", "command", "builtin", "select"}
_VARIABLE = re.compile(rf"[${_QUOTED_DOLLAR}](?:(\w+)|\{{(\w+)\}})")
_MAKES_TEMP_FOLDER = re.compile(r"\s*mktemp\s+-d(?:\s+-t\s+[A-Za-z0-9_][\w.-]*)?\s*")
# More ways to fill in a part's variables than this, and they count as any text
_MAX_WAYS = 64


def _sets_variables(words: list[str]) -> bool:
    words = _unwrapped(words)
    return bool(words) and os.path.basename(words[0]) in _SETS_VARIABLES


def _formats_files(words: list[str]) -> bool:
    """`go fmt` and the like: they run without asking by themselves, but a loop that writes files asks."""
    words = _unwrapped(words)
    return bool(words) and os.path.basename(words[0]) in ("go", "cargo", "npm") and "fmt" in words[1:]


def _surely_set(at: int, loops: tuple[int, ...], sets: list[_Set], parts: list[_Part]) -> bool:
    """Whether a variable is certain to be set where part `at` uses it: `false && X=ls; $X rm y` runs `rm y`."""
    for one in sets:
        if one.loop is not None:
            if one.loop in loops:
                return True
        elif one.at < at:
            before, _, inside = parts[one.at]
            after = [part.before for part in parts[one.at + 1:at + 1]]
            if before == ";" and after[0] != "|" and not inside:
                return True
            if before in (";", "&&") and set(after) == {"&&"}:
                return True
    return False


def _parse(command: str, files: bool = True, outer: Known | None = None) -> tuple[list[list[str]], Known] | None:
    """
    The commands a command runs, as tokens, and what its variables may hold. It's split at &&, ||, ;, | and line
    breaks (inside quotes, as in a commit message's body, those are text), and loops are taken apart. None when it
    can't be read, or has a redirect to or from anywhere but /dev/null or a file in the workspace.
    A part that only sets a variable to a literal value is dropped, and a part that uses the variable is given once with
    each value it may have there. A variable that can hold any text (from a substitution or a file) stays, marked
    SUBSTITUTED. Without `files` the command runs on another host: only /dev/null can be redirected to, and loops
    stay as they are.
    """
    lexed = _lex(command, files)
    if lexed is None:
        return None
    parts, redirects = lexed
    sets: list[_Set] = []
    if files and (unlooped := _unloop(parts)):
        parts, sets = unlooped
    if any(part.loops for part in parts) and any(redirects):
        return None

    written: Counter[str] = Counter()    # how often each variable is set in a way that's understood
    left: list[tuple[int, _Part]] = []
    settled = True
    for at, part in enumerate(parts):
        settings = list(itertools.takewhile(ASSIGNMENT.match, part.words))
        written.update(setting.partition("=")[0] for setting in settings)
        rest = part.words[len(settings):]
        if settings and not rest and (literal := _literal_settings(settings, at)) is not None:
            sets += literal
        elif part.words:
            left.append((at, part))
            settled = settled and not _sets_variables(rest)

    by_name: dict[str, list[_Set]] = {}
    for one in sets:
        by_name.setdefault(one.name, []).append(one)
    known: dict[str, set[str] | None] = {name: None if values is None else {*values, ""}
                                         for name, values in (outer or {}).items()}
    folders = set()
    for name, its in by_name.items():
        # Set in any other way too (`${X:=...}`, `X+=...`, `export X=...`), it can hold anything
        others = re.findall(rf"(?<![\w$-]){name}(?:\[[^\]]*\])?[:+]?=", command)
        values = {one.value for one in its}
        understood = settled and len(others) == written[name]
        if understood and values == {SUBSTITUTED + TEMP_FOLDER} and len(its) == 1 and name not in known:
            folders.add(name)
        plain = {value for value in values if value == _LISTED or (value and SUBSTITUTED not in value)}
        around = known.get(name, set())
        known[name] = plain | around if understood and len(plain) == len(values) and around is not None else None
    # What ${a[x]} and ${a:x} make of any text can run commands
    if (SUBSTITUTED in command or any(texts is None or _LISTED in texts for texts in known.values())) and any(
            re.search(rf"[${_QUOTED_DOLLAR}]\{{(?!\w+\}})", word) for _, part in left for word in part.words):
        return None

    segments: list[list[str]] = []
    for at, part in left:
        words = _own_folders_deleted(part.words, folders) or part.words
        used = {a or b for word in words for a, b in _VARIABLE.findall(word)} & known.keys()
        may_be: dict[str, list[str]] = {}
        for name in sorted(used):
            texts = known[name]
            if texts is not None:
                sure = _surely_set(at, part.loops, by_name.get(name, []), parts)
                may_be[name] = sorted(texts if sure else {*texts, ""})
        if math.prod(map(len, may_be.values())) > _MAX_WAYS:
            may_be = {}
        for way in itertools.product(*may_be.values()):
            segment = _filled_in(words, dict(zip(may_be, way, strict=True)), used)
            if part.loops and _formats_files(segment):
                return None
            if segment and segment not in segments:
                segments.append(segment)
    if (redirects and not _stays_inside(segments)) or (settled and any(map(_sets_variables, segments))):
        return None    # the last: a program named by a variable, so what's known about the others may be wrong
    return segments, known


def _own_folders_deleted(words: list[str], folders: set[str]) -> list[str] | None:
    """An `rm -rf "$d"` of nothing but folders this command made, with TEMP_FOLDER for each; else None."""
    if words[0] != "rm" or not re.fullmatch(r"(?:/[\w./+-]*)?", os.environ.get("TMPDIR", "")):
        return None    # a space or pattern in the folder's path would make an unquoted $d more than one
    flags = list(itertools.takewhile(re.compile(r"-[rRf]+").fullmatch, words[1:]))
    targets = [_VARIABLE.fullmatch(word) for word in words[1 + len(flags):]]
    if not targets or not all(target and (target[1] or target[2]) in folders for target in targets):
        return None
    return ["rm", *flags, *[TEMP_FOLDER] * len(targets)]


def _filled_in(words: list[str], values: dict[str, str], used: set[str]) -> list[str]:
    """A part's words with these values for its variables, and SUBSTITUTED after a word with one of the other `used`."""
    filled = []
    for word in words:
        names = {a or b for a, b in _VARIABLE.findall(word)}
        text = _VARIABLE.sub(lambda m: values.get(m[1] or m[2], m[0]), word)
        # Outside quotes, a file a pattern finds (`a -delete`) can be more than one word
        splits = any(m[0][0] == "$" and re.search(r"[*?]", values.get(m[1] or m[2], ""))
                     for m in _VARIABLE.finditer(word))
        if splits or (names & used) - values.keys():
            text += SUBSTITUTED
        if text.startswith("PATH="):
            text = text.replace(chr(_AS_TEXT[ord("$")]), "\\$")    # '$PATH' in single quotes isn't the variable
        if text or not names:    # an unquoted variable without a value is no word at all
            filled.append(text.translate(_FROM_TEXT))
    return filled


def _segments(command: str, files: bool = True) -> list[list[str]] | None:
    """The commands a command without substitutions runs (see _parse)."""
    parsed = _parse(command, files)
    return None if parsed is None else parsed[0]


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


# Allowed programs that run code of the folder they work in, or programs that its settings name: tests and builds, and
# git (core.fsmonitor)
_RUNS_FOLDERS_CODE = {"git", "pytest", "mypy", "python", "python3", "npm", "npx", "tsc", "eslint", "pyright", "go", "cargo", "uv",
                      "modulus"}
# A command that begins with a `cd` and goes on in that folder
_BEGINS_WITH_CD = re.compile(r"\s*cd\s+[^\s;&|()<>]+\s*(?:&&|;|\n)")
# Text whose value isn't there to read: a variable, a substitution, a brace list
_UNREAD = re.compile(rf"\$[\w{{(@*]|`|\{{[^}}]*,|{SUBSTITUTED}")
# Links that lead back up give a folder ever more names
_MOST_FOLDERS = 100
_PWD = re.compile(r"\$PWD\b|\$\{PWD\}")
_GLOB = re.compile(r"[*?\[]")


def _no_circle(path: Path) -> Path:
    """The path itself. Raises OSError when links in it go in a circle: from Python 3.13 on, Path.resolve() doesn't."""
    try:
        path.stat()
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise
    return path


def _inside(path: Path) -> bool:
    """Whether a path is in the workspace or the checkout it came from."""
    try:
        path = _no_circle(_no_circle(path).resolve())
        if path != path.resolve():
            return False    # resolve() can leave the links after a circle as they are: nowhere/../circle/../link
    except (OSError, RuntimeError, ValueError):
        return False    # links in a circle, or a name that's too long
    return any(path == root or root in path.parents for root in {_folder(), _permission_workspace()})


def _folders(command: str, segments: list[list[str]], start: Collection[Path] | None = ()) -> set[Path] | None:
    """
    The folders a command's parts may run in, all of them in the workspace or the checkout it came from: `start` (the
    workspace when it's empty) and where each `cd` leads. None when one may lead elsewhere, or can't be told.
    """
    if start is None:
        return None
    folders = set(start) or {_folder()}
    targets: list[str] = []
    for words in map(_unwrapped, segments):
        if words and words[0] in ("cd", "pushd", "popd", "builtin"):
            args = [_PWD.sub(".", word) for word in words[1:] if word not in ("-P", "-L", "--")]
            if words[0] != "cd" or len(args) != 1 or args[0].startswith("-") or _GLOB.search(args[0]) or (
                    _UNREAD.search(args[0]) or "CDPATH" in os.environ):
                return None
            targets.append(os.path.expanduser(args[0]))
    # A loop goes through its parts again, and a part written twice is in `segments` once
    plain = re.sub(r"[\\'\"]", "", command)
    again = re.search(r"\b(?:for|while|until)\b", plain) or len(re.findall(r"\bcd\b", plain)) > len(targets)
    # In a link's folder, `cd ..` goes to where the link is, and `cd -P ..` (or `set -P`) to above where it leads
    goes_up = any(".." in target for target in targets)
    before: set[Path] = set()
    while targets and folders != before:
        rerun, before = bool(before), set(folders)
        for i, target in enumerate(targets):
            led = {folder / target for folder in folders}
            if goes_up:
                led |= {Path(os.path.normpath(path)) for path in led}
            if len(led) > _MOST_FOLDERS or not all(map(_inside, led)):
                return None
            led = {path.resolve() for path in led} | {path for path in led if goes_up and ".." not in path.parts}
            there = set(filter(os.path.isdir, led))
            if not rerun and i == 0 and there == led and _BEGINS_WITH_CD.match(command):
                folders = led
            else:
                folders = folders | (there if rerun else led)
        if not again:
            break
    return folders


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


SYSTEM_DIRS = {
    "/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/opt", "/proc", "/root",
    "/sbin", "/sys", "/usr", "/var", "/System", "/Library", "/Applications", "/Users", "/home",
}
_FORK_BOMB = re.compile(r":\s*\(\s*\)\s*\{.*:\s*\|\s*:.*\}\s*;")
_RAW_DEVICE_WRITE = re.compile(r">\s*/dev/(sd|hd|nvme|disk|vd|xvd|mmcblk)[a-z0-9]*")
# A shell that reads its commands from a here-document
_SHELL_READS_HEREDOC = re.compile(r"\b(?:ba|z|da|k|c|tc)?sh\b[^\n]*<<")
_PIPE_TO_SHELL = re.compile(r"\b(curl|wget)\b[^|]*\|\s*(sudo\s+)?(ba|z|da|k|c)?sh\b")


# Programs that run the command after them: their one-letter options that take a value, and their long ones
_WRAPPERS: dict[str, tuple[str, set[str]]] = {
    "sudo": ("ugCDRThprtU", {"--user", "--group", "--close-from", "--chdir", "--chroot", "--command-timeout", "--host",
                             "--prompt", "--role", "--type", "--other-user"}),
    "doas": ("uC", set()),
    "env": ("uCSP", {"--unset", "--chdir", "--split-string"}),
    "xargs": ("nILPsEdaJRS", {"--max-args", "--max-procs", "--max-chars", "--delimiter", "--arg-file",
                              "--process-slot-var"}),
    "timeout": ("sk", {"--signal", "--kill-after"}),
    "nice": ("n", {"--adjustment"}),
    "time": ("of", {"--output", "--format"}),
    "stdbuf": ("ioe", {"--input", "--output", "--error"}),
    "exec": ("a", set()),
    "command": ("", set()), "nohup": ("", set()), "setsid": ("", set()),
}
# Shell words a command can follow in the same segment
_SHELL_KEYWORDS = {"do", "then", "else", "elif", "if", "while", "until", "{", "!"}
# The last four are zsh's, which a terminal pane may run
_REDIRECT_OPS = {">", ">>", ">|", "&>", "&>>", ">&", "<", "<<", "<<<", "<>", ">>|", "&>|", "&>>|", ">&|"}
_OPERATOR = re.compile(r"(?:&>>|&>|>&|>>|>)\|?|<<<|<<|<>|<|&&|\|\||;;|[();|&\n]")
_SUBSHELL_CMD = re.compile(r"\$\(([^()]+)\)|`([^`]+)`")


def _dangerous_delete_target(target: str) -> str | None:
    """Why deleting `target` is dangerous, or None when it looks like an ordinary path."""
    raw = target.strip()
    if not raw:
        return None
    if raw in ("/", "/*"):
        return "deletes the filesystem root"
    if raw in ("~", "~/*", "$HOME", "${HOME}", "$HOME/*", "${HOME}/*") or raw.startswith(("~/", "$HOME/", "${HOME}/")) and raw.rstrip("/") in ("~", "$HOME", "${HOME}"):
        return "deletes the home directory"
    if raw in ("$PWD", "${PWD}", "$PWD/*", "${PWD}/*"):
        return "deletes the current workspace or parent directory"
    trimmed = raw.rstrip("/")
    if trimmed in SYSTEM_DIRS or (trimmed.endswith("/*") and trimmed[:-2] in SYSTEM_DIRS):
        return f"deletes system directory {raw}"
    parts = Path(trimmed).parts
    if ".git" in parts:
        return "deletes git history (.git)"
    if raw in (".", "./", "*", "./*", "..", "../", "../*"):
        return "deletes the current workspace or parent directory"
    candidate = trimmed[:-2] if trimmed.endswith("/*") else trimmed
    if candidate and not any(c in candidate for c in ("$", "*", "?", "`")):
        try:
            resolved = (workspace() / os.path.expanduser(candidate)).resolve()
            roots = {workspace(), _permission_workspace()}
            for root in roots:
                if resolved == root or resolved in root.parents:
                    return "deletes the current workspace or a parent directory"
        except OSError:
            pass
    return None


def _split_for_danger(command: str, redirects: bool = False) -> list[list[str]]:
    """
    Split a command into segments for danger inspection, handling subshells, &, and redirects. With `redirects`, their
    operators and files stay among the words.
    """
    cleaned = command.replace("2>&1", " ").replace("2>/dev/null", " ")
    try:
        lexer = shlex.shlex(cleaned, posix=True, punctuation_chars="();<>|&\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        lexer.commenters = ""    # else a comment takes its line break with it, and hides the next command
        # Operators that follow each other come as one token: the `);` in `(cd x); rm y`
        tokens = [part for token in lexer for part in (
            _OPERATOR.findall(token) if token and not token.strip(_OPERATORS) else [token])]
    except ValueError:
        out: list[list[str]] = []
        for chunk in re.split(r"&&|\|\||[;|&()\n]", cleaned):
            toks = chunk.split()
            if toks:
                out.append(toks)
        return out

    segments: list[list[str]] = [[]]
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        stripped_nl = tok.replace("\n", "")
        if "\n" in tok and (stripped_nl in SEPARATORS or stripped_nl in {"&", "(", ")"} or not stripped_nl):
            segments.append([])
            i += 1
            continue
        if tok in SEPARATORS or tok in {"&", "(", ")"}:
            segments.append([])
            i += 1
            continue
        if tok in _REDIRECT_OPS:
            if segments[-1] and segments[-1][-1].isdigit():
                segments[-1].pop()
            if tokens[i + 1:i + 2] == ["("]:
                i += 1    # >(tee x) runs a command, which is a segment of its own
                continue
            if tokens[i + 1:i + 2] == ["!"]:
                del tokens[i + 1]    # zsh's `>! file`, also written `>!file`
            elif i + 1 < len(tokens):
                tokens[i + 1] = tokens[i + 1].removeprefix("!")
            if redirects:
                segments[-1] += tokens[i:i + 2]
            i += 2  # skip operator and its target
            continue
        segments[-1].append(tok)
        i += 1
    return [s for s in segments if s]


def _unwrapped(tokens: list[str]) -> list[str]:
    """The command a segment really runs, without settings, shell keywords and wrappers (sudo -u x, timeout 60)."""
    while tokens:
        name = os.path.basename(tokens[0])
        if ASSIGNMENT.match(tokens[0]) or name in _SHELL_KEYWORDS:
            tokens = tokens[1:]
            continue
        if name not in _WRAPPERS:
            break
        letters, words = _WRAPPERS[name]
        tokens = tokens[1:]
        while tokens and tokens[0].startswith("-"):
            flag, tokens = tokens[0], tokens[1:]
            if flag == "--":
                break
            if name == "command" and flag in ("-v", "-V"):
                return []    # only says where a program is
            option, value = flag, None
            if flag.startswith("--"):
                option, _, joined = flag.partition("=")
                takes, value = option in words, joined or None
            else:
                # In a group (-nu www) the first letter that takes a value takes the rest of it, or the next word
                at = next((i for i, c in enumerate(flag) if i and c in letters), None)
                takes = at is not None
                if at is not None:
                    option, value = "-" + flag[at], flag[at + 1:] or None
            if takes and value is None:
                value, tokens = (tokens[0], tokens[1:]) if tokens else ("", [])
            if name == "env" and option in ("-S", "--split-string") and value:
                try:
                    tokens = shlex.split(value) + tokens
                except ValueError:
                    tokens = value.split() + tokens
                break
        if name == "timeout":
            tokens = tokens[1:]    # how long
    return tokens


def _segment_dangerous_reason(tokens: list[str], _depth: int = 0) -> str | None:
    """Why a single command segment is dangerous, or None."""
    if _depth > 4:
        return None
    tokens = _unwrapped(tokens)
    if not tokens:
        return None
    program = os.path.basename(tokens[0])
    args = tokens[1:]

    if program == "eval" and args:
        return dangerous_reason(" ".join(args), _depth=_depth + 1)

    if program in SHELLS:
        for i, a in enumerate(args):
            if _has_short_flag(a, "c") and i + 1 < len(args):
                reason = dangerous_reason(args[i + 1], _depth=_depth + 1)
                if reason:
                    return reason
                break

    if program == "ssh":
        host, remote, _ = _ssh_parts(args)
        reason = dangerous_reason(remote, _depth=_depth + 1)
        return f"on {host or 'another host'}: {reason}" if reason else None

    if program in ("rm", "shred", "unlink", "rmdir"):
        targets: list[str] = []
        after_dd = False
        for a in args:
            if after_dd:
                targets.append(a)
            elif a == "--":
                after_dd = True
            elif not a.startswith("-"):
                targets.append(a)
        for target in targets:
            reason = _dangerous_delete_target(target)
            if reason:
                return reason

    if program == "find" and ("-delete" in args or any(
        args[i] in ("-exec", "-execdir") and i + 1 < len(args) and os.path.basename(args[i + 1]) == "rm"
        for i in range(len(args))
    )):
        paths = []
        for a in args:
            if a.startswith("-") or a in ("(", "!"):
                break
            paths.append(a)
        for p in (paths or ["."]):
            reason = _dangerous_delete_target(p)
            if reason:
                return f"recursively deletes files ({reason})"

    if program == "git":
        i = 0
        while i < len(args) and args[i].startswith("-"):
            if args[i] in ("-C", "-c", "--git-dir", "--work-tree") and i + 1 < len(args):
                i += 2
            else:
                i += 1
        if i < len(args):
            sub, rest = args[i], args[i + 1:]
            if sub == "push" and any(a in ("-f", "--force") for a in rest):
                return "force-pushes git history"
            if sub == "reset" and "--hard" in rest:
                return "discards uncommitted changes (git reset --hard)"
            if sub == "clean" and any(
                a == "--force" or (a.startswith("-") and not a.startswith("--") and "f" in a[1:])
                for a in rest
            ):
                return "deletes untracked files (git clean -f)"
            if sub in ("checkout", "restore") and "." in rest:
                return f"discards all uncommitted changes (git {sub} .)"

    if program in ("chmod", "chown"):
        recursive = any(a == "--recursive" or (a.startswith("-") and not a.startswith("--") and "R" in a[1:]) for a in args)
        if recursive:
            for a in args:
                if not a.startswith("-"):
                    trimmed = a.rstrip("/")
                    if a in ("/", "/*", "~", "$HOME", "${HOME}") or trimmed in SYSTEM_DIRS:
                        return f"recursively changes permissions or ownership on {a}"

    if program == "dd" and any(a.startswith("of=/dev/") for a in args):
        return "writes directly to a device (dd)"

    if program == "mkfs" or program.startswith("mkfs.") or program in ("fdisk", "parted", "wipefs"):
        return f"modifies disk partitions or filesystems ({program})"

    if program == "diskutil" and args and args[0] in ("eraseDisk", "eraseVolume", "zeroDisk", "randomDisk", "partitionDisk"):
        return f"erases or repartitions a disk (diskutil {args[0]})"

    if program in ("shutdown", "reboot", "halt", "poweroff"):
        return f"shuts down or reboots the machine ({program})"

    return None


def dangerous_reason(command: str, _depth: int = 0) -> str | None:
    """
    Why `command` is considered dangerous, or None. Dangerous commands always require explicit one-time
    approval even when their program is allowed in permissions.toml or for the session.
    """
    if _depth > 4:
        return None
    # A here-document's body is the program's input; when it can't be read, the whole text is checked
    # A shell reading its commands from the body runs it, so then the original text is scanned
    stripped = _strip_heredocs(command)
    if stripped and not _SHELL_READS_HEREDOC.search(command):
        command = stripped
    if _FORK_BOMB.search(command):
        return "looks like a fork bomb"
    if _RAW_DEVICE_WRITE.search(command):
        return "writes directly to a block device"
    if _PIPE_TO_SHELL.search(command):
        return "pipes a remote download directly into a shell"
    for match in _SUBSHELL_CMD.finditer(command):
        inner = match.group(1) or match.group(2)
        if inner:
            reason = dangerous_reason(inner, _depth=_depth + 1)
            if reason:
                return reason
    for segment in _split_for_danger(command):
        reason = _segment_dangerous_reason(segment, _depth=_depth)
        if reason:
            return reason
    return None


def _inner_commands(command: str) -> Iterator[tuple[list[str], str | None]]:
    """Every part of a command, with the ones it runs through ssh, a shell, sudo, xargs or $(...), and the ssh host."""
    def walk(text: str, host: str | None, depth: int) -> Iterator[tuple[list[str], str | None]]:
        if depth > 4:
            return
        for match in _SUBSHELL_CMD.finditer(text):
            yield from walk(match.group(1) or match.group(2), host, depth + 1)
        for tokens in _split_for_danger(_strip_heredocs(text) or text):
            tokens = _unwrapped(tokens)
            if not tokens:
                continue
            program, args = os.path.basename(tokens[0]), tokens[1:]
            yield [program, *args], host
            if program == "ssh":
                there, remote, _ = _ssh_parts(args)
                yield from walk(remote, there or "another host", depth + 1)
            elif program == "eval":
                yield from walk(" ".join(args), host, depth + 1)
            elif program in SHELLS:
                at = next((i for i, a in enumerate(args) if _has_short_flag(a, "c")), len(args))
                yield from walk(" ".join(args[at + 1:at + 2]), host, depth + 1)
    return walk(command, None, 0)


def destructive_reason(command: str) -> str | None:
    """
    What `command` deletes, stops or throws away, or None: its approval is marked destructive, so it stands out
    from the others. Wider than `dangerous_reason`: these may be allowed for good like any other command.
    """
    danger = dangerous_reason(command)
    if danger:
        return danger
    for (program, *args), host in _inner_commands(command):
        what = None
        words = [a for a in args if not a.startswith("-")]
        flags = "".join(a[1:] for a in args if a.startswith("-") and not a.startswith("--"))
        if program in ("rm", "rmdir", "unlink", "shred", "truncate"):
            what = f"deletes files ({program})"
        elif program == "find" and ("-delete" in args or {"rm", "unlink", "shred"} & {os.path.basename(a) for a in args}):
            what = "deletes files (find)"
        elif program in ("kill", "pkill", "killall") and not {"-l", "-0"} & set(args):
            what = f"stops running processes ({program})"
        elif program == "git" and words:
            sub = next((w for w in words if w in ("restore", "checkout", "reset", "clean", "stash", "branch", "push",
                                                  "worktree")), "")
            rest = words[words.index(sub) + 1:] if sub else []
            if sub == "restore" and not ("--staged" in args and "--worktree" not in args):
                what = "discards uncommitted changes (git restore)"
            elif sub == "checkout" and ("--" in args or "--force" in args or "f" in flags):
                what = "discards uncommitted changes (git checkout)"
            elif sub == "reset" and "--hard" in args:
                what = "discards uncommitted changes (git reset --hard)"
            elif sub == "clean" and ("--force" in args or "f" in flags):
                what = "deletes untracked files (git clean)"
            elif sub == "stash" and rest[:1] in (["drop"], ["clear"]):
                what = f"deletes stashed changes (git stash {rest[0]})"
            elif sub == "branch" and ("D" in flags or ("--delete" in args and "--force" in args)):
                what = "deletes a branch, merged or not (git branch -D)"
            elif sub == "worktree" and rest[:1] == ["remove"]:
                what = "deletes a worktree (git worktree remove)"
            elif sub == "push" and ("--delete" in args or any(a.startswith(("--force", "+", ":")) for a in args)):
                what = "deletes or overwrites pushed commits (git push)"
        if what:
            return f"on {host}: {what}" if host else what
    return None


def trap_reason(command: str) -> str | None:
    """
    Why a command would do something other than it looks like, with what to run instead, or None.
    `ssh host 'pkill -f "name"'`: the remote shell running it has "name" in its own command line, so it's
    stopped too and the connection drops (exit code 255) before the rest runs.
    """
    for (program, *args), host in _inner_commands(command):
        if program != "ssh":
            continue
        remote = _ssh_parts(args)[1]
        inner = [(p, a) for (p, *a), _ in _inner_commands(remote)]
        kills = any(p in ("kill", "pkill", "killall") for p, _ in inner)
        for name, rest in inner:
            if name not in ("pkill", "pgrep") or not kills or not any(
                    a == "--full" or _has_short_flag(a, "f") for a in rest):
                continue
            pattern = next((a for a in reversed(rest) if not a.startswith("-")), "")
            try:
                matches = bool(pattern) and re.search(pattern, remote) is not None
            except re.error:
                matches = False
            if matches:
                fixed = next((f"{pattern[:i]}[{c}]{pattern[i + 1:]}" for i, c in enumerate(pattern) if c.isalnum()), "")
                return (f"{name} -f {pattern!r} over ssh also matches the remote shell running this command (the "
                        f"pattern is in its command line), so it would end its own session"
                        + (f". Write the pattern so it doesn't match itself: {name} -f '{fixed}'" if fixed else ""))
    return None


# Programs that cut a command loose from the shell running it
_DETACHERS = {"nohup", "setsid", "disown"}
# A sleep this long or longer is waiting, not pacing a retry loop
LONG_SLEEP = 10
_LONE_AMPERSAND = re.compile(r"(?<![&>|])&(?![&>])")
_DURATION = re.compile(r"^(\d+(?:\.\d+)?)([smhd]?)$")


def _sleep_seconds(args: list[str]) -> float:
    """How long `sleep ARGS` waits, in seconds (GNU sleep adds up several durations); 0 when it can't tell."""
    total = 0.0
    for arg in args:
        m = _DURATION.match(arg)
        if not m:
            return 0.0
        total += float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
    return total


# The first line of a here-document that cat or tee writes to a file, and the file
_HEREDOC_WRITE = re.compile(r"^[^\n]*\b(?:cat|tee)\b[^\n]*<<[^\n]*$", re.MULTILINE)
_WRITE_TARGET = re.compile(r"(?:(?<![0-9&])>>?|\btee\s+(?:-a\s+)?)\s*(['\"]?)([^\s'\"<>;|&]+)\1")
# A Python program given on stdin that writes files
_REMOTE_COMMAND = re.compile(r"\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*(?:ssh|scp|rsync)\b")
_PYTHON_HEREDOC = re.compile(r"\bpython[0-9.]*\s+-\s*<<")
_PYTHON_WRITES = re.compile(r"\.write_(?:text|bytes)\(|\bopen\([^)\n]*,\s*['\"][wa]")
_EDIT_TOOLS = ("write_file (a new file, or all of one) or edit_file and multi_edit (part of one): they need no "
               "approval, show the change, and /undo can take it back, while a shell script that writes files "
               "asks each time and its edits can't be reviewed")


def _writes_workspace_files(command: str) -> bool:
    """Whether a command writes a workspace file with a here-document or a Python program on stdin."""
    if _REMOTE_COMMAND.match(command):
        return False    # the file is on the other machine
    for line in _HEREDOC_WRITE.findall(command):
        for _, target in _WRITE_TARGET.findall(line.split("<<", 1)[0] + " " + line.split("<<", 1)[1]):
            if target in ("/dev/null", "-") or target.startswith("&"):
                continue
            try:
                file = _resolve(target)
            except ValueError:
                continue
            if decides_what_runs(file):
                continue    # the file tools don't change it
            return True
    return bool(_PYTHON_HEREDOC.search(command) and _PYTHON_WRITES.search(command))


def workaround_reason(command: str, background: bool = False) -> str | None:
    """
    Why a command works around a tool made for the job, with the tool to use instead, or None.
    `nohup x &` (or `x &`, setsid) loses the output and the exit code and tells no one when it ends;
    `sleep 60` holds the turn while nothing happens. Both are what models reach for from shell habits, and
    run_command(background=true, notify=true) does each job better. `a & b & wait` runs jobs side by side
    and waits for them, so it's left alone, as is anything inside an ssh command (a remote job).
    """
    if _writes_workspace_files(command):
        return f"Write files in the workspace with {_EDIT_TOOLS}"
    text = _strip_heredocs(command) or command
    try:
        lexer = shlex.shlex(text, posix=True, punctuation_chars="();<>|&\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return None
    segments: list[list[str]] = [[]]
    detached = False
    for token in tokens:
        if token and all(c in ";|&\n()" for c in token):
            if _LONE_AMPERSAND.search(token):
                detached = True
            segments.append([])
        else:
            segments[-1].append(token)
    programs = []
    for segment in segments:
        words = [w for w in segment if not ASSIGNMENT.match(w) and w not in _SHELL_KEYWORDS]
        if words:
            programs.append((os.path.basename(words[0]), _unwrapped(segment)))
    if any(name == "wait" for name, _ in programs):
        detached = False
    if detached or any(name in _DETACHERS for name, _ in programs):
        how = ("with background=true, drop the nohup and the trailing &: the command itself should be what runs"
               if background else
               "run the command itself (without nohup or the trailing &) with run_command(background=true, "
               "notify=true)")
        return (f"nohup, setsid and a trailing & detach a command, so its output and exit code are lost and nothing "
                f"tells you when it ends. Instead, {how}: you get an id for read_process and stop_process, its "
                f"whole output is logged to a file, and this task is woken when it exits. To run several commands "
                f"at once and wait for all of them, end with `wait`")
    if not background:
        for _, words in programs:
            if words and os.path.basename(words[0]) == "sleep" and _sleep_seconds(words[1:]) >= LONG_SLEEP:
                return (f"`{' '.join(words)}` holds this turn while nothing happens. To wait for a command, start it "
                        f"with run_command(background=true, notify=true) and end your reply (you're woken when it "
                        f"exits), or call read_process(id, wait=60); to wake on a line of output, add "
                        f"notify_on=\"<regex>\"; to check on something later, schedule_wakeup(seconds, note). A "
                        f"sleep under {LONG_SLEEP}s (pacing a retry) is fine")
    return None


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
    to = _PWD.sub(".", to)
    return None if places is None or _UNREAD.search(to) else {place / os.path.expanduser(to) for place in places}


def _all_here(places: Collection[Path] | None) -> bool:
    """Whether these are surely all in the workspace itself (the checkout a worktree came from is another place)."""
    if places is None:
        return False
    try:
        root = _folder().resolve()
        return all(path == root or root in path.parents for path in (_no_circle(p).resolve() for p in places))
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
    text = command if _SHELL_READS_HEREDOC.search(command) else _strip_heredocs(command) or command
    text = text.replace("\\\n", "")
    # In single quotes, $(...) and backticks are only text
    found = _take_substitutions(text)
    if found:
        text, inner = found[:2]
        marks = iter([_LISTED if _lists_names(part) else SUBSTITUTED for part in inner])
        text = re.sub(SUBSTITUTED, lambda mark: next(marks, SUBSTITUTED), text)
    else:
        inner = [m.group(1) or m.group(2) for m in _SUBSHELL_CMD.finditer(text)]
    parts = _split_for_danger(text)
    folders = _folders(text, parts, start)
    # With what variables hold filled in too: `for c in push; do git $c; done`
    filled = _split(command)
    parts += [part for part in (filled[0] if filled else []) if part not in parts]

    def points(words: list[str]) -> bool:
        return any(m and m[2] != os.devnull and m[1] != "GIT_CONFIG_NOSYSTEM"
                   and (m[1].startswith(("GIT_CONFIG", "GIT_TEMPLATE")) or not _all_here(_led_to(folders, m[2])))
                   for m in map(_GIT_PLACES.fullmatch, words))
    set_in = [points(words) for words in parts]
    for i, part in enumerate(parts):
        words = _unwrapped(part)
        program, args = (os.path.basename(words[0]), words[1:]) if words else ("", [])
        if program == "eval":
            inner.append(" ".join(args))
        elif program in SHELLS:
            at = next((i for i, arg in enumerate(args) if _has_short_flag(arg, "c")), len(args))
            inner += args[at + 1:at + 2]
        elif program == "find":
            inner += [shlex.join(args[at + 1:]) for at, arg in enumerate(args) if arg in _RUNS_AFTER]
        elif program == "git":
            bare = list(itertools.dropwhile(_SHELL_KEYWORDS.__contains__, part))
            written = " ".join(["git", *args] if len(bare) == len(words) else bare)
            before = part[:max(0, len(part) - len(words))]
            if any(os.path.basename(word) == "xargs" for word in before):
                args = [*args, "$1"]    # what it reads can be an option
            places = None if any(word.startswith(("-C", "--chdir")) for word in before) else folders
            elsewhere = not _all_here(places)
            points_out = False
            while args and args[0].startswith("-"):
                option, given, value = args[0].partition("=")
                takes_next = option in _GIT_VALUES and not given
                value, args = ("".join(args[1:2]), args[2:]) if takes_next else (value, args[1:])
                if option in ("-C", "--git-dir", "--work-tree"):
                    led = _led_to(places, value)
                    points_out = points_out or not _all_here(led)
                    places = led if option == "-C" else places
                elif option in ("-c", "--config-env"):
                    points_out = points_out or bool(_REACHING_SETTINGS.match(value) or _UNREAD.match(value))
            if args[:2] == ["bisect", "run"]:
                inner.append(shlex.join(args[2:]))
            apart = pointed or any(set_in[:i] + set_in[i + 1:])
            yield _GitCall(args, written, elsewhere, points_out or apart or set_in[i], apart)
    for part in inner:
        yield from _git_calls(part, depth + 1, folders, pointed or any(set_in))


def _in_flow_worktree() -> bool:
    from modulus.core.resources.agent import ORIGIN_BRANCH, ORIGIN_WORKSPACE
    return bool(ORIGIN_WORKSPACE.get() and ORIGIN_BRANCH.get())


def reaches_beyond(command: str) -> str | None:
    """
    What a command in a flow's worktree does with git that reaches beyond that worktree, or None: it's asked about each
    time, whatever is allowed. Only a saved rule that names the git command exactly, with no *, still counts. What a
    script or another program does with git isn't seen here.
    """
    if not _in_flow_worktree():
        return None
    for call in _git_calls(command):
        how = reach(call.args, _folder())
        shown = _one_line(call.written, 80)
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
    return not _UNREAD.search(written) and any(
        " ".join(rule.split()) == written and not re.search(r"[*?]", rule) for rule in _rules()[0])


def _changes_stash(command: str) -> bool:
    """Whether a command changes this repository's stash, also in a loop, a substitution or a shell it starts."""
    # Alone or with only options it's `push`
    return any(call.args[:1] == ["stash"] and call.args[1:2] not in (["list"], ["show"], ["create"], ["-h"], ["--help"])
               for call in _git_calls(command))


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
