# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What the person allows for a session lasts for the whole chat, and every approval question offers to remember it."""

import contextlib
import json
import subprocess

import pytest
from code_tools import state
from code_tools.approvals import classifier, paths, permissions, saved_rules
from code_tools.coordination.sending import message_action
from code_tools.editing import files

from modulus.core.approvals import session_grants
from modulus.core.git.flow_worktree import open_flow_worktree
from modulus.core.resources.agent import ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
from modulus.core.resources.human import asking, unattended
from modulus.core.resources.inbox import TaskInbox, with_inbox
from modulus.core.sessions.bus import with_session_context
from tests.support.approvals import SESSION, answers, never_asked
from tests.support.python_process import run_python
from tests.support.tool_parts import shell

pytestmark = pytest.mark.usefixtures("ask_mode")


@contextlib.contextmanager
def request_in(worktree, origin):
    """A request of the coding flow: it works in a worktree of its own."""
    here, home = WORKSPACE_OVERRIDE.set(str(worktree)), ORIGIN_WORKSPACE.set(str(origin))
    try:
        yield
    finally:
        WORKSPACE_OVERRIDE.reset(here)
        ORIGIN_WORKSPACE.reset(home)


@pytest.fixture
def worktrees(repo, tmp_path):
    """Two worktrees of the repository, as a request and its retry get."""
    made = [tmp_path / "wt-one", tmp_path / "wt-two"]
    for folder in made:
        subprocess.run(["git", "worktree", "add", "-q", "--detach", str(folder)], cwd=repo, check=True)
    return made


# Each names the worktree, as an agent that's told its path does: a program's script, git's -C, and a command that's
# remembered only as it is
@pytest.mark.parametrize("command", ["python3 {}/tools/x.py --all", "git -C {} fetch", "rm -rf {}/build > {}/log"])
def test_a_grant_that_names_the_worktree_holds_in_a_retrys_worktree(repo, worktrees, command):
    first, second = worktrees
    person, asked = answers(SESSION)
    with request_in(first, repo), asking(person):
        assert shell._approve(command.format(first, first)) is None
    assert len(asked) == 1
    with request_in(second, repo), asking(never_asked):
        assert shell._approve(command.format(second, second)) is None

    # The person's own checkout is another place, and so is a folder whose name only starts the same
    person, asked = answers("no")
    with request_in(second, repo), asking(person):
        assert shell._approve(command.format(repo, repo)) and shell._approve(command.format(f"{second}-b", f"{second}-b"))
    assert len(asked) == 2
    # So is another repository's worktree
    with request_in(second, repo.parent / "another"), asking(person):
        assert shell._approve(command.format(second, second))
    assert len(asked) == 3


def test_a_grant_given_in_the_persons_own_checkout_doesnt_cover_a_worktree_nor_the_other_way(tmp_path):
    checkout, worktree = tmp_path / "repo", tmp_path / "wt-one"
    for given_in, used_in in ((checkout, worktree), (worktree, checkout)):
        grants = session_grants.SessionGrants()
        with request_in(given_in, checkout):
            grants.add(f"rm -rf {given_in}/build")
            assert f"rm -rf {given_in}/build" in grants
        with request_in(used_in, checkout):
            assert f"rm -rf {used_in}/build" not in grants


def test_a_grant_from_one_flow_worktree_is_used_in_the_next(repo, monkeypatch):
    """The same with the worktrees a flow makes itself."""
    monkeypatch.setenv("MODULUS_CWD", str(repo))
    person, asked = answers(SESSION)
    seen = []
    for ask in (person, never_asked):
        with open_flow_worktree("coding"), asking(ask):
            seen.append(state.workspace())
            assert shell._approve(f"python3 {state.workspace()}/tools/x.py") is None
    assert len(asked) == 1 and seen[0] != seen[1]


def test_a_session_grant_is_used_after_new_and_a_different_command_still_asks(repo, approvals_chat):
    with asking(answers(SESSION)[0]):
        assert shell._approve("make x") is None
    assert "New conversation" in approvals_chat("/new")
    with asking(never_asked):
        assert shell._approve("make x -j4") is None
    person, asked = answers("no")
    with asking(person):
        assert shell._approve("npm publish")
    assert len(asked) == 1


def test_restart_hands_the_grants_over_and_a_new_process_starts_without_them(repo):
    from tests.support.tui import _chat
    old, _ = _chat()
    with asking(answers(SESSION)[0]):
        assert shell._approve("make x") is None
    kept = json.loads(json.dumps(old.session_settings()))
    session_grants.granted.clear()
    new, _ = _chat()
    new.restore_session_settings(kept)
    with asking(never_asked):
        assert shell._approve("make x") is None

    code = "from modulus.core.approvals import session_grants as s; print(s.snapshot())"
    fresh = run_python("-c", code, check=True)
    assert fresh.stdout.strip() == "[]"


