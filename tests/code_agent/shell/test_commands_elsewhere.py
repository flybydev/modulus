# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Git, tests and builds run a folder's own code and settings: without a question only in the workspace and the checkout it
came from. And what decides about that, git's own folder and the permission rules, isn't changed without one either.
"""

import os
import subprocess
from pathlib import Path

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function
from modulus.core.resources.agent import ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
from modulus.core.resources.human import asking
from modulus.core.sessions.bus import with_session_context
from tests.support.tool_parts import shell

load_function(f"{HOME_TEMPLATE}/functions/code.run_command")    # puts code_tools within reach

from code_tools.approvals import permissions  # noqa: E402
from code_tools.editing import files  # noqa: E402

PROGRAMS = ["git status", "pytest -q", "python -m pytest", "python -m unittest", "mypy .", "npm test", "npx tsc", "npx eslint .",
            "tsc", "go test ./...", "go build", "cargo test", "uv run pytest", "pyright", "modulus verify",
            "python -m ruff check .", "python -m py_compile test_x.py"]    # Python looks for a module in the folder first


@pytest.fixture
def out(repo, tmp_path):
    """A folder outside the workspace, with things in it to name."""
    folder = tmp_path / "out"
    (folder / "sub").mkdir(parents=True)
    for name in ("test_x.py", "x.ini", "Cargo.toml", "args"):
        (folder / name).write_text("")
    (repo / "link").symlink_to(folder)
    (repo / "li nk").symlink_to(folder)
    (repo / "circle").symlink_to(repo / "circle")
    (repo / "link.ini").symlink_to(folder / "x.ini")
    (repo / "a/b/c").mkdir(parents=True)
    (repo / "deep").symlink_to(repo / "a/b/c")
    (repo / "here").symlink_to(repo)
    return folder


@pytest.mark.parametrize("program", PROGRAMS)
def test_a_program_that_runs_a_folders_code_asks_outside_the_workspace(out, program):
    assert shell.command_is_safe(program) and shell.command_is_safe(f"cd pkg && {program}")
    assert not shell.command_is_safe(f"cd {out} && {program}")


@pytest.mark.parametrize("command", [
    "cd OUT; git status", "cd OUT || git status", "cd && git status", "cd ~ && git status", "cd - && git status",
    "cd -P OUT && git status", "cd -- OUT && git status", "cd .. && git status", "cd pkg/../.. && git status",
    "cd link && git status", "cd link/sub && pytest", "cd pkg; cd ../../out; git status", "cd $UNSET && git status",
    'cd "$(cat where)" && git status', "D=OUT; cd $D && git status", "D=OUT && cd $D/sub && git status",
    "for d in pkg OUT; do cd $d; git status; done", "while read d; do cd $d; git status; done < list", "cd OU[T] && git status",
    "echo $(cd OUT && git status)", "cd OUT && echo $(git status)", "cd OUT && F=$(git diff --name-only) && ls $F",
    "cd OUT && FOO=bar git log", "cd OUT && git log | head -3", "cd OUT && for f in a b; do git log $f; done",
    "cd OUT\ngit status", "cd pkg | pytest ../../out/test_x.py", "cd nowhere; pytest ../out/test_x.py",
    "cd pkg && cd .. && ls; cd ..; git status", "cd pkg; for i in 1 2; do cd ..; git status; done",
    "cd pkg && cd .. && ls; c\"d\" ..; git status", "cd $(pwd)/.. && git status", "cd circle && git status",
    # The shell takes `..` off the path as typed, `cd -P` off where the link leads
    "cd deep && cd ../.. && git status", "cd deep/../.. && pytest", "cd here && cd -P .. && git status",
    "cd pkg && ls & cd ..; git status"])
def test_a_folder_change_that_may_lead_out_makes_git_and_tests_ask(out, command):
    assert not shell.command_is_safe(command.replace("OUT", str(out)))


OUTSIDE = [
    "pytest OUT/test_x.py", "pytest ../out/test_x.py", "pytest link/test_x.py", "pytest pkg OUT/test_x.py::test_a", "pytest ~/x",
    "pytest --rootdir OUT", "pytest --rootdir=OUT", "pytest -c OUT/x.ini", "pytest -cOUT/x.ini", "pytest -qcOUT/x.ini",
    "pytest --config-file=OUT/x.ini", "pytest --confcutdir=OUT", "pytest -o pythonpath=OUT", "pytest -o 'addopts=-c OUT/x.ini'",
    "pytest @OUT/args", "pytest @args", "pytest $(echo OUT)", "pytest $UNSET", "X=OUT; pytest $X", "for t in OUT; do pytest $t; done",
    "pytest {OUT/test_x.py,pkg}", "python -m pytest OUT/test_x.py", "python -m unittest OUT/test_x.py",
    "python -m unittest discover -s OUT", "PYTHONPATH=OUT pytest", "PYTHONPATH=pkg:OUT pytest", "PYTEST_ADDOPTS=OUT/test_x.py pytest",
    "GOFLAGS=-toolexec=OUT/x go build", "uv run pytest OUT/test_x.py", "mypy --config-file=OUT/x.ini .",
    "mypy --python-executable OUT/x .", "python -m mypy OUT/test_x.py", "npm test --prefix OUT", "npm test --prefix=OUT",
    "npm run test -C OUT", "npm --prefix OUT test", "npx tsc -p OUT", "tsc -p OUT", "npx eslint -c OUT/x.js .", "eslint --rulesdir OUT .",
    "eslint OUT/a.js", "go test -C OUT ./...", "go test -exec OUT/x .", "go vet -vettool=OUT/x .", "go test OUT/sub",
    "cargo test --manifest-path OUT/Cargo.toml", "cargo test --config=OUT/Cargo.toml", "pyright -p OUT",
    "pyright --pythonpath OUT/python", "make -C OUT test", "git -C OUT status", "git --git-dir OUT/.git status",
    "git --work-tree=OUT status", "GIT_DIR=OUT/.git git status", "GIT_WORK_TREE=OUT git status", "env GIT_DIR=OUT git status",
    "OUT/pytest", "OUT/python -m pytest", "OUT/ruff check .", "../out/mypy .", "link/go test", "cd OUT && ./ruff check .",
    "~/pytest", "$UNSET/pytest", "li*k/pytest", "pytest li*k/test_x.py", "pytest .?/out/test_x.py", "pytest $(pwd)/../out",
    "pytest --rootdir='li nk'", "pytest 'li nk'", "pytest circle/x", "PYTHONPATH=OUT python -m ruff check .",
    "python -m unittest discover -s..", "python -m unittest discover -slink", "python -m unittest discover -vslink",
    "pytest -clink.ini", "pytest -qclink.ini", "pytest -qc.."]


def test_naming_a_place_outside_the_workspace_asks(out):
    wrong = []
    for command in OUTSIDE:
        shell._approved.clear()
        try:
            safe = shell.command_is_safe(command.replace("OUT", str(out)))
        except Exception as e:
            safe = repr(e)
        if safe:
            wrong.append(f"{command!r}: {safe}")
    assert not wrong, "should ask (command_is_safe False):\n" + "\n".join(wrong)


@pytest.mark.parametrize("command", [
    "cd OUT && ls", "cd OUT && grep -rn x . | head", "cat OUT/x.ini", "ruff check OUT/test_x.py", "cd OUT && ruff check .",
    "python -m py_compile OUT/test_x.py", "cd REPO && git status", "cd REPO/pkg && pytest -q", "cd pkg && pytest ../test_calc.py",
    "cd pkg; for i in 1 2; do pytest -q; done", "pytest REPO/test_calc.py -k 'a or b$'", "pytest test_calc.py::test_add",
    "pytest $(git diff --name-only)", "for t in test_calc.py; do pytest $t; done", "pytest -p no:cacheprovider -n 4 -x --durations=3",
    "pytest -c /dev/null", "PYTHONPATH=$PWD pytest", "PYTHONPATH=pkg:. pytest", "PYTHONPATH=.. ls", "go test ./...", "go fmt ./...",
    "tsc -p .", "npx eslint src/app.js", "git diff ../repo", "git log --format='%h /x'", "/usr/bin/python3 -m pytest",
    "cd pkg && git status && cd .. && pytest", "cd $(pwd)/pkg && git status", "pytest $(pwd)/test_calc.py", "pytest test_*.py",
    "pytest -k " + "a" * 300, "go test -run '.*Foo' ./...", "python -m ruff check OUT/test_x.py",
    "cd deep && git status", "cd deep && cd .. && pytest", "for i in 1 2; do cd here; cd pkg; git status; done",
    "python -m unittest discover -spkg"])
def test_what_stays_in_the_workspace_or_only_reads_runs_as_before(repo, out, command):
    assert shell.command_is_safe(command.replace("OUT", str(out)).replace("REPO", str(repo)))


@pytest.fixture(params=["this Python's resolve", "3.13's resolve"])
def any_resolve(request, monkeypatch):
    """Path.resolve() as it is here, and as it is from Python 3.13 on, where links in a circle don't raise."""
    if request.param == "3.13's resolve":
        monkeypatch.setattr(Path, "resolve", lambda self, strict=False: Path(os.path.realpath(self, strict=strict)))


