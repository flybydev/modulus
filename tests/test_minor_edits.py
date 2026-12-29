# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The minor edits the coordinator makes to the repository itself (code_tools/minor_edits.py): which files take one, that
an edit and its commit are one step that no merge gets into, and that a refused or failed one changes nothing.
"""

from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core import settings
from modulus.core.build import load_function
from modulus.core.merge_queue import QueuedMerge
from modulus.core.worktree import _git_merge_lock, merge_flow_branch
from tests.fakes import tool_call
from tests.test_escalation import _escalated
from tests.test_escalation import _home as _home
from tests.test_escalation import working_flow as working_flow

PYPROJECT = """[project]
name = "calc"  # the package
version = "0.1.0"
dependencies = ["httpx>=0.1.0"]
"""


def code(name):
    return load_function(f"{HOME_TEMPLATE}/functions/code.{name}")


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


def edit(path, old, new, subject="Say it better"):
    return code("edit_own_file")(str(path), old, new, commit_subject=subject)


def write(path, content, subject="Add a page"):
    return code("write_own_file")(str(path), content, commit_subject=subject)


@pytest.fixture
def project(repo):
    """The sample repository with documentation, versions and ignored notes, all committed."""
    for name, text in {
            "README.md": "# Calc\n\nAdds.\n", "CHANGELOG": "0.1.0: first\n", "docs/guide.rst": "Guide\n",
            "docs/agents.md": "About agents\n", "docs/conf.py": "x = 1\n", "docs/requirements.txt": "sphinx\n",
            "AGENTS.md": "Rules\n", "CLAUDE.md": "Rules\n", "skills/a/notes.md": "Skill\n", "prompts/a.md": "Prompt\n",
            ".github/ci.md": "CI\n", "tests/README.md": "Tests\n", "uv.lock": "lock\n", "settings.toml": "a = 1\n",
            "notes.txt": "text\n", "pyproject.toml": PYPROJECT,
            "package.json": '{\n  "name": "calc",\n  "version": "0.1.0",\n  "dependencies": {"a": "0.1.0"}\n}\n',
            "Cargo.toml": '[package]\nname = "calc"\nversion = "0.1.0"\n', ".gitignore": "design/\n*.log\n.modulus/\n",
    }.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "Add the project files")
    (repo / "design").mkdir()
    (repo / "design/ROADMAP.md").write_text("1. Parser\n")
    (repo / "design/run.log").write_text("log\n")
    return repo


@pytest.fixture
def unchanged(project):
    """At the end of the test, the repository is as it was: no commit, nothing uncommitted."""
    head = git(project, "rev-parse", "HEAD")
    yield project
    assert git(project, "rev-parse", "HEAD") == head and git(project, "status", "--porcelain") == ""


# ---------- which files ----------

@pytest.mark.parametrize("path, old", [("README.md", "Adds."), ("CHANGELOG", "first"), ("docs/guide.rst", "Guide"),
                                       ("docs/agents.md", "About")])
def test_documentation_is_edited_and_committed_at_once(project, path, old):
    head = git(project, "rev-parse", "HEAD")
    said = edit(path, old, "Better")
    assert "Better" in (project / path).read_text() and git(project, "status", "--porcelain") == ""
    assert git(project, "rev-parse", "HEAD^") == head and git(project, "show", "--format=", "--name-only") == path
    assert git(project, "log", "-1", "--format=%s") == "Say it better"
    assert "Co-authored-by: Modulus" in git(project, "log", "-1", "--format=%b")
    assert git(project, "rev-parse", "--short", "HEAD") in said and "No tests" not in said


def test_a_new_page_is_committed_too(project):
    write("docs/new/page.md", "# Page\n")
    assert git(project, "show", "HEAD:docs/new/page.md") == "# Page" and git(project, "status", "--porcelain") == ""


@pytest.mark.parametrize("path, old, new", [
    ("pyproject.toml", 'version = "0.1.0"', 'version = "0.2.0"'),
    ("package.json", '"version": "0.1.0"', '"version": "0.2.0"'), ("Cargo.toml", "0.1.0", "0.2.0-rc.1")])
def test_the_version_is_bumped_without_tests(project, path, old, new):
    assert "No tests were run" in edit(path, old, new, "Bump version to 0.2.0")
    assert new in git(project, "show", f"HEAD:{path}") and git(project, "status", "--porcelain") == ""


def test_a_version_edit_that_changes_anything_else_is_refused(unchanged):
    for path, old, new in (
            ("pyproject.toml", 'version = "0.1.0"\ndependencies = ["httpx>=0.1.0"]',
             'version = "0.2.0"\ndependencies = ["httpx>=0.2.0"]'),
            ("pyproject.toml", "httpx", "requests"),
            ("pyproject.toml", '# the package\nversion = "0.1.0"', '# my package\nversion = "0.2.0"'),
            ("pyproject.toml", 'version = "0.1.0"', 'version = "0.2.0"\nreadme = "x"'),
            ("pyproject.toml", 'version = "0.1.0"', 'version = "next"'),
            ("pyproject.toml", 'version = "0.1.0"', 'version = "0.2.0'),
            ("pyproject.toml", 'version = "0.1.0"\n', ""),
            ("package.json", '"0.1.0",\n  "dependencies": {"a": "0.1.0"}', '"0.2.0",\n  "dependencies": {"a": "0.2.0"}')):
        with pytest.raises(ValueError, match="only the project's version"):
            edit(path, old, new, "Bump version to 0.2.0")


def test_everything_else_goes_to_a_worker(unchanged, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("Outside\n")
    for path in ("pkg/calc.py", "tests/README.md", "tests/test_calc.py", "docs/conf.py", "docs/requirements.txt",
                 "notes.txt", "settings.toml", "uv.lock", "AGENTS.md", "CLAUDE.md", "skills/a/notes.md", "prompts/a.md",
                 ".github/ci.md", ".gitignore", "design/run.log", str(outside)):
        file = unchanged / path
        text = file.read_text()
        with pytest.raises(ValueError, match="Give the change to a worker"):
            edit(path, text, "changed\n")
        assert file.read_text() == text, path
    for path in (".env", "docs/secrets.txt", "node_modules/a/README.md", "docs/SKILL.md", "agents.override.md",
                 "agents/reviewer.md", "scripts/changelog"):
        with pytest.raises(ValueError, match="Give the change to a worker"):
            write(path, "x\n")
        assert not (unchanged / path).exists(), path


def test_a_link_is_judged_by_what_it_leads_to(project, tmp_path):
    (tmp_path / "outside.md").write_text("Outside\n")
    links = {"a.md": "pkg/calc.py", "b.md": "AGENTS.md", "c.md": str(tmp_path / "outside.md"), "GEMINI.md": "README.md"}
    for name, target in links.items():
        (project / name).symlink_to(target)
    (project / "design/skill").symlink_to("../skills")
    git(project, "add", "-A")
    git(project, "commit", "-qm", "Add links")
    head = git(project, "rev-parse", "HEAD")
    for name in (*links, "design/skill/a/notes.md"):
        text = (project / name).read_text()
        with pytest.raises(ValueError, match="Give the change to a worker"):
            edit(name, text, "changed\n")
        assert (project / name).read_text() == text, name
    assert git(project, "rev-parse", "HEAD") == head


def test_notes_git_ignores_are_edited_in_place_with_a_backup(project):
    head, long = git(project, "rev-parse", "HEAD"), "\n".join(f"{n}. Item" for n in range(60))
    # Also while a merge runs: it doesn't touch files git ignores
    with _git_merge_lock(str(project)):
        said = edit("design/ROADMAP.md", "1. Parser", long, "")
    assert (project / "design/ROADMAP.md").read_text() == long + "\n"
    assert git(project, "rev-parse", "HEAD") == head and git(project, "status", "--porcelain") == ""
    backup = Path(said.rpartition("The file as it was: ")[2])
    assert backup.read_text() == "1. Parser\n" and project not in backup.parents


def test_the_setting_decides_which_edits_it_may_make(unchanged, monkeypatch):
    def allow(value):
        monkeypatch.setattr(settings, "var", lambda name: value if name == "COORDINATOR_EDITS" else None)
    allow("notes")
    with pytest.raises(ValueError, match="COORDINATOR_EDITS doesn't allow changing documentation"):
        edit("README.md", "Adds.", "Better")
    edit("design/ROADMAP.md", "Parser", "Lexer")
    allow("")
    with pytest.raises(ValueError, match="You change nothing in the repository"):
        edit("design/ROADMAP.md", "Lexer", "Parser")


# ---------- one edit ----------

def test_an_edit_changes_at_most_twenty_lines(project):
    page = "".join(f"line {n}\n" for n in range(40))
    (project / "docs/long.md").write_text(page)
    git(project, "add", "-A")
    git(project, "commit", "-qm", "Add a long page")
    head = git(project, "rev-parse", "HEAD")
    twenty, more = ("".join(f"line {n}\n" for n in range(count)) for count in (20, 21))
    for new in (more.replace("line", "row"), "", more + more):
        with pytest.raises(ValueError, match="more than the 20"):
            edit("docs/long.md", more, new)
    with pytest.raises(ValueError, match="21 lines"):
        write("docs/other.md", more)
    assert git(project, "rev-parse", "HEAD") == head and git(project, "status", "--porcelain") == ""
    edit("docs/long.md", twenty, twenty.replace("line", "row"))
    assert git(project, "rev-parse", "HEAD^") == head


def test_the_subject_is_checked_before_anything_changes(unchanged):
    for subject, why in (("", "commit_subject"), ("One\n\nTwo", "one line"), ("x" * 130, "130 characters"),
                         ("- Fix it", "isn't a subject")):
        with pytest.raises(ValueError, match=why):
            edit("README.md", "Adds.", "Better", subject)


def test_a_key_isnt_committed(project):
    key = "-----BEGIN " + "RSA PRIVATE KEY-----"
    (project / "docs/keys.md").write_text(f"Such as {key}\n\nMore\n")     # also where the file has an example
    git(project, "add", "-A")
    git(project, "commit", "-qm", "Add an example")
    for path, old in (("README.md", "Adds."), ("docs/keys.md", "More")):
        with pytest.raises(ValueError, match="looks like it holds a secret"):
            edit(path, old, key)
    edit("docs/keys.md", "More", "Less")
    assert git(project, "status", "--porcelain") == ""


# ---------- the state of the checkout ----------

def test_the_persons_other_changes_stay_as_they_are(project):
    (project / "pkg/calc.py").write_text("staged = 1\n")
    git(project, "add", "pkg/calc.py")
    (project / "docs/guide.rst").write_text("unstaged\n")
    (project / "new.md").write_text("untracked\n")
    before = git(project, "status", "--porcelain")
    edit("README.md", "Adds.", "Better")
    write("docs/page.md", "Page\n")
    assert git(project, "status", "--porcelain") == before
    assert git(project, "diff", "--name-only", "HEAD~2", "HEAD").split() == ["README.md", "docs/page.md"]


def test_a_file_with_uncommitted_changes_is_refused(project):
    (project / "README.md").write_text("# Calc\n\nAdds. Mine\n")
    (project / "docs/guide.rst").write_text("Mine\n")
    git(project, "add", "docs/guide.rst")
    (project / "new.md").write_text("Mine\n")
    (project / "CHANGELOG").write_text("Mine\n")
    git(project, "update-index", "--assume-unchanged", "CHANGELOG")
    head, status = git(project, "rev-parse", "HEAD"), git(project, "status", "--porcelain")
    for path in ("README.md", "docs/guide.rst", "new.md", "CHANGELOG"):
        with pytest.raises(ValueError, match="Nothing was changed"):
            edit(path, "Mine", "Yours")
        assert "Mine" in (project / path).read_text()
    assert git(project, "rev-parse", "HEAD") == head and git(project, "status", "--porcelain") == status


def test_an_edit_waits_for_a_merge_or_rebase_to_be_finished(project):
    main = git(project, "branch", "--show-current")
    git(project, "branch", "side")
    for branch in ("side", main):
        git(project, "checkout", "-q", branch)
        (project / "docs/guide.rst").write_text(f"On {branch}\n")
        git(project, "commit", "-qam", f"Change the guide on {branch}")
    for command in ("merge", "rebase"):
        assert subprocess.run(["git", command, "side"], cwd=project, capture_output=True).returncode != 0
        with pytest.raises(ValueError, match="in the middle of a merge"):
            edit("README.md", "Adds.", "Better")
        git(project, command, "--abort")
    git(project, "checkout", "-q", "--detach")
    with pytest.raises(ValueError, match="isn't on a branch"):
        edit("README.md", "Adds.", "Better")
    assert "Adds." in (project / "README.md").read_text()


def test_a_failing_commit_hook_puts_the_file_back(project, monkeypatch):
    _hook(project, "pre-commit", "echo no commits today\nexit 1")
    head = git(project, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="(?s)put back as it was.*no commits today"):
        edit("README.md", "Adds.", "Better")
    with pytest.raises(ValueError, match="put back"):
        write("docs/new/page.md", "Page\n")
    assert git(project, "rev-parse", "HEAD") == head and git(project, "status", "--porcelain") == ""
    assert (project / "README.md").read_text() == "# Calc\n\nAdds.\n" and not (project / "docs/new").exists()

    # Someone writes in the new folder just before it's removed: it stays
    rmdir = Path.rmdir

    def filled(self):
        (self / "theirs.md").write_text("Theirs\n")
        rmdir(self)
    monkeypatch.setattr(Path, "rmdir", filled)
    with pytest.raises(ValueError, match="put back"):
        write("docs/new/page.md", "Page\n")
    assert [p.name for p in (project / "docs/new").iterdir()] == ["theirs.md"]


def _hook(repo, name, script):
    hook = repo / ".git/hooks" / name
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\n{script}\n")
    hook.chmod(0o755)


def test_what_the_person_writes_during_a_failing_commit_is_kept(project):
    _hook(project, "pre-commit", "echo 'Written by the person' > README.md\nexit 1")
    with pytest.raises(ValueError, match="changed since your edit") as refused:
        edit("README.md", "Adds.", "Better")
    kept = str(refused.value).partition("is kept in ")[2].partition(", tell")[0]
    assert Path(kept).read_text() == "Written by the person\n"
    assert git(project, "status", "--porcelain") == ""


def test_a_commit_that_hangs_is_ended_without_locking_the_repository(project, monkeypatch):
    from code_tools import minor_edits

    monkeypatch.setattr(minor_edits, "COMMIT_TIMEOUT", 1)
    head = git(project, "rev-parse", "HEAD")
    _hook(project, "pre-commit", "sleep 600")
    with pytest.raises(ValueError, match="longer than 1 seconds"):
        write("docs/page.md", "Page\n")
    assert not (project / ".git/index.lock").exists()
    assert git(project, "rev-parse", "HEAD") == head and git(project, "status", "--porcelain") == ""
    # A commit that was made before its hook hung is reported as made
    (project / ".git/hooks/pre-commit").unlink()
    _hook(project, "post-commit", "sleep 600")
    assert "Committed as" in edit("README.md", "Adds.", "Better")
    assert git(project, "rev-parse", "HEAD^") == head and git(project, "status", "--porcelain") == ""


def test_a_hook_that_adds_the_persons_files_has_the_commit_taken_back(project):
    _hook(project, "pre-commit", "git add -u")
    (project / "pkg/calc.py").write_text("mine = 1\n")
    head, status = git(project, "rev-parse", "HEAD"), git(project, "status", "--porcelain")
    with pytest.raises(ValueError, match="added other files to the commit .pkg/calc.py"):
        edit("README.md", "Adds.", "Better")
    assert git(project, "rev-parse", "HEAD") == head and git(project, "status", "--porcelain") == status
    assert (project / "pkg/calc.py").read_text() == "mine = 1\n" and "Adds." in (project / "README.md").read_text()


def test_a_workspace_inside_the_repository(project, monkeypatch):
    monkeypatch.setenv("CODE_WORKSPACE", str(project / "docs"))
    (project / "docs/page.md").write_text("Page\n")
    git(project, "add", "-A")
    git(project, "commit", "-qm", "Add a page")
    assert "Committed as" in edit("page.md", "Page", "Better")
    assert git(project, "show", "HEAD:docs/page.md") == "Better"
    with pytest.raises(ValueError, match="outside the workspace"):
        edit("../README.md", "Adds.", "Better")


# ---------- merges ----------

def test_a_queued_merge_refuses_the_edit(unchanged):
    merge = QueuedMerge(str(unchanged), "modulus/coding-1", "/w", lambda _stopped: ({}, ""), lambda _outcome: None)
    try:
        with pytest.raises(ValueError, match="queued or running .modulus/coding-1"):
            edit("README.md", "Adds.", "Better")
    finally:
        merge.withdraw()


def test_a_running_merge_refuses_the_edit(unchanged):
    fcntl = pytest.importorskip("fcntl")
    with _git_merge_lock(str(unchanged)), pytest.raises(ValueError, match="a merge is running"):
        edit("README.md", "Adds.", "Better")
    # One of another process
    with open(unchanged / ".git/modulus-merge.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(ValueError, match="a merge is running"):
            edit("README.md", "Adds.", "Better")


def test_a_merge_that_starts_during_the_edit_lands_after_it(project, monkeypatch):
    from code_tools import minor_edits

    main = git(project, "branch", "--show-current")
    git(project, "checkout", "-qb", "modulus/work")
    (project / "pkg/more.py").write_text("x = 1\n")
    git(project, "add", "-A")
    git(project, "commit", "-qm", "Add more")
    git(project, "checkout", "-q", main)
    waits, results = threading.Event(), []

    def stopped():      # asked only while the merge can't have its lock, and between its steps
        waits.set()
        return False

    merge = threading.Thread(target=lambda: results.append(
        merge_flow_branch(str(project), main, "modulus/work", stopped=stopped)), daemon=True)
    commit = minor_edits._commit

    def commit_during_a_merge(*args, **options):
        merge.start()
        assert waits.wait(30), "the merge never came to its lock"
        assert merge.is_alive() and not (project / "pkg/more.py").exists()
        return commit(*args, **options)

    monkeypatch.setattr(minor_edits, "_commit", commit_during_a_merge)
    edit("README.md", "Adds.", "Better")
    merge.join(60)
    assert results and results[0][0], results
    assert "Better" in git(project, "show", "HEAD:README.md") and git(project, "show", "HEAD:pkg/more.py") == "x = 1"
    assert git(project, "status", "--porcelain") == "" and git(project, "stash", "list") == ""


# ---------- through the coordinator ----------

def test_the_coordinator_bumps_the_version_and_undo_puts_it_back(working_flow, project):
    script, agents = working_flow
    since = time.time()
    flow = script(modulus=_escalated("Release 0.2.0"), coordinator=[
        tool_call("edit_file", path="pyproject.toml", old='version = "0.1.0"', new='version = "0.2.0"',
                  commit_subject="Bump version to 0.2.0"), "Bumped"])
    assert flow.run("release it", session_id="s").output == "Bumped"
    [result] = agents["coordinator"].llm.messages[1][-1].tool_results
    assert not result.is_error and "No tests were run" in result.content
    assert git(project, "log", "-1", "--format=%s") == "Bump version to 0.2.0"
    said = code("undo")(since, "s")
    assert "git history is untouched" in said and (project / "pyproject.toml").read_text() == PYPROJECT
    assert git(project, "status", "--porcelain") == "M pyproject.toml"