@pytest.mark.parametrize("saved", [None, "make", {"make": 1}, [1, None]])
def test_restoring_what_isnt_a_list_of_grants_allows_nothing(saved):
    session_grants.restore(saved)
    assert not session_grants.granted


# --- The choices ---

def test_an_outside_file_offers_to_remember_its_folder_and_a_dangerous_command_nothing(repo, tmp_path):
    outside = tmp_path / "notes"
    outside.mkdir()
    person, asked = answers("no")
    with asking(person):
        for kind in ("read", "write"):
            assert permissions.permit(paths.path_action(kind, outside / "a.md"))
        assert shell._approve("git reset --hard")
    assert [choices for _, choices in asked] == [
        ["yes", SESSION, "yes, always in this workspace", "no", "yes, always in every project"]] * 2 + [["yes", "no"]]
    assert f"write: {outside}" in asked[1][0]


def message(target="aaaa1111", text="hello"):
    return message_action("session", target, f"session {target}", "/work", text)


@pytest.mark.parametrize("mode", ["auto", "allow"])
def test_a_message_to_another_session_is_never_left_to_a_mode(repo, monkeypatch, mode):
    monkeypatch.setenv("CODE_APPROVALS", mode)
    monkeypatch.setattr(classifier, "classify", lambda action: pytest.fail("the classifier was asked"))
    saved_rules.user_rules_file().write_text('allow = ["*"]\n')    # written for commands
    person, asked = answers("no")
    with asking(person):
        assert "declined" in (permissions.permit(message()) or "")
    assert len(asked) == 1


def test_a_deny_rule_and_a_hard_limit_come_before_a_session_grant(repo):
    session_grants.granted.update(["message: session aaaa1111", "make", "git reset"])
    saved_rules.user_rules_file().write_text('deny = ["message: session aaaa1111", "make"]\n')
    with asking(never_asked):
        assert "forbids" in (permissions.permit(message()) or "") and "forbids" in (shell._approve("make") or "")
    person, asked = answers("no")
    with asking(person):
        assert shell._approve("git reset --hard")
    assert [choices for _, choices in asked] == [["yes", "no"]]


def test_a_session_known_only_by_its_socket_cant_be_allowed_for_good(repo):
    action = message_action("claude", "/tmp/1.sock", "Claude Code session pid 1", "/work", "hi", lasting=False)
    person, asked = answers("yes, always")       # typed: it isn't offered
    with asking(person):
        assert permissions.permit(action) is None
    assert asked[0][1] == ["yes", f"{SESSION}: messages to Claude Code session pid 1", "no"]
    assert not saved_rules.user_rules_file().exists()


def test_a_plain_yes_to_a_message_is_for_that_message(repo):
    person, asked = answers("yes")
    with asking(person):
        assert permissions.permit(message()) is None and permissions.permit(message()) is None
    assert len(asked) == 2


def test_always_for_a_session_is_saved_for_that_session(repo):
    with asking(answers("yes, always in every project")[0]):
        assert permissions.permit(message()) is None
    session_grants.granted.clear()
    with asking(never_asked):
        assert permissions.permit(message()) is None
    person, asked = answers("no")
    with asking(person):
        assert permissions.permit(message("bbbb2222"))
    assert len(asked) == 1


@pytest.mark.parametrize("stored", ["message:", "message: *", "message: session"])
def test_a_session_grant_covers_one_session_and_isnt_a_pattern(repo, stored):
    session_grants.granted.add(stored)
    person, asked = answers("no")
    with asking(person):
        assert permissions.permit(message())
    assert len(asked) == 1


def test_a_message_can_be_approved_from_a_folder_too_broad_to_work_in(monkeypatch):
    """A chat started in the home folder has no workspace, and still talks to other sessions."""
    from pathlib import Path
    monkeypatch.setenv("MODULUS_CWD", str(Path.home()))
    with asking(answers(SESSION)[0]):
        assert permissions.permit(message()) is None


def test_a_message_in_an_automatic_turn_waits_for_the_person_and_isnt_left_to_the_classifier(repo, monkeypatch):
    monkeypatch.setenv("UNATTENDED_APPROVAL_POLICY", "classifier")
    monkeypatch.setattr(classifier, "classify", lambda action: pytest.fail("the classifier was asked"))
    inbox = TaskInbox(lambda text: None)
    with with_inbox(inbox), with_session_context("s1", 1, str(repo)), unattended():
        assert "waiting" in (permissions.permit(message()) or "")
    assert inbox.has_question(permissions.action_identity(message()))


