# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tests for merges that go on after the request that made the change (modulus/core/git/merge_queue.py): a worker takes its
next part meanwhile, they land in the order they were queued, and how each ended reaches the coordinator, also when the
worker's session closes or crashes. The code flow runs against scratch repositories, with scripted models.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from modulus.core import process, settings
from modulus.core.git import merge_queue
from modulus.core.git.merge_queue import QueuedMerge
from modulus.core.git.worktree import IDLE_WORKTREE_SECONDS, tidy_flow_branches
from modulus.core.resources.agent import WORKSPACE_OVERRIDE
from modulus.core.resources.flow import FlowError
from modulus.core.resources.human import asking
from modulus.core.runs import RunStore
from modulus.core.sessions import reports
from modulus.core.sessions.bus import live_dir, with_session_context
from modulus.terminal.sessions.outcomes import push_merge
from tests.code_agent.git.test_merge_gate import (
    BIG,
    GUARD,
    LARGE,
    _change,
    _commit_on_origin,
    _flow_branches,
    _full_runs,
    _git,
    _on_origin,
    _request,
    _test_runs,
    _write_in_worktree,
)
from tests.code_agent.git.test_merge_gate import _template_home as _template_home
from tests.code_agent.git.test_merge_gate import gated as gated
from tests.code_agent.git.test_merge_gate import healthy as healthy
from tests.core.sessions.test_bus import short_home as short_home
from tests.core.sessions.test_reports_to import live as live
from tests.core.sessions.test_reports_to import running
from tests.support.paths import ROOT
from tests.terminal.sessions.test_outcomes import send, worker_chat

BOSS, WORKER = "cccc11112222", "wwww33334444"


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(merge_queue, "POLL", 0.02)
    yield
    merge_queue.close()


def session_entry(session_id, **more):
    folder = live_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{session_id}.json").write_text(json.dumps({"session_id": session_id, "pid": os.getpid(), **more}))


@pytest.fixture
def worker(healthy, tmp_path):
    """Requests of a session that reports to BOSS, one run record each: `worker(flow, "r1", text)`."""
    session_entry(WORKER, reports_to=BOSS)
    store = RunStore(tmp_path, "code")

    def run(flow, run_id, text, **options):
        with with_session_context(WORKER, 1, str(healthy)):
            return _request(flow, store, run_id, text, session=WORKER, **options)
    run.store = store
    return run


class Ahead:
    """Another merge into the repository, first in the queue until it's let go."""

    def __init__(self, repo):
        self.go = threading.Event()
        self.merge = QueuedMerge(str(repo), "modulus/other", "/nowhere", self._land, lambda _outcome: None)
        ready = threading.Event()
        ready.set()
        self.merge.start(ready)

    def _land(self, stopped):
        while not self.go.wait(0.02) and not stopped():
            pass
        return {"merged": True}, ""


def wait_for(check, seconds=60):
    until = time.monotonic() + seconds
    while not (found := check()):
        assert time.monotonic() < until, "it never happened"
        time.sleep(0.02)
    return found


def told(count=1):
    """The texts of the coordinator's reports, once `count` are there."""
    def there():
        found = reports.pending(BOSS)
        return found if len(found) >= count else None
    return [report.text for report in wait_for(there)]


def modules(name):
    """A change big enough to leave the whole suite to the merge."""
    return {path.replace("m", name, 1) if path.startswith("pkg") else path.replace("test_m", f"test_{name}"):
            text.replace("pkg.m", f"pkg.{name}").replace("test_m", f"test_{name}") for path, text in LARGE.items()}


# ---------- a worker's requests ----------

def test_a_worker_takes_its_next_part_while_its_last_one_waits_to_merge(gated, healthy, worker, monkeypatch):
    script, _ = gated
    runs, ahead, places = _test_runs(monkeypatch), Ahead(healthy), []

    def here():
        places.append(Path(WORKSPACE_OVERRIDE.get()))
        assert not (places[-1] / "pkg/a0.py").exists() or len(places) == 1, "the next part started on the last one's work"

    first = worker(_change(script, modules("a"), here), "r1", "@task add a")
    [branch] = _flow_branches(healthy)
    assert f"Queued to merge: branch {branch} merges into" in first.output and "after 1 other merge" in first.output
    assert "Merged" not in first.output and _on_origin(healthy, "pkg/a0.py") is None
    # The folder is still there after the request, whatever tidies up
    old = time.time() - 2 * IDLE_WORKTREE_SECONDS
    for path in [places[0], *places[0].rglob("*")]:
        os.utime(path, (old, old))
    monkeypatch.setattr("modulus.core.git.worktree._last_touched", lambda _path: old)
    tidy_flow_branches(str(healthy), _git(healthy, "branch", "--show-current"))
    assert places[0].is_dir() and _flow_branches(healthy) == [branch]

    _commit_on_origin(healthy, "NOTES.md", "notes\n", "Move the origin branch")
    starts_from_main = []

    def next_part():
        here()
        starts_from_main.append((places[-1] / "NOTES.md").exists())
    second = worker(_change(script, modules("b"), next_part), "r2", "@task add b")
    assert places[0] != places[1] and starts_from_main == [True]
    assert "after 2 other merges" in second.output and reports.pending(BOSS) == []

    ahead.go.set()
    texts = told(2)
    assert _on_origin(healthy, "pkg/a0.py") and _on_origin(healthy, "pkg/b0.py"), texts
    # In the order they were queued, and the coordinator heard of both: the first landed without the second
    landed = [text.split("as commit ")[1][:10] for text in texts]
    assert _git(healthy, "ls-tree", "-r", "--name-only", landed[0], "pkg/a0.py", "pkg/b0.py") == "pkg/a0.py"
    assert _git(healthy, "rev-parse", "HEAD").startswith(landed[1])
    assert branch in texts[0] and "Checked at the merge" in texts[0]
    # One run of the whole suite for each, both the merge's
    assert _full_runs(runs) == ["merge", "merge"], runs
    wait_for(lambda: not merge_queue.going())
    assert not places[0].exists() and not places[1].exists() and _flow_branches(healthy) == []
    assert merge_queue.queued(str(healthy)) == []


