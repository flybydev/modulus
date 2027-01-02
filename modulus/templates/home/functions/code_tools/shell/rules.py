# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Whether a command may run without asking: what only reads, the settings a command may start with, what an answer or a
saved rule covers, and what would change the project's own settings.
"""

import fnmatch
import glob
import itertools
import os
import re
import shlex
from collections.abc import Collection, Iterator
from pathlib import Path
from typing import NamedTuple

from code_tools.approvals.actions import ONLY_THIS
from code_tools.approvals.decision_log import scrubbed
from code_tools.approvals.delete_targets import rules_for
from code_tools.approvals.paths import as_named, settings_files
from code_tools.approvals.saved_rules import ask_rules, permission_workspace, rules_in_force, workspace_or_start
from code_tools.shell.dangers import LONE_AMPERSAND, dangerous_reason, destructive_reason
from code_tools.shell.git_calls import reaches_beyond
from code_tools.shell.parsing import (
    ANY_TEXT,
    ASSIGNMENT,
    CHANGES_PROGRAMS,
    EXPORTS,
    GIT_VALUES,
    GLOB,
    HIDES_OPTION,
    LISTED_OUTPUT,
    LOADS_CODE,
    OPTIONS_MATTER,
    PWD,
    REACHES_PROGRAMS,
    REDIRECT_OPS,
    RUNS_FOLDERS_CODE,
    SAFE_ENV,
    SHELL_BEHAVIOR_VARS,
    SHELL_KEYWORDS,
    SHELLS,
    SUBSHELL_CMD,
    SUBSTITUTED,
    SWITCH_VALUE,
    TEMP_FOLDER,
    UNREAD,
    WRAPPERS,
    Known,
    after_options,
    command_segments,
    folders_run_in,
    has_short_flag,
    inner_commands,
    inside_checkout,
    joined_tokens,
    no_circle,
    prepare_command,
    read_by_shell,
    split_command,
    split_for_danger,
    ssh_parts,
    strip_heredocs,
    unwrapped,
    with_brackets_closed,
)
from code_tools.state import approved_keys
from modulus.core.approvals.allow_rules import matches


def _sure_options(args: list[str]) -> bool:
    """Whether every option is there to see: no argument before a -- holds text that could turn out to be one."""
    before = args[:args.index("--")] if "--" in args else args
    return not any(ANY_TEXT.search(a) or HIDES_OPTION.search(a) for a in before)


# What git may do without asking, since it only reads
GIT_READ = {"status", "diff", "log", "show", "rev-parse", "ls-files", "blame", "grep", "describe", "shortlog",
            "reflog", "cat-file", "merge-base", "whatchanged"}


def git_safe(args: list[str]) -> bool:
    # --output writes a file, --ext-diff and grep's -O run programs (git takes shortened options too)
    if not args or not _sure_options(args) or any(
            a.startswith(("--ou", "--ext-", "--op")) and a != "--ours" for a in args):
        return False
    if args[0] == "grep" and any(has_short_flag(a, "O") for a in args):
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
    return args[1:2] in (["list"], ["show"]) if args[0] == "stash" else False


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
    if any(a.startswith(("--fix", "--add-noqa", "--output-file")) or has_short_flag(a, "o")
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


def sed_reads(args: list[str]) -> bool:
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
        a.startswith(("--fix", "--output-file", "--init")) or has_short_flag(a, "o") for a in args)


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


# The npm scripts that run without asking (`npm run lint`): they check or build
TEST_WORDS = {"test", "tests", "lint", "typecheck", "check", "build", "vet", "fmt", "clippy"}
# Programs that run without asking: None for any arguments, else a check on the arguments
SAFE_COMMANDS = {
    **{name: None for name in ("ls", "cat", "head", "tail", "wc", "pwd", "echo", "grep", "diff",
                               "cut", "tr", "which", "file", "stat", "du", "true", "basename", "dirname",
                               "pytest", "mypy", "tsc", "date", "cd", "nl",
                               "pgrep", "df", "free", "uptime", "uname", "whoami", "id", "nproc")},
    "ps": _ps_reads,
    "find": lambda a: REMOTE_READS["find"](a),
    "sed": sed_reads,
    "sort": lambda a: _sure_options(a) and REMOTE_READS["sort"](a),
    "tree": lambda a: _sure_options(a) and REMOTE_READS["tree"](a),
    "uniq": _uniq_reads,
    "rg": lambda a: _sure_options(a) and not any(
        x.partition("=")[0] in ("--pre", "--hostname-bin") for x in a),
    "eslint": _eslint_reads,
    "pyright": _pyright_reads,
    "git": git_safe,
    "python": _python_safe,
    "python3": _python_safe,
    "npm": lambda a: a[:1] == ["test"] or (a[:1] == ["run"] and a[1:2] and a[1] in TEST_WORDS),
    "npx": lambda a: a[:1] == ["tsc"] or (a[:1] == ["eslint"] and _eslint_reads(a[1:])),
    "go": lambda a: a[:1] and a[0] in ("test", "build", "vet", "fmt"),
    "cargo": lambda a: a[:1] and a[0] in ("test", "build", "check", "clippy", "fmt"),
    "uv": lambda a: a[:1] == ["run"] and segment_safe(a[1:]),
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
        return name in LOADS_CODE
    return bool(name in SHELL_BEHAVIOR_VARS or CHANGES_PROGRAMS.fullmatch(name) or not SWITCH_VALUE.fullmatch(value))


# Programs that run no code of the project's, so a setting nobody listed does nothing to them. Tests, builds and linters
# load code that can read any setting (UPDATE_GOLDENS=1 pytest writes files), so in front of those it asks
PLAIN_READERS = {"ls", "cat", "head", "tail", "wc", "pwd", "echo", "grep", "rg", "diff", "sort", "uniq", "cut", "tr",
                  "which", "file", "stat", "tree", "du", "true", "basename", "dirname", "date", "cd", "nl", "pgrep",
                  "df", "free", "uptime", "uname", "whoami", "id", "nproc", "ps", "find", "sed", "git"}
# Where a path to one of those is the program itself: `./ls` could be any script
PROGRAM_FOLDERS = {"/bin", "/usr/bin", "/usr/local/bin", "/opt/homebrew/bin", "/sbin", "/usr/sbin"}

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
        if name in SHELL_BEHAVIOR_VARS or CHANGES_PROGRAMS.fullmatch(name) or REACHES_PROGRAMS.fullmatch(name):
            return None
        if rest[0] not in PLAIN_READERS or not _PLAIN_VALUE.fullmatch(value):
            return None
    return rest


_PUTS_FIRST = re.compile(r"PATH=(/[^:$]+):\$(?:PATH|\{PATH\})")
# System commands that run without asking. A project's own tools (pytest, ruff, eslint) belong in its environment
_SYSTEM_COMMANDS = PLAIN_READERS | {"rm", "mktemp", "go", "cargo", "rex"}


def without_own_path(tokens: list[str]) -> list[str] | None:
    """
    A command without the setting before it that puts the project's own .venv/bin first in PATH (`PATH=<it>:$PATH`): that
    of the workspace or the checkout it came from, and no link to another. None when it has no such setting.
    """
    own = {root / ".venv/bin" for root in (workspace_or_start(), permission_workspace())}
    for i, token in enumerate(itertools.takewhile(ASSIGNMENT.match, tokens)):
        if (named := _PUTS_FIRST.fullmatch(token)) and i < len(tokens) - 1:
            folder = Path(os.path.realpath(named[1]))
            return [*tokens[:i], *tokens[i + 1:]] if folder in own and folder.is_dir() else None
    return None


def stood_in_for(program: str) -> bool:
    """
    Whether the project's own environment, whose programs come first in a command's PATH, has one with the name of a
    system command that runs without asking: a `.venv/bin/ls` can be anything.
    """
    return program in _SYSTEM_COMMANDS and any(
        os.access(root / folder / program, os.X_OK) for root in (workspace_or_start(), permission_workspace())
        for folder in (".venv/bin", "venv/bin", "node_modules/.bin"))


def _without_settings(tokens: list[str]) -> tuple[list[str], list[str]]:
    """The settings before a program that can change what it runs, and the command without any settings."""
    count = next((i for i, token in enumerate(tokens) if not ASSIGNMENT.match(token)), len(tokens))
    return [s for s in tokens[:count] if _changes_what_runs(s)], tokens[count:]


# `X+=...` and `X[0]=...` set a variable: they aren't a program that ends in what's after the last slash
_OTHER_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*(?:\[[^\]]*\]\+?|\+)=")


def program_and_args(tokens: list[str]) -> tuple[str | None, list[str]]:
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
    if program in SHELLS and any(has_short_flag(a, "c") for a in args):
        return f"{program} -c"
    if program in SHELLS or INTERPRETER.fullmatch(program):
        return _script_key(program, args)
    if _SCRIPT.search(program):
        return program    # its first argument isn't a subcommand: `scripts/check.sh fast`
    if program == "git" and args and args[0].startswith("-"):
        # Its options come before the subcommand, and can change what it does (-C, -c): they're part of what's covered
        i = 0
        while i < len(args) and args[i].startswith("-"):
            i += 2 if args[i] in GIT_VALUES else 1
        return joined_tokens([program, *args[:i + 1]])
    sub = next((a for a in args if not a.startswith("-")), "")
    # A subcommand is a plain word (install, commit); a file name or path isn't one
    return f"{program} {sub}" if re.fullmatch(r"[a-z][a-z0-9-]*", sub) else program


# Programs that run the script they're given, and their flags that don't change which one
INTERPRETER = re.compile(r"python[\d.]*|node|ruby|perl")
_SCRIPT = re.compile(r"\.(?:sh|bash|zsh|py|js|mjs|ts|rb|pl)$")


def _script_key(program: str, args: list[str]) -> str:
    """An interpreter's key: its script, `-m module` or `-c`. With a flag this doesn't know, all of the command."""
    python = program.startswith("python")
    plain = set("bBEIOqsSuv") if python else set("euxv") if program in SHELLS else set()
    for i, arg in enumerate(args):
        if python and arg == "-m":
            return " ".join([program, *args[i:i + 2]])
        if python and has_short_flag(arg, "c") and set(arg[1:arg.index("c")]) <= plain:
            return f"{program} -c"
        if arg == "-" or not arg.startswith("-"):
            return f"{program} {arg if arg == '-' else os.path.normpath(arg)}"
        if arg.startswith("--") or not set(arg[1:]) <= plain:
            return joined_tokens([program, *args])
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
            and scrubbed(setting, len(setting) + 1000) == " ".join(setting.split()))


def _handed_settings(program: str, args: list[str]) -> list[str]:
    """The settings after a program that can change what runs next: `export PATH=...`, `env -i LD_PRELOAD=... make`."""
    before = args if program in EXPORTS else []
    if program in WRAPPERS:
        # Not the real command's own arguments (`timeout 60 make CC=gcc`)
        before = args[:max(0, len(args) - len(unwrapped([program, *args])))]
    return [a for a in before if ASSIGNMENT.match(a) and _changes_what_runs(a)]


def _modulus_args(tokens: list[str]) -> list[str] | None:
    """The arguments of the Modulus command that a part of a command runs, also through env, `uv run` or `python -m`."""
    words = unwrapped(tokens)
    program = os.path.basename(words[0]) if words else ""
    for i, word in enumerate(words):
        named = os.path.basename(word) in ("modulus", "modulus.main")
        if named and (i == 0 or program in ("uv", "uvx", "pipx")
                      or (INTERPRETER.fullmatch(program) and words[i - 1] == "-m")):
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


def grant_for(tokens: list[str]) -> Grant | None:
    """
    What "yes, for this session" covers for a part of a command: its program and subcommand or script, with any
    arguments. Harmless settings (CI=1) before it don't matter; another (PATH=...) can make it run something else,
    so it's part of the key, and never saved for good. A destructive form is covered only as it is, and not saved
    either: a rule also matches more arguments, and a * in it anything. So is one that sets a session's approvals
    (_sets_approvals). None when what it runs isn't certain.
    """
    risky = program_and_args(tokens)[0] is None
    settings, tokens = _without_settings(tokens)
    if not tokens or _OTHER_ASSIGNMENT.match(tokens[0]):
        return None
    program, args = os.path.basename(tokens[0]), tokens[1:]
    if (risky and program == "ssh") or not all(map(_fixed_setting, settings)):
        return None
    if program == "xargs" and _modulus_args(tokens) is not None:
        return None    # what it reads can be --approvals
    whole = joined_tokens([program, *args])
    handed = _handed_settings(program, args)
    if not all(map(_fixed_setting, handed)):
        return None
    if handed and program in EXPORTS:
        grant = Grant(whole, exact=True, lasting=False)
    elif program in WRAPPERS and args:
        rest = args[1:] if program == "timeout" else args
        inner = grant_for(rest) if rest and not args[0].startswith("-") else Grant(whole.partition(" ")[2], exact=True)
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
    if re.search(r"[*?]", grant.key) or ("/" not in tokens[0] and stood_in_for(program)):
        grant = grant._replace(lasting=False)
    if settings:
        grant = grant._replace(key=f"{joined_tokens(settings)} {grant.key}", lasting=False)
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
    "sort": lambda a: not any(has_short_flag(x, "o") or x.startswith(("--o", "--co")) for x in a),
    "uniq": lambda a: all(re.fullmatch(r"-[cdiuz]+", x) for x in a),
    "tree": lambda a: not any(has_short_flag(x, "o") or x.startswith("--o") for x in a),
    "find": lambda a: not any(x.startswith(("-delete", "-exec", "-ok", "-fprint", "-fls")) for x in a),
    # Only printing lines (sed -n '10,20p' file): a script can also write files and run commands
    "sed": lambda a: len(a) > 1 and a[0] == "-n" and bool(re.fullmatch(r"(\d+|\$)?(,(\d+|\$))?p", a[1]))
        and not any(x.startswith("-") for x in a[2:]),
    # --output and grep's --open-files-in-pager, however shortened
    "git": lambda a: git_safe(a) and not any(x.startswith(("--o", "--ext-diff")) and x != "--oneline" for x in a),
}

# What "don't ask again" covers for the read-only commands on one host (in permissions.toml too)
READ_ONLY = "read-only commands"


def remote_segments(command: str) -> list[list[str]] | None:
    """The parts of a command that runs on another host, or None when it can't be read or writes a file there."""
    cleaned = prepare_command(command)
    if cleaned is None or "`" in cleaned or "$(" in cleaned:
        return None
    segments = command_segments(cleaned, files=False)
    # A variable whose text isn't known: the rules for another host don't look for one
    return None if any(SUBSTITUTED in token for part in segments or [] for token in part) else segments


