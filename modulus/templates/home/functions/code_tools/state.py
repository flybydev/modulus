# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What the code agent's tools and steps share about the request being worked on: what this session remembers, the workspace
and its paths, the state of its files, and the settings that say how to work.
"""

import hashlib
import os
import re
import subprocess
import tomllib
import uuid
from pathlib import Path

from code_tools.approvals.secret_names import SENSITIVE
from modulus.core.approvals.session_grants import granted
from modulus.core.git.run import git, git_bytes

# What the person said not to ask about again in this chat session (see `keys` in approvals/actions.py)
approved_keys = granted
# Commands running in the background: id -> {"process", "output", "read", "command", "started"}
background_processes: dict[str, dict] = {}
# Files read in this session, with the modification time they had: editing needs a fresh read
files_read: dict[Path, int] = {}
# Workspaces where files may change because git can undo it, and (False) ones where the person said no
edits_allowed: dict[Path, bool] = {}
# A @plan request's plan: "pending" until the person approves it (files can't change before), then "approved"
plans: dict[Path, str] = {}
# Test results before the current change: workspace -> {"state", "failing", "summary", ...}
baselines: dict[Path, dict] = {}
# The last test results, by the state of the files they ran on: a baseline that's already known
suite_results: dict[tuple[Path, str | None], dict] = {}
static_results: dict[tuple[Path, str, tuple[str, ...] | None], dict] = {}
targeted_results: dict[tuple[Path, str, str], dict] = {}
passed_related: dict[tuple[Path, str], tuple[list[str], int | None, dict[str, int] | None]] = {}


def workspace() -> Path:
    from modulus.core.resources.agent import WORKSPACE_OVERRIDE
    root = Path(WORKSPACE_OVERRIDE.get() or os.environ.get("CODE_WORKSPACE")
                or os.environ.get("MODULUS_CWD") or os.getcwd()).resolve()
    if root == Path.home().resolve() or root == Path(root.anchor):
        raise ValueError(f"the workspace is {root}, which is too broad to work in: start `modulus run code` "
                         f"from inside a project folder, or set CODE_WORKSPACE")
    return root


def with_origin(folder: Path) -> list[Path]:
    """`folder`, and the person's checkout when the agent works in a worktree of it: only that one has a virtualenv."""
    from modulus.core.resources.agent import ORIGIN_WORKSPACE
    origin = ORIGIN_WORKSPACE.get()
    return [folder, Path(origin)] if origin and Path(origin) != folder else [folder]


def resolve_in_workspace(path: str) -> Path:
    """A path inside the workspace (relative to it, or absolute). Raises for one outside it."""
    root = workspace()
    full = (root / os.path.expanduser(path)).resolve()
    if full != root and root not in full.parents:
        raise ValueError(f"{path} is outside the workspace ({root}); paths are relative to it")
    return full


def relative_path(path: Path) -> str:
    return path.relative_to(workspace()).as_posix() or "."


def shown_path(path: Path) -> str:
    """A path as tools show it: relative inside the workspace, absolute outside it (saved output)."""
    root = workspace()
    return relative_path(path) if path == root or root in path.parents else path.as_posix()


def output_root() -> Path:
    """Where the whole output of commands is kept for every modulus process of this user (a temporary folder)."""
    import tempfile
    uid = getattr(os, "getuid", lambda: 0)()
    return Path(tempfile.gettempdir()).resolve() / f"modulus-output-{uid}"


def output_file(name: str) -> Path:
    """A new file for a command's whole output, in this process's folder: long output is cut in the middle for the
    model, and an agent that needs the cut part reads or searches this file instead of running the command again."""
    folder = output_root() / str(os.getpid())
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    return folder / name


def session_folder(create: bool = False) -> Path | None:
    """
    A folder of this chat session's own, outside every worktree, kept across its requests (a worktree is made again
    for each one): for briefs, logs and notes the agent keeps for itself. None outside a terminal chat session.
    """
    from modulus.core.sessions.bus import current_conversation

    session = current_conversation()
    if not session or not re.fullmatch(r"[\w.-]+", session):
        return None
    home = Path(os.environ.get("MODULUS_HOME") or Path.home() / ".modulus").expanduser()
    folder = (home / ".modulus" / "session-files" / session).resolve()
    if create:
        folder.mkdir(parents=True, exist_ok=True)
    return folder


