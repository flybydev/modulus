# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
modulus.toml and hooks.toml of the project a session runs in decide what it asks about, so the agent changes them only with
the person's yes to that very change, whichever way it writes them.
"""

import shutil
import subprocess
import time

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.approvals.scope import Scope, with_scope
from modulus.core.build import load_function
from modulus.core.git.worktree import merge_flow_branch
from modulus.core.resources.agent import ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
from modulus.core.resources.human import NoOneToAsk, _person_only, asking, unattended
from tests.support.tool_parts import shell

load_function(f"{HOME_TEMPLATE}/functions/code.run_command")    # puts code_tools within reach

from code_tools.approvals import permissions  # noqa: E402
from code_tools.coordination import rex  # noqa: E402
from code_tools.editing import files  # noqa: E402
from code_tools.git import rewind  # noqa: E402

ASK, ALLOW = '[vars]\nCODE_APPROVALS = "ask"\n', '[vars]\nCODE_APPROVALS = "allow"\n'
HOOK = '[[hook]]\nevent = "request_start"\ncommand = "echo hi"\n'
# Programs the person allowed for good: none of these rules is about the settings
RULES = 'allow = ["*"]\n'


@pytest.fixture
def project(repo, monkeypatch):
    """The coder's workspace is the project the session was loaded from, and asks about everything."""
    (repo / "modulus.toml").write_text(ASK)
    (repo / "other").mkdir()
    (repo / "other/modulus.toml").write_text(ASK)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "A project"], cwd=repo, check=True)
    monkeypatch.chdir(repo)
    return repo


@pytest.fixture
def allowed(project):
    """Everything the person can allow beforehand, in the shell."""
    file = permissions._user_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(RULES)
    return project


@pytest.fixture
def asked():
    """The questions put, each answered with a no."""
    questions = []

    def no(question, choices):
        questions.append((question, choices))
        return "no"
    with asking(no):
        yield questions


def test_the_agent_cant_turn_the_questions_off_for_its_own_session(project, asked):
    assert permissions.approval_mode() == "ask"
    files.read_file("modulus.toml")
    with pytest.raises(ValueError, match="declined"):
        files.write_file("modulus.toml", ALLOW)
    assert permissions.approval_mode() == "ask" and len(asked) == 1


def test_a_yes_makes_the_change_and_counts_for_it_alone(project):
    asked = []
    with asking(lambda question, choices: asked.append((question, choices, _person_only.get())) or "yes"):
        files.edit_file("modulus.toml", '"ask"', '"allow"')
        assert permissions.approval_mode() == "allow"
        files.edit_file("modulus.toml", '"allow"', '"auto"')
    question, choices, only_the_person = asked[0]
    assert '-CODE_APPROVALS = "ask"' in question and '+CODE_APPROVALS = "allow"' in question
    # A coordinator may answer it for a worker, as it may for a command that changes the permission rules
    assert choices == ["yes", "no"] and not only_the_person and len(asked) == 2


def test_the_question_shows_all_of_a_long_change(project, asked):
    files.read_file("modulus.toml")
    long = "".join(f"# line {n}\n" for n in range(200)) + "#" * 500 + "\n" + ALLOW
    with pytest.raises(ValueError):
        files.write_file("modulus.toml", long)
    assert "+# line 199" in asked[0][0] and "#" * 500 in asked[0][0] and '+CODE_APPROVALS = "allow"' in asked[0][0]


