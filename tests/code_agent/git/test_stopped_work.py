# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Work that stopped before it was merged, because its rounds or the merge's time ran out: it is kept, the checkout stays as it
was, and a later request carries on from it.
"""
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function
from modulus.core.process import is_pid_alive
from modulus.core.resources.agent import WORKSPACE_OVERRIDE
from modulus.core.resources.flow import FlowError
from modulus.core.resources.human import asking
from modulus.core.runs import RunStore
from tests.support.coding_flow import (
    BIG,
    FAILING_ROUNDS,
    FAILING_TEST,
    LARGE,
    RISKY_FILES,
    change,
    full_runs,
    noted_test_runs,
    request_change,
    write_in_worktree,
)
from tests.support.fakes import tool_call
from tests.support.git_repos import content_on_origin, flow_branches, git
from tests.support.tool_parts import git_and_checks


def test_when_the_rounds_run_out_the_person_can_leave_known_issues(gated, repo):
    script, _ = gated
    asked = []

    def person(question, choices):
        asked.append((question, choices))
        return "leave them as known issues and carry on"
    with asking(person):
        result = script(code=FAILING_ROUNDS, code_commit=["Add a test"]).run("@task add a test", session_id="s")
    assert len(asked) == 1 and "tests/test_x.py::test_broken" in asked[0][0]
    assert content_on_origin(repo, "tests/test_x.py") == FAILING_TEST
    assert "known issues" in result.output and "tests/test_x.py::test_broken" in result.output


def test_when_the_rounds_run_out_the_person_can_keep_going(gated, repo):
    script, agents = gated
    flow = script(code=[*FAILING_ROUNDS, tool_call("write_file", path="tests/test_x.py", content="def test_fixed():\n    assert True\n"),
                        "Fixed it"])
    with asking(lambda q, c: "the assertion is the wrong way round"):
        result = flow.run("@task add a test", session_id="s")
    assert "test_fixed" in (content_on_origin(repo, "tests/test_x.py") or ""), result.output
    assert any("the wrong way round" in str(m) for m in agents["code"].llm.messages[-1])


@pytest.mark.parametrize("answer, verdict", [
    ("stop here", "stopped"), ("Stop", "stopped"), ("no", "stopped"), ("", "stopped"),
    ("no, fix the import", "continue")])
def test_which_answers_stop_when_the_rounds_run_out(repo, monkeypatch, answer, verdict):
    monkeypatch.chdir(repo)
    more = []
    ctx = SimpleNamespace(outputs={"lead": "Added a test"}, more_rounds=lambda: more.append(1), emit=lambda e: None)
    give_up = load_function(f"{HOME_TEMPLATE}/functions/code.give_up")
    with asking(lambda q, c: answer):
        said = json.loads(give_up(json.dumps({"summary": "1 failed", "new_failures": ["tests/test_x.py::test_broken"]}), ctx))
    assert said["verdict"] == verdict and bool(more) is (verdict == "continue")


def test_the_next_requests_carry_on_from_work_that_stopped_when_the_rounds_ran_out(gated, repo, tmp_path):
    script, agents = gated
    store = RunStore(tmp_path, "code")
    with asking(lambda q, c: "stop here"):
        stopped = request_change(script(code=FAILING_ROUNDS), store, "r1", "@task add a test")
    [branch] = flow_branches(repo)
    assert branch in stopped.output and content_on_origin(repo, "tests/test_x.py") is None
    seen, events = [], []

    # A question sees the work and keeps it
    def answer():
        seen.append((Path(WORKSPACE_OVERRIDE.get()) / "tests" / "test_x.py").is_file())
        return "You added a test"
    request_change(script(code_ask=[answer]), store, "asked", "@ask what did you change?")
    assert seen == [True] and flow_branches(repo) == [branch]
    assert store.get("asked").data["kept_branch"]["branch"] == branch
    seen.clear()

    def look():
        seen.append(git(WORKSPACE_OVERRIDE.get(), "branch", "--show-current"))
        return "Nothing to change"
    # It changes nothing, but the failing work it carries was never merged and must not slip through now
    request_change(script(code=[look, "Still nothing", "Still nothing"]), store, "r2", "@task what now?",
             on_event=events.append)
    assert seen == [branch] and flow_branches(repo) == [branch]
    assert content_on_origin(repo, "tests/test_x.py") is None
    assert any(e["event"] == "warning" and branch in e["text"] for e in events)

    # Another conversation starts from the origin branch
    seen.clear()
    request_change(script(code=[look]), store, "r3", "@task hello", session="other")
    assert seen != [branch]

    fixed = tool_call("write_file", path="tests/test_x.py", content="def test_fixed():\n    assert True\n")
    read = tool_call("read_file", path="tests/test_x.py")
    request_change(script(code=[read, fixed, "Fixed it"]), store, "r4", "@task fix the test")
    assert "test_fixed" in (content_on_origin(repo, "tests/test_x.py") or "")
    assert flow_branches(repo) == []


@pytest.mark.parametrize("replies", [
    ["Nothing to change", "Still nothing", "Still nothing"],
    [tool_call("write_file", path="pkg/other.py", content="x = 1\n"), "Added a file", "Done", "Done"],
])
def test_uncommitted_work_of_a_killed_request_is_checked_before_it_is_merged(gated, repo, tmp_path, replies):
    script, _ = gated
    store = RunStore(tmp_path, "code")
    kept = tmp_path / "kept"
    git(repo, "worktree", "add", "-q", "-b", "modulus/coding-dead", str(kept))
    (kept / "tests" / "test_x.py").write_text(FAILING_TEST)
    killed = store.create("killed", "chat", "@task add a test", "s")
    killed.data.update(pid=2 ** 22 + 1, worktree={
        "path": str(kept), "branch": "modulus/coding-dead", "repo_root": git(repo, "rev-parse", "--show-toplevel"),
        "origin_branch": git(repo, "branch", "--show-current")})
    killed.save()
    before = git(repo, "rev-parse", "HEAD")
    result = request_change(script(code=replies), store, "next", "@task carry on")
    assert git(repo, "rev-parse", "HEAD") == before, result.output
    assert "tests/test_x.py::test_broken" in result.output
    # Still there for the request after this one
    assert git(repo, "show", "modulus/coding-dead:tests/test_x.py") == FAILING_TEST.strip()


def test_work_a_stopped_run_committed_as_leftovers_is_merged_with_the_commit_steps_message(gated, repo):
    from modulus.core.git.worktree import LEFTOVER_MESSAGE

    def stopped_then_resumed():
        # The run stopped after its change, and its worktree committed the leftover work as it closed
        write_in_worktree({"pkg/more.py": "def g():\n    return 2\n"})
        root = Path(WORKSPACE_OVERRIDE.get() or "")
        git(root, "add", "-A")
        git(root, "commit", "-qm", f"{LEFTOVER_MESSAGE} abc123")
        return "Added g"

    script, agents = gated
    result = script(code=[stopped_then_resumed],
                    code_review=['{"verdict": "approved", "problems": [], "checked": "the diff and its tests"}'],
                    code_commit=["Add g, which returns 2"]).run("@task add g", session_id="s")
    assert content_on_origin(repo, "pkg/more.py") == "def g():\n    return 2\n", result.output
    log = git(repo, "log", "--format=%s", "-3")
    assert "Add g, which returns 2" in log and LEFTOVER_MESSAGE not in log, log
    # Checked and committed once: putting the work back in the working tree didn't send it round again
    assert len(agents["code_commit"].llm.messages) == 1


# A merge that runs out of time: the checkout stays as it was, and the work is kept for a later request.

def test_the_merge_has_time_for_a_run_without_the_persons_files_and_one_with_them(gated, healthy, monkeypatch):
    script, _ = gated
    (healthy / "pkg" / "mine.py").write_text("x = 1\n")            # the person's, uncommitted
    runs = noted_test_runs(monkeypatch)

    class EachRunTakesItsWholeLimit(git_and_checks.PausableClock):
        def elapsed(self):
            return len(full_runs(runs)) * git_and_checks.TEST_TIMEOUT
    monkeypatch.setattr(git_and_checks, "PausableClock", EachRunTakesItsWholeLimit)
    needs_it = "def test_uses():\n    from pkg.mine import x\n    assert x == 1\n"
    result = change(script, {**LARGE, "tests/test_uses.py": needs_it}).run("@task add modules", session_id="s")
    assert full_runs(runs) == ["merge", "merge"], runs
    assert "not merged" not in result.output and "Checked at the merge" in result.output, result.output
    assert (healthy / "tests" / "test_uses.py").read_text() == needs_it
    assert content_on_origin(healthy, "tests/test_uses.py") is None


def test_work_whose_whole_run_did_not_finish_gets_one_before_a_later_request_merges_it(gated, healthy, tmp_path,
                                                                                       monkeypatch):
    script, _ = gated
    store, runs = RunStore(tmp_path, "code"), noted_test_runs(monkeypatch)

    class RunsOutInTheWholeRun(git_and_checks.PausableClock):
        def elapsed(self):
            return float("inf") if full_runs(runs) else super().elapsed()
    with monkeypatch.context() as patched:
        patched.setattr(git_and_checks, "PausableClock", RunsOutInTheWholeRun)
        first = request_change(change(script, LARGE), store, "r1", "@task add modules")
    [branch] = flow_branches(healthy)
    assert _not_merged(branch) in first.output and content_on_origin(healthy, "pkg/m0.py") is None
    # The origin branch hasn't moved and this request changes nothing: neither stands in for the run
    again = request_change(change(script, {}), store, "r2", "@task merge it")
    assert content_on_origin(healthy, "pkg/m0.py") == BIG, again.output
    assert full_runs(runs) == ["merge", "merge"] and "Checked at the merge" in again.output, runs


G = "def g():\n    return 1\n"
# On the origin branch only, so the flow's own check is quick and the check of the merged result is what hangs
SLOW_TEST = """import os
import subprocess
import sys
import time
from pathlib import Path


