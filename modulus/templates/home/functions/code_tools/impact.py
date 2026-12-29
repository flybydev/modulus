# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Which tests a change can affect, from the repository's import graph (Python only).

A test file is affected when it imports a changed module, directly or through other modules: changing
`app/models.py` selects `tests/test_models.py` by name, and also `tests/test_api.py` because it imports
`app/api.py`, which imports `app/models.py`. The quick check runs those first, and a small change is settled by
them when they pass (TEST_SCOPE "auto").

A test that compares with a data file (a golden file, a snapshot) can be affected without importing what changed: it
gets there by path, or through a registry. When such a file has a text the change took out of the code or of a settings
or prompt file, or names a function whose signature or decorators changed, the tests that read the file are affected
too (recorded_tests).

The graph can't see everything, so it says what it couldn't cover: a changed module no test reaches (loaded by
path, or untested), a conftest.py (it changes how every test beside it runs), or more test files than a quick
run should hold. Any of those sends the change to the whole suite, at the merge when one follows. Imports and tests
are read with `ast` (nothing runs). What a file has is remembered by its modification time while Modulus runs, and by its
content on disk, so that a new worktree reads its files but parses only the ones no worktree before it had (_scan).
"""

import ast
import contextlib
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tomllib
from collections import Counter, deque
from pathlib import Path

# A selection bigger than this isn't a quick run: the whole suite decides instead
RELATED_MAX = 40
# Don't parse more files than this (a vendored tree or a monorepo): the graph is skipped and names decide
MAX_FILES = 5000

# The modules a file imports, and how many test functions it has
Parsed = tuple[list[str], int]
# By repository, its files: (modification time and size, key on disk ("" when it isn't kept), what the file has). The last
# few repositories and worktrees only
_parsed: dict[Path, dict[str, tuple[tuple[int, int], str, Parsed]]] = {}
KEEP_ROOTS = 4
# Files kept on disk, one for each checkout with the files it and its worktrees had last: the latest written stay
KEEP_SAVED = 20
# Part of each entry's key: another version of this file, or of Python and so of its grammar, may read a file differently
_READER = hashlib.blake2b(Path(__file__).read_bytes() + sys.version.encode(), digest_size=16).digest()


def is_test(path: str) -> bool:
    name = Path(path).name
    return name.startswith("test_") or name.endswith("_test.py")


def module_name(path: str) -> str | None:
    """The dotted module a repository-relative .py path defines (src/ layout stripped), or None."""
    parts = list(Path(path).with_suffix("").parts)
    if not parts or Path(path).suffix != ".py":
        return None
    if parts[0] == "src" and len(parts) > 1:
        parts = parts[1:]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) if parts and all(p.isidentifier() for p in parts) else None


def _saved_file(root: Path) -> Path:
    """Where what the files of `root` have is kept: outside the repository, with the checkout a worktree was made from."""
    from modulus.core.project import home
    from modulus.core.resources.agent import ORIGIN_WORKSPACE

    checkout = os.path.realpath(ORIGIN_WORKSPACE.get() or root)
    return home().resolve() / ".modulus" / "python-imports" / f"{hashlib.sha256(checkout.encode()).hexdigest()[:16]}.json"


def _load_saved(file: Path) -> dict[str, list]:
    """What was kept, by key (see _key). Nothing when the file isn't exactly as _save wrote it: then it's all parsed again."""
    try:
        digest, _, body = file.read_bytes().partition(b"\n")
        return json.loads(body) if digest.decode() == hashlib.sha256(body).hexdigest() else {}
    except (OSError, ValueError):
        return {}


def _save(file: Path, entries: dict[str, Parsed]) -> None:
    """
    Keep `entries` in place of what was there. The file is replaced whole, so that of two sessions writing at once one
    wins, and what the other had to say is parsed again. Not being able to write only costs time.
    """
    scratch = file.with_name(f"{file.name}.{secrets.token_hex(4)}.tmp")
    body = json.dumps(entries).encode()
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        scratch.write_bytes(hashlib.sha256(body).hexdigest().encode() + b"\n" + body)
        os.replace(scratch, file)
        # Those of other checkouts, and what a crash left half written
        for old in sorted(file.parent.iterdir(), key=lambda f: f.stat().st_mtime, reverse=True)[KEEP_SAVED:]:
            old.unlink()
    except OSError:
        with contextlib.suppress(OSError):
            scratch.unlink(missing_ok=True)


def _key(path: str, data: bytes) -> str:
    """What a file has depends on nothing else: its content, its path (for relative imports), and who reads it."""
    return hashlib.blake2b(b"\0".join((_READER, os.fsencode(path), data)), digest_size=16).hexdigest()


def _scan(root: Path, paths: list[str]) -> dict[str, Parsed]:
    """What each of the Python files `paths` has (see _parse), parsing only the ones that weren't seen with that content."""
    before = _parsed.get(root, {})
    now: dict[str, tuple[tuple[int, int], str, Parsed]] = {}
    saved: dict[str, list] | None = None
    parsed = False
    for path in paths:
        try:
            # Before it's read: a change after this shows the next time
            stat = (root / path).stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
            if path in before and before[path][0] == stamp:
                now[path] = before[path]
                continue
            data = (root / path).read_bytes()
        except OSError:
            continue
        if saved is None:
            saved = _load_saved(_saved_file(root))
        key = _key(path, data)
        if key in saved:
            names, tests = saved[key]
            now[path] = stamp, key, (names, tests)
        elif found := _parse(path, data):
            now[path] = stamp, key, found
            parsed = True
        else:
            now[path] = stamp, "", ([], 0)
    _parsed.pop(root, None)
    _parsed[root] = now
    for old in list(_parsed)[:-KEEP_ROOTS]:
        _parsed.pop(old, None)
    if parsed:
        # Only what these files have, so it doesn't grow
        _save(_saved_file(root), {key: found for _, key, found in now.values() if key})
    return {path: found for path, (_, _, found) in now.items()}


