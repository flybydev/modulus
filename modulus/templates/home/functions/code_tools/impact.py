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
gets there by path, or through a registry. When such a file has a text the change took out of the code, or names a
function whose signature or decorators changed, the tests that read the file are affected too (data_tests).

The graph can't see everything, so it says what it couldn't cover: a changed module no test reaches (loaded by
path, or untested), a conftest.py (it changes how every test beside it runs), or more test files than a quick
run should hold. Any of those sends the change to the whole suite, at the merge when one follows. Imports and tests
are read with `ast` (nothing runs), and parsed files are remembered by modification time, so a check costs a directory
listing after the first.
"""

import ast
import json
import re
import subprocess
from collections import deque
from pathlib import Path

# A selection bigger than this isn't a quick run: the whole suite decides instead
RELATED_MAX = 40
# Don't parse more files than this (a vendored tree or a monorepo): the graph is skipped and names decide
MAX_FILES = 5000

# path -> (mtime, imported module names, number of test functions)
_parsed: dict[Path, tuple[float, list[str], int]] = {}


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


def _read(root: Path, path: str) -> tuple[list[str], int]:
    """
    The modules a file imports (`import a.b` gives a.b, `from a.b import c` gives a.b and a.b.c), and how many test
    functions it has.
    """
    full = root / path
    try:
        mtime = full.stat().st_mtime
    except OSError:
        return [], 0
    cached = _parsed.get(full)
    if cached and cached[0] == mtime:
        return cached[1], cached[2]
    try:
        tree = ast.parse(full.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
        tree = None
    names: list[str] = []
    tests = 0
    package = (module_name(path) or "").split(".")
    if not path.endswith("__init__.py"):
        package = package[:-1]
    for node in ast.walk(tree) if tree else ():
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
    _parsed[full] = (mtime, names, tests)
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
    return {path: _read(root, path)[1] for path in _python_files(root) or [] if is_test(path)}


# Folders tests keep their data in, wherever they are
_DATA_FOLDERS = {"tests", "test", "testdata", "__tests__", "golden", "goldens", "snapshots", "__snapshots__", "fixtures"}
# Not read for what they name: bigger ones, and more than this many
DATA_FILE_BYTES = 1_000_000
MAX_DATA_FILES = 3000
# A shorter text ("name", "utf-8") is in many files that have nothing to do with the change
TELLING_TEXT = 12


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


def _traces(root: Path, since: str, changed: list[str]) -> re.Pattern[str] | None:
    """What a data file has when it was made from the code before the change: texts it no longer has, and names."""
    gone: set[str] = set()
    still: set[str] = set()     # also in another file, where the change moved it
    names: set[str] = set()
    for path in changed:
        if Path(path).suffix != ".py" or is_test(path):
            continue
        try:
            old = subprocess.run(["git", "show", f"{since}:{path}"], cwd=root, capture_output=True, text=True,
                                 errors="replace", timeout=30)
            new = (root / path).read_text(encoding="utf-8") if (root / path).is_file() else ""
        except (OSError, UnicodeDecodeError, subprocess.SubprocessError):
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
    texts = sorted(text for text in gone - still if len(text) >= TELLING_TEXT)
    # As the text is, and as JSON writes it
    found = [re.escape(form) for text in texts
             for form in {text, json.dumps(text)[1:-1], json.dumps(text, ensure_ascii=False)[1:-1]}]
    if names:
        # Only in quotes, or as a call: `run` and `read` are words too
        found.append(rf"[\"'`](?:{'|'.join(re.escape(name) for name in sorted(names))})[\"'`(]")
    return re.compile("|".join(found)) if found else None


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


def data_tests(root: Path, since: str, changed: list[str]) -> list[str]:
    """
    The tests that read a data file made from what the change took out of the code: golden files and snapshots that
    have one of its texts, or name a function whose signature changed. `since` is the commit the change started from.
    """
    traces = _traces(root, since, changed)
    listed = _listed(root) if traces is not None else None
    if traces is None or listed is None:
        return []
    data = [name for name in listed if Path(name).suffix != ".py" and _DATA_FOLDERS & set(Path(name).parts[:-1])]
    if len(data) > MAX_DATA_FILES:
        return []

    def text_of(name: str) -> str:
        try:
            file = root / name
            return file.read_text(encoding="utf-8") if file.stat().st_size <= DATA_FILE_BYTES else ""
        except (OSError, UnicodeDecodeError):
            return ""
    telling = [name for name in data if traces.search(text_of(name))]
    if not telling:
        return []
    sources = {name: text_of(name) for name in listed if name.endswith(".py") and is_test(name)}
    return sorted({test for name in telling for test in _readers(name, sources)})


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
    for path in files:
        for name in _read(root, path)[0]:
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
