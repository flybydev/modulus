# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tests for show_change, the coordinator's look at what a worker changed (code_tools/changes.py): only the worker's own
change, before and after it's merged, whole in parts, and what a redone branch has that the one before it hadn't. The
branches are made and merged by the code that does it for a worker.
"""

import json
import subprocess
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from modulus.core.build import load_function
from modulus.core.resources.agent import WORKSPACE_OVERRIDE
from modulus.core.runs import RunStore
from modulus.core.worktree import _snapshot_working_tree, merge_flow_branch
from tests.test_code import _template_home as _template_home
from tests.test_escalation import _home as _home
from tests.test_escalation import working_flow as working_flow

ROOT = Path(__file__).resolve().parent.parent
CHANGES = load_function(str(ROOT / "modulus/templates/home/functions/code.show_change")).__globals__
LINES = "".join(f"line {n}\n" for n in range(1, 41))


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A checkout with a file of the person's that no commit has, seen from the home project."""
    folder = tmp_path / "repo"
    folder.mkdir()
    _git(folder, "init", "-qb", "main")
    _git(folder, "config", "user.name", "t")
    _git(folder, "config", "user.email", "t@t")
    (folder / "a.txt").write_text(LINES)
    (folder / "b.txt").write_text(LINES)
    _git(folder, "add", "-A")
    _git(folder, "commit", "-qm", "start")
    (folder / "uv.lock").write_text("the person's\n")
    home = tmp_path / "project"
    home.mkdir()
    monkeypatch.chdir(home)
    token = WORKSPACE_OVERRIDE.set(str(folder))
    yield folder
    WORKSPACE_OVERRIDE.reset(token)


def _worktree(repo, name):
    """A worker's worktree and branch, started from the checkout as it is, uncommitted files included."""
    folder, branch = repo.parent / name, f"modulus/coding-{name}"
    _git(repo, "worktree", "add", "-q", "-b", branch, str(folder), _snapshot_working_tree(str(repo)))
    return folder, branch


def _edit(folder, name="a.txt", old="line 3\n", new="line three\n", commit="work"):
    (folder / name).write_text((folder / name).read_text().replace(old, new))
    if commit:
        _git(folder, "add", "-A")
        _git(folder, "commit", "-qm", commit)


def _on_main(repo, name="b.txt", old="line 9\n", new="line nine\n"):
    (repo / name).write_text((repo / name).read_text().replace(old, new))
    _git(repo, "commit", "-qm", "main moves", "--", name)


def _record(session, branch, landed=None, run="r1"):
    record = RunStore(Path("."), "code").create(run, "chat", "do it", session)
    record.finish("done", 0.0, [{"step": "coding", "steps": [{"step": "merge", "output": json.dumps(
        {"verdict": "queued", "merge": {"merged": False, "queued": True, "branch": branch, "worktree": "/gone"}})}]}])
    if landed:
        record.set(merged_commit=landed)


show = CHANGES["show_change"]


def test_only_the_workers_own_change_is_shown_after_main_was_merged_in(repo):
    folder, branch = _worktree(repo, "11112222")
    _edit(folder)
    _on_main(repo)
    _git(folder, "merge", "-q", "--no-edit", "main")
    for name in (branch, "11112222"):
        listed = show(name)
        assert "1 file changed:\n- a.txt (+1 -1)" in listed and "not merged into main" in listed
        assert "uv.lock" not in listed and "b.txt" not in listed
    diff = show(branch, file="a.txt")
    assert "-line 3\n+line three\n" in diff and "nine" not in diff


def test_work_that_isnt_committed_yet_is_shown_and_left_as_it_is(repo):
    folder, branch = _worktree(repo, "11112222")
    _edit(folder, commit="")
    (folder / "new.txt").write_text("new\n")
    before = _git(folder, "status", "--porcelain"), _git(repo, "for-each-ref")
    listed = show(branch)
    assert "2 of its files aren't committed yet" in listed and "- new.txt (new, +1 -0)" in listed and "- a.txt (+1 -1)" in listed
    assert (_git(folder, "status", "--porcelain"), _git(repo, "for-each-ref")) == before


def test_a_change_is_still_shown_once_it_has_landed_and_its_branch_is_gone(repo):
    folder, branch = _worktree(repo, "11112222")
    base = _git(folder, "rev-parse", "HEAD")
    _edit(folder, commit="part 1")
    _edit(folder, old="line 30\n", new="line thirty\n", commit="part 2")
    _on_main(repo)
    landed = []
    ok, said = merge_flow_branch(str(repo), "main", branch, worktree=str(folder), base=base, on_landed=landed.append)
    assert ok and not _git(repo, "branch", "--list", branch), said
    _record("abcd12345678", branch, *landed)
    _on_main(repo, new="line 9, again\n", old="line nine\n")
    for name in (branch, "11112222", "abcd1234"):
        # Both of its commits, and nothing of main's from before or after them
        assert "- a.txt (+2 -2)" in show(name) and "merged into main as" in show(name) and "b.txt" not in show(name)
    assert "(session abcd12345678)" in show("abcd1234")


def test_the_commit_a_change_landed_as_stands_for_all_of_it(repo):
    folder, branch = _worktree(repo, "11112222")
    base = _git(folder, "rev-parse", "HEAD")
    _edit(folder, commit="part 1")
    _edit(folder, old="line 30\n", new="line thirty\n", commit="part 2")
    _on_main(repo)
    landed = []
    ok, said = merge_flow_branch(str(repo), "main", branch, worktree=str(folder), base=base, on_landed=landed.append)
    assert ok, said
    assert "only this one commit" in show(landed[0])     # no run is known to have landed as it
    _record("abcd12345678", branch, *landed)
    for name in (landed[0], landed[0][:10]):
        assert "- a.txt (+2 -2)" in show(name) and "merged into main as" in show(name)
    assert "Both versions make the same change" in show(branch, compare_with=landed[0])


