# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What the code knows of an action and tells the model that decides on it (`classify` in classifier.py): the session's
own folder, the scripts a command runs, where it writes, and what was read from the network. All of it is worked out
here, and none of it is taken from what an agent says. Mode "allow" goes by where a command writes too (`stays_inside`).
"""

import errno
import glob
import os
import re
import tempfile
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from code_tools.approvals.actions import Action
from code_tools.approvals.decision_log import CREDENTIALS
from code_tools.approvals.delete_targets import DELETERS, targets_of_find
from code_tools.approvals.saved_rules import permission_workspace
from code_tools.shell.dangers import LONE_AMPERSAND
from code_tools.shell.named_files import (
    PYTHON_BETWEEN,
    scripts_outside,
    secrets_in,
    shell_text_index,
    without_attributes,
)
from code_tools.shell.parsing import (
    ASSIGNMENT,
    CHANGES_PROGRAMS,
    EXPORTS,
    GLOB,
    MARKS_TO_TEXT,
    PRIVATE_USE,
    REDIRECT_OPS,
    SAFE_ENV,
    SHELL_KEYWORDS,
    SHELLS,
    UNREAD,
    WRAPPERS,
    mark_quoted,
    no_circle,
    split_for_danger,
    strip_heredocs,
    take_substitutions,
    unwrapped,
)
from code_tools.shell.rules import (
    FILLED_IN,
    GIT_READ,
    INTERPRETER,
    LEAVES_FILES,
    PLAIN_READERS,
    PROGRAM_FOLDERS,
    SAFE_COMMANDS,
    git_safe,
    sed_reads,
)
from code_tools.state import session_folder, workspace

# The most characters of scripts the model is sent for one action, all of them together
SCRIPTS_CHARS = 20_000
# The most paths and sites it's sent: the first paths, and the sites read last
MOST_PATHS, MOST_SITES = 20, 20
# After the paths of a command that was only partly read
MAYBE_MORE = "[and maybe others: a part of the command doesn't tell]"


def facts(action: Action) -> dict[str, Any]:
    """The facts about an action for the model, by the names its prompt explains."""
    found: dict[str, Any] = {}
    if folder := session_folder():
        found["own_folder"] = str(folder)
    if action.command:
        paths, sure = writes_outside(action.command, typed=bool(action.typed))
        shown = _first(paths, MOST_PATHS)
        if not sure or action.typed:    # the pane's folder can be any
            shown = [*shown, MAYBE_MORE] if shown else "unknown"
        found["writes_outside"] = shown
        if scripts := _scripts(action.command):
            found["scripts"] = scripts
    elif action.kind == "write" and action.path:
        try:
            outside = _is_outside(action.path, _own_folders())
        except (OSError, RuntimeError, ValueError):
            outside = True
        found["writes_outside"] = [str(action.path)] if outside else []
    if sites := read_from():
        found["read_from"] = sites
    return found


def _first(names: list[str], most: int) -> list[str]:
    return names if len(names) <= most else [*names[:most], f"[and {len(names) - most} more]"]


# ---------------------------------------------------------------------------
# Scripts
# ---------------------------------------------------------------------------

def _scripts(command: str) -> list[dict[str, str]]:
    """
    The scripts a command runs from outside the workspace: each `path` with its whole `text`, or why it was `left_out`.
    A part of a text is never sent as if it were all of it.
    """
    room = SCRIPTS_CHARS
    shown = []
    for script in scripts_outside(command):
        text = script.get("text", "")
        if "text" not in script:
            why = script["note"]
        elif script["cut"] or len(text) > room:
            why = "it's too long to send"
        elif _names_secrets(script["path"], text):
            why = "it names files that may hold secrets"
        elif _holds_secrets(text):
            why = "it seems to hold a key or password"
        else:
            room -= len(text)
            shown.append({"path": script["path"], "text": text})
            continue
        shown.append({"path": script["path"], "left_out": why})
    return shown


def _names_secrets(path: str, text: str) -> bool:
    if path.endswith(".py"):
        text = without_attributes(text)
    return bool(secrets_in(text) or secrets_in(text, PYTHON_BETWEEN))


# A password or key written out: `"password": "word"`, `DB_PASS=word`
_WRITTEN_OUT = re.compile(r"(?i:pass(?:word|wd|phrase)?|secret|token|api_?key)['\"]?\s*[:=]\s*['\"][^'\"$\s]{4,}['\"]"
                          r"|(?:PASS(?:WORD|WD|PHRASE)?|_PWD|SECRET|TOKEN|KEY)=[^\s'\"$`;]{4,}")


def _holds_secrets(text: str) -> bool:
    from modulus.core.crash import scrub_secrets
    return bool(_WRITTEN_OUT.search(text)) or scrub_secrets(text) != text or any(
        pattern.sub(clean, text) != text for pattern, clean in CREDENTIALS)


# ---------------------------------------------------------------------------
# Where a command writes
# ---------------------------------------------------------------------------

# Where temporary files go besides $TMPDIR, as in the sandbox
_TEMPORARY = ("/tmp", "/private/tmp")
# Programs that write to, or delete, every file they're given
_WRITES_ALL = {"rm", "rmdir", "unlink", "shred", "trash", "touch", "mkdir", "tee", "truncate", "chmod", "chown", "chgrp",
               "mv"}
# Programs that write to their last argument
_WRITES_LAST = {"cp", "ln"}
# Shell words that write nothing
_WRITES_NOTHING = (LEAVES_FILES - {"ssh"}) | {"fi", "done", "esac", "}", ":", "false", "exit", "return", "break", "continue",
                                               "wait", "sleep", "set", "unset", "shift"}
_PACKAGES = {"install", "ci", "i", "add", "remove", "uninstall", "update", "run", "test", "build", "start"}
_BUILDS = {"build", "check", "test", "run", "clippy", "fmt", "doc", "bench", "vet", "generate", "mod"}
# Programs that work in the folder they run in or where their arguments say, whatever they're asked (None), or with these
# subcommands. A program that isn't here may write anywhere, and nothing in the command would tell
_WORKS_HERE: dict[str, set[str] | None] = {
    **dict.fromkeys(("make", "ninja", "pytest", "ruff", "mypy", "pyright", "black", "isort", "tsc", "eslint", "prettier",
                     "jest", "vitest", "curl", "wget", "gzip", "gunzip", "sort", "uniq", "tree", "mktemp")),
    "npm": _PACKAGES, "pnpm": _PACKAGES, "yarn": _PACKAGES, "npx": {"tsc", "eslint", "prettier", "jest", "vitest"},
    "cargo": _BUILDS, "go": _BUILDS, "uv": {"sync", "lock", "add", "remove", "venv", "build"},
    "git": {"add", "commit", "push", "reset", "tag", "checkout", "switch", "restore", "merge", "rebase", "cherry-pick",
            "revert", "stash", "branch", "fetch", "pull", "clone", "rm", "mv", "clean", "init", "apply", "am", "remote",
            "archive", "format-patch", *GIT_READ},
}
# Of those, what runs the project of a folder that isn't known: any subcommand (None), or these
_RUNS_PROJECT: dict[str, set[str] | None] = {
    **dict.fromkeys(("make", "ninja", "pytest")),
    **dict.fromkeys(("npm", "pnpm", "yarn", "cargo", "go"), {"run", "test", "start", "build", "check"}),
}
# Subcommands whose other words can be a message, and write nowhere else
_TAKE_MESSAGES = {"git": {"add", "commit", "reset", "tag"}, "gh": {"pr", "issue"}}
# Options that make those change the person's settings or programs instead of the project's, or run another command. Most
# programs take the start of a long one too, and short ones together. `-c` and `-u` do it for `git clone`
_ELSEWHERE = re.compile(r"(?s)-[A-Za-z]*[gx].*|--(?:gl|sy|us|loc|pref|ex|upl|rece).*|global")
_CLONES_ELSEWHERE = re.compile(r"(?s)-[A-Za-z]*[cu].*|--c.*")
# A makefile, or curl's options, from the input
_FROM_INPUT = re.compile(r"(?:^| )(?:-\w*[fK] ?|--(?:f|m|con)\w*[= ])-(?: |$)")
# What make and ninja are asked to do when they put files in the system's folders (`install/strip` is CMake's)
_INSTALLS = re.compile(r"(?:un)?install(?:[-/](?:strip|local))?")
# What `python -m` may run
_MODULES = {"pytest", "unittest", "mypy", "ruff", "pyright", "black", "isort", "py_compile", "compileall", "build", "venv"}
# Interpreters, with the options that change nothing about what they run
_INTERPRETER_OPTIONS = {**dict.fromkeys(SHELLS, "eux"), **dict.fromkeys(("node", "ruby", "perl"), "")}
# $PWD where it's a whole folder: `$PWD-old` is another one
_THIS_FOLDER = re.compile(r"(?<![^\s=:,'\"])\$(?:PWD\b|\{PWD\})(?=/|$)")
# Not those of files, like sqlite:////folder/x.db
_ADDRESS = re.compile(r"\b(?:https?|wss?|ftp|ssh|git|git\+\w+|postgres(?:ql)?|mysql|redis|mongodb)://[^\s'\"]*")
_BETWEEN = re.compile(r"[\s=:,;|&<>()\[\]{}'\"]+")
_MOST_MATCHES = 1000
# No system takes a longer path, and looking one up takes ever longer
_LONGEST_PATH = 4096
# Text where a # can't be told to start a comment by quotes and spaces alone: substitutions, $'...', arithmetic and
# here-documents
_NESTS = re.compile(r"`|\$[(\['\"{]|<<|\(\(")
# Text in which a # starts no comment (a word from its backslash on, what's in quotes), or a comment
_COMMENT = re.compile(r"""\\.[^\s;&|()<>'"\\]*|'[^']*'|"(?:[^"\\]|\\.)*"|(?:\A|(?<=[ \t\n;&|()]))(?P<comment>#[^\n]*)""",
                      re.DOTALL)


