# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Reading a shell command as the shell would: its here-documents, quotes, substitutions, loops and variables, its
segments, and the folder each one runs in. Text in, parts out: what may run is decided elsewhere (rules.py).
"""

import errno
import itertools
import math
import os
import re
import shlex
from collections import Counter
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from code_tools.approvals.paths import decides_what_runs
from code_tools.approvals.saved_rules import permission_workspace, workspace_or_start
from code_tools.state import readable_outside, workspace

SEPARATORS = {"&&", "||", ";", "|", ";;"}


# Environment variables that change which code runs: a command setting them asks first
ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=")
# Settings a command may start with and still run without asking. Any other (GIT_EXTERNAL_DIFF, GIT_CONFIG_*,
# LD_PRELOAD, PATH, ...) can make an allowed program run something else, so the command asks
SAFE_ENV = {"PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "PYTHONUNBUFFERED", "CI", "NO_COLOR", "FORCE_COLOR", "TERM",
            "TZ", "LANG", "LC_ALL", "NODE_ENV", "RUST_BACKTRACE", "GOFLAGS", "PYTEST_ADDOPTS"}


SHELL_BEHAVIOR_VARS = {"IFS", "CDPATH", "BASH_ENV", "ENV", "PROMPT_COMMAND", "PS4", "SHELLOPTS", "BASHOPTS", "GLOBIGNORE"}


# Of SAFE_ENV, the ones that can still load other code. A test run may start with them, but they aren't left out of
# what the person allows
LOADS_CODE = {"PYTHONPATH", "PYTEST_ADDOPTS", "GOFLAGS"}
# Settings that change what runs whatever their value is
CHANGES_PROGRAMS = re.compile(r"(?:LD|DYLD|BASH|GIT|PYTHON|NODE|RUBY|PERL|NPM_CONFIG)\w*|PATH|SHELL", re.IGNORECASE)
# A switch or a number names no program, file or option
SWITCH_VALUE = re.compile(r"\d*|true|false|yes|no|on|off", re.IGNORECASE)

# Names that can change what a program that only reads (PLAIN_READERS in rules.py) runs, loads or writes, on top
# of CHANGES_PROGRAMS: where programs, libraries and settings are found (GCONV_PATH, HOME, XDG_CONFIG_HOME,
# RIPGREP_CONFIG_PATH), programs others start (PAGER, EDITOR, SSH_ASKPASS, LESSOPEN), options added to a program's own,
# and logs the loader or allocator writes
REACHES_PROGRAMS = re.compile(r"\w*(?:PATH|PAGER|EDITOR|ASKPASS|COMMAND|CMD|OPTIONS|OPTS|FLAGS|CONFIG|CONF|HOME|FILE|"
                               r"DIR|SHELL|(?i:PROXY))|VISUAL|BROWSER|LESS\w*|XDG_\w*|(?i:MALLOC)\w*|GLIBC\w*|"
                               r"OPENSSL\w*|PWD|OLDPWD|SSH\w*|COMMAND_MODE|TOOLCHAINS|SDKROOT|MAGIC|HOSTALIASES|"
                               r"POSIXLY_CORRECT")

SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "csh", "tcsh"}


def has_short_flag(arg: str, flag: str) -> bool:
    return arg.startswith("-") and not arg.startswith("--") and flag in arg[1:]


GIT_VALUES = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"}


def joined_tokens(tokens: list[str]) -> str:
    """Tokens as a key, quoted where they hold spaces, so `a 'b c'` and `a b c` aren't the same one."""
    return " ".join(shlex.quote(token) if re.search(r"\s", token) else token for token in tokens)


# Shell words that set variables for the commands after them
EXPORTS = {"export", "declare", "typeset", "readonly", "local"}

# ssh's options without a value, and with one, that don't run anything here or open a tunnel
_SSH_FLAGS = set("46anqTtvxCk")
_SSH_VALUES = set("pli")
_SSH_SETTINGS = {"batchmode", "connecttimeout", "connectionattempts", "loglevel", "requesttty",
                 "serveraliveinterval", "serveralivecountmax"}
_SSH_HOST = re.compile(r"[A-Za-z0-9_][\w.@:-]*")


def ssh_parts(args: list[str]) -> tuple[str | None, str, bool]:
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


_HEREDOC = re.compile(r"<<(-?)[ \t]*(?:'([^'\n]+)'|\"([^\"\n]+)\"|(\\?)(\w+))")


