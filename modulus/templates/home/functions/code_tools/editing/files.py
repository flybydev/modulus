# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from code_tools.approvals.actions import Action
from code_tools.approvals.paths import project_settings, settings_action
from code_tools.approvals.permissions import WITHDRAWN, deny_rule, permit, reach
from code_tools.approvals.secret_files import secrets_allowed
from code_tools.approvals.secret_names import SENSITIVE, SENSITIVE_GLOBS
from code_tools.coordination import ownership
from code_tools.editing import diagnostics
from code_tools.editing.line_matcher import LineMatcher, TooSlow
from code_tools.git import rewind
from code_tools.state import (
    edits_allowed,
    files_read,
    git_ignores,
    is_git,
    plans,
    readable_outside,
    relative_path,
    run_program,
    shown_path,
    workspace,
)
from modulus.core.resources.human import is_unattended
from modulus.core.resources.tool import function

if TYPE_CHECKING:
    import ast

    Definition = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef

SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache", ".pytest_cache", ".ruff_cache",
             "dist", "build", ".next", "target", ".tox", ".idea", ".DS_Store"}
# Lines read_file returns unless asked for more: everything read is sent again with every later model
# call, so whole large files fill the context fast. Searching first and reading the part that matters is cheaper
MAX_READ_LINES = 400
MAX_LINE_CHARS = 2000
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp"}
MAX_IMAGE_BYTES = 5_000_000
# Bigger files outside the workspace aren't searched
MAX_SEARCHED_BYTES = 5_000_000
FILE = "File, relative to the workspace, or an absolute path outside it (the person may be asked)"
FOLDER = "relative to the workspace, or an absolute path outside it (the person may be asked)"


def outside_workspace(file: Path) -> bool:
    root = workspace()
    return file != root and root not in file.parents


def may_read(path: str) -> Path:
    """The file at `path`, once it's allowed to be read. ValueError when it isn't, or isn't there."""
    file = reach(path, "read")
    if file.is_dir():
        raise ValueError(f"{path} is a folder: use list_files")
    if not file.is_file():
        raise ValueError(f"{path} doesn't exist" + _did_you_mean(path))
    if SENSITIVE.search(file.as_posix()) and (not outside_workspace(file) or readable_outside(file)):
        secrets_allowed(path, file)    # any other file outside the workspace was asked about by reach()
    return file


@function("Read a file in the workspace. Lines come numbered (the numbers aren't part of the file). "
          "Read part of a long file with offset and limit. PDFs and Word files are read as their text, and "
          "images (png, jpg, gif, webp: screenshots, mockups, diagrams) are shown to you.", read_only=True)
def read_file(path: Annotated[str, FILE],
              offset: Annotated[int, "First line to read (1 is the first line)"] = 1,
              limit: Annotated[int, f"How many lines to read (0: up to {MAX_READ_LINES})"] = 0) -> str:
    file = may_read(path)
    if file.suffix.lower() in IMAGE_TYPES:
        from modulus.core.resources.llm.messages import Image, ToolOutput
        size = file.stat().st_size
        if size > MAX_IMAGE_BYTES:
            raise ValueError(f"{path} is {size // 1_000_000} MB, more than the {MAX_IMAGE_BYTES // 1_000_000} MB an "
                             f"image may be: make a smaller copy (sips -Z 1600 on macOS, convert -resize) and read that")
        return ToolOutput(f"{path} ({size // 1000} KB image, shown with this result)",
                          [Image(IMAGE_TYPES[file.suffix.lower()], file.read_bytes())])
    if file.suffix.lower() in (".pdf", ".docx"):
        from modulus.core.documents import DocumentError, read_document
        try:
            lines = read_document(file).splitlines()
        except DocumentError as e:
            raise ValueError(f"{path} can't be read: {e}")
    else:
        try:
            lines = file.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError:
            raise ValueError(f"{path} isn't a text file (read_file reads text, PDFs, Word files and images)")
    files_read[file] = file.stat().st_mtime_ns
    start = max(1, offset)
    count = limit if limit > 0 else MAX_READ_LINES
    end = min(len(lines), start + count - 1)
    shown = []
    for n in range(start, end + 1):
        line = lines[n - 1]
        if len(line) > MAX_LINE_CHARS:
            line = line[:MAX_LINE_CHARS] + f" [... {len(line) - MAX_LINE_CHARS} more characters]"
        shown.append(f"{n}\t{line}")
    if not lines:
        return f"({path} is empty)"
    more = f"\n[{len(lines) - end} more lines: read on with offset={end + 1}]" if end < len(lines) else ""
    return "\n".join(shown) + more + diagnostics.found_since()


def _did_you_mean(path: str) -> str:
    name = Path(path).name
    matches = [f for f in _files() if Path(f).name == name][:5]
    return f". Files with that name: {', '.join(matches)}" if matches else ""