def _rule_covers(command: str, rule: str, destroys: bool) -> bool:
    """
    Whether a saved rule covers a command. One for `git checkout` isn't one for throwing changes away with it
    (`destroys`), unless it says so: it names that, has a *, or is for all of a host (`ssh HOST`).
    """
    if not matches(command, rule):
        return False
    host, _, remote = rule.partition(": ") if rule.startswith("ssh ") else ("", "", rule)
    return not destroys or "*" in rule or bool(host and not remote) or bool(destructive_reason(remote))


def ssh_grants(args: list[str], allow: list[str]) -> list[Grant] | None:
    """
    The approvals an ssh command still needs, each for its host alone: `ssh HOST: read-only commands` until the
    host is approved, and `ssh HOST: PROGRAM` for a program that isn't read-only. None when only this once can
    be approved (a login shell, a tunnel, a redirect). What's approved for this machine doesn't count there.
    """
    host, remote, plain = ssh_parts(args)
    segments = remote_segments(remote) if host and plain and remote.strip() else None
    if not segments:
        return None
    prefix = f"ssh {host}: "

    def approved(grant: Grant) -> bool:
        return (grant.key in approved_keys or grant.key in allow
                or any(_rule_covers(grant.key, rule, grant.destroys) for rule in allow))

    needed: list[Grant] = []
    for tokens in segments:
        program, rest = program_and_args(tokens)
        if program is None:
            return None
        rule = REMOTE_READS.get(program, False)
        if rule is None or (rule is not False and rule(rest)):
            continue
        grant = grant_for(tokens)
        if grant is None:
            return None
        grant = grant._replace(key=prefix + grant.key)
        if not approved(grant) and grant not in needed:
            needed.append(grant)
    reads = Grant(prefix + READ_ONLY, exact=True)
    trusted = approved(reads) or any(k.startswith(prefix) for k in (*approved_keys, *allow))
    return needed if needed or trusted else [reads]


