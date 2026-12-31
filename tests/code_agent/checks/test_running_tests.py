# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
run_tests and the project's test command: which Python and options it uses, part of a suite, the code from before a change, and
runs that end early, which are neither a pass nor a failure.
"""
import json
import os
import signal
import subprocess
import sys
import time

import pytest

from tests.support.coding_flow import BIG, FAILING_TEST, GUARD, LARGE, change, full_runs, noted_test_runs
from tests.support.git_repos import commit_on_origin, content_on_origin
from tests.support.tool_parts import code, git_and_checks


def test_times_read_as_minutes_and_seconds():
    from modulus.terminal import duration
    assert [duration(s) for s in (0, 59, 65, 3725)] == ["0s", "59s", "1m 5s", "1h 2m"]


def test_failures_are_read_from_other_test_runners_too():
    failures = code("failures")
    assert failures("--- FAIL: TestParse (0.00s)\n    --- FAIL: TestParse/empty (0.00s)\nFAIL\tex/parse\t0.1s") == \
        ["TestParse", "TestParse/empty"]
    assert failures("test parser::tests::empty ... FAILED\ntest parser::tests::ok ... ok") == ["parser::tests::empty"]
    assert failures("  ● Parser › handles empty input\n\n    expect(received)") == ["Parser › handles empty input"]
    assert failures(" FAIL  src/parse.test.ts > parse > empty") == ["src/parse.test.ts > parse > empty"]
    assert failures("FAILED tests/test_a.py::test_x - assert 1 == 2") == ["tests/test_a.py::test_x"]


def test_run_tests_can_run_part_of_the_suite(repo):
    (repo / "pkg/other.py").write_text("def two():\n    return 2\n")
    (repo / "tests/test_other.py").write_text("from pkg.other import two\n\n\ndef test_two():\n    assert two() == 2\n")
    only_other = code("run_tests")(paths=["tests/test_other.py"])
    assert "1 passed" in only_other and "test_calc" not in only_other
    by_name = code("run_tests")(keyword="add")
    assert "1 failed" in by_name and "test_add" in by_name
    with pytest.raises(ValueError):
        code("run_tests")(paths=["../outside"])
    # Without a git snapshot from the baseline, "changed" says what it needs instead of running everything
    assert "snapshot" in code("run_tests")(changed=True)


def _start_request():
    from types import SimpleNamespace

    code("baseline")("fix add", SimpleNamespace(outputs={"route": '{"route": "task"}'}, step="baseline"))


def test_run_tests_before_change_says_which_new_tests_fail_on_the_old_code(repo):
    _start_request()
    fixed = "def add(a, b):\n    return a + b\n"
    (repo / "pkg/calc.py").write_text(fixed)
    new_test = ("from pkg.calc import add\n\n\ndef test_adds():\n    assert add(2, 3) == 5\n\n\n"
                "def test_zero():\n    assert add(0, 0) == 0\n")
    (repo / "tests/test_new.py").write_text(new_test)
    assert "2 passed" in code("run_tests")(paths=["tests/test_new.py"])

    before = code("run_tests")(paths=["tests/test_new.py"], before_change=True)
    assert "1 failed, 1 passed" in before
    assert "Failing before the change: tests/test_new.py::test_adds\n" in before

    # One test by name, and one that passes either way
    only = code("run_tests")(paths=["tests/test_new.py::test_zero"], before_change=True)
    assert "1 passed" in only and "None of these tests fail before the change" in only

    # The workspace keeps the change, and the temporary worktree is gone
    assert (repo / "pkg/calc.py").read_text() == fixed and (repo / "tests/test_new.py").read_text() == new_test
    listed = subprocess.run(["git", "worktree", "list"], cwd=repo, capture_output=True, text=True, check=True).stdout
    assert len(listed.splitlines()) == 1


def test_run_tests_before_change_copies_only_the_tests_of_a_folder(repo):
    _start_request()
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a + b\n")
    (repo / "tests/conftest.py").write_text("import pytest\n\n\n@pytest.fixture\ndef five():\n    return 5\n")
    (repo / "tests/test_new.py").write_text(
        "from pkg.calc import add\n\n\ndef test_five(five):\n    assert add(2, 3) == five\n")

    # The file alone: the fixture it needs is new too, and the result says so
    alone = code("run_tests")(paths=["tests/test_new.py"], before_change=True)
    assert "Changed test support files" in alone and "tests/conftest.py" in alone

    # Every test file under the folder, and none of the changed code beside them
    whole = code("run_tests")(paths=["."], keyword="five", before_change=True)
    assert "Failing before the change: tests/test_new.py::test_five\n" in whole
    assert "fixture 'five' not found" not in whole and "Changed test support files" not in whole


def test_run_tests_before_change_tells_a_test_that_cannot_load_from_one_that_fails(repo):
    _start_request()
    (repo / "pkg/added.py").write_text("def three():\n    return 3\n")
    (repo / "tests/test_added.py").write_text(
        "from pkg.added import three\n\n\ndef test_three():\n    assert three() == 3\n")
    before = code("run_tests")(paths=["tests/test_added.py"], before_change=True)
    assert "Couldn't be loaded before the change (see why below): tests/test_added.py\n" in before
    assert "pkg.added" in before and "Failing before the change" not in before


def test_run_tests_before_change_works_in_a_folder_inside_the_repository(repo, monkeypatch):
    app = repo / "app"
    (app / "tests").mkdir(parents=True)
    (app / "pyproject.toml").write_text('[tool.pytest.ini_options]\npythonpath = ["."]\n')
    (app / "price.py").write_text("def total(a, b):\n    return a - b\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "app"], cwd=repo, check=True)
    monkeypatch.setenv("CODE_WORKSPACE", str(app))
    _start_request()
    (app / "price.py").write_text("def total(a, b):\n    return a + b\n")
    (app / "tests/test_price.py").write_text(
        "from price import total\n\n\ndef test_total():\n    assert total(1, 2) == 3\n\n\n"
        "def test_nothing():\n    assert total(0, 0) == 0\n")
    before = code("run_tests")(paths=["tests/test_price.py"], before_change=True)
    assert "Failing before the change: tests/test_price.py::test_total\n" in before and "1 passed" in before


def test_run_tests_before_change_names_untracked_files_that_already_have_the_change(repo):
    (repo / "pkg/draft.py").write_text("def two():\n    return 1\n")
    (repo / "pkg/untouched.py").write_text("def one():\n    return 1\n")
    _start_request()
    (repo / "tests/test_draft.py").write_text(
        "from pkg.draft import two\nfrom pkg.untouched import one\n\n\ndef test_two():\n    assert two() == one() + 1\n")
    # Nothing untracked edited yet: the result can be relied on
    before = code("run_tests")(paths=["tests/test_draft.py"], before_change=True)
    assert "Failing before the change: tests/test_draft.py::test_two\n" in before
    assert "Not tracked by git" not in before

    # Git has no copy of the draft from before the edit, so passing proves nothing, and the result says so
    (repo / "pkg/draft.py").write_text("def two():\n    return 2\n")
    after = code("run_tests")(paths=["tests/test_draft.py"], before_change=True)
    assert "1 passed" in after and "None of these tests fail" not in after
    assert "doesn't show they pass without the change" in after
    assert "changed during this request, so used here as they are now: pkg/draft.py\n" in after


def test_run_tests_before_change_says_what_it_needs(repo):
    run_tests = code("run_tests")
    assert "no git snapshot" in run_tests(paths=["tests/test_calc.py"], before_change=True)
    _start_request()
    assert "in paths" in run_tests(before_change=True)
    assert "isn't a test file" in run_tests(paths=["pkg/calc.py"], before_change=True)
    assert "doesn't exist" in run_tests(paths=["tests/test_gone.py"], before_change=True)
    with pytest.raises(ValueError, match="outside the workspace"):
        run_tests(paths=["../outside"], before_change=True)


def test_run_tests_handles_slow_marker(repo):
    from types import SimpleNamespace

    (repo / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["."]\nmarkers = ["slow: slow tests"]\n'
    )
    (repo / "pkg/slow_mod.py").write_text("def val():\n    return 1\n")
    (repo / "tests/test_slow_mod.py").write_text(
        "import pytest\nfrom pkg.slow_mod import val\n\n"
        "@pytest.mark.slow\ndef test_slow_only():\n    assert val() == 1\n"
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "slow"], cwd=repo, check=True)

    # Explicit paths run @pytest.mark.slow tests
    explicit = code("run_tests")(paths=["tests/test_slow_mod.py"])
    assert "1 passed" in explicit
    assert "slow tests skipped" not in explicit

    # changed=True skips @pytest.mark.slow tests cleanly even when all tests in the file are slow
    ctx = SimpleNamespace(outputs={"route": '{"route": "task"}', "lead": "done"}, step="check")
    code("baseline")("change slow_mod", ctx)
    (repo / "pkg/slow_mod.py").write_text("def val():\n    return 2\n")
    changed_out = code("run_tests")(changed=True)
    assert "1 slow tests skipped; run_tests with no arguments runs them" in changed_out
    assert "failed (exit code 5)" not in changed_out


def test_test_command_falls_back_to_origin_workspace_venv(repo, tmp_path, monkeypatch):
    from modulus.core.resources.agent import ORIGIN_WORKSPACE

    (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\n")
    origin = tmp_path / "origin"
    venv_python = origin / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("#!/bin/sh\n")

    monkeypatch.delenv("CODE_TEST_COMMAND", raising=False)
    test_cmd = code("test_command")
    token = ORIGIN_WORKSPACE.set(str(origin))
    try:
        # Without pytest installed in the venv, it must not be selected
        cmd_without_pytest = test_cmd()
        assert str(venv_python) not in (cmd_without_pytest or "")

        (venv_python.parent / "pytest").write_text("#!/bin/sh\n")
        cmd = test_cmd()
    finally:
        ORIGIN_WORKSPACE.reset(token)

    assert cmd is not None
    assert str(venv_python) in cmd
    assert "-m pytest" in cmd


def test_run_tests_in_shadows_origin_src_layout(repo, tmp_path, monkeypatch):
    # Simulate an origin checkout with src/mypkg on PYTHONPATH, and a worktree with a modified src/mypkg
    origin_src = tmp_path / "origin" / "src"
    (origin_src / "mypkg").mkdir(parents=True)
    (origin_src / "mypkg" / "__init__.py").write_text("VALUE = 'origin'\n")

    (repo / "src" / "mypkg").mkdir(parents=True)
    (repo / "src" / "mypkg" / "__init__.py").write_text("VALUE = 'worktree'\n")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_pkg.py").write_text("import mypkg\ndef test_val():\n    assert mypkg.VALUE == 'worktree'\n")

    monkeypatch.setenv("PYTHONPATH", str(origin_src))
    code("_step_stopped").clear()
    run_in = code("_run_tests_in")
    result = run_in(repo, f"{sys.executable} -m pytest tests/test_pkg.py -q -p no:cacheprovider")
    assert result["ok"], result["output"]


def test_a_project_with_only_loose_test_files_runs_pytest(tmp_path, monkeypatch):
    from modulus.core.resources.agent import WORKSPACE_OVERRIDE

    (tmp_path / "app.py").write_text("def greet(n):\n    return f'Hello, {n}!'\n")
    (tmp_path / "test_app.py").write_text("from app import greet\n\n\ndef test_greet():\n    assert greet('a') == 'Hello, a!'\n")
    token = WORKSPACE_OVERRIDE.set(str(tmp_path))
    try:
        command = code("test_command")()
    finally:
        WORKSPACE_OVERRIDE.reset(token)
    assert command and "pytest" in command


def test_the_whole_suite_runs_on_every_core_when_the_project_has_pytest_xdist(repo, monkeypatch):
    probes = []

    def fake_run(args, timeout):
        probes.append(args)
        return (0 if "with-xdist" in args[0] else 4), ""
    monkeypatch.setattr(git_and_checks, "_run", fake_run)
    monkeypatch.setattr(git_and_checks, "_xdist", {})
    assert git_and_checks._parallel("/p/with-xdist/python -m pytest -q") == " -n auto"
    assert git_and_checks._parallel("/p/with-xdist/python -m pytest -q") == " -n auto" and len(probes) == 1  # asked once
    assert probes[0][-3:] == ["-p", "xdist", "--version"]
    assert git_and_checks._parallel("/p/plain/python -m pytest -q") == ""
    assert git_and_checks._parallel("npm test") == "" and git_and_checks._parallel("/p/with-xdist/python -m pytest -n 4") == ""
    monkeypatch.setattr(git_and_checks, "_var", lambda name, **kw: "off" if name == "TEST_PARALLEL" else None)
    assert git_and_checks._parallel("/p/with-xdist/python -m pytest -q") == ""


def test_only_runs_that_have_to_finish_are_without_a_time_limit(repo, monkeypatch):
    limits, real = [], git_and_checks._run_tests_in

    def spy(folder, command, label=None, limit=None, so_far=False):
        limits.append(limit)
        return real(folder, command, label, limit, so_far)
    monkeypatch.setattr(git_and_checks, "_run_tests_in", spy)
    code("run_tests")(paths=["tests/test_calc.py"])
    assert limits == [git_and_checks.TEST_TIMEOUT]
    # The whole suite, and the rerun of what failed in it
    limits.clear()
    code("run_tests")()
    assert len(limits) >= 2 and set(limits) == {None}


# Runs that end early, at a time limit or without naming a failure: they're neither a pass nor a failure.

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