def in_session_folder(full: Path) -> bool:
    folder = session_folder()
    return folder is not None and (full == folder or folder in full.parents)


def readable_outside(full: Path) -> bool:
    """
    Whether a path outside the workspace is read like one inside it: saved output, or, for a worktree, what git ignores
    in the checkout it was made from. That's the same workspace, of which the worktree has only the other files.
    """
    return output_root() in full.parents or _ignored_in_origin(full)


def _ignored_in_origin(full: Path) -> bool:
    from modulus.core.resources.agent import ORIGIN_WORKSPACE
    if not ORIGIN_WORKSPACE.get():
        return False
    origin = Path(ORIGIN_WORKSPACE.get() or "").resolve()
    # One that may hold secrets goes through permit(), which asks the person
    return origin in full.parents and not SENSITIVE.search(full.as_posix()) and git_ignores(full, origin)


def checkout_of(folder: Path) -> tuple[Path, Path] | None:
    """The top folder of the checkout a folder is in, and the git folder it shares with the repository's worktrees."""
    for top in (folder, *folder.parents):
        git = top / ".git"
        try:
            if git.is_file():
                own = top / git.read_text(encoding="utf-8").partition("gitdir:")[2].strip()
                common = own / "commondir"
                return top, (own / common.read_text(encoding="utf-8").strip() if common.is_file() else own).resolve()
            if git.is_dir():
                return top, git.resolve()
        except (OSError, ValueError):
            return None
    return None


def git_ignores(full: Path, root: Path) -> bool:
    """Whether git ignores a path in the checkout at `root`, or, for a folder, all that's in it."""
    rel = full.relative_to(root)
    if ".git" in (part.lower() for part in rel.parts):
        return False

    try:
        ignored = git(root, "check-ignore", "-q", "--", rel.as_posix(), timeout=10).returncode
        if ignored == 0:
            return True
        # Above 1 git can't say (a path in a submodule)
        if ignored != 1 or not full.is_dir() or not any(full.iterdir()):
            return False
        # `design/*` ignores what's in the folder, and git doesn't say that of the folder itself. In any case: where
        # SRC is the folder src, git would list nothing in SRC
        others = git(root, "ls-files", "--cached", "--others", "--exclude-standard", "--",
                     f":(icase,literal){rel.as_posix()}", timeout=10)
        return others.returncode == 0 and not others.stdout
    except (OSError, subprocess.SubprocessError):
        return False