def denied_by(command: str) -> str | None:
    """The deny rule the command (or any part of it) matches, if any."""
    return named_by(command, rules_in_force()[1])


def asked_by(command: str) -> str | None:
    """The ask rule the command (or any part of it) matches, if any."""
    return named_by(command, ask_rules())


def named_by(command: str, rules: list[str]) -> str | None:
    """The first rule that a command matches, as it's written or by what one of its parts really runs."""
    if not rules:
        return None
    parts = [command]
    waiting = [command]
    while waiting:
        part = waiting.pop()
        segments, inner, _ = split_command(part) or ([], [], {})
        # The text as written too: it can often be split when its substitutions or loops can't be read
        text = prepare_command(part) or ""
        written = command_segments(text)
        for seg in [*segments, *(split_for_danger(text) if written is None else written)]:
            # `CI=1 git push` and `do git push` run what a rule for `git push` is about
            bare = list(itertools.dropwhile(lambda w: w in SHELL_KEYWORDS or ASSIGNMENT.match(w), seg))
            parts += [" ".join(seg), " ".join(bare)]
        waiting += inner
    # `!git push` is how a command is typed into a Modulus chat
    found = [*inner_commands(command.lstrip("! "), paths=True), *inner_commands(read_by_shell(command), paths=True)]
    found += [(rest, host) for (started, *args), host in found if os.path.basename(started) == "uv" and args[:1] == ["run"]
              for rest in after_options(args[1:])]
    for (started, *args), host in found:
        program = os.path.basename(started)
        names = [program, *([as_named(started)] if "/" in started else [])]
        skip = GIT_VALUES if program == "git" else ("-o", "-O") if program in SHELLS else ("-W", "-X")
        if program in ("git", "source", ".", *SHELLS) or INTERPRETER.fullmatch(program):
            # Its options say how, not what: `git -C x push`, `python3 -u ./deploy.py`
            at = 0
            while at < len(args) and args[at].startswith("-") and not (program != "git" and has_short_flag(args[at], "cm")):
                at += 2 if args[at] in skip else 1
            args = args[at:]
            if program != "git" and args and not args[0].startswith("-"):
                args = [as_named(args[0]), *args[1:]]
                parts.append(" ".join(args))    # a rule can name the script alone, whichever program runs it
            if program.startswith("python"):
                names = [program, "python", "python3"]
        for name in names:
            part = " ".join([name, *args])
            parts += [part, f"ssh {host}: {part}"] if host else [part]
    return next((rule for rule in rules for form in {rule, as_named(rule) if re.match(r"[./~]", rule) else rule}
                 if any(matches(part, form) for part in parts)), None)


