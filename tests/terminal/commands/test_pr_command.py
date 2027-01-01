# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""/pr in the terminal chat, with a stand-in gh on the PATH and a local bare repository as the remote."""

import importlib
import json
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest
from colorama import Fore, Style

from modulus.cli.commands.pr import pr_command
from modulus.core.git.flow_worktree import open_flow_worktree
from modulus.core.git.github_pr import CheckFailure, PRError, PRInfo, commits_ahead_of_upstream
from modulus.core.git.merging import merge_flow_branch
from modulus.core.resources.agent import WORKSPACE_OVERRIDE
from modulus.core.runs import RunStore
from tests.support.tui import _chat

ANSWER = ("Fixed add.\n\nMerged modulus/coding-1 into {into}.\n\nChecked: `pytest -q`: 12 passed\n\n"
          "Changed: calc.py (+1 -1)")

# Answers from gh.json beside it, and logs each call's arguments
GH = """#!{python}
import json, pathlib, sys
here = pathlib.Path({folder!r})
with open(here / "gh.log", "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
answer = json.loads((here / "gh.json").read_text()).get(" ".join(sys.argv[1:3]))
if answer is None:
    sys.exit("gh: " + " ".join(sys.argv[1:3]) + " failed")
print(answer if isinstance(answer, str) else json.dumps(answer))
"""


class World:
    """A repository on branch `feature` with one commit main doesn't have, its remote, gh, and a chat."""

    def __init__(self, tmp_path, monkeypatch):
        self.repo, self.remote, self.bin = tmp_path / "repo", tmp_path / "remote.git", tmp_path / "bin"
        self.bin.mkdir()
        gh = self.bin / "gh"
        gh.write_text(GH.format(python=sys.executable, folder=str(self.bin)))
        gh.chmod(0o755)
        monkeypatch.setenv("PATH", str(self.bin), prepend=":")
        self.answers = {"repo view": {"nameWithOwner": "org/app", "defaultBranchRef": {"name": "main"}},
                        "pr list": [], "pr create": "https://github.com/org/app/pull/7", "pr edit": "", "pr comment": ""}
        subprocess.run(["git", "init", "-q", "--bare", str(self.remote)], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        self.git("config", "user.name", "Tester")
        self.git("config", "user.email", "tester@example.com")
        self.commit("calc.py", "a - b\n", "Start")
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "-q", "-u", "origin", "main")
        self.git("switch", "-q", "-c", "feature")
        self.commit("calc.py", "a + b\n", "Fix add\n\nIt subtracted.")
        monkeypatch.setenv("MODULUS_CWD", str(self.repo))
        self.chat, self.out = _chat()
        self.chat.interactive = True
        self.store = self.chat.deployment.run_store = RunStore(tmp_path / "project", "coder")
        self.asked: list[str] = []
        self.pushed_when_asked: list[str] = []
        self.answer: str | None = "yes"
        monkeypatch.setattr(self.chat, "_pick", self.pick)

    def pick(self, task, question, choices):
        assert choices == ["yes", "no"]
        self.asked.append(question)
        self.pushed_when_asked = self.remote_branches()
        return self.answer

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def commit(self, name, text, message):
        (self.repo / name).write_text(text)
        self.git("add", name)
        self.git("commit", "-q", "-m", message)

    def remote_branches(self):
        return subprocess.run(["git", "-C", str(self.remote), "branch", "--format=%(refname:short)"], check=True,
                              capture_output=True, text=True).stdout.split()

    def remote_tip(self, branch):
        return subprocess.run(["git", "-C", str(self.remote), "rev-parse", f"refs/heads/{branch}"], check=True,
                              capture_output=True, text=True).stdout.strip()

    def ran(self, run_id, output="", session="sess1", cost=0.25, **data):
        record = self.store.create(run_id, "chat", "fix add", session)
        record.data.update(data)
        record.finish(output, cost, [])

    def merge(self, run_id, into, text="a + b + 2\n"):
        """A request whose flow really merges its work into `into`, the branch checked out."""
        record = self.store.create(run_id, "chat", "fix add", "sess1")
        with open_flow_worktree("coding", checkpoint=record.checkpoint("coding")):
            folder, branch = WORKSPACE_OVERRIDE.get(), record.data["worktree"]["branch"]
            with open(f"{folder}/calc.py", "w") as f:
                f.write(text)
            subprocess.run(["git", "-C", folder, "commit", "-qam", "Add two"], check=True)
            ok, said = merge_flow_branch(self.git("rev-parse", "--show-toplevel"), into, branch, worktree=folder)
            assert ok, said
        record.finish(ANSWER.format(into=into), 0.25, [])

    def pr(self):
        """Run /pr: what it printed, and the gh calls that change something."""
        (self.bin / "gh.json").write_text(json.dumps(self.answers))
        log = self.bin / "gh.log"
        log.unlink(missing_ok=True)
        start = len(self.out.getvalue())
        self.chat.handle("/pr", task=self.chat.tasks.current)
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        assert not any(call[:2] == ["pr", "merge"] for call in calls)
        return " ".join(self.out.getvalue()[start:].split()), \
            [c for c in calls if c[:2] in (["pr", "create"], ["pr", "edit"], ["pr", "comment"])]


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def _option(call, name):
    return call[call.index(name) + 1]