def test_a_merge_that_fails_comes_to_the_coordinator_and_not_to_the_lead(gated, healthy, worker):
    script, agents = gated
    _commit_on_origin(healthy, "tests/test_guard.py", GUARD, "Add a guard test")
    before = _git(healthy, "rev-parse", "HEAD")
    worker(_change(script, LARGE), "r1", "@task add modules")
    [text] = told()
    facts = reports.pending(BOSS)[0].data["merge"]
    assert facts["merged"] is False and facts["files"] == {"count": 8, "paths": sorted(LARGE)}
    assert facts["tests"] == {"scope": "full", "status": "failed", "passed": 5, "failed": 1, "skipped": 0}
    [branch] = _flow_branches(healthy)
    [folder] = [line.split(" ", 1)[1] for line in _git(healthy, "worktree", "list", "--porcelain").splitlines()
                if line.startswith("worktree ") and "modulus-flow-" in line]
    assert "tests/test_guard.py::test_no_m0" in text and "Not merged" in text
    assert branch in text and os.path.basename(folder) in text
    assert len(agents["code"].llm.messages) == 1, "the lead was sent back"
    assert _git(healthy, "rev-parse", "HEAD") == before and Path(folder).is_dir()

    # The next request starts without that work, and the command in the report brings it in
    command = text.split("starts from")[1].split("`")[1]

    def fix():
        root = WORKSPACE_OVERRIDE.get()
        assert not (Path(root) / "pkg/m0.py").exists()
        subprocess.run(command.split(), cwd=root, check=True, capture_output=True)
        for name in ("pkg/m0.py", "tests/test_m0.py"):
            _git(root, "rm", "-qf", name)
        return "Left m0 out"
    worker(_change(script, {}, code=[fix]), "r2", "@task fix it")
    assert "Merged into" in told(2)[1]
    assert _on_origin(healthy, "pkg/m1.py") == BIG and _on_origin(healthy, "pkg/m0.py") is None


@pytest.mark.parametrize("queued", [False, True])
def test_the_outcome_of_a_real_merge_has_its_tests_and_files_and_says_them(gated, healthy, worker, monkeypatch, queued):
    """From the flow's merge step through the worker's chat to the coordinator's mailbox."""
    script, _ = gated
    if not queued:
        # A queue that can't be written: the merge is part of the request
        def full(*_args):
            raise OSError("no space left")
        monkeypatch.setattr(merge_queue, "QueuedMerge", full)
    chat = worker_chat(lambda text, _event, on_event: worker(_change(script, LARGE), "r1", text, on_event=on_event).output)

    async def _run():
        async with running(chat):
            send("@task add modules")
            await asyncio.to_thread(told, 1 + queued)
    asyncio.run(_run())
    # The merge may end before the request's own report is written
    found = sorted(reports.pending(BOSS), key=lambda report: not report.data["merge"].get("queued"))
    files = "8 files changed: pkg/m0.py, pkg/m1.py, pkg/m2.py, 5 more."
    if queued:
        first = found.pop(0)
        assert first.data["merge"]["queued"] and first.data["merge"]["files"] == {"count": 8, "paths": sorted(LARGE)}
        assert first.data["merge"]["tests"] == {"scope": "related", "status": "passed", "passed": 4, "failed": 0, "skipped": 0}
        assert f"\nTests (related): passed (4 passed, 0 failed, 0 skipped). {files}\n" in first.text
    [landed] = found
    assert landed.data["merge"]["merged"] and landed.data["merge"]["files"] == {"count": 8, "paths": sorted(LARGE)}
    assert landed.data["merge"]["tests"] == {"scope": "full", "status": "passed", "passed": 5, "failed": 0, "skipped": 0}
    assert f"\nTests (full): passed (5 passed, 0 failed, 0 skipped). {files}\n" in landed.text


def test_what_breaks_after_a_queued_merge_landed_does_not_take_its_tests_and_files(gated, healthy, worker, monkeypatch):
    from modulus.core.git import worktree
    from modulus.terminal.sessions import outcomes

    script, _ = gated
    pushed, real, remove = [], outcomes.push_merge, worktree.remove_worktree

    def push(coordinator, branch, facts, said, **more):
        pushed.append((facts, said))
        return real(coordinator, branch, facts, said, **more)

    def broken(tree, *args, **more):
        if "repo_root" in tree and "modulus-flow-" in tree["path"]:
            raise RuntimeError("the disk is gone")
        return remove(tree, *args, **more)
    monkeypatch.setattr(outcomes, "push_merge", push)
    monkeypatch.setattr(worktree, "remove_worktree", broken)
    worker(_change(script, LARGE), "r1", "@task add modules")
    told()
    facts, said = pushed[-1]
    assert facts["merged"] and "the disk is gone" in said
    assert facts["files"] == {"count": 8, "paths": sorted(LARGE)} and facts["tests"]["scope"] == "full"


