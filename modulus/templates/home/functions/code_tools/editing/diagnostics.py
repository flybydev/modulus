# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What an edit broke, said in the edit's own result, so the agent fixes it in the same turn instead of finding out
at the check (or not at all, for a file the tests don't import).

Two kinds are fast enough to run within every edit: the file's syntax (Python compiled, JSON and TOML parsed, no
tools needed), and ruff, when the repository's static checks include it, on the file before and after the edit.

The third kind runs in the background: the errors a language server or type checker finds in the edited file and in the
files that mention what the edit changed (a changed function's callers). The same files are checked with the edited
file's old text, and only errors that weren't there then are reported. The edit waits a moment for them; later ones come
with the next result of any tool that carries them. Which program says what's an error is the repository's choice:

- Python: only the checker its static checks use. For pyright that's the language server installed with it: the same
  engine and settings, and it checks a file again in a fraction of the time a new pyright process takes. It can also
  be shown the old text, which the pyright command can't: without the server, that command checks the edited file, and
  the errors on changed lines are reported. mypy runs as a command, with the old text as a shadow file.
- Other languages: their language server, for files of a project that says how it's built (Language.projects).

A check that fails says nothing to the agent and leaves an entry in failures_file().

EDIT_DIAGNOSTICS = "off" turns all of it off.
"""

import configparser
import contextvars
import difflib
import functools
import json
import keyword
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
import weakref
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from code_tools.approvals.secret_names import SENSITIVE
from code_tools.editing import language_server
from code_tools.editing.language_server import Problem, ServerError
from code_tools.state import is_git, project_var, run_program, workspace

RUFF_LINE = re.compile(r"^.+?:(\d+):\d+: (\S+)(?: \[\*\])? (.*)$")
PYTHON = {".py", ".pyi"}


def _off() -> bool:
    return (project_var("EDIT_DIAGNOSTICS") or "on").lower() == "off"


def _syntax(path: str, text: str) -> list[str]:
    """The file's syntax error, as `line N: message`, or [] (for Python, JSON and TOML; other files aren't read)."""
    suffix = Path(path).suffix.lower()
    try:
        if suffix in PYTHON:
            compile(text, path, "exec", dont_inherit=True)
        elif suffix == ".json":
            json.loads(text)
        elif suffix == ".toml":
            import tomllib
            tomllib.loads(text)
    except SyntaxError as e:
        return [f"line {e.lineno}: syntax error: {e.msg}"]
    except json.JSONDecodeError as e:
        return [f"line {e.lineno}: invalid JSON: {e.msg}"]
    except ValueError as e:      # tomllib.TOMLDecodeError
        return [f"invalid TOML: {e}"]
    return []


def _ruff_command() -> str | None:
    """The ruff executable when the repository's static checks use ruff."""
    from code_tools.checks.static_checks import check_commands, check_tool_kind

    for command in check_commands()[0]:
        if check_tool_kind(command) == "ruff":
            return shlex.split(command)[0]
    return None