class _Unknown(Exception):
    """A part of a command whose targets its text doesn't tell."""


def writes_outside(command: str, typed: bool = False) -> tuple[list[str], bool]:
    """
    The paths a command writes to or deletes outside the workspace, the session's folder and temporary folders, as far
    as its own words say, and whether those are sure to be all of them. They aren't with a variable, a pattern that may
    lead elsewhere, code given to an interpreter, or a program that names an outside path or isn't known. None, for sure,
    is no promise about what the project's own code does (`python3 build.py`, `make`), which may write anywhere.
    `typed`: it's typed into a pane, whose folder isn't known, so what it writes to without a whole path isn't either.
    """
    found: dict[str, None] = {}
    try:
        reading = _Reading(found, typed)
        reading.walk(command, {workspace()})
    except (_Unknown, OSError, RuntimeError, ValueError):    # a RecursionError is a RuntimeError
        return list(found), False
    return list(found), reading.sure


def stays_inside(command: str, typed: bool = False) -> bool:
    """Whether a command that starts in the workspace, or is `typed`, is sure to name no write or delete outside (see above)."""
    paths, sure = writes_outside(command, typed)
    return sure and not paths


def without_comments(command: str) -> str:
    """A command without its comments, as a shell that runs a script reads it, or as it is where that isn't certain."""
    if "#" not in command or _NESTS.search(command):
        return command
    return _COMMENT.sub(lambda m: "" if m["comment"] else m[0], command)