def without_evidence(text, files):
    """A report without its line on the tests and files, which ends with `files`: it names changed files whatever happened."""
    [line] = [line for line in text.splitlines() if line.startswith(("Tests (", "No tests ran"))]
    assert line.endswith(f" changed: {files}."), line
    return text.replace(line, "")


def move_origin(repo, path, content):
    """Commit one file on the origin branch, and none of the person's uncommitted ones."""
    (repo / path).write_text(content)
    _git(repo, "add", path)
    _git(repo, "commit", "-qm", f"Change {path}")


@pytest.mark.parametrize("snapshot", [False, True])
def test_a_conflict_in_a_large_change_names_the_file_and_is_the_changes_own(gated, healthy, worker, snapshot):
    script, _ = gated
    if snapshot:
        (healthy / "pkg/mine.py").write_text("x = 1\n")
    ahead = Ahead(healthy)
    worker(_change(script, LARGE), "r1", "@task add modules")
    move_origin(healthy, "pkg/m0.py", "x = 0\n")
    before = _git(healthy, "status", "--porcelain")
    ahead.go.set()
    text = without_evidence(told()[0], "pkg/m0.py, pkg/m1.py, pkg/m2.py, 5 more")
    assert "Not merged: Merge conflict merging" in text and "pkg/m0.py" in text and "pkg/m1.py" not in text
    assert "Nothing is wrong with the change" not in text and "To go on with a new request" in text
    assert _git(healthy, "status", "--porcelain") == before


SWAPPED, SUMMED = "def add(a, b):\n    return b + a\n", "def add(a, b):\n    return sum((a, b))\n"
SETTLED = "def add(a, b):\n    return sum((b, a))\n"


@pytest.mark.parametrize("snapshot", [False, True])
def test_a_conflict_that_is_there_already_goes_back_to_the_lead_instead_of_into_the_queue(gated, healthy, worker, snapshot):
    from code_tools.git.update_branch import update_branch

    script, agents = gated
    if snapshot:
        (healthy / "pkg/mine.py").write_text("x = 1\n")
    ahead, waiting = Ahead(healthy), []

    def settle():
        waiting.extend(merge_queue.queued(str(healthy)))
        assert "pkg/calc.py" in update_branch()
        _write_in_worktree({"pkg/calc.py": SETTLED})
        update_branch(action="finish")
        return "Settled it"
    result = worker(_change(script, {}, code=[
        lambda: _write_in_worktree({"pkg/calc.py": SWAPPED, "pkg/n.py": "n = 1\n"})
        and (move_origin(healthy, "pkg/calc.py", SUMMED) or "Swapped"), settle]), "r1", "@task swap")
    assert [entry["branch"] for entry in waiting] == ["modulus/other"], "it was queued with its conflict"
    back = str(agents["code"].llm.messages[1][-1].content)
    assert "Merge conflict merging" in back and "the change in pkg/calc.py. It wasn't queued" in back
    assert "Queued to merge" in result.output and reports.pending(BOSS) == []
    ahead.go.set()
    [text] = told()
    assert "Merged into" in text and _on_origin(healthy, "pkg/calc.py") == SETTLED
    assert _on_origin(healthy, "pkg/mine.py") is None


@pytest.mark.parametrize("snapshot", [False, True])
def test_a_conflict_with_a_merge_ahead_is_named_and_the_change_is_queued_all_the_same(gated, healthy, worker, snapshot):
    script, _ = gated
    if snapshot:
        (healthy / "pkg/mine.py").write_text("x = 1\n")
    ahead = Ahead(healthy)
    first = worker(_change(script, {"pkg/calc.py": SWAPPED}), "r1", "@task swap")
    [branch] = _flow_branches(healthy)
    second = worker(_change(script, {"pkg/calc.py": SUMMED, "pkg/n.py": "n = 1\n"}), "r2", "@task sum")
    assert "conflicts with" not in first.output
    assert (f"after 2 other merges. How it went comes in a report of its own. It conflicts with work ahead of it, and will "
            f"probably be refused if that lands first: {branch} (pkg/calc.py).") in second.output
    assert len(merge_queue.queued(str(healthy))) == 3
    ahead.go.set()
    texts = told(2)
    assert "Merged into" in texts[0] and "Not merged: Merge conflict" in texts[1], texts


@pytest.mark.parametrize("mine", [(), (SWAPPED, SWAPPED), (SWAPPED, SUMMED)])
def test_a_merge_ahead_without_a_conflict_is_not_mentioned(gated, healthy, worker, mine):
    """Nor are the person's uncommitted files, which both branches start from: the same, or changed in between."""
    script, _ = gated
    if mine:
        (healthy / "pkg/calc.py").write_text(mine[0])
    ahead = Ahead(healthy)
    worker(_change(script, {"pkg/a.py": "a = 1\n"}), "r1", "@task add a")
    if mine:
        (healthy / "pkg/calc.py").write_text(mine[1])
    second = worker(_change(script, {"pkg/b.py": "b = 1\n"}), "r2", "@task add b")
    assert "after 2 other merges" in second.output and "conflicts with" not in second.output
    ahead.go.set()
    assert all("Merged into" in text for text in told(2))


