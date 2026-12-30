# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What a command deletes outside the workspace, the session's folder and temporary folders, and which saved rules name it.
Only text is read, nothing is run, and what can't be read counts as outside.
"""

import fnmatch
import glob
import os
import re
import shlex
import tempfile
from collections.abc import Callable, Collection, Iterable
from pathlib import Path
from typing import NamedTuple

from code_tools.permissions import _folder, _too_broad
from code_tools.shell_read import (
    _GLOB,
    _MOST_FOLDERS,
    _PWD,
    _UNREAD,
    SHELLS,
    SUBSTITUTED,
    TEMP_FOLDER,
    _closed,
    _has_short_flag,
    _inner_commands,
    _split,
)
from code_tools.state import session_folder

# Where temporary files go besides $TMPDIR
_TEMPORARY = ("/tmp",)
_DELETERS = {"rm", "rmdir", "unlink", "shred", "truncate"}
# These change what a link leads to; the others delete the link
_THROUGH_LINKS = {"shred", "truncate", "rsync"}
# What these are told is only text or names: any other program may run a delete it's given (`caffeinate rm -rf x`)
_RUNS_NOTHING = {"echo", "printf", "grep", "egrep", "fgrep", "rg", "ls", "cat", "head", "tail", "wc", "sort", "diff", "sed", "which",
                 "type", "man", "git", "gh", "touch", "mkdir", "test", "[", "cd"}
# What ssh, eval and a shell's -c run is found as parts of its own, down to four of them in each other
_READ_AS_PARTS = {"ssh", "eval", *SHELLS}
_NESTED = re.compile(r"\beval\b|\b\w*sh\s+-\w*c\b")
_MAY_DELETE = re.compile(r"\b(?:rm|rmdir|unlink|shred|truncate)\b|-delete\b|\bworktree\b|--del(?!ay)|--remove-s")
# Options of env, sudo and git that make a program work in another folder. Read from the last of these names before one, so
# a text of many isn't read to its end from each
_ELSEWHERE = re.compile(r"\b(?:env|sudo|git)\b(?:(?!\b(?:env|sudo|git)\b)[^;|&\n])*\s(?:-\w*[CDR]\b|--chdir\b|--chroot\b)")
# A loop or a function can go through its `cd ..` more than once
_AGAIN = re.compile(r"\b(?:for|while|until|function)\b|\(\s*\)")

Part = tuple[list[str], str | None]
# Where a command's parts may run. None: somewhere that can't be told
Places = set[Path | None]


class Deleted(NamedTuple):
    """Something a command deletes outside: as the command says it, and where that is (None: it can't be read)."""
    text: str
    path: Path | None = None
    # The other machine it's on: no rule names a path there
    host: str | None = None


def is_outside(path: Path) -> bool:
    """Whether a resolved path is outside the workspace, the session's folder and the temporary folders."""
    if any(path.parts[:len(root.parts)] == root.parts for root in (_folder(), session_folder()) if root is not None):
        return False
    # Not `in path.parents`, which writes each of them out
    temps = [Path(temp).resolve() for temp in (tempfile.gettempdir(), *_TEMPORARY)]
    return not any(path != temp and path.parts[:len(temp.parts)] == temp.parts for temp in temps)


def deleted_outside(command: str, start: Collection[Path] | None = ()) -> list[Deleted]:
    """All that a command deletes outside. `start`: the folders it may begin in (empty: the workspace; None: unknown)."""
    parts = _parts(command)
    return _deletes(parts, command, _places(parts, command, start), _makes_links(parts))


def rules_for(command: str, segments: list[list[str]], allow: list[str],
              start: Collection[Path] | None = ()) -> Callable[[list[str]], list[str]]:
    """
    Which of the `allow` rules count for a part of a command: all of them, but for one that deletes something outside
    only those that name each thing it deletes there.
    """
    text = re.sub(r"[\\'\"]", "", " ".join([command, *(word for words in segments for word in words)]))
    if not allow or not _MAY_DELETE.search(text):
        return lambda words: allow
    parts = _parts(command)
    places, links = _places(parts, command, start), _makes_links(parts)

    def count(words: list[str]) -> list[str]:
        gone = _deletes(list(_inner_commands(shlex.join(words))), command, places, links)
        return [rule for rule in allow if all(_names(rule, item) for item in gone)]
    return count


def _parts(command: str, depth: int = 0) -> list[Part]:
    """Every part of a command (see _inner_commands), with its variables filled in where they can be."""
    split = _split(command) if depth < 5 else None
    if split is None:
        return list(_inner_commands(command))
    segments, inner, _ = split
    return [part for words in segments for part in _inner_commands(shlex.join(words))] + [
        part for text in inner for part in _parts(text, depth + 1)]


def _makes_links(parts: Iterable[Part]) -> bool:
    """Whether a command makes a link on the way, which can lead anywhere once it deletes something."""
    return any(words[0] in ("ln", "mount") for words, _ in parts)


def _places(parts: Iterable[Part], command: str, start: Collection[Path] | None) -> Places:
    """
    Every folder the parts of a command may run in: where it starts, and where each `cd` leads from any of them. Which
    `cd` comes before which part isn't followed, so a delete is only inside when it is from each of them.
    """
    places: Places = {None} if start is None else set(start) or {_folder()}
    if _ELSEWHERE.search(re.sub(r"[\\'\"]", "", command)):
        places.add(None)
    for (program, *args), host in parts:
        if program == "builtin":
            program, *args = args or [""]
        if host or program not in ("cd", "pushd", "popd"):
            continue
        to = [_PWD.sub(".", arg) for arg in args if arg not in ("-P", "-L", "--")] or ["~"]
        folder = os.path.expanduser(to[0])
        if program == "popd" or len(to) > 1 or folder.startswith(("-", "+", "~")) or _GLOB.search(folder) or (
                _UNREAD.search(folder)) or not os.path.isabs(folder) and (
                "CDPATH" in os.environ or "CDPATH" in command or ".." in folder and _AGAIN.search(command)):
            places.add(None)
            continue
        led = {place / folder for place in places if place is not None} or {Path(folder)}
        # `cd ..` in a link's folder goes to where the link is, `cd -P ..` to above where it leads
        places |= {path.resolve() for path in led} | {Path(os.path.normpath(path)) for path in led} if (
            os.path.isabs(folder) or None not in places or len(places) > 1) else {None}
        if len(places) > _MOST_FOLDERS:
            places.add(None)
            break
    return places


def _deletes(parts: Iterable[Part], command: str, places: Places, links: bool) -> list[Deleted]:
    """What these parts of a command delete outside."""
    found: list[Deleted] = []
    piped = re.search(r"\bxargs\b", command)
    if len(_NESTED.findall(command)) > 3 and _MAY_DELETE.search(command):
        found.append(Deleted("what is nested too deep to read"))
    for words, host in parts:
        program, args = words[0], words[1:]
        if program in {*SHELLS, "source", "."} and _script_unseen(args) and _MAY_DELETE.search(command):
            found.append(Deleted("what the shell reads from its input", host=host))
        targets = _targets(program, args)
        if targets is None:
            continue
        if piped or links:
            # Names from a pipe aren't there to read
            found.append(Deleted("names that can't be read", host=host))
        for target in targets:
            if host:
                found.append(Deleted(target, host=host))
            else:
                found += _located(target, program in _THROUGH_LINKS, places)
    return list(dict.fromkeys(found))


def _script_unseen(args: list[str]) -> bool:
    """Whether what a shell runs isn't in its arguments as a file or right after -c: it reads its input then, mostly."""
    words = iter(args)
    for arg in words:
        if arg in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file"):
            next(words, None)
        elif _has_short_flag(arg, "c"):
            return next(words, "-").startswith(("-", "+"))    # `bash -c -- '...'`: more options before the script
        elif _has_short_flag(arg, "s"):
            return True
        elif not arg.startswith(("-", "+")):
            return arg.startswith(("/dev/", "/proc/"))
    return True


def _find_targets(args: list[str]) -> list[str] | None:
    """What a `find` deletes: all under the folders it looks in, and what the commands it runs name themselves."""
    deletes, named = "-delete" in args, []
    for i, arg in enumerate(args):
        if not re.fullmatch(r"-(?:exec|ok)(?:dir)?", arg):
            continue
        end = next((j for j in range(i + 1, len(args)) if args[j] in (";", "+")), len(args))
        program, *rest = args[i + 1:end] or [""]
        inner = _targets(os.path.basename(program), rest)
        if program and os.path.basename(program) in _READ_AS_PARTS and _MAY_DELETE.search(" ".join(rest)):
            inner = [""]
        if inner is not None:
            deletes = True
            named += ["" if "{}" in target or arg.endswith("dir") and not os.path.isabs(target) else target
                      for target in inner if target != "{}"]
    if not deletes:
        return None
    if "-follow" in args or args and re.match(r"-[HLPEXdsxfOD]", args[0]):
        named.append("")    # it goes through links, or its folders come after an option's value
    at = next((i for i, arg in enumerate(args) if arg.startswith("-") or arg in ("(", "!")), len(args))
    return [*(args[:at] or ["."]), *named]


def _rsync_targets(args: list[str]) -> list[str]:
    """What an `rsync` deletes: from the folder it copies to with --delete, the files it copies with --remove-source-files."""
    if not any(re.match(r"--del(?!ay)|--remove-s", arg) for arg in args):
        return []
    empties = any(re.match(r"--del(?!ay)", arg) for arg in args)
    # The last word is never a source: it's the folder it copies to, or an option's value
    named = [arg for arg in (args if empties else args[:-1]) if not arg.startswith("-")]
    if not any(arg.startswith("--remove-s") for arg in args):
        # The folder it copies to comes last, or before an option: that option's value may be the last word
        named = [arg for arg, after in zip(args, [*args[1:], "-"], strict=True) if after.startswith("-") and not arg.startswith("-")]
    if any(_has_short_flag(arg, "K") or arg.startswith("--keep-d") for arg in args):
        named.append("")    # it goes through links in the folder
    # `host:path` is on another machine
    return ["" if ":" in arg.split("/")[0] else arg for arg in named]


def _targets(program: str, args: list[str]) -> list[str] | None:
    """What a program is told to delete, or None when it deletes nothing. An empty text is a target that can't be read."""
    if program in _DELETERS:
        at = args.index("--") if "--" in args else len(args)
        return [arg for arg in args[:at] if not arg.startswith("-")] + args[at + 1:]
    if program == "find":
        return _find_targets(args)
    if program == "git":
        at = next((i for i, arg in enumerate(args) if not arg.startswith("-") and (
            i == 0 or args[i - 1] not in ("-C", "-c", "--git-dir", "--work-tree"))), len(args))
        rest = args[at + 1:] if args[at:at + 1] == ["rm"] else args[at + 2:] if args[at:at + 2] == ["worktree", "remove"] else None
        return None if rest is None else [arg for arg in rest if not arg.startswith("-")]
    named = _rsync_targets(args) if program == "rsync" else []
    if program not in _RUNS_NOTHING | _READ_AS_PARTS and any(
            os.path.basename(arg) in _DELETERS or re.search(r"[\s;]", arg) and _MAY_DELETE.search(arg) or (
                os.path.basename(arg) in ("find", "rsync") and _MAY_DELETE.search(" ".join(args))) for arg in args):
        named.append("")
    return named or None


def _located(target: str, through: bool, places: Places) -> list[Deleted]:
    """Where a target is, for each place it may be meant from, when that's outside."""
    unread = [Deleted(target or "names that can't be read")]
    made = target.removeprefix(SUBSTITUTED)
    if made.startswith(TEMP_FOLDER) and ".." not in made and not _UNREAD.search(made.removeprefix(TEMP_FOLDER)):
        return []    # a folder this command makes with `mktemp -d`
    word = os.path.expanduser(_PWD.sub(".", target))
    if not word or _UNREAD.search(word) or TEMP_FOLDER in word or word.startswith("~"):
        return unread
    if not os.path.isabs(word) and None in places:
        return unread
    base, pattern = _before_pattern(word)
    # What nothing closes is closed here, for glob: the same names are found
    look = "/".join(map(_closed, word.split("/")))
    # `.?` finds `..` too, and so does what comes back up after a pattern
    if any(part == ".." or part.startswith(".") and _GLOB.search(part) for part in pattern.split("/")[:-1]) or (
            pattern.split("/")[-1] == ".."):
        return unread
    found = []
    for place in places if not os.path.isabs(word) else [Path("/")]:
        if place is None:
            continue
        try:
            if pattern:
                paths = [(place / base).resolve() / pattern,
                         *(_real(Path(name), through or name.endswith("/"))
                           for name in glob.glob(f"{place}/{look}", include_hidden=True))]
            else:
                paths = [_real(place / word, through or word.endswith(("/", "/.")))]
            found += [Deleted(target, path) for path in paths if is_outside(path)]
        except (OSError, RuntimeError, ValueError):
            return unread    # links in a circle, or a name that's too long
    return found


def _before_pattern(word: str) -> tuple[str, str]:
    """The folder a word's pattern looks in, and the pattern ("" when it has none)."""
    parts = word.split("/")
    at = next((i for i, part in enumerate(parts) if _GLOB.search(part)), None)
    return (word, "") if at is None else ("/".join(parts[:at]) or ("/" if at else "."), "/".join(parts[at:]))


def _real(path: Path, through: bool) -> Path:
    """A path with its links followed, but for the last one unless it's gone `through`."""
    return path.resolve() if through or path.name in ("", "..") else path.parent.resolve() / path.name


def _names(rule: str, item: Deleted) -> bool:
    """
    Whether a rule names what is deleted: its path, or a pattern in a folder that isn't the home folder or above it
    (`rm -rf ~/scratch/*`). Nothing names what can't be read, or what is on another machine.
    """
    if item.host or item.path is None:
        return False
    try:
        words = shlex.split(rule)
    except ValueError:
        words = rule.split()
    for word in map(os.path.expanduser, words[1:]):
        if not os.path.isabs(word) or _UNREAD.search(word):
            continue
        base, pattern = _before_pattern(word)
        try:
            if not pattern:
                if item.path in (_real(Path(word), False), Path(word).resolve()):
                    return True
            elif not _too_broad(Path(base).resolve()) and fnmatch.fnmatchcase(
                    str(item.path), f"{glob.escape(str(Path(base).resolve()))}/{pattern}"):
                return True
        except (OSError, RuntimeError, ValueError):
            continue
    return False