def _temporary_folders() -> set[Path]:
    return {folder.resolve() for folder in (Path(tempfile.gettempdir()), *map(Path, _TEMPORARY))}


def _own_folders() -> set[Path]:
    """The folders where writing is ordinary: the workspace, the session's folder and temporary folders."""
    return _temporary_folders() | {folder.resolve() for folder in (workspace(), session_folder()) if folder is not None}


def _is_outside(path: Path, own: set[Path]) -> bool:
    if len(str(path)) > _LONGEST_PATH:
        raise OSError(errno.ENAMETOOLONG, "the path is too long")
    path = no_circle(no_circle(path).resolve())
    return path != Path("/dev/null") and not any(path == folder or folder in path.parents for folder in own)


class _Reading:
    """One reading of a command: the outside paths found so far, in order, and whether all of it could be read."""

    def __init__(self, found: dict[str, None], typed: bool = False) -> None:
        self.typed = typed
        self.own = _own_folders()
        # Writing in these is ordinary, deleting one of them whole isn't
        self.shared = _temporary_folders() - {workspace().resolve()}
        self.found = found
        self.sure = True
        self.links = False    # it has made a link, which a delete could go through

    def walk(self, command: str, folders: set[Path], depth: int = 0) -> None:
        """Read a command that runs in one of `folders`."""
        # To a zsh that's typed in, a # starts no comment
        plain = command if self.typed else without_comments(command)
        text = None if depth > 4 or PRIVATE_USE.search(command) else strip_heredocs(plain)
        taken = take_substitutions(text) if text is not None else None
        marked = mark_quoted(taken[0]) if taken else None
        if taken is None or marked is None or re.search(r"\b(?:PWD|HOME|CDPATH)=", command) or "CDPATH" in os.environ:
            raise _Unknown
        # A `cd` in a subshell, a pipe or a loop, or one that may not run, leaves other commands where they were
        apart = LONE_AMPERSAND.search(marked) or re.search(r"[()|]|\b(?:for|while|until|if|case)\b", marked)
        everywhere = set(folders)
        # Operators in quotes are still marked here, so they part nothing
        for at, segment in enumerate(split_for_danger(marked, redirects=True)):
            words = self._redirects(segment, folders)
            run = unwrapped(words)
            moves = run[:1] in (["cd"], ["pushd"])
            try:
                if moves:
                    led = self._led(run[1:], folders)
                    certain = not apart and (at == 0 or not re.search(r"[;\n]", marked)) and all(map(os.path.isdir, led))
                    folders = led if certain else folders | led
                    everywhere |= folders
                else:
                    self._segment(words, folders, depth)
            except _Unknown:
                self.sure = False    # another part may still name a path
                if moves:
                    raise    # where the rest of it runs isn't known
        for inner in taken[1]:
            self.walk(inner, everywhere, depth + 1)

    def _redirects(self, segment: list[str], folders: set[Path]) -> list[str]:
        """A segment's words without its redirects, whose files are looked at."""
        words: list[str] = []
        rest = iter(segment)
        for word in rest:
            if word not in REDIRECT_OPS:
                words.append(word.translate(MARKS_TO_TEXT))
                continue
            target = next(rest, "").translate(MARKS_TO_TEXT)
            if ">" in word and not (word.startswith(">&") and re.fullmatch(r"\d+|-", target)):
                try:
                    self._writes(target, folders)
                except _Unknown:
                    self.sure = False
        return words

    def _led(self, args: list[str], folders: set[Path]) -> set[Path]:
        there = [arg for arg in args if arg not in ("-P", "-L", "--")]
        to = _THIS_FOLDER.sub(".", there[0]) if there else "~"
        if len(there) > 1 or to.startswith("-") or _unread(to) or GLOB.search(to):
            raise _Unknown
        led = {folder / _expanded(to) for folder in folders}
        # Through a link, `cd ..` goes to where the link is
        return led | {Path(os.path.normpath(path)) for path in led} if ".." in Path(to).parts else led

    def _segment(self, words: list[str], folders: set[Path], depth: int) -> None:
        """One command, without its redirects."""
        run = unwrapped(words)
        before = words[:len(words) - len(run)] if run else words
        self._names_nothing_outside([word.partition("=")[2] for word in before if ASSIGNMENT.match(word)], folders,
                                    unread=bool(run))
        settings = [*before, *(run[1:] if run and os.path.basename(run[0]) in EXPORTS else [])]
        if any((name := ASSIGNMENT.match(word)) and name[1] not in SAFE_ENV and CHANGES_PROGRAMS.fullmatch(name[1])
               for word in settings):
            raise _Unknown    # npm_config_global=true
        started = {os.path.basename(word) for word in before}
        self._names_nothing_outside([word for word in before if not ASSIGNMENT.match(word) and os.path.basename(
            word) not in WRAPPERS.keys() | SHELL_KEYWORDS], folders)    # time -o ~/x
        if any(re.match(r"-[CDS]|--(?:chdir|split-string|chroot)", word) for word in before) or "sudo" in started and any(
                re.match(r"-[A-Za-z]*i|--l", word) for word in before):
            raise _Unknown    # env -C, sudo -D and sudo -i run it in another folder
        if run[:2] == ["uv", "run"]:
            run = run[2:]
            if not run or run[0].startswith("-"):
                raise _Unknown
        if not run:
            if started & {"sudo", "doas"}:
                raise _Unknown    # a shell, which reads its commands from the input
            return
        program, args = os.path.basename(run[0]), run[1:]
        if _unread(run[0]):
            raise _Unknown
        named = "/" not in run[0] or os.path.dirname(run[0]) in PROGRAM_FOLDERS
        if program in EXPORTS:
            self._names_nothing_outside([arg.partition("=")[2] for arg in args if ASSIGNMENT.match(arg)], folders)
            return
        if named and (program in _WRITES_NOTHING or program in PLAIN_READERS and _only_reads(program, args)):
            return
        if "xargs" in started:
            raise _Unknown
        if program == "eval":
            self.walk(" ".join(args), folders, depth + 1)
            if re.search(r"\b(?:cd|pushd)\b", " ".join(args)):
                raise _Unknown    # the rest runs where it went
            return
        if program in SHELLS and (at := shell_text_index(args)) is not None:
            self._names_nothing_outside(args[:at], folders)    # --rcfile
            if program not in ("sh", "bash") and any("#" in arg for arg in args[at:at + 1]):
                raise _Unknown    # `zsh -ic` has no comments
            self.walk(" ".join(args[at:at + 1]), folders, depth + 1)
            return
        if program == "git":
            folders, args = self._git(args, folders)
            if git_safe(args):
                return
        if any(_is_outside(folder, self.own) for folder in folders) and program not in _WRITES_ALL | _WRITES_LAST:
            raise _Unknown    # it may write where it runs
        if self.typed and program not in _WRITES_ALL | _WRITES_LAST and not (named and _runs_project(program, args)):
            raise _Unknown
        if args and args[0] in _TAKE_MESSAGES.get(program, ()):
            return
        if INTERPRETER.fullmatch(program) or program in SHELLS:
            if not _runs_a_file(program, args):
                raise _Unknown
        elif not named:
            args = run    # a script of the project's, if it's in here
        elif program in _WRITES_ALL:
            self._writes_each([arg for arg in args if not arg.startswith("-")], folders, deletes=program in DELETERS | {"trash"})
            args = [arg for arg in args if arg.startswith("-")]
        elif program in _WRITES_LAST:
            self._copies(args, folders)
            if program == "ln":
                self.links = True
                if any(".." in Path(arg).parts for arg in args[:-1]):
                    raise _Unknown    # it leads there from the link's folder, not from this one
            # A link to a place outside, which a later part of the command could write through
            args = [arg for arg in args if program == "ln" or arg.startswith("-")]
        elif not _works_here(program, args):
            raise _Unknown
        elif program == "find" and (deleted := targets_of_find(args)) is not None:
            self._writes_each(deleted, folders, deletes=True)
        self._names_nothing_outside(args, folders)

    def _git(self, args: list[str], folders: set[Path]) -> tuple[set[Path], list[str]]:
        """Where git works and what it does, after the options before its subcommand."""
        while args and args[0].startswith("-"):
            if args[0] == "-C":
                folders, args = self._led(args[1:2], folders), args[2:]
            elif args[0] in ("--no-pager", "-P"):
                args = args[1:]
            else:
                raise _Unknown    # -c can name a program to run
        return folders, args

    def _copies(self, args: list[str], folders: set[Path]) -> None:
        names = [arg for arg in args if not arg.startswith("-")]
        if any(re.match(r"-[A-Za-z]*t|--t", arg) for arg in args) or any(map(_unread, args)):
            raise _Unknown    # -t names the folder in more than one way
        if len(names) == 1:
            names.append(".")    # `ln -s ../x` makes it here
        *sources, target = names or [""]
        self._writes(target, folders)
        for folder in folders:
            into = folder / _expanded(target)
            if into.is_dir():
                # A link there with the name of what's copied is written through
                copied = [path for source in sources for path in (
                    _matches(folder, source) if GLOB.search(source) else [Path(source)])]
                self._writes_each([str(into / path.name) for path in copied], {folder})

    def _writes_each(self, names: Iterable[str], folders: set[Path], deletes: bool = False) -> None:
        unknown = False
        for name in names:
            try:
                self._writes(name, folders, deletes)
            except _Unknown:
                unknown = True
        if unknown:
            raise _Unknown

    def _writes(self, name: str, folders: set[Path], deletes: bool = False) -> None:
        """Note a path that's written to, or `deletes`, when it's outside."""
        name = _THIS_FOLDER.sub(".", name)
        if not name or _unread(name) or deletes and self.links or self.typed and not _expanded(name).startswith("/"):
            raise _Unknown
        for folder in folders:
            path = folder / _expanded(name)
            matches = [path]
            if deletes and path.resolve() in self.shared:
                self.found[str(path)] = None
            if GLOB.search(name):
                if GLOB.search(os.path.dirname(name)):
                    raise _Unknown    # it can go through a link
                matches = [path.parent, *_matches(folder, name)]
            for match in matches:
                if _is_outside(match, self.own):
                    self.found[str(path if match == path.parent else match.resolve())] = None

    def _names_nothing_outside(self, args: Iterable[str], folders: set[Path], unread: bool = True) -> None:
        """Raise when an argument of a program, or a piece of one (`of=x`, `-ox`), is or may be a path outside."""
        for arg in args:
            arg = _ADDRESS.sub(" ", _THIS_FOLDER.sub(".", arg))
            if unread and _unread(arg):
                raise _Unknown
            pieces = {arg, *_BETWEEN.split(arg)}
            if grouped := re.match(r"-[A-Za-z]+(?=[/~.])", arg):
                pieces.add(arg[grouped.end():])    # -xzC/usr/local
            for piece in pieces - {""}:
                for folder in folders:
                    if _is_outside(folder / _expanded(piece), self.own) or GLOB.search(piece) and any(
                            _is_outside(path, self.own) for path in _matches(folder, piece)):
                        raise _Unknown