def test_a_branch_ahead_that_is_gone_is_not_mentioned_and_stops_nothing(gated, healthy, worker, capsys):
    script, _ = gated
    into = _git(healthy, "branch", "--show-current")
    gone = [QueuedMerge(str(healthy), f"modulus/gone-{base}", "/nowhere", lambda _stopped: ({}, ""), lambda _outcome: None,
                        into=into, base=base) for base in (None, "0" * 40)]
    result = worker(_change(script, {"pkg/calc.py": SWAPPED}), "r1", "@task swap")
    assert "after 2 other merges" in result.output and "conflicts with" not in result.output
    assert "couldn't tell" not in capsys.readouterr().err
    for merge in gone:
        merge.withdraw()
    assert "Merged into" in told()[0]


def test_a_conflict_the_lead_never_settles_ends_with_its_rounds(gated, healthy, worker):
    script, agents = gated
    result = worker(_change(script, {"pkg/calc.py": SWAPPED}, lambda: move_origin(healthy, "pkg/calc.py", SUMMED)),
                    "r1", "@task swap")
    [branch] = _flow_branches(healthy)
    assert len(agents["code"].llm.messages) == 3 and merge_queue.queued(str(healthy)) == []
    assert "Merge conflict merging" in result.output and branch in result.output
    assert _on_origin(healthy, "pkg/calc.py") == SUMMED


def test_a_conflict_only_the_person_can_settle_is_queued_and_told_to_the_coordinator(gated, healthy, worker):
    """update_branch refuses when the person's own uncommitted files conflict: the lead would get nowhere."""
    script, agents = gated
    (healthy / "pkg/mine.py").write_text("x = 1\n")

    def then():
        (healthy / "pkg/calc.py").write_text(SUMMED)
        _git(healthy, "add", "pkg/calc.py")
        (healthy / "pkg/mine.py").write_text("x = 2\n")
        _git(healthy, "add", "pkg/mine.py")
        _git(healthy, "commit", "-qm", "Use sum")
    result = worker(_change(script, {"pkg/calc.py": SWAPPED}, then), "r1", "@task swap")
    assert "Queued to merge" in result.output and len(agents["code"].llm.messages) == 1
    [text] = told()
    assert "Not merged: Merge conflict" in text and "pkg/calc.py" in text


def test_a_look_for_conflicts_that_breaks_does_not_stop_the_merge(gated, healthy, worker, monkeypatch, capsys):
    from tests.support.tool_parts import git_flow

    def broken(*_args, **_more):
        raise RuntimeError("no space left")
    monkeypatch.setattr(git_flow, "merge_trees", broken)
    script, agents = gated
    result = worker(_change(script, {"pkg/n.py": "n = 1\n"}, lambda: move_origin(healthy, "NOTES.md", "notes\n")),
                    "r1", "@task add n")
    assert "Queued to merge" in result.output and "Merged into" in told()[0]
    assert _on_origin(healthy, "pkg/n.py") == "n = 1\n" and len(agents["code"].llm.messages) == 1
    assert "couldn't tell whether" in capsys.readouterr().err


@pytest.mark.parametrize("snapshot", [False, True])
def test_the_command_in_the_report_brings_in_only_the_work_of_a_branch_main_was_merged_into(
        gated, healthy, worker, tmp_path, snapshot):
    script, _ = gated
    if snapshot:
        (healthy / "pkg/mine.py").write_text("x = 1\n")
    main = _git(healthy, "branch", "--show-current")

    def update():
        root = WORKSPACE_OVERRIDE.get()
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", "Add modules")
        move_origin(healthy, "pkg/other.py", "o = 1\n")
        _git(root, "merge", "-q", "--no-edit", main)
    ahead = Ahead(healthy)
    worker(_change(script, LARGE, update), "r1", "@task add modules")
    move_origin(healthy, "tests/test_guard.py", GUARD)
    ahead.go.set()
    [text] = told()
    assert "tests/test_guard.py::test_no_m0" in text
    command = text.split("starts from")[1].split("`")[1]
    fresh = tmp_path / "fresh"
    _git(healthy, "worktree", "add", "-q", "--detach", str(fresh), main)
    subprocess.run(command, shell=True, cwd=fresh, check=True, capture_output=True)
    assert _git(fresh, "diff", "--cached", "--name-only", "HEAD").splitlines() == sorted(LARGE)
    assert (fresh / "pkg/m0.py").read_text() == BIG


def test_queued_work_that_is_on_main_when_its_turn_comes_is_reported_as_merged(gated, healthy, worker, monkeypatch):
    script, _ = gated
    runs, ahead = _test_runs(monkeypatch), Ahead(healthy)
    worker(_change(script, LARGE), "r1", "@task add modules")
    [merge] = [m for m in merge_queue.going() if m is not ahead.merge]
    for name, content in LARGE.items():
        (healthy / name).write_text(content)
    _git(healthy, "add", "-A")
    _git(healthy, "commit", "-qm", "Add the modules another way")
    ahead.go.set()
    [text] = told()
    head = _git(healthy, "rev-parse", "HEAD")
    assert f"as commit {head[:10]}" in text and "is already on" in text and "Not merged" not in text
    assert "To go on" not in text and _full_runs(runs) == []
    wait_for(lambda: not merge_queue.going())
    assert _flow_branches(healthy) == [] and not Path(merge.worktree).exists()


