# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import os
import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from code_tools import diagnostics, rewind
from code_tools.permissions import WITHDRAWN, Action, _deny_rule, permit, reach
from code_tools.state import (
    MAX_LINE_CHARS,
    MAX_READ_LINES,
    SENSITIVE,
    SENSITIVE_GLOBS,
    SKIP_DIRS,
    _edits_allowed,
    _is_git,
    _plans,
    _read,
    _rel,
    _run,
    _secrets_allowed,
    _shown,
    git_ignores,
    readable_outside,
    workspace,
)
from modulus.core.resources.human import is_unattended
from modulus.core.resources.tool import function

if TYPE_CHECKING:
    import ast

    Definition = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef

IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp"}
MAX_IMAGE_BYTES = 5_000_000
# Bigger files outside the workspace aren't searched
MAX_SEARCHED_BYTES = 5_000_000
FILE = "File, relative to the workspace, or an absolute path outside it (the person may be asked)"
FOLDER = "relative to the workspace, or an absolute path outside it (the person may be asked)"


def _outside(file: Path) -> bool:
    root = workspace()
    return file != root and root not in file.parents


@function("Read a file in the workspace. Lines come numbered (the numbers aren't part of the file). "
          "Read part of a long file with offset and limit. PDFs and Word files are read as their text, and "
          "images (png, jpg, gif, webp: screenshots, mockups, diagrams) are shown to you.", read_only=True)
def read_file(path: Annotated[str, FILE],
              offset: Annotated[int, "First line to read (1 is the first line)"] = 1,
              limit: Annotated[int, f"How many lines to read (0: up to {MAX_READ_LINES})"] = 0) -> str:
    file = reach(path, "read")
    if file.is_dir():
        raise ValueError(f"{path} is a folder: use list_files")
    if not file.is_file():
        raise ValueError(f"{path} doesn't exist" + _did_you_mean(path))
    if SENSITIVE.search(file.as_posix()) and (not _outside(file) or readable_outside(file)):
        _secrets_allowed(path)    # any other file outside the workspace was asked about by reach()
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
    _read[file] = file.stat().st_mtime_ns
    start = max(1, offset)
    count = limit if limit > 0 else MAX_READ_LINES
    end = min(len(lines), start + count - 1)
    shown = []
    for n in range(start, end + 1):
        line = lines[n - 1]
        if len(line) > MAX_LINE_CHARS:
            line = line[:MAX_LINE_CHARS] + f" [... {len(line) - MAX_LINE_CHARS} more characters]"
        shown.append(f"{n:>6}\t{line}")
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
    if _is_git():
        code, out = _run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], 60)
        if code == 0:
            return sorted({line for line in out.splitlines() if line and (workspace() / line).is_file()})
    found = []
    root = workspace()
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        found += [(Path(current) / f).relative_to(root).as_posix() for f in files]
        if len(found) > 50000:
            break
    return sorted(found)


def _walked(folder: Path) -> bool:
    """Whether git doesn't list a folder's files: it's outside the workspace, or was named though git ignores it."""
    root = workspace()
    return _outside(folder) or (folder != root and folder.is_dir() and git_ignores(folder, root))


def _files_under(base: Path, everything: bool = False) -> list[Path]:
    """
    The files under a folder git doesn't list, no links out of it. Hidden, dependency and cache folders are left out,
    unless `everything` in it is wanted.
    """
    found: list[Path] = []
    for current, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if everything or (d not in SKIP_DIRS and not d.startswith(".")))
        for name in sorted(files):
            file = Path(current) / name
            if file.is_file() and base in file.resolve().parents:
                found.append(file)
        if len(found) > 50000:
            break
    return found