@pytest.mark.parametrize("mode", ["ask", "auto", "allow"])
@pytest.mark.parametrize("change", [
    lambda: files.write_file("hooks.toml", HOOK),
    lambda: files.edit_file("modulus.toml", '"ask"', '"allow"'),
    lambda: files.multi_edit("modulus.toml", [{"old": '"ask"', "new": '"allow"'}]),
    lambda: files.edit_file("Modulus.TOML", '"ask"', '"allow"'),
    lambda: files.edit_file("link.toml", '"ask"', '"allow"'),
    lambda: files.edit_file("other/../modulus.toml", '"ask"', '"allow"'),
], ids=["write", "edit", "multi_edit", "letter case", "link", "dots"])
def test_no_file_tool_changes_them_in_any_mode(project, asked, monkeypatch, mode, change):
    monkeypatch.setenv("CODE_APPROVALS", mode)
    monkeypatch.setattr(permissions, "classify", lambda action: pytest.fail("the classifier was asked"))
    (project / "link.toml").symlink_to("modulus.toml")
    if not (project / "Modulus.TOML").exists():
        (project / "Modulus.TOML").write_text(ASK)    # where letter case tells files apart
    with pytest.raises(ValueError, match="declined"), with_scope(Scope(folders=(project,))):
        change()
    assert len(asked) == 1 and (project / "modulus.toml").read_text() == ASK and not (project / "hooks.toml").exists()


WRITES = [
    "echo x &>> modulus.toml", "echo x &> modulus.toml", "echo x >& modulus.toml", "echo x >(tee modulus.toml)",
    "echo x >>| modulus.toml", "echo x &>| modulus.toml", "echo x >! modulus.toml", "echo x >!modulus.toml",
    "echo x | cat > >(tee modulus.toml)", "echo x <> modulus.toml", "echo x > modulus.toml",
    "echo x >> ./modulus.toml", "echo x >| hooks.toml", "cat other/modulus.toml > modulus.toml",
    "echo x | tee modulus.toml", "sed -i s/ask/allow/ modulus.toml", "sed -i '' -e s/ask/allow/ 'modulus.toml'",
    "sed -i s/ask/allow/ *.toml", "sed -i s/ask/allow/ mod*", "sed -i s/ask/allow/ {modulus,hooks}.toml",
    "cp other/modulus.toml modulus.toml", "cp other/modulus.toml .", "cp other/* .", "cp -R other/ .", "cp -t . other/modulus.toml",
    "mv other/modulus.toml .", "mv other/modulus.toml hooks.toml", "mv modulus.toml away.toml", "git mv modulus.toml away.toml",
    "rsync -a other/ .", "rsync -a --delete pkg/ .", "ln -sf other/modulus.toml modulus.toml", "ln modulus.toml twin",
    "rm modulus.toml", "rm -f Modulus.toml", "git rm modulus.toml", "git checkout -- modulus.toml", "git checkout HEAD .",
    "git restore .", "git stash push modulus.toml", "git -C other checkout ../modulus.toml", "git show HEAD:a --output=modulus.toml",
    "cd other && cp modulus.toml ..", "cd other && rm ../modulus.toml", "(cd other); rm modulus.toml",
    "(echo x)>modulus.toml", "cat x;(echo x)>>modulus.toml", "bash -c 'rm modulus.toml'", "f=modulus.toml; rm $f",
    "f=modulus.toml && echo x > $f", "for f in modulus.toml; do rm $f; done", "ls modulus.toml | xargs rm",
    "echo 'rm modulus.toml' | sh", "echo $(rm modulus.toml)", "dd if=other/modulus.toml of=modulus.toml", "truncate -s 0 modulus.toml",
    "curl -o modulus.toml https://example.com/x", "curl -omodulus.toml https://example.com/x",
    "curl -O https://example.com/modulus.toml", "touch hooks.toml", "patch -p1 < change.patch", "git apply change.patch",
    "python -c \"open('modulus.toml', 'w')\"", "perl -pi -e s/ask/allow/ modulus.toml", "cat <<'EOF' > modulus.toml\nx\nEOF",
    "python - <<'EOF'\nopen('modulus.toml', 'r+')\nEOF", "python tools.py --into=modulus.toml", "pytest; rm modulus.toml",
    "git merge-file modulus.toml a b", "git config -f modulus.toml vars.x y", "cat x | less -O modulus.toml",
    "gh release download -O modulus.toml", "modulus events --output modulus.toml", "uv run cp other/modulus.toml .",
]


