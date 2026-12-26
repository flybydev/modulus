# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
One full test suite at a time across this machine's sessions (modulus/core/machine_lock.py, and who takes it in the
code agent's run_tests, run_command, check and merge). Sessions are threads here: each takes the lock as its own owner.
"""
import os
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from modulus.core import leases, machine_lock, settings
from modulus.core.models import FlowConfig
from modulus.core.resources.agent import Stopped
from modulus.core.resources.flow import Flow, FlowError
from tests.test_code import code
from tests.test_nodes import node, project

NAME = "full-test-run"
WAITING = "waiting for another session's full test run"
PASSED = {"ok": True, "code": 0, "failing": [], "summary": "1 passed", "test_count": 1, "output": "1 passed"}


@pytest.fixture(autouse=True)
def quick_polls(monkeypatch):
    monkeypatch.setattr(machine_lock, "POLL", 0.02)


@pytest.fixture
def said(repo, monkeypatch):
    """What a flow step's log shows."""
    from code_tools import git_flow
    lines: list[str] = []
    monkeypatch.setitem(git_flow._step_log, "now", lines.append)
    git_flow._step_stopped.clear()
    return lines


def until(condition, seconds=30):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "it never happened"
        time.sleep(0.01)


def in_thread(work):
    """Run `work` as another session would, beside the test: (thread, what it returned or raised)."""
    box: list = []

    def run():
        try:
            box.append(work())
        except BaseException as e:
            box.append(e)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, box


def holder():
    return leases.holder(machine_lock.machine_store(), NAME)


def release_after(lock, seconds):
    threading.Timer(seconds, lock.release).start()


# ----------------------------
# Who waits
# ----------------------------

def test_two_sessions_never_run_the_whole_suite_at_once(repo, said, monkeypatch):
    from code_tools import git_flow

    running, most, go = [], [], threading.Event()

    def run(folder, command, label=None):
        running.append(command)
        most.append(len(running))
        assert go.wait(30)
        running.pop()
        return {"command": command, **PASSED}
    monkeypatch.setattr(git_flow, "_run_tests_in", run)
    first, first_result = in_thread(code("run_tests"))
    until(lambda: running)
    second, second_result = in_thread(code("run_tests"))
    until(lambda: WAITING in said)
    assert most == [1] and second.is_alive()
    go.set()
    first.join(30)
    second.join(30)
    assert "1 passed" in first_result[0] and "1 passed" in second_result[0]
    assert most == [1, 1] and said.count(WAITING) == 1
    assert holder() is None


def _check(repo, said):
    settings.set_var("TEST_SCOPE", "full")
    ctx = SimpleNamespace(outputs={"route": '{"route": "task"}', "lead": "done"}, step="check",
                          stopped=lambda: False, log=said.append)
    code("baseline")("fix add", ctx)
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a + b\n")
    return code("check")("", ctx)


def _verify_merged(repo, said):
    from code_tools import git_flow
    return git_flow._verify_merged(str(repo), [])


@pytest.mark.parametrize("full_run", [_check, _verify_merged])
def test_the_flows_own_full_runs_wait_their_turn(repo, said, monkeypatch, full_run):
    from code_tools import git_flow

    runs = []
    monkeypatch.setattr(git_flow, "_run_tests_in",
                        lambda folder, command, label=None: runs.append(command) or {"command": command, **PASSED})
    other = machine_lock.hold(NAME)
    thread, result = in_thread(lambda: full_run(repo, said))
    until(lambda: WAITING in said)
    assert runs == [] and thread.is_alive()
    other.release()
    thread.join(30)
    assert len(runs) == 1 and not isinstance(result[0], BaseException), result


