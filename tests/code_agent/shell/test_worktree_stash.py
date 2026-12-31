# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
`git stash` in a flow's worktree: every worktree of a repository has the same stash, so a command of an agent that changes
it is refused there, whatever is allowed. In the person's own checkout the usual rules hold.
"""

import subprocess

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function
from modulus.core.resources.agent import ORIGIN_BRANCH, ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
from modulus.core.resources.human import asking
from tests.support.tool_parts import shell

load_function(f"{HOME_TEMPLATE}/functions/code.run_command")    # puts code_tools within reach

from code_tools import state  # noqa: E402
from code_tools.approvals import permissions  # noqa: E402
from code_tools.coordination import rex  # noqa: E402

CHANGES = ["git stash", "git stash push", "git stash save x", "git stash pop", "git stash apply", "git stash drop",
           "git stash clear", "git stash branch b", "git stash store HEAD"]
READS = ["git stash list", "git stash show", "git stash create", "git --no-pager stash list"]


def git(folder, *args):
    return subprocess.run(["git", *args], cwd=folder, check=True, capture_output=True, text=True).stdout.strip()


def rules(text):
    file = permissions._user_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)


def nobody(question, choices):
    pytest.fail(f"asked: {question}")


@pytest.fixture
def stashed(repo, monkeypatch):
    """The person's checkout, with an entry of theirs in the stash."""
    monkeypatch.setenv("CODE_APPROVALS", "ask")
    (repo / "pkg/calc.py").write_text("the person's\n")
    git(repo, "stash")
    return repo


@pytest.fixture
def tree(stashed, tmp_path):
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
def test_a_command_that_changes_the_stash_is_refused_in_a_flow_worktree(stashed, tree, command):
    (tree / "pkg/calc.py").write_text("the agent's\n")
    before = git(stashed, "stash", "list", "--format=%H")
    with asking(nobody), pytest.raises(ValueError, match="stash is shared by all worktrees") as refused:
        shell.run_command(command)
    assert all(tool in str(refused.value) for tool in ("undo_to_checkpoint", "before_change=true", "git archive"))
    assert git(stashed, "stash", "list", "--format=%H") == before and (tree / "pkg/calc.py").read_text() == "the agent's\n"


@pytest.mark.parametrize("rule", ["git stash", "git stash *", "git", "git *", "*"])
@pytest.mark.parametrize("command", ["git stash", "git stash pop", "git stash drop", "ls; git stash -q; git stash pop -q"])
def test_no_saved_rule_answer_or_mode_allows_it_there(stashed, tree, monkeypatch, rule, command):
    rules(f'allow = ["{rule}"]\n')
    monkeypatch.setenv("CODE_APPROVALS", "allow")
    state._approved.update({"git stash", command, permissions.ONLY_THIS + command})
    with asking(nobody), pytest.raises(ValueError, match="stash is shared by all worktrees"):
        shell.run_command(command)
    assert len(git(stashed, "stash", "list").splitlines()) == 1


@pytest.mark.parametrize("command", CHANGES)
def test_it_isnt_typed_or_started_in_a_terminal_pane_either(tree, monkeypatch, command):
    monkeypatch.setattr(rex, "_rex_available", lambda: "rex")
    monkeypatch.setattr(rex, "_run", lambda *args, **kwargs: pytest.fail("ran"))
    monkeypatch.setattr(rex, "_rex_panes", {"pane"})
    with asking(nobody):
        with pytest.raises(ValueError, match="stash is shared by all worktrees"):
            rex.open_terminal(command)
        with pytest.raises(ValueError, match="stash is shared by all worktrees"):
            rex.send_terminal("pane", command)


@pytest.mark.parametrize("command", [
    "echo git stash", "grep -rn 'git stash' .", "echo 'say `git stash pop` or $(git stash)'", "git log --grep stash",
    "cat <<'E'\ngit stash pop\nE", "git diff -- stash"])
def test_a_command_that_only_mentions_it_runs_there(tree, command):
    with asking(nobody):
        assert "stash is shared" not in shell.run_command(command)


@pytest.mark.parametrize("command", READS)
def test_what_leaves_the_stash_alone_is_as_it_was_there(tree, command):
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


def test_in_the_persons_own_checkout_a_rule_for_git_allows_it_as_before(stashed):
    rules('allow = ["git"]\n')
    command = "git stash pop -q; git revert --no-commit HEAD; touch x"
    assert shell.command_action(command).keys == ("touch x",)
    with asking(nobody):
        assert shell.run_command("git stash pop -q").startswith("exit code 0")
    assert (stashed / "pkg/calc.py").read_text() == "the person's\n"
