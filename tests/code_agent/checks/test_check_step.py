# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The flow's check of a change: the tests it runs, and which failures count as the change's."""
import json
import shutil
import subprocess

import pytest
from code_tools.checks import impact
from code_tools.state import _tree_state

from tests.support.tool_parts import code, git_and_checks


def test_the_check_counts_only_new_failures(repo):
    class Ctx:
        step = "check"
        outputs = {"route": json.dumps({"route": "task"})}
    before = json.loads(code("baseline")("", Ctx()))
    # Nothing is run before the change: the snapshot is enough
    assert before["route"] == "task" and "run after the change" in before["tests_before_the_change"]
    assert json.loads(code("check")("", Ctx())) == {"passed": True, "summary": "no files changed", "changed": [],
                                                    "verdict": "done"}

    # test_add failed before too (found by running the snapshot in a worktree): only test_new is new
    (repo / "tests/test_more.py").write_text("def test_new():\n    assert False\n")
    verdict = json.loads(code("check")("", Ctx()))
    assert verdict["passed"] is False and verdict["new_failures"] == ["tests/test_more.py::test_new"]
    assert not list(repo.parent.glob("modulus-baseline-*"))
    assert "modulus-baseline" not in subprocess.run(["git", "worktree", "list"], cwd=repo, capture_output=True,
                                                    text=True).stdout

    # A change that leaves the old failure as it was passes
    (repo / "tests/test_more.py").write_text("def test_new():\n    assert True\n")
    assert json.loads(code("check")("", Ctx()))["passed"] is True

    (repo / "tests/test_more.py").unlink()
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a + b\n")
    assert json.loads(code("check")("", Ctx()))["passed"] is True


def test_check_and_baseline_clear_stale_stopped_callback(repo):
    class StoppedCtx:
        outputs = {"rules": json.dumps({"route": "task"})}
        stopped = staticmethod(lambda: True)

    class PlainCtx:
        outputs = {"rules": json.dumps({"route": "task"})}
        step = "check"

    # A prior call with a stopped ctx must not leak into a later call whose ctx has no stopped attr
    code("baseline")("hi", StoppedCtx())
    code("baseline")("hi", PlainCtx())
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a + b\n")
    assert json.loads(code("check")("", PlainCtx()))["passed"] is True


@pytest.mark.parametrize("fails", ["diff", "ls-files"])
def test_a_check_that_cannot_list_the_changed_files_runs_the_whole_suite(repo, monkeypatch, fails):
    from types import SimpleNamespace

    lead = SimpleNamespace(outputs={"lead": "done"}, step="check")
    code("baseline")("break add", lead)
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return 0\n")
    real = git_and_checks.git_names
    monkeypatch.setattr(git_and_checks, "git_names", lambda *args: None if args[0] == fails else real(*args))
    report = json.loads(code("check")("", lead))
    assert "no files changed" not in report["summary"], report
    assert git_and_checks._baseline[git_and_checks.workspace()]["tests_run"]["scope"] == "full"