def test_slow():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    Path({started!r}).write_text(f"{{os.getpid()}} {{child.pid}}")
    time.sleep(30)
"""


def _checkout(repo: Path) -> dict:
    """Everything about the person's checkout a merge could change (.modulus holds the edit tools' /undo record)."""
    files = {str(p.relative_to(repo)): p.read_bytes() for p in sorted(repo.rglob("*"))
             if p.is_file() and p.relative_to(repo).parts[0] not in (".git", ".modulus")}
    return {"head": git(repo, "rev-parse", "HEAD"), "branch": git(repo, "branch", "--show-current"),
            "status": git(repo, "status", "--porcelain"), "stash": git(repo, "stash", "list"), "files": files}


def _uncommitted_work(repo: Path) -> None:
    """The person's own work in the checkout: a staged file, an edited one and a new one."""
    (repo / "staged.txt").write_text("staged\n")
    git(repo, "add", "staged.txt")
    (repo / "pyproject.toml").write_text((repo / "pyproject.toml").read_text() + "# edited, not committed\n")
    (repo / "notes.txt").write_text("my own notes\n")


def _merge_with_a_slow_check(gated, repo, tmp_path, monkeypatch, also=None):
    """The flow, for a change whose check on the moved origin branch outlasts the merge step's time limit; the file its
    test process and that one's child write their pids to; and the checkout as it was before the merge. The limit runs
    out once that test is running, however long a busy machine takes to get there (a real clock stands still during a
    pytest run, which has limits of its own). `also` are more files the change makes."""
    script, _ = gated
    started, before = tmp_path / "started", {}

    class RunsOutDuringTheCheck(git_and_checks.PausableClock):
        def elapsed(self):
            pids = started.read_text().split() if started.exists() else []
            return float("inf") if len(pids) == 2 and is_pid_alive(int(pids[0])) else super().elapsed()

    monkeypatch.setattr(git_and_checks, "PausableClock", RunsOutDuringTheCheck)

    def finish_while_origin_moves():
        write_in_worktree(also or {})
        (repo / "tests" / "test_slow.py").write_text(SLOW_TEST.format(started=str(started)))
        git(repo, "add", "tests/test_slow.py")
        git(repo, "commit", "-qm", "Add a slow test", "--", "tests/test_slow.py")
        before.update(_checkout(repo))
        return "Added pkg/more.py"

    flow = script(code=[tool_call("write_file", path="pkg/more.py", content=G), finish_while_origin_moves],
                  code_commit=["Add g"])
    flow.config.steps["merge"].timeout = 600        # out of the way: longer than a test may take
    return flow, started, before


