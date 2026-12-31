# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Lists the tests that run no line of modulus/ which another of the given test files' tests doesn't run too.

    .venv/bin/python .claude/skills/modulus-trim/overlap.py tests/code_agent/git/test_merge_gate.py [more test files]

A test it lists may still check something no other does (another input, order or result), so the list says where to look, not
what to delete. Needs `coverage`: `uv pip install coverage`.
"""

import argparse
import ast
import os
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def sizes(files: list[str]) -> dict[str, int]:
    """How many lines each test function has, by the name coverage gives it (tests.test_area.test_name)."""
    found = {}
    for file in files:
        module = ".".join(Path(file).resolve().relative_to(ROOT).with_suffix("").parts)
        for node in ast.walk(ast.parse(Path(file).read_text(encoding="utf-8"))):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                found[f"{module}.{node.name}"] = (node.end_lineno or node.lineno) - node.lineno + 1
    return found


def lines_by_test(files: list[str], folder: Path) -> dict[str, set[tuple[str, int]]]:
    """Runs the tests, and says which lines of modulus/ each ran."""
    from coverage import CoverageData

    settings = folder / "coveragerc"
    settings.write_text(f"[run]\nparallel = True\npatch = subprocess\ncore = ctrace\ndynamic_context = test_function\n"
                        f"source = {ROOT / 'modulus'}\ndata_file = {folder / 'data'}\n", encoding="utf-8")
    done = subprocess.run([sys.executable, "-m", "coverage", "run", f"--rcfile={settings}", "-m", "pytest", "-q", "-n", "auto",
                           "-p", "no:cacheprovider", *files], cwd=ROOT, env={**os.environ, "COVERAGE_RCFILE": str(settings)})
    if done.returncode:
        sys.exit("The tests have to pass before their overlap means anything.")
    ran: dict[str, set[tuple[str, int]]] = defaultdict(set)
    for part in folder.glob("data.*"):
        data = CoverageData(basename=str(part))
        data.read()
        for file in data.measured_files():
            for line, tests in data.contexts_by_lineno(file).items():
                for test in filter(None, tests):
                    ran[test].add((file, line))
    return ran


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").strip().splitlines()[0])
    parser.add_argument("files", nargs="+", help="Test files of one area")
    files = parser.parse_args().files
    try:
        import coverage  # noqa: F401
    except ImportError:
        sys.exit("This needs coverage: uv pip install coverage")
    length = sizes(files)
    with tempfile.TemporaryDirectory() as folder:
        ran = {test: lines for test, lines in lines_by_test(files, Path(folder)).items() if test in length}
    times: dict[tuple[str, int], int] = defaultdict(int)
    for lines in ran.values():
        for line in lines:
            times[line] += 1
    same = [test for test, lines in ran.items() if all(times[line] > 1 for line in lines)]
    print(f"\n{len(same)} of {len(ran)} tests run no line of modulus/ that another doesn't ({sum(length[t] for t in same)} of "
          f"{sum(length.values())} test lines). Longest first, each with the test that runs the most of its lines:\n")
    for test in sorted(same, key=lambda name: -length[name]):
        near = max((other for other in ran if other != test), key=lambda other: len(ran[test] & ran[other]))
        share = len(ran[test] & ran[near]) / len(ran[test])
        print(f"{length[test]:4} lines  {test.removeprefix('tests.')}\n            {share:.0%} in {near.removeprefix('tests.')}")
    unseen = sorted(length.keys() - ran.keys())
    if unseen:
        print("\nNot measured (they run nothing of modulus/ themselves, or were skipped):", ", ".join(unseen))


if __name__ == "__main__":
    main()