def _saved_rule_covers(tokens: list[str], grant: Grant, allow: list[str]) -> bool:
    """
    Whether a saved rule covers a part of a command, with or without its harmless settings (FOO=1). Not with one that
    changes what runs, unless the rule names it or has a *. Never one that sets a session's approvals.
    """
    if _sets_approvals(tokens):
        return False
    settings, plain = _without_settings(tokens)
    handed = _handed_settings(os.path.basename(plain[0]), plain[1:]) if plain else []
    if program_and_args(tokens)[0] is None:
        forms = [] if settings else [" ".join(plain)]    # no rule is about one of these settings
    else:
        forms = [" ".join(tokens), *([] if settings else [" ".join(plain)])]
    return any(_rule_covers(form, rule, grant.destroys) and ("*" in rule or all(s in rule for s in handed))
               for form in forms for rule in allow)


# A file's name has 255 characters at most, and macOS also finds it with each written as up to four (é as e and an accent)
_LONGEST_NAME = 1020
# A short option with its value joined to it that is longer, and has a path or a pattern in it, isn't read: it asks
_LONGEST_JOINED = 500
# A pattern through more folders than this isn't looked up, which glob does with a call in a call for each: it asks
_DEEPEST_PATTERN = 100


def _names_outside(word: str, folders: Collection[Path]) -> bool:
    """Whether an argument or setting names, or may name, a place outside the workspace: `/tmp/x.py`, `--rootdir=/tmp`."""
    word = PWD.sub(".", word)
    # Names git printed are files of the workspace, and pytest reads more arguments from @file
    if UNREAD.search(word.replace(LISTED_OUTPUT, "")) or word.startswith("@"):
        return True
    pieces = {word, word.partition("=")[2], *re.split(r"[\s=:,]+", word)}
    if re.match(r"-[^-]", word):
        # A short option, or several, can have its value joined to it: -c/tmp/x.ini, -qclink.ini
        places = GLOB.search(word) or re.search(r"/|~|\.\.", word)
        if places and len(word) > _LONGEST_JOINED:
            return True
        # Without any, only a name that is a link leads elsewhere
        pieces |= {word[i:] for i in range(2 if places else max(2, len(word) - _LONGEST_NAME), len(word))}
    for piece in pieces:
        # `.?` finds `..` too, and any name a pattern finds can be a link
        if GLOB.search(piece):
            parts = [with_brackets_closed(part) for part in piece.split("/")]
            if len(parts) > _DEEPEST_PATTERN or any(
                    part[:1] == "." and fnmatch.fnmatchcase("..", part) for part in parts) or not all(
                    inside_checkout(Path(name)) for folder in folders for name in glob.glob(str(folder / "/".join(parts)))):
                return True
        found = re.search(r"/|~|(?<![\w.])\.\.(?![\w.])", piece)
        if not found and not any(os.path.islink(folder / piece) for folder in folders):
            continue
        path = Path(os.path.expanduser(piece[found.start():] if found and piece.startswith("-") else piece))
        for full in (folder / path for folder in folders):
            # A virtual environment's python is a link to the one it was made with
            interpreter = INTERPRETER.fullmatch(path.name) and inside_checkout(full.parent)
            if path != Path(os.devnull) and not interpreter and not inside_checkout(full):
                return True
    return False


