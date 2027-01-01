# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What the agents are told of where they work: what rarely changes, for the system prompt (`environment`), and what goes with
each request (`place`, `now`).
"""

import os
import subprocess
from datetime import UTC
from pathlib import Path

from code_tools.checks.running_tests import test_command
from code_tools.coordination.rex import rex_available
from code_tools.git.stopped_work import on_hold
from code_tools.state import is_git, run_program, session_folder, workspace
from code_tools.todos import load_todos
from modulus.core.approvals.scope import current_scope
from modulus.core.git.run import git
from modulus.core.sessions.brief import current_brief

GUIDES = ("AGENTS.md", "CLAUDE.md")
GUIDE_CHARS = 16000

# Folders of dependencies, builds and caches: notes git ignores there aren't the project's
NOT_NOTES = (".venv", "venv", "env", "node_modules", "site-packages", ".git", "dist", "build", ".modulus",
              "__pycache__", ".tox", ".pytest_cache", ".mypy_cache", ".ruff_cache", "target", "vendor")
PLANNING_NOTES_SHOWN = 12


def environment() -> str:
    """
    What the coding agents should know about where they work that rarely changes, for their system prompt: the
    repository's guide and notes. It has to be the same for every worktree of a repository: a provider's prompt
    cache holds a system prompt only whole, so one path in it makes each new worktree pay for all of it again. Where they
    are is in place(), and what changes from one request to the next in now(), which go with the request.
    """
    root = workspace()
    parts = ["## The repository you're working in",
             "A git repository: where it is and the state of its files come with each request."
             if is_git() else "Not a git repository: changes can't be undone with git."]
    for name in GUIDES:
        guide = root / name
        if guide.is_file():
            text = guide.read_text(encoding="utf-8", errors="replace")
            if text.strip().startswith("@") and len(text.strip().splitlines()) == 1:
                continue   # CLAUDE.md that only imports AGENTS.md
            cut = f"\n[... cut at {GUIDE_CHARS} characters: read {name} for the rest]" if len(text) > GUIDE_CHARS else ""
            parts.append(f"## The repository's guide ({name}): follow it\n\n{text[:GUIDE_CHARS]}{cut}")
            break
    notes = planning_notes_brief()
    if notes:
        parts.append(notes)
    return "\n\n".join(parts + _brief())


def environment_brief() -> str:
    """
    The environment for agents that answer questions and search rather than change code: the workspace and a
    pointer to the repository's guide, without the guide itself (about 4,000 tokens for a typical AGENTS.md,
    resent with every model call). They read it when a question needs it.
    """
    root = workspace()
    parts = ["## The repository you're working in",
             "A git repository." if is_git() else "Not a git repository."]
    guide = next((name for name in GUIDES if (root / name).is_file()), None)
    if guide:
        parts.append(f"The repository's guide is {guide}: read it (or the part you need, with search) when a question "
                     f"is about how the code is organized or how changes are made here.")
    notes = planning_notes_brief()
    if notes:
        parts.append(notes)
    return "\n\n".join(parts + _brief())


def _brief() -> list[str]:
    """The brief of the job this runs in, for the system prompt: it stays there when the conversation is shortened."""
    work = current_brief()
    return [work.now.prompt()] if work is not None else []


def planning_notes() -> list[Path]:
    """
    Markdown notes in the person's checkout that git ignores (a roadmap, design notes kept out of the repository),
    outside dependency and build folders, at most PLANNING_NOTES_SHOWN. search and list_files skip ignored files,
    and a worktree doesn't have them, so without this an agent asked where to go next can't find the plan.
    """
    from modulus.core.resources.agent import ORIGIN_WORKSPACE
    try:
        root = Path(ORIGIN_WORKSPACE.get() or workspace()).resolve()
    except ValueError:
        return []
    excluded = [f":(exclude,glob)**/{name}/**" for name in NOT_NOTES]
    try:
        out = git(root, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--", "*.md", *excluded,
                  timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    if out.returncode != 0:
        return []
    names = sorted(n for n in out.stdout.split("\0") if n and not set(Path(n).parts) & set(NOT_NOTES))
    return [root / n for n in names[:PLANNING_NOTES_SHOWN]]


def planning_notes_brief() -> str:
    """The line naming planning_notes() for an agent's environment, or "" when there are none."""
    notes = planning_notes()
    if not notes:
        return ""
    root = workspace()
    shown = [str(p.relative_to(root)) if root in p.parents else str(p) for p in notes]
    return ("Notes git ignores (search and list_files skip them; read them with read_file at these paths), such as "
            "plans and design notes: " + ", ".join(shown))


