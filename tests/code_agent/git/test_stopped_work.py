# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Work of a request that stopped before it was merged: what the person can choose, and how the next request carries on from it."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function
from modulus.core.resources.agent import WORKSPACE_OVERRIDE
from modulus.core.resources.human import asking
from modulus.core.runs import RunStore
from tests.support.coding_flow import FAILING_ROUNDS, FAILING_TEST, request_change, write_in_worktree
from tests.support.fakes import tool_call
from tests.support.git_repos import content_on_origin, flow_branches, git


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