def _parse(path: str, data: bytes) -> Parsed | None:
    """
    The modules a file imports (`import a.b` gives a.b, `from a.b import c` gives a.b and a.b.c), and how many test
    functions it has. None when it can't be parsed.
    """
    try:
        tree = ast.parse(data.decode("utf-8"))
    except (UnicodeDecodeError, SyntaxError, ValueError):
        return None
    names: list[str] = []
    tests = 0
    package = (module_name(path) or "").split(".")
    if not path.endswith("__init__.py"):
        package = package[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                # Relative: from the file's own package, up level - 1 packages
                base = package[:len(package) - node.level + 1] if node.level <= len(package) + 1 else []
                stem = ".".join(base + ([node.module] if node.module else []))
            else:
                stem = node.module or ""
            if stem:
                names.append(stem)
            names += [f"{stem}.{alias.name}" if stem else alias.name for alias in node.names]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            tests += 1
    return names, tests


def _python_files(root: Path) -> list[str] | None:
    """The repository's Python files, tracked and new (git's ignore rules apply), or None if there are too many."""
    files = _listed(root, "*.py")
    return files if files is not None and len(files) <= MAX_FILES else None


def _listed(root: Path, *patterns: str) -> list[str] | None:
    """The files git lists for `patterns`, tracked and new. With -z: else it escapes names with accents."""
    try:
        out = subprocess.run(["git", "ls-files", "-z", "-co", "--exclude-standard", "--", *patterns], cwd=root,
                             capture_output=True, text=True, errors="replace", timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return [name for name in out.split("\0") if name]


def test_counts(root: Path) -> dict[str, int]:
    """How many test functions each test file has (a parametrized one is one). Empty when there are too many files."""
    return {path: tests for path, (_, tests) in _scan(root, _python_files(root) or []).items() if is_test(path)}


# Folders tests keep their data in, wherever they are
_DATA_FOLDERS = {"tests", "test", "testdata", "__tests__", "golden", "goldens", "snapshots", "__snapshots__", "fixtures"}
# Not read for what they name: bigger ones, and more than this many
DATA_FILE_BYTES = 1_000_000
MAX_DATA_FILES = 3000
# A shorter text ("name", "utf-8") is in many files that have nothing to do with the change
TELLING_TEXT = 12
# Look for at most this many of the texts a change took out, the longest: a rewritten file can have thousands
MAX_TEXTS = 300
# Don't look for quoted texts in a longer line: it's data, not something a person wrote
LINE_CHARS = 10_000
# Changed files read for their texts, besides code: settings and prompts
_SETTINGS = {".toml", ".json", ".yaml", ".yml", ".prompt"}
_QUOTED = re.compile(r'"((?:[^"\\]|\\.)*)"|\'([^\']*)\'')
_VALUE = re.compile(r"^(?:-\s+)?[\w.-]+\s*[:=]\s*(\S.*)$")


def _is_settings(path: str) -> bool:
    file = Path(path)
    return file.suffix in _SETTINGS or (file.suffix in (".md", ".txt") and "prompts" in file.parts)


def _settings_texts(path: str, source: str) -> tuple[set[str], set[str]]:
    """
    The texts a settings or prompt file gives, line by line, and its own lines that say more than those. TOML and JSON are
    parsed. In another file, or a broken one, they are the quoted texts, what follows a `key:`, and the lines without any.
    """
    lines = {line.strip() for line in source.splitlines()}
    texts: set[str] = set()
    try:
        read = {".toml": tomllib.loads, ".json": json.loads}.get(Path(path).suffix)
        values = [read(source)] if read else None
    except (ValueError, RecursionError):
        values = None
    if values is None:
        for line in lines:
            value = _VALUE.match(line)
            quoted = list(_QUOTED.finditer(line)) if len(line) <= LINE_CHARS else []
            for found in quoted:
                try:
                    texts.add(found[2] if found[1] is None else json.loads(found[0]))
                except ValueError:
                    texts.add(found[1])
            if value or not quoted:
                texts.add(value[1] if value else line)
        return texts, lines - texts
    while values:
        value = values.pop()
        if isinstance(value, dict):
            values += value.values()
        elif isinstance(value, list):
            values += value
        elif isinstance(value, str):
            texts.update(line.strip() for line in value.splitlines())
    return texts, lines - texts


def _texts_and_signatures(source: str) -> tuple[set[str], dict[str, str]] | None:
    """
    The lines of the string literals in Python `source`, and each function's or class's signature and decorators, without
    the texts in them.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    texts: set[str] = set()
    signatures: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            texts.update(line.strip() for line in node.value.splitlines())
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            made_of = [*node.decorator_list, *(node.bases if isinstance(node, ast.ClassDef) else
                                               [node.args, *([node.returns] if node.returns else [])])]
            shape = ";".join(re.sub(r"Constant\(value=(?:'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\")", "Text(", ast.dump(part))
                             for part in made_of)
            # Two of the same name (methods, overloads) count as one
            signatures[node.name] = f"{signatures.get(node.name, '')}{shape}|"
    return texts, signatures


def _traces(root: Path, since: str, changed: list[str]) -> tuple[list[str], re.Pattern[str] | None]:
    """What a data file has when it was made from the files before the change: texts they no longer have, and names."""
    gone: set[str] = set()
    still: set[str] = set()     # also in another file, where the change moved it
    names: set[str] = set()
    lines: set[str] = set()     # of settings files, as they are there
    for path in changed:
        settings = _is_settings(path)
        if settings and _DATA_FOLDERS & set(Path(path).parts[:-1]):
            continue            # a data file itself: what it still has isn't settled
        if not settings and Path(path).suffix != ".py" or is_test(path):
            continue
        try:
            old = subprocess.run(["git", "show", f"{since}:{path}"], cwd=root, capture_output=True, text=True,
                                 errors="replace", timeout=30)
            new = (root / path).read_text(encoding="utf-8") if (root / path).is_file() else ""
        except (OSError, UnicodeDecodeError, subprocess.SubprocessError):
            continue
        if settings:
            if max(len(old.stdout), len(new)) <= DATA_FILE_BYTES:
                still = still.union(*_settings_texts(path, new))
                if old.returncode == 0:
                    before_texts, before_lines = _settings_texts(path, old.stdout)
                    gone |= before_texts | before_lines
                    lines |= before_lines
            continue
        after = _texts_and_signatures(new)
        if after is None:
            continue
        still |= after[0]
        before = _texts_and_signatures(old.stdout) if old.returncode == 0 else None
        if before is None:
            continue            # a new file
        gone |= before[0]
        names |= {name for name, signature in before[1].items() if after[1].get(name) != signature}
    texts = sorted((text for text in gone - still if len(text) >= TELLING_TEXT),
                   key=lambda text: (text in lines, -len(text), text))
    # Only in quotes, or as a call: `run` and `read` are words too
    named = re.compile(rf"[\"'`](?:{'|'.join(re.escape(name) for name in sorted(names))})[\"'`(]") if names else None
    return texts[:MAX_TEXTS], named


def _readers(data: str, sources: dict[str, str]) -> list[str]:
    """
    The test files that read the data file `data`, going by what they say: its name, else (snapshot tools) a test file of
    the same name as it or its folder, else those that name the most of the folders it's in.
    """
    path = Path(data)
    if named := [test for test, source in sources.items() if path.name in source]:
        return named
    if twins := [test for test in sources if Path(test).stem in {path.stem, path.name.split(".")[0], path.parent.name}]:
        return twins
    folders = [re.compile(rf"[\"'/]{re.escape(name)}[\"'/]") for name in path.parent.parts if name not in ("tests", "test")]
    named_folders = {test: sum(bool(folder.search(source)) for folder in folders) for test, source in sources.items()}
    most = max(named_folders.values(), default=0)
    return [test for test, number in named_folders.items() if most and number == most]


def _naming(test: str, source: str, data: str) -> list[str]:
    """The test functions in the test file `test` that name the data file `data`, as pytest names them."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    lines = source.split("\n")
    found: list[str] = []
    for top in tree.body:
        group = top if isinstance(top, ast.ClassDef) and top.name.startswith("Test") else None
        for node in group.body if group else [top]:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test") \
                    and not any("fixture" in ast.dump(decorator) for decorator in node.decorator_list):
                first = min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])
                if data in "\n".join(lines[first - 1:node.end_lineno]):
                    found.append("::".join([test, *([group.name] if group else []), node.name]))
    return list(dict.fromkeys(found))