def _files() -> list[str]:
    """Every file in the workspace, git's ignored files left out, relative paths."""
    if is_git():
        # Without -z git writes a name with other letters than ASCII in quotes and escapes
        code, out = run_program(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], 60)
        if code == 0:
            return sorted({name for name in out.split("\0") if name and (workspace() / name).is_file()})
    found = []
    root = workspace()
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        found += [(Path(current) / f).relative_to(root).as_posix() for f in files]
        if len(found) > 50000:
            break
    return sorted(found)


def _walked(folder: Path) -> bool:
    """
    Whether git doesn't list a folder's files: it's outside the workspace, in a repository of its own there (a submodule,
    a clone), or was named though git ignores it.
    """
    root = workspace()
    if outside_workspace(folder):
        return True
    if folder == root or not folder.is_dir():
        return False
    inside = [folder, *folder.parents]
    return any((f / ".git").exists() for f in inside[:inside.index(root)]) or git_ignores(folder, root)


def _files_under(base: Path, everything: bool = False) -> list[Path]:
    """
    The files under a folder git doesn't list, no links out of it. Hidden, dependency and cache folders are left out,
    unless `everything` in it (but git's own folder) is wanted.
    """
    found: list[Path] = []
    for current, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d != ".git" and (everything or (d not in SKIP_DIRS and not d.startswith("."))))
        for name in sorted(files):
            file = Path(current) / name
            if file.is_file() and base in file.resolve().parents:
                found.append(file)
        if len(found) > 50000:
            break
    return found


def _globs(pattern: str) -> list[str]:
    """A glob with braces, like *.{ts,tsx}, as the globs without them that it stands for."""
    braces = re.search(r"\{([^{}]*,[^{}]*)\}", pattern)
    if braces is None:
        return [pattern]
    return [glob for part in braces[1].split(",")
            for glob in _globs(pattern[:braces.start()] + part + pattern[braces.end():])]


_GLOB_SET = re.compile(r"\[([!^]?)([^\]/]+)\]")


def glob_regex(pattern: str) -> "re.Pattern":
    """
    A glob as a regex over relative paths: ** any folders (or none), * and ? within one name, [ab] one of these letters
    (or the text itself: a folder may be called [id]), {a,b} one of these.
    """
    def one(glob: str) -> str:
        # A bare name or *.py matches at any depth, like most people expect
        out = "" if "/" in glob else "(?:.*/)?"
        glob, i = glob.removeprefix(".").lstrip("/") if glob.startswith(("./", "/")) else glob, 0
        glob += "**" if glob.endswith("/") else ""
        while i < len(glob):
            if glob.startswith("**/", i):
                out, i = out + "(?:.*/)?", i + 3
            elif glob.startswith("**", i):
                out, i = out + ".*", i + 2
            elif glob[i] == "*":
                out, i = out + "[^/]*", i + 1
            elif glob[i] == "?":
                out, i = out + "[^/]", i + 1
            elif letters := _GLOB_SET.match(glob, i):
                inside = re.sub(r"([\\\[&~|^])", r"\\\1", letters[2])
                one_of, itself = f"[{'^/' if letters[1] else ''}{inside}]", re.escape(letters[0])
                try:
                    re.compile(one_of)
                    out += f"(?:{one_of}|{itself})"
                except re.error:    # [user-id]: r-i is no range
                    out += itself
                i = letters.end()
            else:
                out, i = out + re.escape(glob[i]), i + 1
        return out
    return re.compile("|".join(f"(?:{one(glob)})" for glob in _globs(pattern)))


@function("Find files in the workspace by a glob pattern, like **/*.py or src/**/test_*.py. Files git ignores "
          "are left out, unless `path` is a folder it ignores.", read_only=True)
@diagnostics.tells_errors
def list_files(pattern: Annotated[str, "Glob pattern; ** matches any folders"] = "**/*",
               path: Annotated[str, f"Folder to look in, {FOLDER}"] = ".") -> str:
    base = reach(path, "read")
    regex = glob_regex(pattern)
    if _walked(base):
        matched = [shown_path(f) for f in _files_under(base) if regex.fullmatch(f.relative_to(base).as_posix())]
    else:
        prefix = "" if base == workspace() else relative_path(base) + "/"
        matched = [f for f in _files() if f.startswith(prefix) and regex.fullmatch(f[len(prefix):])]
    if not matched:
        return f"No files match {pattern} in {path}"
    shown = matched[:500]
    more = f"\n[... and {len(matched) - 500} more: use a narrower pattern]" if len(matched) > 500 else ""
    return "\n".join(shown) + more


@function("Search the workspace's files, line by line, for a regular expression (Python's): for text, or a name you "
          "don't know (one you know: definition, and references for its uses). output_mode \"files\" lists only the "
          "files that match (cheapest, to find where something is), \"count\" how many matches each has, and "
          "\"content\" (the default) each file's path once, with its matching lines under it as number:text (with "
          "context, the lines around them as number-text, and -- between groups).", read_only=True)