def test_changing_files_without_git_offers_to_remember_the_folder(tmp_path, monkeypatch):
    folder = tmp_path / "plain"
    folder.mkdir()
    monkeypatch.setenv("CODE_WORKSPACE", str(folder))
    monkeypatch.setenv("CODE_APPROVALS", "allow")
    person, asked = answers("yes, always in this workspace")
    with asking(person):
        files.write_file("a.txt", "a\n")
        files.write_file("b.txt", "b\n")
    covers = f"files in {folder.resolve()}"
    assert [c for _, c in asked] == [["yes", f"yes, always in this workspace: {covers}", "no",
                                      f"yes, always in every project: {covers}"]]
    session_grants.granted.clear()
    with asking(never_asked):
        files.write_file("c.txt", "c\n")


def test_a_no_to_changing_files_without_git_holds(tmp_path, monkeypatch):
    folder = tmp_path / "plain"
    folder.mkdir()
    monkeypatch.setenv("CODE_WORKSPACE", str(folder))
    person, asked = answers("only change notes.md")
    with asking(person):
        for said in ("said: only change notes.md", "isn't allowed"):    # what they typed reaches the agent
            with pytest.raises(ValueError, match=said):
                files.write_file("a.txt", "a\n")
    assert len(asked) == 1 and not (folder / "a.txt").exists()


def test_a_deny_rule_for_a_folder_without_git_isnt_taken_for_a_no(tmp_path, monkeypatch):
    folder = tmp_path / "plain"
    folder.mkdir()
    monkeypatch.setenv("CODE_WORKSPACE", str(folder))
    saved_rules.user_rules_file().write_text(f'deny = ["write: {folder.resolve()}"]\n')
    with asking(never_asked), pytest.raises(ValueError, match="permission rule deny"):
        files.write_file("a.txt", "a\n")
    saved_rules.user_rules_file().unlink()
    with asking(answers("yes")[0]):
        files.write_file("a.txt", "a\n")
    assert (folder / "a.txt").exists()


def test_a_question_left_in_an_automatic_turn_isnt_taken_for_a_no(tmp_path, monkeypatch):
    folder = tmp_path / "plain"
    folder.mkdir()
    monkeypatch.setenv("CODE_WORKSPACE", str(folder))
    inbox = TaskInbox(lambda text: None)
    with with_inbox(inbox), unattended(), pytest.raises(ValueError, match="waiting"):
        files.write_file("a.txt", "a\n")
    with with_inbox(inbox), asking(answers("yes")[0]):
        files.write_file("a.txt", "a\n")
    assert (folder / "a.txt").read_text() == "a\n"


# --- /permissions session and forget ---

def test_the_person_sees_and_drops_what_they_allowed(repo, approvals_chat):
    assert "Nothing is allowed for this session" in approvals_chat("/permissions session")
    with asking(answers(SESSION)[0]):
        assert shell._approve("make x") is None and shell._approve("npm install") is None
        assert permissions.permit(message()) is None
    said = approvals_chat("/permissions session")
    assert "1. make x" in said and "2. message: session aaaa1111" in said and "3. npm install" in said
    session_grants.granted.add("a later one")          # the numbers stay those of the list the person saw
    assert "from 1 to 3" in approvals_chat("/permissions forget 4") and "takes <n | all>" in approvals_chat("/permissions forget")
    assert "Forgot `make x`" in approvals_chat("/permissions forget 1")
    worktree_key = f"python3 <worktree of {repo}>/x.py"
    session_grants.granted.add(worktree_key)
    number = sorted(session_grants.granted).index(worktree_key) + 1
    assert f"{number}. python3 <worktree of" in approvals_chat("/permissions session")
    approvals_chat(f"/permissions forget {number}")
    assert worktree_key not in session_grants.granted
    person, asked = answers("no")
    with asking(person):
        assert shell._approve("make x") and shell._approve("npm install") is None
    assert len(asked) == 1
    assert "Forgot 3" in approvals_chat("/permissions forget all") and not session_grants.granted
    assert "/permissions forget <n | all>" in approvals_chat("/permissions")


def test_a_number_of_the_list_shown_before_new_forgets_nothing(repo, approvals_chat):
    session_grants.granted.add("make x")
    assert "1. make x" in approvals_chat("/permissions session")
    approvals_chat("/new")
    assert "run that first" in approvals_chat("/permissions forget 1") and "make x" in session_grants.granted