def _ruff(ruff: str, path: str, text: str) -> list[tuple[int, str, str]]:
    """Ruff's findings on `text` as the file `path`: (line, code, message)."""
    try:
        done = subprocess.run([ruff, "check", "--output-format=concise", "--stdin-filename", path, "-"],
                              cwd=workspace(), input=text, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    found = []
    for line in done.stdout.splitlines():
        m = RUFF_LINE.match(line)
        if m:
            found.append((int(m.group(1)), m.group(2), m.group(3)))
    return found


# ---------------------------------------------------------------------------
# What a language server or type checker says of an edit
# ---------------------------------------------------------------------------

# How long an edit waits for its errors. When the last check took longer than this, the next edit doesn't wait
WAIT = 1.0
# For one check by a server, starting it included, and the part of it for the files that aren't edited
SERVER_TIMEOUT = 20.0
OTHERS_TIME = 10.0
TYPE_TIMEOUT = 120
# How many other files that mention what changed are checked, the closest first
MAX_OTHERS = 20
SHOWN_PROBLEMS = 8
SHOWN_FILES = 5
MAX_FILE_BYTES = 400_000
# Files besides the sources that change what a server says
CONFIG_SUFFIXES = {".toml", ".json", ".mod", ".sum", ".work", ".txt"}
CONFIG_NAMES = {"pyproject.toml", "pyrightconfig.json", "package.json", "tsconfig.json", "jsconfig.json", "go.mod",
                "go.sum", "go.work", "Cargo.toml", "compile_commands.json", "compile_flags.txt"}
# An error the type checker's command printed: pyright's text output, and mypy's
TYPE_LINE = re.compile(r"^\s*(?P<file>.+?):(?P<line>\d+)(?::\d+)?(?: - |: )error: (?P<message>.*)$")
# Options of a configured type checker that take the next word as their value, and those that name what to check
# or how to print it, which are left out
VALUED = {"--pythonpath", "--project", "--pythonversion", "--pythonplatform", "--venvpath", "--typeshedpath", "--level",
          "--config-file", "--python-version", "--platform", "--python-executable", "--cache-dir", "--exclude",
          "--follow-imports"}
LEFT_OUT = {"-m", "--module", "-c", "--command", "--package"}
DROPPED = {"--outputjson", "--watch", "-w", "--stats", "--pretty", "--threads"}


@dataclass
class Found:
    """Errors of a finished check that the agent wasn't told about yet."""
    job: "Job"
    text: str
    batch: dict[str, str | None]                    # the edited files, with their text before
    stamps: dict[str, tuple[int, int] | None]       # the files it's about, as they were when they were checked
    # Weak references to the agents that made the edits and weren't told yet, when they're known
    agents: list[Any] = field(default_factory=list)


@dataclass
class Job:
    """The checks of one language in one workspace: one at a time, edits made meanwhile are checked together next."""
    root: Path
    language: language_server.Language
    # The edited files that aren't checked yet, with their text before the first of those edits (None: a new file)
    waiting: dict[str, str | None] = field(default_factory=dict)
    # The same for files that don't parse: they wait for the edit that repairs them
    held: dict[str, str | None] = field(default_factory=dict)
    running: bool = False
    idle: threading.Event = field(default_factory=threading.Event)
    took: float = 0.0
    agents: dict[str, Any] = field(default_factory=dict)       # by file, a weak reference to the agent that edited it


_jobs: dict[tuple[Path, str], Job] = {}
_found: list[Found] = []
_found_lock = threading.Lock()

MAX_LOG_BYTES = 200_000
MAX_LOGGED = 4000
_logged: set[tuple[Path, str]] = set()      # each failure is logged once per workspace: every edit may repeat it


def failures_file() -> Path:
    """Where checks that failed are logged: beside the home project's sessions and runs."""
    from modulus.core.project import home
    return home() / ".modulus" / "edit-checks.log"


def _log_failure(root: Path, checker: str, why: str) -> None:
    """Add a check that failed to the log. A log that can't be written is skipped."""
    from modulus.core.crash import scrub_secrets

    if (root, why) in _logged:
        return
    _logged.add((root, why))
    try:
        file = failures_file()
        file.parent.mkdir(parents=True, exist_ok=True)
        if file.exists() and file.stat().st_size > MAX_LOG_BYTES:
            file.replace(file.with_suffix(".log.old"))
        with open(file, "a", encoding="utf-8", errors="replace") as log:
            log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {root} {checker}: "
                      f"{scrub_secrets(why.strip())[-MAX_LOGGED:]}\n")
    except (OSError, ValueError):
        pass


def _stamp(file: Path) -> tuple[int, int] | None:
    try:
        stat = file.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def _text(file: Path) -> str | None:
    try:
        return file.read_text(encoding="utf-8") if file.stat().st_size <= MAX_FILE_BYTES else None
    except (OSError, UnicodeDecodeError):
        return None


