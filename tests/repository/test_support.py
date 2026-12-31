# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What the suite itself runs on (tests/conftest.py and tests/support/): the limits on a test's time and cases, whole runs that
take turns, and patching a tool module that is in several parts. Each on a small project or module of its own.
"""
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from modulus.core.state import leases, machine_lock
from tests import conftest
from tests.support import suite_lock
from tests.support.paths import ROOT
from tests.support.python_process import python_env, run_python
from tests.support.tool_parts import Parts
from tests.support.waiting import wait_until

# The project's own conftest, so the test also fails if it stops applying the limit
WITH_TIME_LIMIT = "from tests.conftest import *\nfrom tests.conftest import pytest_configure, pytest_runtest_protocol\n"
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


def run_hanging(folder: Path, wait: str, *args: str) -> subprocess.CompletedProcess:
    (folder / "conftest.py").write_text(WITH_TIME_LIMIT)
    (folder / "pytest.ini").write_text("[pytest]\nmarkers = time_limit(seconds): as in pyproject.toml\n")
    (folder / "test_small.py").write_text(HANGS.format(wait=wait))
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    # Without the limit, the timeout here is what ends it, as an error
    return run_python("-m", "pytest", "-q", "-p", "no:cacheprovider", *args, cwd=folder, env=env, timeout=60)


@pytest.mark.slow
def test_a_hung_test_ends_the_run_with_its_name_and_stack(tmp_path):
    result = run_hanging(tmp_path, "threading.Event().wait")
    assert result.returncode == 1
    assert "test_small.py::test_hangs[forever] was still running after 1 seconds" in result.stderr
    assert "in test_hangs" in result.stderr and "threading.py" in result.stderr


@pytest.mark.slow
def test_a_hung_test_fails_alone_when_tests_run_in_parallel(tmp_path):
    pytest.importorskip("xdist")
    result = run_hanging(tmp_path, "threading.Event().wait", "-n", "1")
    assert result.returncode == 1
    assert "test_small.py::test_hangs[forever] was still running after 1 seconds" in result.stderr
    assert "in test_hangs" in result.stderr
    assert "crashed while running 'test_small.py::test_hangs[forever]'" in result.stdout
    assert "1 failed, 1 passed" in result.stdout


@pytest.mark.slow
def test_a_hung_test_that_never_releases_the_gil_is_ended_too(tmp_path):
    # PyDLL calls keep the GIL, so no Python thread, the limit's own included, runs during this sleep
    result = run_hanging(tmp_path, "lambda: ctypes.PyDLL(None).sleep(50)")
    assert result.returncode == 1
    assert "in test_hangs" in result.stderr


# The project's own hook, with a list of exceptions for the small file
WITH_CASE_LIMIT = """import tests.conftest
from tests.conftest import pytest_make_collect_report

tests.conftest.CASES_OVER_LIMIT = {listed}
"""
CASES = """import pytest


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


def run_with_cases(folder: Path, files: dict[str, tuple[int, int]], *runs: list[str],
                   listed: dict | None = None) -> list[tuple[int, str]]:
    """The exit code and the output of each run, on `files` with a table of so many cases by so many."""
    (folder / "conftest.py").write_text(WITH_CASE_LIMIT.format(listed=listed or {}))
    (folder / "pytest.ini").write_text("[pytest]\n")
    for name, (first, second) in files.items():
        (folder / name).write_text(CASES.format(first=first, second=second))
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    done = run_python("-c", RUNS, json.dumps(runs), cwd=folder, env=env, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
    return json.loads(done.stdout.splitlines()[-1])


@pytest.mark.slow
def test_a_test_over_the_limit_fails_however_the_tests_are_run(tmp_path):
    pytest.importorskip("xdist")
    wrong = {}
    ways = [[], ["-n", "2"], ["test_small.py"], ["-k", "other"], ["test_small.py::test_table[0-0]"]]
    results = run_with_cases(tmp_path, {"test_small.py": (21, 2)}, *ways)     # neither list is over the limit by itself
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
    [(code, output)] = run_with_cases(tmp_path, {file: (count, 1) for file, (count, _, _) in cases.items()},
                                      ["--continue-on-collection-errors", *cases],
                                      listed={**listed, "test_elsewhere.py::test_gone": 50})     # a file that isn't in this run
    wrong = [file for file, (_, _, expected) in cases.items()
             if (f"{file}{expected}" not in output if expected else f"{file}::" in output)]
    assert not wrong and "test_elsewhere" not in output and code != 0, (wrong, output)
    assert "83 passed" in output and "3 errors" in output, output


# Whole runs started from a shell take turns with the code agent's. The test process is above the runs it starts, as the code
# agent is, so the other holder they wait for is a process beside them.
NAME = machine_lock.FULL_TEST_RUN
WHOLE = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]

