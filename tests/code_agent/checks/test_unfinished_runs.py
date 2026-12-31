# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Test runs that end early, at a time limit or without naming a failure: they're neither a pass nor a failure."""
import json
import os
import signal
import subprocess
import sys
import time

import pytest

from tests.support.coding_flow import BIG, FAILING_TEST, GUARD, LARGE, change, full_runs, noted_test_runs
from tests.support.git_repos import commit_on_origin, content_on_origin
from tests.support.tool_parts import git_and_checks


@pytest.mark.parametrize("scope, where", [("auto", "merge"), ("full", "check")])
def test_a_whole_run_that_could_not_finish_is_neither_a_pass_nor_a_failure(gated, healthy, monkeypatch, scope, where):
    from modulus.core import settings

    settings.set_var("TEST_SCOPE", scope)
    script, agents = gated
    why = "couldn't finish: no test finished for 12 minutes; still running: tests/test_calc.py::test_add"
    whole, real = [], git_and_checks._run_tests_in

    def run(folder, command, label=None, **limit):
        if " tests/" in command:
            return real(folder, command, label, **limit)
        # Everywhere: that it can't finish without the change either doesn't make it a pass
        whole.append(label)
        return {"command": command, "ok": False, "code": 124, "unfinished": True, "failing": [], "test_count": None,
                "summary": f"the tests {why}", "output": f"The tests {why}", "stopped_early": True}
    monkeypatch.setattr(git_and_checks, "_run_tests_in", run)
    change(script, LARGE, rounds=2).run("@task add modules", session_id="s")
    assert content_on_origin(healthy, "pkg/m0.py") is None
    told = str(agents["code"].llm.messages[1][-1].content)
    assert why in told and "tests fail" not in told, told
    # Tried again each round, and never on the files from before the change
    assert set(whole) == {" (on the merged result)" if where == "merge" else None}


STUCK_RERUN = "the tests couldn't finish: no test finished for 12 minutes; still running: tests/test_guard.py::test_hangs"


def _reruns_get_stuck(monkeypatch, *labels: str) -> list[str]:
    """Runs whose label has one of these in it can't finish; the others are real. The labels of all runs."""
    ran, real = [], git_and_checks._run_tests_in

    def run(folder, command, label=None, **limit):
        ran.append(label or "")
        if any(name in (label or "") for name in labels):
            return {"command": command, "ok": False, "code": 124, "unfinished": True, "failing": [], "test_count": None,
                    "summary": STUCK_RERUN, "output": STUCK_RERUN, "stopped_early": True}
        return real(folder, command, label, **limit)
    monkeypatch.setattr(git_and_checks, "_run_tests_in", run)
    return ran


@pytest.mark.parametrize("stuck, says, never", [
    ("on the origin branch", "tests fail on the merged tree, and it can't be told whether these failed on the origin "
                             "branch too: tests/test_guard.py::test_no_m0", "and not on the origin branch"),
    ("once more on the merged result", "it can't be told whether these tests, which failed on the merged tree, pass there "
                                       "when run again: tests/test_guard.py::test_no_m0", "these tests fail")])
def test_a_rerun_at_the_merge_that_could_not_finish_settles_nothing(gated, healthy, monkeypatch, stuck, says, never):
    commit_on_origin(healthy, "tests/test_guard.py", GUARD, "Add a guard test")
    script, agents = gated
    ran = _reruns_get_stuck(monkeypatch, stuck)
    result = change(script, LARGE, rounds=2).run("@task add modules", session_id="s")
    assert any(stuck in label for label in ran), ran
    assert content_on_origin(healthy, "pkg/m0.py") is None and "Flaky tests" not in result.output
    told = str(agents["code"].llm.messages[1][-1].content)
    assert says in told and STUCK_RERUN in told and never not in told, told


def test_a_first_look_whose_failures_could_not_be_compared_is_left_to_the_merge(gated, healthy, monkeypatch):
    # Fails before the change and after it, and only the merge gets to see that
    commit_on_origin(healthy, "tests/test_m0.py", FAILING_TEST, "Add a failing test")
    script, _ = gated
    ran = _reruns_get_stuck(monkeypatch, "on the files from before the change")
    result = change(script, {"pkg/m0.py": BIG}).run("@task add m0", session_id="s")
    assert any("from before" in label for label in ran) and " (on the merged result)" in ran, ran
    assert "it can't be told whether these failed before the change too: tests/test_m0.py::test_broken" in result.output
    assert content_on_origin(healthy, "pkg/m0.py") == BIG, result.output


