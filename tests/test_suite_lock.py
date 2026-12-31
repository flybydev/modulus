# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Whole runs of the suite started from a shell take turns with the code agent's (tests/suite_lock.py), on a small project
of its own whose pytest has the same hooks. The test process is above the runs it starts, as the code agent is, so
the other holder they wait for is a process beside them.
"""
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from modulus.core.state import leases, machine_lock
from tests import conftest, suite_lock

ROOT = Path(__file__).resolve().parent.parent
NAME = machine_lock.FULL_TEST_RUN
WHOLE = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]

# Each test says who has the lock as it runs, and waits until it may finish
TESTS = """
import os, time
from pathlib import Path
import pytest
from modulus.core.state import leases, machine_lock

HERE = Path(__file__).parent.parent

@pytest.mark.parametrize("n", range(4))
def test_one(n):
    owner = leases.holder(machine_lock.machine_store(), machine_lock.FULL_TEST_RUN) or ""
    (HERE / f"ran-{os.getpid()}-{n}").write_text(owner)
    while (HERE / "hold").exists():
        time.sleep(0.05)
"""
HOLDER = """
import sys
from modulus.core.state import machine_lock
with machine_lock.hold(machine_lock.FULL_TEST_RUN):
    print("held", flush=True)
    sys.stdin.read()
"""


def until(condition, seconds=120):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "it never happened"
        time.sleep(0.05)


def holder() -> str | None:
    return leases.holder(machine_lock.machine_store(), NAME)


class Project:
    def __init__(self, folder: Path):
        self.folder, self.started = folder, []
        (folder / "tests").mkdir()
        (folder / "tests" / "test_one.py").write_text(TESTS)
        (folder / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
        # What scripts/check.sh runs: the linters pass, and pytest is this one
        python = folder / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text(f'#!/bin/sh\ncase "$*" in *ruff*|*pyright*) exit 0;; esac\nexec "{sys.executable}" "$@"\n')
        python.chmod(0o755)
        self.env = {**os.environ, "PYTEST_ADDOPTS": f"{conftest.INNER_ADDOPTS} -p suite_lock",
                    "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "tests")])}
        for name in [name for name in self.env if name.startswith("PYTEST_XDIST")]:
            del self.env[name]

    def start(self, *command: str) -> tuple[subprocess.Popen, Path]:
        """Start a command here: the process, and the file its output goes to."""
        said = self.folder / f"said-{len(self.started)}"
        with said.open("w") as out:
            process = subprocess.Popen(command, cwd=self.folder, env=self.env, stdin=subprocess.PIPE, stdout=out,
                                       stderr=subprocess.STDOUT, start_new_session=True)
        self.started.append(process)
        return process, said

    def ran(self) -> list[str]:
        """Who held the lock during each test that ran."""
        return [path.read_text() for path in self.folder.glob("ran-*")]


@pytest.fixture
def project(tmp_path):
    project = Project(tmp_path)
    yield project
    for process in project.started:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        process.communicate()


@pytest.fixture
def another_holder(project):
    """Another session on this machine, in the middle of its full test run."""
    process, said = project.start(sys.executable, "-c", HOLDER)
    until(lambda: "held" in said.read_text())
    return process


def test_this_suite_has_the_hooks():
    assert conftest.pytest_sessionstart is suite_lock.pytest_sessionstart
    assert conftest.pytest_sessionfinish is suite_lock.pytest_sessionfinish


@pytest.mark.parametrize("command", [WHOLE, ["bash", str(ROOT / "scripts" / "check.sh")]], ids=["pytest", "check.sh"])
def test_a_whole_run_from_a_shell_waits_its_turn_and_says_so(project, another_holder, command):
    run, said = project.start(*command)
    until(lambda: suite_lock.WAITING in said.read_text())
    assert project.ran() == [] and run.poll() is None
    another_holder.stdin.close()
    assert run.wait(120) == 0, said.read_text()
    assert len(project.ran()) == 4 and said.read_text().count(suite_lock.WAITING) == 1
    assert holder() is None


def test_a_run_whose_caller_has_the_turn_does_not_wait_for_it(project):
    with machine_lock.hold(NAME):
        mine = holder()
        run, said = project.start("bash", "-c", f"{' '.join(WHOLE)}; exit $?")     # as the code agent starts it
        assert run.wait(120) == 0, said.read_text()
        assert project.ran() == [mine] * 4 and holder() == mine     # nor does it give up its caller's turn
    assert suite_lock.WAITING not in said.read_text()


@pytest.mark.parametrize("picked", [["tests/test_one.py"], ["tests/test_one.py::test_one"], ["-k", "one"]],
                         ids=["file", "test", "keyword"])
def test_a_run_of_some_tests_does_not_wait(project, another_holder, picked):
    run, said = project.start(*WHOLE, *picked)
    assert run.wait(120) == 0, said.read_text()
    assert len(project.ran()) == 4 and suite_lock.WAITING not in said.read_text()
    assert another_holder.poll() is None


def test_the_workers_of_a_parallel_run_share_its_turn(project):
    pytest.importorskip("xdist")
    run, said = project.start(*WHOLE, "-n", "2")
    assert run.wait(120) == 0, said.read_text()
    assert {owner.split(":")[1] for owner in project.ran()} == {str(run.pid)}
    assert suite_lock.WAITING not in said.read_text() and holder() is None


def test_a_killed_run_gives_up_its_turn(project):
    (project.folder / "hold").touch()
    killed, _ = project.start(*WHOLE)
    until(project.ran)
    waiting, said = project.start(*WHOLE)
    until(lambda: suite_lock.WAITING in said.read_text())
    killed.kill()
    killed.wait()
    # Its lease isn't left to run out: that would take a minute
    until(lambda: str(waiting.pid) in (holder() or ""), machine_lock.TTL / 2)
    (project.folder / "hold").unlink()
    assert waiting.wait(120) == 0, said.read_text()


def test_a_lock_that_cannot_be_taken_does_not_stop_the_tests(project):
    (project.folder / "not-a-folder").write_text("")
    project.env["MODULUS_HOME"] = str(project.folder / "not-a-folder")
    run, said = project.start(*WHOLE)
    assert run.wait(120) == 0, said.read_text()
    assert "not taking turns with other full test runs" in said.read_text()


@pytest.mark.parametrize("args, options, whole", [
    (["tests"], {}, True), (["."], {}, True), (["tests"], {"markexpr": "not slow"}, True),
    (["tests"], {"markexpr": "slow"}, False), (["tests"], {"lf": True}, False),
    (["tests"], {"collectonly": True}, False), (["tests/test_one.py", "tests/test_two.py"], {}, False),
])
def test_which_runs_are_whole(tmp_path, args, options, whole):
    config = SimpleNamespace(args=args, rootpath=tmp_path, invocation_params=SimpleNamespace(dir=tmp_path),
                             option=SimpleNamespace(**{"markexpr": "", **options}))
    assert suite_lock.runs_everything(config) is whole
