# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The question before a command runs: what it still needs approval for, what the question says of it, and what is refused
outright.
"""

import ast
import io
import os
import re
import shlex
import token
import tokenize
from dataclasses import replace
from pathlib import Path
from typing import Any

from code_tools.approvals.delete_targets import rules_for
from code_tools.approvals.permissions import (
    LEAVE_SETTINGS,
    ONLY_THIS,
    Action,
    _named,
    _rules,
    _tilde,
    permit,
    secrets_action,
)
from code_tools.shell.dangers import dangerous_reason, destructive_reason
from code_tools.shell.git_calls import CONNECTS, _changes_stash, _in_flow_worktree, reaches_beyond
from code_tools.shell.parsing import (
    SHELLS,
    SUBSTITUTED,
    _folders,
    _has_short_flag,
    _inner_commands,
    _prepare,
    _segments,
    _split_for_danger,
    _strip_heredocs,
    _unwrapped,
)
from code_tools.shell.rules import (
    READ_ONLY,
    SAFE_COMMANDS,
    Grant,
    _grant,
    _program,
    _segment_safe,
    _ssh_grants,
    _without_own_path,
    command_is_safe,
    denied_by,
    settings_changed,
)
from code_tools.state import SENSITIVE, sandbox_network, sandbox_on, workspace
from modulus.core.resources.human import AGENT_SAYS
from modulus.core.resources.tool import call_purpose


def _unapproved(command: str) -> list[Grant] | None:
    """
    What "don't ask again" would cover for a command: the program and subcommand of each part of it (between
    &&, ||, ; and |) that isn't allowed already. None when the command can't be split into such parts
    (redirects, substitution), so only the command as it is can be approved.
    """
    cleaned = _prepare(command)
    if cleaned is None or "`" in cleaned or "$(" in cleaned:
        return None
    segments = _segments(cleaned)
    if not segments:
        return None
    allow = _rules()[0]
    folders = _folders(command, segments)
    count = rules_for(command, segments, allow)
    needed: list[Grant] = []
    for segment in segments:
        if _segment_safe(segment, count(segment), folders=folders):
            continue
        if any(SUBSTITUTED in token for token in segment):
            return None
        segment = _without_own_path(segment) or segment
        program, args = _program(segment)
        if program == "ssh":
            found = _ssh_grants(args, allow)
        else:
            grant = _grant(segment)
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

    origin = ORIGIN_WORKSPACE.get()
    if origin:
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
    for (program, *args), host in _inner_commands(command):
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


# What separates the words of a Python snippet that can name files: quotes and commas too
PYTHON_BETWEEN = r"[\s'\"(),=]+"


def _without_attributes(code: str) -> str:
    """
    Python code with its attributes blanked out: outside a string, the `.key` of `grant.key` can't be a file's ending.
    Strings (f-strings whole, whatever is in them) and comments stay as they are, and so does code that doesn't parse.
    """
    if "\r" in code or "\f" in code:
        return code     # lines and columns that aren't counted alike everywhere
    try:
        ast.parse(code)
        tokens = list(tokenize.generate_tokens(io.StringIO(code).readline))
    except (SyntaxError, ValueError, RecursionError, MemoryError, tokenize.TokenError):
        return code
    lines = code.split("\n")
    strings = 0     # how many f-strings the token is in, from Python 3.12: before, one is a single token
    for dot, name in zip(tokens, tokens[1:]):
        kind = token.tok_name[dot.type]
        strings += kind.endswith("STRING_START") - kind.endswith("STRING_END")
        if strings or dot.type != token.OP or dot.string != "." or name.type != token.NAME:
            continue
        for part in (dot, name):
            (row, start), (_, end) = part.start, part.end
            line = lines[row - 1]
            lines[row - 1] = line[:start] + " " * (end - start) + line[end:]
    return "\n".join(lines)


def _python_snippet(command: str) -> tuple[str, str] | None:
    """The program and the code of a command that is `python -c '<code>'` and nothing else, as run_python writes it."""
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if len(words) != 3 or words[1] != "-c" or not re.fullmatch(r"python[\d.]*", os.path.basename(words[0])):
        return None
    # Only when nothing in it is the shell's to read, which shlex wouldn't show ($(cat x) in double quotes)
    program, _, code = words
    return (program, code) if command == f"{shlex.quote(program)} -c {shlex.quote(code)}" else None


def _secrets_in(text: str, between: str = r"[\s=()`<;|&]+") -> str:
    """The files a command names that may hold secrets (the first three), or "". `between` separates its words."""
    snippet = _python_snippet(text)
    if snippet:
        text = f"{snippet[0]} -c {_without_attributes(snippet[1])}"
    return ", ".join([t for t in re.split(between, text) if SENSITIVE.search(os.path.expanduser(t.strip("'\"")))][:3])


def _secrets_allowed(what: str) -> None:
    """Ask before something that would read secrets; raise when the person says no or no one can answer."""
    refused = permit(secrets_action(what))
    if refused:
        raise ValueError(refused)


def _refuse_denied(command: str) -> None:
    """
    Raise when a deny rule forbids a command (permit() checks too; this is for commands that run without it), or when it
    changes the stash from a flow's worktree, which no rule, answer or mode allows.
    """
    rule = denied_by(command)
    if rule:
        raise ValueError(f"the permission rule deny = {rule!r} forbids this command. Don't try to get around it: "
                         f"do without it, or ask the person")
    if _in_flow_worktree() and _changes_stash(command):
        raise ValueError("not run: the git stash is shared by all worktrees of the repository, so this could take or "
                         "change an entry of the person or another session. To put edits aside, use checkpoint and "
                         "undo_to_checkpoint; to try the code from before, run_tests with before_change=true, or "
                         "`git archive <commit>` into a temporary folder")


def _sandbox_or_approve(command: str) -> str | None:
    """None when a command that runs in the sandbox, if that's on, may run; else why not."""
    if sandbox_on() and _sandbox_contains(command):
        return permit(command_action(command, contained=True))
    return _approve(command)


