# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
One full test suite at a time across this machine's sessions (modulus/core/state/machine_lock.py, and who takes it in the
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

from modulus.core import settings
from modulus.core.models import FlowConfig
from modulus.core.resources.agent import Stopped
from modulus.core.resources.flow import Flow, FlowError
from modulus.core.state import leases, machine_lock
from tests.code_agent.test_code import code
from tests.core.nodes.test_nodes import node, project

NAME = "full-test-run"
WAITING = "waiting for another session's full test run"
PASSED = {"ok": True, "code": 0, "failing": [], "summary": "1 passed", "test_count": 1, "output": "1 passed"}


@pytest.fixture(autouse=True)
def quick_polls(monkeypatch):
    monkeypatch.setattr(machine_lock, "POLL", 0.02)


@pytest.fixture
def said(repo, monkeypatch):
    """What a flow step's log shows."""
    from tests.support.tool_parts import git_flow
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

def test_two_sessions_never_run_the_whole_suite_at_once(said, monkeypatch):
    from tests.support.tool_parts import git_flow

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
    from tests.support.tool_parts import git_flow
    return git_flow._verify_merged(str(repo), [])


@pytest.mark.parametrize("full_run", [_check, _verify_merged])
def test_the_flows_own_full_runs_wait_their_turn(repo, said, monkeypatch, full_run):
    from tests.support.tool_parts import git_flow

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
    from tests.support.tool_parts import git_flow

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


def test_runs_of_some_tests_do_not_wait(repo, said, monkeypatch):
    # The interpreter is in neither the temporary repo nor PATH otherwise, and a program at an unknown path asks
    monkeypatch.setenv("PATH", os.pathsep.join([os.path.dirname(sys.executable), os.environ.get("PATH", "")]))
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
    from tests.support.tool_parts import git_flow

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
    from tests.support.tool_parts import git_flow

    (repo / "tests/test_calc.py").write_text(
        (repo / "tests/test_calc.py").read_text() + "\n\ndef test_new():\n    assert False\n")
    _merge_commit(repo)
    problem = git_flow._verify_merged(str(repo), [])
    assert problem and "origin branch: tests/test_calc.py::test_new\n" in problem


def test_a_run_that_stopped_at_its_first_failure_does_not_pass_the_merge_when_that_one_was_flaky(repo, said, tmp_path,
                                                                                               monkeypatch):
    # With -x pytest exits 1 as well, with the test the merge breaks never run
    from tests.support.tool_parts import git_flow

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
    from tests.support.tool_parts import git_flow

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
    from tests.support.tool_parts import git_flow

    runs, names = [], [f"tests/test_calc.py::test_{n}" for n in range(60)]
    monkeypatch.setattr(git_flow, "_run_tests_in", lambda folder, command, label=None: runs.append(command) or {
        "command": command, "ok": False, "code": 3, "failing": [], "summary": "failed", "output": "broken"})
    failing, unknown, _ = git_flow._failing_again(repo, "pytest", names, "")
    assert (failing, unknown) == (set(), set(names)) and len(runs) == git_flow.RERUN_RUNS


def test_without_test_names_to_run_again_the_whole_suite_is_compared(repo, said, monkeypatch):
    from tests.support.tool_parts import git_flow

    _merge_commit(repo)
    monkeypatch.setenv("CODE_TEST_COMMAND", "go test ./...")
    runs = []
    monkeypatch.setattr(git_flow, "_run_tests_in", lambda folder, command, label=None: runs.append(command) or {
        "command": command, "ok": False, "code": 1, "failing": ["TestOld"], "summary": "failed", "output": ""})
    assert git_flow._verify_merged(str(repo), []) is None
    assert runs == ["go test ./..."] * 2


def test_the_full_run_on_the_merged_result_uses_every_core(repo, said, monkeypatch):
    from tests.support.tool_parts import git_flow

    runs = []
    monkeypatch.setattr(git_flow, "_parallel", lambda command: " -n auto")
    monkeypatch.setattr(git_flow, "_run_tests_in",
                        lambda folder, command, label=None: runs.append(command) or {"command": command, **PASSED})
    assert git_flow._verify_merged(str(repo), []) is None
    assert len(runs) == 1 and runs[0].endswith(" -n auto")


def test_a_stopped_request_stops_waiting_and_runs_nothing(said, monkeypatch):
    from tests.support.tool_parts import git_flow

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
    from tests.support.tool_parts import shell
    assert shell._runs_full_suite(command) is full


@pytest.mark.parametrize("command, full", [("npm test", True), ("npm test --silent", True), ("npm test parser", False),
                                           ("npm run build", False)])