def _not_merged(branch: str) -> str:
    return f"not merged: the check timed out; the work is on branch {branch}"


def test_the_task_done_event_says_a_merge_ran_out_of_time(gated, repo, tmp_path, monkeypatch):
    from tests.support.sessions import make_chat

    flow, _, _ = _merge_with_a_slow_check(gated, repo, tmp_path, monkeypatch)
    chat, published = make_chat(), []
    chat.publish_attach = published.append

    def push(node, text, session_id=None, on_event=None, event=None):
        # As the real runtime ends an event: with the flow's answer, or its error
        try:
            event.response = flow.run(text, session_id=session_id, on_event=on_event).output
        except FlowError as e:
            event.error = {"message": str(e)}

    chat.deployment.push = push
    request = threading.Thread(target=chat.run_request, args=(chat.tasks.current, "@task add g"), daemon=True)
    request.start()
    request.join(90)
    [done] = [m for m in published if m["type"] == "task_done"]
    [branch] = flow_branches(repo)
    assert done["status"] == "done", done
    assert _not_merged(branch) in done["result"]


@pytest.mark.parametrize("dirty", [False, True])
def test_a_merge_whose_check_runs_out_of_time_leaves_only_the_branch_it_names(gated, repo, tmp_path, monkeypatch, dirty):
    """The checkout is as it was, the check's processes and worktrees are gone, and the answer says where the work is."""
    if dirty:
        # A change whose check fails without the person's uncommitted files is applied to their working tree; one
        # whose check didn't finish must not be
        _uncommitted_work(repo)
    flow, started, before = _merge_with_a_slow_check(gated, repo, tmp_path, monkeypatch)
    result = flow.run("@task add g", session_id="s")
    assert started.exists(), "the check of the merged result never began"
    [branch] = flow_branches(repo)
    assert result.output.startswith("Added pkg/more.py") and _not_merged(branch) in result.output
    assert git(repo, "show", f"{branch}:pkg/more.py") == G.strip()
    assert content_on_origin(repo, "pkg/more.py") is None
    assert _checkout(repo) == before
    pids = [int(pid) for pid in started.read_text().split()]
    deadline = time.monotonic() + 10
    while any(is_pid_alive(pid) for pid in pids):
        assert time.monotonic() < deadline, "the check's test process or its child is still running"
        time.sleep(0.05)
    worktrees = [line for line in git(repo, "worktree", "list", "--porcelain").splitlines()
                 if line.startswith("worktree ")]
    assert len(worktrees) == 1, worktrees