def test_the_report_names_a_test_that_was_flaky_in_a_queued_merge(gated, healthy, worker, tmp_path):
    script, _ = gated
    ran = tmp_path / "ran-once"
    flaky = ("from pathlib import Path\n\n\ndef test_sometimes():\n"
             f"    ran = Path({str(ran)!r})\n    again = ran.exists()\n    ran.touch()\n    assert again\n")
    ahead = Ahead(healthy)
    worker(_change(script, LARGE), "r1", "@task add modules")
    move_origin(healthy, "tests/test_flaky.py", flaky)
    ahead.go.set()
    [text] = told()
    assert "Merged into" in text and _on_origin(healthy, "pkg/m0.py") == BIG
    [line] = [line for line in text.splitlines() if "tests/test_flaky.py::test_sometimes" in line]
    assert line.startswith("Flaky tests")


def test_a_small_change_that_its_tests_settled_gets_no_full_run_from_queueing(gated, healthy, worker, monkeypatch):
    script, _ = gated
    runs = _test_runs(monkeypatch)
    worker(_change(script, {"pkg/calc.py": "def add(a, b):\n    return b + a\n"}), "r1", "@task swap")
    assert "Merged into" in told()[0] and _full_runs(runs) == [], runs


def test_stopping_the_next_request_does_not_stop_a_merge_that_waits(gated, healthy, worker):
    from tests.support.tool_parts import git_flow

    script, _ = gated
    ahead, cancel = Ahead(healthy), threading.Event()
    worker(_change(script, LARGE), "r1", "@task add modules")
    with pytest.raises(FlowError):
        worker(_change(script, {"pkg/n.py": "x = 1\n"}, cancel.set), "r2", "@task add n", cancel=cancel)
    # What the module keeps for the requests isn't the merge's either: it has the check's result in a copy of its own
    git_flow._baseline.clear()
    ahead.go.set()
    [text] = told()
    assert "Merged into" in text and "Checked: " in text and _on_origin(healthy, "pkg/m0.py") == BIG


def test_stopping_the_next_request_does_not_stop_a_merge_that_runs(gated, healthy, worker, tmp_path):
    script, _ = gated
    running, go = tmp_path / "running", tmp_path / "go"
    slow = (f"import time\nfrom pathlib import Path\n\n\ndef test_slow():\n    Path({str(running)!r}).touch()\n"
            f"    while not Path({str(go)!r}).exists():\n        time.sleep(0.02)\n")
    _commit_on_origin(healthy, "tests/test_slow.py", slow, "Add a slow test")
    worker(_change(script, LARGE), "r1", "@task add modules")
    wait_for(running.exists)
    cancel = threading.Event()
    with pytest.raises(FlowError) as stopped:
        worker(_change(script, {"pkg/n.py": "x = 1\n"}, cancel.set), "r2", "@task add n", cancel=cancel)
    assert stopped.value.stopped and reports.pending(BOSS) == []
    go.touch()
    assert "Merged into" in told()[0] and _on_origin(healthy, "pkg/m0.py") == BIG


def test_a_session_that_closes_tells_of_the_merge_that_waited_and_of_the_one_that_ran(gated, healthy, worker, tmp_path):
    script, _ = gated
    running = tmp_path / "running"
    slow = (f"import time\nfrom pathlib import Path\n\n\ndef test_slow():\n    Path({str(running)!r}).touch()\n"
            f"    time.sleep(60)\n")
    _commit_on_origin(healthy, "tests/test_slow.py", slow, "Add a slow test")
    before = _git(healthy, "rev-parse", "HEAD")
    worker(_change(script, modules("a")), "r1", "@task add a")
    wait_for(running.exists)
    worker(_change(script, modules("b")), "r2", "@task add b")
    branches = [m.branch for m in merge_queue.going()]
    folders = [m.worktree for m in merge_queue.going()]
    merge_queue.close()
    texts = told(2)
    assert len(texts) == 2 and len(branches) == 2
    for branch, folder in zip(branches, folders, strict=True):
        [text] = [t for t in texts if branch in t]
        assert "the worker's session closed before its merge ended" in text and folder in text
        assert Path(folder).is_dir() and branch in _flow_branches(healthy)
    assert _git(healthy, "rev-parse", "HEAD") == before and merge_queue.queued(str(healthy)) == []


def test_a_session_that_crashes_holds_up_no_one_and_the_coordinator_is_told(repo):
    """Another process queues a merge and is killed, with one of this process behind it."""
    script = f"""
import sys, threading, time
sys.path.insert(0, {str(ROOT)!r})
from modulus.core.git.merge_queue import QueuedMerge
from modulus.terminal.sessions.outcomes import push_merge
merge = QueuedMerge({str(repo)!r}, "modulus/coding-dead", "/the/folder", lambda stopped: time.sleep(600), lambda o: None)
push_merge({BOSS!r}, merge.branch, {{"merged": False, "why_not_merged": "its session ended", "branch": merge.branch,
           "worktree": merge.worktree}}, "", session_id={WORKER!r}, task_id=1, if_gone=merge.lock)
ready = threading.Event()
ready.set()
merge.start(ready)
print("queued", flush=True)
time.sleep(600)
"""
    child = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout is not None and child.stdout.readline() == "queued\n"
        landed, ready = [], threading.Event()
        ready.set()
        mine = QueuedMerge(str(repo), "modulus/mine", "/mine", lambda _stopped: ({"merged": True}, ""), landed.append)
        assert mine.ahead == 1 and [e["branch"] for e in merge_queue.queued()] == ["modulus/coding-dead", "modulus/mine"]
        mine.start(ready)
        time.sleep(0.3)
        # While it lives, it keeps its place, and there's nothing to tell
        assert landed == [] and reports.pending(BOSS) == []
    finally:
        child.send_signal(signal.SIGKILL)
        child.wait()
    wait_for(lambda: landed)
    [report] = reports.pending(BOSS)
    assert "Not merged: its session ended. The work is on branch modulus/coding-dead in /the/folder." in report.text
    # Read once: it doesn't come back
    reports.close(BOSS, report.id)
    assert reports.pending(BOSS) == []


