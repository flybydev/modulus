# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Which tests to run on a change: the ones related to it, and which of them come first."""

from pathlib import Path

from code_tools.checks import impact
from code_tools.checks.static_checks import parse_configured_checks
from code_tools.git.change_since import is_doc_file, is_test_file
from code_tools.state import baselines, git_names, project_var_raw, workspace


def _named_tests(changed: list[str]) -> list[str]:
    """
    Test files named for the changed files: changed test files themselves, and test_<module>.py in tests/ or any folder
    under it (or next to the module) for each changed module. Python only.
    """
    root = workspace()
    in_tests: dict[str, list[Path]] = {}
    for file in sorted((root / "tests").rglob("test_*.py")):
        in_tests.setdefault(file.name, []).append(file.relative_to(root))
    found: list[str] = []
    for name in changed:
        path = Path(name)
        if path.suffix != ".py":
            continue
        if path.name.startswith("test_") or path.name.endswith("_test.py"):
            candidates = [path]
        else:
            def named(test: str, module: Path = path) -> list[Path]:
                return sorted(in_tests.get(test, []), key=lambda file: _folders_apart(file, module))

            # Split packages are mirrored by test_<package>_<module>.py or test_<package>.py (flow/engine.py)
            candidates = [*named(f"test_{path.stem}.py"), path.parent / f"test_{path.stem}.py",
                          path.parent / "tests" / f"test_{path.stem}.py",
                          *named(f"test_{path.parent.name}_{path.stem}.py"), *named(f"test_{path.parent.name}.py")]
        found += [c.as_posix() for c in candidates if (root / c).is_file() and c.as_posix() not in found]
    return found


def _folders_apart(test: Path, module: Path) -> tuple[int, int]:
    """
    How far a test file under tests/ is from mirroring a module's place, for sorting: the more folders they share the
    nearer (tests/core/flow/ for app/core/flow/), then the fewer others the test is in.
    """
    folders = set(test.parent.parts[1:])
    shared = folders & set(module.parent.parts)
    return -len(shared), len(folders - shared)


def related_selection(changed: list[str]) -> tuple[list[str], str | None]:
    """
    The tests a change can affect: the ones named for its files, then the ones that read a data file made from what it
    changed, then the ones that import its modules, directly or through others (both code_tools/checks/impact.py), at most
    impact.RELATED_MAX files. Also why passing them isn't enough to settle the change (None when it is): a changed
    module or conftest.py no test reaches by import, code other than Python, or too many tests for a quick run.
    """
    return selected_tests(changed)[:2]


def selected_tests(changed: list[str]) -> tuple[list[str], str | None, dict[str, list[str]]]:
    """What related_selection says, and the tests that read a data file, by test file (see impact.recorded_tests)."""
    found = _named_tests(changed)
    # Folders git lists as untracked (a __pycache__/) and compiled files aren't part of the change
    changed = [name for name in changed if not name.endswith("/") and "__pycache__" not in Path(name).parts
               and Path(name).suffix not in (".pyc", ".pyo")]
    code = [name for name in changed if not is_doc_file(name) and not is_test_file(name)]
    since = baselines.get(workspace(), {}).get("snapshot") or "HEAD"
    # Prompts may be Markdown or text, which is documentation elsewhere
    recorded = impact.recorded_tests(workspace(), since, [name for name in changed if not is_test_file(name)])
    found += [f for f in recorded if f not in found]
    graph = impact.affected_tests(workspace(), code)
    gap = None
    if graph is None:
        gap = "the repository's import graph couldn't be read"
    else:
        found += [f for f in graph[0] if f not in found]
        if graph[1]:
            gap = f"no test imports {', '.join(graph[1][:3])}"
    others = [name for name in code if Path(name).suffix != ".py"]
    conftest = [name for name in changed if Path(name).name == "conftest.py"]
    if conftest:
        gap = f"{conftest[0]} changes how the tests beside it run"
    elif others and gap is None:
        gap = f"the import graph doesn't cover {', '.join(others[:3])}"
    if len(found) > impact.RELATED_MAX:
        found = changed_first(found, changed)[:impact.RELATED_MAX]
        gap = f"the change reaches more than {impact.RELATED_MAX} test files"
    return found, gap, recorded