def test_tests_that_passed_before_the_wait_run_again_when_the_files_changed_during_it(repo, said, monkeypatch):
    from code_tools import git_flow

    runs = []
    monkeypatch.setattr(git_flow, "_run_tests_in",
                        lambda folder, command, label=None: runs.append(command) or {"command": command, **PASSED})
    for change in (False, True):
        git_flow._results.clear()
        said.clear()
        other = machine_lock.hold(NAME)
        thread, _ = in_thread(lambda: git_flow._test_run(skip_files=["tests/test_calc.py"]))
        until(lambda: WAITING in said)
        if change:
            (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a * b\n")
        other.release()
        thread.join(30)
    assert ["--ignore=tests/test_calc.py" in command for command in runs] == [True, False]


def test_runs_of_some_tests_do_not_wait(repo, said):
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a + b\n")
    with machine_lock.hold(NAME):
        for run in (lambda: code("run_tests")(paths=["tests/test_calc.py"]), lambda: code("run_tests")(keyword="add"),
                    lambda: code("run_command")(f"{sys.executable} -m pytest -q tests/test_calc.py")):
            thread, result = in_thread(run)
            thread.join(60)
            assert not thread.is_alive(), "it waited for the full run"
            assert "1 passed" in str(result[0]), result
        assert WAITING not in said


def _merge_commit(repo):
    """The repository's tip has a parent, as the merged tree the re-check looks at does."""
    (repo / "NOTES.md").write_text("notes\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "notes"], cwd=repo, check=True)


def test_the_merges_reruns_of_failing_tests_do_not_wait(repo, said, monkeypatch):
    from code_tools import git_flow

    _merge_commit(repo)
    name, runs, others = "tests/test_calc.py::test_add", [], []

    def run(folder, command, label=None):
        runs.append((folder == repo, name in command))
        if len(runs) == 2:      # passes on the origin branch, fails on the merged tree
            return {"command": command, **PASSED}
        return {"command": command, "ok": False, "code": 1, "failing": [name], "summary": "1 failed", "output": ""}
    monkeypatch.setattr(git_flow, "_run_tests_in", run)
    real = git_flow._full_suite

    @contextmanager
    def then_another_session_takes_it():
        with real():
            yield
        others.append(machine_lock.hold(NAME))
    monkeypatch.setattr(git_flow, "_full_suite", lambda: real() if others else then_another_session_takes_it())
    thread, result = in_thread(lambda: _verify_merged(repo, said))
    thread.join(30)
    waited = thread.is_alive()
    for other in others:
        other.release()
    assert others and not waited and WAITING not in said, "a rerun of one test waited for the full run"
    assert runs == [(True, False), (False, True), (True, True)] and name in result[0]


def test_a_failing_test_the_origin_branch_does_not_have_does_not_hide_its_old_failures(repo, said):
    # pytest runs nothing when one of the names it's given doesn't exist
    from code_tools import git_flow

    (repo / "tests/test_calc.py").write_text(
        (repo / "tests/test_calc.py").read_text() + "\n\ndef test_new():\n    assert False\n")
    _merge_commit(repo)
    problem = git_flow._verify_merged(str(repo), [])
    assert problem and "origin branch: tests/test_calc.py::test_new\n" in problem


def test_a_run_that_stopped_at_its_first_failure_does_not_pass_the_merge_when_that_one_was_flaky(repo, said, tmp_path,
                                                                                               monkeypatch):
    # With -x pytest exits 1 as well, with the test the merge breaks never run
    from code_tools import git_flow

    settings.set_var("TEST_PARALLEL", "off")
    monkeypatch.setenv("CODE_TEST_COMMAND", f"{sys.executable} -m pytest -q -p no:cacheprovider -x")
    (repo / "tests/test_a_flaky.py").write_text(
        f"from pathlib import Path\n\n\ndef test_sometimes():\n    ran = Path({str(tmp_path / 'ran-once')!r})\n"
        "    again = ran.exists()\n    ran.touch()\n    assert again\n")
    (repo / "tests/test_b_guard.py").write_text(
        "from pathlib import Path\n\n\ndef test_no_notes():\n"
        "    assert not (Path(__file__).parent.parent / 'NOTES.md').exists()\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "tests"], cwd=repo, check=True)
    _merge_commit(repo)
    assert git_flow._verify_merged(str(repo), []) is not None


def test_tests_the_origin_branch_does_not_have_are_set_aside_in_one_go(repo, said, monkeypatch):
    from code_tools import git_flow

    path = repo / "tests/test_calc.py"
    path.write_text(path.read_text() + "".join(f"\n\ndef test_new_{n}():\n    assert False\n" for n in range(9)))
    _merge_commit(repo)
    runs, real = [], git_flow._run_tests_in
    monkeypatch.setattr(git_flow, "_run_tests_in", lambda folder, command, label=None:
                        runs.append(folder == repo) or real(folder, command, label))
    problem = git_flow._verify_merged(str(repo), [])
    assert problem and all(f"test_new_{n}" in problem for n in range(9))
    assert "test_add" not in problem.splitlines()[0]
    assert runs == [True, False, False, True]


def test_reruns_that_cannot_run_are_given_up_on(repo, said, monkeypatch):
    from code_tools import git_flow

    runs, names = [], [f"tests/test_calc.py::test_{n}" for n in range(60)]
    monkeypatch.setattr(git_flow, "_run_tests_in", lambda folder, command, label=None: runs.append(command) or {
        "command": command, "ok": False, "code": 3, "failing": [], "summary": "failed", "output": "broken"})
    failing, unknown, _ = git_flow._failing_again(repo, "pytest", names, "")
    assert (failing, unknown) == (set(), set(names)) and len(runs) == git_flow.RERUN_RUNS


def test_without_test_names_to_run_again_the_whole_suite_is_compared(repo, said, monkeypatch):
    from code_tools import git_flow

    _merge_commit(repo)
    monkeypatch.setenv("CODE_TEST_COMMAND", "go test ./...")
    runs = []
    monkeypatch.setattr(git_flow, "_run_tests_in", lambda folder, command, label=None: runs.append(command) or {
        "command": command, "ok": False, "code": 1, "failing": ["TestOld"], "summary": "failed", "output": ""})
    assert git_flow._verify_merged(str(repo), []) is None
    assert runs == ["go test ./..."] * 2


def test_the_full_run_on_the_merged_result_uses_every_core(repo, said, monkeypatch):
    from code_tools import git_flow

    runs = []
    monkeypatch.setattr(git_flow, "_parallel", lambda command: " -n auto")
    monkeypatch.setattr(git_flow, "_run_tests_in",
                        lambda folder, command, label=None: runs.append(command) or {"command": command, **PASSED})
    assert git_flow._verify_merged(str(repo), []) is None
    assert len(runs) == 1 and runs[0].endswith(" -n auto")


def test_a_stopped_request_stops_waiting_and_runs_nothing(repo, said, monkeypatch):
    from code_tools import git_flow

    runs, stop = [], threading.Event()
    monkeypatch.setattr(git_flow, "_run_tests_in", lambda *args: runs.append(args))
    monkeypatch.setitem(git_flow._step_stopped, "now", stop.is_set)
    with machine_lock.hold(NAME):
        thread, result = in_thread(code("run_tests"))
        until(lambda: WAITING in said)
        stop.set()
        thread.join(30)
        assert isinstance(result[0], Stopped) and runs == []


@pytest.mark.parametrize("command, full", [
    ("scripts/check.sh", True), ("CI=1 ./check.sh 2>&1 | tail -40", True), ("bash scripts/check.sh", True),
    ("cat scripts/check.sh", False), ("git add scripts/check.sh", False), ("ssh box scripts/check.sh", False),
    ("pytest", True), (f"{sys.executable} -m pytest -q -p no:cacheprovider -n auto", True), ("uv run pytest -q", True),
    ("timeout 600 pytest -x tests", True), ("pytest -q --ignore tests/test_calc.py", True),
    ("pytest -m 'not slow'", True), ("ruff check . && pytest -q", True),
    ("pytest tests/test_calc.py", False), ("pytest tests/test_calc.py::test_add", False), ("pytest -k add", False),
    ("pytest -m slow", False), ("pytest --lf", False), ("pytest --co -q", False), ("grep -rn pytest .", False),
    ("git commit -m 'run pytest'", False),
])
def test_which_commands_are_full_runs(repo, command, full):
    from code_tools import shell
    assert shell._runs_full_suite(command) is full


@pytest.mark.parametrize("command, full", [("npm test", True), ("npm test --silent", True), ("npm test parser", False),
                                           ("npm run build", False)])
def test_the_projects_own_test_command_is_a_full_run(repo, monkeypatch, command, full):
    from code_tools import shell
    monkeypatch.setenv("CODE_TEST_COMMAND", "npm test --silent")
    assert shell._runs_full_suite(command) is full


# ----------------------------
# Time limits
# ----------------------------

@pytest.mark.parametrize("work, times_out", [(0.05, False), (3, True)])
def test_a_steps_time_limit_counts_the_run_and_not_the_wait_for_it(tmp_path, monkeypatch, work, times_out):
    types = project(tmp_path, monkeypatch)
    (tmp_path / "functions").mkdir()
    (tmp_path / "functions/suite.py").write_text(
        "import time\nfrom modulus.core import machine_lock\n\n"
        f"def run(text):\n    with machine_lock.hold({NAME!r}):\n        time.sleep({work})\n    return 'ran'\n")
    flow = Flow(FlowConfig("f", steps={"run": node("run", "function", function="functions/suite.run", timeout=1)}),
                {}, types, tmp_path)
    release_after(machine_lock.hold(NAME), 2)
    started = time.monotonic()
    if times_out:
        with pytest.raises(FlowError, match="timed out after 1s"):
            flow.run("x")
    else:
        assert flow.run("x").output == "ran"
    assert time.monotonic() - started >= 1.9    # it did wait, for longer than its limit


def test_a_commands_timeout_does_not_count_the_wait(repo, said, monkeypatch):
    from code_tools import shell
    monkeypatch.setattr(shell, "command_is_safe", lambda command: True)
    (repo / "check.sh").write_text("echo checked\n")
    release_after(machine_lock.hold(NAME), 2.5)
    started = time.monotonic()
    assert "checked" in code("run_command")("bash check.sh", timeout=2)
    assert WAITING in said and time.monotonic() - started >= 2.4


def test_waiting_for_another_merge_does_not_count_against_a_time_limit(repo):
    from modulus.core.resources.human import PausableClock, pause_on_ask
    from modulus.core.worktree import _git_merge_lock

    clock, merged = PausableClock(), []

    def merge():
        with pause_on_ask(clock), _git_merge_lock(str(repo)):
            merged.append(True)
    with _git_merge_lock(str(repo)):
        thread, _ = in_thread(merge)
        until(lambda: clock.waited > 0.2)
        assert not merged
    thread.join(30)
    assert merged


# ----------------------------
# Holders
# ----------------------------

def test_a_dead_holders_turn_is_taken_over_at_once(repo, said, monkeypatch):
    from code_tools import git_flow
    monkeypatch.setattr(git_flow, "_run_tests_in", lambda folder, command, label=None: {"command": command, **PASSED})
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    assert leases.acquire(machine_lock.machine_store(), NAME, f"{socket.gethostname()}:{gone.pid}:x", ttl=3600)
    thread, result = in_thread(code("run_tests"))
    thread.join(30)
    assert result and "1 passed" in result[0]
    assert WAITING not in said


def test_a_live_holder_keeps_its_turn_past_the_expiry_time_until_it_stops_renewing(monkeypatch):
    # The machine slept: the expiry time passed, but the holder is alive and about to renew
    store, owner = machine_lock.machine_store(), f"{socket.gethostname()}:{os.getpid()}:x"
    assert leases.acquire(store, NAME, owner, ttl=-100)
    assert leases.acquire(store, NAME, "me", ttl=60, stale=machine_lock._Stale(60)) is None
    # It never renews (its process hangs, or its number went to another one): the turn passes on
    monkeypatch.setattr(machine_lock, "TTL", 0.3)
    thread, result = in_thread(lambda: machine_lock.hold(NAME))
    thread.join(30)
    assert isinstance(result[0], machine_lock.MachineLock)
    result[0].release()


def test_a_holder_renews_while_it_runs(monkeypatch):
    monkeypatch.setattr(machine_lock, "TTL", 0.4)
    store, seen = machine_lock.machine_store(), set()

    def renewed_twice():
        entry = store.get(f"leases/{NAME}.json")
        seen.add(entry.generation)
        return len(seen) >= 3
    with machine_lock.hold(NAME):
        until(renewed_twice)
    assert holder() is None


def test_a_full_run_in_the_background_keeps_its_turn_until_it_exits(repo, said, monkeypatch):
    from code_tools import shell

    from modulus.core.resources import agent as agents
    monkeypatch.setattr(shell, "command_is_safe", lambda command: True)
    (repo / "check.sh").write_text("echo started\nexec sleep 60\n")
    started = code("run_command")("bash check.sh", background=True)
    pid = started.split()[1]
    assert holder() is not None
    # The agent that started it is told, rather than left waiting for a run only it can stop
    with monkeypatch.context() as inside:
        inside.setattr(agents, "running_agent", lambda: SimpleNamespace(cancel=None))
        with pytest.raises(ValueError, match=f"already going in the background as {pid}"):
            code("run_tests")()
    code("stop_process")(pid)
    until(lambda: holder() is None)