def test_pr_pushes_the_branch_the_request_merged_into_and_opens_a_pr_with_its_evidence(world):
    world.merge("r1", "feature")
    world.commit("calc.py", "a + b\n", "Fix add\n\nIt subtracted.")
    out, calls = world.pr()
    assert world.asked == ["Push feature to origin and open a pull request into main?"]
    assert world.pushed_when_asked == ["main"]
    assert "feature (the branch you're on, which the last change was merged into)" in out
    assert "https://github.com/org/app/pull/7" in out
    assert world.remote_tip("feature") == world.git("rev-parse", "feature")
    assert world.git("rev-parse", "--abbrev-ref", "feature@{u}") == "origin/feature"
    [call] = calls
    assert call[:2] == ["pr", "create"]
    assert (_option(call, "--head"), _option(call, "--base"), _option(call, "--title")) == ("feature", "main", "Fix add")
    body = _option(call, "--body")
    for line in ("It subtracted.", "Checked: `pytest -q`: 12 passed", "Changed: calc.py (+1 -1)", "Cost: $0.25"):
        assert line in body


@pytest.mark.parametrize("answer", ["no", None])
def test_pr_pushes_nothing_without_a_yes(world, answer):
    world.answer = answer
    out, calls = world.pr()
    assert len(world.asked) == 1 and "Nothing was pushed" in out
    assert calls == [] and world.remote_branches() == ["main"]


def test_pr_pushes_nothing_when_no_one_can_be_asked(world):
    world.chat.interactive = False
    out, calls = world.pr()
    assert "no one to ask" in out
    assert calls == [] and world.remote_branches() == ["main"]


def test_pr_pushes_an_unmerged_flow_branch_that_is_not_checked_out(world):
    world.git("switch", "-q", "-c", "modulus/coding-2")
    world.commit("calc.py", "a + b + 0\n", "Add zero")
    world.git("switch", "-q", "feature")
    world.ran("r1", "Not merged yet.", kept_branch={"branch": "modulus/coding-2", "origin_branch": "feature",
                                                    "repo_root": world.git("rev-parse", "--show-toplevel")})
    out, [call] = world.pr()
    assert "modulus/coding-2 (the flow branch, not merged into feature)" in out
    assert world.asked == ["Push modulus/coding-2 to origin and open a pull request into main?"]
    assert world.remote_branches() == ["main", "modulus/coding-2"]
    assert _option(call, "--title") == "Add zero"
    assert "No check was recorded" in _option(call, "--body")


def test_pr_does_not_push_a_flow_branch_with_uncommitted_edits_in_its_worktree(world, tmp_path):
    kept = tmp_path / "kept"
    world.git("worktree", "add", "-q", "-b", "modulus/coding-2", str(kept))
    (kept / "calc.py").write_text("a + b + 0\n")
    subprocess.run(["git", "-C", str(kept), "commit", "-qam", "Add zero"], check=True)
    (kept / "calc.py").write_text("half done\n")
    world.ran("r1", worktree={"path": str(kept), "branch": "modulus/coding-2", "origin_branch": "feature",
                              "repo_root": world.git("rev-parse", "--show-toplevel")})
    out, calls = world.pr()
    assert "isn't all committed yet" in out and world.asked == []
    assert calls == [] and world.remote_branches() == ["main"]


def test_pr_does_not_publish_a_snapshot_of_the_persons_uncommitted_files(world):
    base = world.git("rev-parse", "HEAD")
    world.git("switch", "-q", "-c", "modulus/coding-2")
    world.commit("calc.py", "a + b + 0\n", "Add zero")
    world.git("switch", "-q", "feature")
    world.ran("r1", kept_branch={"branch": "modulus/coding-2", "origin_branch": "feature", "base": base,
                                 "repo_root": world.git("rev-parse", "--show-toplevel")})
    out, calls = world.pr()
    assert "uncommitted files" in out and world.asked == []
    assert calls == [] and world.remote_branches() == ["main"]