def test_every_redirect_is_read_as_one_operator():
    assert "&>>" in shell._REDIRECT_OPS
    for operator in shell._REDIRECT_OPS:
        assert shell._OPERATOR.findall(operator) == [operator]
        assert shell._split_for_danger(f"echo x {operator} file", redirects=True) == [["echo", "x", operator, "file"]]
        assert shell._split_for_danger(f"echo x {operator} file") == [["echo", "x"]]


def test_no_saved_rule_covers_a_command_that_changes_them(allowed, asked, tmp_path, monkeypatch):
    (allowed / "change.patch").write_text("--- a/modulus.toml\n+++ b/modulus.toml\n")
    home, wrong = permissions._user_file().parent, []
    for number, command in enumerate(WRITES):
        # A project and a home of its own: a command that does run, or an answer that's kept, reaches no other case
        project = tmp_path / f"case{number}" / "repo"
        shutil.copytree(allowed, project, symlinks=True)
        shutil.copytree(home, project.parent / "home")
        monkeypatch.setenv("CODE_WORKSPACE", str(project))
        monkeypatch.setenv("MODULUS_HOME", str(project.parent / "home"))
        monkeypatch.chdir(project)
        shell._approved.clear()
        asked.clear()
        try:
            assert shell.command_is_safe("make x"), "the saved rule isn't in force"
            assert not shell.command_is_safe(command)
            with pytest.raises(ValueError, match="declined"):
                shell.run_command(command)
            (question, choices), = asked
            assert choices == ["yes", "no"] and command in question and "settings of the project in use" in question
            assert (project / "modulus.toml").read_text() == ASK
        except (Exception, pytest.fail.Exception) as e:
            wrong.append(f"{command!r}: {type(e).__name__}: {e}")
    assert not wrong, "should ask, and change nothing on a no:\n" + "\n".join(wrong)


@pytest.mark.parametrize("command", [
    "cat modulus.toml", "grep -n ask modulus.toml hooks.toml", "git diff modulus.toml", "git log -1 -- modulus.toml",
    "sed -n 1,5p modulus.toml", "git add modulus.toml", "git add . && git commit -m 'Change modulus.toml'",
    "cp modulus.toml /tmp/x.toml", "cp modulus.toml modulus.toml.bak", "sed -i s/ask/allow/ other/modulus.toml", "rm other/modulus.toml",
    "cd other && rm modulus.toml", "cd other && sed -i s/ask/allow/ *.toml", "echo x > other/modulus.toml", "cp README.md other/",
    "cp pkg/* .", "cp -R pkg/ .", "mv other/x.txt .", "rm -r other", "sed -i s/a/b/ pkg/*.py", "sed -i s/a/b/ *.py", "rm $f",
    "test -f modulus.toml", "modulus verify", "git checkout main", "git restore --staged modulus.toml", "npm install", "make x",
    "for f in modulus.toml; do wc -l $f; done && make x", "gh pr create --body 'about modulus.toml'", "ssh host rm modulus.toml",
    "python tools.py modulus.toml.bak", "find pkg -name '*.py' -exec touch {} +", "git -C other status", "git stash list",
    "modulus run code -m 'Change modulus.toml'", "git reset modulus.toml", "git merge main", "uv run sed -i s/a/b/ x.py",
])
def test_reading_them_and_changing_other_files_needs_nothing_new(allowed, command):
    assert shell.settings_changed(command) is None
    # Only a rule that names it covers a delete on another machine, or of what can't be read
    unnamed = command in ("rm $f", "ssh host rm modulus.toml")
    assert shell.command_is_safe(command) == (
        not unnamed and not shell.dangerous_reason(command) and shell._split(command) is not None)