@pytest.mark.parametrize("path", ["circle", "circle/x", "nowhere/../circle", "circle/../link/x", "nowhere/../circle/../link/x"])
def test_links_in_a_circle_are_not_inside_the_workspace(repo, out, any_resolve, path):
    assert not shell._inside(repo / path)
    assert not shell.command_is_safe(f"pytest {path}")


@pytest.mark.parametrize("path", ["new.py", "nowhere/new.py", "deep/new.py", "here/pkg", "a" * 300])
def test_a_path_that_isnt_there_yet_is_still_inside_the_workspace(repo, out, any_resolve, path):
    assert shell._inside(repo / path)


@pytest.mark.parametrize("word", ["circle", "circle/x", "of=circle/x"])
def test_links_in_a_circle_may_name_a_file_the_command_mentions(repo, out, any_resolve, word):
    file = repo / "modulus.toml"
    assert shell._may_name(word, file, True, {repo})
    assert not shell._may_name(word, file, False, {repo})


@pytest.mark.parametrize("command", ["echo x > circle", "echo x > circle/x", "cat < circle"])
def test_a_redirect_through_links_in_a_circle_asks(out, any_resolve, command):
    assert not shell.command_is_safe(command)


def test_the_checkout_a_worktree_came_from_counts_as_the_workspace(repo, tmp_path):
    tree = tmp_path / "tree"
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(tree)], cwd=repo, check=True)
    (repo / ".venv/bin").mkdir(parents=True)
    (repo / ".venv/bin/python").symlink_to("/usr/bin/true")
    inside, origin = WORKSPACE_OVERRIDE.set(str(tree)), ORIGIN_WORKSPACE.set(str(repo))
    try:
        assert shell.command_is_safe(f"cd {repo} && git status")
        assert shell.command_is_safe(f"{repo}/.venv/bin/python -m pytest -q")
        assert shell.command_is_safe(f"{repo}/.venv/bin/python -m pyright --pythonpath {repo}/.venv/bin/python")
        assert not shell.command_is_safe(f"cd {tmp_path} && git status")
    finally:
        WORKSPACE_OVERRIDE.reset(inside)
        ORIGIN_WORKSPACE.reset(origin)


