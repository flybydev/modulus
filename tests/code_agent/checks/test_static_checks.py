# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The static checks (linter, type checker) on a change: only the findings it brings count, and a check that couldn't finish says so."""
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function
from tests.support.coding_flow import answer_of
from tests.support.fakes import tool_call
from tests.support.git_repos import commit_on_origin, content_on_origin
from tests.support.tool_parts import code, git_and_checks

LINTER = """import pathlib, sys
with open({log!r}, "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
found = 0
for name in sys.argv[1:] or sorted(str(p) for p in pathlib.Path("pkg").glob("*.py")):
    for n, line in enumerate(pathlib.Path(name).read_text().splitlines(), 1):
        for word in ("OLD", "NEW"):
            if word in line:
                print(f"{{name}}:{{n}}:1: F401 {{word}} in {{pathlib.Path(name).resolve()}}")
                found = 1
sys.exit(found)
"""


@pytest.fixture
def lint_runs(tmp_path, monkeypatch):
    """A static check that finds the words OLD and NEW, and names the file's full path. The arguments of its runs."""
    script, log = tmp_path / "lint.py", tmp_path / "lint.log"
    script.write_text(LINTER.format(log=str(log)))
    monkeypatch.setenv("CODE_CHECK_COMMANDS", f"{sys.executable} {script}")
    return lambda: log.read_text().splitlines() if log.exists() else []


def test_static_checks_do_not_run_before_the_agent_nor_on_the_old_files_when_nothing_is_found(gated, repo, lint_runs):
    script, _ = gated
    commit_on_origin(repo, "pkg/old.py", "# OLD\n", "an old finding in a file the change leaves alone")
    at_first_call = []

    def first():
        at_first_call.append(lint_runs())
        return tool_call("write_file", path="pkg/more.py", content="x = 1\n")
    flow = script(code=[first, "Added pkg/more.py"])
    flow.run("@task add more", session_id="s")
    assert content_on_origin(repo, "pkg/more.py") == "x = 1\n"
    assert at_first_call == [[]] and set(lint_runs()) == {"pkg/more.py"}


@pytest.mark.parametrize("where", ["committed", "uncommitted", "untracked"])
def test_findings_from_before_the_change_are_not_blamed_on_it(gated, repo, lint_runs, where):
    """The old finding has moved a line, and its message names the folder the check ran in."""
    script, agents = gated
    if where != "untracked":
        commit_on_origin(repo, "pkg/lib.py", "# OLD\n" if where == "committed" else "", "lib")
    (repo / "pkg/lib.py").write_text("# OLD\n")
    flow = script(code=[tool_call("read_file", path="pkg/lib.py"),
                        tool_call("write_file", path="pkg/lib.py", content="x = 1\n# OLD\n# NEW\n"), "Changed lib",
                        tool_call("write_file", path="pkg/lib.py", content="x = 1\n# OLD\n"), "Took it out"])
    result = flow.run("@task change lib", session_id="s")
    sent_back = agents["code"].llm.messages[3][-1].content
    assert "1 new static check finding(s)" in sent_back and "pkg/lib.py | F401 | NEW in pkg/lib.py" in sent_back
    assert "F401 | OLD" not in sent_back
    assert result.output.startswith("Took it out") and (repo / "pkg/lib.py").read_text() == "x = 1\n# OLD\n"
    # The files from before the change were checked once, for both rounds
    assert lint_runs().count("") == 1


def test_findings_that_cannot_be_compared_send_the_change_back_and_say_so(gated, repo, lint_runs, monkeypatch):
    script, agents = gated
    commit_on_origin(repo, "pkg/lib.py", "# OLD\n", "lib")
    real, tried = git_and_checks._static_checks_at, []
    monkeypatch.setattr(git_and_checks, "_static_checks_at", lambda commit: tried.append(commit) or (
        None if len(tried) == 1 else real(commit)))
    flow = script(code=[tool_call("read_file", path="pkg/lib.py"),
                        tool_call("write_file", path="pkg/lib.py", content="x = 1\n# OLD\n"), "Changed lib", "It was there"])
    flow.run("@task change lib", session_id="s")
    assert "it can't be told which were there before the change" in agents["code"].llm.messages[2 + 1][-1].content
    # Not remembered: the next check looks again, and finds that it's an old one
    assert len(tried) == 2 and content_on_origin(repo, "pkg/lib.py") == "x = 1\n# OLD\n"