def _type_checker() -> list[str] | None:
    """The type checker the repository's static checks run (pyright or mypy) as a command line, with its options."""
    from code_tools.checks.static_checks import check_commands, check_tool_kind

    for command in check_commands()[0]:
        kind = check_tool_kind(command)
        if kind in ("pyright", "mypy"):
            parts = shlex.split(command)
            at = next((i for i, p in enumerate(parts) if Path(p).name == kind), 0)
            options, rest = [], iter(parts[at + 1:])
            for part in rest:
                if part in VALUED or (part == "-p" and kind == "pyright"):
                    options += [part, next(rest, "")]
                elif part in LEFT_OUT or part == "-p":
                    next(rest, None)
                elif part.startswith("-") and part not in DROPPED:
                    options.append(part)
            return [*parts[:at + 1], *options]
    return None


def _checker_at(checker: list[str]) -> int:
    """Where the type checker itself is in its command line."""
    return next((i for i, part in enumerate(checker) if Path(part).name in ("pyright", "mypy")), 0)


def _changed_lines(before: str | None, after: str) -> set[int]:
    """The 1-based lines of `after` that the edit added or changed (every line, for a new file)."""
    new = after.splitlines()
    if before is None:
        return set(range(1, len(new) + 1))
    changed: set[int] = set()
    for tag, _, _, j1, j2 in difflib.SequenceMatcher(None, before.splitlines(), new, autojunk=False).get_opcodes():
        if tag in ("replace", "insert"):
            changed.update(range(j1 + 1, j2 + 1))
        elif tag == "delete":
            changed.update({j1, j1 + 1})
    return changed


ASSIGNED = re.compile(r"^(?P<indent>\s*)(?P<own>self\.|this\.)?(?:(?:export|default|const|let|var|pub|static|final|readonly|"
                      r"public|private|protected)\s+)*(?P<name>[A-Za-z_]\w*)\s*(?::|=(?!=))")
# A declaration the map of definitions doesn't list: a C prototype, a method of an interface
DECLARED = re.compile(r"^\s*(?!(?:return|if|for|while|switch|catch|else|throw|new|delete|await|case|func)\b)"
                      r"(?:[\w:<>,*&\[\]~ ]*[ *&])?(?P<name>[A-Za-z_]\w*)\s*(?:<[^()]*>)?\(")
COMMENT = re.compile(r"^\s*(?:#(?!\s*define)|//|/?\*)")


def _changed_names(path: str, before: str, after: str) -> set[str]:
    """
    What an edit may have changed for other files: the functions and classes its lines are in, the attributes and
    top-level names they set, and the names that are gone from the file.
    """
    from code_tools.editing.symbols import WORD, extract_located

    names: set[str] = set()
    for text, other in ((before, after), (after, before)):
        lines = text.splitlines()
        defs = extract_located(path, text)
        for number in _changed_lines(other, text):
            if not 0 < number <= len(lines) or not lines[number - 1].strip():
                continue
            # Python's definitions say where they end; elsewhere it's the last one that starts above the line
            around = [d for d in defs if d[3] <= number and (d[4] is None or number <= d[4])]
            inner = around[-1] if around else None
            if inner is not None:
                names.add(inner[2])
                if inner[2].startswith("__"):       # a changed __init__ breaks the uses of the class
                    names.update(d[2] for d in around[-2:-1])
            assigned = ASSIGNED.match(lines[number - 1])
            if assigned and (assigned["own"] or not assigned["indent"]
                             or (inner is not None and re.match(r"(?:\w+ )*class\b", inner[1]))):
                names.add(assigned["name"])
            if Path(path).suffix.lower() not in PYTHON and (declared := DECLARED.match(lines[number - 1])):
                names.add(declared["name"])
            if text is before and not COMMENT.match(lines[number - 1]):
                names.update(word for word in WORD.findall(lines[number - 1])
                             if not re.search(rf"\b{word}\b", after))
    return {name for name in names if not name.startswith("__") and not keyword.iskeyword(name)}