def _glob_regex(pattern: str) -> "re.Pattern":
    """A glob as a regex over relative paths: ** any folders (or none), * and ? within one name."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    # A bare name or *.py matches at any depth, like most people expect
    return re.compile(out if "/" in pattern else "(?:.*/)?" + out)


@function("Find files in the workspace by a glob pattern, like **/*.py or src/**/test_*.py. Files git ignores "
          "are left out, unless `path` is a folder it ignores.", read_only=True)
@diagnostics.tells_errors
def list_files(pattern: Annotated[str, "Glob pattern; ** matches any folders"] = "**/*",
               path: Annotated[str, f"Folder to look in, {FOLDER}"] = ".") -> str:
    base = reach(path, "read")
    regex = _glob_regex(pattern)
    if _walked(base):
        matched = [_shown(f) for f in _files_under(base) if regex.fullmatch(f.relative_to(base).as_posix())]
    else:
        prefix = "" if base == workspace() else _rel(base) + "/"
        matched = [f for f in _files() if f.startswith(prefix) and regex.fullmatch(f[len(prefix):])]
    if not matched:
        return f"No files match {pattern} in {path}"
    shown = matched[:500]
    more = f"\n[... and {len(matched) - 500} more: use a narrower pattern]" if len(matched) > 500 else ""
    return "\n".join(shown) + more


@function("Search the workspace's files for a regular expression (ripgrep): for text, or a name you don't know (one you "
          "know: definition, and references for its uses). output_mode \"files\" lists only the "
          "files that match (cheapest, to find where something is), \"count\" how many matches each has, and "
          "\"content\" (the default) each matching line as path:line: text.", read_only=True)
@diagnostics.tells_errors
def search(pattern: Annotated[str, "Regular expression, e.g. def build_agent|class Agent"],
           path: Annotated[str, f"Folder or file to search, {FOLDER}"] = ".",
           glob: Annotated[str, "Only files matching this glob, e.g. *.py"] = "",
           ignore_case: Annotated[bool, "Match regardless of case"] = False,
           context: Annotated[int, "Lines to show before and after each match (content mode)"] = 0,
           output_mode: Annotated[Literal["content", "files", "count"], "What to return for each match"] = "content") -> str:
    re.compile(pattern)   # a bad pattern fails here, with Python's message
    if ".." in glob.split("/"):
        # git would follow it out of `path`, which is all that was asked about
        raise ValueError("a glob can't lead out of the folder that's searched: name the other folder as `path`")
    target = reach(path, "read")
    outside = _outside(target)
    named = _may_hold_secrets(target)
    if named and (not outside or readable_outside(target)):
        _secrets_allowed(path)    # as in read_file
    # Files that may hold secrets are only searched when they're asked for by name
    without = () if named else SENSITIVE_GLOBS
    # What's named is searched whether git ignores it or not
    ignored = target.is_file() or named or _walked(target)
    if target.is_file() and outside:
        # A saved command output, say: outside the workspace, so the git and ripgrep paths below don't apply
        code, out = _python_search(pattern, target, "", ignore_case, named)
        return out if code == 0 else "No matches."
    rel = _shown(target)
    mode = {"files": ["-l"], "count": ["-c"]}.get(output_mode, [])
    if shutil.which("rg") and not outside:
        args = ["rg", "--no-heading", "--color", "never", "--max-columns", "400"] + (mode or ["--line-number"])
        args += ["-i"] if ignore_case else []
        args += ["-C", str(context)] if context and not mode else []
        args += ["--no-ignore"] if ignored else []
        args += ["--hidden"] if named else []
        args += ["--glob", glob] if glob else []
        args += [arg for secret in without for arg in ("--iglob", f"!{secret}")]    # ripgrep takes these after --glob
        code, out = _run(args + ["-e", pattern, "--", rel], 60)
    elif _is_git() and not outside:
        args = ["git", "grep", "--untracked", "-E"] + (mode or ["--line-number"]) + (["-i"] if ignore_case else [])
        args += ["-C", str(context)] if context and not mode else []
        args += ["--no-exclude-standard"] if ignored else []
        code, out = _run(args + ["-e", pattern, "--", f"{rel}/{glob}" if glob and target.is_dir() else rel,
                                 *(f":(top,exclude,icase,glob){secret}" for secret in without)], 60)
    else:
        code, out = _python_search(pattern, target, glob, ignore_case, named)
        if mode and code == 0:
            counts: dict[str, int] = {}
            for line in out.splitlines():
                counts[line.split(":", 1)[0]] = counts.get(line.split(":", 1)[0], 0) + 1
            out = "\n".join(f if output_mode == "files" else f"{f}:{n}" for f, n in counts.items())
    lines = out.splitlines()
    if code not in (0, 1) and not lines:
        raise ValueError(out.strip() or "search failed")
    if not lines or code == 1:
        return "No matches."
    if len(lines) > 200:
        return "\n".join(lines[:200]) + f"\n[... {len(lines) - 200} more lines: narrow the pattern, path or glob]"
    return "\n".join(lines)


def _may_hold_secrets(path: Path) -> bool:
    """Whether a file or folder is one of SENSITIVE. The folders the workspace itself is in don't count."""
    return any(SENSITIVE.search(_shown(p)) for p in (path, path.resolve()))