@diagnostics.tells_errors
def search(pattern: Annotated[str, "Regular expression, e.g. def build_agent|class Agent"],
           path: Annotated[str, f"Folder or file to search, {FOLDER}"] = ".",
           glob: Annotated[str, "Only files matching this glob, e.g. *.py, *.{ts,tsx} or, from path, cli/**/*.py"] = "",
           ignore_case: Annotated[bool, "Match regardless of case"] = False,
           context: Annotated[int, "Lines to show before and after each match (content mode)"] = 0,
           output_mode: Annotated[Literal["content", "files", "count"], "What to return for each match"] = "content") -> str:
    # A bad pattern fails here, with Python's message
    regex = re.compile(_without_posix_sets(pattern), re.IGNORECASE if ignore_case else 0)
    if ".." in glob.split("/"):
        # git would follow it out of `path`, which is all that was asked about
        raise ValueError("a glob can't lead out of the folder that's searched: name the other folder as `path`")
    target = reach(path, "read")
    outside = outside_workspace(target)
    named = _may_hold_secrets(target)
    if named and (not outside or readable_outside(target)):
        secrets_allowed(path, target)    # as in read_file
    # Files that may hold secrets are only searched when they're asked for by name
    without = () if named else SENSITIVE_GLOBS
    # What's named is searched whether git ignores it or not
    ignored = target.is_file() or named or _walked(target)
    if not outside and ".git" in target.relative_to(workspace()).parts:
        raise ValueError("git's own folder isn't searched: ask git (git log -S, git config --get)")
    if target.is_file():
        glob = ""
        if _is_binary(target):
            raise ValueError(f"{path} isn't a text file, so it can't be searched (read_file reads PDFs, Word files and images)")
    notes: list[str] = []
    hits = None if outside else _program_search(pattern, regex, target, glob, ignored, named, without)
    if hits is None:
        hits, notes = _python_search(regex, target, glob, named)
    in_glob = glob_regex(glob.removeprefix("!")) if glob else None
    chosen: dict[str, list[tuple[int, str]]] = {}
    for name in sorted(hits):
        file = workspace() / name
        if in_glob and bool(in_glob.fullmatch(file.relative_to(target).as_posix())) is glob.startswith("!"):
            continue
        # Whatever found it: a yes for an ordinary folder doesn't cover the files in it that may hold secrets
        if not named and file != target and _may_hold_secrets(file):
            continue
        chosen[name] = hits[name]
    if output_mode == "files":
        lines = list(chosen)
    elif output_mode == "count":
        lines = [f"{name}:{len(found)}" for name, found in chosen.items()]
    else:
        return "\n".join([*(_by_file(chosen, context) or ["No matches."]), *notes])
    if len(lines) > MAX_SEARCH_LINES:
        lines = [*lines[:MAX_SEARCH_LINES],
                 f"[... {len(lines) - MAX_SEARCH_LINES} more lines: narrow the pattern, path or glob]"]
    return "\n".join([*(lines or ["No matches."]), *notes])


# Every way of searching gives, by file as it's shown, the numbers and texts of the lines that match
Hits = dict[str, list[tuple[int, str]]]
SEARCH_SECONDS = 60
MAX_SEARCH_LINES = 200
# Less than Claude Code is shown whole (MAX_RESULT_CHARS in claude_code_llm.py): the middle of a longer result is cut
# out, and the lines after it would be without their file's name. And what's read is paid for again with every later
# step: a search that finds this much needs narrowing more than it needs reading
MAX_SEARCH_CHARS = 12_000
_POSIX_SETS = {"alpha": "a-zA-Z", "digit": "0-9", "alnum": "a-zA-Z0-9", "upper": "A-Z", "lower": "a-z", "space": r"\s",
               "blank": r" \t", "word": r"\w", "xdigit": "0-9a-fA-F", "punct": r"!-/:-@\[-`{-~"}


def _without_posix_sets(pattern: str) -> str:
    """The pattern with [[:digit:]] as [0-9]: grep, git and ripgrep know those names, and Python reads them as letters."""
    if not re.search(r"\[\^?[^\]]*\[:\w+:\]", pattern):
        return pattern
    return re.sub(r"\[:(\w+):\]", lambda m: _POSIX_SETS.get(m[1], m[0]), pattern)


def _is_binary(file: Path) -> bool:
    """As git tells: a zero byte near the start. Raises OSError for a file that can't be read."""
    with file.open("rb") as f:
        return b"\0" in f.read(8000)


def _text_lines(file: Path) -> list[str]:
    """A file's lines as git and ripgrep count them (splitlines also breaks at form feeds and others)."""
    lines = file.read_bytes().decode(errors="replace").split("\n")
    return lines if lines[-1] else lines[:-1]


