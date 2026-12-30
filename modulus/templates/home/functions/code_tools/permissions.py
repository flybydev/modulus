# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
One permission model for everything the code agent does that a person may want a say in: `permit(action)`.

Whatever the action (a command, a path, a terminal pane, the network), the first step that decides wins:

1. a deny rule the person saved refuses it;
2. hard limits (secrets, dangerous commands) ask the person, with only yes or no; what only a person decides
   (`person_decides`, such as a git command that reaches beyond a flow's worktree) skips 4 and 5, and a mode in 3;
3. an allow rule the person saved (in auto mode not a broad one, see broad_rules.py; never for a delete outside the
   workspace that it doesn't name, see delete_targets.py), a folder they added (/add-dir), what their request's @scope
   names (reading a folder, messaging a Claude Code session), or CODE_APPROVALS = "allow" for ordinary actions in the
   workspace (`in_workspace`; for a command, as far as its words tell);
4. the sandbox contains it;
5. CODE_APPROVALS = "auto", or "allow" for what 3 doesn't cover and isn't destructive: a cheap model answers allow,
   ask, or avoid (the agent looks for another way, and trying the same again asks the person: avoiding.py). It can't
   refuse for good. In an automatic turn too, unless UNATTENDED_APPROVAL_POLICY = "deny". It isn't called for a delete
   whose targets can't all be read (unclear_deletes.py): that goes on to 6;
6. the person is asked, and can have the answer remembered for the session or for good;
7. with the person away (an automatic turn of a chat), the question waits for them and the agent goes on with other
   work; with no one to ask at all, it's declined, with why and what would allow it (`_no_one_to_ask`).

Where the person is asked (2 and 6), a session this one reports to can answer for them (`answer_session`), also in an
automatic turn of its own: the action isn't its own, and this ladder has already decided that it's one to ask about. What
step 1 refuses never becomes a question, and a hard limit (2) is marked so that answer_session refuses a yes to it.
"""

import difflib
import json
import os
import re
import sys
import threading
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from code_tools import auto_settings, state
from code_tools.decision_log import _log, _one_line, decisions_file
from code_tools.decision_log import _scrubbed as _scrubbed
from code_tools.state import (
    SENSITIVE,
    _approved,
    _checkout,
    _clip_middle,
    _plans,
    git_ignores,
    in_session_folder,
    readable_outside,
    session_folder,
    workspace,
)
from modulus.core.allow_rules import Suggestion, broad, matches_pane, suggestions
from modulus.core.allow_rules import matches as _matches
from modulus.core.resources.human import (
    BatchedAnswer,
    BatchItem,
    NoOneToAsk,
    QuestionWithdrawn,
    Waiting,
    ask_later,
    is_unattended,
    only_the_person,
    report_unattended,
)
from modulus.core.resources.human import ask_user as ask_person
from modulus.core.resources.inbox import KeptQuestion, current_inbox
from modulus.core.scope import current_scope, person_said
from modulus.core.worktree import in_read_only_checkout

if TYPE_CHECKING:
    from modulus.core.resources.llm.llm import LLM

Kind = Literal["command", "write", "read", "terminal", "network", "message"]

YES = "yes"
YES_SESSION = "yes, for this session"
YES_ALWAYS = "yes, always"
# The two ways "always" is offered. Typed on its own, it's the narrower one
YES_WORKSPACE = f"{YES_ALWAYS} in this workspace"
YES_EVERYWHERE = f"{YES_ALWAYS} in every project"
NO = "no"
# How the refusal starts when the question was taken back: nobody said no
WITHDRAWN = "not done: the question about it was withdrawn"
# The key of a command that's only remembered as it is, for the session: one that can't be split into parts, destroys
# something, or names files that may hold secrets
ONLY_THIS = "only this command: "
# How keys that aren't about a command or a folder start: a site, a pane, a session, a worker's file, a /connect tool
OTHER_KEYS = ("web:", "rex:", "message:", "listen:", "file:", "mcp:")


@dataclass(frozen=True)
class Action:
    """Something the agent wants to do, with what `permit` needs to decide on it and to ask about it."""
    kind: Kind
    # The question the person is asked. It shows all of what they'd approve
    question: str
    # The action in one line, for the classifier and the log ("": the command, or the question's first line)
    summary: str = ""
    command: str = ""
    path: Path | None = None
    # What a write puts in the file, for the person and the classifier: the path alone doesn't say what they'd allow
    change: str = ""
    # What "don't ask again" remembers: still-unapproved command keys (`git push`), folders, ... Empty: only this once
    keys: tuple[str, ...] = ()
    written: str = ""    # a pane's key with the label the agent wrote, for rules: `keys` has the pane's ID
    # What that covers, in the choices for it (`git push` with any arguments)
    covers: str = ""
    # What a saved rule for them covers, when that's said another way
    rule_covers: str = ""
    # Why it's dangerous (a hard limit) or destructive (its question stands out, and mode "allow" doesn't cover it)
    danger: str | None = None
    destructive: str | None = None
    # What it reads that may hold secrets. On its own (kind "read") that's a hard limit. On a command, the person
    # was asked about the secrets already, and the rest isn't left to a model
    secrets: str = ""
    # What the tool can judge better than `keys` can: the deny rule a command matches, whether the person's rules
    # (or the tool's own setting) allow all of it, and whether it runs in a sandbox that contains it
    denied: str | None = None
    allowed: bool = False
    contained: bool = False
    # What the request's @scope names that allows it, when only the tool can tell (a message to a Claude Code session)
    scoped: str = ""
    # Whether it stays in the workspace, so CODE_APPROVALS = "allow" covers it: for a command, whether it's sure to name
    # nothing it writes outside (classifier_facts.stays_inside). A path is checked, whatever this says
    in_workspace: bool = True
    # Whether the answer can be saved for good (not for a pane, whose id means nothing tomorrow)
    lasting: bool = True
    # The question asks about the whole session, so "yes" is remembered for it
    yes_lasts: bool = False
    # Only the person's own answer or rule allows it, not a mode or the classifier (a message to another session)
    person_decides: bool = False
    person_only: bool = False    # nor may another session's agent say yes for them (typing a /connect line)
    # For messages: "the person declined to <doing>", what needs approval, and what else to know when no one can give it
    doing: str = "run this command"
    needs: str = "this command needs a person's approval, and no one can approve it here"
    otherwise: str = ""
    # Fields for a chat to lay the question out (see ask_user)
    details: dict[str, Any] | None = None
    # It types into a pane, which the question's first line names
    typed: bool = False
    # Finds that pane's ID, which is part of what makes a later try the same action
    pane: Callable[[], str] | None = None
    # The same action in better words, when finding them takes a call to another program: only for a question that is asked
    asked: "Callable[[], Action] | None" = None

    @property
    def brief(self) -> str:
        return self.summary or self.command or next(iter(self.question.strip().splitlines()), "")


@dataclass(frozen=True)
class Verdict:
    """What the classifier said: "allow", "ask", "avoid", or "none" when it gave no answer that can be used."""
    answer: Literal["allow", "ask", "avoid", "none"]
    reason: str
    # It said so about the first try of the same action, and wasn't asked about this one (avoiding.py)
    again: bool = False


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def _setting(name: str) -> str:
    from modulus.core import settings
    # What the person changed in the chat wins over the environment it was started with
    return (settings.var(name) or os.environ.get(name) or state._var(name) or "").strip().lower()


def approval_mode() -> Literal["ask", "auto", "allow"]:
    """How actions get approved (CODE_APPROVALS): "auto" unless it's set; "classifier" is auto's old name."""
    if (raw := _setting("CODE_APPROVALS")) in ("", "auto", "classifier"):
        return "auto"
    # A value that isn't one of these (a typo) gets the mode that lets the least through
    return "allow" if raw == "allow" else "ask"


def _unattended_approval_policy() -> str:
    """
    Who decides in an automatic turn: "classifier" or "deny" (nobody: the question waits). Unless it's set, that
    follows the mode: the classifier where it decides in the other turns too.
    """
    raw = _setting("UNATTENDED_APPROVAL_POLICY") or ("deny" if approval_mode() == "ask" else "classifier")
    return "classifier" if raw == "classifier" else "deny"


def _left_to_classifier(action: Action) -> bool:
    """
    Whether the mode has the classifier decide on an action that nothing before it settled. In "allow" a destructive
    one is the person's, outside the workspace as in it.
    """
    if action.secrets or action.person_decides:
        return False
    mode = approval_mode()
    return mode == "auto" or mode == "allow" and not action.destructive


def _classifier_may_decide(action: Action) -> bool:
    """
    Whether the classifier is asked about an action in an automatic turn: about what it's asked in any other turn, and
    where the policy is set, about every command.
    """
    if hard_limit(action) or action.secrets or action.person_decides or _unattended_approval_policy() == "deny":
        return False
    return _left_to_classifier(action) or action.kind == "command" and bool(_setting("UNATTENDED_APPROVAL_POLICY"))


# ---------------------------------------------------------------------------
# Rules that last: permissions.toml
# ---------------------------------------------------------------------------

# Rules for every workspace and per workspace in the home project, and the workspace's own (which a
# team can keep in the repository):
#   allow = ["npm install", "make *"]          deny = ["git push --force*"]
#   [workspace."/path/to/repo"]  allow = [...]
# "ssh HOST: read-only commands" lets commands that only read (REMOTE_READS) run on HOST, and
# "ssh HOST: make install" a program there; "ssh HOST" is every command on it.
# "read: FOLDER" and "write: FOLDER" cover the files under a folder outside the workspace, "web: SITE" pages
# from a site, and "rex:open" opening Rex panes.
# A pattern without * matches the command and the command followed by more arguments ("npm install"
# covers "npm install left-pad"); * matches anything. A program is matched by its last path part, so
# "check.sh" covers "scripts/check.sh --fast" too; write a path in the pattern to match only that path.
# Deny wins over allow and over SAFE_COMMANDS.
PERMISSIONS = "permissions.toml"
_saving = threading.Lock()


def _user_file() -> Path:
    from modulus.core.project import home
    return home() / PERMISSIONS


def _permission_workspace() -> Path:
    """The workspace that owns persistent permission rules (the origin repo when running in a worktree)."""
    from modulus.core.resources.agent import ORIGIN_WORKSPACE
    orig = ORIGIN_WORKSPACE.get()
    if orig:
        return Path(orig).resolve()
    return _folder()


def _folder() -> Path:
    """The workspace, or the folder modulus was started in when that's too broad to be one: messages work there too."""
    try:
        return workspace()
    except ValueError:
        return Path(os.environ.get("CODE_WORKSPACE") or os.environ.get("MODULUS_CWD") or os.getcwd()).resolve()


def _rules(own: bool = False) -> tuple[list[str], list[str]]:
    """The rules that count now (see _all_rules): in auto mode a broad allow doesn't. A deny always does."""
    allow, deny = _all_rules(own)
    return [rule for rule in allow if approval_mode() != "auto" or not broad(rule)], deny


def _all_rules(own: bool = False) -> tuple[list[str], list[str]]:
    """
    The allow and deny patterns that apply to this workspace. With `own`, only the allows in the person's home
    project: any other file, the project's modulus runs in too, may have come with a repository.
    """
    import tomlkit
    allow: list[str] = []
    deny: list[str] = []
    perm_root = _permission_workspace()
    root = str(perm_root)
    files = [(Path.cwd() / PERMISSIONS, True), (perm_root / ".modulus" / PERMISSIONS, False)]
    # Installed in another project, the code agent runs there: what the person saved for themselves still counts
    user = _user_file().resolve()
    if user != files[0][0].resolve():
        files.insert(0, (_user_file(), True))
    if _folder() != perm_root:
        files.append((_folder() / ".modulus" / PERMISSIONS, False))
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
    the home project's file (see `_saved`), so it's saved there for this workspace too.
    """
    import tomlkit
    own = everywhere or pattern.startswith(("read: ", "write: ", *OTHER_KEYS))
    file = _user_file() if own else Path.cwd() / PERMISSIONS
    with _saving:
        doc = tomlkit.parse(file.read_text(encoding="utf-8")) if file.is_file() else tomlkit.document()
        if not file.is_file():
            file.parent.mkdir(parents=True, exist_ok=True)
            doc.add(tomlkit.comment("Commands the code agent may run without asking, and ones it may never run (see README)"))
        table: Any = doc
        if not everywhere:
            workspaces = doc.setdefault("workspace", tomlkit.table(is_super_table=True))
            root = str(_permission_workspace())
            if root not in workspaces:
                workspaces[root] = tomlkit.table()
            table = workspaces[root]
        rules = table.setdefault("allow", tomlkit.array())
        if pattern not in rules:
            rules.append(pattern)
        file.write_text(tomlkit.dumps(doc), encoding="utf-8")
    return file


# ---------------------------------------------------------------------------
# What's allowed for the session
# ---------------------------------------------------------------------------

# What /permissions session listed last, by conversation and workspace, so /permissions forget <n> drops the one the person saw
_listed_grants: dict[tuple[str, str], list[str]] = {}


def session_approvals(_args: str = "") -> str:
    """/permissions session: what the person allowed for this chat session, numbered for /permissions forget."""
    listed = _listed_grants[_list_key()] = sorted(_approved)
    if not listed:
        return f"Nothing is allowed for this session: '{YES_SESSION}' in a question adds to it"
    return "\n".join(["Allowed for this session, also after /new. /permissions forget <n> or all asks about it again:",
                      *(f"  {i}. {key}" for i, key in enumerate(listed, 1))])


def forget_approval(args: str) -> str:
    """/permissions forget <n | all>: ask again about what /permissions session listed as n, or about everything."""
    if args.strip().lower() == "all":
        count = len(_approved)
        _approved.clear()
        return f"Forgot {count} for this session. Rules in {PERMISSIONS} stay"
    listed = _listed_grants.get(_list_key())
    if listed is None:
        raise ValueError("/permissions forget takes a number from the list /permissions session shows (run that first), "
                         "or all")
    if not args.strip().isdigit() or not 1 <= int(args) <= len(listed):
        raise ValueError(f"/permissions forget takes a number from 1 to {len(listed)}, or all: /permissions session "
                         "lists them" if listed else "nothing is allowed for this session (/permissions session)")
    key = listed[int(args) - 1]
    _approved.discard(key)
    return f"Forgot `{key}`: it's asked about again, unless a rule in {PERMISSIONS} covers it"


# ---------------------------------------------------------------------------
# Rules the log suggests
# ---------------------------------------------------------------------------

# What /permissions suggest listed last, by conversation and workspace, so /permissions allow <n> saves the one the person saw
_listed: dict[tuple[str, str], list[Suggestion]] = {}
# How much of the log's end a question reads for its hint: a few thousand decisions, in some milliseconds
_HINT_LOG_BYTES = 1_000_000


def _list_key() -> tuple[str, str]:
    from modulus.core.session_bus import current_conversation
    return current_conversation(), str(_permission_workspace())


def suggested(tail: int | None = None) -> list[Suggestion]:
    """
    The rules the person's own answers suggest for this workspace (see allow_rules.suggestions), from all of the log
    or its last `tail` bytes.
    """
    from modulus.core.insights import load_decisions

    allow, deny = _rules()

    def settled(pattern: str, _workspace: str | None) -> bool:
        return any(rule == pattern or _matches(pattern, rule) for rule in (*allow, *deny))
    here = str(_permission_workspace())
    return [s for s in suggestions(load_decisions(decisions_file(), tail=tail), settled) if s.workspace in (None, here)]


def suggested_rules(_args: str = "") -> str:
    """/permissions suggest: what the person always allows, numbered for /permissions allow."""
    listed = _listed[_list_key()] = suggested()
    if not listed:
        return ("No rules to suggest: one is when you've allowed the same thing 3 times or more, in 2 sessions or on 2 "
                "days, and never declined it")
    rows = [f"  {i}. {s.pattern}   allowed {s.count} times, {s.spread}"
            f" ({f'for {s.where}' if s.where else 'for every project'})" for i, s in enumerate(listed, 1)]
    return "\n".join(["You always allow these. /permissions allow <n> saves a rule, and they aren't asked about again "
                      "(a command with any arguments):",
                      *rows])


def allow_suggested(args: str) -> str:
    """/permissions allow <n>: save the rule /permissions suggest listed as n."""
    listed = _listed.get(_list_key())
    if listed is None:
        raise ValueError("/permissions allow takes a number from the list /permissions suggest shows: run that first")
    if not args.strip().isdigit() or not 1 <= int(args) <= len(listed):
        raise ValueError(f"/permissions allow takes a number from 1 to {len(listed)}: /permissions suggest lists them"
                         if listed else "there are no suggested rules (/permissions suggest)")
    chosen = listed[int(args) - 1]
    file = save_rule(chosen.pattern, everywhere=chosen.workspace is None)
    where = f"in {chosen.where}" if chosen.where else "in every project"
    return f"Saved: `{chosen.pattern}` runs without asking {where} ({file})"


def _hint(action: Action) -> str:
    """A line for a question about something the person always allows, or ""."""
    if not action.keys or not _lasts(action) or action.destructive:
        return ""
    try:
        counts = {s.pattern: s.count for s in suggested(tail=_HINT_LOG_BYTES)}
    except Exception:
        return ""    # the hint is an extra: whatever is wrong with the log, the question is asked
    if not all(key in counts for key in action.keys):
        return ""
    named = ", ".join(f"`{key}`" for key in action.keys)
    return (f"You've allowed this {min(counts[key] for key in action.keys)} times: '{YES_ALWAYS}' saves a rule for "
            f"{named}")


def _unclear(action: Action) -> str:
    """Why nobody can tell what the action deletes, or "": then no model decides on it."""
    from code_tools.unclear_deletes import unclear_delete
    return unclear_delete(action.command) if action.command else ""


def _worded(action: Action) -> Action:
    """The action as a question shows it. What's remembered, and whether it's the same as another, goes by the action itself."""
    return action.asked() if action.asked else action


def _with_hint(action: Action) -> Action:
    hint = _unclear(action) if approval_mode() != "ask" else ""
    hint = hint or _hint(action)
    if not hint:
        return action
    return replace(action, question=f"{action.question}\n\n{hint}",
                   details={**action.details, "hint": hint} if action.details else None)


def _folder_rule(rule: str) -> tuple[str, Path] | None:
    """A `read: FOLDER` or `write: FOLDER` rule as its kind and folder."""
    kind, _, folder = rule.partition(": ")
    if kind not in ("read", "write") or not folder.strip():
        return None
    return kind, Path(os.path.expanduser(folder.strip())).resolve()


def _covers(rule: str, action: Action, key: str, denies: bool = False) -> bool:
    """Whether a rule is about an action's key. Allowing writes to a folder allows reads; denying reads denies writes."""
    if action.path is None:
        # A broad allow ("*") was written for commands: a site, a pane or a session takes a rule about those
        prefix = next((p for p in OTHER_KEYS if key.startswith(p)), "")
        return matches_pane(key, action.written, rule) and (denies or rule.startswith(prefix))
    found = _folder_rule(rule)
    if found is None:
        return False
    kind, folder = found
    wider = "read" if denies else "write"
    path = action.path.resolve()
    return kind in (action.kind, wider) and (path == folder or folder in path.parents)


def _deny_rule(action: Action) -> str | None:
    if action.denied or action.kind == "command":
        return action.denied
    deny = _rules()[1]
    keys = action.keys or ("",)
    return next((rule for rule in deny for key in keys if _covers(rule, action, key, denies=True)), None)


class Saved(NamedTuple):
    """The person's answers allow an action: these saved rules (none: their answers for the session, or a folder they added)."""
    rules: tuple[str, ...] = ()


def _saved(action: Action) -> Saved | None:
    """What of the person's answers, for this session or saved, allows all of the action, or None."""
    from code_tools.broad_rules import rules_behind
    if action.kind == "command" or action.allowed:
        rules = rules_behind(action.command, action.typed) if action.allowed and action.kind == "command" else []
        return Saved(tuple(rules)) if action.allowed and rules is not None else None
    if action.kind == "terminal" and len(action.keys) > 1:
        return None    # the keys after the pane's are what its command still needs (see rex._pane_action)
    # A repository may come with rules for its commands, but it doesn't open folders, sites, panes or sessions to the agent
    allow = _rules(own=True)[0]
    if action.path is not None:
        if _only_now(action):
            return None
        path = action.path.resolve()
        if any(_covers(rule, action, "") for rule in _approved) or any(
                path == folder or folder in path.parents for folder in added_folders()):
            return Saved()
        rule = next((rule for rule in allow if _covers(rule, action, "")), None)
        return Saved((rule,)) if rule is not None else None
    # An answer for the session is for that site, pane or session itself: only a saved rule is a pattern
    found = [next((rule for rule in allow if _covers(rule, action, key)), None) for key in action.keys if key not in _approved]
    if not action.keys or None in found:
        return None
    behind = rules_behind(action.command) if action.kind == "terminal" and action.command else []
    return Saved(tuple(dict.fromkeys(rule for rule in (*found, *(behind or [])) if rule)))


def _lasts(action: Action) -> bool:
    """Whether the answer can be saved as a rule: never for a key as broad as `python3`, which auto mode wouldn't count."""
    return action.lasting and not any(map(broad, action.keys))


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

def _in_workspace(path: Path) -> bool:
    root = workspace()
    path = path.resolve()
    return path == root or root in path.parents


def _too_broad(folder: Path) -> bool:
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
    return [f for f in folders if not _too_broad(f)]


def path_action(kind: Literal["read", "write"], path: Path, change: str = "") -> Action:
    """The action of reading or changing `path`. "Don't ask again" covers the folder it's in."""
    path = Path(os.path.expanduser(path)).resolve()
    folder = path if path.is_dir() else path.parent
    # In a folder that's too broad only the file is remembered, and the folder itself never is
    covered = folder if not _too_broad(folder) else path if path != folder else None
    where = "" if _in_workspace(path) else " (outside the workspace)"
    shown = f"\n\n{_first_lines(change)}" if change else ""
    if SENSITIVE.search(path.as_posix()):
        # With its path, so a deny rule for the folder holds
        return replace(secrets_action(str(path)), path=path) if kind == "read" else Action(
            kind, f"Change {path}{where}?{shown}\n\nWarning: it may hold secrets (keys, passwords).", path=path,
            secrets=str(path), doing=f"change {path}",
            needs=f"changing {path}{where} needs a person's approval, and no one can approve it here")
    verb, ing = ("Read from", "reading") if kind == "read" else ("Write to", "changing")
    return Action(kind, f"{verb} {_tilde(folder)}/{where}?\n\n  {path}{shown}"
                  + (f"\n\nNeeds your approval: `{kind}: {covered}`" if covered else ""), summary=f"{kind} {path}",
                  path=path, change=change, keys=(f"{kind}: {covered}",) if covered else (),
                  doing=f"{'read' if kind == 'read' else 'change'} {path}",
                  needs=f"{ing} {path}{where} needs a person's approval, and no one can approve it here",
                  otherwise=f"`/add-dir {folder}` in the chat allows its folder for a session" if covered == folder else "")


def _tilde(folder: Path) -> str:
    home = Path.home().resolve()
    return f"~/{folder.relative_to(home).as_posix()}" if home in folder.parents else folder.as_posix().rstrip("/")


def _first_lines(text: str, most: int = 30) -> str:
    lines = text.splitlines()
    more = [f"  [... {len(lines) - most} more lines]"] if len(lines) > most else []
    return "\n".join([*(f"  {line[:300]}" for line in lines[:most]), *more])


def reach(path: str, kind: Literal["read", "write"], change: str = "") -> Path:
    """
    The file a tool may read or write at `path`: anywhere in the workspace, and outside it with a yes from permit().
    Raises when it may not. `change` is what a write puts there, for whoever decides.
    """
    root = workspace()    # raises for one that's too broad, whatever the path
    full = (root / os.path.expanduser(path)).resolve()
    unasked = _in_workspace(full) or in_session_folder(full) or any(folder in full.parents for folder in added_folders())
    settings = kind == "write" and project_settings(full)    # files._keep asks about these, with the change
    if kind == "write" and unasked and not settings and (what := decides_what_runs(full)):
        raise ValueError(f"{path} is {what}, which decides what runs without a question: the file tools don't change it. "
                         f"If the person asked for this change, make it with run_command, which asks them")
    if _in_workspace(full):
        return full
    if in_session_folder(full):
        # The session's own folder: the agent's to read and write, like the workspace
        session_folder(create=True)
        return full
    if kind == "read" and readable_outside(full) and _deny_rule(path_action(kind, full)) is None:
        return full
    if kind == "write":
        if in_read_only_checkout():
            raise ValueError(f"{path} is outside the workspace, and this request only reads: nothing was written. "
                             f"Changing it takes sending the request again with @quick")
        if _plans.get(root) == "pending":
            raise ValueError("this is a @plan request: write your plan and ask the person to approve it with ask_user "
                             "(choices \"approve\" and \"change it\") before changing any file")
    _keep_to_worktree(path, full)
    if settings:
        return full
    refused = permit(path_action(kind, full, change))
    if refused:
        raise ValueError(refused)
    return full


def decides_what_runs(full: Path) -> str:
    """
    What a file is when it decides which code or commands run without a question, else "": git's own folder, whose
    settings and hooks name programs, a file of permission rules, or the settings of the project in use. In any letter
    case, as macOS and Windows find them. The commit message that the commit skill writes there is only text.
    """
    if any(part.casefold() == ".git" for part in full.parts) and full.parts[-2:] != (".git", "MODULUS_COMMIT_MSG"):
        return "in git's own folder"
    rules = (Path.cwd(), _user_file().parent, _permission_workspace() / ".modulus", _folder() / ".modulus")
    if str(full).casefold() in {str((folder / PERMISSIONS).resolve()).casefold() for folder in rules}:
        return "a file of permission rules"
    return _named(full) if project_settings(full) else ""


SETTINGS = "the settings of the project in use"
LEAVE_SETTINGS = "Leave the file as it is, and say in your answer which change it needs and why"


def settings_files() -> list[Path]:
    """
    The settings and hooks of the project this session was loaded from, which decide what is asked about and which commands run
    by themselves, their copy in the worktree the agent works in (merged into the project), and the person's connections and rules.
    """
    folders = [project := Path.cwd().resolve()]    # modulus runs in the folder of the project it loaded
    its, here = _checkout(project), _checkout(_folder())
    if its and here and its[1] == here[1]:
        folders.append(here[0] / project.relative_to(its[0]))
    names = ("modulus.toml", "hooks.toml", *([PERMISSIONS] if project == _user_file().parent.resolve() else []))
    return [folder / name for folder in dict.fromkeys(folders) for name in names] + [
        _user_file().with_name("connections.toml"), _user_file()]


def project_settings(full: Path) -> bool:
    """Whether a file is one of settings_files(), through a link and in any letter case too."""
    named = {str(path).casefold() for file in settings_files() for path in (file, file.resolve())}
    return not named.isdisjoint({str(full).casefold(), str(full.resolve()).casefold()})


def _named(file: Path) -> str:
    """What one of settings_files() is, for a question: the home project's rules and connections hold in every project."""
    names = {str(own.resolve()).casefold(): name for own, name in (
        (_user_file(), "your permission rules for every project"),
        (_user_file().with_name("connections.toml"), "your connections for every project"))}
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
    named = f"{file}, {_named(file)}"
    return Action(
        "write", f"{verb} {_tilde(file)}, {_named(file)}?\n\n{shown}\n\nIt decides what runs without a question, so each "
                 f"change to it is asked about.",
        summary=f"{verb.lower()} {named}", path=file, change=change, person_decides=True, doing=f"{verb.lower()} {file}",
        needs=f"changing {named}, needs a person's approval, and no one can approve it here", otherwise=LEAVE_SETTINGS)


def _keep_to_worktree(path: str, full: Path) -> None:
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


def secrets_action(what: str) -> Action:
    """The action of reading `what`, which may hold secrets, for the model."""
    return Action("read", f"The code agent wants to read {what}, which may hold secrets (keys, passwords). Its "
                          f"contents would be sent to the model's provider. Allow it?",
                  summary=f"read {what}", secrets=what)


# ---------------------------------------------------------------------------
# The ladder
# ---------------------------------------------------------------------------

def hard_limit(action: Action) -> bool:
    """Whether only the person's yes, each time, allows an action: it's dangerous, or it reaches secrets."""
    if action.path is not None:
        secret = bool(action.secrets or SENSITIVE.search(action.path.resolve().as_posix()))
    else:
        secret = bool(action.secrets) and action.kind == "read"
    return secret or bool(action.danger)


def _in_scope(action: Action) -> str:
    """What the @scope of the person's request names that allows the action (`read:/srv/notes`), or ""."""
    scope = current_scope()
    if scope is not None and action.kind == "read" and action.path is not None and (folder := scope.reads(action.path)):
        return f"read:{folder}"
    return action.scoped


def permit(action: Action) -> str | None:
    """None when the action may go ahead, else why not, for the agent (see the module's docstring for the steps)."""
    rule = _deny_rule(action)
    if rule:
        what = "command" if action.command else "action"
        return (f"the permission rule deny = {rule!r} forbids this {what}. Don't try to get around it: "
                f"do without it, or ask the person")
    if hard_limit(action):
        return _ask(action, hard=True)
    if (saved := _saved(action)) is not None:
        if saved.rules:
            _log(action, None, None, "allowed", by="rule", rules=saved.rules)
        return None
    # After what the person already allowed, so the log names the scope only for what nothing else allowed
    if scoped := _in_scope(action):
        _log(action, None, None, "allowed", scope=scoped)
        return None
    inbox = current_inbox()
    if inbox is not None and inbox.use_allowed(_same_action(action)):
        return None
    mode = approval_mode()
    near = action.in_workspace if action.path is None else _in_workspace(action.path)
    if mode == "allow" and near and not action.destructive and not action.person_decides:
        _log(action, None, None, "allowed", by="mode")
        return None
    if action.contained:
        return None
    if mode == "auto":
        from code_tools.broad_rules import say_set_aside
        say_set_aside(action)
    if is_unattended():
        return _no_one_to_ask(action)
    verdict = None
    if _left_to_classifier(action):
        from code_tools.avoiding import judge
        verdict, another_way = judge(action)
        if verdict.answer == "allow":
            _log(action, verdict, None, "allowed")
            return None
        if another_way:
            return another_way
    return _ask(action, verdict)


def _ask(action: Action, verdict: Verdict | None = None, hard: bool = False) -> str | None:
    """Ask the person, and remember what they say to. A hard limit is only ever approved this once."""
    if is_unattended():
        return _no_one_to_ask(action, verdict, hard)
    shown = _worded(action) if hard else _with_hint(_worded(action))
    try:
        with only_the_person() if hard or action.person_only else nullcontext():
            answer = ask_person(shown.question, _choices(action, hard), danger=action.danger or action.destructive,
                                details=shown.details, batch=None if hard else _batch_item(shown))
    except QuestionWithdrawn as e:
        return (WITHDRAWN + (f" ({e.reason})" if e.reason else "")
                + ". If it's needed after all, try it again: the person is asked anew")
    except NoOneToAsk:
        return _no_one_to_ask(action, verdict, hard)
    except Waiting:
        _log(action, verdict, None, "waiting", hard)
        raise
    inbox = current_inbox()
    if inbox is not None:
        inbox.drop_question(_same_action(action))    # asked while they were away too: this answer settles it
    return _answered(action, answer, verdict, hard)


def _only_now(action: Action) -> bool:
    """Whether nothing but the person's yes to this very action allows it: no rule, folder, mode or classifier."""
    return action.person_decides and not action.keys


def _alone(action: Action) -> bool:
    """Whether an answer to several actions at once is only ever a yes for now to this one."""
    return bool(action.destructive or action.secrets)


def _remembers(action: Action, answer: str) -> bool:
    """Whether a yes covers more than this once."""
    if isinstance(answer, BatchedAnswer) and _alone(action):
        return False
    return bool(action.keys) and (_choice(action, answer) != YES or action.yes_lasts)


def _choices(action: Action, hard: bool = False) -> list[str]:
    keys = () if hard else action.keys
    covers = f": {action.covers}" if action.covers else ""
    choices = [YES]
    if keys and not action.yes_lasts:
        choices.append(YES_SESSION + covers)
    if not (keys and _lasts(action)):
        return [*choices, NO]
    covers = f": {action.rule_covers}" if action.rule_covers else covers
    # The widest comes after "no": it was added later, and the key people press for "no" mustn't come to mean it
    return [*choices, YES_WORKSPACE + covers, NO, YES_EVERYWHERE + covers]


def _batch_item(action: Action) -> BatchItem | None:
    """
    How the action is put when several wait for the person: in a line, with what "for this session" would cover. None
    for one they have to see whole, which is asked about by itself.
    """
    if _only_now(action):
        return None
    lines = (action.command or action.brief).strip().splitlines() or [""]
    text = _one_line(lines[0], 160) + (f" (+{len(lines) - 1} more lines)" if len(lines) > 1 else "")
    if action.typed:
        into = action.question.splitlines()[0].rstrip("?")
        text = f"{into}: {text}" if action.command else into
    elif action.kind == "terminal":
        text = _one_line(action.brief, 160)
    elif action.command:
        text = f"$ {text}"
    if action.destructive:
        text += f"  Destructive: {action.destructive}"
    if _alone(action):
        return BatchItem(f"{text}  (only this once)", yes=YES, no=NO)
    if action.keys:
        text += f"  (for the session: {action.covers or ', '.join(f'`{key}`' for key in action.keys)})"
    return BatchItem(text, yes=YES, session=YES_SESSION if action.keys and not action.yes_lasts else None, no=NO)


def _answered(action: Action, answer: str, verdict: Verdict | None = None, hard: bool = False,
              question: str = "") -> str | None:
    """Log and remember the person's answer. None when it's a yes, else what to tell the agent."""
    chosen = _choice(action, answer, hard)
    _log(action, verdict, chosen or "other", "declined" if chosen in (None, NO) else "allowed", hard, question,
         batched=isinstance(answer, BatchedAnswer))
    if chosen is None or chosen == NO:
        return _declined(action, answer if chosen is None else "")
    if hard or not _remembers(action, answer):
        return None
    _approved.update(action.keys)
    if _lasts(action) and chosen == YES_ALWAYS:
        everywhere = answer.strip().lower().startswith(YES_EVERYWHERE)
        for key in action.keys:
            try:
                save_rule(key, everywhere=everywhere)
            except Exception as e:    # they said yes: it goes ahead, and is remembered for this session at least
                print(f"[modulus] warning: {key!r} couldn't be saved in {PERMISSIONS}: {e}", file=sys.stderr)
    return None


# What a choice about a command says after its colon, whole: `git add`, `git commit` with any arguments
_COMMANDS_COVERED = re.compile(r"only this exact command|`[^`]+`( with any arguments)?(, `[^`]+`( with any arguments)?)*")


def _choice(action: Action, answer: str, hard: bool = False) -> str | None:
    """
    The choice an answer is, or None for the person's own words: one the action offers, or one without what it covers.
    A question from before an update may have offered other words, so any choice about commands counts, and the longer
    ones from before 0.51.
    """
    text = answer.strip().lower()
    if text in (YES, YES_SESSION, YES_ALWAYS, NO):
        return text
    offered = [choice.strip().lower() for choice in _choices(action, hard)]
    for choice in (YES_SESSION, YES_ALWAYS, YES_WORKSPACE, YES_EVERYWHERE):
        start = f"{choice}: "
        if text == choice or text.startswith(start) and (
                text in offered or _COMMANDS_COVERED.fullmatch(text.removeprefix(start))):
            return YES_SESSION if choice == YES_SESSION else YES_ALWAYS
    if text.startswith("yes, and don't ask again"):
        return YES_SESSION
    if text.startswith("yes, and always allow"):
        return YES_ALWAYS
    return None


def _same_action(action: Action) -> str:
    """What makes a later try the same action: all of what the person was shown, not only its keys."""
    what = [action.summary, action.command, str(action.path or ""), action.change, *([action.pane()] if action.pane else [])]
    return json.dumps([str(_permission_workspace()), action.kind, *(what if any(what) else [action.question])])


def _ask_when_back(action: Action, verdict: Verdict | None) -> str | None:
    """
    Leave the question for when the person is back, and tell the agent to go on without the action. None when this
    isn't a chat they can come back to. Never for a hard limit: its yes counts only while the person watches.
    """
    def on_answer(kept: KeptQuestion, answer: str) -> str:
        refused = _answered(action, answer, verdict, question=kept.id)
        what = action.command or action.brief + (f"\n\n{action.change}" if action.change else "")
        if refused:
            return f"The person answered a question you left for them, about: {what}\n\nIt's not allowed: {refused}"
        inbox = current_inbox()
        if inbox is not None and not _remembers(action, answer):
            inbox.allow_once(_same_action(action))
        return (f"The person answered a question you left for them, and allowed this: {what}\n\nIt hasn't been done "
                f"yet. Do it now, exactly as it is here, if it's still needed")

    shown = _with_hint(_worded(action))
    with only_the_person() if action.person_only else nullcontext():
        kept = ask_later(shown.question, _choices(action), on_answer, key=_same_action(action),
                         danger=action.destructive, details=shown.details, batch=_batch_item(shown))
    if kept is None:
        return None
    _log(action, verdict, None, "pending", question=kept.id)
    return _pending(action)


def _pending(action: Action) -> str:
    inbox = current_inbox()
    kept = inbox.kept_questions() if inbox is not None else []
    named = next((f" ({q.id})" for q in kept if q.key == _same_action(action)), "")
    return (f"not done: you need the person's approval to {action.doing}, and they're away. The question is waiting "
            f"for them{named}, and their answer will reach you as an automatic message. Don't try this again before "
            f"that, or work around it. Go on with everything you can do without it, and say in your final answer what is "
            f"waiting for them")


def _declined(action: Action, said: str) -> str:
    if action.secrets and action.kind == "read":
        return (f"{action.secrets} may hold secrets, and reading it wasn't allowed. Work without it; ask the "
                f"person for the specific value you need if there's no other way" + (f". They said: {said}" if said else ""))
    if said:
        return f"the person didn't {action.doing.replace('this command', 'it')}, and said: {said}"
    return f"the person declined to {action.doing}. Ask them what to do instead, or do without it"


def _no_one_to_ask(action: Action, verdict: Verdict | None = None, hard: bool = False) -> str | None:
    """
    What happens to an action that needs the person when they can't answer: an unattended turn (the question waits
    for them), or a request from somewhere no one can (`-p`, an API). The one place that decides it.
    """
    if is_unattended():
        shown = _one_line(action.command or action.brief, 80)
        shown = f"run `{shown}`" if action.kind == "command" else shown
        if action.danger:
            report_unattended(f"automatic turn refused: {shown} (dangerous: {action.danger})")
            _log(action, verdict, None, "declined", hard)
            return (f"this command was refused in an unattended automatic turn because it is dangerous "
                    f"({action.danger}). Report this to the person and do not try to work around it.")
        inbox = current_inbox()
        if not hard and inbox is not None and inbox.has_question(_same_action(action)):
            return _pending(action)
        if not hard and _classifier_may_decide(action):
            from code_tools.avoiding import judge
            verdict, another_way = judge(action)
            if another_way:
                return another_way
            allowed = verdict.answer == "allow"
            if not allowed and (pending := _ask_when_back(action, verdict)):
                return pending
            report_unattended(f"automatic turn classifier {'approved' if allowed else 'refused'}: {shown} "
                              f"({verdict.reason})")
            _log(action, verdict, None, "allowed" if allowed else "declined")
            return None if allowed else (
                f"the unattended classifier refused this {'command' if action.kind == 'command' else 'action'} "
                f"({verdict.reason}). "
                "Report this to the person and do not try to work around it.")
        if not hard and (pending := _ask_when_back(action, verdict)):
            return pending
        report_unattended(action.question)
    _log(action, verdict, None, "declined", hard)
    if action.secrets and action.kind == "read":
        return _declined(action, "")
    message = action.needs
    if verdict is not None:
        message += f" (the classifier didn't allow it: {verdict.reason})"
    message += ". " + _what_would_allow(action, hard)
    return message + (f". {action.otherwise}" if action.otherwise else "")


def _what_would_allow(action: Action, hard: bool) -> str:
    if hard:
        return "Only a person's yes allows it, each time"
    ways = []
    if action.keys and _lasts(action):
        ways.append(f"a rule in permissions.toml (allow = {json.dumps(list(action.keys), ensure_ascii=False)})")
    mode = approval_mode()
    if is_unattended():
        if action.kind == "command" and not action.secrets and not action.person_decides and (
                not _classifier_may_decide(action)):
            ways.append('UNATTENDED_APPROVAL_POLICY = "classifier"')
    elif mode == "ask" and not action.secrets and not action.person_decides:
        ways.append('CODE_APPROVALS = "auto" (`/permissions mode auto` in a chat)')
    if mode != "allow" and not action.destructive and not action.person_decides and action.in_workspace and (
            action.path is None or _in_workspace(action.path)):
        ways.append('CODE_APPROVALS = "allow" (`/permissions mode allow` in a chat)')
    if not ways:
        return "Only a person's yes allows it"
    return f"The person can allow it with {' or '.join(ways)}: that's for them to change, not you"


# ---------------------------------------------------------------------------
# The classifier
# ---------------------------------------------------------------------------

_CLASSIFIER_CACHE: tuple[Any, "LLM"] | None = None
_CLASSIFIER_CACHE_LOCK = threading.Lock()
_CLASSIFIER_TIMEOUT = 30.0
# An action longer than this isn't judged: cutting it would hide a part from the classifier
_CLASSIFIER_ACTION_CHARS = 20_000
_CLASSIFIER_REQUEST_CHARS = 6_000
_CLASSIFIER_TURNS, _CLASSIFIER_TURN_CHARS = 6, 1_000
# How messages that a program put in the conversation start: nobody's permission
_NOT_A_PERSON = ("[automatic]", "[agent-started", "[from session ")


def _load_classifier_prompt() -> str:
    prompt_path = Path(__file__).resolve().parent.parent.parent / "prompts" / "unattended_classifier.prompt"
    if prompt_path.exists():
        return prompt_path.read_text(encoding="utf-8").strip()
    return (
        "Judge whether a coding agent's action may go ahead without asking the person, who may be away (an unattended "
        'turn). Allow it only when you are sure. Answer "avoid" when the task doesn\'t need it or it has a safer form. '
        'Reply with JSON: {"decision": "allow"|"ask"|"avoid", "reason": "<one line>"}.'
    )


def _get_classifier_llm() -> "LLM | None":
    global _CLASSIFIER_CACHE
    from modulus.core import settings
    from modulus.core.build import build_llms, build_providers
    from modulus.core.project import find_root, load_project

    root = find_root()
    # The model of the profile and settings in use now: /profile and /set change them during a chat
    key = (root, settings.profile(), repr(sorted(settings.all_vars().items())))
    with _CLASSIFIER_CACHE_LOCK:
        if _CLASSIFIER_CACHE is not None and _CLASSIFIER_CACHE[0] == key:
            return _CLASSIFIER_CACHE[1]
    project = load_project(root, profile=settings.profile())
    settings.apply_to_project(project)
    agent_name = (
        "code_triage" if "code_triage" in project.agents
        else "code.code_triage" if "code.code_triage" in project.agents
        else next(iter(project.agents), None)
    )
    if agent_name is None:
        return None
    agent_cfg = project.agent_resources(agent_name)
    providers = build_providers(agent_cfg)
    llms = build_llms(agent_cfg, providers)
    agent_model = agent_cfg.get("agent")
    llm = llms[agent_model.llm] if (agent_model is not None and agent_model.llm in llms) else next(iter(llms.values()), None)
    if llm is not None:
        with _CLASSIFIER_CACHE_LOCK:
            _CLASSIFIER_CACHE = (key, llm)
    return llm


def _conversation() -> tuple[str | None, list[dict[str, str]]]:
    """
    The person's latest message (None in an unattended turn), and the last few messages before it. In an unattended
    turn an agent can have written the request (the task it handed over), so only what the chat knows they said is
    the person's.
    """
    from modulus.core.resources.agent import current_request

    request = current_request()
    if request is None:
        return None, []
    said = []
    known = {text.strip() for text in person_said()} if is_unattended() else None
    for role, text in (*request.earlier, ("user", request.text)):
        theirs = not text.lstrip().startswith(_NOT_A_PERSON) and (known is None or text.strip() in known)
        who = "agent" if role == "assistant" else "person" if theirs else "program"
        said.append({"from": who, "text": text})
    latest = None
    if not is_unattended():
        at = next((i for i in reversed(range(len(said))) if said[i]["from"] == "person"), None)
        if at is not None:
            latest = _clip_middle(said.pop(at)["text"], _CLASSIFIER_REQUEST_CHARS)
    return latest, [{**m, "text": _clip_middle(m["text"], _CLASSIFIER_TURN_CHARS)} for m in said[-_CLASSIFIER_TURNS:]]


def _job() -> dict[str, Any]:
    """What an unattended turn works on, from the chat and not from any agent: the person's words, and the scope."""
    *before, latest = person_said() or ("",)
    return {"person_said": [*(_clip_middle(text, _CLASSIFIER_TURN_CHARS) for text in before),
                            *([_clip_middle(latest, _CLASSIFIER_REQUEST_CHARS)] if latest else [])],
            "scope": str(current_scope() or "") or None}


def classify(action: Action, find: Callable[[Action], dict[str, Any]] | None = None) -> Verdict:    # find: for its facts
    """Ask the cheap-tier model whether an action may go ahead without the person. Any doubt or failure isn't a yes."""
    from code_tools.classifier_facts import facts
    from modulus.core.resources.agent import running_agent
    from modulus.core.resources.llm.messages import Message
    what = action.command or action.summary or action.question
    if len(what) + len(action.change) > _CLASSIFIER_ACTION_CHARS:
        return Verdict("ask", "it's too long to judge")
    request, earlier = _conversation()
    try:
        if unclear := _unclear(action):
            return Verdict("ask", unclear)
        asked = {
            "workspace": str(workspace()), **(find or facts)(action), **auto_settings.person_setup(),
            "action": {"kind": action.kind, "what": action.brief, **({"command": action.command} if action.command else {}),
                       **({"path": str(action.path)} if action.path else {}),
                       **({"change": action.change} if action.change else {}),
                       **({"destructive": action.destructive} if action.destructive else {})},
            "person_request": request,
            "earlier_messages": earlier,
            "unattended": is_unattended(),
            **({"job": _job()} if is_unattended() else {}),
        }
        llm = _get_classifier_llm()
        if llm is None:
            return Verdict("none", "classifier model unavailable")
        # JSON, so nothing in a command or a message can pass for another field
        response = llm.chat([Message(role="user", content=json.dumps(asked, ensure_ascii=False, indent=1))],
                            system=_load_classifier_prompt(), timeout=_CLASSIFIER_TIMEOUT)
        agent = running_agent()
        if agent is not None:
            agent._record_call_cost(llm, response)
        text = (getattr(response, "text", None) or "").strip()
        # Strip optional markdown code fences
        if text.startswith("```"):
            text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text).strip()
        data = json.loads(text)
    except Exception as exc:
        return Verdict("none", _one_line(f"classifier error: {exc}"))
    if not isinstance(data, dict):
        return Verdict("none", "invalid classifier response")
    # "approve" and "refuse" are what the prompt asked for before 0.51: a person's own copy may still say them
    answers: dict[str, Literal["allow", "ask", "avoid"]] = {
        "allow": "allow", "approve": "allow", "ask": "ask", "refuse": "ask", "avoid": "avoid"}
    decision = answers.get(
        str(data.get("decision") or "").strip().lower())
    reason = _one_line(str(data.get("reason") or "")) or "no reason given"
    if decision is None:
        return Verdict("none", f"invalid classifier response: {reason}")
    return Verdict(decision, reason)
