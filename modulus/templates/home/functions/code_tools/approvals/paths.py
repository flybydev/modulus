# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What reading or changing a file is, for `permit`: whether it's in the workspace, a folder the person added, a file that may
hold secrets, or one that decides what runs without a question. `reach` in permissions.py is what the file tools call.
"""

import difflib
import os
from dataclasses import replace
from pathlib import Path
from typing import Literal

from code_tools.approvals.actions import Action
from code_tools.approvals.saved_rules import PERMISSIONS, permission_workspace, user_rules_file, workspace_or_start
from code_tools.approvals.secret_names import SENSITIVE
from code_tools.state import checkout_of, git_ignores, workspace


def in_workspace(path: Path) -> bool:
    root = workspace()
    path = path.resolve()
    return path == root or root in path.parents


def too_broad(folder: Path) -> bool:
    """The home folder and those above it: allowing one would cover nearly everything."""
    home = Path.home().resolve()
    return folder == home or folder in home.parents or folder == Path(folder.anchor)


def added_folders() -> list[Path]:
    """
    Folders outside the workspace the person added for this session (/add-dir, which sets CODE_ADDED_DIRS), or for
    one run with that environment variable. Not from modulus.toml: a cloned project's could open folders by itself.
    """
    from modulus.core import settings
    listed = f"{settings.var('CODE_ADDED_DIRS') or ''}{os.pathsep}{os.environ.get('CODE_ADDED_DIRS') or ''}"
    # Relative to where the person started modulus: the process itself runs in the project's folder
    base = Path(os.environ.get("MODULUS_CWD") or os.getcwd())
    folders = [(base / os.path.expanduser(name)).resolve() for name in listed.split(os.pathsep) if name.strip()]
    return [f for f in folders if not too_broad(f)]


def path_action(kind: Literal["read", "write"], path: Path, change: str = "") -> Action:
    """The action of reading or changing `path`. "Don't ask again" covers the folder it's in."""
    path = Path(os.path.expanduser(path)).resolve()
    folder = path if path.is_dir() else path.parent
    # In a folder that's too broad only the file is remembered, and the folder itself never is
    covered = folder if not too_broad(folder) else path if path != folder else None
    where = "" if in_workspace(path) else " (outside the workspace)"
    shown = f"\n\n{first_lines(change)}" if change else ""
    if SENSITIVE.search(path.as_posix()):
        # With its path, so a deny rule for the folder holds
        return replace(secrets_action(str(path)), path=path) if kind == "read" else Action(
            kind, f"Change {path}{where}?{shown}\n\nWarning: it may hold secrets (keys, passwords).", path=path,
            secrets=str(path), doing=f"change {path}",
            needs=f"changing {path}{where} needs a person's approval, and no one can approve it here")
    verb, ing = ("Read from", "reading") if kind == "read" else ("Write to", "changing")
    return Action(kind, f"{verb} {with_tilde(folder)}/{where}?\n\n  {path}{shown}"
                  + (f"\n\nNeeds your approval: `{kind}: {covered}`" if covered else ""), summary=f"{kind} {path}",
                  path=path, change=change, keys=(f"{kind}: {covered}",) if covered else (),
                  doing=f"{'read' if kind == 'read' else 'change'} {path}",
                  needs=f"{ing} {path}{where} needs a person's approval, and no one can approve it here",
                  otherwise=f"`/add-dir {folder}` in the chat allows its folder for a session" if covered == folder else "")


def secrets_action(what: str) -> Action:
    """The action of reading `what`, which may hold secrets, for the model."""
    return Action("read", f"The code agent wants to read {what}, which may hold secrets (keys, passwords). Its "
                          f"contents would be sent to the model's provider. Allow it?",
                  summary=f"read {what}", secrets=what)


def as_named(path: str) -> str:
    """A path as a rule about a file of the workspace has it: from its folder, without `./`. Elsewhere, the whole path."""
    for folder in (workspace_or_start(), permission_workspace()):
        full = Path(os.path.normpath(folder / os.path.expanduser(path)))
        if folder in full.parents:
            return str(full.relative_to(folder))
    return os.path.normpath(os.path.expanduser(path))


def with_tilde(folder: Path) -> str:
    home = Path.home().resolve()
    return f"~/{folder.relative_to(home).as_posix()}" if home in folder.parents else folder.as_posix().rstrip("/")


def first_lines(text: str, most: int = 30) -> str:
    lines = text.splitlines()
    more = [f"  [... {len(lines) - most} more lines]"] if len(lines) > most else []
    return "\n".join([*(f"  {line[:300]}" for line in lines[:most]), *more])