def _matching(matcher: LineMatcher, name: str, lines: list[str], deadline: float) -> list[int]:
    """The indexes of the lines of a file that match. An error that says what to change when it takes too long."""
    if time.monotonic() > deadline:
        raise ValueError(f"the search took over {SEARCH_SECONDS} seconds: narrow the path or glob")
    try:
        return matcher.matching(lines)
    except TooSlow:
        raise ValueError(f"the pattern takes too long to match in {name}, so the search was stopped: make it simpler "
                         "(nested repeats like (a+)+, or many repeats in a row), or leave that file out with path or "
                         "glob") from None


# What the programs read differently from Python without an error, so that lines would be missing. git first looks for a
# match in the rest of the file, and stops when there's none: \A and \Z are the file's start and end there, a lookaround
# at the edge of a line sees the newline, what never gives back (a++, (?>a)) takes it, and (?-m:^) is the file's start.
# {,3} is text in older PCRE, and run_program gives the output without \r. ripgrep has \< for the start of a word, and sets in
# sets
_ONLY_PYTHON = re.compile(r"\\[ArZz]|\{,\d|\(\?(?:<?[=!]|>|\w*-)|[*+?}]\+")
_NOT_RIPGREP = re.compile(r"\\[<>]|\[[^\]]*(?:&&|--|~~|\[)")


def _program_search(pattern: str, regex: "re.Pattern", target: Path, glob: str, ignored: bool, named: bool,
                    without: tuple[str, ...]) -> Hits | None:
    """
    What ripgrep or git finds, or None when neither can be relied on for this: it isn't there, doesn't take the pattern
    (git may be built without -P, ripgrep has no lookaround), or complains about anything. The Python search is slower,
    and says what's wrong.

    They only narrow down: `regex` decides on each line, and the caller on each file. What's left are lines Python would
    match and they don't find: a few letters outside ASCII that \\w or ignoring case treat differently (all of them for
    git when the machine has no UTF-8 locale), a match across a carriage return inside a line, and, with ripgrep, files
    git tracks though they're ignored.
    """
    if _ONLY_PYTHON.search(pattern):
        return None
    rel = shown_path(target)
    # The end of the glob is enough here; [id] may be meant as it's written, so what's special in it matches anything
    names = [re.sub(r"[{}\[\]\\]", "?", _GLOB_SET.sub("*", part.rsplit("/", 1)[-1])) for part in _globs(glob)]
    if not glob or glob.startswith("!") or any(not name or "**" in name for name in names):
        names = []
    commands: list[tuple[list[str], dict[str, str]]] = []
    if shutil.which("rg") and not _NOT_RIPGREP.search(pattern):
        args = ["rg", "--no-config", "--no-heading", "--color", "never", "--with-filename", "--null", "--line-number",
                "--crlf", "--hidden"]
        args += ["-i"] if regex.flags & re.IGNORECASE else []
        args += ["--no-ignore"] if ignored else []
        args += [arg for name in names for arg in ("--glob", name)] + ["--glob", "!.git"]
        args += [arg for secret in without for arg in ("--iglob", f"!{secret}")]    # ripgrep takes these after --glob
        commands.append(([*args, "-e", pattern, "--", rel], {}))
    # git leaves out repositories in a folder it ignores, and says nothing
    if is_git() and not _walked(target):
        args = ["git", "-c", "grep.fullName=false", "grep", "--untracked", "-P", "-z", "--line-number", "--no-column",
                "--no-color"]
        args += ["-i"] if regex.flags & re.IGNORECASE else []
        args += ["--no-exclude-standard"] if ignored else []
        base = "" if rel == "." else re.sub(r"([*?\[\]\\])", r"\\\1", rel) + "/"
        where = [f":(glob){base}**/{name}" for name in names] or [f":(literal){rel}"]
        # \w only knows letters outside ASCII in a UTF-8 locale
        locale = os.environ.get("LC_ALL") or os.environ.get("LC_CTYPE") or os.environ.get("LANG") or ""
        utf8 = {} if "utf" in locale.lower() else {"LC_ALL": "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8"}
        # The start of the pattern lets $ match before a Windows line ending
        commands.append(([*args, "-e", f"(*ANYCRLF){pattern}", "--", *where,
                          *(f":(top,exclude,icase,glob){secret}" for secret in without)], utf8))
    for command, env in commands:
        code, out = run_program(command, SEARCH_SECONDS, **({"env": env} if env else {}))
        if code == 1 and "\0" not in out and "timed out after" in out:
            raise ValueError(f"the search took over {SEARCH_SECONDS} seconds: narrow the path or glob")
        if code not in (0, 1) and "pcre2_match failed" in out:
            # Python would take the same way, without a limit
            raise ValueError("the pattern takes too many steps to match: make it simpler (nested repeats like (a+)+)")
        hits = _hits_in(out, regex) if code in (0, 1) else None
        if hits is None:
            continue
        if command[0] == "rg" and not ignored:
            # A --glob makes it search files git ignores
            listed = set(_files())
            hits = {name: found for name, found in hits.items() if name in listed}
        return hits
    return None