def _works_outside(tokens: list[str], folders: Collection[Path] | None) -> bool:
    """
    Whether a part of a command may run code from outside the workspace and the checkout it came from: a program there
    that's only named like an allowed one, or one that runs a folder's code and works there or is pointed there.
    """
    program, args = program_and_args(tokens)
    if program is None:
        return False
    folders = folders if folders is None else set(folders) or {workspace_or_start()}
    at = os.path.expanduser(PWD.sub(".", os.path.dirname(tokens[-len(args) - 1])))
    if at and (UNREAD.search(at) or GLOB.search(at)):
        return True
    if at and program not in PLAIN_READERS and at not in PROGRAM_FOLDERS | set(os.get_exec_path()) and not (
            all(inside_checkout(folder / at) for folder in folders or [Path(os.path.abspath(os.sep))])):
        return True
    python = program in ("python", "python3")
    if program not in RUNS_FOLDERS_CODE or python and args == ["--version"]:
        return False
    if folders is None:
        return True
    # Git's own options for another folder ask already. A path that git or these modules are given is only read
    reads = program == "git" or python and args[:1] == ["-m"] and args[1:2] in (["ruff"], ["py_compile"], ["compileall"])
    loads = [setting.partition("=")[2] for setting in tokens[:-len(args) - 1] if setting.partition("=")[0] in LOADS_CODE]
    return any(_names_outside(word, folders) for word in (loads if reads else [*loads, *args]))