def test_a_queued_merge_leaves_word_for_a_crash_until_it_has_ended(gated, healthy, worker, monkeypatch):
    script, _ = gated
    ahead = Ahead(healthy)
    worker(_change(script, LARGE), "r1", "@task add modules")
    [merge] = [m for m in merge_queue.going() if m is not ahead.merge]
    with monkeypatch.context() as crashed:
        crashed.setattr(reports, "is_held", lambda _lock: False)
        crashed.setattr(Path, "unlink", lambda *_args, **_kwargs: None)
        [text] = told()
    assert "ended without closing" in text and merge.branch in text and merge.worktree in text
    reports.close(BOSS, reports.pending(BOSS)[0].id)
    ahead.go.set()
    assert "Merged into" in told()[0]
    # It takes its word back after it told the outcome, so a crash in between loses nothing, and before it lets go
    wait_for(lambda: not Path(merge.lock).exists())
    folder = live_dir().parent / "reports" / BOSS / "if-gone"
    assert not list(folder.glob("*.json"))


def leave_word(merge, facts, **more):
    push_merge(BOSS, merge.branch, facts, "", session_id=WORKER, task_id=1, **more)


def test_a_crashed_workers_merge_keeps_the_coordinators_job_open_until_it_is_read(repo):
    ahead = Ahead(repo)
    leave_word(ahead.merge, {"merged": False, "why_not_merged": "its session ended"}, if_gone=ahead.merge.lock)
    # The worker is no live session here, so only the report can hold the job open: it's no news while the lock is held
    assert not reports.job_open(BOSS)
    ahead.merge._held.close()       # as the system does when the process dies
    assert reports.job_open(BOSS) and reports.job_open(BOSS), "asking twice lost it"
    [report] = reports.pending(BOSS)
    reports.close(BOSS, report.id)
    assert not reports.job_open(BOSS)
    ahead.go.set()


def test_a_lock_that_cannot_be_looked_at_is_not_taken_for_a_dead_session(repo, monkeypatch):
    ahead = Ahead(repo)
    leave_word(ahead.merge, {"merged": False, "why_not_merged": "its session ended"}, if_gone=ahead.merge.lock)
    landed, ready = [], threading.Event()
    ready.set()
    behind = QueuedMerge(str(repo), "modulus/behind", "/behind", lambda _stopped: ({"merged": True}, ""), landed.append)

    def no_files_left(*_args, **_kwargs):
        raise OSError(errno.EMFILE, "Too many open files")
    with monkeypatch.context() as full:
        full.setattr(process, "open", no_files_left, raising=False)
        behind.start(ready)
        time.sleep(0.3)
        assert [e["branch"] for e in merge_queue.queued(str(repo))] == ["modulus/other", "modulus/behind"]
        assert landed == [] and reports.pending(BOSS) == []
    assert ahead.merge.lock.exists() and [e["branch"] for e in merge_queue.queued(str(repo))][0] == "modulus/other"
    ahead.go.set()
    wait_for(lambda: landed)


def test_a_merge_that_ends_while_the_coordinator_looks_is_not_called_lost(repo, monkeypatch):
    """The worker tells the outcome and lets go of its lock between the coordinator's look at the one and the other."""
    merge = QueuedMerge(str(repo), "modulus/mine", "/mine", lambda _stopped: ({}, ""),
                        lambda outcome: leave_word(merge, outcome[0]))
    leave_word(merge, {"merged": False, "why_not_merged": "its session ended"}, if_gone=merge.lock)
    look = reports.is_held

    def ends_first(lock):
        merge._settle(({"merged": True, "branch": "main", "commit": "abc1234567"}, ""))
        return look(lock)
    monkeypatch.setattr(reports, "is_held", ends_first)
    [report] = reports.pending(BOSS)
    assert "Merged into main as commit abc1234567" in report.text
    reports.close(BOSS, report.id)
    assert reports.pending(BOSS) == []


@pytest.mark.parametrize("why", ["merge approval", "not to commit", "no coordinator"])
def test_what_does_not_queue_is_settled_in_the_request(gated, healthy, worker, why):
    script, _ = gated
    request = "@task add modules"
    if why == "merge approval":
        settings.set_var("MERGE_APPROVAL", "ask")
    elif why == "not to commit":
        request += ", don't commit"
    else:
        session_entry(WORKER)
    with asking(lambda _question, _choices: "merge"):
        result = worker(_change(script, LARGE), "r1", request)
    assert "Queued" not in result.output and merge_queue.going() == [] and reports.pending(BOSS) == []
    assert (healthy / "pkg/m0.py").read_text() == BIG
    assert (_on_origin(healthy, "pkg/m0.py") is None) is (why == "not to commit")