def strip_heredocs(command: str) -> str | None:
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


def prepare_command(command: str) -> str | None:
    """The command as it is checked: here-documents removed and the harmless 2>&1 and 2>/dev/null dropped."""
    if PRIVATE_USE.search(command):
        return None    # it could pass for one of the marks below
    stripped = strip_heredocs(command)
    if stripped is None:
        return None
    # As words of their own: `a2>&1x` writes the file 1x
    return re.sub(r"(?<![^\s;&|()])2>(?:&1|/dev/null)(?![^\s;&|()`])", " ", stripped)


# Stands in a command for the output of a $(...) or backticks in it, which can be any text
SUBSTITUTED = "\ue000"
# After SUBSTITUTED: it's the folder a `mktemp -d` just made. By itself, a variable holding that folder
TEMP_FOLDER = "\ue001"
# The output of a command that prints no option: names of files, commits or branches
LISTED_OUTPUT = SUBSTITUTED + "\ue002"
ANY_TEXT = re.compile("\ue000(?!\ue002)")
_OPERATORS = "();<>|&\n"
# Stand for an operator, the $ of a variable or the = of a setting that quotes or a backslash make plain text
_AS_TEXT = {ord(c): 0xE100 + ord(c) for c in _OPERATORS + "$="}
# The $ of a variable in double quotes: its value stays one word there
QUOTED_DOLLAR = "\ue200"
MARKS_TO_TEXT = {**{mark: c for c, mark in _AS_TEXT.items()}, ord(QUOTED_DOLLAR): "$"}
PRIVATE_USE = re.compile("[\ue000-\uf8ff]")
_BEFORE_COMMENT = " \t\r\n" + _OPERATORS
# Allowed programs that some options make write, delete or show secrets: their rules look for those options, which a
# substitution's output could hold (and ssh's arguments run on the other host)
OPTIONS_MATTER = {"find", "sed", "ps", "ssh"}
# An argument that may turn into another option than it reads as: `$UNSET-delete`, `-$X`, `{-delete,x}`, `${X:--delete}`
HIDES_OPTION = re.compile(r"^(?:\$(?:\w+|\{\w+\}|[@*!]))+-|^-[^=]*\$|^(?:-+\w*)?\{[^}]*,|\$\{(?!\w+\})")
MAX_NESTING = 8


def take_substitutions(text: str, start: int = 0, depth: int = 0, inside: bool = False) -> tuple[str, list[str], int] | None:
    """
    The text with SUBSTITUTED in place of each $(...) and backticks, the commands inside those, and where it
    stopped: the end or, `inside` a $(...), its closing parenthesis. None when it can't be read for certain
    (unclosed, a comment, $'...', ${x:-...}, arithmetic, a subshell), so the command asks.
    """
    if depth > MAX_NESTING:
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
            if take_substitutions(contents, 0, depth + 1) is None:
                return None
            inner.append(contents)
            out.append(SUBSTITUTED)
            i = m.end()
        elif text.startswith("$(", i):
            found = take_substitutions(text, i + 2, depth + 1, inside=True)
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


def split_command(command: str, outer: Known | None = None) -> tuple[list[list[str]], list[str], Known] | None:
    """
    A command's parts, as _parse gives them, the commands in its substitutions, and what the variables hold in those;
    None if it can't be read. `outer` is for a command in a substitution: the variables of the one around it.
    """
    cleaned = prepare_command(command)
    if cleaned is None:
        return None
    inner: list[str] = []
    if "`" in cleaned or "$(" in cleaned:
        # Quotes nest in a substitution, which finding here-documents doesn't follow
        found = None if "<<" in command else take_substitutions(cleaned)
        if found is None:
            return None
        cleaned, inner, _ = found
        marks = iter([SUBSTITUTED + TEMP_FOLDER if _MAKES_TEMP_FOLDER.fullmatch(part)
                      else "$PWD" if part.strip() == "pwd"
                      else LISTED_OUTPUT if lists_names(part) else SUBSTITUTED for part in inner])
        cleaned = re.sub(SUBSTITUTED, lambda mark: next(marks), cleaned)
    parsed = _parse(cleaned, outer=outer)
    if parsed is None:
        return None
    segments, known = parsed
    # A file a substitution redirects to is in the folder the command is in by then
    if any(re.search("[<>]", prepare_command(part) or ">") for part in inner) and not _stays_inside(segments):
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


