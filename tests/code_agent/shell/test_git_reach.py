# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Git commands that reach beyond a flow's worktree (its refs, settings and objects are the whole repository's): there they
are asked about each time, whatever is allowed, and a change to the stash, which all worktrees share, is refused. What only
reads, or changes only the worktree, is as it was.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from code_tools import state
from code_tools.approvals import permissions
from code_tools.coordination import rex
from code_tools.shell import git_reach

from modulus.core.resources.agent import ORIGIN_BRANCH, ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
from modulus.core.resources.human import asking
from tests.support.approvals import never_asked, write_rules
from tests.support.git_repos import git
from tests.support.tool_parts import shell

BEYOND = """
git push
git push origin main
git push --dry-run
git send-email x.patch
git fetch
git fetch origin main:main
git pull
git remote add up ../up
git remote set-url origin ../up
git remote -v update
git tag v1
git tag -a v1 -m x
git tag -d v1
git tag --del v1
git tag -f v1 HEAD
git branch topic
git branch -v topic
git branch --sort refname topic
git branch -f main HEAD~1
git branch -d topic
git branch -m old new
git branch -u origin/main
git branch --list $X
git branch --edit-description
git update-ref refs/heads/main HEAD
git symbolic-ref HEAD refs/heads/main
git symbolic-ref -d HEAD
git notes add -m x
git replace HEAD HEAD~1
git config user.name x
git config --global user.name x
git config --unset user.name
git config set user.name x
git config edit
git config -e
git worktree add ../w
git worktree remove ../w
git worktree move a b
git worktree prune
git worktree lock x
git gc
git prune
git repack -ad
git pack-refs --all
git maintenance run
git reflog expire --all
git reflog delete HEAD@{0}
git fsck --lost-found
git submodule update --init
git submodule foreach 'git push'
git sparse-checkout set pkg
git filter-branch HEAD
git fast-import
git bundle unbundle x
git checkout main
git checkout MAIN
git checkout pkg
git checkout there
git checkout -
git checkout @{-1}
git checkout -b new
git checkout -qB main
git checkout --orphan new
git checkout --track origin/there
git switch main
git switch -c new
git switch --detach -c new
git rebase main other
git rebase --update-refs main
git rebase --autostash main
git rebase -x 'git push' main
git merge --autostash main
git merge --au main
git rebase --u main
git rebase --autos main
git rebase --roo main
git rebase -ix 'git push' main
git init --separate-git-dir ../x
git init --se ../x
git init --shared
git init --sh
git init --template=pkg
git init --bare ORIGIN/.git
git -c init.templateDir=pkg init
GIT_TEMPLATE_DIR=pkg git init
git fsck --l
git bisect reset main
git bisect reset $X
git bisect replay log
echo main | xargs git bisect reset
git checkout --conflict merge main
git no-such-command
git bisect run git push
git bisect run sh -c 'git push'
git difftool -x 'git push'
git $X
git -c alias.x=push x
git -c alias.status=push status
git -C .. status
git -C ORIGIN status
git -C pkg -C ../.. log
git --git-dir ORIGIN/.git log
git --git-dir=ORIGIN/.git log
git --work-tree ORIGIN restore pkg
git -C $X status
GIT_DIR=ORIGIN/.git git log
GIT_WORK_TREE=ORIGIN git restore .
env GIT_DIR=ORIGIN/.git git log
export GIT_DIR=ORIGIN/.git; git add -A
GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.x GIT_CONFIG_VALUE_0=push git x
cd ORIGIN && git commit -m x
cd .. && git add -A
cd $X && git commit -m x
bash -c 'cd ORIGIN && git commit -m x'
env -C ORIGIN git commit -m x
/usr/bin/git push
ls && git push
CI=1 git push
timeout 60 git push
for b in a c; do git push origin $b; done
for c in push; do git $c; done
g=git; $g push
if git push; then ls; fi
(git push)
echo $(git push)
echo "`git tag v1`"
bash -c 'ls; git push'
bash -c "echo $(git tag v1)"
bash <<'E'
eval 'git push'
echo main | xargs git branch
find . -exec git tag v1 ;
sh -c "sh -c 'git push'"
""".strip().splitlines()
BEYOND[BEYOND.index("bash <<'E'")] = "bash <<'E'\ngit push\nE"