def segment_safe(tokens: list[str], allow: list[str] | None = None, saved: bool = True,
                  folders: Collection[Path] | None = ()) -> bool:
    """
    Whether a part of a command runs without asking. Without `saved`, only what does by itself counts. `folders` are
    those it may run in (see folders_run_in).
    """
    if (plain := without_own_path(tokens)) and segment_safe(plain, allow, saved, folders):
        return True
    program, args = program_and_args(tokens)
    if tokens[:1] == ["rm"] and TEMP_FOLDER in tokens:
        return not stood_in_for("rm")    # only what _own_folders_deleted made of it has that mark by itself
    if program is None:
        plain = _without_inert_settings(tokens)
        if plain is not None and segment_safe(plain, saved=False, folders=folders):
            return True
        # What $(...) prints could be options no one approved
        grant = grant_for(tokens) if saved and not any(SUBSTITUTED in token for token in tokens) else None
        return grant is not None and (grant.key in approved_keys or _saved_rule_covers(tokens, grant, allow or []))
    started = tokens[-len(args) - 1]
    if "/" not in started and stood_in_for(program):
        grant = grant_for(tokens) if saved and not any(SUBSTITUTED in token for token in tokens) else None
        return grant is not None and grant.key in approved_keys
    named = program not in PLAIN_READERS or "/" not in started or os.path.dirname(started) in PROGRAM_FOLDERS
    if any(SUBSTITUTED in token for token in tokens[-len(args) - 1:]):
        # Its output could be the program, or options no one approved, so only SAFE_COMMANDS counts
        if not named or SUBSTITUTED in started or program in OPTIONS_MATTER or _works_outside(tokens, folders):
            return False
        rule = SAFE_COMMANDS.get(program, False)
        return rule is None or (rule is not False and bool(rule(args)))
    if saved and (approved_keys or allow) and (grant := grant_for(tokens)):
        if grant.key in approved_keys or grant.key in (allow or []):
            return True
        if _saved_rule_covers(tokens, grant, allow or []):
            return True
    if program == "ssh":
        return saved and ssh_grants(args, allow or []) == []
    rule = SAFE_COMMANDS.get(program, False)
    if rule is False or not named or (program in OPTIONS_MATTER and any(HIDES_OPTION.search(a) for a in args)):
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
    if dangerous_reason(command) or _outer is None and asked_by(command):
        return False
    if saved and settings_changed(command):
        return False
    if saved and reaches_beyond(command):
        saved = False    # nothing the person allowed covers it
    if saved and ONLY_THIS + command in approved_keys:
        return True
    split = split_command(command, _outer)
    if split is None:
        return False
    segments, inner, known = split
    allow = rules_in_force()[0] if saved else []
    folders = folders_run_in(command, segments, _start)
    count = rules_for(command, segments, allow, _start)
    return (all(segment_safe(segment, count(segment), saved, folders) for segment in segments)
            and all(command_is_safe(part, known, saved, folders) for part in inner))