def _expanded(name: str) -> str:
    """A path with its ~. Raises for the home folder of a user there isn't, or zsh's own forms (~+, ~name)."""
    path = os.path.expanduser(name)
    if path.startswith("~"):
        raise _Unknown
    return path


def _matches(folder: Path, pattern: str) -> list[Path]:
    """What a pattern stands for now. Raises for one that's too much to look up, and for `.*`, which can be the folder above."""
    parts = Path(pattern).parts
    if parts and re.match(r"[.\[]", parts[-1]) or sum(bool(GLOB.search(part)) for part in parts[:-1]) > 1:
        raise _Unknown
    matches = glob.glob(os.path.join(folder, _expanded(pattern)))
    if len(matches) > _MOST_MATCHES:
        raise _Unknown
    return [Path(match) for match in matches]


def _unread(word: str) -> bool:
    """Whether only running the command fills in a part of a word."""
    return bool(FILLED_IN.search(word) or UNREAD.search(word))


def _only_reads(program: str, args: list[str]) -> bool:
    rule = SAFE_COMMANDS.get(program, False)
    return rule is None or (rule is not False and bool(rule(args)))


def _runs_a_file(program: str, args: list[str]) -> bool:
    """Whether an interpreter is certain to run a file or a known module, and no code from its arguments or its input."""
    python = program.startswith("python")
    plain = set("bBEIOqsSuv" if python else _INTERPRETER_OPTIONS.get(program, ""))
    for i, arg in enumerate(args):
        if arg == "--version":
            return True
        if python and arg == "-m":
            return args[i + 1:i + 2] != [] and args[i + 1] in _MODULES
        if not arg.startswith("-"):
            return True
        if arg == "-" or not set(arg[1:]) <= plain:
            return False    # its value could pass for the file
    return False


