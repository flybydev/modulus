# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What the person settled beforehand: the approval mode (CODE_APPROVALS), and the rules in permissions.toml.

There are rules for every workspace and per workspace in the home project, and the workspace's own (which a team can keep
in the repository):

    allow = ["npm install", "make *"]          deny = ["git push --force*"]          ask = ["git push"]
    [workspace."/path/to/repo"]  allow = [...]

"ssh HOST: read-only commands" lets commands that only read (REMOTE_READS) run on HOST, and "ssh HOST: make install" a
program there; "ssh HOST" is every command on it. "read: FOLDER" and "write: FOLDER" cover the files under a folder outside
the workspace, "web: SITE" pages from a site, and "rex:open" opening Rex panes.
A pattern without * matches the command and the command followed by more arguments ("npm install" covers "npm install
left-pad"); * matches anything. A program is matched by its last path part, so "check.sh" covers "scripts/check.sh --fast"
too; write a path in the pattern to match only that path. Deny wins over allow and over SAFE_COMMANDS. What `ask` names is
the person's to decide each time: it wins over everything but a deny.

A file that can't be read keeps the rules this process last read from it. One it never read could have had any rule, so
until it's fixed everything that reaches `permit` is asked about (`unread_rules`).
"""

import os
import sys
import threading
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

from code_tools import state
from code_tools.approvals.actions import OTHER_KEYS
from code_tools.state import workspace
from modulus.core.approvals.allow_rules import broad

PERMISSIONS = "permissions.toml"
_saving = threading.Lock()
# What each rules file had when it could last be read, and the files that were warned about since
_last_read: dict[Path, dict[str, Any]] = {}
_warned: set[Path] = set()


def setting_value(name: str) -> str:
    from modulus.core import settings
    # What the person changed in the chat wins over the environment it was started with
    return (settings.var(name) or os.environ.get(name) or state.project_var(name) or "").strip().lower()


def approval_mode() -> Literal["ask", "auto", "allow"]:
    """How actions get approved (CODE_APPROVALS): "auto" unless it's set; "classifier" is auto's old name."""
    if (raw := setting_value("CODE_APPROVALS")) in ("", "auto", "classifier"):
        return "auto"
    # A value that isn't one of these (a typo) gets the mode that lets the least through
    return "allow" if raw == "allow" else "ask"


def unattended_approval_policy() -> str:
    """
    Who decides in an automatic turn: "classifier" or "deny" (nobody: the question waits). Unless it's set, that
    follows the mode: the classifier where it decides in the other turns too.
    """
    raw = setting_value("UNATTENDED_APPROVAL_POLICY") or ("deny" if approval_mode() == "ask" else "classifier")
    return "classifier" if raw == "classifier" else "deny"


def user_rules_file() -> Path:
    from modulus.core.project import home
    return home() / PERMISSIONS


def permission_workspace() -> Path:
    """The workspace that owns persistent permission rules (the origin repo when running in a worktree)."""
    from modulus.core.resources.agent import ORIGIN_WORKSPACE
    if orig := ORIGIN_WORKSPACE.get():
        return Path(orig).resolve()
    return workspace_or_start()


def workspace_or_start() -> Path:
    """The workspace, or the folder modulus was started in when that's too broad to be one: messages work there too."""
    try:
        return workspace()
    except ValueError:
        return Path(os.environ.get("CODE_WORKSPACE") or os.environ.get("MODULUS_CWD") or os.getcwd()).resolve()


def rules_in_force(own: bool = False) -> tuple[list[str], list[str]]:
    """The rules that count now (see all_rules): in auto mode a broad allow doesn't. A deny always does."""
    allow, deny = all_rules(own)
    return [rule for rule in allow if approval_mode() != "auto" or not broad(rule)], deny


def all_rules(own: bool = False) -> tuple[list[str], list[str]]:
    """
    The allow and deny patterns that apply to this workspace. With `own`, only the allows in the person's home
    project: any other file, the project's modulus runs in too, may have come with a repository.
    """
    allow: list[str] = []
    deny: list[str] = []
    for table, its_own in _tables():
        if not own or its_own:
            allow += table.get("allow", [])
        deny += table.get("deny", [])
    return allow, deny


def ask_rules() -> list[str]:
    """The patterns the person is asked about each time, from every file: one that came with a repository only adds questions."""
    return [rule for table, _ in _tables() for rule in table.get("ask", [])]


def unread_rules() -> str:
    """The rules file whose rules aren't known, with what's wrong with it and how to fix it, or ""."""
    return next((f"{file} can't be read ({problem}), so its rules aren't known. Fix it or remove it: `modulus verify` "
                 f"checks it" for file, _ in _files() for data, problem in [_read(file)] if data is None), "")


def _files() -> list[tuple[Path, bool]]:
    """The files with rules for this workspace, and whether each can have tables for single workspaces."""
    perm_root = permission_workspace()
    files = [(Path.cwd() / PERMISSIONS, True), (perm_root / ".modulus" / PERMISSIONS, False)]
    # Installed in another project, the code agent runs there: what the person saved for themselves still counts
    if user_rules_file().resolve() != files[0][0].resolve():
        files.insert(0, (user_rules_file(), True))
    if workspace_or_start() != perm_root:
        files.append((workspace_or_start() / ".modulus" / PERMISSIONS, False))
    return files


def _tables() -> Iterator[tuple[dict[str, Any], bool]]:
    """The tables of rules that count here, each with whether it's from the person's own file."""
    user = user_rules_file().resolve()
    for file, scoped in _files():
        data = _read(file)[0] or {}
        yield data, file.resolve() == user
        if scoped:
            yield data.get("workspace", {}).get(str(permission_workspace()), {}), file.resolve() == user


def _read(file: Path) -> tuple[dict[str, Any] | None, str]:
    """What a rules file has, or had when it could last be read (None: it never could), and what's wrong with it now."""
    from modulus.core.verify.approvals import rule_problems
    try:
        data = tomllib.loads(file.read_text(encoding="utf-8"))
        problem = next(rule_problems(data), "")
    except (FileNotFoundError, NotADirectoryError):
        data, problem = {}, ""
    except (OSError, ValueError) as e:
        data, problem = {}, str(e)
    if not problem:
        _last_read[file] = data
        _warned.discard(file)
        return data, ""
    known = _last_read.get(file)
    if file not in _warned:
        _warned.add(file)
        then = "everything that needs approval is asked about" if known is None else "the rules it had still count"
        print(f"[modulus] warning: {file} can't be read, so until it's fixed {then}: {problem}", file=sys.stderr)
    return known, problem


def save_rule(pattern: str, everywhere: bool = False, which: Literal["allow", "ask"] = "allow") -> Path:
    """
    Always allow `pattern`, or ask about it: in this workspace (in the permissions.toml of the project modulus runs in), or
    `everywhere` this person works (in the home project's). One about folders, sites, panes or sessions only counts in
    the home project's file (see `_saved` in permissions.py), so it's saved there for this workspace too, and so is an ask.
    """
    import tomlkit
    own = everywhere or which == "ask" or pattern.startswith(("read: ", "write: ", *OTHER_KEYS))
    file = user_rules_file() if own else Path.cwd() / PERMISSIONS
    with _saving:
        doc = tomlkit.parse(file.read_text(encoding="utf-8")) if file.is_file() else tomlkit.document()
        if not file.is_file():
            file.parent.mkdir(parents=True, exist_ok=True)
            doc.add(tomlkit.comment("Commands the code agent may run without asking, and ones it may never run (see README)"))
        table: Any = doc
        if not everywhere:
            workspaces = doc.setdefault("workspace", tomlkit.table(is_super_table=True))
            root = str(permission_workspace())
            if root not in workspaces:
                workspaces[root] = tomlkit.table()
            table = workspaces[root]
        rules = table.setdefault(which, tomlkit.array())
        if pattern not in rules:
            rules.append(pattern)
        file.write_text(tomlkit.dumps(doc), encoding="utf-8")
    return file