def test_pr_ignores_another_sessions_work(world):
    world.ran("r1", ANSWER.format(into="feature"), session="other", merged_commit=world.git("rev-parse", "HEAD"))
    _, [call] = world.pr()
    assert "12 passed" not in _option(call, "--body")


def test_pr_uses_the_branchs_own_upstream(world):
    world.git("push", "-q", "-u", "origin", "feature:feature-remote")
    world.commit("calc.py", "a + b + 1\n", "Add one")
    _, [call] = world.pr()
    assert world.asked == ["Push feature to origin/feature-remote and open a pull request into main?"]
    assert _option(call, "--head") == "feature-remote"
    assert world.remote_tip("feature-remote") == world.git("rev-parse", "feature")
    assert "feature" not in world.remote_branches()


def test_pr_never_pushes_to_main_when_the_branch_tracks_it(world):
    world.git("branch", "-q", "-u", "origin/main")
    world.git("config", "push.default", "upstream")
    main = world.remote_tip("main")
    world.pr()
    assert world.asked == ["Push feature to origin and open a pull request into main?"]
    assert world.remote_tip("main") == main and "feature" in world.remote_branches()


def test_pr_refuses_main_and_the_default_branch(world):
    world.git("switch", "-q", "main")
    world.merge("r1", "main")
    out, calls = world.pr()
    assert "doesn't push main" in out and "git switch -c" in out and "merged into" in out
    world.git("switch", "-q", "feature")
    world.answers["repo view"]["defaultBranchRef"]["name"] = "feature"
    out, more = world.pr()
    assert "the branch a PR would go into" in out
    assert world.asked == [] and calls + more == [] and world.remote_branches() == ["main"]


@pytest.mark.parametrize("default", ["main", "develop"])
def test_pr_branched_off_the_default_branch_after_the_merge_keeps_the_evidence(world, default):
    world.answers["repo view"]["defaultBranchRef"]["name"] = default
    world.git("switch", "-q", "main")
    if default != "main":
        world.git("switch", "-q", "-c", default)
        world.git("push", "-q", "-u", "origin", default)
    world.merge("r1", default)
    out, _ = world.pr()
    assert "git switch -c" in out and world.asked == []
    world.git("switch", "-q", "-c", "fix")
    _, [call] = world.pr()
    assert world.asked == [f"Push fix to origin and open a pull request into {default}?"]
    assert "12 passed" in _option(call, "--body") and "Cost: $0.25" in _option(call, "--body")


def test_pr_claims_no_check_for_a_branch_without_the_merged_commit(world):
    world.git("switch", "-q", "main")
    world.merge("r1", "main")
    world.git("switch", "-q", "feature")
    _, [call] = world.pr()
    body = _option(call, "--body")
    assert "No check was recorded" in body and "12 passed" not in body and "Cost" not in body


def test_pr_claims_no_check_for_a_merge_the_base_branch_already_has(world):
    world.git("switch", "-q", "main")
    world.merge("r1", "main")
    world.git("push", "-q")
    world.git("switch", "-q", "-c", "later")
    world.commit("other.py", "x\n", "Something else")
    _, [call] = world.pr()
    assert "12 passed" not in _option(call, "--body")


def test_pr_claims_no_check_when_the_run_recorded_no_commit(world):
    world.ran("r1", ANSWER.format(into="feature"))
    _, [call] = world.pr()
    assert "No check was recorded" in _option(call, "--body")


def test_pr_never_forces_a_push_the_remote_refuses(world):
    world.git("push", "-q", "-u", "origin", "feature")
    theirs = world.remote_tip("feature")
    world.git("commit", "-q", "--amend", "-m", "Rewritten")
    out, calls = world.pr()
    assert "git push to origin/feature failed" in out
    assert world.remote_tip("feature") == theirs and calls == []


def test_pr_updates_its_own_block_in_the_open_pr_and_keeps_the_rest(world):
    world.merge("r1", "feature")
    world.answers["pr list"] = [{"number": 7, "url": "https://github.com/org/app/pull/7", "baseRefName": "main",
                                 "body": "By hand.\n<!-- modulus:pr -->\nChecked: old\n<!-- /modulus:pr -->\nAfter."}]
    out, [call] = world.pr()
    assert world.asked == ["Push feature to origin and update pull request #7?"]
    assert call[:3] == ["pr", "edit", "7"] and "pull/7" in out
    body = _option(call, "--body")
    assert body.startswith("By hand.\n") and body.endswith("\nAfter.")
    assert "12 passed" in body and "Checked: old" not in body