def test_an_old_finding_is_not_called_new_when_the_check_ran_out_of_time_on_the_old_files(gated, repo, lint_runs,
                                                                                         monkeypatch):
    script, agents = gated
    commit_on_origin(repo, "pkg/lib.py", "# OLD\n", "lib")
    lint, real, before = os.environ["CODE_CHECK_COMMANDS"], git_and_checks.run_process, []

    def run(command, *args, **kwargs):
        if command == lint:     # without file names: on the whole of the files from before the change
            before.append(command)
            if len(before) <= 2:
                raise TimeoutError("")
        return real(command, *args, **kwargs)
    monkeypatch.setattr(git_and_checks, "run_process", run)
    flow = script(code=[tool_call("read_file", path="pkg/lib.py"),
                        tool_call("write_file", path="pkg/lib.py", content="x = 1\n# OLD\n"), "Changed lib", "It was there"])
    flow.run("@task change lib", session_id="s")
    sent_back = agents["code"].llm.messages[3][-1].content
    assert "1 static check finding(s); it can't be told which were there before the change" in sent_back
    assert "didn't finish in 120s" in sent_back and "new static check finding" not in sent_back
    # Not remembered: the next check looks again, and finds that it's an old one
    assert len(before) == 3 and content_on_origin(repo, "pkg/lib.py") == "x = 1\n# OLD\n"


def test_in_the_persons_folder_old_findings_are_read_before_the_change(repo, tmp_path, monkeypatch):
    """A checkout of the snapshot lacks files git ignores, which the check may need to find anything."""
    lint = tmp_path / "lint.py"
    lint.write_text("import pathlib, sys\nif pathlib.Path('installed').exists():\n"
                    "    print('pkg/calc.py:1:1: F401 old')\n    sys.exit(1)\n")
    monkeypatch.setenv("CODE_CHECK_COMMANDS", f"{sys.executable} {lint}")
    commit_on_origin(repo, ".gitignore", "installed\n", "ignore it")
    (repo / "installed").write_text("")
    ctx = SimpleNamespace(outputs={"route": '{"route": "task"}'}, step="check")
    load_function(f"{HOME_TEMPLATE}/functions/code.baseline")("fix add", ctx)
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a + b\n")
    report = json.loads(load_function(f"{HOME_TEMPLATE}/functions/code.check")("", ctx))
    assert report["passed"], report


def test_static_check_new_finding_sends_lead_back_and_ignores_moved_baseline_finding(code_flow, repo, monkeypatch):
    # A small fake linter that flags any line containing "UNUSED" as F401
    linter = repo / "fake_lint.py"
    linter.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib, sys\n"
        "targets = sys.argv[1:] or [str(p) for p in pathlib.Path('pkg').glob('*.py')]\n"
        "found = False\n"
        "for t in targets:\n"
        "    for i, line in enumerate(pathlib.Path(t).read_text().splitlines(), 1):\n"
        "        if 'UNUSED_OLD' in line:\n"
        "            print(f'{t}:{i}:1: F401 `old` imported but unused')\n"
        "            found = True\n"
        "        if 'UNUSED_NEW' in line:\n"
        "            print(f'{t}:{i}:1: F401 `new` imported but unused')\n"
        "            found = True\n"
        "sys.exit(1 if found else 0)\n"
    )
    linter.chmod(0o755)
    (repo / "pkg" / "calc.py").write_text("# UNUSED_OLD\ndef add(a, b):\n    return a - b\n")
    subprocess.run(["git", "add", "fake_lint.py", "pkg/calc.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add fake linter and pre-existing finding"], cwd=repo, check=True)
    monkeypatch.setenv("CODE_CHECK_COMMANDS", f"{sys.executable} {linter}")

    script, agents = code_flow
    flow = script(
        code=[
            # Move UNUSED_OLD down a line (should NOT count as new) and introduce UNUSED_NEW (SHOULD fail)
            tool_call("read_file", path="pkg/calc.py"),
            tool_call("edit_file", path="pkg/calc.py",
                      old="# UNUSED_OLD\ndef add(a, b):\n    return a - b\n",
                      new="\n# UNUSED_OLD\n# UNUSED_NEW\ndef add(a, b):\n    return a + b\n"),
            "Fixed add",
            # Second round: remove UNUSED_NEW, keep moved UNUSED_OLD -> should pass
            tool_call("edit_file", path="pkg/calc.py",
                      old="\n# UNUSED_OLD\n# UNUSED_NEW\ndef add(a, b):\n    return a + b\n",
                      new="\n# UNUSED_OLD\ndef add(a, b):\n    return a + b\n"),
            "Removed unused import",
        ],
    )
    assert answer_of(flow.run("@task fix add", session_id="s")) == "Removed unused import"
    feedback = agents["code"].llm.messages[3][-1].content
    assert "pkg/calc.py | F401 | `new` imported but unused" in feedback
    assert "pkg/calc.py | F401 | `old` imported but unused" not in feedback


