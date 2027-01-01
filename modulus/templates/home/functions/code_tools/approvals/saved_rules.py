# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What the person settled beforehand: the approval mode (CODE_APPROVALS), and the rules in permissions.toml.

There are rules for every workspace and per workspace in the home project, and the workspace's own (which a team can keep
in the repository):

    allow = ["npm install", "make *"]          deny = ["git push --force*"]
    [workspace."/path/to/repo"]  allow = [...]

"ssh HOST: read-only commands" lets commands that only read (REMOTE_READS) run on HOST, and "ssh HOST: make install" a
program there; "ssh HOST" is every command on it. "read: FOLDER" and "write: FOLDER" cover the files under a folder outside
the workspace, "web: SITE" pages from a site, and "rex:open" opening Rex panes.
A pattern without * matches the command and the command followed by more arguments ("npm install" covers "npm install
left-pad"); * matches anything. A program is matched by its last path part, so "check.sh" covers "scripts/check.sh --fast"
too; write a path in the pattern to match only that path. Deny wins over allow and over SAFE_COMMANDS.
"""

import os
import sys
import threading
from pathlib import Path
from typing import Any, Literal

from code_tools import state
from code_tools.approvals.actions import OTHER_KEYS
from code_tools.state import workspace
from modulus.core.approvals.allow_rules import broad

PERMISSIONS = "permissions.toml"
_saving = threading.Lock()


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
    orig = ORIGIN_WORKSPACE.get()
    if orig:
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
    import tomlkit
    allow: list[str] = []
    deny: list[str] = []
    perm_root = permission_workspace()
    root = str(perm_root)
    files = [(Path.cwd() / PERMISSIONS, True), (perm_root / ".modulus" / PERMISSIONS, False)]
    # Installed in another project, the code agent runs there: what the person saved for themselves still counts
    user = user_rules_file().resolve()
    if user != files[0][0].resolve():
        files.insert(0, (user_rules_file(), True))
    if workspace_or_start() != perm_root:
        files.append((workspace_or_start() / ".modulus" / PERMISSIONS, False))
    for file, scoped in files:
        try:
            data = tomlkit.parse(file.read_text(encoding="utf-8")).unwrap() if file.is_file() else {}
        except Exception as e:
            print(f"[modulus] warning: {file} can't be read, so its rules don't apply: {e}", file=sys.stderr)
            continue
        tables = [data] + ([data.get("workspace", {}).get(root, {})] if scoped else [])
        for table in tables:
            if not own or file.resolve() == user:
                allow += [str(p) for p in table.get("allow", []) or []]
            deny += [str(p) for p in table.get("deny", []) or []]
    return allow, deny


def save_rule(pattern: str, everywhere: bool = False) -> Path:
    """
    Always allow `pattern`: in this workspace (in the permissions.toml of the project modulus runs in), or
    `everywhere` this person works (in the home project's). One about folders, sites, panes or sessions only counts in
    the home project's file (see `_saved` in permissions.py), so it's saved there for this workspace too.
    """
    import tomlkit
    own = everywhere or pattern.startswith(("read: ", "write: ", *OTHER_KEYS))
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
        rules = table.setdefault("allow", tomlkit.array())
        if pattern not in rules:
            rules.append(pattern)
        file.write_text(tomlkit.dumps(doc), encoding="utf-8")
    return file
