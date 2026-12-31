# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The file tools outside the workspace: what asks first, which folders were added, and the backups of what's changed."""
import json
import re
import shutil
from pathlib import Path

import pytest
from code_tools import state
from code_tools.approvals import permissions
from code_tools.approvals.secret_names import SENSITIVE
from code_tools.git import rewind

from modulus.core import settings
from modulus.core.resources.human import asking
from modulus.core.resources.tool import Function
from tests.support.approvals import SHORT_CHOICES, Person, agent_with_shell, mode, says
from tests.support.fakes import tool_call
from tests.support.tool_parts import code

PROFILE = '\n[profile.x]\nMODEL_MID = "m"\n'


@pytest.fixture
def request_running(repo):
    rewind.begin_request(1.0)
    return rewind


def add_profile(file):
    return str(code("edit_file")(str(file), "[vars]\n", "[vars]\n" + PROFILE))


def test_a_write_outside_the_workspace_the_person_asked_for_goes_through_with_a_backup(repo, outside, classifier):
    model = classifier(says("allow", "they asked for it"))
    agent = agent_with_shell(tool_call("edit_file", path=str(outside), old="[vars]\n", new="[vars]\n" + PROFILE), "done",
                   tools={"edit_file": Function("edit_file", code("edit_file"))})
    with asking(lambda q, c: pytest.fail("asked")):
        agent.message(f"add a profile x to {outside}")
    assert outside.read_text() == "[vars]\n" + PROFILE
    # Who decides sees the request, the file and what's put in it
    sent = model.asked[0]
    assert str(outside) in sent["person_request"] and sent["action"]["path"] == str(outside)
    assert "+ [profile.x]" in sent["action"]["change"]
    result = agent.last_tool_calls[0].result
    backup = re.search(r"as it was: (\S+)\. ", result).group(1)
    assert Path(backup).read_text() == "[vars]\n" and Path(backup).stat().st_mode & 0o077 == 0
    assert Path(backup).is_relative_to(permissions._user_file().parent)


def test_a_write_outside_the_classifier_isnt_sure_of_asks_naming_the_folder(repo, outside, classifier):
    classifier(says("ask"))
    person = Person("no", "yes")
    with asking(person):
        with pytest.raises(ValueError, match="the person declined"):
            add_profile(outside)
        assert outside.read_text() == "[vars]\n" and len(person.asked) == 1
        question, choices = person.asked[0]
        assert "Write to ~/conf/ (outside the workspace)?" in question and "+ [profile.x]" in question
        assert choices == SHORT_CHOICES
        add_profile(outside)
    assert "[profile.x]" in outside.read_text()


def test_a_yes_for_the_session_covers_the_folder_and_no_other(repo, outside, tmp_path, monkeypatch):
    mode(monkeypatch, "ask")
    other = tmp_path / "home" / "other" / "a.txt"
    other.parent.mkdir()
    other.write_text("x\n")
    person = Person("yes, for this session", "no")
    with asking(person):
        add_profile(outside)
        code("write_file")("~/conf/new.txt", "x\n")
        assert "profile.x" in code("read_file")(str(outside)) and "new.txt" in code("list_files")(path="~/conf")
        assert len(person.asked) == 1
        with pytest.raises(ValueError, match="declined"):
            code("read_file")(str(other))


def test_a_yes_always_for_a_folder_is_honoured_by_a_fresh_session(repo, outside, monkeypatch):
    mode(monkeypatch, "ask")
    with asking(Person("yes, always")):
        add_profile(outside)
    state._approved.clear()
    with asking(lambda q, c: pytest.fail("asked")):
        assert "Edited" in code("edit_file")(str(outside), "[vars]", "[vars]  # x")


@pytest.mark.parametrize("read", [
    lambda f: code("read_file")(str(f)), lambda f: code("outline")(str(f)), lambda f: code("search")("vars", path=str(f)),
    lambda f: code("search")("vars", path=str(f.parent)), lambda f: code("list_files")(path=str(f.parent))])
