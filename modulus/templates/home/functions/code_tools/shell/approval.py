# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The question before a command runs: what it still needs approval for, what the question says of it, and what is refused
outright.
"""

import os
from dataclasses import replace
from pathlib import Path

from code_tools.approvals.actions import ONLY_THIS, Action
from code_tools.approvals.classifier_facts import stays_inside
from code_tools.approvals.delete_targets import rules_for
from code_tools.approvals.paths import LEAVE_SETTINGS, settings_file_name, with_tilde
from code_tools.approvals.permissions import permit
from code_tools.approvals.saved_rules import rules_in_force
from code_tools.processes import sandbox_network, sandbox_on
from code_tools.shell.dangers import dangerous_reason, destructive_reason
from code_tools.shell.git_calls import CONNECTS, changes_stash, in_flow_worktree, reaches_beyond
from code_tools.shell.named_files import PYTHON_BETWEEN, scripts_outside, secrets_in
from code_tools.shell.parsing import SUBSTITUTED, command_segments, folders_run_in, inner_commands, prepare_command
from code_tools.shell.rules import (
    READ_ONLY,
    SAFE_COMMANDS,
    Grant,
    asked_by,
    command_is_safe,
    denied_by,
    grant_for,
    program_and_args,
    segment_safe,
    settings_changed,
    ssh_grants,
    without_own_path,
)
from code_tools.state import workspace
from modulus.core.resources.human import AGENT_SAYS
from modulus.core.resources.tool import call_purpose


def unapproved(command: str) -> list[Grant] | None:
    """
    What "don't ask again" would cover for a command: the program and subcommand of each part of it (between
    &&, ||, ; and |) that isn't allowed already. None when the command can't be split into such parts
    (redirects, substitution), so only the command as it is can be approved.
    """
    cleaned = prepare_command(command)
    if cleaned is None or "`" in cleaned or "$(" in cleaned:
        return None
    segments = command_segments(cleaned)
    if not segments:
        return None
    allow = rules_in_force()[0]
    folders = folders_run_in(command, segments)
    count = rules_for(command, segments, allow)
    needed: list[Grant] = []
    for segment in segments:
        if segment_safe(segment, count(segment), folders=folders):
            continue
        if any(SUBSTITUTED in token for token in segment):
            return None
        segment = without_own_path(segment) or segment
        program, args = program_and_args(segment)
        if program == "ssh":
            found = ssh_grants(args, allow)
        else:
            grant = grant_for(segment)
            found = None if grant is None else [grant]
        if found is None:
            return None
        needed += [grant for grant in found if grant not in needed]
    return needed


def _covers_text(needed: list[Grant], saved: bool = False) -> str:
    """
    What allowing these covers, as the longer choices say it: `git add`, `git commit` with any arguments. A `saved`
    rule for a command always covers it with more arguments.
    """
    def names(grants: list[Grant]) -> str:
        return ", ".join(f"`{g.key if len(g.key) <= 80 else g.key[:50] + ' ... ' + g.key[-25:]}`" for g in grants)
    exact = [g for g in needed if g.exact and (not saved or g.key.endswith(READ_ONLY))]
    wide = [g for g in needed if g not in exact]
    return ", ".join([*([f"{names(wide)} with any arguments"] if wide else []), *([names(exact)] if exact else [])])


def _where_shown() -> str:
    """Where a command runs, as a person knows it: the repository's name (a flow's worktree is a temporary copy of
    it, whose path means nothing to them), else the folder with ~ for home."""
    from modulus.core.resources.agent import ORIGIN_WORKSPACE

    if origin := ORIGIN_WORKSPACE.get():
        return Path(origin).name
    root = workspace()
    if _is_git_root(root):
        return root.name
    home = str(Path.home())
    return "~" + str(root)[len(home):] if str(root).startswith(home) else str(root)


def _is_git_root(folder: Path) -> bool:
    return (folder / ".git").exists()


# Programs whose effects land on other machines, which no local sandbox contains: they ask even with SANDBOX on
REMOTE_PROGRAMS = {"ssh", "scp", "sftp", "rsync", "docker", "podman", "kubectl", "helm", "gh", "aws", "gcloud", "az",
                   "terraform", "heroku", "fly", "flyctl", "vercel", "netlify", "twine"}
# Programs that only talk to the network: harmless when the sandbox has no network, else they ask
NETWORK_PROGRAMS = {"curl", "wget", "http", "https", "nc", "ncat", "telnet", "ftp"}


def _sandbox_contains(command: str) -> bool:
    """
    Whether SANDBOX can contain a command, so it needn't ask: it writes only in the workspace (a worktree, undone
    with git or /undo) and temporary folders; it isn't dangerous or destructive; and it doesn't act on another
    machine (ssh, git push, docker, a cloud CLI, or a network tool while the sandbox has network).
    """
    if dangerous_reason(command) or destructive_reason(command):
        return False
    offline = not sandbox_network()
    for (program, *args), host in inner_commands(command):
        name = os.path.basename(program)
        if host or name in REMOTE_PROGRAMS:
            return False
        if name == "git" and args and args[0] in ("push", "send-email", "remote"):
            return False
        if name in ("npm", "pnpm", "yarn", "cargo", "poetry", "uv") and "publish" in args:
            return False
        if name in NETWORK_PROGRAMS and not offline:
            return False
    return True


def refuse_denied(command: str) -> None:
    """
    Raise when a deny rule forbids a command (permit() checks too; this is for commands that run without it), or when it
    changes the stash from a flow's worktree, which no rule, answer or mode allows.
    """
    if rule := denied_by(command):
        raise ValueError(f"the permission rule deny = {rule!r} forbids this command. Don't try to get around it: "
                         f"do without it, or ask the person")
    if in_flow_worktree() and changes_stash(command):
        raise ValueError("not run: the git stash is shared by all worktrees of the repository, so this could take or "
                         "change an entry of the person or another session. To put edits aside, use checkpoint and "
                         "undo_to_checkpoint; to try the code from before, run_tests with before_change=true, or "
                         "`git archive <commit>` into a temporary folder")


def ask_if_named(command: str) -> None:
    """For a command that runs without permit(): raise when an ask rule names it and the person doesn't say yes."""
    if asked_by(command) and (refused := _approve(command)):
        raise ValueError(refused)