def _others(root: Path, language: language_server.Language, edited: set[str], names: set[str]) -> list[str]:
    """The other files of the language that mention one of `names`, those near the edited files first, tests last."""
    from code_tools.editing.symbols import candidate_files, is_test_path

    if not names:
        return []
    listed = [name for name in candidate_files(root) if Path(name).suffix.lower() in language.ids
              and name not in edited and not SENSITIVE.search(name)]
    code, out = run_program(["git", "grep", "-lzwF", "--untracked", *(arg for name in sorted(names) for arg in ("-e", name)),
                      "--", *(f"*{suffix}" for suffix in language.ids)], 20) if is_git() else (1, "no git")
    if code == 0 or not out:
        mentioning = set(out.split("\0"))
        listed = [name for name in listed if name in mentioning]
    else:       # it failed or took too long, which isn't the same as finding none
        word = re.compile(rf"\b(?:{'|'.join(map(re.escape, names))})\b")
        listed = [name for name in listed if word.search(_text(root / name) or "")]

    def distance(name: str) -> int:
        folder = Path(name).parent.parts
        return min(len(folder) + len(other) - 2 * len(os.path.commonprefix([folder, other]))
                   for other in (Path(e).parent.parts for e in edited))
    return sorted(listed, key=lambda name: (is_test_path(name), distance(name), name))


def _in_project(root: Path, name: str, language: language_server.Language) -> bool:
    """Whether a file is under a folder that says how the project is built, when the language needs one."""
    return not language.projects or any((root / folder / project).is_file()
                                        for folder in Path(name).parents for project in language.projects)


def _new_problems(had: list[Problem], has: list[Problem], before: str | None, after: str) -> list[Problem]:
    """The errors in `has` that aren't in `had`, which are about the text before: an old one moves with its line."""
    def said(p: Problem) -> tuple[str, str]:
        return p.code, re.sub(r"\bline \d+", "line", p.message)     # "already defined on line 10" moves too

    moved: dict[int, int] = {}
    if before is not None and before != after:
        matcher = difflib.SequenceMatcher(None, before.splitlines(), after.splitlines(), autojunk=False)
        moved = {i + n + 1: j + n + 1 for i, j, size in matcher.get_matching_blocks() for n in range(size)}
    else:
        moved = {p.line: p.line for p in had}
    places = Counter((moved.get(p.line), said(p)) for p in had)
    left = Counter(said(p) for p in had)
    rest = []
    for problem in has:
        if places[(problem.line, said(problem))] > 0:
            places[(problem.line, said(problem))] -= 1
            left[said(problem)] -= 1
        else:
            rest.append(problem)
    new = []
    for problem in rest:       # the same error on a line that was changed too
        if left[said(problem)] > 0:
            left[said(problem)] -= 1
        else:
            new.append(problem)
    return new


@dataclass
class Checked:
    """What a check found: new errors by file, or with `known` False those on changed lines, which may be old ones."""
    checker: str
    problems: dict[str, list[Problem]]
    known: bool = True
    skipped: int = 0        # files that mention what changed and weren't checked
    # The files that weren't edited, as they were before they were read
    stamps: dict[str, tuple[int, int] | None] = field(default_factory=dict)


def _by_server(job: Job, before: dict[str, str | None], after: dict[str, str], others: list[str]) -> Checked:
    """Ask the language's server. Raises ServerError when it can't say."""
    from code_tools.editing.symbols import candidate_files

    root, language = job.root, job.language
    files = {name: stamp for name in candidate_files(root)
             if (Path(name).suffix.lower() in language.ids or Path(name).name in CONFIG_NAMES)
             and (stamp := _stamp(root / name))}
    texts = {name: text for name in others[:MAX_OTHERS] if (text := _text(root / name)) is not None}
    documents = language_server.open_documents(root, language.key, files, {*language.ids, *CONFIG_SUFFIXES},
                                               time.monotonic() + SERVER_TIMEOUT)
    with documents:
        documents.show({**after, **texts})
        has = documents.problems(after)
        has |= documents.problems(texts, until=min(time.monotonic() + OTHERS_TIME, documents.deadline))
        reached = len(texts.keys() & has.keys())
        failing = [name for name, problems in has.items() if problems]
        new = {name: has[name] for name in failing if before.get(name, "") is None}
        compared = [name for name in failing if name not in new]
        if compared and any(text is not None for text in before.values()):
            documents.show({name: text or "" for name, text in before.items()})
            had = documents.problems(compared)
            new |= {name: _new_problems(had[name], has[name], before.get(name), after.get(name, ""))
                    for name in compared}
            again = [name for name in compared if new[name]]
            if again:
                # Only what it says again: a server that was still loading the project finds errors that aren't there
                documents.show(after)
                has = documents.problems(again)
                for name in again:
                    still = Counter(has[name])
                    new[name] = [p for p in new[name] if still[p] > 0]
    return Checked(documents.server.name, {name: problems for name, problems in new.items() if problems},
                   skipped=len(others) - reached, stamps={name: files.get(name) for name in texts})