def test_reads_outside_ask_until_the_folder_is_added(repo, outside, monkeypatch, read):
    mode(monkeypatch, "allow")    # it covers the workspace only
    person = Person("no")
    with asking(person):
        with pytest.raises(ValueError, match="declined"):
            read(outside)
        assert "Read from ~/conf/ (outside the workspace)?" in person.asked[0][0]
        settings.set_var("CODE_ADDED_DIRS", str(outside.parent))
        assert "vars" in read(outside) or "modulus.toml" in read(outside)
        add_profile(outside)
    assert len(person.asked) == 1


def test_an_added_folder_never_covers_a_secret_file_in_it(repo, outside, classifier):
    model = classifier(says("allow"))
    settings.set_var("CODE_ADDED_DIRS", str(outside.parent))
    secrets = [outside.parent / ".env", outside.parent / "server.key"]
    for file in secrets:
        file.write_text("vars = hunter2\n")
    (outside.parent / "link.txt").symlink_to(secrets[0])
    person = Person("no")
    with asking(person):
        for file in (*secrets, outside.parent / "link.txt"):
            for use in (lambda f: code("read_file")(f), lambda f: code("write_file")(f, "x"), lambda f: code("search")("vars", path=f)):
                with pytest.raises(ValueError):
                    use(str(file))
        assert [c for _, c in person.asked] == [["yes", "no"]] * 9
        assert "hunter2" not in code("search")("vars", path=str(outside.parent))
    assert len(person.asked) == 9 and model.asked == []
    with asking(Person("yes")) as _:
        assert "hunter2" in code("read_file")(str(secrets[0]))


def test_a_secret_outside_is_asked_about_once(repo, outside):
    (outside.parent / ".env").write_text("x\n")
    person = Person("yes")
    with asking(person):
        code("read_file")(str(outside.parent / ".env"))
    assert len(person.asked) == 1


def test_mode_allow_still_asks_before_a_write_outside(repo, outside, monkeypatch):
    mode(monkeypatch, "allow")
    person = Person("no")
    with asking(person), pytest.raises(ValueError, match="declined"):
        add_profile(outside)
    assert len(person.asked) == 1 and outside.read_text() == "[vars]\n"


def test_with_no_one_to_ask_a_write_outside_is_declined_with_what_would_allow_it(repo, outside, classifier):
    classifier(says("ask", "unsure"))
    with pytest.raises(ValueError) as said:
        add_profile(outside)
    message = str(said.value)
    assert "outside the workspace" in message and "unsure" in message
    assert f"write: {outside.parent}" in message and f"/add-dir {outside.parent}" in message
    assert outside.read_text() == "[vars]\n" and not (permissions._user_file().parent / ".modulus" / "backups").exists()


def test_a_read_only_checkout_refuses_a_write_outside(repo, outside):
    from modulus.core.git.worktree import _READ_ONLY_CHECKOUT
    settings.set_var("CODE_ADDED_DIRS", str(outside.parent))
    token = _READ_ONLY_CHECKOUT.set(True)
    try:
        with asking(lambda q, c: pytest.fail("asked")), pytest.raises(ValueError, match="only reads"):
            add_profile(outside)
    finally:
        _READ_ONLY_CHECKOUT.reset(token)
    assert outside.read_text() == "[vars]\n"


def test_a_worktree_is_kept_to_its_own_copy_of_the_persons_files(repo, outside, tmp_path):
    from modulus.core.resources.agent import ORIGIN_WORKSPACE
    origin = tmp_path / "checkout"
    shutil.copytree(repo, origin)
    (origin / ".gitignore").write_text("local.toml\n")
    (origin / "local.toml").write_text("a\n")
    token = ORIGIN_WORKSPACE.set(str(origin))
    person = Person("yes")
    try:
        with asking(person):
            for name in ("pkg/calc.py", "new.py", ".git/config"):
                with pytest.raises(ValueError, match="you work in a worktree"):
                    code("write_file")(str(origin / name), "x")
            assert person.asked == []
            code("edit_file")(str(origin / "local.toml"), "a", "b")    # git ignores it, so there's no copy
    finally:
        ORIGIN_WORKSPACE.reset(token)
    assert len(person.asked) == 1 and (origin / "local.toml").read_text() == "b\n"