def sandbox_or_approve(command: str) -> str | None:
    """None when a command that runs in the sandbox, if that's on, may run; else why not."""
    if sandbox_on() and _sandbox_contains(command):
        return permit(command_action(command, contained=True))
    return _approve(command)


def _approve(command: str) -> str | None:
    """None when a command may run, whatever the sandbox would do about it; else what to tell the agent."""
    return permit(command_action(command))


def _reports_to_another() -> bool:
    """Whether a session that can't see this one's files may answer its approvals."""
    from modulus.core.sessions.bus import coordinator_of
    return coordinator_of() is not None


def agent_says() -> str:
    """
    What the agent says the running call is for, as a paragraph after a question's first line ("" when it didn't say).
    Only for the question's text and layout: a claim mustn't reach the keys, the classifier or anything else that decides.
    """
    purpose = call_purpose()
    return f"\n\n{AGENT_SAYS} {purpose}" if purpose else ""


def command_action(command: str, contained: bool = False, pane: str = "") -> Action:
    """
    Running a command, for `permit`. The keys to stop asking about name every part of it that needs approval (in
    `git add x && git commit`, after `git add` was allowed, that's `git commit`), so what's saved is what was
    asked about. One that can't be told apart into parts, destroys something or names files that may hold secrets can
    be allowed for the session as it is, and no further. Dangerous commands have none: they always need approval,
    each time. Nor do git commands that reach beyond a flow's worktree. `pane`: what to call the pane it's typed into,
    which changes how it's asked, and that a write without a whole path may be anywhere: the pane's folder isn't known.
    """
    danger = dangerous_reason(command)
    settings = settings_changed(command)
    beyond = reaches_beyond(command)
    needed = [] if danger or settings or beyond else unapproved(command)
    keys = [grant.key for grant in needed or []]
    named = ", ".join(f"`{k}`" for k in keys)
    destroys = destructive_reason(command)
    if danger:
        needs = f"\n\nWarning: {danger}. This command always requires one-time approval."
    elif destroys:
        needs = f"\n\nDestructive: {destroys}." + (f"\nNeeds your approval: {named}" if keys else "")
    elif keys:
        needs = f"\n\nNeeds your approval: {named}"
    else:
        needs = ""
    if settings:
        needs += (f"\n\nIt may change {with_tilde(settings)}, {settings_file_name(settings)}, which decides what runs without a question, so it's "
                  f"asked about each time.")
    if beyond:
        needs += f"\n\n{beyond}. That's asked about each time."
    secrets = secrets_in(command) or secrets_in(command, PYTHON_BETWEEN)
    as_it_is = not danger and not settings and not beyond and (needed is None or bool(destroys or secrets))
    where = f"{pane}, typed as text" if pane else _where_shown()
    opening = f"Type into {pane}?" if pane else f"Run this command in {where}?"
    details = {"command": command, "where": where, "needs": keys}
    if purpose := call_purpose():
        details["purpose"] = purpose
    if danger or destroys:
        details["danger"] = danger or destroys
    if pane:
        details["title"] = f"Type {'a destructive command' if danger or destroys else 'text'} into a pane"
    if beyond:
        details["hint"] = f"{beyond}. That's asked about each time"
    scripts = scripts_outside(command) if _reports_to_another() else []
    if scripts:
        details["scripts"] = scripts
    action = Action(
        "command", f"{opening}{agent_says()}\n\n  $ {command}{needs}", command=command, typed=bool(pane),
        keys=(ONLY_THIS + command,) if as_it_is else tuple(keys),
        covers="only this exact command" if as_it_is else _covers_text(needed or []),
        rule_covers="" if as_it_is else _covers_text(needed or [], saved=True),
        lasting=not as_it_is and all(grant.lasting for grant in needed or []),
        danger=danger, destructive=destroys, denied=denied_by(command), asks=asked_by(command), secrets=secrets,
        # What runs without asking by itself isn't something the person allowed: its tool lets it through before this
        allowed=command_is_safe(command) and not command_is_safe(command, saved=False), contained=contained,
        in_workspace=stays_inside(command, typed=bool(pane)),
        otherwise=("Allowed without asking: " + ", ".join(sorted(SAFE_COMMANDS)) + " (read-only git, tests and checks)"),
        person_only=beyond == CONNECTS, details=details)
    if settings is None:
        return action if beyond is None else replace(
            action, contained=False, person_decides=True,
            otherwise="" if beyond == CONNECTS else
            "From a worktree, a rule for git counts for such a command only when it names it exactly, without a *")
    return replace(action, contained=False, person_decides=True, person_only=True, otherwise=LEAVE_SETTINGS,
                   needs=f"this command may change {settings}, {settings_file_name(settings)}, which needs a person's approval, and no one can "
                         f"approve it here")
