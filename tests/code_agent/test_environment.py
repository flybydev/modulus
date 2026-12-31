# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What the code agent is told of the workspace: in its system prompt, and with each request."""
import os
import subprocess

import pytest
from code_tools.state import _tree_state

from modulus.cli.commands.init import HOME_TEMPLATE
from tests.support.tool_parts import code


def test_the_system_prompt_holds_what_rarely_changes_and_each_request_gets_the_workspace_now(repo):
    (repo / "AGENTS.md").write_text("Run the tests with pytest.\n")
    before = code("environment")()
    assert "Run the tests with pytest." in before
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a + b\n")
    code("todo_write")(["[>] Fix add"])
    # Changing files and the todo list leaves the system prompt as it was
    assert code("environment")() == before
    now = code("now")()
    assert "M pkg/calc.py" in now and "Fix add" in now and "Recent commits:" in now
    assert f"Workspace: {repo.resolve()}" in now and "Test command:" in now


def test_every_worktree_of_a_repository_has_the_same_system_prompt(repo, tmp_path):
    """Providers cache a system prompt whole: a path in it makes each new worktree pay for the repository's guide again."""
    import subprocess

    from modulus.core.resources.agent import WORKSPACE_OVERRIDE

    (repo / "AGENTS.md").write_text("Run the tests with pytest.\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "Add a guide"], cwd=repo, check=True)
    other = tmp_path / "elsewhere"
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(other)], cwd=repo, check=True)
    seen = {}
    for root in (repo, other):
        token = WORKSPACE_OVERRIDE.set(str(root))
        try:
            seen[root] = [code(name)() for name in ("environment", "environment_brief")]
            assert str(root) in code("place")()
        finally:
            WORKSPACE_OVERRIDE.reset(token)
    assert seen[repo] == seen[other]


def test_recent_commits_leave_out_the_ones_modulus_worktrees_make(repo):
    import subprocess

    from modulus.core.git.worktree import LEFTOVER_MESSAGE, SNAPSHOT_MESSAGE

    for message in ("Fix add", SNAPSHOT_MESSAGE, f"{LEFTOVER_MESSAGE} abc123"):
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", message], cwd=repo, check=True)
    now = code("now")()
    assert "Fix add" in now and SNAPSHOT_MESSAGE not in now and LEFTOVER_MESSAGE not in now


def test_notes_git_ignores_are_named_and_readable_from_a_worktree(repo, tmp_path):
    from modulus.core.resources.agent import ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE

    (repo / ".gitignore").write_text("design/\n.venv/\noutput.txt\n")
    (repo / "design").mkdir()
    (repo / "design/ROADMAP.md").write_text("Next: ship the github pack\n")
    (repo / ".venv/lib").mkdir(parents=True)
    (repo / ".venv/lib/README.md").write_text("a dependency's notes\n")
    (repo / "output.txt").write_text("not a note\n")
    assert "design/ROADMAP.md" in code("environment_brief")() and ".venv/lib/README.md" not in code("environment_brief")()
    assert "design/ROADMAP.md" in code("environment")()

    # In a worktree the ignored notes aren't there: they're named, and read, in the person's checkout
    worktree = tmp_path / "wt"
    worktree.mkdir()
    origin, inside = ORIGIN_WORKSPACE.set(str(repo)), WORKSPACE_OVERRIDE.set(str(worktree))
    try:
        roadmap = str((repo / "design/ROADMAP.md").resolve())
        assert roadmap in code("environment_brief")()
        assert "ship the github pack" in code("read_file")(roadmap)
        # So is anything else git ignores there, but not the files the worktree has a copy of
        assert "not a note" in code("read_file")(str((repo / "output.txt").resolve()))
        assert "a dependency's notes" in code("read_file")(str((repo / ".venv/lib/README.md").resolve()))
        with pytest.raises(ValueError, match="you work in a worktree"):
            code("read_file")(str((repo / "pkg/calc.py").resolve()))
    finally:
        WORKSPACE_OVERRIDE.reset(inside)
        ORIGIN_WORKSPACE.reset(origin)


def test_question_agents_get_a_pointer_to_the_guide_not_the_guide(repo):
    (repo / "AGENTS.md").write_text("# Guide\n" + "Long conventions. " * 500)
    brief = code("environment_brief")()
    assert "The repository's guide is AGENTS.md" in brief and "Long conventions" not in brief
    assert "Long conventions" in code("environment")()


def test_code_prompts_skip_tests_for_documentation_only_edits():
    prompts_dir = HOME_TEMPLATE / "prompts"
    code_prompt = (prompts_dir / "code.prompt").read_text()
    code_quick_prompt = (prompts_dir / "code_quick.prompt").read_text()

    assert "Skip tests for changes that are only documentation" in code_prompt
    assert "Skip tests for documentation-only" in code_quick_prompt


def test_the_state_of_the_files_shows_each_kind_of_change_and_never_a_failed_look_as_none(repo, monkeypatch):
    from modulus.core.resources.agent import WORKSPACE_OVERRIDE

    def git(*args, cwd=repo):
        subprocess.run(["git", "-c", "protocol.file.allow=always", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       cwd=cwd, check=True, capture_output=True)

    (repo / "dirty.py").write_text("x = 0\n")
    (repo / "link").symlink_to("dirty.py")
    git("submodule", "add", "-q", str(repo), "sub")
    git("add", "-A")
    git("commit", "-qm", "more")
    (repo / "dirty.py").write_text("x = 1\n")
    (repo / "new.py").write_text("y = 1\n")
    changes = {
        "a second edit of the same length": lambda: (repo / "dirty.py").write_text("x = 2\n"),
        "an edit of a new file": lambda: (repo / "new.py").write_text("y = 2\n"),
        "a new file with an odd name": lambda: (repo / "a\nb \"é\".py").write_text("z\n"),
        "a mode": lambda: (repo / "pkg/calc.py").chmod(0o755),
        "a link": lambda: ((repo / "link").unlink(), (repo / "link").symlink_to("new.py")),
        "staged": lambda: git("add", "dirty.py"),
        "a rename": lambda: git("mv", "pkg/calc.py", "pkg/sums.py"),
        "deleted": lambda: (repo / "new.py").unlink(),
        "a commit": lambda: git("commit", "-qm", "even more"),
        "a submodule's commit": lambda: git("commit", "-qm", "b", "--allow-empty", cwd=repo / "sub"),
        "a submodule's next commit": lambda: git("commit", "-qm", "c", "--allow-empty", cwd=repo / "sub"),
    }
    for what, change in changes.items():
        before = _tree_state()
        change()
        assert _tree_state() != before, what
    before = _tree_state()
    git("switch", "-qc", "another-name-for-the-same-commit")
    os.utime(repo / "dirty.py")
    assert _tree_state() == before
    # In a folder of the repository too, where git still names files from its top
    token = WORKSPACE_OVERRIDE.set(str(repo / "pkg"))
    try:
        (repo / "pkg/sums.py").write_text("a = 1\n")
        before = _tree_state()
        assert before == _tree_state() and not before.startswith("unknown")
        (repo / "pkg/sums.py").write_text("a = 2\n")
        assert _tree_state() != before
    finally:
        WORKSPACE_OVERRIDE.reset(token)
    # When git can't tell, two looks in a row don't say that nothing changed; outside a repository there's no state
    index = (repo / ".git/index").read_bytes()
    (repo / ".git/index").write_bytes(b"broken")
    assert _tree_state() and _tree_state() != _tree_state()
    (repo / ".git/index").write_bytes(index)
    monkeypatch.setenv("CODE_WORKSPACE", str(repo.parent))
    assert _tree_state() == ""