def _run_checker(command: list[str], root: Path) -> tuple[int, dict[str, list[Problem]]] | None:
    """Run a type checker's command: its exit code and the errors by file, or None when it didn't finish."""
    name = Path(command[_checker_at(command)]).name
    try:
        done = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=TYPE_TIMEOUT)
    except subprocess.TimeoutExpired:
        _log_failure(root, name, f"it didn't finish in {TYPE_TIMEOUT} seconds")
        return None
    except (OSError, subprocess.SubprocessError) as exc:
        _log_failure(root, name, f"it didn't run: {exc}")
        return None
    if done.returncode not in (0, 1):
        _log_failure(root, name, f"exit code {done.returncode}: {done.stderr or done.stdout}")
    found: dict[str, list[Problem]] = {}
    for line in done.stdout.splitlines():
        m = TYPE_LINE.match(line)
        if m:
            file = (root / m["file"]).resolve()
            if file.is_relative_to(root):
                found.setdefault(file.relative_to(root).as_posix(), []).append(Problem(int(m["line"]), m["message"].strip()))
    return done.returncode, found


def _mypy_excluded(root: Path) -> Callable[[str], bool]:
    """Which files the project's settings keep mypy from checking, unless a command names them."""
    import tomllib

    patterns: list[str] = []
    try:
        for name in ("mypy.ini", ".mypy.ini", "setup.cfg"):
            if (root / name).is_file():
                config = configparser.RawConfigParser()
                config.read(root / name, encoding="utf-8")
                patterns += [p for p in [config.get("mypy", "exclude", fallback="")] if p]
        if (root / "pyproject.toml").is_file():
            settings = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8")).get("tool", {}).get("mypy", {})
            exclude = settings.get("exclude") or []
            patterns += [exclude] if isinstance(exclude, str) else exclude
        compiled = [re.compile(p) for p in patterns]
    except (OSError, ValueError, TypeError, AttributeError, configparser.Error, re.error):
        return lambda name: False
    return lambda name: any(p.search(name) for p in compiled)


def _by_command(checker: list[str], root: Path, before: dict[str, str | None], after: dict[str, str],
                others: list[str]) -> Checked | None:
    """Run the type checker's own command: mypy also on the text before, and pyright on the edited files only."""
    name = Path(checker[_checker_at(checker)]).name
    if name == "mypy":
        paths = [*after, *others[:MAX_OTHERS]]
        stamps = {other: _stamp(root / other) for other in others[:MAX_OTHERS]}
        ran = _run_checker([*checker, *paths], root)
        if ran is not None and ran[0] not in (0, 1) and len(paths) > len(after):
            # It refuses some files together (two modules of one name)
            paths = [*after]
            ran = _run_checker([*checker, *paths], root)
        if ran is None or not any(ran[1].get(path) for path in paths):
            return None
        has = {path: ran[1][path] for path in paths if ran[1].get(path)}
        with tempfile.TemporaryDirectory(prefix="modulus-mypy-") as folder:
            shadows: list[str] = []
            for i, (path, text) in enumerate(before.items()):
                old = Path(folder) / f"{i}{Path(path).suffix}"
                old.write_text(text or "", encoding="utf-8")
                shadows += ["--shadow-file", path, str(old)]
            was = _run_checker([*checker, *shadows, *paths], root)
        if was is not None and was[0] in (0, 1):
            new = {path: problems if before.get(path, "") is None else
                   _new_problems(was[1].get(path, []), problems, before.get(path), after.get(path, ""))
                   for path, problems in has.items()}
            return Checked(name, {path: problems for path, problems in new.items() if problems},
                           skipped=len(others) - len(paths) + len(after), stamps=stamps)
    else:
        ran = _run_checker([*checker, *after], root)
        if ran is None:
            return None
        has = ran[1]
    changed = {path: _changed_lines(before[path], text) for path, text in after.items()}
    return Checked(name, {path: kept for path, lines in changed.items()
                          if (kept := [p for p in has.get(path, []) if p.line in lines])}, known=False)