def test_the_projects_own_test_command_is_a_full_run(repo, monkeypatch, command, full):
    from tests.support.tool_parts import shell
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
        "import time\nfrom modulus.core.state import machine_lock\n\n"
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
    from tests.support.tool_parts import shell
    monkeypatch.setattr(shell, "command_is_safe", lambda command, **_: True)
    (repo / "check.sh").write_text("echo checked\n")
    release_after(machine_lock.hold(NAME), 2.5)
    started = time.monotonic()
    assert "checked" in code("run_command")("bash check.sh", timeout=2)
    assert WAITING in said and time.monotonic() - started >= 2.4


def test_waiting_for_another_merge_does_not_count_against_a_time_limit(repo):
    from modulus.core.git.worktree import _git_merge_lock
    from modulus.core.resources.human import PausableClock, pause_on_ask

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

def test_a_dead_holders_turn_is_taken_over_at_once(said, monkeypatch):
    from tests.support.tool_parts import git_flow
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


# ----------------------------
# Cores for runs of some tests
# ----------------------------

@pytest.fixture
def ten_cores(monkeypatch):
    monkeypatch.setattr(machine_lock, "cores", lambda: 10)
    monkeypatch.setattr(machine_lock, "SHARE_WAIT", 600)     # a test that waits for it to pass fails instead


def taken():
    """The cores that test runs hold now."""
    store = machine_lock.machine_store()
    return [n for n in range(machine_lock.cores()) if leases.holder(store, f"test-core-{n}")]


def shares(*wanted, **options):
    """What sessions that ask one after another get, each keeping it."""
    got = [machine_lock.share(n, **options) for n in wanted]
    sizes = [share.cores for share in got]
    for share in got:
        share.release()
    return sizes


def test_runs_of_some_tests_share_the_cores_and_get_few_beside_a_full_run(ten_cores):
    assert shares(4) == [4]
    assert shares(4, 4, 4) == [4, 4, 2]
    with machine_lock.hold(NAME):
        got: list = []
        thread, _ = in_thread(lambda: got.extend(shares(4, 4)))       # other sessions: not inside this run
        thread.join(30)
        assert got == [2, 1]
    assert taken() == [] and shares(10) == [10]


@pytest.mark.parametrize("count, one, beside", [(1, 1, 1), (2, 1, 1), (4, 3, 1), (64, 4, 4)])
def test_small_and_large_machines(repo, monkeypatch, count, one, beside):
    from tests.support.tool_parts import git_flow

    monkeypatch.setattr(machine_lock, "cores", lambda: count)
    assert git_flow._workers(git_flow.RELATED_WORKERS) == one and shares(one) == [one]
    full = machine_lock.hold(NAME)
    assert shares(one) == [beside]
    full.release()


def test_a_run_that_finds_no_core_free_waits_a_while_and_then_goes_on(ten_cores, monkeypatch):
    monkeypatch.setattr(machine_lock, "SHARE_WAIT", 0.1)
    full, waits = machine_lock.hold(NAME), []
    beside = [machine_lock.share(4, on_wait=waits.append) for _ in range(4)]
    assert [share.cores for share in beside] == [2, 1, 1, 1] and waits == [True, True]
    full.release()
    for share in beside:
        share.release()
    assert taken() == []


def test_a_run_with_its_own_number_of_processes_waits_beside_a_full_run_and_then_goes_on(ten_cores, monkeypatch):
    monkeypatch.setattr(machine_lock, "SHARE_WAIT", 0.1)
    full, waits = machine_lock.hold(NAME), []
    # It would use 4 whatever it gets, and only 2 are to be had
    beside = machine_lock.share(4, least=4, on_wait=waits.append)
    assert waits == [True] and beside.cores == 2
    beside.release()
    full.release()
    assert taken() == []


def test_a_command_with_its_own_number_of_processes_says_that_it_waits_beside_a_full_run(said, ten_cores,
                                                                                         monkeypatch):
    from tests.support.tool_parts import shell
    monkeypatch.setattr(machine_lock, "SHARE_WAIT", 0.1)
    full = machine_lock.hold(NAME)
    with shell._turn("pytest -n auto tests/test_calc.py"):
        assert any("waiting for free cores, beside a full test run" in line for line in said)
    full.release()


def test_a_full_run_that_waits_its_turn_is_seen_until_it_has_it(ten_cores):
    store, first = machine_lock.machine_store(), machine_lock.hold(NAME)
    thread, second = in_thread(lambda: machine_lock.hold(NAME))
    until(lambda: leases.holder(store, f"{NAME}-next"))
    # Even if the one before it has just ended
    store.delete(f"leases/{NAME}.json")
    first.release()
    assert shares(4) == [2]
    thread.join(30)
    until(lambda: leases.holder(store, f"{NAME}-next") is None)
    second[0].release()
    assert shares(4) == [4]