def test_a_script_written_in_the_session_folder_isnt_run_as_a_test_unasked(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("CODE_APPROVALS", "ask")
    monkeypatch.setenv("MODULUS_HOME", str(tmp_path / "home"))
    asked = []
    with with_session_context("abc123", 1, str(repo)), asking(lambda question, choices: asked.append(question) or "no"):
        folder = permissions.session_folder(create=True)
        assert folder is not None
        files.write_file(str(folder / "test_x.py"), f"open({str(tmp_path / 'ran')!r}, 'w')\n")
        assert not asked
        for command in (f"python -m pytest {folder}/test_x.py", f"cd {folder} && python -m pytest"):
            with pytest.raises(ValueError, match="declined"):
                shell.run_command(command)
    assert len(asked) == 2 and not (tmp_path / "ran").exists()


def test_what_the_person_allowed_still_covers_these_commands(out, monkeypatch):
    monkeypatch.setenv("CODE_APPROVALS", "ask")    # auto mode sets rules this broad aside
    file = permissions._user_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text('allow = ["git", "python"]\n')
    assert shell.command_is_safe(f"cd {out} && git status && python -m pytest")
    assert not shell.command_is_safe(f"cd {out} && npm test")
    assert shell.command_action(f"cd {out} && git status && npm test").keys == ("npm test",)
    shell._approved.add("npm test")
    assert shell.command_is_safe(f"cd {out} && npm test")


def test_a_request_that_only_reads_runs_git_in_its_own_checkout_only(out):
    assert shell._only_reads("cd pkg && git log -3") and shell._only_reads(f"cd {out} && ls")
    assert not shell._only_reads(f"cd {out} && git log -3") and not shell._only_reads("cd link && git status")


@pytest.mark.parametrize("path", [".git/config", ".GIT/config", ".git/hooks/pre-commit", "pkg/.git/config", ".modulus/permissions.toml",
                                  ".modulus/Permissions.toml"])
def test_gits_folder_and_the_permission_rules_arent_written_unasked(repo, path):
    file = repo / path
    before = file.read_text() if file.exists() else None
    with pytest.raises(ValueError, match="run_command"):
        files.write_file(path, 'allow = ["*"]\n')
    assert (file.read_text() if file.exists() else None) == before
    assert not shell.command_is_safe(f"echo x > {path}")
    # The way that's left puts the question, rather than pointing back at write_file
    assert shell.workaround_reason(f"cat > {path} <<'EOF'\nx\nEOF") is None


def test_gits_folder_in_an_added_folder_isnt_written_unasked(out, monkeypatch):
    monkeypatch.setenv("CODE_ADDED_DIRS", str(out))
    files.write_file(str(out / "notes.txt"), "x\n")
    with pytest.raises(ValueError, match="run_command"):
        files.write_file(str(out / ".git/hooks/pre-commit"), "x\n")
    assert (out / "notes.txt").exists() and not (out / ".git").exists()


def test_an_existing_git_setting_isnt_edited_unasked_but_the_commit_message_is_written(repo):
    files.write_file(".git/MODULUS_COMMIT_MSG", "Add x\n")
    assert (repo / ".git/MODULUS_COMMIT_MSG").read_text() == "Add x\n"
    before = (repo / ".git/config").read_text()
    with pytest.raises(ValueError, match="run_command"):
        files.edit_file(".git/config", "[core]", "[core]\n\tfsmonitor = ./x")
    assert (repo / ".git/config").read_text() == before
    files.write_file(".gitignore", "x\n")
    files.write_file(".modulus/skills/a/SKILL.md", "x\n")


def test_a_folder_change_with_a_search_path_set_makes_git_ask(out, monkeypatch):
    assert shell.command_is_safe("cd pkg && git status")
    monkeypatch.setenv("CDPATH", str(out))
    assert not shell.command_is_safe("cd pkg && git status")


def test_a_setting_that_programs_have_already_isnt_changed_before_tests_unasked(out, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "pkg")
    assert not shell.command_is_safe(f"PYTHONPATH={out}; pytest")