def _python_search(pattern: str, target: Path, glob: str, ignore_case: bool, secrets: bool) -> tuple[int, str]:
    """`secrets`: the person allowed the target as one that may hold secrets, so its files are searched too."""
    regex = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    if target.is_file():
        files = [target]
    elif secrets or _walked(target):
        files = [f for f in _files_under(target, everything=secrets) if f.stat().st_size <= MAX_SEARCHED_BYTES]
    else:
        files = [workspace() / f for f in _files() if (workspace() / f).is_relative_to(target)]
    if not secrets and not target.is_file():
        # A yes for an ordinary folder doesn't cover the files in it that may hold secrets: read_file asks about each
        files = [f for f in files if not _may_hold_secrets(f)]
    out = []
    for file in files:
        if glob and not file.match(glob):
            continue
        try:
            for n, line in enumerate(file.read_text(encoding="utf-8").splitlines(), 1):
                if regex.search(line):
                    out.append(f"{_shown(file)}:{n}:{line[:400]}")
        except (UnicodeDecodeError, OSError):
            continue
    return (0 if out else 1), "\n".join(out)


# Lines that define something, for outline() in files that aren't Python: functions, classes, types,
# Markdown headings and TOML tables
OUTLINE_PATTERNS = re.compile(
    r"^\s*(export\s+)?(default\s+)?(async\s+)?function\*?\s+\w+"                              # JS/TS functions
    r"|^\s*(export\s+)?(default\s+)?(abstract\s+)?class\s+\w+"                                  # classes
    r"|^\s*(export\s+)?(const|let|var)\s+\w+\s*=\s*(async\s*)?(\([^)]*\)|\w+)\s*=>"             # arrow functions
    r"|^\s*(export\s+)?(interface|type|enum)\s+\w+"                                             # TS types
    r"|^(func|type)\s+"                                                                       # Go
    r"|^\s*(pub(\([^)]*\))?\s+)?(async\s+)?(fn|struct|enum|trait|impl|mod)\b"                     # Rust
    r"|^\s*(public|private|protected|internal)\s+[\w<>\[\], ]+\s+\w+\s*\("                       # Java, C#
    r"|^#{1,6}\s+\S"                                                                          # Markdown headings
    r"|^\[[^\]]+\]\s*$")                                                                      # TOML tables


def python_definitions(tree) -> list[tuple[int, "Definition"]]:
    """The classes, functions and methods of a parsed Python module, in order, as (depth, node): what outline and repo_map list."""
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
    if root not in _edits_allowed and not _outside(file):
        if _is_git():
            _edits_allowed[root] = True
        else:
            action = Action(
                "write", f"{root} isn't a git repository, so changes here can't be undone with git. "
                         f"Let the code agent change files in it for this session?",
                summary=f"change files in {root}, which isn't a git repository", path=root, keys=(f"write: {root}",),
                covers=f"files in {root}", yes_lasts=True, person_decides=True, doing=f"change files in {root}",
                needs=f"changing files in {root} needs a person's approval, and no one can approve it here")
            if refused := permit(action):
                # Not a no that holds: a question that waits for the person or was withdrawn, or a rule they can change
                if not is_unattended() and not _deny_rule(action) and not refused.startswith(WITHDRAWN):
                    _edits_allowed[root] = False
                raise ValueError(refused)
    if not _outside(file) and not _edits_allowed.get(root, True):
        raise ValueError("changing files in this workspace isn't allowed (it isn't a git repository and the "
                         "person said no): describe the change instead")
    if _plans.get(root) == "pending":
        raise ValueError("this is a @plan request: write your plan and ask the person to approve it with ask_user "
                         "(choices \"approve\" and \"change it\") before changing any file")
    if creating:
        return
    if file not in _read:
        if matched:
            return
        raise ValueError(f"read {_shown(file)} with read_file before changing it (cat in run_command doesn't count), "
                         f"so the change is based on what's there")
    if file.stat().st_mtime_ns != _read[file]:
        raise ValueError(f"{_shown(file)} changed since you read it (someone or something else edited it): "
                         f"read it again first")


