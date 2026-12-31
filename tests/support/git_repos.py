# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Git repositories for tests: running git, and what a repository's branches have."""
import subprocess
from pathlib import Path

# For a repository without an author of its own
AUTHOR = ("-c", "user.name=t", "-c", "user.email=t@t")


def git(cwd, *args) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def init_repo(repo: Path) -> None:
    """A repository with one commit, of a README, on main."""
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("# repo\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "init")


def commit_texts(cwd, message, **files) -> str:
    """Write `files` (stem=text, as stem.txt; None deletes it) and commit only them: the commit's hash."""
    for stem, text in files.items():
        path = Path(cwd) / f"{stem}.txt"
        path.unlink() if text is None else path.write_text(text)
        git(cwd, "add", "-A", "--", path.name)
    git(cwd, *AUTHOR, "commit", "-qm", message)
    return git(cwd, "rev-parse", "HEAD")


def commit_all(cwd, message: str) -> None:
    git(cwd, "add", "-A")
    git(cwd, *AUTHOR, "commit", "-qm", message)


def commit_on_origin(repo: Path, path: str, content: str, message: str) -> None:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(content)
    commit_all(repo, message)


def flow_branches(repo: Path) -> list[str]:
    return [b for b in git(repo, "branch", "--format=%(refname:short)").splitlines() if b.startswith("modulus/")]


def content_on_origin(repo: Path, path: str) -> str | None:
    """The file's content at the origin branch's tip, or None when it isn't there."""
    out = subprocess.run(["git", "show", f"HEAD:{path}"], cwd=repo, capture_output=True, text=True, errors="replace")
    return out.stdout if out.returncode == 0 else None


def add_worktree(repo, tmp_path):
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "flow", str(wt))
    return wt