def test_the_changed_modules_tests_run_first_and_a_failure_there_is_reported_at_once(repo):
    from types import SimpleNamespace

    (repo / "pkg/other.py").write_text("def two():\n    return 2\n")
    (repo / "tests/test_other.py").write_text("from pkg.other import two\n\n\ndef test_two():\n    assert two() == 2\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "other"], cwd=repo, check=True)
    assert code("related_tests")(["pkg/other.py", "tests/test_calc.py", "README.md"]) == \
        ["tests/test_other.py", "tests/test_calc.py"]

    ctx = SimpleNamespace(outputs={"route": '{"route": "task"}', "lead": "done"}, step="check")
    code("baseline")("change two", ctx)
    (repo / "pkg/other.py").write_text("def two():\n    return 3\n")
    report = json.loads(code("check")("", ctx))
    # Only the changed module's tests ran: the bug calc already had isn't in the output
    assert not report["passed"] and report["new_failures"] == ["tests/test_other.py::test_two"]
    assert "the changed modules' tests: tests/test_other.py" in report["summary"]
    assert "test_calc" not in report["output"]


def test_baseline_respects_ctx_stopped(repo, monkeypatch):
    from types import SimpleNamespace

    calls = []
    code_globals = code("baseline").__globals__
    monkeypatch.setitem(code_globals, "_snapshot", lambda: calls.append("_snapshot"))
    monkeypatch.setitem(code_globals, "_test_run", lambda *a, **kw: calls.append("_test_run"))

    ctx = SimpleNamespace(outputs={"route": '{"route": "task"}'}, stopped=lambda: True)
    result = json.loads(code("baseline")("fix something", ctx))

    assert result["tests_before_the_change"] == "cancelled"
    assert calls == []


def test_a_quick_change_is_checked_by_its_modules_tests_alone_when_they_pass(repo):
    from types import SimpleNamespace

    (repo / "pkg/other.py").write_text("def two():\n    return 2\n")
    (repo / "tests/test_other.py").write_text("from pkg.other import two\n\n\ndef test_two():\n    assert two() == 2\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "other"], cwd=repo, check=True)

    quick = SimpleNamespace(outputs={"route": '{"route": "quick"}', "quick": "done"}, step="check_quick")
    code("baseline")("tidy two", quick)
    (repo / "pkg/other.py").write_text("def two():\n    return 1 + 1\n")
    report = json.loads(code("check")("", quick))
    assert report["passed"] and "the whole suite wasn't run" in report["summary"]
    assert "test_calc" not in json.dumps(report)

    # On the lead's route a small change is settled by its own tests too (TEST_SCOPE "auto")
    lead = SimpleNamespace(outputs={"route": '{"route": "task"}', "lead": "done"}, step="check")
    code("baseline")("tidy two again", lead)
    (repo / "pkg/other.py").write_text("def two():\n    return 4 // 2\n")
    assert "the whole suite wasn't run" in json.loads(code("check")("", lead))["summary"]

    # A big change runs the whole suite here, in the folder itself: no merge follows that would
    code("baseline")("rewrite other", lead)
    body = "".join(f"def f{i}():\n    return {i}\n\n\n" for i in range(20))
    (repo / "pkg/other.py").write_text(body + "def two():\n    return 2\n")
    assert "the whole suite wasn't run" not in json.loads(code("check")("", lead))["summary"]


def test_a_test_that_passes_when_run_again_does_not_send_the_change_back(repo):
    from types import SimpleNamespace

    from modulus.core import settings

    # Fails the first time it runs, as a timing-dependent test can on a loaded machine
    mark = repo.parent / "ran_once"
    (repo / "tests/test_timing.py").write_text(
        "from pathlib import Path\n\n\ndef test_timing():\n"
        f"    mark = Path({str(mark)!r})\n"
        "    if not mark.exists():\n        mark.write_text('x')\n        assert False\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "timing"], cwd=repo, check=True)
    settings.set_var("TEST_SCOPE", "full")
    lead = SimpleNamespace(outputs={"route": '{"route": "task"}', "lead": "done"}, step="check")
    code("baseline")("fix add", lead)
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a + b\n")
    report = json.loads(code("check")("", lead))
    assert report["passed"], report
    assert "passed when run again: tests/test_timing.py::test_timing" in report["summary"]
    assert report["new_failures"] == []


def test_only_the_failing_tests_run_on_the_files_from_before_the_change(repo, monkeypatch):
    from types import SimpleNamespace

    from modulus.core import settings

    # test_calc fails before the change and after it: an old failure, settled without a second whole suite
    (repo / "pkg/other.py").write_text("def two():\n    return 2\n")
    (repo / "tests/test_other.py").write_text("from pkg.other import two\n\n\ndef test_two():\n    assert two() == 2\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "other"], cwd=repo, check=True)
    settings.set_var("TEST_SCOPE", "full")
    # Real workers here, as in a project: the failures below are read from what a parallel run prints
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")
    runs = []
    real = git_and_checks._run_tests_in
    monkeypatch.setattr(git_and_checks, "_run_tests_in", lambda folder, command, label=None, **limit:
                        runs.append((folder, command)) or real(folder, command, label, **limit))
    lead = SimpleNamespace(outputs={"route": '{"route": "task"}', "lead": "done"}, step="check")
    code("baseline")("tidy two", lead)
    (repo / "pkg/other.py").write_text("def two():\n    return 1 + 1\n")
    report = json.loads(code("check")("", lead))
    assert report["passed"] and report["new_failures"] == [], report
    on_snapshot = [command for folder, command in runs if folder != repo]
    assert on_snapshot and all("tests/test_calc.py::test_add" in command for command in on_snapshot)

    # A test the change breaks is still a new failure
    code("baseline")("break two", lead)
    (repo / "pkg/other.py").write_text("def two():\n    return 3\n")
    report = json.loads(code("check")("", lead))
    assert not report["passed"] and report["new_failures"] == ["tests/test_other.py::test_two"]


@pytest.mark.parametrize("broken", ["every git command", "git status", "no commit yet"])
def test_a_change_where_git_fails_is_still_tested(repo, broken):
    (repo / "tests/test_old.py").write_text("def test_old():\n    assert False\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "old"], cwd=repo, check=True)
    if broken == "every git command":
        shutil.rmtree(repo / ".git")
        (repo / ".git").write_text("gitdir: /nowhere\n")
    elif broken == "no commit yet":
        shutil.rmtree(repo / ".git")
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    else:
        (repo / ".git/index").write_bytes(b"broken")
    from types import SimpleNamespace

    ctx = SimpleNamespace(outputs={"route": '{"route": "task"}', "lead": "done"}, step="check")
    code("baseline")("fix add", ctx)
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a * b * 7\n")
    (repo / "tests/test_more.py").write_text("def test_more():\n    assert False\n")
    report = json.loads(code("check")("", ctx))
    assert not report["passed"] and "tests/test_more.py::test_more" in report["new_failures"], report
    assert "tests/test_old.py::test_old" not in report["new_failures"], report


def test_files_with_accents_in_their_names_are_seen(repo):
    from types import SimpleNamespace

    (repo / "docs").mkdir()
    (repo / "docs/léeme.md").write_text("hola\n")
    (repo / "tests/test_año.py").write_text("from pkg import calc\n\n\ndef test_x():\n    pass\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "accents"], cwd=repo, check=True)
    lead = SimpleNamespace(outputs={"lead": "done"}, step="check")
    code("baseline")("write docs", lead)
    (repo / "docs/léeme.md").write_text("adiós\n")
    (repo / "docs/qué más.md").write_text("uno\n")
    assert git_and_checks.changed_files_since_baseline() == ["docs/léeme.md", "docs/qué más.md"]
    assert git_and_checks.code_lines_since_baseline() == 0 and git_and_checks._code_change_size() == (0, 0)
    assert "only documentation changed" in json.loads(code("check")("", lead))["summary"]
    graph = impact.affected_tests(repo, ["pkg/calc.py"])
    assert graph is not None and "tests/test_año.py" in graph[0]
    # A new file's content counts, not only that it's there
    before = _tree_state()
    (repo / "docs/qué más.md").write_text("dos\n")
    assert _tree_state() != before


def test_targeted_tests_cache_and_full_suite_skips_already_passed_related_files(repo, monkeypatch):
    (repo / ".gitignore").write_text("__pycache__/\n*.pyc\n")
    ran: list[str] = []
    real_run = git_and_checks._run_tests_in

    def spy_run(folder, command, label=None, **limit):
        ran.append(command)
        return real_run(folder, command, label, **limit)

    monkeypatch.setattr(git_and_checks, "_run_tests_in", spy_run)
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a + b\n")

    # Repeated targeted run on the same tree state hits the cache
    out1 = code("run_tests")(paths=["tests/test_calc.py"])
    out2 = code("run_tests")(paths=["tests/test_calc.py"])
    assert out1 == out2 and len(ran) == 1

    # Full suite with skip_files passes --ignore, succeeds on exit code 5, and preserves test_count
    res = git_and_checks._test_run(skip_files=["tests/test_calc.py"], skipped_count=1)
    assert res["ok"] is True
    assert res["test_count"] == 1
    assert any("--ignore=tests/test_calc.py" in cmd for cmd in ran)


@pytest.mark.parametrize("many", [False, True])
def test_failures_whose_comparison_could_not_finish_are_not_called_new(repo, monkeypatch, many):
    from types import SimpleNamespace

    from modulus.core import settings

    settings.set_var("TEST_SCOPE", "full")
    if many:
        monkeypatch.setattr(git_and_checks, "FLAKY_RERUN", 0)     # too many to run by name: the whole suite runs there
    why = "the tests couldn't finish: no test finished for 12 minutes; still running: tests/test_calc.py::test_add"
    there, real = [], git_and_checks._run_tests_in

    def run(folder, command, label=None, **limit):
        if folder == repo:
            return real(folder, command, label, **limit)
        there.append(command)
        return {"command": command, "ok": False, "code": 124, "unfinished": True, "failing": [], "test_count": None,
                "summary": why, "output": why, "stopped_early": True}
    monkeypatch.setattr(git_and_checks, "_run_tests_in", run)
    lead = SimpleNamespace(outputs={"lead": "done"}, step="check")
    code("baseline")("add a module", lead)
    (repo / "pkg/other.py").write_text("x = 1\n")
    said = code("run_tests")()
    report = json.loads(code("check")("", lead))
    for text in (said, report["summary"]):
        assert "can't be told whether these failed before the change too: tests/test_calc.py::test_add" in text and why in text
    assert "New failures" not in said and "Failing before" not in said
    assert not report["passed"] and report["new_failures"] == [] and report["not_compared"] == ["tests/test_calc.py::test_add"]
    # Once for the request: it would take as long again
    assert len(there) == 1, there


def test_check_does_not_flag_test_weakening_when_related_files_are_skipped(repo, monkeypatch):
    from types import SimpleNamespace

    (repo / ".gitignore").write_text("__pycache__/\n*.pyc\n")
    (repo / "tests/test_other.py").write_text("def test_other():\n    assert True\n")
    subprocess.run(["git", "add", ".gitignore", "tests/test_other.py"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@x", "commit", "-qm", "add other test"],
                   cwd=repo, check=True)
    ctx = SimpleNamespace(step="check", stopped=lambda: False, log=lambda *a, **k: None, outputs={})
    code("baseline")("fix calc", ctx)
    # Simulate a baseline that collected 2 tests (test_calc + test_other)
    code("_baseline")[repo]["test_count"] = 2

    # Make a non-small code change so _quick_check passes but is not trusted, falling back to _test_run(skip_files=...)
    monkeypatch.setattr(git_and_checks, "SMALL_CHANGE_LINES", 1)
    monkeypatch.setattr(git_and_checks, "REVIEW_LINES", 1000)
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    # fix bug\n    return a + b\n")

    report = json.loads(git_and_checks._check("", ctx))
    assert report["passed"] is True
    assert "test_changes" not in report
    assert report["verdict"] == "done"
    assert "related file(s) already passed" in report["summary"]
