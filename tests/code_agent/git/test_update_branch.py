# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""update_branch: a flow branch brought up to a main that moved, and what the rest of the flow sees afterwards."""

import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from modulus.core.git.worktree import LEFTOVER_MESSAGE, SNAPSHOT_MESSAGE, _commit_leftovers
from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
from tests.code_agent.test_code import code

START = "one\ntwo\nthree\nfour\nfive\nsix\nseven\n"
OURS = START.replace("seven", "seven by the branch")
MAINS = START.replace("one", "one by main")
BOTH = OURS.replace("one", "one by main")
CLASH = START.replace("seven", "seven by main")


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def _commit(cwd, message, **files):
    for stem, text in files.items():
        (cwd / f"{stem}.txt").write_text(text)
        _git(cwd, "add", f"{stem}.txt")
    _git(cwd, "commit", "-qm", message)


class Request:
    """A request's worktree, inside the flow's context; with `snapshot`, made from a checkout with an untracked file."""

    def __init__(self, repo, wt, base):
        self.repo, self.wt, self.base = repo, wt, base
        self.ctx = SimpleNamespace(outputs={"route": '{"route": "task"}', "lead": "Done."}, step="check",
                                   request="Do the work")

    def begin(self):
        code("baseline")("Do the work", self.ctx)

    def update(self, action="update"):
        return code("update_branch")(action)

    def check(self):
        self.ctx.step = "check"
        return json.loads(code("check")("", self.ctx))

    def merge(self):
        self.ctx.step = "merge"
        return json.loads(code("merge")("", self.ctx))

    def state(self):
        """The branch, and every file git doesn't ignore."""
        names = _git(self.wt, "ls-files", "--cached", "--others", "--exclude-standard").splitlines()
        return _git(self.wt, "rev-parse", "HEAD"), {n: (self.wt / n).read_text() for n in names if (self.wt / n).exists()}

    def diff(self):
        command, new, _ = code("changes_since_baseline")()
        return _git(self.wt, *command.split()[1:], "--name-only").split(), new


