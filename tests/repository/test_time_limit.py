# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The time limit on each test (tests/support/time_limit.py), on a small pytest run of its own that hangs."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.support.paths import ROOT

# The project's own conftest, so the test also fails if it stops applying the limit
CONFTEST = "from tests.conftest import *\nfrom tests.conftest import pytest_configure, pytest_runtest_protocol\n"
HANGS = """import ctypes
import threading

import pytest


@pytest.mark.time_limit(1)
@pytest.mark.parametrize("wait", [{wait}], ids=["forever"])
def test_hangs(wait):
    wait()


def test_after_it():
    pass
"""


def run(folder: Path, wait: str, *args: str) -> subprocess.CompletedProcess:
    (folder / "conftest.py").write_text(CONFTEST)
    (folder / "pytest.ini").write_text("[pytest]\nmarkers = time_limit(seconds): as in pyproject.toml\n")
    (folder / "test_small.py").write_text(HANGS.format(wait=wait))
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    # Without the limit, the timeout here is what ends it, as an error
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args], cwd=folder,
                          env={**env, "PYTHONPATH": str(ROOT)}, capture_output=True, text=True, timeout=60)


@pytest.mark.slow
def test_a_hung_test_ends_the_run_with_its_name_and_stack(tmp_path):
    result = run(tmp_path, "threading.Event().wait")
    assert result.returncode == 1
    assert "test_small.py::test_hangs[forever] was still running after 1 seconds" in result.stderr
    assert "in test_hangs" in result.stderr and "threading.py" in result.stderr


@pytest.mark.slow
def test_a_hung_test_fails_alone_when_tests_run_in_parallel(tmp_path):
    pytest.importorskip("xdist")
    result = run(tmp_path, "threading.Event().wait", "-n", "1")
    assert result.returncode == 1
    assert "test_small.py::test_hangs[forever] was still running after 1 seconds" in result.stderr
    assert "in test_hangs" in result.stderr
    assert "crashed while running 'test_small.py::test_hangs[forever]'" in result.stdout
    assert "1 failed, 1 passed" in result.stdout


@pytest.mark.slow
def test_a_hung_test_that_never_releases_the_gil_is_ended_too(tmp_path):
    # PyDLL calls keep the GIL, so no Python thread, the limit's own included, runs during this sleep
    result = run(tmp_path, "lambda: ctypes.PyDLL(None).sleep(50)")
    assert result.returncode == 1
    assert "in test_hangs" in result.stderr