def _hits_in(out: str, regex: "re.Pattern") -> Hits | None:
    """The matches in what git grep or ripgrep printed, or None when there's something else in it, like an error."""
    hits: Hits = {}
    printed: Hits = {}
    for line in out.split("\n")[:-1] if out.endswith("\n") else out.split("\n") if out else []:
        name, _, rest = line.partition("\0")
        found = re.match(r"(\d+)[\0:]", rest)
        if found is None:
            binary = (re.fullmatch(r"Binary file (.+) matches", line)     # git, then ripgrep
                      or re.fullmatch(r"([^\0]+?)(?:\0|: ).*binary file (?:matches|after match) \(found .*\)", line))
            if binary is None:
                return None
            # Also text that .gitattributes says not to diff
            hits.update(_python_search(regex, workspace() / binary[1], "", True)[0])
            continue
        printed.setdefault(name.removeprefix("./"), []).append((int(found[1]), rest[found.end():]))
    deadline = time.monotonic() + SEARCH_SECONDS
    with LineMatcher(regex) as matcher:
        for name, lines in printed.items():
            matching = _matching(matcher, name, [text for _, text in lines], deadline)
            if matching:
                hits.setdefault(name, []).extend((lines[n][0], lines[n][1].removesuffix("\r")) for n in matching)
    return hits


def _by_file(hits: Hits, context: int) -> list[str]:
    """
    Each file's path, and under it its matching lines as number:text, with those around them as number-text and -- between
    groups. Every path but the first has an empty line before it, which nothing else is: a path may look like a line
    (`3:a.py`). At most MAX_SEARCH_LINES lines and MAX_SEARCH_CHARS characters, then how many were left out.
    """
    out: list[str] = []
    shown = size = left = 0
    cut: set[str] = set()
    for name, found in hits.items():
        matching, last = {n for n, _ in found}, None
        if context > 0:
            lines = _text_lines(workspace() / name)
            numbers = {n for at in matching for n in range(max(1, at - context), min(len(lines), at + context) + 1)}
            found = [(n, lines[n - 1].removesuffix("\r")) for n in sorted(numbers)]
        for n, text in found:
            new = [f"{n}{':' if n in matching else '-'}{text[:400]}"]
            if last is None:
                new = [*([""] if out else []), name, *new]
            elif context > 0 and n - 1 != last:
                new = ["--", *new]
            chars = sum(len(line) + 1 for line in new)
            if left or shown == MAX_SEARCH_LINES or size + chars > MAX_SEARCH_CHARS:
                left += 1
                cut.add(name)
                continue
            out += new
            shown, size, last = shown + 1, size + chars, n
    if left:
        out.append(f"[... {left} more line(s) in {len(cut)} file(s): narrow the pattern, path or glob]")
    return out


def _may_hold_secrets(path: Path) -> bool:
    """Whether a file or folder is one of SENSITIVE. The folders the workspace itself is in don't count."""
    return any(SENSITIVE.search(shown_path(p)) for p in (path, path.resolve()))


def _python_search(regex: "re.Pattern", target: Path, glob: str, secrets: bool) -> tuple[Hits, list[str]]:
    """
    The matches, and what to say of files that weren't searched. `secrets`: the person allowed the target as one that may
    hold secrets, so its files are searched too.
    """
    if target.is_file():
        files = [target]
    elif secrets or _walked(target):
        # What git ignores in the workspace is searched completely when it's named, as git and ripgrep do
        files = _files_under(target, everything=secrets or not outside_workspace(target))
    else:
        # Not links, which may lead out of the workspace: git and ripgrep don't follow them either
        files = [f for name in _files() if (f := workspace() / name).is_relative_to(target) and not f.is_symlink()]
    in_glob = glob_regex(glob.removeprefix("!")) if glob else None
    deadline = time.monotonic() + SEARCH_SECONDS
    hits: Hits = {}
    skipped = ["what comes after the first 50,000 files"] if len(files) > 50000 else []
    with LineMatcher(regex) as matcher:
        for file in files:
            if in_glob and bool(in_glob.fullmatch(file.relative_to(target).as_posix())) is glob.startswith("!"):
                continue
            # A yes for an ordinary folder doesn't cover the files in it that may hold secrets: read_file asks about each
            if not secrets and file != target and _may_hold_secrets(file):
                continue
            try:
                if file != target and outside_workspace(file) and file.stat().st_size > MAX_SEARCHED_BYTES:
                    skipped.append(f"{shown_path(file)} (over {MAX_SEARCHED_BYTES // 1_000_000} MB)")
                    continue
                if _is_binary(file):
                    continue
                lines = _text_lines(file)
            except OSError as e:
                skipped.append(f"{shown_path(file)} ({e.strerror or e})")
                continue
            found = _matching(matcher, shown_path(file), lines, deadline)
            if found:
                hits[shown_path(file)] = [(n + 1, lines[n].removesuffix("\r")) for n in found]
    more = f" and {len(skipped) - 5} more" if len(skipped) > 5 else ""
    return hits, [f"[not searched: {', '.join(skipped[:5])}{more}]"] if skipped else []