def lists_names(command: str) -> bool:
    """
    Whether a command prints only names of files, commits or branches, so none of its output is an option: one of git's
    commands for that, through nothing but filters that leave out whole lines.
    """
    lexed = _lex(prepare_command(command) or "", files=True)
    if not lexed or not lexed[0] or lexed[1]:
        return False
    first, *filters = lexed[0]
    if any(re.search(rf"^[*?\[]|\{{|[${QUOTED_DOLLAR}](?=[\w{{@*!?#$-])|[{SUBSTITUTED}`]", word)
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
        resolved = no_circle(no_circle(root / target).resolve())
        if not writing and readable_outside(resolved):
            return True
        inside = resolved.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return False
    return not (writing and (".modulus" in map(str.casefold, inside.parts) or decides_what_runs(resolved)))


def mark_quoted(text: str) -> str | None:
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
            out.append(QUOTED_DOLLAR if c == "$" else c.translate(_AS_TEXT))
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
    marked = mark_quoted(command)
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
            target = tokens[i].translate(MARKS_TO_TEXT) if i < len(tokens) else ""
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
        name.isupper() and (CHANGES_PROGRAMS.fullmatch(name) or REACHES_PROGRAMS.fullmatch(name)))


def _read_names(words: list[str]) -> list[str] | None:
    """The variables a `read` in a loop's condition sets (`IFS= read -r line`), or None when it's anything else."""
    if words[0].startswith("IFS=") and not re.search(rf"[${QUOTED_DOLLAR}{SUBSTITUTED}]", words[0]):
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
                known = all(word == LISTED_OUTPUT or _LOOP_WORD.fullmatch(word) for word in words[3:])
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
               for words in map(unwrapped, segments) if words and words[0] in ("cd", "pushd", "popd", "builtin"))


def _literal_settings(words: list[str], at: int) -> list[_Set] | None:
    """What a part that only sets variables sets, or None when it has to be asked about as it is."""
    sets = []
    for word in words:
        name, _, value = word.partition("=")
        literal = re.fullmatch(rf"[\w./+{LISTED_OUTPUT}{TEMP_FOLDER}-]+", value)
        # Shell-only variables change how later commands run, and one the environment has (PATH, ...) how programs do
        if name not in SAFE_ENV and (name in SHELL_BEHAVIOR_VARS or name in os.environ or not literal
                                     or _SHELL_FILLS_IN.fullmatch(name)):
            return None
        if name in LOADS_CODE and name in os.environ:
            return None    # programs get it already, so they get the new value too
        # A folder of its own and a list of names keep their marks: the text isn't known, but what it is
        unknown = not literal or (SUBSTITUTED in value and value not in (SUBSTITUTED + TEMP_FOLDER, LISTED_OUTPUT))
        sets.append(_Set(name, None if unknown else value, at))
    return sets


# Shell commands that can set a variable in a way that isn't followed here
SETS_VARIABLES = EXPORTS | {"read", "printf", "eval", "source", ".", "let", "mapfile", "readarray", "getopts", "unset",
                              "set", "shopt", "alias", "trap", "hash", "enable", "command", "builtin", "select"}
VARIABLE = re.compile(rf"[${QUOTED_DOLLAR}](?:(\w+)|\{{(\w+)\}})")
_MAKES_TEMP_FOLDER = re.compile(r"\s*mktemp\s+-d(?:\s+-t\s+[A-Za-z0-9_][\w.-]*)?\s*")
# More ways to fill in a part's variables than this, and they count as any text
_MAX_WAYS = 64


def _sets_variables(words: list[str]) -> bool:
    words = unwrapped(words)
    return bool(words) and os.path.basename(words[0]) in SETS_VARIABLES