def place() -> str:
    """
    Where an agent works: its workspace, the test command, its terminal. For the `turn_context` of agents that don't have
    now(), which begins with it: it differs between worktrees, so it isn't in the system prompt (see environment()).
    """
    command = test_command()
    parts = ["## Where you're working", f"Workspace: {workspace()}",
             f"Test command: {command}" if command else "No test command found (TEST_COMMAND isn't set)."]
    if rex_available():
        block = os.environ.get("REX_BLOCK", "").strip()
        parts.append(f"Terminal: Rex{f' (this pane: {block})' if block else ''}.")
    return "\n".join(parts)


def now(with_todos: bool = True) -> str:
    """The workspace right now, added to each request the coding agents get: branch, uncommitted changes, recent commits, the todo list."""
    from modulus.core.crash import latest_crash
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE

    root = workspace()
    parts = []
    orig_br = ORIGIN_BRANCH.get()
    orig_ws = ORIGIN_WORKSPACE.get()
    if is_git():
        branch = run_program(["git", "branch", "--show-current"], 10)[1].strip() or "(detached HEAD)"
        status = run_program(["git", "status", "--short"], 30)[1].splitlines()
        parts.append(f"Branch {branch}. "
                     + (f"{len(status)} changed or new file(s) not committed:" if status else "No uncommitted changes."))
        if orig_br and orig_ws and orig_br != branch:
            parts.append(f"Origin branch: {orig_br} (in {orig_ws}). "
                         f"Leave your changes on {branch}: the flow merges {branch} into {orig_br} once the checks and review pass.")
            base = ORIGIN_BASE.get()
            if base:
                parts.append("This worktree started from the person's checkout as it was, uncommitted files included "
                             f"(commit {base[:10]}): work on those files as they are. A change that needs them is "
                             "applied to the person's working tree uncommitted, and one that doesn't is committed "
                             "without them.")
            ahead = run_program(["git", "rev-list", "--count", "HEAD", f"^{orig_br}", *([f"^{base}"] if base else [])], 10)[1].strip()
            if ahead.isdigit() and int(ahead):
                parts.append(f"{branch} has {ahead} commit(s) that {orig_br} doesn't, left by earlier work in this "
                             f"conversation: " + (f"{why}. They and what you add stay on the branch, until a request "
                                                  "says to merge it or the agent that stopped has finished. Say so "
                                                  "in your answer."
                                                  if (why := on_hold()) else
                                                  "they are merged with yours, so carry on from them."))
        if status:
            parts.append("\n".join(status[:30]) + (f"\n[... {len(status) - 30} more]" if len(status) > 30 else ""))
        # Without the commits Modulus's own worktrees make (a snapshot of the person's uncommitted files, a stopped
        # run's leftovers): they aren't anyone's work, and an agent took one for the latest change
        from modulus.core.git.worktree import LEFTOVER_MESSAGE, SNAPSHOT_MESSAGE
        lines = run_program(["git", "log", "--oneline", "-12"], 10)[1].strip().splitlines()
        log = "\n".join([line for line in lines
                          if not line.split(" ", 1)[-1].startswith((SNAPSHOT_MESSAGE, LEFTOVER_MESSAGE))][:8])
        if log:
            parts.append("Recent commits:\n" + log)
    crash = latest_crash(cwd=str(orig_ws or root))
    if crash:
        ts = crash.get("timestamp") or ""
        recent = False
        try:
            from datetime import datetime
            age = (datetime.now(UTC) - datetime.fromisoformat(ts)).total_seconds()
            recent = age <= 24 * 3600
        except (ValueError, TypeError):
            recent = False
        if recent:
            msg = (crash.get("exception_message") or "").splitlines()[0][:160]
            parts.append(
                f"Recent crash log: {crash.get('id')} ({ts}) - "
                f"{crash.get('exception_type')}: {msg}. "
                f"Use read_crash_log to inspect the full traceback if asked about it."
            )
    folder = session_folder()
    if folder is not None:
        parts.append(f"Your session folder: {folder}. It's yours to read and write without asking, and it's kept from "
                     "one request to the next (the worktree isn't): keep briefs, logs and notes there.")
    scope = current_scope()
    if scope is not None:
        parts.append(f"The person's scope for this job, which you may do without asking: {scope}. Changing files there, "
                     "and reading ones that may hold secrets, still asks.")
    todos = load_todos(root) if with_todos else []
    if todos:
        parts.append("Your todo list so far:\n" + "\n".join(todos))
    return "\n\n".join([place(), *(["## The workspace now", *parts] if parts else [])])