def test_a_dead_sessions_cores_come_back_at_once(ten_cores):
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    owner = f"{socket.gethostname()}:{gone.pid}:x"
    for name in [NAME, f"{NAME}-next", *(f"test-core-{n}" for n in range(10))]:
        assert leases.acquire(machine_lock.machine_store(), name, owner, ttl=3600)
    waits: list = []
    assert shares(4, on_wait=waits.append) == [4] and waits == []


def test_a_test_run_inside_another_uses_its_cores_and_never_waits(ten_cores):
    everything = machine_lock.share(10)
    with everything:
        assert shares(4, 1) == [4, 1] and len(taken()) == 10
        # A process below it, as a test that runs the flow
        ran = subprocess.run([sys.executable, "-c", "from modulus.core.state import machine_lock\n"
                              "machine_lock.cores, machine_lock.SHARE_WAIT = lambda: 10, 600\n"
                              "print(machine_lock.share(4, least=4).cores)"], capture_output=True, text=True, timeout=60)
        assert ran.stdout.strip() == "1", ran.stderr
    assert taken() == []
    with machine_lock.hold(NAME):
        assert shares(4) == [4] and taken() == []


def test_a_wait_for_cores_ends_with_the_request_and_stops_the_clocks(ten_cores):
    from modulus.core.resources.human import PausableClock, pause_on_ask

    clock, stop, waits = PausableClock(), threading.Event(), []

    def wait():
        with pause_on_ask(clock):
            machine_lock.share(4, on_wait=waits.append, stopped=stop.is_set)
    everything = machine_lock.share(10)
    thread, result = in_thread(wait)
    until(lambda: clock.waited > 0.1)
    assert waits == [False] and thread.is_alive()
    stop.set()
    thread.join(30)
    assert isinstance(result[0], Stopped)
    everything.release()
    assert taken() == []


def test_a_run_with_its_own_number_of_processes_waits_for_as_many_cores(ten_cores):
    first, second = machine_lock.share(4), machine_lock.share(4)
    waits: list = []
    thread, got = in_thread(lambda: machine_lock.share(4, least=4, on_wait=waits.append))
    until(lambda: waits)
    until(lambda: len(taken()) == 8)        # what it can't use yet, others can
    assert thread.is_alive()
    first.release()
    thread.join(30)
    assert got[0].cores == 4
    second.release()
    got[0].release()


def test_without_the_shared_state_tests_run_as_if_alone(said, tmp_path, monkeypatch, ten_cores):
    from tests.support.tool_parts import git_flow

    (tmp_path / "not-a-folder").write_text("")
    monkeypatch.setenv("MODULUS_HOME", str(tmp_path / "not-a-folder"))
    monkeypatch.setattr(git_flow, "run_process", lambda command, *args, **kwargs: (0, "1 passed"))
    assert machine_lock.share(4).cores == 4
    assert "1 passed" in code("run_tests")(paths=["tests/test_calc.py"])
    assert "1 passed" in code("run_tests")()
    assert any("not taking turns" in line for line in said)


def test_the_checks_related_run_uses_the_cores_it_gets_and_more_time_when_that_saves_a_full_run(said, monkeypatch,
                                                                                               ten_cores):
    from tests.support.tool_parts import git_flow

    runs: list = []
    monkeypatch.setattr(git_flow, "_run_tests_in", lambda folder, command, label=None, limit=0, so_far=False:
                        runs.append((command, limit, len(taken()))) or {"command": command, **PASSED})

    def run(settles):
        git_flow._cached_targeted_run("pytest a", "", limit=120, parallel=True, settles=settles)
        return runs[-1]
    assert run(True) == run(False) == ("pytest a -n 4", 120, 4)
    full = machine_lock.hold(NAME)
    assert run(False) == ("pytest a -n 2", 120, 2) and run(True) == ("pytest a -n 2", 240, 2)
    other = machine_lock.share(2)
    assert run(True) == ("pytest a", 360, 3)
    other.release()
    full.release()
    assert taken() == []