def _formats_files(words: list[str]) -> bool:
    """`go fmt` and the like: they run without asking by themselves, but a loop that writes files asks."""
    words = unwrapped(words)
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
        plain = {value for value in values if value == LISTED_OUTPUT or (value and SUBSTITUTED not in value)}
        around = known.get(name, set())
        known[name] = plain | around if understood and len(plain) == len(values) and around is not None else None
    # What ${a[x]} and ${a:x} make of any text can run commands
    if (SUBSTITUTED in command or any(texts is None or LISTED_OUTPUT in texts for texts in known.values())) and any(
            re.search(rf"[${QUOTED_DOLLAR}]\{{(?!\w+\}})", word) for _, part in left for word in part.words):
        return None

    segments: list[list[str]] = []
    for at, part in left:
        words = _own_folders_deleted(part.words, folders) or part.words
        used = {a or b for word in words for a, b in VARIABLE.findall(word)} & known.keys()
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
    targets = [VARIABLE.fullmatch(word) for word in words[1 + len(flags):]]
    if not targets or not all(target and (target[1] or target[2]) in folders for target in targets):
        return None
    return ["rm", *flags, *[TEMP_FOLDER] * len(targets)]


def _filled_in(words: list[str], values: dict[str, str], used: set[str]) -> list[str]:
    """A part's words with these values for its variables, and SUBSTITUTED after a word with one of the other `used`."""
    filled = []
    for word in words:
        names = {a or b for a, b in VARIABLE.findall(word)}
        text = VARIABLE.sub(lambda m: values.get(m[1] or m[2], m[0]), word)
        # Outside quotes, a file a pattern finds (`a -delete`) can be more than one word
        splits = any(m[0][0] == "$" and re.search(r"[*?]", values.get(m[1] or m[2], ""))
                     for m in VARIABLE.finditer(word))
        if splits or (names & used) - values.keys():
            text += SUBSTITUTED
        if text.startswith("PATH="):
            text = text.replace(chr(_AS_TEXT[ord("$")]), "\\$")    # '$PATH' in single quotes isn't the variable
        if text or not names:    # an unquoted variable without a value is no word at all
            filled.append(text.translate(MARKS_TO_TEXT))
    return filled


def command_segments(command: str, files: bool = True) -> list[list[str]] | None:
    """The commands a command without substitutions runs (see _parse)."""
    parsed = _parse(command, files)
    return None if parsed is None else parsed[0]


# Allowed programs that run code of the folder they work in, or programs that its settings name: tests and builds, and
# git (core.fsmonitor)
RUNS_FOLDERS_CODE = {"git", "pytest", "mypy", "python", "python3", "npm", "npx", "tsc", "eslint", "pyright", "go", "cargo", "uv",
                      "modulus"}
# A command that begins with a `cd` and goes on in that folder
_BEGINS_WITH_CD = re.compile(r"\s*cd\s+[^\s;&|()<>]+\s*(?:&&|;|\n)")
# Text whose value isn't there to read: a variable, a substitution, a brace list. For `search`: a list is found by its last {,
# so that a word of many isn't read again to its end from each one
UNREAD = re.compile(rf"\$[\w{{(@*]|`|\{{[^{{}}]*,|{SUBSTITUTED}")
# Links that lead back up give a folder ever more names
MOST_FOLDERS = 100
PWD = re.compile(r"\$PWD\b|\$\{PWD\}")
GLOB = re.compile(r"[*?\[]")


def with_brackets_closed(pattern: str) -> str:
    """
    A pattern with each [ that nothing closes written as [[], which matches the same: fnmatch reads on to the end of the
    pattern from every one.
    """
    at = pattern.find("[")
    while at >= 0:
        first = at + 2 if pattern.startswith("!", at + 1) else at + 1
        # A ] right at the start is one of the characters
        end = pattern.find("]", first + 1 if pattern.startswith("]", first) else first)
        if end < 0:
            return pattern[:at] + pattern[at:].replace("[", "[[]")
        at = pattern.find("[", end)
    return pattern


def no_circle(path: Path) -> Path:
    """The path itself. Raises OSError when links in it go in a circle: from Python 3.13 on, Path.resolve() doesn't."""
    try:
        path.stat()
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise
    return path


def inside_checkout(path: Path) -> bool:
    """Whether a path is in the workspace or the checkout it came from."""
    try:
        path = no_circle(no_circle(path).resolve())
        if path != path.resolve():
            return False    # resolve() can leave the links after a circle as they are: nowhere/../circle/../link
    except (OSError, RuntimeError, ValueError):
        return False    # links in a circle, or a name that's too long
    # Not `root in path.parents`, which writes each of them out
    return any(path.parts[:len(root.parts)] == root.parts for root in {workspace_or_start(), permission_workspace()})