# Each test says who has the lock as it runs, and waits until it may finish
WAITING_TESTS = """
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


def holder() -> str | None:
    return leases.holder(machine_lock.machine_store(), NAME)


class Project:
    def __init__(self, folder: Path):
        self.folder, self.started = folder, []
        (folder / "tests").mkdir()
        (folder / "tests" / "test_one.py").write_text(WAITING_TESTS)
        (folder / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
        # What scripts/check.sh runs: the linters pass, and pytest is this one
        python = folder / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text(f'#!/bin/sh\ncase "$*" in *ruff*|*pyright*) exit 0;; esac\nexec "{sys.executable}" "$@"\n')
        python.chmod(0o755)
        self.env = python_env({**os.environ, "PYTEST_ADDOPTS": f"{conftest.INNER_ADDOPTS} -p tests.support.suite_lock"})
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
    wait_until(lambda: "held" in said.read_text(), timeout=120)
    return process


def test_this_suite_has_the_hooks():
    assert conftest.pytest_sessionstart is suite_lock.pytest_sessionstart
    assert conftest.pytest_sessionfinish is suite_lock.pytest_sessionfinish


@pytest.mark.parametrize("command", [WHOLE, ["bash", str(ROOT / "scripts" / "check.sh")]], ids=["pytest", "check.sh"])
def test_a_whole_run_from_a_shell_waits_its_turn_and_says_so(project, another_holder, command):
    run, said = project.start(*command)
    wait_until(lambda: suite_lock.WAITING in said.read_text(), timeout=120)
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
    wait_until(project.ran, timeout=120)
    waiting, said = project.start(*WHOLE)
    wait_until(lambda: suite_lock.WAITING in said.read_text(), timeout=120)
    killed.kill()
    killed.wait()
    # Its lease isn't left to run out: that would take a minute
    wait_until(lambda: str(waiting.pid) in (holder() or ""), timeout=machine_lock.TTL / 2)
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


@pytest.fixture
def parts(monkeypatch):
    """`first` defines run, `second` imported it and has limit of its own; what `check` is differs between them."""
    first, second = ModuleType("first"), ModuleType("second")
    exec("def run(): return 'real'\ncheck = 'first'", vars(first))
    exec("def use(): return run()\nlimit = 1\ncheck = 'second'", vars(second))
    vars(second)["run"] = vars(first)["run"]
    for module in (first, second):
        monkeypatch.setitem(sys.modules, f"code_tools.{module.__name__}", module)
    return Parts("first", "second"), first, second


def test_a_patch_reaches_every_part_and_is_undone_in_each(parts):
    both, first, second = parts
    before = dict(vars(first)), dict(vars(second))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(both, "run", lambda: "fake")
        patch.setattr(both, "limit", 5)
        assert both.use() == first.run() == "fake"      # `use` finds the name in its own module
        assert both.limit == second.limit == 5 and not hasattr(first, "limit")
    assert (vars(first), vars(second)) == before


def test_a_name_no_part_has_is_an_error(parts):
    both, _, _ = parts
    with pytest.raises(AttributeError, match="none of first, second has 'moved'"):
        both.moved
    with pytest.MonkeyPatch.context() as patch, pytest.raises(AttributeError, match="none of first, second"):
        patch.setattr(both, "moved", 1, raising=False)


def test_a_name_that_isnt_the_same_in_each_part_cant_be_patched(parts):
    both, first, second = parts
    with pytest.MonkeyPatch.context() as patch, pytest.raises(AttributeError, match="isn't the same thing"):
        patch.setattr(both, "check", "fake")
    assert (first.check, second.check) == ("first", "second")