def test_without_a_coordinator_a_failed_merge_still_goes_back_to_the_lead(gated, healthy, worker):
    script, agents = gated
    session_entry(WORKER)
    _commit_on_origin(healthy, "tests/test_guard.py", GUARD, "Add a guard test")

    def fix():
        for name in ("pkg/m0.py", "tests/test_m0.py"):
            (Path(WORKSPACE_OVERRIDE.get()) / name).unlink()
        return "Left m0 out"
    worker(_change(script, LARGE, code=[lambda: _write_in_worktree(LARGE), fix]), "r1", "@task add modules")
    assert "tests/test_guard.py::test_no_m0" in str(agents["code"].llm.messages[1][-1].content)
    assert _on_origin(healthy, "pkg/m1.py") == BIG and reports.pending(BOSS) == []


def test_merge_approval_turned_on_while_a_merge_waits_leaves_it_to_the_person(gated, healthy, worker):
    script, _ = gated
    ahead = Ahead(healthy)
    worker(_change(script, LARGE), "r1", "@task add modules")
    settings.set_var("MERGE_APPROVAL", "ask")
    ahead.go.set()
    assert 'MERGE_APPROVAL was set to "ask"' in told()[0] and _on_origin(healthy, "pkg/m0.py") is None


def test_a_checkout_in_the_way_is_said_to_be_that_and_not_the_changes_fault(gated, healthy, worker):
    script, _ = gated
    ahead = Ahead(healthy)
    worker(_change(script, {**LARGE, ".token": "abc\n"}), "r1", "@task add modules")
    [merge] = [m for m in merge_queue.going() if m is not ahead.merge]
    _git(healthy, "checkout", "-qb", "elsewhere")
    ahead.go.set()
    [text] = told()
    assert "Not merged: Origin checkout" in text and "Nothing is wrong with the change" in text
    # The file left out of the commit is still in the folder, and on no branch
    assert ".token (a dotfile). In " in text and (Path(merge.worktree) / ".token").read_text() == "abc\n"
    assert ".token" not in _git(healthy, "ls-tree", "-r", "--name-only", merge.branch).splitlines()


@pytest.mark.parametrize("taken", [False, True])
def test_new_files_left_out_of_a_queued_commit_are_handed_over_when_it_lands(gated, healthy, worker, taken):
    script, _ = gated
    ahead = Ahead(healthy)
    result = worker(_change(script, {**LARGE, ".token": "abc\n"}), "r1", "@task add modules")
    assert "copied to your working tree uncommitted once it merges" in result.output
    assert not (healthy / ".token").exists()
    [merge] = [m for m in merge_queue.going() if m is not ahead.merge]
    if taken:
        (healthy / ".token").write_text("the person's\n")
    ahead.go.set()
    [text] = told()
    wait_for(lambda: not merge_queue.going())
    assert "Merged into" in text and ".token (a dotfile)" in text
    assert (healthy / ".token").read_text() == ("the person's\n" if taken else "abc\n")
    # Not over the person's own file: then the folder stays, with it in there
    assert Path(merge.worktree).exists() is taken and (merge.worktree in text) is taken


def test_a_change_that_needs_the_persons_files_is_reported_as_applied_uncommitted(gated, healthy, worker):
    script, _ = gated
    (healthy / "pkg/mine.py").write_text("x = 1\n")
    worker(_change(script, {**LARGE, "pkg/mine.py": "x = 2\n"}), "r1", "@task add modules")
    [text] = told()
    wait_for(lambda: not merge_queue.going())
    assert "Not merged: applied uncommitted to the checkout" in text and "To go on" not in text
    assert (healthy / "pkg/mine.py").read_text() == "x = 2\n" and _flow_branches(healthy) == []


def test_a_queued_merge_has_time_for_two_full_runs_and_its_wait_does_not_count(gated, healthy, worker, monkeypatch):
    from tests.support.tool_parts import git_flow

    script, _ = gated
    (healthy / "pkg/mine.py").write_text("x = 1\n")
    runs, waited = _test_runs(monkeypatch), []

    class EachRunTakesItsWholeLimit(git_flow.PausableClock):
        def __init__(self):
            super().__init__()
            waited.append(ahead.go.is_set())

        def elapsed(self):
            return len(_full_runs(runs)) * git_flow.TEST_TIMEOUT
    needs_it = "def test_uses():\n    from pkg.mine import x\n    assert x == 1\n"
    ahead = Ahead(healthy)
    worker(_change(script, {**LARGE, "tests/test_uses.py": needs_it}), "r1", "@task add modules")
    monkeypatch.setattr(git_flow, "PausableClock", EachRunTakesItsWholeLimit)
    ahead.go.set()
    [text] = told()
    assert _full_runs(runs) == ["merge", "merge"], runs
    assert "applied uncommitted" in text and waited == [True], "the clock started before its turn"


def test_a_queued_merge_that_runs_out_of_time_says_where_the_work_is(gated, healthy, worker, monkeypatch):
    from tests.support.tool_parts import git_flow

    script, _ = gated
    monkeypatch.setattr(git_flow, "QUEUED_MERGE_SECONDS", 0.001)
    worker(_change(script, LARGE), "r1", "@task add modules")
    [text] = told()
    [branch] = _flow_branches(healthy)
    assert "Not merged: the check timed out. The work is on branch " + branch + " in " in text