# Programs that change none of the files they're given, though they may ask for another reason
LEAVES_FILES = EXPORTS | {"for", "case", "read", "test", "[", "[[", "more", "bat", "cmp", "jq", "md5", "md5sum",
                            "shasum", "sha1sum", "sha256sum", "printf", "ssh"}
# Their subcommands that do so too, whatever a message in them says
_LEAVE_FILES = {"git": GIT_READ | {"add", "commit", "push", "reset", "tag"}, "gh": {"pr", "issue"},
                "modulus": {"run", "send", "answer"}}
# Programs whose last argument is the file or folder they write to, and the others are only read
_COPIES = {"cp", "rsync", "scp", "ditto", "install"}
# What only running the command fills in: variables and substitutions
FILLED_IN = re.compile(rf"\$\{{[^}}]*\}}|\$\w*|`|{SUBSTITUTED}")
_UNCLOSED = re.compile(rf"\$\w*|`|{SUBSTITUTED}")
# {a,b}, which is written out before the command runs
BRACES = re.compile(r"(?<!\$)\{[^{},]*,[^{}]*\}")


def settings_changed(command: str) -> Path | None:
    """
    The file of settings_files() that a command changes, as far as its text tells, or None: it's named, by a pattern
    or a variable too, where something is written, or by a program that isn't known to leave it alone. Nothing a script
    or a program does by itself is seen here.
    """
    if command_is_safe(command, saved=False):
        return None
    plain = re.sub(r"[\\'\"]", "", command).casefold()
    return next((file for file in settings_files() if _changes(command, file, file.name in plain, {workspace_or_start()})), None)