# Lines that define something, for outline() in files that aren't Python or Java: functions, classes, types,
# Markdown headings and TOML tables
OUTLINE_PATTERNS = re.compile(
    r"^\s*(export\s+)?(default\s+)?(async\s+)?function\*?\s+\w+"                              # JS/TS functions
    r"|^\s*(export\s+)?(default\s+)?(abstract\s+)?class\s+\w+"                                  # classes
    r"|^\s*(export\s+)?(const|let|var)\s+\w+\s*=\s*(async\s*)?(\([^)]*\)|\w+)\s*=>"             # arrow functions
    r"|^\s*(export\s+)?(interface|type|enum)\s+\w+"                                             # TS types
    r"|^(func|type)\s+"                                                                       # Go
    r"|^\s*(pub(\([^)]*\))?\s+)?(async\s+)?(fn|struct|enum|trait|impl|mod)\b"                     # Rust
    r"|^\s*(public|private|protected|internal)\s+[\w<>\[\], ]+\s+\w+\s*\("                       # C#
    r"|^#{1,6}\s+\S"                                                                          # Markdown headings
    r"|^\[[^\]]+\]\s*$")                                                                      # TOML tables


def python_definitions(tree) -> list[tuple[int, "Definition"]]:
    """The classes, functions and methods of a parsed Python module, in order, as (depth, node): what outline and the symbol index list."""
    import ast as python_ast

    found: list[tuple[int, Definition]] = []

    def walk(nodes, depth: int) -> None:
        for node in nodes:
            if isinstance(node, (python_ast.FunctionDef, python_ast.AsyncFunctionDef, python_ast.ClassDef)):
                found.append((depth, node))
                if isinstance(node, python_ast.ClassDef):
                    walk(node.body, depth + 1)
    walk(tree.body, 0)
    return found


@function("Outline a file: its classes, functions and methods (or headings) with their line numbers, without "
          "reading its body. Use it on a large file to find the part to read with read_file's offset and limit.",
          read_only=True)
@diagnostics.tells_errors
def outline(path: Annotated[str, FILE]) -> str:
    import ast as python_ast

    file = reach(path, "read")
    if not file.is_file():
        raise ValueError(f"{path} isn't a file" + _did_you_mean(path))
    text = file.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    found: list[str] = []
    if file.suffix == ".py":
        try:
            tree = python_ast.parse(text)
        except SyntaxError as e:
            raise ValueError(f"{path} doesn't parse as Python: {e}")

        found = [f"{node.lineno:>6}  {'    ' * depth}{lines[node.lineno - 1].strip()[:160]}"
                 for depth, node in python_definitions(tree)]
    elif file.suffix.lower() == ".java":
        from code_tools.editing.symbols import extract_located  # here, as repomap imports this module

        # A line with two definitions is listed once
        found = [f"{n:>6}  {lines[n - 1].rstrip()[:160]}"
                 for n in dict.fromkeys(lineno for _, _, _, lineno, _ in extract_located(file.name, text))]
    else:
        found = [f"{n:>6}  {line.rstrip()[:160]}" for n, line in enumerate(lines, 1) if OUTLINE_PATTERNS.search(line)]
    if not found:
        return f"No definitions found in {path} ({len(lines)} lines): read it with read_file's offset and limit"
    more = f"\n[... {len(found) - 300} more]" if len(found) > 300 else ""
    return f"{path}: {len(lines)} lines\n" + "\n".join(found[:300]) + more


# ---------------------------------------------------------------------------
# Changing files
# ---------------------------------------------------------------------------