def _runs_project(program: str, args: list[str]) -> bool:
    if program not in _RUNS_PROJECT:
        return False
    subcommands = _RUNS_PROJECT[program]
    return subcommands is None or args[:1] != [] and args[0] in subcommands


def _works_here(program: str, args: list[str]) -> bool:
    """Whether a program is known to write only where it runs, or where its arguments say."""
    if program == "sed":
        return sed_reads([arg for arg in args if arg and not re.match(r"-i|--in-place", arg)])
    if program == "find":
        return not any(re.match(r"-(?:exec|ok|fprint|fls|L|follow)", arg) for arg in args)
    if program in ("source", "."):
        return len(args) == 1 and args[0].endswith("bin/activate")
    if program not in _WORKS_HERE or _FROM_INPUT.search(" ".join(args)):
        return False
    if program in ("make", "ninja") and any(map(_INSTALLS.fullmatch, args)):
        return False
    if program == "git" and args[:1] == ["clone"] and any(map(_CLONES_ELSEWHERE.fullmatch, args)):
        return False
    subcommands = _WORKS_HERE[program]
    return subcommands is None or (
        args[:1] != [] and args[0] in subcommands and not any(map(_ELSEWHERE.fullmatch, args)))


# ---------------------------------------------------------------------------
# What was read from the network
# ---------------------------------------------------------------------------

# The sites and connections read from, by conversation, in the order they were first read. Kept here and not in a
# context variable: a tool runs in a copy of its caller's context, so what it sets there is lost
_reads: dict[str, dict[str, None]] = {}
_reads_lock = threading.Lock()


def _reader() -> str:
    """
    Who the reads count for: the whole conversation, so its helpers and tasks too, and later requests, which still have
    the page in front of them. Outside a chat, the workspace.
    """
    from modulus.core.sessions.bus import current_conversation
    return current_conversation() or str(permission_workspace())


def note_read(source: str) -> None:
    """Remember that a site (its host) or a connection is about to be read from."""
    with _reads_lock:
        _reads.setdefault(_reader(), {})[source[:200]] = None


def read_from() -> list[str]:
    """The sites and connections read from so far, the last MOST_SITES of them."""
    with _reads_lock:
        sources = list(_reads.get(_reader(), {}))
    left = len(sources) - MOST_SITES
    return sources if left <= 0 else [f"[{left} earlier ones]", *sources[left:]]
