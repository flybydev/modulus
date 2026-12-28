# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The limit on the cases of one test function (CASE_LIMIT in tests/conftest.py), on small pytest runs of its own."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent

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


def run(folder: Path, *args: str, first: int = 41, second: int = 1, listed: dict | None = None) -> tuple[int, str]:
    (folder / "conftest.py").write_text(CONFTEST.format(listed=listed or {}))
    (folder / "pytest.ini").write_text("[pytest]\n")
    (folder / "test_small.py").write_text(TESTS.format(first=first, second=second))
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args], cwd=folder,
                          env={**env, "PYTHONPATH": str(ROOT)}, capture_output=True, text=True, timeout=60)
    return done.returncode, done.stdout + done.stderr


@pytest.mark.slow
def test_a_test_over_the_limit_fails_however_the_tests_are_run(tmp_path):
    pytest.importorskip("xdist")
    wrong = {}
    for args in ([], ["-n", "2"], ["test_small.py"], ["-k", "other"], ["test_small.py::test_table[0-0]"]):
        code, output = run(tmp_path, *args, first=21, second=2)     # neither list is over the limit by itself
        if code == 0 or "test_small.py::test_table has 42 cases: the limit is 40. Make it one test" not in output:
            wrong[" ".join(args)] = output
    assert not wrong


@pytest.mark.slow
def test_the_exceptions_may_only_get_shorter(tmp_path):
    table = "test_small.py::test_table"
    wrong = {}
    for cases, listed, expected in (
        (40, {}, None),
        (41, {table: 41, "test_elsewhere.py::test_gone": 50}, None),     # the other file isn't in this run
        (42, {table: 41}, f"{table} has 42 cases: the limit is 40 and its entry in CASES_OVER_LIMIT says 41"),
        (40, {table: 41}, f"{table} has 40 cases now: remove its entry"),
        (1, {"test_small.py::test_gone": 41}, "test_small.py::test_gone is gone: remove its entry"),
    ):
        code, output = run(tmp_path, "test_small.py::test_other", first=cases, listed=listed)
        if (code == 0) != (expected is None) or (expected or "1 passed") not in output:
            wrong[f"{cases} cases, listed: {listed}"] = output
    assert not wrong