def _may_edit(file: Path, creating: bool, matched: bool = False) -> None:
    """
    Raise unless this file may be changed now: edits are allowed, and it was read since it last changed. With
    `matched` (edit_file and multi_edit, whose `old` text has to be in the file exactly) it needn't have been read
    with read_file: the match shows the change is based on what's there, however the agent saw it (search,
    outline, an earlier request). That was most of the refused edits in real sessions.
    """
    root = workspace()
    # Outside the workspace, reach() asked and a backup is kept, so whether the workspace has git doesn't matter
    if root not in edits_allowed and not outside_workspace(file):
        if is_git():
            edits_allowed[root] = True
        else:
            action = Action(
                "write", f"{root} isn't a git repository, so changes here can't be undone with git. "
                         f"Let the code agent change files in it for this session?",
                summary=f"change files in {root}, which isn't a git repository", path=root, keys=(f"write: {root}",),
                covers=f"files in {root}", yes_lasts=True, person_decides=True, doing=f"change files in {root}",
                needs=f"changing files in {root} needs a person's approval, and no one can approve it here")
            if refused := permit(action):
                # Not a no that holds: a question that waits for the person or was withdrawn, or a rule they can change
                if not is_unattended() and not deny_rule(action) and not refused.startswith(WITHDRAWN):
                    edits_allowed[root] = False
                raise ValueError(refused)
    if not outside_workspace(file) and not edits_allowed.get(root, True):
        raise ValueError("changing files in this workspace isn't allowed (it isn't a git repository and the "
                         "person said no): describe the change instead")
    if plans.get(root) == "pending":
        raise ValueError("this is a @plan request: write your plan and ask the person to approve it with ask_user "
                         "(choices \"approve\" and \"change it\") before changing any file")
    if creating:
        return
    if file not in files_read:
        if matched:
            return
        raise ValueError(f"read {shown_path(file)} with read_file before changing it (cat in run_command doesn't count), "
                         f"so the change is based on what's there")
    if file.stat().st_mtime_ns != files_read[file]:
        raise ValueError(f"{shown_path(file)} changed since you read it (someone or something else edited it): "
                         f"read it again first")


def _proposed(changes: list[dict[str, str]]) -> str:
    """Edits as whoever approves them sees them: what goes and what comes."""
    lines = []
    for change in changes:
        for sign, text in (("-", change.get("old", "")), ("+", change.get("new", ""))):
            lines += [f"{sign} {line}" for line in str(text).splitlines()]
    return "\n".join(lines)


def _keep(file: Path, before: str | None, after: str) -> Path | None:
    """
    Before a write: ask about a change to the settings of the project in use or to another worker's file, and keep the
    file as it is, for /undo, and outside the workspace in a backup too (returned).
    """
    was = file.read_bytes() if file.is_file() else None
    # The bytes too: write_file reads other line endings as \n, and writes them so
    if before != after or was != after.encode():
        refused = permit(settings_action(file, before, after)) if project_settings(file) else None
        if refused := refused or ownership.permit_edit(file, lambda: change_diff(shown_path(file), before or "", after)):
            raise ValueError(refused)
        if (file.read_bytes() if file.is_file() else None) != was:
            raise ValueError(f"{shown_path(file)} changed while the person was asked about your change, so nothing was "
                             f"written: read it again first")
    backup = rewind.back_up(file) if outside_workspace(file) else None
    rewind.record(file)
    return backup


def _wrote(path: str, file: Path, before: str | None, after: str, backup: Path | None) -> str:
    """After a write: note it, and return what to tell the agent about it, on top of what it did."""
    rewind.wrote(file)
    files_read[file] = file.stat().st_mtime_ns
    if not outside_workspace(file):
        return diagnostics.after_edit(path, before, after)
    rewind.note_outside(file, backup)
    kept = f"The file as it was: {backup}" if backup else "It's a new file, so there is nothing to back up"
    return (f"\n\nThis file is outside the workspace: the change is applied already, and isn't part of the branch or its "
            f"diff. {kept}. Name the file and its backup in your report." + diagnostics.syntax_problems(path, before, after))


def change_diff(path: str, before: str, after: str) -> str:
    """A unified diff of a change, for the person watching (the model wrote it, and is told only where it landed)."""
    import difflib
    return "\n".join(difflib.unified_diff(before.splitlines(), after.splitlines(), f"a/{path}", f"b/{path}",
                                          n=2, lineterm=""))


def _lines_at(text: str, at: int, new: str) -> str:
    """Where a change landed, as line numbers. Not its text: the model just wrote that, and would pay to read it back."""
    first = text[:at].count("\n") + 1
    last = first + new.rstrip("\n").count("\n")
    return f"line {first}" if last == first else f"lines {first}-{last}"


@function("Change part of a file: replace the exact text `old` with `new`. `old` must appear exactly once "
          "(include surrounding lines to make it unique), unless replace_all is true. Read the file first; "
          "copy `old` from it exactly, without the line numbers.")