@pytest.mark.parametrize("dirty", [False, True])
def test_a_merge_that_runs_out_of_time_while_it_is_applied_puts_the_checkout_back(gated, repo, tmp_path, monkeypatch,
                                                                                  dirty):
    script, _ = gated
    monkeypatch.setenv("CODE_TEST_COMMAND", "true")
    monkeypatch.setenv("CODE_CHECK_COMMANDS", "[]")
    if dirty:
        _uncommitted_work(repo)
    before = _checkout(repo)
    # Git runs it once the branch has moved and the files are written: the merge has landed, and isn't over
    applied = tmp_path / "applied"
    hook = repo / ".git" / "hooks" / "post-merge"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\ngit rev-parse HEAD > '{applied}'\nsleep 30\n")
    hook.chmod(0o755)

    class RunsOutOnceApplied(git_and_checks.PausableClock):
        def elapsed(self):
            return float("inf") if applied.exists() and applied.read_text().strip() else super().elapsed()
    monkeypatch.setattr(git_and_checks, "PausableClock", RunsOutOnceApplied)
    flow = script(code=[tool_call("write_file", path="new/more.py", content=G), "Added new/more.py"],
                  code_commit=["Add g"])
    flow.config.steps["merge"].timeout = 600        # longer than a test may take, as in _merge_with_a_slow_check
    result = flow.run("@task add g", session_id="s")
    assert applied.read_text().strip() != before["head"], "the timeout came before the merge was applied"
    [branch] = flow_branches(repo)
    assert _not_merged(branch) in result.output
    assert _checkout(repo) == before
    assert git(repo, "show", f"{branch}:new/more.py") == G.strip()


def test_files_left_out_of_a_commit_are_kept_and_stay_out_when_a_merge_that_ran_out_of_time_is_tried_again(
        gated, repo, tmp_path, monkeypatch):
    script, _ = gated
    store = RunStore(tmp_path, "code")
    flow, _, before = _merge_with_a_slow_check(gated, repo, tmp_path, monkeypatch,
                                               also={name: RISKY_FILES[name] for name in (".env", "chart.png")})
    first = request_change(flow, store, "r1", "@task add g")
    [branch] = flow_branches(repo)
    assert _not_merged(branch) in first.output and ".env (" in first.output
    assert "kept on the branch" in first.output and "chart.png (binary)" in first.output
    assert "copied to your working tree" not in first.output
    assert "chart.png" in git(repo, "ls-tree", "--name-only", branch).splitlines()
    assert _checkout(repo) == before
    # The slow test is gone from the origin branch, so this time the merge finishes
    git(repo, "rm", "-q", "tests/test_slow.py")
    git(repo, "commit", "-qm", "Remove the slow test")
    flow = script(code=["Merging it"], code_commit=["Add g"])
    flow.config.steps["merge"].timeout = 120
    again = request_change(flow, store, "r2", "@task merge it")
    assert content_on_origin(repo, "pkg/more.py") == G, again.output
    assert git(repo, "log", "--format=%h", "HEAD", "--", ".env") == "", "the held-back file was merged"
    # Handled as any merge does: in the person's working tree, uncommitted, and said
    assert (repo / ".env").read_text() == RISKY_FILES[".env"]
    assert "New files left out of the commit" in again.output and ".env (" in again.output