READS = """
git status
git log --oneline
git diff HEAD
git show HEAD
git branch
git branch -a
git branch -avv
git branch --list 'modulus/*'
git branch --show-current
git branch --contains HEAD
git branch --sort=-committerdate
git tag
git tag -l 'v*'
git tag -n3
git tag --points-at HEAD
git config --get user.name
git config user.name
git config --list --show-origin
git config --type bool --get core.bare
git remote -v
git remote get-url origin
git ls-remote ORIGIN
git reflog
git worktree list
git notes list
git symbolic-ref HEAD
git submodule status
git for-each-ref
git rev-parse HEAD
git fsck
git stash list
git --no-pager log
git --version
git -C . status
git -C pkg log
git --git-dir=.git log
cd ORIGIN && git status
cd ORIGIN && git branch -a
""".strip().splitlines()

HERE = """
git add -A
git -C pkg add calc.py
git -c user.name=x commit -m x
git commit -m 'git push'
git commit -m "$X"
git rm pkg/calc.py
git mv pkg/calc.py pkg/b.py
git restore pkg/calc.py
git checkout pkg/calc.py
git checkout gone.py
git checkout modulus
git checkout -- pkg
git checkout HEAD~1 pkg/calc.py
git checkout main -- pkg/calc.py
git checkout main pkg/calc.py
git checkout --detach main
git checkout HEAD
git checkout -p
git switch --detach main
git apply x.patch
git cherry-pick --no-commit HEAD
git revert --no-commit HEAD
git reset HEAD~1
git merge main
git rebase main
git rebase --onto main HEAD~1
git rebase --continue
git clean -n
git bisect start
git bisect run pytest
git bisect run sh -c 'test $X'
git bisect reset
git bisect reset HEAD
git checkout --conflict merge pkg/calc.py
git merge --no-ff -m x main
git init -b topic new
git init -q
git clone -q ORIGIN copy
cd pkg && git add -A
echo a | xargs git add
find . -name '*.py' -exec git add {} +
GIT_DIR=.git git add -A
GIT_CONFIG_GLOBAL=/dev/null git add -A
for f in a b; do git checkout -- $f; done
""".strip().splitlines()

# Not the git command they mention
MENTIONS = ["echo git push", "grep -rn 'git push' .", "echo 'say `git push` or $(git push)'", "cat <<'E'\ngit push\nE"]


def unjudged(action):
    pytest.fail(f"left to the model: {action.command}")


def shared(origin):
    """What a flow's worktree has in common with the person's checkout, and that checkout itself."""
    refs = git(origin, "for-each-ref", "--format=%(refname) %(objectname)").splitlines()
    return ([ref for ref in refs if not ref.startswith("refs/heads/modulus/coding-12345678 ")],
            (origin / ".git/config").read_text(), sorted(path.name for path in (origin / ".git/hooks").glob("*")),
            git(origin, "status", "--porcelain"), git(origin, "symbolic-ref", "HEAD"), git(origin, "stash", "list"))


@pytest.fixture(scope="module")
def _made(tmp_path_factory, _template_repo):
    """A folder with what `origin` and `tree` describe, copied for each test."""
    folder = tmp_path_factory.mktemp("made")
    repo, remote = folder / "repo", folder / "remote.git"
    shutil.copytree(_template_repo, repo)
    (repo / "pkg/calc.py").write_text("second\n")
    git(repo, "commit", "-qam", "second")
    git(repo, "branch", "-M", "main")
    git(repo, "clone", "-q", "--bare", str(repo), str(remote))
    git(remote, "branch", "there", "main")
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "fetch", "-q", "origin")
    git(repo, "branch", "pkg")
    git(repo, "worktree", "add", "-q", "-b", "modulus/coding-12345678", str(folder / "tree"))
    return folder


def copy_checkouts(made, to):
    """
    Copy what's in the folder `made` into the folder `to`, in place of what has the same name there. Git writes down where
    a worktree and a remote are: the copies name each other, so nothing done in them reaches the ones they came from.
    """
    was, now = os.fsencode(made), os.fsencode(to)
    for source in made.iterdir():
        copy = to / source.name
        if copy.exists():
            shutil.rmtree(copy)
        shutil.copytree(source, copy)
        for folder, _, names in os.walk(copy):
            for name in names:
                file = Path(folder, name)
                if was in (content := file.read_bytes()):
                    file.write_bytes(content.replace(was, now))