def edit_file(path: Annotated[str, FILE],
              old: Annotated[str, "Exact text to replace, copied from the file"],
              new: Annotated[str, "Text to put in its place (can be empty to delete)"],
              replace_all: Annotated[bool, "Replace every occurrence instead of exactly one"] = False) -> str:
    file = reach(path, "write", _proposed([{"old": old, "new": new}]))
    if not file.is_file():
        raise ValueError(f"{path} doesn't exist: create it with write_file" + _did_you_mean(path))
    _may_edit(file, creating=False, matched=True)
    text = read_exact(file)
    updated, at, count, new = apply_edit(text, path, old, new, replace_all)
    backup = _keep(file, text, updated)
    _write_exact(file, updated)
    what = f"Replaced {count} occurrences in {path}" if replace_all else f"Edited {path}"
    from modulus.core.resources.llm.messages import ToolOutput
    where = "" if replace_all and count > 1 else f", {_lines_at(updated, at, new)}"
    return ToolOutput(f"{what}{where}." + _wrote(path, file, text, updated, backup),
                      diff=change_diff(path, text, updated))


def read_exact(file: Path) -> str:
    """A file's text with its line endings as they are (not turned into \\n)."""
    with open(file, encoding="utf-8", newline="") as f:
        return f.read()


def _write_exact(file: Path, text: str) -> None:
    with open(file, "w", encoding="utf-8", newline="") as f:
        f.write(text)


def apply_edit(text: str, path: str, old: str, new: str, replace_all: bool = False) -> tuple[str, int, int, str]:
    """One edit applied to text: the new text, where it landed, how many times, and the text put in."""
    if old == new:
        raise ValueError("old and new are the same: nothing would change")
    count = text.count(old) if old else 0
    if count == 0 and "\r\n" in text and "\r\n" not in old:
        # A file with Windows line endings: match with them, and keep them in what's put in
        old, new = old.replace("\n", "\r\n"), new.replace("\r\n", "\n").replace("\n", "\r\n")
        count = text.count(old) if old else 0
    if count == 0:
        hint = ""
        stripped = old.strip()
        if stripped and stripped in text:
            hint = " (it's there with different whitespace or indentation: copy it exactly)"
        elif re.search(r"^\s*\d+\t", old, re.MULTILINE):
            hint = " (it looks like it includes line numbers from read_file: leave them out)"
        raise ValueError(f"`old` isn't in {path}{hint}. Read the file again and copy the text exactly")
    if count > 1 and not replace_all:
        raise ValueError(f"`old` appears {count} times in {path}: include more surrounding lines so it's "
                         f"unique, or set replace_all")
    at = text.index(old)
    return (text.replace(old, new) if replace_all else text.replace(old, new, 1)), at, count, new


@function("Make several changes to one file in one call: each edit replaces its exact `old` text (which must "
          "appear exactly once) with `new`, in order. All or nothing: if one doesn't apply, the file isn't changed. "
          "Read the file first.")
def multi_edit(path: Annotated[str, FILE],
               edits: Annotated[list[dict[str, str]], "The changes in order, each {\"old\": \"...\", \"new\": \"...\"}"]) -> str:
    file = reach(path, "write", _proposed([e for e in edits if isinstance(e, dict)]))
    if not file.is_file():
        raise ValueError(f"{path} doesn't exist: create it with write_file" + _did_you_mean(path))
    _may_edit(file, creating=False, matched=True)
    if not edits:
        raise ValueError("no edits given")
    text = read_exact(file)
    original = text
    landed: list[tuple[int, str]] = []
    for n, change in enumerate(edits, 1):
        if not isinstance(change, dict) or "old" not in change or "new" not in change:
            raise ValueError(f"edit {n} needs an \"old\" and a \"new\"")
        try:
            size = len(text)
            text, at, _, put = apply_edit(text, path, change["old"], change["new"])
        except ValueError as e:
            raise ValueError(f"edit {n} of {len(edits)} didn't apply, so the file wasn't changed: {e}")
        # What landed further down moved with this one
        landed = [(was + len(text) - size if was > at else was, text_put) for was, text_put in landed] + [(at, put)]
    backup = _keep(file, original, text)
    _write_exact(file, text)
    from modulus.core.resources.llm.messages import ToolOutput
    return ToolOutput(f"Made {len(edits)} edits to {path}: " + "; ".join(_lines_at(text, at, put) for at, put in landed)
                      + "." + _wrote(path, file, original, text, backup), diff=change_diff(path, original, text))


@function("Create a file, or replace all of an existing one (read it first). For changing part of a file, "
          "use edit_file.")
def write_file(path: Annotated[str, FILE],
               content: Annotated[str, "The file's complete contents"]) -> str:
    file = reach(path, "write", content)
    if file.is_dir():
        raise ValueError(f"{path} is a folder")
    existed = file.is_file()
    _may_edit(file, creating=not existed)
    before = file.read_text(encoding="utf-8", errors="replace") if existed else ""
    backup = _keep(file, before if existed else None, content)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(content, encoding="utf-8")
    from modulus.core.resources.llm.messages import ToolOutput
    return ToolOutput(f"{'Replaced' if existed else 'Created'} {path} ({len(content.splitlines())} lines)"
                      + _wrote(path, file, before if existed else None, content, backup),
                      diff=change_diff(path, before, content))