def test_related_tests_that_end_without_naming_a_failure_say_how_they_ended(gated, healthy, monkeypatch):
    # As tests/support/time_limit.py ends a hung test's process: exit code 1, no summary, the reason above a long stack
    dump = "tests/test_m0.py::test_m0 \n\ntests/test_m0.py::test_m0 was still running after 300 seconds.\n\n" \
           "Thread 0x01 (most recent call first):\n" + '  File "/lib/some/module.py", line 1 in wait\n' * 300
    real = git_and_checks.run_process
    monkeypatch.setattr(git_and_checks, "run_process", lambda command, *args, **kwargs:
                        (1, "an early line\n" + "tests/test_m1.py::test_m1 PASSED\n" * 50 + dump)
                        if git_and_checks.PYTEST_VERBOSE in command else real(command, *args, **kwargs))
    script, _ = gated
    result = change(script, LARGE).run("@task add modules", session_id="s")
    assert "didn't run to the end (failed (exit code 1))" in result.output and "Checked at the merge" in result.output
    ending = result.output.split("The end of its output:\n```text\n", 1)[1].split("\n```", 1)[0]
    assert "test_m0 was still running after 300 seconds." in ending
    assert "an early line" not in ending and "File" not in ending and len(ending.splitlines()) == git_and_checks.ENDING_LINES
    [check] = [json.loads(step["output"]) for step in result.trace if step["step"] == "check"]
    assert check["output"] == ending


def _cut_short(monkeypatch, output: str) -> list[str]:
    """Stop each related run at its limit with `output` so far; other commands run. The related runs' commands."""
    cut, real = [], git_and_checks.run_process

    def run(command, folder, timeout, *args, **kwargs):
        if git_and_checks.PYTEST_VERBOSE in command:
            assert timeout == git_and_checks.RELATED_TIMEOUT
            cut.append(command)
            raise TimeoutError(output)
        return real(command, folder, timeout, *args, **kwargs)
    monkeypatch.setattr(git_and_checks, "run_process", run)
    return cut


@pytest.mark.parametrize("so_far, said", [
    ("tests/test_calc.py::test_add PASSED      [ 50%]\ntests/test_calc.py::test_more ",
     "stopped after 120s, so far 1 passed"),
    ("tests/test_calc.py::test_add FAILED      [ 50%]\n", "passed when run again: tests/test_calc.py::test_add"),
])
def test_a_run_cut_short_does_not_settle_a_small_change(gated, healthy, monkeypatch, so_far, said):
    script, _ = gated
    runs = noted_test_runs(monkeypatch)
    cut = _cut_short(monkeypatch, so_far)
    content = "def add(a, b):\n    return b + a\n"
    result = change(script, {"pkg/calc.py": content}).run("@task swap them", session_id="s")
    assert len(cut) == 1 and full_runs(runs) == ["merge"], runs
    assert content_on_origin(healthy, "pkg/calc.py") == content, result.output
    assert said in result.output and "Checked at the merge" in result.output


def test_a_failure_found_before_a_run_was_cut_short_goes_back_with_its_reason(gated, healthy, monkeypatch):
    script, agents = gated
    runs = noted_test_runs(monkeypatch)
    _cut_short(monkeypatch, "[gw0] [ 20%] PASSED tests/test_m0.py::test_m0 \n[gw1] [ 40%] FAILED tests/test_x.py::test_broken \n")
    change(script, {**LARGE, "tests/test_x.py": FAILING_TEST}, rounds=2).run("@task add modules", session_id="s")
    told = str(agents["code"].llm.messages[1][-1].content)
    assert "tests/test_x.py::test_broken" in told and "so far 1 failed, 1 passed" in told
    assert "assert False" in told           # from running it once more: a run cut short doesn't get to say why
    assert full_runs(runs) == [] and content_on_origin(healthy, "pkg/m0.py") is None


@pytest.mark.parametrize("workers", ["", " -n 2"])
def test_a_test_run_stopped_at_its_limit_says_which_tests_finished(gated, tmp_path, monkeypatch, workers):
    """What pytest itself prints, with and without pytest-xdist, whatever -q the project sets (`gated`: for code_tools)."""
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -q\n")
    (tmp_path / "test_some.py").write_text(
        "import time\n\n\ndef test_good():\n    pass\n\n\ndef test_bad():\n    assert False\n\n\n"
        "def test_stuck():\n    time.sleep(600)\n")
    command = f"{sys.executable} -m pytest -q -p no:cacheprovider test_some.py{git_and_checks.PYTEST_VERBOSE}{workers}"

    def until_both_finished(command, folder, timeout, stopped=None, env=None, **options):
        # The limit passes once both are reported, however slow the machine is
        said = tmp_path / "output.txt"
        with said.open("w") as output:
            process = subprocess.Popen(command, shell=True, cwd=folder, env={**os.environ, **(env or {})},
                                       stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.monotonic() + 120
        try:
            # Not line by line: with pytest-xdist a result's line ends only when the next one starts
            while not ("PASSED" in said.read_text() and "FAILED" in said.read_text()):
                assert process.poll() is None and time.monotonic() < deadline, said.read_text()
                time.sleep(0.05)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        raise TimeoutError(said.read_text())
    monkeypatch.setattr(git_and_checks, "run_process", until_both_finished)
    result = git_and_checks._run_tests_in(tmp_path, command, "", limit=5, so_far=True)
    assert result["cut"] and not result["ok"] and result["failing"] == ["test_some.py::test_bad"], result
    assert result["summary"] == "stopped after 5s, so far 1 failed, 1 passed"