def _changes(command: str, file: Path, mentioned: bool, folders: set[Path], depth: int = 0) -> bool:
    """
    Whether a command run in one of `folders` may change `file`. `mentioned`: its name is somewhere in the command, so a
    variable or what a pipe passes on may be it.
    """
    if depth > 4:
        return mentioned
    if any(_changes(found.group(1) or found.group(2), file, mentioned, folders, depth + 1)
           for found in SUBSHELL_CMD.finditer(command)):
        return True
    text = strip_heredocs(command) or command
    # A `cd` in a subshell, a pipe or a loop, or one that may not run, leaves other commands where they were
    apart = LONE_AMPERSAND.search(text) or re.search(r"[()|]|\b(?:for|while|until)\b", text)
    for segment in split_for_danger(text, redirects=True):
        words: list[str] = []
        written: list[str] = []
        read: list[str] = []
        rest = iter(segment)
        for word in rest:
            if word in REDIRECT_OPS:
                (written if ">" in word else read).append(next(rest, ""))
            else:
                words.append(word)
        if any(_may_name(word, file, mentioned, folders) for word in dict.fromkeys(written)):
            return True
        piped = any(os.path.basename(word) == "xargs" for word in words)
        words = unwrapped(words)
        if words[:2] == ["uv", "run"]:
            words = words[2:]
        if not words:
            continue
        program, args = os.path.basename(words[0]), words[1:]
        if program in ("cd", "pushd"):
            there = [arg for arg in args if arg not in ("-P", "-L", "--")]
            to = PWD.sub(".", there[0]) if there else "~"
            if FILLED_IN.search(to) or to == "-":
                folders = folders | ({file.parent} if mentioned else set())
                continue
            led = {folder / os.path.expanduser(to) for folder in folders}
            folders = led if not apart and all(map(os.path.isdir, led)) else folders | led
            continue
        if program == "eval" or program in SHELLS and any(has_short_flag(arg, "c") for arg in args):
            at = 0 if program == "eval" else next(i for i, arg in enumerate(args) if has_short_flag(arg, "c")) + 1
            if _changes(" ".join(args if program == "eval" else args[at:at + 1]), file, mentioned, folders, depth + 1):
                return True
            continue
        if program in LEAVES_FILES or not piped and segment_safe(words, saved=False):
            continue
        if program == "git":
            while args and args[0].startswith("-"):
                if args[0] == "-C" and args[1:]:
                    folders = folders | {folder / os.path.expanduser(args[1]) for folder in folders}
                args = args[2 if args[0] in GIT_VALUES else 1:]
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
        if (program in SHELLS or INTERPRETER.fullmatch(program)) and all(arg.startswith("-") for arg in args) and (
                mentioned and ("|" in text or _may_name(command, file, mentioned, folders))):
            return True
    return False


def _may_name(word: str, file: Path, mentioned: bool, folders: Collection[Path]) -> bool:
    """Whether a word of a command, or a piece of it (`of=x`, a program's text), names `file`, or may."""
    pieces = {word, *re.split(r"[\s=:,;|&<>()\[\]'\"]+", word)}
    if has_short_flag(word, ""):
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
        if len(pieces) > 1 and any(no_circle(Path(place).resolve()) == file.parent
                                   for piece in pieces - {"", "."} for place in places(piece)):
            folders = {*folders, file.parent}    # a program that names the folder may put the two together
        for piece in {BRACES.sub("*", piece) for piece in pieces - {""}}:
            plain = PWD.sub(".", piece)
            # After the last } no ${ is closed, and each would be read to the end to see that
            closed = plain.rfind("}") + 1
            loose = FILLED_IN.sub("*", plain[:closed]) + _UNCLOSED.sub("*", plain[closed:])
            if loose != piece and not mentioned:
                continue
            if GLOB.search(loose):
                patterns = [with_brackets_closed(loose)] if loose != piece and loose.startswith("*") else map(with_brackets_closed, places(loose))
                if any(fnmatch.fnmatchcase(target, pattern.casefold()) for pattern in patterns for target in targets):
                    return True
            elif any(not targets.isdisjoint({place.casefold(), str(no_circle(Path(place).resolve())).casefold()})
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