@pytest.fixture
def origin(repo, _made, tmp_path, monkeypatch):
    """The person's checkout on `main`, with a remote that has the branch `there` too, and a branch named like a folder."""
    monkeypatch.setenv("CODE_APPROVALS", "ask")
    copy_checkouts(_made, tmp_path)
    return repo


@pytest.fixture
def tree(origin, tmp_path):
    """A flow's worktree of that checkout, as the workspace."""
    folder = tmp_path / "tree"
    git(folder, "update-index", "--refresh")     # else some commands take the copied files for changed ones, and fail
    values = [(WORKSPACE_OVERRIDE, str(folder)), (ORIGIN_WORKSPACE, str(origin)), (ORIGIN_BRANCH, "main")]
    tokens = [(var, var.set(value)) for var, value in values]
    yield folder
    for var, token in reversed(tokens):
        var.reset(token)


@pytest.fixture
def ran(monkeypatch):
    """The commands that got as far as running. None does."""
    commands = []
    monkeypatch.setattr(shell, "_run_to_the_end", lambda command, *args: commands.append(command) or "exit code 0")
    return commands


def test_the_copied_checkouts_belong_together(origin, tree, _made):
    """Else a command run in them would change the ones they came from, or fail, and look as if it left the rest alone."""
    assert Path(git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir")) == origin / ".git"
    assert git(origin, "worktree", "list", "--porcelain").count(f"worktree {tree}\n") == 1
    assert git(origin, "remote", "get-url", "origin") == str(tree.parent / "remote.git")
    git(tree, "diff-files", "--quiet")      # before `status`, which would bring the index up to date
    assert git(tree, "status", "--porcelain") == git(origin, "status", "--porcelain") == ""
    git(tree, "commit", "-q", "--allow-empty", "-m", "third")
    git(tree, "push", "-q", "origin", "HEAD:there")
    head = git(tree, "rev-parse", "HEAD")
    assert git(origin, "rev-parse", "modulus/coding-12345678") == git(tree.parent / "remote.git", "rev-parse", "there") == head
    assert head not in git(_made / "repo", "for-each-ref") + git(_made / "remote.git", "for-each-ref")


def test_what_reaches_beyond_a_flow_worktree_asks_whatever_is_allowed(origin, tree, ran, tmp_path, monkeypatch):
    monkeypatch.setenv("CODE_APPROVALS", "allow")
    wrong = []
    for number, row in enumerate(BEYOND):
        command = row.replace("ORIGIN", str(origin))
        # Nothing runs, so the checkouts stay as they are; rules and answers are kept in a home of the case's own
        monkeypatch.setenv("MODULUS_HOME", str(tmp_path / f"home{number}"))
        write_rules('allow = ["*", "git", "git *", "git push *", "git tag *"]\n')
        state._approved.clear()
        state._approved.update({"git", "git push", "git tag", "git branch", "git config", permissions.ONLY_THIS + command})
        ran.clear()
        asked = []
        try:
            with asking(lambda question, choices, asked=asked: asked.append((question, choices)) or "no"):
                with pytest.raises(ValueError, match="declined"):
                    shell.run_command(command)
            assert len(asked) == 1 and asked[0][1] == ["yes", "no"] and ran == []
        except (Exception, pytest.fail.Exception) as e:
            wrong.append(f"{row!r}: {type(e).__name__}: {e} (asked {len(asked)} times, ran {ran})")
    assert not wrong, "should ask once, and not run on a no:\n" + "\n".join(wrong)


def test_what_reads_or_changes_only_the_worktree_is_allowed_as_before(origin, tree, ran, tmp_path, monkeypatch):
    wrong = []
    for number, row in enumerate([*READS, *HERE, *MENTIONS]):
        command = row.replace("ORIGIN", str(origin))
        monkeypatch.setenv("MODULUS_HOME", str(tmp_path / f"home{number}"))
        write_rules('allow = ["*"]\n')
        state._approved.clear()
        ran.clear()
        try:
            assert shell.reaches_beyond(command) is None
            # A rule doesn't cover everything (a destructive form, a dangerous one), but what it does, it still does
            if shell.command_is_safe(command):
                with asking(never_asked):
                    shell.run_command(command)
                assert ran
        except (Exception, pytest.fail.Exception) as e:
            wrong.append(f"{row!r}: {type(e).__name__}: {e}")
    assert not wrong, "should be allowed as before:\n" + "\n".join(wrong)


@pytest.mark.parametrize("command", [*READS, *HERE])
def test_what_counts_as_staying_really_leaves_the_rest_of_the_repository_alone(origin, tree, command):
    before = shared(origin)
    (tree / "new.txt").write_text("x\n")
    subprocess.run(["bash", "-c", command.replace("ORIGIN", str(origin))], cwd=tree, capture_output=True, timeout=60,
                   stdin=subprocess.DEVNULL)
    assert shared(origin) == before
    assert git(tree, "branch", "--show-current") in ("modulus/coding-12345678", "")


@pytest.mark.parametrize("command", [
    "git bisect start; git bisect reset pkg", "git bisect start; git bisect reset main", "git checkout --conflict merge pkg --",
    "git init --shared", "git init --template=template", "GIT_TEMPLATE_DIR=$PWD/template git init",
    "git -c init.templateDir=$PWD/template init",
    # A branch in the middle of what's rebased moves with it
    "git reset -q --hard HEAD~1; echo a > a; git add a; git commit -qm a; git branch middle; before; "
    "echo b > b; git add b; git commit -qm b; git rebase --u main"])
def test_what_asks_though_it_looks_harmless_really_reaches_the_rest(origin, tree, command):
    """Run by git itself: the reason these ask."""
    (tree / "template/hooks").mkdir(parents=True)
    (tree / "template/hooks/pre-push").write_text("#!/bin/sh\n")
    setup, _, command = command.rpartition("before; ")
    subprocess.run(["bash", "-c", setup], cwd=tree, check=True, capture_output=True)
    before = shared(origin)
    subprocess.run(["bash", "-c", command], cwd=tree, capture_output=True, timeout=60)
    assert shared(origin) != before or git(tree, "branch", "--show-current") in ("main", "pkg")
    assert shell.reaches_beyond(command)


def test_a_rule_for_git_still_covers_the_worktrees_own_changes(tree, ran):
    write_rules('allow = ["git *"]\n')
    commands = ["git add -A", "git commit -m x", "git checkout pkg/calc.py", "git cherry-pick --no-commit HEAD"]
    with asking(never_asked):
        for command in commands:
            shell.run_command(command)
    assert len(ran) == len(commands)


@pytest.mark.parametrize("command", ["git push origin main", "git fetch", "git -C .. status", "ls && git push origin main"])
def test_a_rule_that_names_the_command_exactly_counts(tree, ran, command):
    write_rules('allow = ["git push origin main", "git fetch", "git -C .. status"]\n')
    with asking(never_asked):
        shell.run_command(command)
    assert ran == [command]


@pytest.mark.parametrize("command", [
    "git push origin main --tags", "git push origin", "git push origin main && git push origin v1", "cd ORIGIN && git push origin main",
    "export GIT_DIR=ORIGIN/.git; git push origin main", "echo x | xargs git push origin main --", "git push origin $B"])
def test_it_covers_no_more_than_that_command(origin, tree, ran, command):
    write_rules('allow = ["git push origin main", "git push origin $B", "cd *", "export *", "xargs *", "ls", "echo"]\n')
    asked = []
    with asking(lambda question, choices: asked.append(question) or "no"), pytest.raises(ValueError, match="declined"):
        shell.run_command(command.replace("ORIGIN", str(origin)))
    assert len(asked) == 1 and ran == []


def test_a_yes_counts_once_and_the_question_says_why(tree, ran):
    asked = []
    with asking(lambda question, choices: asked.append(question) or "yes"):
        shell.run_command("git tag v1")
        shell.run_command("git tag v1")
    assert len(asked) == len(ran) == 2 and not state._approved
    assert "`git tag v1` can change more than this worktree" in asked[0]


@pytest.mark.parametrize("sandbox", [False, True])
def test_neither_the_model_nor_the_sandbox_lets_it_through(tree, ran, monkeypatch, sandbox):
    monkeypatch.setenv("CODE_APPROVALS", "auto")
    monkeypatch.setattr(permissions, "classify", unjudged)
    monkeypatch.setattr(shell, "sandbox_on", lambda: sandbox)
    with asking(lambda question, choices: "no"), pytest.raises(ValueError, match="declined"):
        shell.run_command("git update-ref refs/heads/main HEAD")
    assert ran == []


def test_a_dangerous_one_is_still_only_the_persons(tree):
    action = shell.command_action("git push --force origin main")
    assert permissions.hard_limit(action) and not action.keys


def test_with_no_one_to_ask_it_isnt_run(tree, ran):
    write_rules('allow = ["git *"]\n')
    with pytest.raises(ValueError, match="names it exactly"):
        shell.run_command("git push")
    assert ran == []


def test_it_asks_before_a_terminal_pane_runs_it(tree, monkeypatch):
    write_rules('allow = ["git *", "rex:open"]\n')
    monkeypatch.setenv("CODE_APPROVALS", "allow")
    monkeypatch.setattr(rex, "_rex_available", lambda: "rex")
    # Only the pane's label may be looked up, for the question
    monkeypatch.setattr(rex, "_run", lambda args, **kwargs: (1, "") if args[1:3] == ["block", "inspect"] else pytest.fail("ran"))
    monkeypatch.setattr(rex, "_rex_panes", {"pane"})
    asked = []
    with asking(lambda question, choices: asked.append(choices) or "no"):
        for send in (lambda: rex.open_terminal("git push"), lambda: rex.send_terminal("pane", "git push"),
                     lambda: rex.send_terminal("other", "git push")):
            with pytest.raises(ValueError, match="declined"):
                send()
    assert asked == [["yes", "no"]] * 3


@pytest.mark.parametrize("command", ["git push origin main", "git tag v1", "git -C .. status", "git fetch"])
def test_in_the_persons_own_checkout_a_rule_for_git_allows_it_as_before(origin, ran, command):
    write_rules('allow = ["git *"]\n')
    with asking(never_asked):
        shell.run_command(command)
    assert ran == [command]


def test_a_yes_really_runs_it_and_a_no_leaves_the_refs_alone(origin, tree):
    before = git(origin, "for-each-ref")
    with asking(lambda question, choices: "no"), pytest.raises(ValueError):
        shell.run_command("git tag v1")
    assert git(origin, "for-each-ref") == before
    with asking(lambda question, choices: "yes"):
        assert shell.run_command("git tag v1").startswith("exit code 0")
    assert git(origin, "tag") == "v1"


def test_every_git_command_that_isnt_known_to_stay_counts_as_reaching_beyond():
    assert not git_reach._READS & git_reach._HERE and not (git_reach._READS | git_reach._HERE) & set(git_reach._CHECKS)
    assert git_reach.reach(["a-command-git-adds-later"], Path(".")) == "beyond"


# Every worktree of a repository has the same stash, so a command of an agent that changes it is refused in a flow's
# worktree, whatever is allowed. In the person's own checkout the usual rules hold.

CHANGES = ["git stash", "git stash push", "git stash save x", "git stash pop", "git stash apply", "git stash drop",
           "git stash clear", "git stash branch b", "git stash store HEAD"]
STASH_READS = ["git stash list", "git stash show", "git stash create", "git --no-pager stash list"]


@pytest.fixture
def stashed(repo, monkeypatch):
    """The person's checkout, with an entry of theirs in the stash."""
    monkeypatch.setenv("CODE_APPROVALS", "ask")
    (repo / "pkg/calc.py").write_text("the person's\n")
    git(repo, "stash")
    return repo


@pytest.fixture
def stash_tree(stashed, tmp_path):
    """A flow's worktree of that checkout, as the workspace."""
    folder = tmp_path / "tree"
    git(stashed, "worktree", "add", "-q", "-b", "modulus/coding-12345678", str(folder))
    values = [(WORKSPACE_OVERRIDE, str(folder)), (ORIGIN_WORKSPACE, str(stashed)),
              (ORIGIN_BRANCH, git(stashed, "branch", "--show-current"))]
    tokens = [(var, var.set(value)) for var, value in values]
    yield folder
    for var, token in reversed(tokens):
        var.reset(token)


@pytest.mark.parametrize("command", [
    *CHANGES, "git stash -u", "git stash -- pkg", "git stash -q; ls; git stash pop -q", "ls && git stash", "cd pkg && git stash pop",
    "git -C pkg stash pop", "git -C . -c user.name=x --no-pager stash", "/usr/bin/git stash", "FOO=1 git stash",
    "for s in a b; do [ $s = a ] && git stash -q; ls; done", "(git stash)", "{ git stash; }", "if git stash; then ls; fi",
    "echo $(git stash pop)", 'echo "`git stash pop`"', "bash -c 'ls; git stash pop'", 'bash -c "echo $(git stash)"',
    "bash -c 'echo $(git stash)'", "eval 'git stash pop'", "timeout 60 git stash", "ls | xargs git stash push", "git stash $X",
    "git \\\n  stash pop", "cat <<'E'\ntext\nE\ngit stash pop", "ls # it's\ngit stash pop"])
def test_a_command_that_changes_the_stash_is_refused_in_a_flow_worktree(stashed, stash_tree, command):
    (stash_tree / "pkg/calc.py").write_text("the agent's\n")
    before = git(stashed, "stash", "list", "--format=%H")
    with asking(never_asked), pytest.raises(ValueError, match="stash is shared by all worktrees") as refused:
        shell.run_command(command)
    assert all(tool in str(refused.value) for tool in ("undo_to_checkpoint", "before_change=true", "git archive"))
    assert git(stashed, "stash", "list", "--format=%H") == before and (stash_tree / "pkg/calc.py").read_text() == "the agent's\n"


@pytest.mark.parametrize("rule", ["git stash", "git stash *", "git", "git *", "*"])
@pytest.mark.parametrize("command", ["git stash", "git stash pop", "git stash drop", "ls; git stash -q; git stash pop -q"])
def test_no_saved_rule_answer_or_mode_allows_it_there(stashed, stash_tree, monkeypatch, rule, command):
    write_rules(f'allow = ["{rule}"]\n')
    monkeypatch.setenv("CODE_APPROVALS", "allow")
    state._approved.update({"git stash", command, permissions.ONLY_THIS + command})
    with asking(never_asked), pytest.raises(ValueError, match="stash is shared by all worktrees"):
        shell.run_command(command)
    assert len(git(stashed, "stash", "list").splitlines()) == 1


@pytest.mark.parametrize("command", CHANGES)
def test_it_isnt_typed_or_started_in_a_terminal_pane_either(stash_tree, monkeypatch, command):
    monkeypatch.setattr(rex, "_rex_available", lambda: "rex")
    monkeypatch.setattr(rex, "_run", lambda *args, **kwargs: pytest.fail("ran"))
    monkeypatch.setattr(rex, "_rex_panes", {"pane"})
    with asking(never_asked):
        with pytest.raises(ValueError, match="stash is shared by all worktrees"):
            rex.open_terminal(command)
        with pytest.raises(ValueError, match="stash is shared by all worktrees"):
            rex.send_terminal("pane", command)


@pytest.mark.parametrize("command", [
    "echo git stash", "grep -rn 'git stash' .", "echo 'say `git stash pop` or $(git stash)'", "git log --grep stash",
    "cat <<'E'\ngit stash pop\nE", "git diff -- stash"])
def test_a_command_that_only_mentions_it_runs_there(stash_tree, command):
    with asking(never_asked):
        assert "stash is shared" not in shell.run_command(command)


@pytest.mark.parametrize("command", STASH_READS)
def test_what_leaves_the_stash_alone_is_as_it_was_there(stash_tree, command):
    asked = []
    with asking(lambda question, choices: asked.append(question) or "yes"):
        assert shell.run_command(command).startswith("exit code 0")
    assert len(asked) == (command not in ("git stash list", "git stash show"))


@pytest.mark.parametrize("command", CHANGES)
def test_in_the_persons_own_checkout_it_asks_as_before(stashed, command):
    asked = []
    with asking(lambda question, choices: asked.append(question) or "no"), pytest.raises(ValueError, match="declined"):
        shell.run_command(command)
    assert len(asked) == 1 and len(git(stashed, "stash", "list").splitlines()) == 1


def test_in_the_persons_own_checkout_a_rule_for_git_allows_a_stash_as_before(stashed):
    write_rules('allow = ["git"]\n')
    command = "git stash pop -q; git revert --no-commit HEAD; touch x"
    assert shell.command_action(command).keys == ("touch x",)
    with asking(never_asked):
        assert shell.run_command("git stash pop -q").startswith("exit code 0")
    assert (stashed / "pkg/calc.py").read_text() == "the person's\n"