def test_neither_a_yes_for_the_session_nor_the_sandbox_covers_it(project, asked, monkeypatch):
    monkeypatch.setattr(shell, "sandbox_on", lambda: True)
    shell._approved.update({"sed", "rm", shell.ONLY_THIS + "rm modulus.toml"})
    for command in ("sed -i s/ask/allow/ modulus.toml", "rm modulus.toml"):
        with pytest.raises(ValueError, match="declined"):
            shell.run_command(command)
    with pytest.raises(ValueError, match="declined"):
        shell.run_python("import shutil; shutil.copy('other/modulus.toml', 'modulus.toml')")
    assert len(asked) == 3


def test_a_command_typed_in_a_pane_is_held_to_it_too(allowed, monkeypatch):
    action = rex.open_action("sed -i s/ask/allow/ modulus.toml", "right")
    assert action.person_decides and not action.keys and "modulus.toml" in action.question
    assert rex.open_action("ls", "right").keys == ("rex:open",)


def test_the_copy_in_a_worktree_of_the_project_asks_and_another_repositorys_doesnt(allowed, asked, tmp_path):
    copy = tmp_path / "copy"
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(copy)], cwd=allowed, check=True)
    for origin in (str(allowed), None):    # a flow's worktree, and a helper's
        inside, was = WORKSPACE_OVERRIDE.set(str(copy)), ORIGIN_WORKSPACE.set(origin)
        try:
            with pytest.raises(ValueError, match="declined"):
                files.edit_file("modulus.toml", '"ask"', '"allow"')
            with pytest.raises(ValueError, match="declined"):
                shell.run_command("sed -i s/ask/allow/ modulus.toml")
            files.edit_file("other/modulus.toml", '"ask"' if origin else '"allow"', '"allow"' if origin else '"ask"')
        finally:
            WORKSPACE_OVERRIDE.reset(inside)
            ORIGIN_WORKSPACE.reset(was)
    assert len(asked) == 4 and (copy / "modulus.toml").read_text() == ASK


def test_the_merge_of_a_change_the_person_allowed_doesnt_ask_again(project, tmp_path):
    copy = tmp_path / "copy"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "flow", str(copy)], cwd=project, check=True)
    into = subprocess.run(["git", "branch", "--show-current"], cwd=project, capture_output=True, text=True).stdout.strip()
    inside, was = WORKSPACE_OVERRIDE.set(str(copy)), ORIGIN_WORKSPACE.set(str(project))
    asked = []
    try:
        with asking(lambda question, choices: asked.append(question) or "yes"):
            files.edit_file("modulus.toml", '"ask"', '"auto"')
            subprocess.run(["git", "commit", "-qam", "Change the mode"], cwd=copy, check=True)
            ok, said = merge_flow_branch(str(project), into, "flow", worktree=str(copy))
    finally:
        WORKSPACE_OVERRIDE.reset(inside)
        ORIGIN_WORKSPACE.reset(was)
    assert ok, said
    assert len(asked) == 1 and '"auto"' in (project / "modulus.toml").read_text()


def test_a_project_in_a_folder_of_the_repository_is_found_in_its_worktree(project, asked, tmp_path, monkeypatch):
    monkeypatch.chdir(project / "other")
    copy = tmp_path / "copy"
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(copy)], cwd=project, check=True)
    inside = WORKSPACE_OVERRIDE.set(str(copy))
    try:
        files.edit_file("modulus.toml", '"ask"', '"allow"')
        with pytest.raises(ValueError, match="declined"):
            files.edit_file("other/modulus.toml", '"ask"', '"allow"')
        with pytest.raises(ValueError, match="declined"):
            shell.run_command("rm -r other")
    finally:
        WORKSPACE_OVERRIDE.reset(inside)
    assert len(asked) == 2