def test_what_isnt_utf8_can_still_be_sent_and_saved(repo):
    folder, branch = _worktree(repo, "11112222")
    (folder / "latin.txt").write_bytes(b"caf\xe9\n")
    for said in (show(branch), show(branch, file="latin.txt"), show(branch, file="all")):
        said.encode("utf-8")
    assert "+caf\ufffd\n" in show(branch, file="latin.txt")


def test_a_session_means_its_last_request_that_changed_something(repo):
    folder, branch = _worktree(repo, "11112222")
    _edit(folder)
    _record("abcd12345678", branch)
    record = RunStore(Path("."), "code").create("r2", "chat", "a question", "abcd12345678")
    record.finish("yes", 0.0, [{"step": "ask", "output": "yes"}])
    # Another session that only speaks of the branch
    _record("ffff00001111", "modulus/coding-none", run="r3")
    assert "- a.txt (+1 -1)" in show("abcd1234")
    with pytest.raises(ValueError, match="no change of 'ffff0000'"):
        show("ffff0000")


def test_a_redone_change_is_compared_with_the_one_that_was_checked(repo):
    first, old = _worktree(repo, "11112222")
    _edit(first)
    _on_main(repo)
    second, new = _worktree(repo, "33334444")
    _edit(second, commit="the same again")
    assert "Both versions make the same change" in show(new, compare_with=old)
    _edit(second, "b.txt", "line 20\n", "line twenty\n", "and a fix")
    listed = show(new, compare_with=old)
    assert "1 file changed:\n- b.txt (+1 -1)" in listed
    diff = show(new, file="b.txt", compare_with=old)
    assert "+line twenty" in diff and "nine" not in "".join(line for line in diff.splitlines() if line[:1] in "+-")


def test_where_the_checked_version_doesnt_fit_any_more_is_said(repo):
    first, old = _worktree(repo, "11112222")
    _edit(first)
    _on_main(repo, "a.txt", "line 3\n", "line 3 of main\n")
    second, new = _worktree(repo, "33334444")
    _edit(second, old="line 3 of main\n", new="line three of main\n")
    diff = show(new, file="a.txt", compare_with=old)
    assert "doesn't fit where this one starts in a.txt" in diff and "+line three of main" in diff


@given(st.lists(st.text(st.sampled_from("ab@ +-\u2028\r"), max_size=60), max_size=40), st.integers(20, 200))
def test_the_parts_of_a_diff_are_all_of_it_and_no_line_is_cut(lines, size):
    diff = "".join(f"{line}\n" for line in lines)
    parts = CHANGES["_parts"](diff, size)
    assert "".join(parts) == diff
    assert all(part.endswith("\n") and (len(part) <= size or part.count("\n") == 1) for part in parts)


def test_a_long_file_comes_in_parts(repo):
    folder, branch = _worktree(repo, "11112222")
    text = "".join(f"value {n} = {'x' * 40}\n" for n in range(900))
    (folder / "long.txt").write_text(text)
    (folder / "one.txt").write_text("y" * 30_000)
    listed = show(branch)
    assert "- long.txt (new, +900 -0, 5 parts)" in listed
    parts = [show(branch, file="long.txt", part=n) for n in range(1, 6)]
    assert "go on with part=2" in parts[0] and "go on" not in parts[-1]
    assert [line[1:] for one in parts for line in one.splitlines() if line.startswith("+value")] == text.splitlines()
    assert "y" * 30_000 in "".join(show(branch, file="one.txt", part=n) for n in (1, 2))
    with pytest.raises(ValueError, match="no part 9: it has 5"):
        show(branch, file="long.txt", part=9)


def test_a_file_that_may_hold_secrets_is_named_but_not_shown(repo):
    folder, branch = _worktree(repo, "11112222")
    (folder / ".env").write_text("TOKEN=abc\n")
    _edit(folder)
    assert "- .env (new, +1 -0, may hold secrets, not shown)" in show(branch)
    assert "TOKEN" not in show(branch, file="all") and "line three" in show(branch, file="all")
    with pytest.raises(ValueError, match="may hold secrets"):
        show(branch, file=".env")


def test_renamed_deleted_and_binary_files_are_listed_for_what_they_are(repo):
    folder, branch = _worktree(repo, "11112222")
    _git(folder, "mv", "a.txt", "ä b.txt")
    (folder / "b.txt").unlink()
    (folder / "c.bin").write_bytes(b"\0\1\2" * 50)
    listed = show(branch)
    assert "- ä b.txt (renamed from a.txt, +0 -0)" in listed and "- b.txt (deleted, +0 -40)" in listed
    assert "- c.bin (new, binary)" in listed and "rename from a.txt" in show(branch, file="ä b.txt")


@pytest.mark.parametrize("wanted", ["nothing-here", "--output=x", "a;b", ""])
def test_a_name_that_means_nothing_is_refused(repo, wanted):
    with pytest.raises(ValueError):
        show(wanted)


def test_a_file_it_doesnt_change_is_answered_with_those_it_does(repo):
    folder, branch = _worktree(repo, "11112222")
    _edit(folder)
    with pytest.raises(ValueError, match=r"doesn't change b.txt. It changes:\n- a.txt"):
        show(branch, file="b.txt")


def test_the_coordinator_has_the_tool_and_it_only_reads(working_flow):
    _, agents = working_flow
    assert agents["coordinator"].tools["show_change"].read_only