def keep_to_worktree(path: str, full: Path) -> None:
    """
    Raise for a path in the person's checkout while the agent works in a worktree of it: it has its own copy, and a
    change there would skip the branch, its checks and its merge. Files git ignores have no copy, so they may be asked for.
    """
    from modulus.core.resources.agent import ORIGIN_WORKSPACE
    origin = Path(ORIGIN_WORKSPACE.get() or workspace()).resolve()
    if origin == workspace() or (full != origin and origin not in full.parents):
        return
    rel = full.relative_to(origin).as_posix()
    if not git_ignores(full, origin):
        raise ValueError(f"{path} is outside the workspace: it's in the person's checkout, and you work in a worktree "
                         f"of it. Use {rel} (relative to the workspace), and the merge brings your change there")


# ---------------------------------------------------------------------------
# Files that decide what runs without a question
# ---------------------------------------------------------------------------

SETTINGS = "the settings of the project in use"
LEAVE_SETTINGS = "Leave the file as it is, and say in your answer which change it needs and why"


def decides_what_runs(full: Path) -> str:
    """
    What a file is when it decides which code or commands run without a question, else "": git's own folder, whose
    settings and hooks name programs, a file of permission rules, or the settings of the project in use. In any letter
    case, as macOS and Windows find them. The commit message that the commit skill writes there is only text.
    """
    if any(part.casefold() == ".git" for part in full.parts) and full.parts[-2:] != (".git", "MODULUS_COMMIT_MSG"):
        return "in git's own folder"
    rules = (Path.cwd(), user_rules_file().parent, permission_workspace() / ".modulus", workspace_or_start() / ".modulus")
    if str(full).casefold() in {str((folder / PERMISSIONS).resolve()).casefold() for folder in rules}:
        return "a file of permission rules"
    return settings_file_name(full) if project_settings(full) else ""


def settings_files() -> list[Path]:
    """
    The settings and hooks of the project this session was loaded from, which decide what is asked about and which commands run
    by themselves, their copy in the worktree the agent works in (merged into the project), and the person's connections and rules.
    """
    folders = [project := Path.cwd().resolve()]    # modulus runs in the folder of the project it loaded
    its, here = checkout_of(project), checkout_of(workspace_or_start())
    if its and here and its[1] == here[1]:
        folders.append(here[0] / project.relative_to(its[0]))
    names = ("modulus.toml", "hooks.toml", *([PERMISSIONS] if project == user_rules_file().parent.resolve() else []))
    return [folder / name for folder in dict.fromkeys(folders) for name in names] + [
        user_rules_file().with_name("connections.toml"), user_rules_file()]


def project_settings(full: Path) -> bool:
    """Whether a file is one of settings_files(), through a link and in any letter case too."""
    named = {str(path).casefold() for file in settings_files() for path in (file, file.resolve())}
    return not named.isdisjoint({str(full).casefold(), str(full.resolve()).casefold()})


def settings_file_name(file: Path) -> str:
    """What one of settings_files() is, for a question: the home project's rules and connections hold in every project."""
    names = {str(own.resolve()).casefold(): name for own, name in (
        (user_rules_file(), "your permission rules for every project"),
        (user_rules_file().with_name("connections.toml"), "your connections for every project"))}
    return names.get(str(file.resolve()).casefold(), SETTINGS)


def settings_action(file: Path, before: str | None, after: str | None) -> Action:
    """
    The action of changing one of settings_files() from one text to another (None: there's no file). The question shows
    all of the change, and only the person's yes to it counts, for this once.
    """
    lines = list(difflib.unified_diff((before or "").splitlines(), (after or "").splitlines(), "before", "after", n=2,
                                      lineterm=""))[2:]
    change = "\n".join(lines) or "(no line changes, only how the lines or the file end)"
    verb = "Delete" if after is None else "Create" if before is None else "Change"
    shown = "\n".join(f"  {line}" for line in change.splitlines())
    named = f"{file}, {settings_file_name(file)}"
    return Action(
        "write", f"{verb} {with_tilde(file)}, {settings_file_name(file)}?\n\n{shown}\n\nIt decides what runs without a question, so each "
                 f"change to it is asked about.",
        summary=f"{verb.lower()} {named}", path=file, change=change, person_decides=True, person_only=True,
        doing=f"{verb.lower()} {file}",
        needs=f"changing {named}, needs a person's approval, and no one can approve it here", otherwise=LEAVE_SETTINGS)