def test_the_agents_own_runs_of_some_tests_take_a_core(repo, said, monkeypatch, ten_cores):
    from tests.support.tool_parts import git_flow, shell

    code("baseline")("fix add", SimpleNamespace(outputs={}, step="baseline"))
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a + b\n")
    during: list = []

    def run(command, *args, **kwargs):
        during.append(len(taken()))
        return 0, "1 passed"
    monkeypatch.setattr(git_flow, "run_process", run)
    monkeypatch.setattr(shell, "run_process", run)
    code("run_tests")(changed=True)
    code("run_tests")(paths=["tests/test_calc.py"], before_change=True)
    code("run_command")("pytest -q tests/test_calc.py")
    code("run_command")("pytest -q -n 3 tests/test_calc.py")
    assert during == [1, 1, 1, 3] and taken() == []
    # And say what they wait for
    everything = machine_lock.share(10)
    thread, _ = in_thread(lambda: code("run_command")("pytest -q tests/test_calc.py"))
    until(lambda: any(line.startswith("waiting for free cores, which other tests are using") for line in said))
    assert len(during) == 4
    everything.release()
    thread.join(30)
    assert during[4:] == [1]


def _test_files(repo, *bodies):
    for number, body in enumerate(bodies):
        (repo / f"tests/test_many_{number}.py").write_text(body)
    return [f"tests/test_many_{number}.py" for number in range(len(bodies))]


def test_the_agents_chosen_tests_run_on_several_cores_when_there_are_many(repo, said, monkeypatch, ten_cores):
    from tests.support.tool_parts import git_flow

    one = "def test_one():\n    pass\n"
    files = _test_files(repo, one, one, one, "".join(f"def test_{n}():\n    pass\n" for n in range(51)))
    command = f"{sys.executable} -m pytest -q -p no:cacheprovider"
    monkeypatch.setenv("CODE_TEST_COMMAND", command)
    during: list = []
    others: list = []

    def run(command, *args, **kwargs):
        during.append((command, len(taken()) - sum(share.cores for share in others)))
        return 0, "1 passed"
    monkeypatch.setattr(git_flow, "run_process", run)
    run_tests = code("run_tests")

    def cores(**chosen):
        shown = run_tests(**chosen).splitlines()[0]
        ran, held = during[-1]
        assert shown == f"$ {ran}"                      # what is shown is what ran
        assert held == (int(ran.rpartition(" -n ")[2]) if " -n " in ran else 1)
        return held
    assert cores(paths=files[:3]) == 1
    assert cores(paths=files) == 4
    assert cores(paths=[files[3]]) == 4                 # one file with many tests
    assert cores(paths=[str(repo / files[3])]) == 4     # however it's written
    assert cores(paths=[f"{files[3]}::test_1"]) == 1
    assert cores(paths=["tests"]) == 4                  # a folder is the files in it
    assert cores(keyword="one") == 4                    # a keyword picks from all of them
    assert cores(paths=files[:1], keyword="one") == 1
    # What others hold isn't taken
    thread, _ = in_thread(lambda: others.append(machine_lock.share(8)))
    thread.join(30)
    (repo / "pkg/new.py").write_text("")                # else the result is a known one
    assert cores(paths=files) == 2
    others.pop().release()
    # Told not to, or how
    settings.set_var("TEST_PARALLEL", "off")
    (repo / "pkg/new.py").write_text("a = 1\n")
    assert cores(paths=files) == 1
    settings.set_var("TEST_PARALLEL", "auto")
    for own in (" -n 3", " -n3"):
        monkeypatch.setenv("CODE_TEST_COMMAND", command + own)
        run_tests(paths=files)
        assert during[-1] == (f"{command}{own} {' '.join(files)}", 3)
    # Without pytest-xdist
    monkeypatch.setenv("CODE_TEST_COMMAND", command)
    monkeypatch.setattr(git_flow, "_xdist", {command: False})
    (repo / "pkg/new.py").write_text("b = 1\n")
    assert cores(paths=files) == 1


def test_a_failure_only_beside_other_tests_isnt_shown_to_the_agent_as_one(repo, said, ten_cores, monkeypatch):
    pytest.importorskip("xdist")
    # When this suite runs on several cores itself, the inner run on one core would inherit it
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    beside = "import os\n\n\ndef test_alone():\n    assert 'PYTEST_XDIST_WORKER' not in os.environ\n"
    fine = "def test_fine():\n    pass\n"
    files = _test_files(repo, beside, "def test_broken():\n    assert False\n", fine, fine)
    result = code("run_tests")(paths=files)
    ran, summary = result.splitlines()[:2]
    assert ran.endswith(" -n 4")
    assert "2 failed, 2 passed" in summary
    assert summary.endswith("passed when run again: tests/test_many_0.py::test_alone")
    assert "don't count as failures" in result


def test_too_many_failures_to_run_again_are_said_to_be_unsure(repo, said, ten_cores):
    pytest.importorskip("xdist")
    fails = "import pytest\n\n\n@pytest.mark.parametrize('n', range(6))\ndef test_it(n):\n    assert False\n"
    result = code("run_tests")(paths=_test_files(repo, fails, fails, fails, fails))
    assert "24 failures are too many to run again on one core" in result