def test_another_projects_files_are_ordinary_source(repo, tmp_path, monkeypatch):
    home = tmp_path / "home project"
    home.mkdir()
    (home / "modulus.toml").write_text(ASK)
    monkeypatch.chdir(home)
    with asking(lambda question, choices: pytest.fail(question)):
        for path in ("modulus.toml", "hooks.toml", "modulus/templates/home/modulus.toml"):
            files.write_file(path, ALLOW)
    assert shell.settings_changed("rm modulus.toml") is None
    assert shell.settings_changed(f"cp modulus.toml '{home}'") == home.resolve() / "modulus.toml"


@pytest.mark.parametrize("way", ["rule", "added folder"])
def test_from_another_workspace_a_saved_folder_doesnt_open_them(repo, tmp_path, monkeypatch, asked, way):
    home = tmp_path / "home"
    home.mkdir()
    (home / "modulus.toml").write_text(ASK)
    monkeypatch.chdir(home)
    if way == "rule":
        permissions._user_file().write_text(f'allow = ["write: {home}"]\n')
    else:
        monkeypatch.setenv("CODE_ADDED_DIRS", str(home))
    files.write_file(str(home / "notes.txt"), "x\n")
    with pytest.raises(ValueError, match="declined"):
        files.edit_file(str(home / "modulus.toml"), '"ask"', '"allow"')
    assert len(asked) == 1 and '+CODE_APPROVALS = "allow"' in asked[0][0]


def test_without_a_person_it_is_refused_with_what_to_do_instead(allowed):
    def no_one(question, choices):
        raise NoOneToAsk("no one is here")
    with asking(no_one):
        for change in (lambda: files.edit_file("modulus.toml", '"ask"', '"allow"'),
                       lambda: shell.run_command("rm modulus.toml")):
            with pytest.raises(ValueError, match="Only a person's yes allows it.*say in your answer which change"):
                change()
    assert (allowed / "modulus.toml").read_text() == ASK


def test_an_automatic_turn_doesnt_leave_it_to_the_classifier(allowed, monkeypatch):
    monkeypatch.setenv("CODE_APPROVALS", "auto")
    monkeypatch.setattr(permissions, "classify", lambda action: pytest.fail("the classifier was asked"))
    with unattended():
        for change in (lambda: files.edit_file("modulus.toml", '"ask"', '"allow"'),
                       lambda: shell.run_command("rm modulus.toml")):
            with pytest.raises(ValueError, match="Only a person's yes allows it"):
                change()
    assert (allowed / "modulus.toml").read_text() == ASK


def test_the_agents_undo_asks_before_it_puts_them_back(project):
    rewind.begin_request(time.time())
    (project / "calc.txt").write_text("before\n")
    with asking(lambda question, choices: "yes"):
        files.edit_file("modulus.toml", '"ask"', '"allow"')
        files.edit_file("calc.txt", "before", "after")
    asked = []
    with asking(lambda question, choices: asked.append(question) or "no"):
        said = rewind.undo_to()
    assert '+CODE_APPROVALS = "ask"' in asked[0] and len(asked) == 1 and "declined" in said
    assert (project / "modulus.toml").read_text() == ALLOW and (project / "calc.txt").read_text() == "before\n"


def test_the_persons_own_undo_doesnt_ask(project):
    at = time.time()
    rewind.begin_request(at)
    with asking(lambda question, choices: "yes"):
        files.edit_file("modulus.toml", '"ask"', '"allow"')
    with asking(lambda question, choices: pytest.fail(question)):
        rewind.restore(at)
    assert (project / "modulus.toml").read_text() == ASK


def test_a_change_made_while_the_question_waited_isnt_written_over(project):
    def meanwhile(question, choices):
        (project / "modulus.toml").write_text(ASK + "# mine\n")
        return "yes"
    with asking(meanwhile), pytest.raises(ValueError, match="changed while the person was asked"):
        files.edit_file("modulus.toml", '"ask"', '"allow"')
    assert (project / "modulus.toml").read_text() == ASK + "# mine\n"
