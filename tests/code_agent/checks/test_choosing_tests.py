# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The choice between a change's own tests and the whole suite (code_tools/checks/choosing_tests.py)."""
import json
import subprocess

import pytest
from code_tools.checks import impact

from tests.support.tool_parts import code, git_and_checks


def test_a_module_most_tests_import_skips_the_pre_run_of_its_tests(repo, monkeypatch):
    from types import SimpleNamespace

    from modulus.core import settings

    for i in range(3):
        (repo / f"tests/test_uses_{i}.py").write_text(f"from pkg.calc import add\n\n\ndef test_{i}():\n    assert add\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "uses"], cwd=repo, check=True)
    monkeypatch.setattr(impact, "RELATED_MAX", 2)
    settings.set_var("TEST_SCOPE", "auto")
    runs = []
    real = git_and_checks._run_tests_in
    monkeypatch.setattr(git_and_checks, "_run_tests_in", lambda folder, command, label=None: runs.append(command)
                        or real(folder, command, label))
    lead = SimpleNamespace(outputs={"route": '{"route": "task"}', "lead": "done"}, step="check")
    code("baseline")("fix add", lead)
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a + b\n")
    json.loads(code("check")("", lead))
    # Straight to the whole suite: no run limited to the capped selection first
    assert runs and not any("tests/test_uses" in command for command in runs)


@pytest.mark.parametrize("scope, settled", [("full", False), ("related", True)])
def test_test_scope_decides_between_related_tests_and_the_whole_suite(repo, scope, settled):
    from types import SimpleNamespace

    from modulus.core import settings

    (repo / "pkg/other.py").write_text("def two():\n    return 2\n")
    (repo / "tests/test_other.py").write_text("from pkg.other import two\n\n\ndef test_two():\n    assert two() == 2\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "other"], cwd=repo, check=True)
    settings.set_var("TEST_SCOPE", scope)          # as /tests sets it for a chat
    quick = SimpleNamespace(outputs={"route": '{"route": "quick"}', "quick": "done"}, step="check_quick")
    code("baseline")("tidy two", quick)
    (repo / "pkg/other.py").write_text("def two():\n    return 1 + 1\n")
    report = json.loads(code("check")("", quick))
    assert report["passed"] and ("the whole suite wasn't run" in report["summary"]) is settled


def test_a_small_change_no_test_imports_runs_the_whole_suite(repo):
    from types import SimpleNamespace

    from modulus.core import settings

    (repo / "pkg/other.py").write_text("def two():\n    return 2\n")
    (repo / "pkg/wrap.py").write_text("from pkg.other import two\n\n\ndef four():\n    return two() * 2\n")
    (repo / "pkg/unused.py").write_text("def three():\n    return 3\n")
    (repo / "tests/test_wrap.py").write_text("from pkg.wrap import four\n\n\ndef test_four():\n    assert four() == 4\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "more"], cwd=repo, check=True)
    settings.set_var("TEST_SCOPE", "auto")
    quick = SimpleNamespace(outputs={"route": '{"route": "quick"}', "quick": "done"}, step="check_quick")
    # other.py has no test of its own, but test_wrap reaches it through wrap.py: that settles a small change
    code("baseline")("tidy two", quick)
    (repo / "pkg/other.py").write_text("def two():\n    return 1 + 1\n")
    report = json.loads(code("check")("", quick))
    assert report["passed"] and "tests/test_wrap.py" in report["summary"]
    assert "the whole suite wasn't run" in report["summary"]
    # Nothing imports unused.py, so passing tests say nothing about it: the whole suite runs
    code("baseline")("tidy three", quick)
    (repo / "pkg/unused.py").write_text("def three():\n    return 1 + 2\n")
    assert "the whole suite wasn't run" not in json.loads(code("check")("", quick))["summary"]


def test_named_tests_finds_parent_package_test_file(repo):
    (repo / "pkg/sub").mkdir(parents=True)
    (repo / "pkg/sub/engine.py").write_text("x = 1\n")
    (repo / "tests/test_sub.py").write_text("def test_ok():\n    assert True\n")
    assert "tests/test_sub.py" in git_and_checks._named_tests(["pkg/sub/engine.py"])


def test_named_tests_finds_a_module_s_tests_in_any_folder_and_the_mirrored_one_first(repo):
    tests = ["tests/api/test_engine.py", "tests/test_engine.py", "tests/core/flow/test_engine.py", "tests/core/test_engine.py",
             "tests/core/flow/test_flow.py", "tests/core/flow/test_other.py"]
    for name in tests:
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("def test_ok():\n    assert True\n")
    assert git_and_checks._named_tests(["pkg/core/flow/engine.py"]) == [
        "tests/core/flow/test_engine.py", "tests/core/test_engine.py", "tests/test_engine.py", "tests/api/test_engine.py",
        "tests/core/flow/test_flow.py"]
    # The nearest differs by module, and a changed test file is only itself
    assert git_and_checks._named_tests(["pkg/api/engine.py"])[0] == "tests/api/test_engine.py"
    assert git_and_checks._named_tests(["tests/core/test_engine.py"]) == ["tests/core/test_engine.py"]