def test_pr_comments_on_an_open_pr_someone_else_wrote(world):
    world.merge("r1", "feature")
    world.answers["pr list"] = [
        {"number": 6, "url": "u6", "baseRefName": "main", "body": "", "isCrossRepository": True},   # a fork's
        {"number": 7, "url": "u7", "baseRefName": "main", "body": "By hand.", "isCrossRepository": False}]
    _, [call] = world.pr()
    assert call[:3] == ["pr", "comment", "7"] and "12 passed" in _option(call, "--body")


def test_pr_refuses_the_open_prs_base_branch(world):
    world.answers["pr list"] = [{"number": 7, "url": "u", "baseRefName": "feature", "body": ""}]
    out, calls = world.pr()
    assert "the branch a PR would go into" in out
    assert world.asked == [] and calls == [] and world.remote_branches() == ["main"]


def test_pr_says_what_to_do_without_gh_a_github_remote_or_any_remote(world, monkeypatch):
    world.answers["repo view"] = None
    out, _ = world.pr()
    assert "needs a GitHub remote" in out and "gh auth login" in out
    (world.bin / "gh").unlink()
    real = subprocess.run

    def without_gh(cmd, *args, **kwargs):
        if cmd[0] == "gh":
            raise FileNotFoundError("gh")
        return real(cmd, *args, **kwargs)
    monkeypatch.setattr(subprocess, "run", without_gh)
    out, _ = world.pr()
    assert "https://cli.github.com" in out
    world.git("remote", "remove", "origin")
    out, _ = world.pr()
    assert "no remote" in out and "git remote add origin" in out
    assert world.asked == [] and world.remote_branches() == ["main"]


# What GitHub's text could do to a terminal, all of it to be gone: a window title, a link, a cursor movement, a colour,
# two of these in their one-character forms, other sequences, and single control characters
HOSTILE = ("\x1b]0;owned\x07", "\x1b]8;;https://owned.example\x1b\\", "\x1b[2A", "\x1b[1;31m", "\x9b2J", "\x9d0;owned\x9c",
           "\x1bPowned\x1b\\", "\x1bc", "\x1b(B", "\x00\x07\x08\x7f\x85")
CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _inspect(monkeypatch, found):
    def inspect_pr(*args, **kwargs):
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr("modulus.cli.commands.pr.inspect_pr", inspect_pr)


@pytest.mark.parametrize("bad", HOSTILE)
def test_modulus_pr_prints_no_control_characters_from_github(monkeypatch, capsys, bad):
    check = CheckFailure(name=f"unit{bad}-job\r\nsecond", state=f"FAIL{bad}URE", link=f"https://ci.example/{bad}42",
                         run_id=None, log=f"one{bad}-a\ttab\r\n{bad}two\rthree\nfour\x1b]0;never ended\nfive")
    info = PRInfo(number=12, title=f"Fix{bad}-add\nnow\rplease", url=f"https://github.example/{bad}12",
                  head_branch=f"fea{bad}ture", base_branch=f"ma{bad}in", state="OPEN", repo=None, checks=[],
                  failing_checks=[check])
    _inspect(monkeypatch, info)
    assert pr_command("12") is True
    out = capsys.readouterr().out
    assert not CONTROLS.search(out)
    assert out.splitlines()[:9] == [
        "PR #12: Fix-add now please (feature -> main)", "URL: https://github.example/12", "Failing checks (1):",
        "  - unit-job second [FAILURE] (https://ci.example/42)", "      one-a\ttab", "      two", "      three",
        "      four", "      five"]

    info.failing_checks = []
    assert pr_command("12") is True
    assert not CONTROLS.search(capsys.readouterr().out)


@pytest.mark.parametrize("output_format", ["text", "json"])
@pytest.mark.parametrize("bad", HOSTILE)
def test_modulus_pr_prints_no_control_characters_from_an_error_of_gh(monkeypatch, capsys, bad, output_format):
    _inspect(monkeypatch, PRError(f"gh pr view failed: no{bad}pe\r\n\tsecond line"))
    assert pr_command("12", output_format=output_format) is False
    printed = capsys.readouterr()
    said = (printed.out + printed.err).removeprefix(Fore.RED).removesuffix(f"{Style.RESET_ALL}\n")
    assert said == "gh pr view failed: nope\n\tsecond line"