def run_program(args: list[str], timeout: float = 30, env: dict[str, str] | None = None) -> tuple[int, str]:
    """Any program in the workspace, as text to show: (exit code, both its outputs). Never raises when it can't run."""
    try:
        done = subprocess.run(args, cwd=workspace(), capture_output=True, text=True, errors="replace", timeout=timeout,
                              env={**os.environ, "GIT_PAGER": "cat", "PAGER": "cat", **(env or {})})
        return done.returncode, done.stdout + done.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def git_names(*args: str) -> list[str] | None:
    """
    The files a git command lists, which must have -z: without it git puts names with accents or other special
    characters in quotes, escaped, and no such file exists. None when git fails, which isn't the same as no files.
    """
    try:
        done = git(workspace(), *args, timeout=60, errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    return [name for name in done.stdout.split("\0") if name] if done.returncode == 0 else None


def is_git() -> bool:
    return run_program(["git", "rev-parse", "--is-inside-work-tree"], 10)[1].strip() == "true"


def tree_state() -> str:
    """
    A fingerprint of the workspace's files: changes when any tracked or new file changes. "" where git can't be used
    (see is_git), and one like no other when only this fails: that never shows that nothing changed.
    """
    root = workspace()
    # Which files differ from the commit, and what's staged of them; their contents are read here
    try:
        done = git_bytes(root, "status", "--porcelain=v2", "--branch", "--no-ahead-behind", "-z",
                         "--untracked-files=all", "--no-renames", "--ignore-submodules=none", timeout=60)
    except (OSError, subprocess.SubprocessError):
        done = None
    if done is None or done.returncode != 0:
        # Where git can't be used at all, there's no repository as far as the flow goes: it runs the tests before and after
        return f"unknown-{uuid.uuid4().hex}" if is_git() else ""
    top = root
    if not os.path.lexists(root / ".git"):
        # The names are from the repository's top, also when the workspace is a folder in it
        top = Path(run_program(["git", "rev-parse", "--show-toplevel"], 10)[1].strip())
    digest = hashlib.sha256()
    submodules = False
    for entry in done.stdout.split(b"\0"):
        if entry.startswith(b"# ") and not entry.startswith(b"# branch.oid "):
            continue        # the branch's name, and what it follows
        digest.update(b"%d:%s" % (len(entry), entry))
        # How many fields come before the name, and which is the file's mode now, by the kind of entry: changed, in
        # conflict, new
        fields, mode = {b"1 ": (8, 5), b"u ": (10, 6), b"? ": (1, 0)}.get(entry[:2], (0, 0))
        if not fields:
            continue
        parts = entry.split(b" ", fields)
        if fields > 1 and parts[2].startswith(b"S"):
            submodules = True
            continue
        if parts[mode] == b"000000" or parts[-1].endswith(b"/"):
            continue        # deleted, or a repository of its own that isn't a submodule
        file = top / os.fsdecode(parts[-1])
        try:
            content = os.fsencode(os.readlink(file)) if file.is_symlink() else file.read_bytes()
        except OSError:
            return f"unknown-{uuid.uuid4().hex}"
        digest.update(b"%d:" % len(content))
        digest.update(content)
    if submodules:
        # The status doesn't say which commit one is at
        code, out = run_program(["git", "diff", "HEAD", "--binary"], 60)
        if code != 0:
            return f"unknown-{uuid.uuid4().hex}"
        digest.update(out.encode())
    return digest.hexdigest()


def project_var_raw(name: str):
    """
    The raw value for a [vars] name, or None if unset: changed in this chat, then the [profile.<name>] in use, then
    [vars] in modulus.toml (falling back to pack.toml when installed as a pack).
    """
    import tomlkit
    import tomlkit.exceptions

    from modulus.core import settings

    # Changed for this session from the chat (/set, /effort, /review ...): wins over the file, from the next call
    changed = settings.var(name)
    if changed is not None:
        return changed
    here = Path(__file__).resolve()
    candidates = [Path("modulus.toml")]
    # When installed at <project>/packs/<name>/functions/code_tools/state.py, also check the host project's modulus.toml
    if len(here.parents) > 4 and here.parents[3].name == "packs":
        candidates.append(here.parents[4] / "modulus.toml")
    candidates.append(here.parents[2] / "pack.toml")
    for candidate in candidates:
        try:
            with open(candidate, encoding="utf-8") as f:
                text = f.read()
            try:
                # Read at every lookup, so a change counts at once: tomlkit takes some 25 times as long
                data = tomllib.loads(text)
            except tomllib.TOMLDecodeError:
                # tomlkit has the errors people are told (a repeated key)
                data = tomlkit.parse(text).unwrap()
            for table in (data.get("profile", {}).get(settings.profile(), {}), data.get("vars", {})):
                if name in table:
                    return table[name]
        except (OSError, ValueError, tomlkit.exceptions.ParseError):
            continue
    return None


def project_var(name: str, keep_empty: bool = False) -> str | None:
    """
    A value from the code agent's project [vars] (modulus.toml in the folder modulus runs in): None when it isn't
    set, and when it's empty too unless `keep_empty` (for settings where "" means "off").
    """
    value = project_var_raw(name)
    if value is None or (value == "" and not keep_empty):
        return None
    return str(value)


def loads_dict(text: str | None) -> dict:
    from modulus.core.nodes.text import loads_loose

    try:
        value = loads_loose(text or "")
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}