def recorded_tests(root: Path, since: str, changed: list[str]) -> dict[str, list[str]]:
    """
    The tests that read a data file made from what the change took out of the code, settings or prompts: golden files and
    snapshots that have one of its texts, or name a function whose signature changed. By test file: its test functions
    that name such a file, or none when only the whole test file is known to read it. The files with the texts that are in
    the fewest data files come first. `since` is the commit the change started from.
    """
    texts, names = _traces(root, since, changed)
    listed = _listed(root) if texts or names else None
    if listed is None:
        return {}
    data = [name for name in listed if Path(name).suffix != ".py" and _DATA_FOLDERS & set(Path(name).parts[:-1])]
    if len(data) > MAX_DATA_FILES:
        return {}

    def text_of(name: str) -> str:
        try:
            file = root / name
            return file.read_text(encoding="utf-8") if file.stat().st_size <= DATA_FILE_BYTES else ""
        except (OSError, UnicodeDecodeError):
            return ""
    # Each text as it is, and as JSON writes it
    forms = {text: {text, json.dumps(text)[1:-1], json.dumps(text, ensure_ascii=False)[1:-1]} for text in texts}
    telling: dict[str, list[str]] = {}
    for name in data:
        body = text_of(name)
        has = [text for text, written in forms.items() if any(form in body for form in written)]
        if has or (names and names.search(body)):
            telling[name] = has
    if not telling:
        return {}
    sources = {name: text_of(name) for name in listed if name.endswith(".py") and is_test(name)}
    held = Counter(text for has in telling.values() for text in has)
    found: dict[str, list[str]] = {}
    whole: set[str] = set()
    for name in sorted(telling, key=lambda name: (min((held[text] for text in telling[name]), default=len(data) + 1), name)):
        for test in _readers(name, sources):
            naming = _naming(test, sources[test], Path(name).name)
            found[test] = list(dict.fromkeys([*found.get(test, []), *naming]))
            if not naming:
                whole.add(test)
    return {test: [] if test in whole else naming for test, naming in found.items()}


