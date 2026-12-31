# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The limit on the cases of one test function (CASE_LIMIT in tests/conftest.py), on small pytest runs of its own."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.support.paths import ROOT

# The project's own hook, with a list of exceptions for the small file
CONFTEST = """import tests.conftest
from tests.conftest import pytest_make_collect_report

tests.conftest.CASES_OVER_LIMIT = {listed}
"""
TESTS = """import pytest


@pytest.mark.parametrize("a", range({first}))
@pytest.mark.parametrize("b", range({second}))
def test_table(a, b):
    pass


def test_other():
    pass
"""
# Several runs of pytest in one process: most of the time of each is the start
RUNS = """import contextlib, io, json, sys
import pytest

results = []
for args in json.loads(sys.argv[1]):
    with contextlib.redirect_stdout(io.StringIO()) as output:
        code = pytest.main(["-q", "-p", "no:cacheprovider", *args])
    results.append([int(code), output.getvalue()])
print(json.dumps(results))
"""


def run(folder: Path, files: dict[str, tuple[int, int]], *runs: list[str],
        listed: dict | None = None) -> list[tuple[int, str]]:
    """The exit code and the output of each run, on `files` with a table of so many cases by so many."""
    (folder / "conftest.py").write_text(CONFTEST.format(listed=listed or {}))
    (folder / "pytest.ini").write_text("[pytest]\n")
    for name, (first, second) in files.items():
        (folder / name).write_text(TESTS.format(first=first, second=second))
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    done = subprocess.run([sys.executable, "-c", RUNS, json.dumps(runs)], cwd=folder,
                          env={**env, "PYTHONPATH": str(ROOT)}, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
    return json.loads(done.stdout.splitlines()[-1])


@pytest.mark.slow
def test_a_test_over_the_limit_fails_however_the_tests_are_run(tmp_path):
    pytest.importorskip("xdist")
    wrong = {}
    ways = [[], ["-n", "2"], ["test_small.py"], ["-k", "other"], ["test_small.py::test_table[0-0]"]]
    results = run(tmp_path, {"test_small.py": (21, 2)}, *ways)     # neither list is over the limit by itself
    for args, (code, output) in zip(ways, results, strict=True):
        if code == 0 or "test_small.py::test_table has 42 cases: the limit is 40. Make it one test" not in output:
            wrong[" ".join(args)] = output
    assert not wrong


@pytest.mark.slow
def test_the_exceptions_may_only_get_shorter(tmp_path):
    cases = {   # file: cases of its table, the test that's listed and with how many, what's said of it
        "test_at_limit.py": (40, None, None),
        "test_listed.py": (41, ("test_table", 41), None),
        "test_more.py": (42, ("test_table", 41),
                         "::test_table has 42 cases: the limit is 40 and its entry in CASES_OVER_LIMIT says 41"),
        "test_fewer.py": (40, ("test_table", 41), "::test_table has 40 cases now: remove its entry"),
        "test_renamed.py": (1, ("test_gone", 41), "::test_gone is gone: remove its entry"),
    }
    listed = {f"{file}::{entry[0]}": entry[1] for file, (_, entry, _) in cases.items() if entry}
    [(code, output)] = run(tmp_path, {file: (count, 1) for file, (count, _, _) in cases.items()},
                           ["--continue-on-collection-errors", *cases],
                           listed={**listed, "test_elsewhere.py::test_gone": 50})     # a file that isn't in this run
    wrong = [file for file, (_, _, expected) in cases.items()
             if (f"{file}{expected}" not in output if expected else f"{file}::" in output)]
    assert not wrong and "test_elsewhere" not in output and code != 0, (wrong, output)
    assert "83 passed" in output and "3 errors" in output, output