def _approve(command: str) -> str | None:
    """None when a command may run, whatever the sandbox would do about it; else what to tell the agent."""
    return permit(command_action(command))


# Programs that run the file they're given
_RUNS_FILES = re.compile(r"(ba|z|da|k|c|tc)?sh|source|\.|python[\d.]*|node|deno|bun|ruby|perl|php|lua|Rscript|osascript")
# The most of a script's text an approval carries
SCRIPT_CHARS = 20_000
# The most of a script that's read: a file can be of any size
_SCRIPT_BYTES = 1_000_000


def _reports_to_another() -> bool:
    """Whether a session that can't see this one's files may answer its approvals."""
    from modulus.core.sessions.bus import coordinator_of
    return coordinator_of() is not None


def _shell_text(args: list[str]) -> int | None:
    """Where the text of a shell's -c is in its arguments. None when it runs a file, whose own arguments come after it."""
    at = 0
    while at < len(args) and args[at][:1] in ("-", "+") and args[at] not in ("-", "--"):
        if _has_short_flag(args[at], "c"):
            return at + 1
        takes_value = args[at] in ("--rcfile", "--init-file") or re.fullmatch(r"[-+][A-Za-z]*[oO]", args[at])
        at += 2 if takes_value else 1
    return None


def _scripts_outside(command: str) -> list[dict[str, Any]]:
    """
    The script files a command runs from outside the workspace (the session folder, /tmp), which no diff shows: `path`
    and `text`, with how many characters are `cut` from its end, or a `note` on why the text isn't there.
    """
    root = workspace().resolve()
    found: dict[Path, dict[str, Any]] = {}

    def walk(text: str, folder: Path, depth: int) -> None:
        for tokens in _split_for_danger(_strip_heredocs(text) or text):
            tokens = _unwrapped(tokens)
            if tokens[:2] == ["uv", "run"]:
                tokens = tokens[2:]
            if not tokens:
                continue
            program, args = tokens[0], tokens[1:]
            name = os.path.basename(program)
            if name in ("cd", "pushd"):
                there = [arg for arg in args if not arg.startswith("-")]
                folder = folder / os.path.expanduser(there[0]) if there else Path.home()
                continue
            inner = _shell_text(args) if name in SHELLS else None
            if inner is not None:
                if depth < 4:
                    walk(" ".join(args[inner:inner + 1]), folder, depth + 1)
                continue
            named = [program] if "/" in program else []
            if _RUNS_FILES.fullmatch(name):
                for arg in args:
                    if arg in ("-c", "-m", "-e"):
                        break
                    if not arg.startswith("-") and (folder / os.path.expanduser(arg)).is_file():
                        named.append(arg)
                        break
            for script in named:
                path = (folder / os.path.expanduser(script)).resolve()
                if path not in found and path.is_file() and root not in path.parents:
                    if (shown := _script_text(path)) is not None:
                        found[path] = {"path": str(path), **shown}

    try:
        walk(command, root, 0)
    except (OSError, ValueError, RuntimeError):
        pass    # a path that can't be looked at: the approval shows the command, as it always does
    return list(found.values())


def _script_text(path: Path) -> dict[str, Any] | None:
    if SENSITIVE.search(path.as_posix()):
        return {"note": "it may hold secrets, so its text isn't here"}
    try:
        # `path` has its links followed already. One put there since could lead to a file with secrets, so it isn't opened
        with open(path, "rb", opener=lambda name, flags: os.open(name, flags | getattr(os, "O_NOFOLLOW", 0))) as file:
            data = file.read(_SCRIPT_BYTES)
            unread = max(0, os.fstat(file.fileno()).st_size - len(data))
    except OSError as e:
        return {"note": f"its text couldn't be read ({e.strerror or e})"}
    if b"\0" in data[:4096]:
        return None    # a program, not a script
    text = data.decode("utf-8", errors="replace").replace("\r\n", "\n")
    return {"text": text[:SCRIPT_CHARS], "cut": max(0, len(text) - SCRIPT_CHARS) + unread}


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
    from code_tools.approvals.classifier_facts import stays_inside
    danger = dangerous_reason(command)
    settings = settings_changed(command)
    beyond = reaches_beyond(command)
    needed = [] if danger or settings or beyond else _unapproved(command)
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
        needs += (f"\n\nIt may change {_tilde(settings)}, {_named(settings)}, which decides what runs without a question, so it's "
                  f"asked about each time.")
    if beyond:
        needs += f"\n\n{beyond}. That's asked about each time."
    secrets = _secrets_in(command) or _secrets_in(command, PYTHON_BETWEEN)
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
    scripts = _scripts_outside(command) if _reports_to_another() else []
    if scripts:
        details["scripts"] = scripts
    action = Action(
        "command", f"{opening}{agent_says()}\n\n  $ {command}{needs}", command=command, typed=bool(pane),
        keys=(ONLY_THIS + command,) if as_it_is else tuple(keys),
        covers="only this exact command" if as_it_is else _covers_text(needed or []),
        rule_covers="" if as_it_is else _covers_text(needed or [], saved=True),
        lasting=not as_it_is and all(grant.lasting for grant in needed or []),
        danger=danger, destructive=destroys, denied=denied_by(command), secrets=secrets,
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
    return replace(action, contained=False, person_decides=True, otherwise=LEAVE_SETTINGS,
                   needs=f"this command may change {settings}, {_named(settings)}, which needs a person's approval, and no one can "
                         f"approve it here")