def test_work_carried_from_an_earlier_request_is_not_carried_again_while_it_waits(gated, healthy, worker):
    script, _ = gated
    settings.set_var("MERGE_APPROVAL", "ask")           # with no one to ask, it stays on its branch
    worker(_change(script, LARGE), "r1", "@task add modules")
    settings.set_var("MERGE_APPROVAL", "off")
    ahead, seen = Ahead(healthy), []
    assert "Queued to merge" in worker(_change(script, {}), "r2", "@task merge it").output
    worker(_change(script, {}, lambda: seen.append((Path(WORKSPACE_OVERRIDE.get()) / "pkg/m0.py").exists())), "r3",
           "@task look around")
    assert seen == [False]
    ahead.go.set()
    assert "Merged into" in told()[0] and _on_origin(healthy, "pkg/m0.py") == BIG


# ---------- the queue ----------

def test_merges_have_their_turn_one_at_a_time_in_the_order_they_joined(repo):
    order, inside, ready = [], [], threading.Event()

    def land(n):
        def run(_stopped):
            inside.append(n)
            assert len(inside) == 1, "two at once"
            time.sleep(0.02)
            inside.remove(n)
            order.append(n)
            return {"merged": True}, ""
        return run
    merges = [QueuedMerge(str(repo), f"b{n}", "/w", land(n), lambda _outcome: None) for n in range(8)]
    # Whoever looks first doesn't matter: the last to join starts to look first
    for merge in reversed(merges):
        merge.start(ready)
    ready.set()
    wait_for(lambda: len(order) == 8)
    assert order == list(range(8))


def test_merges_into_different_repositories_do_not_wait_for_each_other(repo, tmp_path):
    other = tmp_path / "other"
    _git(tmp_path, "init", "-q", str(other))
    ahead = Ahead(repo)
    assert QueuedMerge(str(other), "b", "/w", lambda _s: ({"merged": True}, ""), lambda _o: None).ahead == 0
    # A worktree of the repository is the same repository
    _git(repo, "worktree", "add", "-q", "-b", "wt", str(tmp_path / "wt"))
    assert QueuedMerge(str(tmp_path / "wt"), "b", "/w", lambda _s: ({"merged": True}, ""), lambda _o: None).ahead == 1
    ahead.go.set()


def test_a_merge_that_breaks_is_told_and_lets_the_next_one_go(repo):
    outcomes, ready = [], threading.Event()
    ready.set()

    def broken(_stopped):
        raise RuntimeError("no such thing")
    for land in (broken, lambda _stopped: ({"merged": True}, "")):
        QueuedMerge(str(repo), "b", "/w", land, outcomes.append).start(ready)
    wait_for(lambda: len(outcomes) == 2)
    assert "RuntimeError: no such thing" in outcomes[0][0]["why_not_merged"] and outcomes[1][0] == {"merged": True}


# ---------- the worker's chat ----------

def test_a_worker_with_a_queued_merge_is_not_called_done_and_says_what_closing_does(short_home, live, repo, monkeypatch):
    from tests.terminal.sessions.test_outcomes import boss_chat, both, send, soon, worker_chat

    facts = {"merged": False, "queued": True, "why_not_merged": "it's queued to merge", "branch": "modulus/coding-1",
             "worktree": "/the/folder"}

    def answer(text, _event, on_event):
        on_event({"event": "merge", "step": "merge", **facts})
        return f"did {text}"
    chat, (boss, got) = worker_chat(answer), boss_chat()

    async def _run():
        ahead = Ahead(repo)
        ahead.go.set()
        await soon(lambda: not merge_queue.going())
        async with both(chat, boss):
            QueuedMerge(str(repo), "modulus/coding-1", "/the/folder", lambda _s: ({"merged": True}, ""),
                        lambda outcome: push_merge(BOSS, "modulus/coding-1", *outcome, session_id=WORKER, task_id=1)
                        ).start(threading.Event())
            send("add g")
            assert await soon(lambda: got)
            assert "Queued to merge: the work is on branch modulus/coding-1, in /the/folder." in got[0]
            assert "Idle, but 1 merge is still going (modulus/coding-1)." in got[0] and "nothing queued" not in got[0]
            app = chat._textual_app
            app._request_quit()
            assert "1 merge is still going (modulus/coding-1); quit and leave it unmerged?" in app._quit_confirm["question"]
            app._quit_confirm = None
            assert chat.handle("/restart") is True and chat.restart_argv is None
            # Closing the worker tells the coordinator
            chat._tell_closing()
            assert await soon(lambda: len(got) == 2)
    asyncio.run(_run())
    assert "The queued merge of modulus/coding-1 ended." in got[1] and "session closed before its merge ended" in got[1]


def test_closing_a_pane_whose_session_has_a_queued_merge_says_so(repo, monkeypatch):
    from code_tools.coordination import rex

    monkeypatch.setenv("REX_BLOCK", "block:pane-2")
    ahead = Ahead(repo)
    monkeypatch.setattr(rex, "_rex_available", lambda: "rex")
    monkeypatch.setattr(rex, "_run", lambda *_args, **_kwargs: (0, ""))
    monkeypatch.setattr(rex, "_rex_panes", {"pane-2", "pane-3"})
    assert "modulus/other" in rex.close_terminal("pane-2")
    assert rex.close_terminal("pane-3") == "closed Rex pane pane-3"
    ahead.go.set()