def changed_first(files: list[str], changed: list[str]) -> list[str]:
    """Test files with the ones the change itself touches first, else in the order they were."""
    return sorted(files, key=lambda name: name not in changed)


def first_look(files: list[str], changed: list[str], counts: dict[str, int],
                recorded: dict[str, list[str]] | None = None) -> list[str]:
    """
    The related tests worth running when the whole suite runs at the merge anyway: the ones that read a data file made
    from what changed (`recorded`, see impact.recorded_tests), up to RECORDED_TESTS test functions, then the change's own
    test files, then the nearest others up to FIRST_LOOK_SHARE of the suite's test functions (FIRST_LOOK_TESTS in a small
    suite), those first ones included. `counts` is each test file's number of them. A file with a few tests among the first
    is the last of the others: with room left it runs whole.
    """
    room = max(FIRST_LOOK_TESTS, sum(counts.values()) * FIRST_LOOK_SHARE)
    first: dict[str, list[str]] = {}
    left = RECORDED_TESTS
    for name, tests in (recorded or {}).items():
        size = min(len(tests), left) if tests else max(counts.get(name, 0), 1)
        if 0 < size <= left:
            first[name] = tests[:size] or [name]
            left -= size
    room -= RECORDED_TESTS - left
    own = {*changed, *_named_tests(changed)}     # these run whole
    split = [name for name in files if name in first and name not in own]
    picked: list[str] = []
    for name in [*changed_first([name for name in files if name not in split], changed),
                 *(name for name in split if first[name] != [name])]:
        room -= counts.get(name, 0)
        if picked and room < 0 and name not in changed:
            break
        picked.append(name)
    ahead = [test for name, tests in first.items() if name not in picked for test in tests]
    return [*ahead, *(name for name in picked if name in split), *(name for name in picked if name not in split)]


def rule_tests() -> tuple[list[str], str]:
    """
    The test files RULE_TESTS in [vars] names, which run whatever changed, and a note of the ones that aren't there. When
    none is, there's no note: the setting is for every repository the agent works on, and is about another one.
    """
    named = dict.fromkeys(Path(name).as_posix() for name in parse_configured_checks(project_var_raw("RULE_TESTS")) or [])
    there = [name for name in named if (workspace() / name).is_file()]
    missing = [name for name in named if name not in there]
    return there, f"; named in RULE_TESTS but not there: {', '.join(missing)}" if there and missing else ""


def with_rule_tests(tests: list[str], rules: list[str]) -> list[str]:
    """Some tests, then the files of `rules` that aren't among them: each of those runs whole, and once."""
    others = [name for name in tests if name in rules or name.split("::")[0] not in rules]
    return [*others, *(name for name in rules if name not in others)]


def files_of_tests(tests: list[str]) -> list[str]:
    """The test files of some tests, each a file or one test in it (tests/test_a.py::test_x)."""
    return list(dict.fromkeys(name.split("::")[0] for name in tests))


def tests_changed_since(tree: str, now: str) -> list[str] | None:
    """The test files added or changed between two git trees (see files_tree), or None when git can't tell."""
    names = git_names("diff", "--name-only", "--no-renames", "--diff-filter=d", "-z", tree, now)
    return None if names is None else [
        name for name in names if Path(name).suffix == ".py"
        and (Path(name).stem.startswith("test_") or Path(name).stem.endswith("_test"))]


def related_tests(changed: list[str]) -> list[str]:
    """Test files a change can affect, nearest first (see related_selection)."""
    return related_selection(changed)[0]


# How many test functions that read a data file made from what changed a first look puts before all others
RECORDED_TESTS = 20
# Related tests that can't settle the change are only a first look, before a run that repeats them: at most this share
# of the suite's test functions, or this many where that's more (see first_look)
FIRST_LOOK_SHARE = 0.1
FIRST_LOOK_TESTS = 100