@pytest.fixture
def fixed(tmp_path, monkeypatch):
    """`modulus pr 12 --fix --push` up to the push, with what git says given by name; returns how to set one."""
    def git(name, says):
        def answer(*args, **kwargs):
            if isinstance(says, Exception):
                raise says
            return says
        monkeypatch.setattr(f"modulus.cli.commands.pr.{name}", answer)

    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    git("home", tmp_path / "home")
    _inspect(monkeypatch, PRInfo(number=12, title="Fix", url="https://github.example/12", head_branch="fix/bug", base_branch="main",
                                 state="OPEN", failing_checks=[CheckFailure(name="unit", state="FAILURE")]))
    monkeypatch.setattr(importlib.import_module("modulus.cli.commands.code"), "code", lambda **kw: True)
    for name, says in (("current_git_branch", "fix/bug"), ("git_status_summary", ""), ("git_status_porcelain", ""),
                       ("upstream_ref", "origin/fix/bug"), ("commits_ahead_of_upstream", (1, "abc1234 Fix")),
                       ("push_branch", "ok")):
        git(name, says)
    return git


@pytest.mark.parametrize("bad", HOSTILE)
def test_modulus_pr_push_shows_what_it_asks_about_without_control_characters(fixed, capsys, bad):
    # A carriage return in a subject neither writes over its line nor makes it look like two commits
    fixed("commits_ahead_of_upstream", (2, f"abc1234 Fix{bad} it\rdef5678 Harmless\nbcd2345 Add{bad} a test"))
    fixed("git_status_summary", f"M a{bad}.py\n?? b.py")
    fixed("upstream_ref", f"origin/fix{bad}/bug")
    fixed("push_branch", f"remote: see{bad} this\rTo origin")
    asked = []
    assert pr_command("12", fix=True, push=True, confirm_fn=lambda q: asked.append((q, capsys.readouterr().out)) or True) is True
    [(question, before)] = asked
    assert not CONTROLS.search(question + before)
    assert before.splitlines() == ["", "Local changes after fix:", "M a.py", "?? b.py", "",
                                   "Commits to push to origin/fix/bug (2):", "abc1234 Fix it def5678 Harmless", "bcd2345 Add a test"]
    assert question == "Push branch 'fix/bug' to 'origin/fix/bug' (will NOT merge PR #12)? [y/N]: "
    assert capsys.readouterr().out == "Pushed 'fix/bug' to 'origin/fix/bug'.\nremote: see this\nTo origin\n"


def test_modulus_pr_push_shows_each_commit_of_git_on_one_line(fixed, capsys, repo):
    def run(*args):
        return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
    run("branch", "before")
    run("branch", "--set-upstream-to=before")
    for subject in ("First", "Fix\x1b[2A it\rdef5678 Harmless"):
        run("commit", "-q", "--allow-empty", "--cleanup=verbatim", "-m", subject)
    fixed("commits_ahead_of_upstream", commits_ahead_of_upstream(repo))
    assert pr_command("12", fix=True, push=True, confirm_fn=lambda q: False) is True
    second, first = run("rev-parse", "--short", "HEAD"), run("rev-parse", "--short", "HEAD~1")
    assert capsys.readouterr().out.splitlines() == [
        "", "Commits to push to origin/fix/bug (2):", f"{second} Fix it def5678 Harmless", f"{first} First", "Push cancelled."]


@pytest.mark.parametrize("name", ["current_git_branch", "git_status_porcelain", "upstream_ref", "commits_ahead_of_upstream",
                                  "push_branch"])
def test_modulus_pr_push_prints_no_control_characters_from_an_error_of_git(fixed, capsys, name):
    fixed(name, PRError("git failed: no\x1b]0;owned\x07pe\r\n\tsecond line"))
    assert pr_command("12", fix=True, push=True, confirm_fn=lambda q: True) is False
    assert capsys.readouterr().out.endswith(f"{Fore.RED}git failed: nope\n\tsecond line{Style.RESET_ALL}\n")


def test_pr_finds_the_head_owner_of_a_fork():
    from modulus.core.git.github_pr import _OWNER_RE

    for url in ("https://github.com/me/app.git", "git@github.com:me/app.git", "ssh://git@github.com/me/app"):
        match = _OWNER_RE.match(url)
        assert match is not None and match.group(1) == "me"
    assert _OWNER_RE.match("/tmp/me/app.git") is None


def test_pr_waits_for_a_running_reply_and_is_not_for_attached_viewers(world):
    assert not world.chat._can_run_while_busy("/pr")
    world.chat._textual_app = SimpleNamespace()
    with pytest.raises(ValueError, match="not allowed from an attached viewer"):
        world.chat.deliver_attached_input(1, "/pr")
