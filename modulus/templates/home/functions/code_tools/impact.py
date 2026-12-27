# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Which tests a change can affect, from the repository's import graph (Python only).

A test file is affected when it imports a changed module, directly or through other modules: changing
`app/models.py` selects `tests/test_models.py` by name, and also `tests/test_api.py` because it imports
`app/api.py`, which imports `app/models.py`. The quick check runs those first, and a small change is settled by
them when they pass (TEST_SCOPE "auto").

The graph can't see everything, so it says what it couldn't cover: a changed module no test reaches (loaded by
path, or untested), a conftest.py (it changes how every test beside it runs), or more test files than a quick
run should hold. Any of those sends the change to the whole suite, at the merge when one follows. Imports are read
with `ast` (nothing runs), and parsed files are remembered by modification time, so a check costs a directory listing
after the first.
"""

import ast
import subprocess
from collections import deque
from pathlib import Path

# A selection bigger than this isn't a quick run: the whole suite decides instead
RELATED_MAX = 40
# Don't parse more files than this (a vendored tree or a monorepo): the graph is skipped and names decide
MAX_FILES = 5000

# path -> (mtime, imported module names)
_parsed: dict[Path, tuple[float, list[str]]] = {}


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


def _imports(root: Path, path: str) -> list[str]:
    """The modules a file imports: `import a.b` gives a.b, `from a.b import c` gives a.b and a.b.c."""
    full = root / path
    try:
        mtime = full.stat().st_mtime
    except OSError:
        return []
    cached = _parsed.get(full)
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        tree = ast.parse(full.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
        tree = None
    names: list[str] = []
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
    _parsed[full] = (mtime, names)
    return names


def _python_files(root: Path) -> list[str] | None:
    """The repository's Python files, tracked and new (git's ignore rules apply), or None if there are too many."""
    try:
        out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "--", "*.py"], cwd=root,
                             capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    files = [line for line in out.splitlines() if line]
    return files if len(files) <= MAX_FILES else None


def affected_tests(root: Path, changed: list[str]) -> tuple[list[str], list[str]] | None:
    """
    Test files that import the changed modules, nearest first (direct importers, then through one module, ...),
    and the changed code files no test reaches. None when the graph can't be built.
    """
    files = _python_files(root)
    if files is None:
        return None
    modules = {path: module_name(path) for path in files}
    # Who imports what: module -> files importing it (one edge per imported name and each package above it)
    # Importing a.b.c runs a/__init__ and a/b/__init__ too, so it reaches the packages above it
    importers: dict[str, set[str]] = {}
    for path in files:
        for name in _imports(root, path):
            parts = name.split(".")
            for i in range(1, len(parts) + 1):
                importers.setdefault(".".join(parts[:i]), set()).add(path)
    found: list[str] = []
    uncovered: list[str] = []
    for start in changed:
        start_module = module_name(start)
        if not start_module or is_test(start):
            continue
        reached = False
        seen = {start}
        queue = deque([start_module])
        while queue:
            module = queue.popleft()
            for path in sorted(importers.get(module, ())):
                if path in seen:
                    continue
                seen.add(path)
                if is_test(path):
                    reached = True
                    if path not in found:
                        found.append(path)
                elif modules.get(path):
                    queue.append(modules[path])  # type: ignore[arg-type]
        if not reached:
            uncovered.append(start)
    return found, uncovered
