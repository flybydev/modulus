# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What changed since the request began, against the snapshot taken then: the files, their lines and kinds, the diff a
reviewer reads, and taking it back.
"""

import os
import re
import shutil
from pathlib import Path

from code_tools.git import rewind
from code_tools.state import _baseline, _is_git, _run, git_names, workspace

# How much of the diff the reviewer gets in its input, so it doesn't spend turns reading it
REVIEW_DIFF_CHARS = 40000


def _snapshot() -> str | None:
    """A commit of the working tree as it is, made without changing anything (git stash create), or HEAD."""
    if not _is_git():
        return None
    code, out = _run(["git", "stash", "create"], 30)
    if code == 0 and out.strip():
        return out.strip()
    code, out = _run(["git", "rev-parse", "HEAD"], 10)
    return out.strip() if code == 0 else None


def _untracked() -> list[str]:
    return git_names("ls-files", "-z", "--others", "--exclude-standard") or [] if _is_git() else []


def _numstat(*revisions: str) -> list[str]:
    """A line for each changed file: its added and removed lines and its name, unescaped, with tabs between."""
    return _run(["git", "-c", "core.quotePath=false", "diff", "--numstat", *revisions], 30)[1].splitlines()


# Files no test or reviewer needs to look at: a change to only these is done once it's made
DOC_SUFFIXES = {".md", ".markdown", ".mdx", ".rst", ".txt", ".adoc", ".org", ".png", ".jpg", ".jpeg", ".gif",
                ".svg", ".webp", ".ico", ".pdf"}
DOC_NAMES = {"LICENSE", "LICENCE", "NOTICE", "AUTHORS", "CONTRIBUTORS", "CHANGELOG", "CHANGES", "COPYING"}


def is_doc_file(name: str) -> bool:
    path = Path(name)
    return path.suffix.lower() in DOC_SUFFIXES or path.name.upper() in DOC_NAMES


def changed_files_since_baseline() -> list[str] | None:
    """The files changed or created since the baseline (None without a git snapshot to compare with, or when git fails)."""
    before = _baseline.get(workspace(), {})
    snapshot = before.get("snapshot")
    if not snapshot:
        return None
    changed = git_names("diff", "--name-only", "-z", snapshot)
    untracked = git_names("ls-files", "-z", "--others", "--exclude-standard")
    if changed is None or untracked is None:
        return None
    return sorted(set(changed) | (set(untracked) - set(before.get("untracked", []))))


def is_test_file(name: str) -> bool:
    path = Path(name)
    return ("tests" in path.parts or "test" in path.parts or path.name.startswith("test_")
            or path.stem.endswith(("_test", ".test", ".spec")))


def code_lines_since_baseline() -> int:
    """Lines changed since the baseline outside test files and documentation: what the review threshold counts."""
    before = _baseline.get(workspace(), {})
    snapshot = before.get("snapshot")
    if not snapshot:
        return 0
    lines = 0
    for row in _numstat(snapshot):
        added, removed, name = (row.split("\t") + ["0", "0", ""])[:3]
        if not is_test_file(name) and not is_doc_file(name):
            lines += (int(added) if added.isdigit() else 0) + (int(removed) if removed.isdigit() else 0)
    for name in sorted(set(_untracked()) - set(before.get("untracked", []))):
        if not is_test_file(name) and not is_doc_file(name):
            try:
                lines += len((workspace() / name).read_text(encoding="utf-8").splitlines())
            except (OSError, UnicodeDecodeError):
                pass
    return lines


def changes_since_baseline() -> tuple[str | None, list[str], int]:
    """How to see what changed since the baseline: the git diff command, new files, and how many lines changed."""
    before = _baseline.get(workspace(), {})
    snapshot = before.get("snapshot")
    if not snapshot:
        return None, [], 0
    new_files = sorted(set(_untracked()) - set(before.get("untracked", [])))
    lines = 0
    for row in _numstat(snapshot):
        added, removed = (row.split("\t") + ["0", "0"])[:2]
        lines += int(added) if added.isdigit() else 0
        lines += int(removed) if removed.isdigit() else 0
    for name in new_files:
        try:
            lines += len((workspace() / name).read_text(encoding="utf-8").splitlines())
        except (OSError, UnicodeDecodeError):
            pass
    return f"git diff {snapshot}", new_files, lines


def changes(since: float, session_id: str | None = None) -> str:
    """/diff in the terminal chat: what the last request changed, as a unified diff ("" when nothing)."""
    shown = rewind.changes(since, session_id)
    return shown or "No files changed since then."


def revert(patch: str) -> str:
    """/review in the terminal chat: take back the hunks you chose of what the last request changed."""
    return rewind.revert(patch)


def undo(since: float, session_id: str | None = None) -> str:
    """
    /undo in the terminal chat: put the files back as they were before the last request, if it was one
    that could change them, and delete files it created. Only the files those requests changed are
    touched (see rewind.py); `since` may reach back several requests.
    """
    seen = rewind.covered(since, session_id)
    said = rewind.restore(since, session_id)
    # Changes the tools can't see (a worktree merged back, say) are put back from the baseline's snapshot
    before = _baseline.get(workspace())
    extra: list[str] = []
    # Shell changes can't be told apart from another task's, so this is skipped while another task of the
    # workspace has recorded work since the baseline (its files are only ever put back by its own /undo)
    if (before and before.get("snapshot") and before.get("at", 0) >= since and _is_git()
            and not rewind.others_since(before["at"])):
        names = _run(["git", "diff", "--name-only", "-z", before["snapshot"]], 60)[1].split("\0")
        for name in sorted(n for n in names if n and n not in seen and not n.startswith(".modulus/")):
            if _run(["git", "checkout", before["snapshot"], "--", name], 60)[0] == 0:
                extra.append(name)
    if extra:
        said = (said + "\n" if said else "") + f"Put back {len(extra)} file(s) changed outside the tools: {', '.join(extra[:10])}"
    if not said:
        return "The last request didn't change files (it was a question), so there's nothing to put back."
    _baseline.pop(workspace(), None)
    return said


def _review_diff(diff_command: str, new_files: list[str]) -> str:
    """This request's changes for the reviewer: the diff since the baseline, then the new files, cut to size."""
    text = _run(diff_command.split(), 60)[1]
    for name in new_files:
        try:
            body = (workspace() / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        text += f"\n--- new file: {name}\n" + "\n".join(f"+{line}" for line in body.splitlines())
    if len(text) > REVIEW_DIFF_CHARS:
        text = text[:REVIEW_DIFF_CHARS] + f"\n[... diff cut at {REVIEW_DIFF_CHARS} characters: run `{diff_command}` for the rest]"
    outside = rewind.outside_diff()
    if outside:
        text += f"\n\nChanged outside the workspace too (applied already; git diff doesn't have it):\n{outside}"
    return text


def _code_change_size() -> tuple[int, int]:
    """Lines and files of code changed since the baseline, tests and documentation not counted."""
    snapshot = _baseline.get(workspace(), {}).get("snapshot")
    if not snapshot:
        return 0, 0
    lines = files = 0
    for row in _numstat(snapshot):
        parts = row.split("\t")
        if len(parts) < 3 or is_doc_file(parts[2]) or is_test_file(parts[2]):
            continue
        files += 1
        lines += sum(int(n) for n in parts[:2] if n.isdigit())
    for name in sorted(set(_untracked()) - set(_baseline.get(workspace(), {}).get("untracked", []))):
        if is_doc_file(name) or is_test_file(name) or CACHE_FILES.search(name):
            continue
        files += 1
        try:
            lines += len((workspace() / name).read_text(encoding="utf-8").splitlines())
        except (OSError, UnicodeDecodeError):
            pass
    return lines, files


def _files_tree() -> str:
    """
    The git tree of the workspace's files as they are, new ones included and caches not: what a commit of all of them
    would hold. Made with an index of its own. "" when it can't be told.
    """
    import subprocess
    import tempfile

    root = workspace()
    index = root / _run(["git", "rev-parse", "--git-path", "index"], 10)[1].strip()
    with tempfile.TemporaryDirectory(prefix="modulus-index-") as folder:
        own = Path(folder) / "index"
        if index.is_file():
            shutil.copy2(index, own)

        def git(*args: str, names: str = "") -> subprocess.CompletedProcess[str]:
            return subprocess.run(["git", *args], cwd=root, env={**os.environ, "GIT_INDEX_FILE": str(own)}, input=names,
                                  capture_output=True, text=True)
        new = [name for name in _untracked() if not CACHE_FILES.search(name)]
        if git("add", "-u").returncode != 0:
            return ""
        if new and git("--literal-pathspecs", "add", "--pathspec-from-file=-", "--pathspec-file-nul",
                       names="\0".join(new)).returncode != 0:
            return ""
        made = git("write-tree")
        return made.stdout.strip() if made.returncode == 0 else ""


# New files that are never the change itself: caches and environments tools fill on their own
CACHE_FILES = re.compile(r"(^|/)(__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache|node_modules|\.venv|venv|\.tox)/"
                         r"|\.py[co]$|(^|/)\.DS_Store$")