def test_static_check_missing_tool_is_skipped_with_note(code_flow, repo, monkeypatch):
    monkeypatch.setenv("CODE_CHECK_COMMANDS", "nonexistent_linter_xyz check")
    script, _ = code_flow
    flow = script(
        code=[
            tool_call("read_file", path="pkg/calc.py"),
            tool_call("edit_file", path="pkg/calc.py", old="return a - b", new="return a + b"),
            "Fixed add",
        ],
    )
    result = flow.run("@task fix add", session_id="s")
    assert answer_of(result) == "Fixed add"
    check_step = next(s for s in result.trace if s["step"] == "check")
    assert "nonexistent_linter_xyz not installed (skipped)" in check_step["output"]


def test_pyright_from_a_virtualenv_is_told_its_python(repo, monkeypatch):
    # The merge's re-check runs in a copy of the tree in a temporary folder: without the interpreter, pyright finds
    # no virtualenv there and every third-party import reads as unresolved
    monkeypatch.delenv("CODE_CHECK_COMMANDS", raising=False)
    (repo / "pyrightconfig.json").write_text("{}")
    bin_dir = repo / ".venv/bin"
    bin_dir.mkdir(parents=True)
    for name in ("pyright", "python"):
        (bin_dir / name).write_text("#!/bin/sh\n")
        (bin_dir / name).chmod(0o755)

    commands, _ = git_and_checks.check_commands()
    [pyright] = [c for c in commands if "pyright" in c]
    assert pyright == f"{bin_dir / 'pyright'} --pythonpath {bin_dir / 'python'}"


def test_static_checks_run_in_parallel_and_cache_per_tree_state(repo, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(git_and_checks, "check_commands", lambda: (["check_a", "check_b"], []))

    def fake_run(cmd, cwd, timeout, stop=None):
        calls.append(cmd)
        return 0, f"ok {cmd}"

    monkeypatch.setattr(git_and_checks, "run_process", fake_run)
    first = git_and_checks._run_static_checks(["pkg/calc.py"])
    assert first["commands"] == ["check_a pkg/calc.py", "check_b pkg/calc.py"]
    assert len(calls) == 2

    # Same tree state: cached, no new subprocesses
    second = git_and_checks._run_static_checks(["pkg/calc.py"])
    assert second == first and len(calls) == 2

    # Modifying a file changes tree state and invalidates the cache
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a + b\n")
    git_and_checks._run_static_checks(["pkg/calc.py"])
    assert len(calls) == 4


def test_a_static_check_that_runs_out_of_time_before_and_after_the_change_is_no_pass_and_no_finding(repo, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(git_and_checks, "check_commands", lambda: (["slow_check"], []))
    ran, real = [], git_and_checks.run_process

    def run(command, *args, **kwargs):
        if not command.startswith("slow_check"):
            return real(command, *args, **kwargs)
        ran.append(command)
        raise TimeoutError("")
    monkeypatch.setattr(git_and_checks, "run_process", run)
    lead = SimpleNamespace(outputs={"lead": "done"}, step="check")
    code("baseline")("fix add", lead)
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a + b\n")
    ran.clear()
    for _ in range(2):      # and it isn't kept as the result for these files
        report = json.loads(code("check")("", lead))
        assert not report["passed"] and report["new_failures"] == [], report
        assert "can't be told whether the static checks pass: slow_check didn't finish" in report["summary"]
    assert ran == ["slow_check pkg/calc.py"] * 4


def test_a_finding_is_not_called_new_when_the_check_did_not_finish_before_the_change(repo, monkeypatch):
    """In the person's folder, where the old files are checked before the change and can't be later."""
    from types import SimpleNamespace

    monkeypatch.setattr(git_and_checks, "check_commands", lambda: (["slow_check"], []))
    real = git_and_checks.run_process

    def run(command, *args, **kwargs):
        if command == "slow_check":
            raise TimeoutError("")
        if command.startswith("slow_check"):
            return 1, "pkg/calc.py:1:1: F401 unused"
        return real(command, *args, **kwargs)
    monkeypatch.setattr(git_and_checks, "run_process", run)
    lead = SimpleNamespace(outputs={"lead": "done"}, step="check")
    code("baseline")("fix add", lead)
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a + b\n")
    report = json.loads(code("check")("", lead))
    assert not report["passed"] and report["summary"].startswith(
        "1 static check finding(s); it can't be told which were there before the change (on the files from before it, "
        "slow_check didn't finish"), report