def folders_run_in(command: str, segments: list[list[str]], start: Collection[Path] | None = ()) -> set[Path] | None:
    """
    The folders a command's parts may run in, all of them in the workspace or the checkout it came from: `start` (the
    workspace when it's empty) and where each `cd` leads. None when one may lead elsewhere, or can't be told.
    """
    if start is None:
        return None
    folders = set(start) or {workspace_or_start()}
    targets: list[str] = []
    for words in map(unwrapped, segments):
        if words and words[0] in ("cd", "pushd", "popd", "builtin"):
            args = [PWD.sub(".", word) for word in words[1:] if word not in ("-P", "-L", "--")]
            if words[0] != "cd" or len(args) != 1 or args[0].startswith("-") or GLOB.search(args[0]) or (
                    UNREAD.search(args[0]) or "CDPATH" in os.environ):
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
            if len(led) > MOST_FOLDERS or not all(map(inside_checkout, led)):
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


# A shell that reads its commands from a here-document
SHELL_READS_HEREDOC = re.compile(r"\b(?:ba|z|da|k|c|tc)?sh\b[^\n]*<<")

# Programs that run the command after them: their one-letter options that take a value, and their long ones
WRAPPERS: dict[str, tuple[str, set[str]]] = {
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
SHELL_KEYWORDS = {"do", "then", "else", "elif", "if", "while", "until", "{", "!"}
# The last four are zsh's, which a terminal pane may run
REDIRECT_OPS = {">", ">>", ">|", "&>", "&>>", ">&", "<", "<<", "<<<", "<>", ">>|", "&>|", "&>>|", ">&|"}
_OPERATOR = re.compile(r"(?:&>>|&>|>&|>>|>)\|?|<<<|<<|<>|<|&&|\|\||;;|[();|&\n]")
SUBSHELL_CMD = re.compile(r"\$\(([^()]+)\)|`([^`]+)`")


def split_for_danger(command: str, redirects: bool = False) -> list[list[str]]:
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
            if toks := chunk.split():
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
        if tok in REDIRECT_OPS:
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


def unwrapped(tokens: list[str]) -> list[str]:
    """The command a segment really runs, without settings, shell keywords and wrappers (sudo -u x, timeout 60)."""
    while tokens:
        name = os.path.basename(tokens[0])
        if ASSIGNMENT.match(tokens[0]) or name in SHELL_KEYWORDS:
            tokens = tokens[1:]
            continue
        if name not in WRAPPERS:
            break
        letters, words = WRAPPERS[name]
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


def read_by_shell(command: str) -> str:
    """The commands a shell reads from a here-document or a here-string, or ""."""
    found = SHELL_READS_HEREDOC.search(command) or re.search(r"<<[^\n]*\|\s*(?:ba|z|da|k)?sh\b", command)
    after = command[found.end():] if found else ""
    return after.strip(" '\"") if found and found[0].endswith("<<<") else after.partition("\n")[2]


def after_options(words: list[str]) -> Iterator[list[str]]:
    """The words from the first that isn't an option on. One after an option may be its value, so the next is given too."""
    for i, word in enumerate(words):
        if not word.startswith("-"):
            yield words[i:]
            if not i or not words[i - 1].startswith("-"):
                return


def inner_commands(command: str, paths: bool = False) -> Iterator[tuple[list[str], str | None]]:
    """
    Every part of a command, with the ones it runs through ssh, a shell, sudo, xargs or $(...), and the ssh host. With
    `paths`, a program is given as it's written, not by its name alone.
    """
    def walk(text: str, host: str | None, depth: int) -> Iterator[tuple[list[str], str | None]]:
        if depth > 4:
            return
        for match in SUBSHELL_CMD.finditer(text):
            yield from walk(match.group(1) or match.group(2), host, depth + 1)
        for tokens in split_for_danger(strip_heredocs(text) or text):
            tokens = unwrapped(tokens)
            if not tokens:
                continue
            program, args = os.path.basename(tokens[0]), tokens[1:]
            yield [tokens[0] if paths else program, *args], host
            if program == "ssh":
                there, remote, _ = ssh_parts(args)
                yield from walk(remote, there or "another host", depth + 1)
            elif program == "eval":
                yield from walk(" ".join(args), host, depth + 1)
            elif program in SHELLS:
                at = next((i for i, a in enumerate(args) if has_short_flag(a, "c")), len(args))
                yield from walk(" ".join(args[at + 1:at + 2]), host, depth + 1)
    return walk(command, None, 0)