def _servers_pyright(checker: list[str], root: Path) -> bool:
    """
    Whether the language server that would run is the one installed with the repository's pyright, and does what the
    command does: it reads the same settings, and finds the same Python, but takes no other options.
    """
    at, env = _checker_at(checker), language_server.server_env(root)
    # The server takes the first Python on PATH, which is the virtualenv's
    options = checker[at + 1:]
    if Path(checker[at]).name != "pyright" or (
            options and options != ["--pythonpath", str(Path(env.get("VIRTUAL_ENV", "")) / "bin" / "python")]):
        return False
    pyright = shutil.which(checker[at], path=env.get("PATH"))
    servers = language_server.installed_servers(root, ".py")
    if not pyright or not servers:
        return False
    return Path(servers[0][0]) == Path(pyright).with_name("pyright-langserver")


def _left_out(checker: list[str], root: Path) -> Callable[[str], bool]:
    """Which files the project's settings keep the type checker from checking, unless they're named."""
    if Path(checker[_checker_at(checker)]).name == "mypy":
        return _mypy_excluded(root)
    analyzed = language_server.analyzed("pyright", root)
    return lambda name: analyzed is not None and not analyzed(name)


def _check(job: Job, batch: dict[str, str | None], after: dict[str, str]) -> tuple[Checked, set[str]] | None:
    """The errors the edits in `batch` caused, and the names they changed. None when nothing can say."""
    root, language = job.root, job.language
    changed = {path: _changed_names(path, before, after[path]) for path, before in batch.items() if before is not None}
    names = set().union(*changed.values())
    if language is not language_server.PYTHON:
        others = [name for name in _others(root, language, set(batch), names) if _in_project(root, name, language)]
        return _by_server(job, batch, after, others), names
    checker = _type_checker()
    if checker is None:
        return None
    # A file the settings leave out (often the tests) isn't judged for an edit of the code they cover. An edited file is
    # always judged, so when it's left out itself, the others like it that use what it changed are too
    left_out = _left_out(checker, root)
    theirs = _others(root, language, set(batch), set().union(*(n for path, n in changed.items() if left_out(path))))
    others = [name for name in _others(root, language, set(batch), names) if name in theirs or not left_out(name)]
    if _servers_pyright(checker, root):
        try:
            return _by_server(job, batch, after, others), names
        except ServerError as exc:
            _log_failure(root, "pyright-langserver", f"{exc} (the pyright command checks the edited files only)")
    checked = _by_command(checker, root, batch, after, others)
    return (checked, names) if checked is not None else None