@pytest.fixture
def make(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("CODE_CHECK_COMMANDS", "[]")
    monkeypatch.setenv("CODE_TEST_COMMAND", "true")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@t")
    _commit(repo, "shared file", shared=START)
    tokens = []

    def started(snapshot=False):
        wt, base = tmp_path / "wt", None
        _git(repo, "worktree", "add", "-q", "-b", "flow", str(wt))
        if snapshot:
            (repo / "ideas.txt").write_text("my notes\n")
            _commit(wt, SNAPSHOT_MESSAGE, ideas="my notes\n")
            base = _git(wt, "rev-parse", "HEAD")
        for var, value in ((ORIGIN_BASE, base), (ORIGIN_WORKSPACE, str(repo)), (WORKSPACE_OVERRIDE, str(wt)),
                           (ORIGIN_BRANCH, _git(repo, "branch", "--show-current"))):
            tokens.append((var, var.set(value)))
        request = Request(repo, wt, base)
        request.begin()
        return request
    yield started
    for var, token in reversed(tokens):
        var.reset(token)


def _edit(request, name, text):
    code("read_file")(name) if (request.wt / name).exists() else None
    code("write_file")(name, text)


def _assert_lands_as_one_clean_change(request, files, shared, snapshot):
    before = _git(request.repo, "rev-parse", "HEAD")
    assert request.check()["passed"]
    report = request.merge()
    assert report["merge"]["merged"], report
    assert _git(request.repo, "rev-parse", "HEAD^@") == before
    assert _git(request.repo, "diff", "--name-only", before, "HEAD").split() == files
    assert (request.repo / "shared.txt").read_text() == shared
    assert "main.txt" not in report["answer"]                    # main's change isn't said to be this one's
    assert _git(request.repo, "status", "--porcelain") == ("?? ideas.txt" if snapshot else "")
    assert not _git(request.repo, "branch", "--list", "flow")


@pytest.mark.parametrize("snapshot", [False, True])
@pytest.mark.parametrize("committed", [False, True])
def test_an_update_without_conflicts_keeps_the_work_and_lands_only_it(make, repo, snapshot, committed):
    request = make(snapshot)
    if committed:
        _commit(request.wt, "Add the first part", first="first\n")
    _edit(request, "shared.txt", OURS)
    _edit(request, "work.txt", "work\n")
    _commit(repo, "main moved", shared=MAINS, main="main\n")
    checkout = _git(repo, "status", "--porcelain"), _git(repo, "rev-parse", "HEAD")

    said = request.update()

    assert "No conflicts" in said and "baseline moved along" in said, said
    assert (request.wt / "shared.txt").read_text() == BOTH and (request.wt / "main.txt").read_text() == "main\n"
    assert _git(request.wt, "status", "--porcelain").split("\n") == ["M shared.txt", "?? work.txt"]
    assert (_git(repo, "status", "--porcelain"), _git(repo, "rev-parse", "HEAD")) == checkout
    mine = [*(["first.txt"] if committed else []), "shared.txt"]
    assert request.diff() == (mine, ["work.txt"])
    assert code("changed_files_since_baseline")() == [*mine, "work.txt"]
    assert "Nothing to do" in request.update()
    _assert_lands_as_one_clean_change(request, [*mine, "work.txt"], BOTH, snapshot)


def _conflicting(make, repo, snapshot=False, committed=False):
    request = make(snapshot)
    if committed:
        _commit(request.wt, "Change seven", shared=OURS)
    else:
        _edit(request, "shared.txt", OURS)
    _edit(request, "work.txt", "work\n")
    _commit(repo, "main moved", shared=CLASH, main="main\n")
    return request


@pytest.mark.parametrize("snapshot", [False, True])
@pytest.mark.parametrize("committed", [False, True])
def test_conflicts_are_listed_and_block_the_check_until_they_are_settled(make, repo, snapshot, committed):
    request = _conflicting(make, repo, snapshot, committed)
    said = request.update()
    assert "1 file in conflict" in said and "shared.txt" in said and "main.txt" not in said, said
    assert "<<<<<<<" in (request.wt / "shared.txt").read_text()
    assert "<<<<<<<" not in _git(request.wt, "show", "HEAD:shared.txt")      # no commit holds the markers
    report = request.check()
    assert not report["passed"] and "shared.txt" in report["summary"] and report["verdict"] == "fix"
    with pytest.raises(ValueError, match="markers are left in shared.txt"):
        request.update("finish")
    with pytest.raises(ValueError, match="isn't finished"):
        request.update()

    settled = START.replace("seven", "seven by both")
    _edit(request, "shared.txt", settled)
    assert not request.check()["passed"]                          # settled, but not said to be
    assert "Finished" in request.update("finish")
    assert request.diff() == (["shared.txt"], ["work.txt"])
    _assert_lands_as_one_clean_change(request, ["shared.txt", "work.txt"], settled, snapshot)


def test_a_search_for_conflict_markers_that_fails_does_not_read_as_none_left(make, repo, monkeypatch):
    from code_tools.git import update_branch

    request = _conflicting(make, repo)
    request.update()
    real = update_branch.git

    def failing(folder, *args, **options):
        if args[0] == "grep":
            return subprocess.CompletedProcess(args, 128, "", "fatal: unable to read tree")
        return real(folder, *args, **options)
    with monkeypatch.context() as patched:
        patched.setattr(update_branch, "git", failing)
        with pytest.raises(ValueError, match="unable to read tree"):
            request.update("finish")
        report = request.check()
        assert not report["passed"] and "unable to read tree" in report["summary"], report
    # The update still waits, with its markers found again
    with pytest.raises(ValueError, match="markers are left in shared.txt"):
        request.update("finish")


@pytest.mark.parametrize("snapshot", [False, True])
@pytest.mark.parametrize("committed", [False, True])
def test_put_back_restores_everything_and_keeps_what_was_settled(make, repo, snapshot, committed):
    request = _conflicting(make, repo, snapshot, committed)
    before, diff = request.state(), request.diff()
    request.update()
    _edit(request, "shared.txt", "half settled\n")
    said = request.update("put_back")
    assert request.state() == before and request.diff() == diff
    aside = said.partition("kept in commit ")[2].split()[0]
    assert _git(request.wt, "show", f"{aside}:shared.txt") == "half settled"
    with pytest.raises(ValueError, match="no update is waiting"):
        request.update("put_back")
    code("undo_to_checkpoint")()                                  # /undo's contents are the old ones again too
    assert (request.wt / "shared.txt").read_text() == (OURS if committed else START)


def test_a_file_deleted_on_main_and_changed_here_is_a_conflict_without_markers(make, repo):
    request = make()
    _edit(request, "shared.txt", OURS)
    _git(repo, "rm", "-q", "shared.txt")
    _git(repo, "commit", "-qm", "drop it")
    said = request.update()
    assert "shared.txt deleted in" in said, said
    assert (request.wt / "shared.txt").read_text() == OURS
    assert not request.check()["passed"]
    request.update("finish")
    assert request.check()["passed"]


def test_an_update_stopped_before_it_is_finished_still_blocks_the_next_check(make, repo):
    """The worktree's closing commits what is there, and a new process has no memory of the update."""
    from code_tools.git import update_branch

    request = _conflicting(make, repo)
    before = request.state()
    request.update()
    assert _commit_leftovers(str(request.wt), "flow", f"{LEFTOVER_MESSAGE} r1") is None
    update_branch._before_update.clear()
    assert not request.check()["passed"]
    request.update("put_back")
    assert request.state() == before


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("snapshot", [False, True])
def test_an_update_put_back_by_a_later_request_leaves_nothing_of_main(make, repo, snapshot, restarted):
    """The baseline was taken again with main in the branch, and /undo's contents on disk had come along with main."""
    from code_tools.git import rewind, update_branch
    from code_tools.state import _baseline

    request = _conflicting(make, repo, snapshot)
    before, diff = request.state(), request.diff()
    request.update()
    assert _commit_leftovers(str(request.wt), "flow", f"{LEFTOVER_MESSAGE} r1") is None
    if restarted:
        update_branch._before_update.clear()
        _baseline.clear()
    request.begin()
    request.update("put_back")
    assert request.state() == before and request.diff() == diff
    assert code("changed_files_since_baseline")() == ["shared.txt", "work.txt"]
    rewind.restore(0, into=request.wt)
    assert (request.wt / "shared.txt").read_text() == START and not (request.wt / "work.txt").exists()
    assert not list((repo / ".modulus" / "rewind").glob("update-*"))


def test_what_was_said_about_full_runs_goes_with_the_old_files_and_comes_back_with_them(make, repo):
    from code_tools.state import _baseline

    request = _conflicting(make, repo)
    key = request.wt.resolve()
    full_runs = {"full_run_due": True, "full_tree": "a" * 40, "merge_run": "Checked at the merge: 3 passed",
                 "merge_flaky": ["tests/test_a.py::test_a"]}
    _baseline[key].update(full_runs)
    request.update()
    assert not full_runs.keys() & _baseline[key].keys()
    request.update("put_back")
    assert {name: _baseline[key].get(name) for name in full_runs} == full_runs


def test_static_findings_main_brought_in_are_not_the_requests(make, repo, tmp_path, monkeypatch):
    """The findings known from before the update are dropped, and worked out again on the new base."""
    from code_tools.state import _baseline

    request = make()
    lint = tmp_path / "lint.py"
    lint.write_text("import pathlib, sys\nfound = [f'{f}:1:1: F401 {w}' for f in ['shared.txt']\n"
                    "         for w in pathlib.Path(f).read_text().split() if w in ('OLD', 'MAINS', 'OURS')]\n"
                    "print('\\n'.join(found))\nsys.exit(bool(found))\n")
    monkeypatch.setenv("CODE_CHECK_COMMANDS", f"{sys.executable} {lint}")
    # Not a documentation file, which would skip the checks
    _edit(request, "work.py", "x = 1\n")
    _edit(request, "shared.txt", START.replace("seven", "seven OURS"))
    assert request.check()["new_failures"] == ["shared.txt | F401 | OURS"]
    assert _baseline[request.wt.resolve()]["check_findings"] == []
    _commit(repo, "main moved", shared=START.replace("one", "one MAINS"))
    request.update()
    assert "check_findings" not in _baseline[request.wt.resolve()]
    assert request.check()["new_failures"] == ["shared.txt | F401 | OURS"]
    assert _baseline[request.wt.resolve()]["check_findings"] == ["shared.txt | F401 | MAINS"]


@pytest.mark.parametrize("conflict", [False, True])
def test_undo_takes_back_the_requests_change_and_not_mains(make, repo, conflict):
    request = make()
    _edit(request, "shared.txt", OURS)
    main = CLASH if conflict else MAINS
    _commit(repo, "main moved", shared=main)
    request.update()
    if conflict:
        _edit(request, "shared.txt", "settled\n")
        request.update("finish")
    code("undo_to_checkpoint")()
    assert (request.wt / "shared.txt").read_text() == main


def test_undo_of_the_merged_request_leaves_mains_change_in_the_checkout(make, repo):
    from code_tools.git import rewind

    request = make()
    _edit(request, "shared.txt", OURS)
    _commit(repo, "main moved", shared=MAINS)
    request.update()
    assert request.check()["passed"] and request.merge()["merge"]["merged"]
    assert (repo / "shared.txt").read_text() == BOTH
    rewind.restore(0)
    assert (repo / "shared.txt").read_text() == MAINS


def test_the_persons_files_in_conflict_with_main_stop_the_update_before_it_starts(make, repo):
    request = make(snapshot=True)
    _edit(request, "work.txt", "work\n")
    (repo / "ideas.txt").unlink()
    _commit(repo, "other ideas", ideas="main's ideas\n")
    before = request.state()
    with pytest.raises(ValueError, match="own uncommitted files.*ideas.txt"):
        request.update()
    assert request.state() == before


def test_an_ignored_file_in_the_way_is_not_overwritten(make, repo):
    request = make()
    exclude = repo / ".git" / "info" / "exclude"
    exclude.write_text(exclude.read_text() + "local.txt\n")
    (request.wt / "local.txt").write_text("mine\n")
    (repo / "local.txt").write_text("main's\n")
    _git(repo, "add", "-f", "local.txt")
    _git(repo, "commit", "-qm", "track it")
    before = request.state()
    with pytest.raises(ValueError, match="in the way: local.txt"):
        request.update()
    assert request.state() == before and (request.wt / "local.txt").read_text() == "mine\n"
    assert request.check()["passed"]                              # and no update is left waiting


def test_an_ignored_file_where_main_adds_a_folder_is_not_overwritten(make, repo):
    request = make()
    exclude = repo / ".git" / "info" / "exclude"
    exclude.write_text(exclude.read_text() + "/local\n")
    (request.wt / "local").write_text("mine\n")
    (repo / "local").mkdir()
    (repo / "local" / "x.txt").write_text("main's\n")
    _git(repo, "add", "-f", "local/x.txt")
    _git(repo, "commit", "-qm", "add a folder")
    with pytest.raises(ValueError, match="in the way: local"):
        request.update()
    assert (request.wt / "local").read_text() == "mine\n"


@pytest.mark.parametrize("failing", ["reset", "baseline"])
def test_an_update_cut_off_after_the_files_changed_can_only_be_put_back(make, repo, monkeypatch, failing):
    from code_tools.git import update_branch

    request = _conflicting(make, repo, committed=True)
    before, diff, run = request.state(), request.diff(), update_branch._out

    def fails(*args):
        if failing == "baseline" or args[0] == "reset":
            raise RuntimeError("index.lock exists")
        return run(*args)
    with monkeypatch.context() as patched:
        patched.setattr(update_branch, "_out" if failing == "reset" else "_move_baseline", fails)
        with pytest.raises(ValueError, match="cut off.*index.lock exists.*put_back"):
            request.update()
    assert not request.check()["passed"]                          # the markers can't land
    _edit(request, "shared.txt", "settled\n")
    with pytest.raises(ValueError, match="cut off"):
        request.update("finish")
    request.update("put_back")
    assert request.state() == before and request.diff() == diff


def test_updating_twice_still_shows_only_the_requests_change(make, repo):
    request = make(snapshot=True)
    _edit(request, "work.txt", "work\n")
    for text in ("main\n", "main again\n"):
        _commit(repo, "main moved", main=text)
        request.update()
    assert request.diff() == ([], ["work.txt"])
    # And for the conversation's next request, which carries on from the branch
    _commit(request.wt, "Add the work", work="work\n")
    request.begin()
    assert request.diff() == (["work.txt"], [])


def test_a_test_main_broke_does_not_count_against_the_change(make, repo, monkeypatch):
    """The old base's results are dropped: there the test passed, so its failure would look like the change's."""
    import sys

    from modulus.core import settings

    settings.set_var("TEST_SCOPE", "full")                       # the check runs them, not the merge
    monkeypatch.setenv("CODE_TEST_COMMAND", f"{sys.executable} -m pytest -q -p no:cacheprovider tests/test_main.py")
    (repo / "tests" / "test_main.py").write_text("def test_main():\n    pass\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "a test")
    request = make()
    from code_tools.state import _baseline
    _baseline[request.wt.resolve()].update(failing=[], ok=True, summary="1 passed")
    _edit(request, "work.txt", "work\n")
    _edit(request, "work.py", "x = 1\n")
    (repo / "tests" / "test_main.py").write_text("def test_main():\n    assert False\n")
    _git(repo, "commit", "-qam", "main breaks it")
    request.update()
    report = request.check()
    assert report["passed"] and "1 failed" in report["summary"], report


def test_it_refuses_outside_a_flow_worktree_and_during_a_merge_by_hand(make, repo):
    request = _conflicting(make, repo, committed=True)
    token = WORKSPACE_OVERRIDE.set(str(repo))
    try:
        with pytest.raises(ValueError, match="isn't a flow worktree"):
            request.update()
    finally:
        WORKSPACE_OVERRIDE.reset(token)
    subprocess.run(["git", "merge", "-q", _git(repo, "branch", "--show-current")], cwd=request.wt, capture_output=True)
    with pytest.raises(ValueError, match="git merge is under way"):
        request.update()


# Not merged by hand from a snapshot: that would commit the person's files
@pytest.mark.parametrize("snapshot, how", [(False, "merged"), (False, "squashed"), (True, "squashed")])
def test_work_that_is_on_main_already_ends_as_merged(make, repo, snapshot, how):
    request = make(snapshot)
    _commit(request.wt, "Add the work", work="work\n")
    if how == "merged":
        _git(repo, "merge", "-q", "--ff-only", "flow")
    else:
        _commit(repo, "The work, landed another way", work="work\n")
        _commit(repo, "main moved on", main="main\n")
    head = _git(repo, "rev-parse", "HEAD")
    assert request.check()["passed"]
    report = request.merge()
    assert report["verdict"] == "merged" and "already on" in report["answer"], report
    # Merged by hand, nothing on the branch tells what the change was
    proof = {"tests": {"scope": "none"}, "files": {"count": 1, "paths": ["work.txt"]}} if how == "squashed" else {}
    assert report["merge"] == {"merged": True, "branch": _git(repo, "branch", "--show-current"), "commit": head, **proof}
    assert _git(repo, "rev-parse", "HEAD") == head                # no empty commit on top
    assert _git(repo, "status", "--porcelain") == ("?? ideas.txt" if snapshot else "")


def test_a_request_that_only_updated_its_branch_changed_nothing(make, repo):
    request = make()
    _commit(repo, "main moved", main="main\n")
    request.update()
    assert request.check()["passed"]
    assert request.merge()["merge"] == {"merged": False, "why_not_merged": "nothing changed"}
