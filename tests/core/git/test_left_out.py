# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
No line goes missing unsaid when a branch lands: what the repository's own merge settings leave out is named, with the
branch kept, and random edits of the branch, of main and of the person are all accounted for.
"""
import os
import random
import shutil
import subprocess
from pathlib import Path

import pytest

from modulus.core.git.merging import apply_flow_branch, merge_flow_branch
from modulus.core.git.tidying import tidy_flow_branches
from modulus.core.git.worktree import snapshot_working_tree
from tests.support.git_repos import commit_all, commit_texts, flow_branches, git, init_repo
from tests.support.merge_queue import told

LINES = [f"line {n}" for n in range(1, 9)]
BRANCH = "modulus/coding-0123abcd"


def _with(line, after):
    """The file with `line` put in after its line number `after`."""
    return "\n".join([*LINES[:after], line, *LINES[after:]]) + "\n"


def _settings(repo, driver="ours"):
    git(repo, "config", "merge.ours.driver", "true")
    (repo / ".gitattributes").write_text(f"notes.txt merge={driver}\n")
    (repo / "notes.txt").write_text("\n".join(LINES) + "\n")
    commit_all(repo, "the notes")


def _land(repo, tree, how, work, drops=False):
    """A branch that changes the notes to `work` while main adds a line of its own, landed as `how` says."""
    main, base = git(repo, "branch", "--show-current"), None
    if how in ("replayed", "applied"):
        (repo / "mine.txt").write_text("the person's\n")
        base = snapshot_working_tree(str(repo))
    git(repo, "worktree", "add", "-q", "-b", BRANCH, str(tree), base or "HEAD")
    if how != "plain":
        commit_texts(repo, "elsewhere", other="o\n")
    if how in ("flattened", "applied", "uncommitted"):
        commit_texts(tree, "first", feature="f\n")
        git(tree, "merge", "-q", "--no-edit", main)
    if drops:
        git(tree, "rm", "-q", ".gitattributes")
    commit_texts(tree, "the work", notes=work)
    commit_texts(repo, "main moved", notes=_with("MAIN", 2))
    if how == "uncommitted":
        files, error, said, _ = apply_flow_branch(str(repo), main, BRANCH, base)
        return not error, said

    def needs_the_persons(folder, changed):
        return None if (Path(folder) / "mine.txt").exists() else "no file"
    return merge_flow_branch(str(repo), main, BRANCH, worktree=str(tree), base=base,
                             verify=needs_the_persons if how == "applied" else None)


@pytest.mark.parametrize("how", ["plain", "flattened", "replayed", "applied", "uncommitted"])
def test_a_line_a_merge_driver_leaves_out_is_named_and_can_be_put_back_from_the_kept_branch(repo, tmp_path, how):
    _settings(repo)
    landed, said = _land(repo, tmp_path / "tree", how, _with("WORKER", 7))
    assert landed and "notes.txt (merge=ours, 1 line)" in said and f"branch {BRANCH}-left-out:" in said
    assert (repo / "notes.txt").read_text() == _with("MAIN", 2)
    # Git calls it merged, and its worktree has let go of it: a request that tidies up leaves it all the same
    git(repo, "worktree", "remove", "--force", str(tmp_path / "tree"))
    tidy_flow_branches(str(repo), git(repo, "branch", "--show-current"))
    assert flow_branches(repo) == [f"{BRANCH}-left-out"]
    show, back = said.split("`")[1], said.split("`")[3]
    subprocess.run(f"{show} {back}", shell=True, check=True)
    assert [line for line in (repo / "notes.txt").read_text().splitlines() if line not in LINES] == ["MAIN", "WORKER"]


@pytest.mark.parametrize("driver, work, said", [
    ("union", _with("WORKER", 2), None), ("ours", _with("MAIN", 2), None), ("text", _with("WORKER", 7), None),
    ("ours", _with("MAIN", 7), "(merge=ours, 1 line)"),
    ("union", "\n".join(LINES[:1] + LINES[3:]) + "\n", "(merge=union, 2 lines)"),
    ("ours", "\n".join(reversed(LINES)) + "\n", "(merge=ours, the order or spacing of its lines)")],
    ids=["both stay", "main has it too", "no driver", "main has it elsewhere", "a removed line is back", "lines moved"])
def test_a_branch_is_kept_only_for_what_a_driver_really_left_out(repo, tmp_path, driver, work, said):
    _settings(repo, driver)
    landed, why = _land(repo, tmp_path / "tree", "plain", work)
    assert landed and (said in why if said else "left part" not in why), why
    assert bool(flow_branches(repo)) is bool(said)


@pytest.mark.parametrize("old_git", [False, True])
def test_a_picture_and_the_text_beside_it_are_both_named_also_by_an_older_git(repo, tmp_path, monkeypatch, old_git):
    _settings(repo)
    if old_git:         # before 2.40, which brought these two options
        (tmp_path / "git").write_text('#!/bin/sh\ncase " $* " in *" --merge-base="*|*" --source="*) exit 129;; esac\n'
                                      f'exec {shutil.which("git")} "$@"\n')
        (tmp_path / "git").chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    (repo / ".gitattributes").write_text("* merge=ours\n")
    (repo / "picture.txt").write_text("\0\n")
    commit_all(repo, "a picture")
    git(repo, "worktree", "add", "-q", "-b", BRANCH, str(tmp_path / "tree"))
    for folder, mark in ((tmp_path / "tree", "WORKER"), (repo, "MAIN")):
        commit_texts(folder, mark, picture=f"\0{mark}\n", notes=_with(mark, 2), **{mark: "only here\n"})
    said = merge_flow_branch(str(repo), git(repo, "branch", "--show-current"), BRANCH, worktree=str(tmp_path / "tree"))[1]
    assert "out: notes.txt (merge=ours, 1 line), picture.txt (merge=ours, its contents, which aren't text). All" in said
    assert flow_branches(repo) == [f"{BRANCH}-left-out"]


@pytest.mark.parametrize("how", ["by hand", "on landing", "put back", "main took it back"])
def test_what_main_itself_loses_to_a_driver_is_told_without_keeping_the_branch(repo, tmp_path, how):
    _settings(repo)
    main, tree = git(repo, "branch", "--show-current"), tmp_path / "tree"
    git(repo, "config", "merge.ours.driver", "cp %B %A" if how == "on landing" else "true")
    git(repo, "worktree", "add", "-q", "-b", BRANCH, str(tree))
    commit_texts(tree, "the work", notes=_with("WORKER", 7))
    commit_texts(repo, "main moved", notes=_with("MAIN", 2))
    if how != "on landing":
        git(tree, "merge", "-q", "--no-edit", main)
    if how == "put back":
        commit_texts(tree, "both", notes=_with("WORKER", 7).replace("line 3", "MAIN\nline 3"))
    if how == "main took it back":
        commit_texts(repo, "not that", notes=_with("MAIN", 2).replace("MAIN\n", ""))
    landed, said = merge_flow_branch(str(repo), main, BRANCH, worktree=str(tree))
    # With main's line gone on both sides, landing leaves the worker's out instead
    assert landed and bool(flow_branches(repo)) is (how == "main took it back")
    told_so = how in ("by hand", "on landing")
    assert (f"left part of what {main} had changed out" in said) is told_so, said
    if told_so:
        assert f"out: notes.txt (merge=ours, 1 line). All of it is still in the history of {main}:" in said
        subprocess.run(f"{said.split('`')[1]} {said.split('`')[3]}", shell=True, check=True)
        assert {"MAIN", "WORKER"} < {*(repo / "notes.txt").read_text().splitlines()}


@pytest.mark.parametrize("who", ["main", "the worker", "nobody"])
def test_a_line_is_not_called_left_out_when_one_side_had_it_and_changed_it(repo, tmp_path, who):
    _settings(repo)
    git(repo, "worktree", "add", "-q", "-b", BRANCH, str(tmp_path / "tree"))
    commit_texts(tmp_path / "tree", "the work", notes=_with("WORKER", 7), feature="f\n")
    if who == "nobody":         # main has only its own line there, in a file it renamed
        git(repo, "mv", "notes.txt", "renamed.txt")
        (repo / ".gitattributes").write_text("*.txt merge=ours\n")
        (repo / "renamed.txt").write_text(_with("BETTER", 7))
        commit_all(repo, "renamed")
        commit_texts(repo, "and again", renamed=_with("MAIN", 7))
    else:
        commit_texts(repo, "a part of it", notes=_with("WORKER", 7))
        commit_texts(repo if who == "main" else tmp_path / "tree", "better", notes=_with("BETTER", 7))
    git(repo, "config", "merge.ours.driver", "cp %B %A" if who == "the worker" else "true")
    said = merge_flow_branch(str(repo), git(repo, "branch", "--show-current"), BRANCH, worktree=str(tmp_path / "tree"))[1]
    if who == "nobody":
        assert "left part of the change out: renamed.txt (merge=ours, 1 line)" in said, said
    else:
        assert "left part" not in said and not flow_branches(repo) and "BETTER" in (repo / "notes.txt").read_text(), said


@pytest.mark.parametrize("by, at", [("-X ours", 2), ("-s ours", 7), ("gone in the work", 7), ("gone in the checkout", 7)])
def test_it_is_named_whatever_setting_did_it_and_when_the_change_takes_that_away(repo, tmp_path, by, at):
    options = by.startswith("-")
    _settings(repo, "text" if options else "ours")
    if options:
        git(repo, "config", f"branch.{git(repo, 'branch', '--show-current')}.mergeOptions", by)
    if by == "gone in the checkout":
        (repo / ".gitattributes").write_text("")
    said = _land(repo, tmp_path / "tree", "plain", _with("WORKER", at), drops=by == "gone in the work")[1]
    assert f"notes.txt ({f'mergeOptions {by}' if options else 'merge=ours'}, 1 line)" in said, said


def test_a_file_the_change_only_renamed_is_not_called_left_out(repo, tmp_path):
    main, tree = git(repo, "branch", "--show-current"), tmp_path / "tree"
    git(repo, "config", f"branch.{main}.mergeOptions", "--no-ff")
    commit_texts(repo, "the notes", notes="one\ntwo\nthree\n")
    # So unlike main's that git, merging the change once more, doesn't see the rename and has a conflict
    (repo / "notes.txt").write_text("the person's\ntwo\n")
    base = snapshot_working_tree(str(repo))
    git(repo, "worktree", "add", "-q", "-b", BRANCH, str(tree), base)
    git(tree, "mv", "notes.txt", "renamed.txt")
    commit_all(tree, "rename the notes")
    landed, said = merge_flow_branch(str(repo), main, BRANCH, worktree=str(tree), base=base)
    assert landed and "left part" not in said and not flow_branches(repo), said


@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.usefixtures("quick_merge_queue")
def test_the_answer_or_the_queues_report_says_what_was_left_out(gated, repo, request, queued):
    from tests.support.coding_flow import APPROVED, write_in_worktree
    _settings(repo)

    def work():
        commit_texts(repo, "main moved", notes=_with("MAIN", 2))
        return write_in_worktree({"notes.txt": _with("WORKER", 7)})
    flow = gated[0](code=[work], code_review=[APPROVED], code_commit=["Note it"])
    if queued:
        request.getfixturevalue("merging_worker")(flow, "r1", "@task note it")
    said = told()[0] if queued else flow.run("@task note it", session_id="s").output
    [kept] = flow_branches(repo)
    assert kept.endswith("-left-out") and "notes.txt (merge=ours, 1 line)" in said and f"kept on branch {kept}" in said


def _edited(rng, mark):
    """The file with a few lines replaced or added, each new one unlike any other."""
    lines = [*LINES]
    for n in range(rng.randint(1, 3)):
        at = rng.randrange(len(lines) + 1)
        lines[at:at + rng.randint(0, 1)] = [f"{mark}{n}"]
    return "\n".join(lines) + "\n"


def test_random_landings_account_for_every_line(tmp_path):
    lost, ends = [], set()
    for seed in range(24):
        rng, repo, tree = random.Random(seed), tmp_path / f"{seed}", tmp_path / f"{seed}-tree"
        init_repo(repo)
        commit_texts(repo, "start", a="\n".join(LINES) + "\n", b="\n".join(LINES) + "\n")
        main, staged, disk, work = (_edited(rng, mark) for mark in ("MAIN", "STAGED", "DISK", "WORK"))
        for text in (staged, disk) if seed % 2 else ():
            git(repo, "add", "b.txt")
            (repo / "b.txt").write_text(text)
        # One that starts from the person's files leaves the file they edit alone
        base = snapshot_working_tree(str(repo)) if seed % 4 == 3 else None
        name = "a" if base else rng.choice("ab")
        git(repo, "worktree", "add", "-q", "-b", "work", str(tree), base or "HEAD")
        commit_texts(tree, "the work", **{name: work})
        (repo / "a.txt").write_text(main)
        git(repo, "commit", "-qm", "main moved", "--", "a.txt")
        landed, said = merge_flow_branch(str(repo), "main", "work", worktree=str(tree), base=base)
        ends.add((landed, bool(seed % 2)))
        files = {"MAIN": (main, "HEAD:a.txt"), "WORK": (work, f"{'HEAD' if landed else 'work'}:{name}.txt"),
                 **({"STAGED": (staged, ":b.txt")} if seed % 2 else {})}
        lost += [(seed, line, said) for mark, (text, where) in files.items() for line in text.splitlines()
                 if line.startswith(mark) and line not in git(repo, "show", where).splitlines()]
        on_disk = (repo / "b.txt").read_text().splitlines()
        lost += [(seed, line, said) for line in disk.splitlines() if seed % 2 and line[:4] == "DISK" and line not in on_disk]
    assert not lost and len(ends) == 4, (lost, ends)