def _report(root: Path, batch: dict[str, str | None], checked: Checked, names: set[str]) -> str:
    """The errors as the agent reads them, those that name what changed first."""
    word = re.compile(rf"\b(?:{'|'.join(map(re.escape, sorted(names)))})\b") if names else None
    ranked = []
    for path, problems in checked.problems.items():
        lines = (_text(root / path) or "").splitlines()

        def unrelated(p: Problem, lines: list[str] = lines) -> bool:
            line = lines[p.line - 1] if 0 < p.line <= len(lines) else ""
            return not (word and (word.search(p.message) or word.search(line)))
        problems = sorted(problems, key=lambda p: (unrelated(p), p.line))
        ranked.append((unrelated(problems[0]), path not in batch, path, problems))
    ranked.sort(key=lambda entry: entry[:2])        # and as they came, the closest files first
    out = []
    for _, _, path, problems in ranked[:SHOWN_FILES]:
        out.append(f"{checked.checker} on {path}, after your edit:" if not checked.known else
                   path if path in batch else f"{path} (not edited)")
        out += [f"  line {p.line}: {p.message}" for p in problems[:SHOWN_PROBLEMS]]
        if len(problems) > SHOWN_PROBLEMS:
            out.append(f"  and {len(problems) - SHOWN_PROBLEMS} more")
    if rest := ranked[SHOWN_FILES:]:
        out.append(f"and {sum(len(entry[3]) for entry in rest)} more in {len(rest)} other file(s)")
    if checked.skipped:
        out.append(f"({checked.skipped} more file(s) that mention what changed weren't checked)")
    edited = ", ".join(sorted(batch)[:3]) + (f" and {len(batch) - 3} more" if len(batch) > 3 else "")
    head = (f"Your edit of {edited} caused these errors, by {checked.checker} (fix them now):" if checked.known else
            "Type errors on lines you changed (fix them now):")
    return f"\n\n{head}\n" + "\n".join(out)


def _work(job: Job) -> None:
    """Check a job's waiting edits until there are none."""
    while True:
        with _found_lock:
            batch, job.waiting = job.waiting, {}
            agents = {path: job.agents[path] for path in batch if path in job.agents}
            if not batch:
                job.running = False
                job.idle.set()
                return
        began = time.monotonic()
        warm = language_server.is_running(job.root, job.language.key)
        found = None
        try:
            stamps = {path: _stamp(job.root / path) for path in batch}
            after = {path: text for path in batch if (text := _text(job.root / path)) is not None}
            if job.language is language_server.PYTHON and (broken := {p for p, text in after.items() if _syntax(p, text)}):
                with _found_lock:
                    job.held = {**job.held, **{path: batch[path] for path in broken}}
                after = {path: text for path, text in after.items() if path not in broken}
            batch = {path: before for path, before in batch.items() if path in after and before != after[path]}
            after = {path: after[path] for path in batch}
            result = _check(job, batch, after) if batch else None
            if result is not None and result[0].problems:
                checked, names = result
                stamps = {path: stamps[path] for path in batch}
                stamps |= {path: checked.stamps.get(path) for path in checked.problems if path not in batch}
                editors = {id(ref): ref for path, ref in agents.items() if path in batch}
                found = Found(job, _report(job.root, batch, checked, names), batch, stamps, [*editors.values()])
        except ServerError as exc:      # an edit never fails for its check
            _log_failure(job.root, f"language server for {job.language.key}", str(exc))
        except Exception:
            _log_failure(job.root, "check of an edit", traceback.format_exc())
        started = not warm and language_server.is_running(job.root, job.language.key)
        with _found_lock:
            # Starting the server says nothing about how long the next check takes
            job.took = 0.0 if started else time.monotonic() - began
            if job.waiting:
                # Edited again since: what this found may be fixed already, so both edits are checked together
                job.waiting = {**job.waiting, **batch}
            elif found is not None:
                _found.append(found)


def _start(job: Job) -> None:
    """Check a job's waiting edits, in a thread of its own unless one is running. Called with _found_lock held."""
    if job.running or not job.waiting:
        return
    job.running = True
    job.idle.clear()
    # In the caller's context: which workspace and checkout it's about, and the session's settings
    threading.Thread(target=contextvars.copy_context().run, args=(_work, job), daemon=True).start()