def _proposed(changes: list[dict[str, str]]) -> str:
    """Edits as whoever approves them sees them: what goes and what comes."""
    lines = []
    for change in changes:
        for sign, text in (("-", change.get("old", "")), ("+", change.get("new", ""))):
            lines += [f"{sign} {line}" for line in str(text).splitlines()]
    return "\n".join(lines)


def _keep(file: Path) -> Path | None:
    """Before a write: keep the file as it is, for /undo, and outside the workspace in a backup too (returned)."""
    backup = rewind.back_up(file) if _outside(file) else None
    rewind.record(file)
    return backup


def _wrote(path: str, file: Path, before: str | None, after: str, backup: Path | None) -> str:
    """After a write: note it, and return what to tell the agent about it, on top of what it did."""
    rewind.wrote(file)
    _read[file] = file.stat().st_mtime_ns
    if not _outside(file):
        return diagnostics.after_edit(path, before, after)
    rewind.note_outside(file, backup)
    kept = f"The file as it was: {backup}" if backup else "It's a new file, so there is nothing to back up"
    return (f"\n\nThis file is outside the workspace: the change is applied already, and isn't part of the branch or its "
            f"diff. {kept}. Name the file and its backup in your report." + diagnostics.syntax_problems(path, before, after))


def _diff(path: str, before: str, after: str) -> str:
    """A unified diff of a change, for the person watching (the model gets the snippet instead)."""
    import difflib
    return "\n".join(difflib.unified_diff(before.splitlines(), after.splitlines(), f"a/{path}", f"b/{path}",
                                          n=2, lineterm=""))


def _snippet(text: str, at: int, new: str) -> str:
    """The lines around a change, numbered, to check it landed where it should."""
    first = text[:at].count("\n")
    last = first + new.count("\n")
    lines = text.splitlines()
    lo, hi = max(0, first - 3), min(len(lines), last + 4)
    return "\n".join(f"{n + 1:>6}\t{lines[n]}" for n in range(lo, hi))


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
    text = _read_exact(file)
    updated, at, count, new = _replace(text, path, old, new, replace_all)
    backup = _keep(file)
    _write_exact(file, updated)
    what = f"Replaced {count} occurrences in {path}" if replace_all else f"Edited {path}"
    from modulus.core.resources.llm.messages import ToolOutput
    return ToolOutput(f"{what}:\n{_snippet(updated, at, new)}" + _wrote(path, file, text, updated, backup),
                      diff=_diff(path, text, updated))


def _read_exact(file: Path) -> str:
    """A file's text with its line endings as they are (not turned into \\n)."""
    with open(file, encoding="utf-8", newline="") as f:
        return f.read()


def _write_exact(file: Path, text: str) -> None:
    with open(file, "w", encoding="utf-8", newline="") as f:
        f.write(text)


def _replace(text: str, path: str, old: str, new: str, replace_all: bool = False) -> tuple[str, int, int, str]:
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
    text = _read_exact(file)
    original = text
    landed = []
    for n, change in enumerate(edits, 1):
        if not isinstance(change, dict) or "old" not in change or "new" not in change:
            raise ValueError(f"edit {n} needs an \"old\" and a \"new\"")
        try:
            text, at, _, put = _replace(text, path, change["old"], change["new"])
        except ValueError as e:
            raise ValueError(f"edit {n} of {len(edits)} didn't apply, so the file wasn't changed: {e}")
        landed.append((at, put))
    backup = _keep(file)
    _write_exact(file, text)
    from modulus.core.resources.llm.messages import ToolOutput
    return ToolOutput(f"Made {len(edits)} edits to {path}:\n" + "\n...\n".join(_snippet(text, at, put) for at, put in landed)
                      + _wrote(path, file, original, text, backup), diff=_diff(path, original, text))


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
    file.parent.mkdir(parents=True, exist_ok=True)
    backup = _keep(file)
    file.write_text(content, encoding="utf-8")
    from modulus.core.resources.llm.messages import ToolOutput
    return ToolOutput(f"{'Replaced' if existed else 'Created'} {path} ({len(content.splitlines())} lines)"
                      + _wrote(path, file, before if existed else None, content, backup),
                      diff=_diff(path, before, content))