def affected_tests(root: Path, changed: list[str]) -> tuple[list[str], list[str]] | None:
    """
    Test files that import the changed modules, nearest to any of them first (direct importers, then through one
    module, ...), and the changed code files no test reaches. None when the graph can't be built.
    """
    files = _python_files(root)
    if files is None:
        return None
    modules = {path: module_name(path) for path in files}
    # Who imports what: module -> files importing it (one edge per imported name and each package above it)
    # Importing a.b.c runs a/__init__ and a/b/__init__ too, so it reaches the packages above it
    importers: dict[str, set[str]] = {}
    for path, (names, _) in _scan(root, files).items():
        for name in names:
            parts = name.split(".")
            for i in range(1, len(parts) + 1):
                importers.setdefault(".".join(parts[:i]), set()).add(path)
    # Test file -> how many imports away the nearest changed module is
    found: dict[str, int] = {}
    uncovered: list[str] = []
    for start in changed:
        start_module = module_name(start)
        if not start_module or is_test(start):
            continue
        reached = False
        seen = {start}
        queue = deque([(start_module, 1)])
        while queue:
            module, distance = queue.popleft()
            for path in sorted(importers.get(module, ())):
                if path in seen:
                    continue
                seen.add(path)
                if is_test(path):
                    reached = True
                    found[path] = min(distance, found.get(path, distance))
                elif through := modules.get(path):
                    queue.append((through, distance + 1))
        if not reached:
            uncovered.append(start)
    return sorted(found, key=found.__getitem__), uncovered