def _queue(path: str, before: str | None, start: bool = True) -> Job | None:
    """Have an edited file checked, when something can. With `start` False it doesn't parse, and waits for an edit."""
    language = language_server.LANGUAGES.get(Path(path).suffix.lower())
    if language is None:
        return None
    root = workspace()
    file = (root / path).resolve()
    if not file.is_relative_to(root):
        return None
    name = file.relative_to(root).as_posix()
    if language is language_server.PYTHON:
        if _type_checker() is None:
            return None
    elif not _in_project(root, name, language) or not language_server.installed_servers(root, language.key):
        return None
    from modulus.core.resources.agent import running_agent
    agent = running_agent()
    with _found_lock:
        job = _jobs.setdefault((root, language.key), Job(root, language))
        if agent is not None:
            job.agents[name] = weakref.ref(agent)
        text = before.replace("\r\n", "\n") if before is not None else None
        if start:
            job.waiting = {**job.waiting, **job.held}
            job.held = {}
            job.waiting.setdefault(name, text)
            _start(job)
        else:
            job.held.setdefault(name, job.waiting.pop(name, text))
    return job


def found_since() -> str:
    """
    What the checks found since the agent was last told, as text to append to a result, or "". Only for this
    workspace and the agent that made the edit. When a file it's about has changed, the edit is checked again instead.
    """
    from modulus.core.resources.agent import running_agent

    with _found_lock:
        if not _found:
            return ""
        root, agent = workspace(), running_agent()
        told = []
        for found in list(_found):
            editors = [ref for ref in found.agents if ref() is not None]
            others = [ref for ref in editors if ref() is not agent] if agent is not None else []
            if found.job.root != root or (others and len(others) == len(editors)):
                if not found.job.root.is_dir():
                    _found.remove(found)        # a worktree that is gone
                continue
            _found.remove(found)
            if all(_stamp(root / path) == stamp for path, stamp in found.stamps.items()):
                told.append(found.text)
                if others:          # who edited in the same check hears of it too
                    found.agents = others
                    _found.append(found)
            else:
                found.job.waiting = {**found.job.waiting, **found.batch}
                _start(found.job)
    return "".join(told)


def tells_errors(tool: Callable[..., Any]) -> Callable[..., Any]:
    """Under @function: the tool's result also carries errors of earlier edits that were found after their result."""
    @functools.wraps(tool)
    def with_errors(*args: Any, **kwargs: Any) -> Any:
        result = tool(*args, **kwargs)
        return result + found_since() if type(result) is str else result
    return with_errors


def syntax_problems(path: str, before: str | None, after: str) -> str:
    """after_edit for a file outside the workspace, which the project's linter and type checker have no say in."""
    if _off():
        return ""
    had = _syntax(path, before) if before is not None else []
    problems = [p for p in _syntax(path, after) if p not in had]
    return (f"\n\nThis edit introduced problems in {path} (fix them now):\n"
            + "\n".join(f"  {p}" for p in problems[:8])) if problems else ""


def after_edit(path: str, before: str | None, after: str) -> str:
    """What the edit of `path` from `before` (None: a new file) to `after` introduced, as text to append, or ""."""
    if _off():
        return ""
    earlier = found_since()
    broken = _syntax(path, after)
    problems = [p for p in broken if before is None or p not in _syntax(path, before)]
    if not problems and Path(path).suffix.lower() in PYTHON:
        ruff = _ruff_command()
        if ruff:
            had = Counter((code, message) for _, code, message in (_ruff(ruff, path, before) if before else []))
            for line, code, message in _ruff(ruff, path, after):
                if had[(code, message)] > 0:
                    had[(code, message)] -= 1
                    continue
                problems.append(f"line {line}: {code} {message}")
    # A file that doesn't parse has one error that matters, and is compared with its text before this once it does
    job = _queue(path, before, start=not broken)
    if job is not None and not broken and job.took <= WAIT:
        job.idle.wait(WAIT)
    later = found_since()
    if not problems:
        return earlier + later
    shown = problems[:8] + ([f"and {len(problems) - 8} more"] if len(problems) > 8 else [])
    return (earlier + "\n\nThis edit introduced problems in " + path + " (fix them now):\n"
            + "\n".join(f"  {p}" for p in shown) + later)