def test_a_request_keeps_the_first_backup_and_a_file_its_last_ones(outside, request_running):
    settings.set_var("CODE_ADDED_DIRS", str(outside.parent))
    for n in range(15):
        code("write_file")(str(outside.parent / "new.txt"), f"{n}\n")
        add_profile(outside)
    [folder] = (permissions._user_file().parent / ".modulus" / "backups").iterdir()    # none for the new file
    assert [f.read_text() for f in folder.iterdir()] == ["[vars]\n"]
    for n in range(15):
        request_running.begin_request(2.0 + n)
        code("edit_file")(str(outside), "[vars]\n", f"[vars]\n# {n}\n")
    assert len(list(folder.iterdir())) == 10


def test_a_persons_edit_between_two_writes_is_backed_up_and_named(outside, request_running):
    settings.set_var("CODE_ADDED_DIRS", str(outside.parent))
    new = outside.parent / "new.txt"
    code("write_file")(str(new), "mine\n")
    new.write_text("theirs\n")
    code("read_file")(str(new))
    for text in ("mine again\n", "and again\n"):
        code("write_file")(str(new), text)
    [backup] = re.findall(r"left it since: (\S+)\)", request_running.outside_note())
    assert Path(backup).read_text() == "theirs\n"


def test_the_backup_of_a_secret_file_still_counts_as_one(outside, request_running):
    config = outside.parent.parent / ".ssh" / "config"    # only its folder says it's a secret
    config.parent.mkdir()
    config.write_text("a\n")
    with asking(Person("yes")):
        code("edit_file")(str(config), "a", "b")
    [(_, backup)] = request_running.outside_changes()
    assert SENSITIVE.search(backup.as_posix()) and backup.read_text() == "a\n"


def test_undo_puts_back_files_outside_the_workspace(outside, request_running):
    settings.set_var("CODE_ADDED_DIRS", str(outside.parent))
    add_profile(outside)
    new = outside.parent / "new.txt"
    code("write_file")(str(new), "x\n")
    assert "[profile.x]" in code("changes")(0)
    said = code("undo")(0)
    assert outside.read_text() == "[vars]\n" and not new.exists()
    assert "merged as a commit" not in said and str(outside) in said


def test_the_merge_names_what_changed_outside_the_workspace(outside, request_running):
    settings.set_var("CODE_ADDED_DIRS", str(outside.parent))
    assert json.loads(code("merge")("Done.", None))["answer"] == "Done."
    add_profile(outside)
    [(file, backup)] = request_running.outside_changes()
    answer = json.loads(code("merge")("Done.", None))["answer"]
    assert answer.startswith("Done.") and str(outside) in answer and str(backup) in answer
    with asking(Person("yes")):
        code("write_file")(str(outside.parent / "server.key"), "hunter2\n")
    shown = code("_review_diff")("git diff", [])    # what the reviewer reads
    assert "+[profile.x]" in shown and "server.key" in shown and "hunter2" not in shown
    request_running.begin_request(2.0)
    assert json.loads(code("merge")("Done.", None))["answer"] == "Done."


def test_a_projects_own_settings_cant_add_folders(outside, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "modulus.toml").write_text(f"[vars]\nCODE_ADDED_DIRS = '{outside.parent}'\n")
    assert permissions.added_folders() == []
    monkeypatch.setenv("CODE_ADDED_DIRS", f"{outside.parent}:~:/")
    assert permissions.added_folders() == [outside.parent]
    # The chat's folders come on top, and a relative one starts where the person did, not in the project's folder
    monkeypatch.setenv("MODULUS_CWD", str(outside.parent))
    monkeypatch.setenv("CODE_ADDED_DIRS", "../shared")
    settings.set_var("CODE_ADDED_DIRS", str(outside.parent))
    assert permissions.added_folders() == [outside.parent, outside.parent.parent / "shared"]