def test_tests_that_cannot_run_on_several_cores_run_on_one(repo, said, ten_cores):
    pytest.importorskip("xdist")
    named = "import os\n\nimport pytest\n\n\n@pytest.mark.parametrize('n', [os.getpid()])\ndef test_it(n):\n    pass\n"
    files = _test_files(repo, named, named, named, named)
    result = code("run_tests")(paths=files)
    ran, summary = result.splitlines()[:2]
    assert "4 passed" in summary and " -n " not in ran and "gw1" not in result


@pytest.mark.parametrize("all_slow", [True, False])
def test_skipped_slow_tests_are_told_on_several_cores(repo, said, ten_cores, all_slow):
    pytest.importorskip("xdist")
    (repo / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["."]\nmarkers = ["slow: slow tests"]\n')
    code("baseline")("add tests", SimpleNamespace(outputs={}, step="baseline"))
    slow = "import pytest\n\n\n@pytest.mark.slow\ndef test_slow():\n    pass\n"
    _test_files(repo, *[slow + ("" if all_slow else "\n\ndef test_fast():\n    pass\n")] * 4)
    result = code("run_tests")(changed=True)
    if all_slow:
        assert "4 slow tests skipped; run_tests with no arguments runs them" in result
        assert "exit code 5" not in result
    else:
        ran, summary = result.splitlines()[:2]
        assert ran.endswith(" -n 4") and "4 passed" in summary
        assert "Slow tests, if there are any, were skipped" in result


@pytest.mark.parametrize("command, processes", [
    ("pytest tests/a.py", 1), ("python -m pytest -q -n 4 tests/a.py", 4), ("uv run pytest -n4 a.py", 4),
    ("pytest --numprocesses=3 a.py", 3), ("pytest -n auto a.py", 10), ("pytest -n 0 a.py", 1),
    ("pytest a.py && pytest -n 2 b.py", 2), ("pytest --co -q a.py", 0), ("pytest --version", 0),
    ("grep -rn pytest .", 0), ("ssh box pytest a.py", 0), ("ls", 0),
])
def test_how_many_cores_a_command_counts_for(ten_cores, command, processes):
    from tests.support.tool_parts import git_flow, shell

    assert shell._processes_of_some_tests(command) == processes
    assert git_flow._processes_of("go test ./parser") == 10         # there's no telling


def test_some_tests_in_the_background_keep_their_core_until_they_exit(repo, said, monkeypatch, ten_cores):
    from modulus.core.resources import agent as agents
    from tests.support.tool_parts import shell
    monkeypatch.setattr(shell, "command_is_safe", lambda command, **_: True)
    (repo / "tests/test_long.py").write_text("import time\n\n\ndef test_long():\n    time.sleep(600)\n")
    pid = code("run_command")(f"{sys.executable} -m pytest tests/test_long.py", background=True).split()[1]
    assert len(taken()) == 1
    # It isn't a full run, so the agent can start one
    with monkeypatch.context() as inside:
        inside.setattr(agents, "running_agent", lambda: SimpleNamespace(cancel=None))
        shell._full_suite().release()
    code("stop_process")(pid)
    until(lambda: taken() == [])


def test_reruns_of_failing_tests_share_the_cores(repo, said, monkeypatch, ten_cores):
    from tests.support.tool_parts import git_flow

    runs: list = []
    monkeypatch.setattr(git_flow, "_parallel", lambda command: " -n auto")
    monkeypatch.setattr(git_flow, "_run_tests_in", lambda folder, command, label=None:
                        runs.append((command, len(taken()))) or {"command": command, **PASSED})
    git_flow._failing_again(repo, "pytest", ["a.py::one"], "")
    git_flow._failing_again(repo, "pytest", [f"a.py::t{n}" for n in range(30)], "")
    assert runs[0] == ("pytest a.py::one", 1) and runs[1][0].startswith("pytest -n 9 ") and runs[1][1] == 9
    # Inside the full run they belong to, they take no more
    with git_flow._full_suite():
        git_flow._failing_again(repo, "pytest", ["a.py::one", "a.py::two"], "")
    assert runs[2] == ("pytest -n 2 a.py::one a.py::two", 0)


def test_a_full_run_in_the_background_keeps_its_turn_until_it_exits(repo, said, monkeypatch):
    from modulus.core.resources import agent as agents
    from tests.support.tool_parts import shell
    monkeypatch.setattr(shell, "command_is_safe", lambda command, **_: True)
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
