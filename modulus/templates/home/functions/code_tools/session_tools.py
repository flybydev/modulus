# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
An agent's own session: what it's told of where it works (`environment`, `place`, `now`), and the tools for its todo list,
its checkpoints, asking or notifying the person, reading a crash log and adding a skill.
"""

import os
import re
from datetime import UTC
from typing import Annotated

from code_tools.checks.running_tests import test_command
from code_tools.coordination.rex import _rex_available
from code_tools.editing.diagnostics import tells_errors
from code_tools.git import rewind
from code_tools.git.stopped_work import on_hold
from code_tools.routing import APPROVALS
from code_tools.state import (
    GUIDE_CHARS,
    GUIDES,
    _is_git,
    _plans,
    _run,
    _todos,
    _var,
    load_todos,
    planning_notes_brief,
    save_todos,
    session_folder,
    workspace,
)
from modulus.core.approvals.scope import current_scope
from modulus.core.resources.human import NoOneToAsk, QuestionWithdrawn, ask_later, can_ask_now, question_summary
from modulus.core.resources.human import ask_user as ask_person
from modulus.core.resources.inbox import KeptQuestion, current_inbox
from modulus.core.resources.tool import function
from modulus.core.sessions.brief import current_brief

TODO_LINE = re.compile(r"^\s*\[( |>|x|X)\]\s*(.+)$")


@function("Write your todo list for this task: the whole list each time. Mark each item \"[ ] \" to do, "
          "\"[>] \" in progress (one at a time), or \"[x] \" done. Use it for work with 3 or more steps, and "
          "keep it current as you go.")
@tells_errors
def todo_write(items: Annotated[list[str], "Every item, like \"[x] Read the parser\", \"[>] Add the check\", \"[ ] Run the tests\""]) -> str:
    from modulus.core.resources.agent import report_current_step

    parsed = []
    for item in items:
        match = TODO_LINE.match(item)
        if not match:
            raise ValueError(f"start each item with [ ], [>] or [x]: {item!r}")
        parsed.append((match.group(1).lower(), match.group(2).strip()))
    if sum(1 for mark, _ in parsed if mark == ">") > 1:
        raise ValueError("mark one item in progress ([>]) at a time")
    save_todos(workspace(), [f"[{mark}] {text}" for mark, text in parsed])
    done = sum(1 for mark, _ in parsed if mark == "x")
    now = next((text for mark, text in parsed if mark == ">"), None)
    report_current_step(now)
    head = f"{done}/{len(parsed)} done" + (f" · now: {now}" if now else "")
    return head + "\n" + "\n".join(_todos[workspace()])


@function("Mark a checkpoint you can come back to with undo_to_checkpoint, before trying something you may want "
          "to take back (a risky refactor, an approach you're not sure of). Cheap: nothing is copied until a file "
          "changes.")
def checkpoint(name: Annotated[str, "A short name for this point, like \"before-refactor\""]) -> str:
    label = " ".join((name or "").split())[:60]
    if not label:
        raise ValueError("give the checkpoint a name")
    rewind.checkpoint(label)
    return f"Checkpoint '{label}' set: undo_to_checkpoint('{label}') puts back every file changed after this point."


@function("Put back every file you (or your commands) changed since a checkpoint, or since this request began "
          "when no name is given, and delete files created since. For abandoning an attempt; edits before the "
          "checkpoint stay.")
def undo_to_checkpoint(name: Annotated[str, "The checkpoint's name; empty for the start of this request"] = "") -> str:
    return rewind.undo_to(" ".join((name or "").split())[:60])


@function("Ask the person a question and wait for the answer: for a decision only they can make, or when the "
          "request is unclear in a way that changes what you'd do. Not for things you can find out yourself.")
def ask_user(question: Annotated[str, "The question, with the context needed to answer it"],
             # A None default with a plain list type keeps the tool's schema a plain array
             choices: Annotated[list[str], "Answers to pick from, if it's a choice (they can still type something else)"]
             = None) -> str:  # type: ignore[assignment]
    root = workspace()
    # A plan isn't left waiting: without the person it's the answer itself (below)
    if _plans.get(root) != "pending" and (kept := ask_later(question, choices, _answer_later)):
        return (f"The person is away. Your question ({kept.id}) is waiting for them, and their answer will reach you as an "
                "automatic message. Don't ask it again. Go on with everything that doesn't depend on it, and say in your final "
                "answer what is waiting for them")
    try:
        answer = ask_person(question, choices or None)
    except QuestionWithdrawn as e:
        raise ValueError(f"{e}. Go on without an answer")
    except NoOneToAsk:
        if _plans.get(root) == "pending":
            raise ValueError("no one can approve the plan here: report the plan as your answer, without changing files")
        raise ValueError("no one can answer questions here: make the most sensible choice, and say what you assumed")
    if _plans.get(root) == "pending" and answer.strip().lower() in APPROVALS:
        _plans[root] = "approved"
        return f"{answer} (the plan is approved: carry it out now)"
    return answer


def _answer_later(kept: KeptQuestion, answer: str) -> str:
    return f"The person answered a question you left for them.\n\nQuestion: {kept.question}\n\nAnswer: {answer}"


@function("Withdraw a question of yours that no longer needs an answer: one that waits for the person (its id is in what "
          "the tool told you when it was left), or one a tool call or helper of this task is asking right now. It "
          "disappears for everyone who could answer it, and what it asked for isn't done. If you need it after all, try "
          "the action or ask again.")
def withdraw_question(question_id: Annotated[str, "The question's id"],
                      reason: Annotated[str, "Why it isn't needed any more, in a few words: someone who answers it late "
                                             "is told"]) -> str:
    inbox = current_inbox()
    if inbox is None:
        raise ValueError("no questions wait here: they're only kept in a terminal chat")
    wanted, why = question_id.strip(), " ".join(reason.split())
    if not why:
        raise ValueError("say why it isn't needed any more")
    question = inbox.withdraw_question(wanted, why)
    if question is None:
        still = "\n".join(f"- {qid}: {question_summary(text)}" for qid, text in inbox.open_questions())
        raise ValueError(f"no question {wanted!r} of this task is open: it was answered or withdrawn, or isn't this "
                         "task's. " + (f"Open here:\n{still}" if still else "None is open here"))
    return f"Withdrawn: {question_summary(question)}"


# How much of what a hand-over would do fits in its question: the person has to see all of what they say yes to
HAND_OVER_CHARS = 300


@function("Hand this request over to the quick agent, which can change files and run any command in a worktree, when "
          "it needs a command that does more than read (tests, a build, an install) or a change to files. It asks the "
          "person first: only their yes hands it over, and then the quick agent answers the request instead of you.")
def hand_over(what: Annotated[str, "What would be run or changed, in one line, like \"run the tests in "
                                   "tests/test_api.py\""]) -> str:
    # The flow goes on to the quick route when this call succeeds (`tool = "hand_over"` in flows/coding.toml), so
    # everything but the person's yes has to raise
    what = " ".join((what or "").split()).rstrip(".")
    if not what:
        raise ValueError("say what would be run or changed")
    if len(what) > HAND_OVER_CHARS:
        raise ValueError(f"say what would be run or changed in one line, at most {HAND_OVER_CHARS} characters")
    question = f"This takes more than reading: {what}. Hand it over to the quick agent?"
    choices = ["yes, run it in a worktree" if _is_git() else "yes, run it", "no, just answer from reading"]
    from_reading = "answer as well as you can from reading, and say what you couldn't check"
    if ask_later(question, choices, _hand_over_later(what, choices[0])):
        raise ValueError("not handed over yet: the person is away, and the question is waiting for them. Don't ask it "
                         f"again. Meanwhile, {from_reading} and that the question is waiting")
    # Only someone who answers now: the answer to a question that waits in a stopped run becomes this call's result
    # as it is, so a no would count as a success
    if not can_ask_now():
        raise ValueError(f"not handed over: no one can say yes to it here. Instead, {from_reading}, and that sending "
                         "the request again with @quick at its start does it")
    answer = ask_person(question, choices)
    if not _said_yes(answer, choices[0]):
        # In their own words it can be a yes to something a little different: that takes its own question
        again = ("Don't ask again" if answer.strip().lower() in ("", "n", "no", choices[1]) else
                 "If they want something else run or changed, call hand_over again with exactly that")
        raise ValueError(f"not handed over: the person answered \"{answer}\". {again}. Otherwise, {from_reading}")
    return f"ask hands over to quick: {what}"


def _said_yes(answer: str, yes: str) -> bool:
    # Anything else they typed ("yes, but only the unit tests") isn't a yes to what the question said
    return answer.strip().lower() in APPROVALS | {yes}


def _hand_over_later(what: str, yes: str):
    from modulus.core.resources.agent import current_request

    request = current_request()
    asked = f"\n\nThe request it was for: {request.text}" if request is not None else ""

    def answered(kept: KeptQuestion, answer: str) -> str:
        if _said_yes(answer, yes):
            return f"The person said yes to a hand-over you left for them. Do it now: {what}{asked}"
        return f"The person answered a hand-over you left for them ({what}), and it wasn't a yes: {answer}{asked}"
    return answered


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
             if _is_git() else "Not a git repository: changes can't be undone with git."]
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
             "A git repository." if _is_git() else "Not a git repository."]
    guide = next((name for name in GUIDES if (root / name).is_file()), None)
    if guide:
        parts.append(f"The repository's guide is {guide}: read it (or the part you need, with search) when a question "
                     f"is about how the code is organized or how changes are made here.")
    notes = planning_notes_brief()
    if notes:
        parts.append(notes)
    return "\n\n".join(parts + _brief())


def place() -> str:
    """
    Where an agent works: its workspace, the test command, its terminal. For the `turn_context` of agents that don't have
    now(), which begins with it: it differs between worktrees, so it isn't in the system prompt (see environment()).
    """
    command = test_command()
    parts = ["## Where you're working", f"Workspace: {workspace()}",
             f"Test command: {command}" if command else "No test command found (TEST_COMMAND isn't set)."]
    if _rex_available():
        block = os.environ.get("REX_BLOCK", "").strip()
        parts.append(f"Terminal: Rex{f' (this pane: {block})' if block else ''}.")
    return "\n".join(parts)


def _brief() -> list[str]:
    """The brief of the job this runs in, for the system prompt: it stays there when the conversation is shortened."""
    work = current_brief()
    return [work.now.prompt()] if work is not None else []


def read_crash_log(crash_id: str = "latest", list_recent: bool = False) -> str:
    """Inspect crash logs saved by previous Modulus runs.

    Set list_recent=True to list recent crash logs, or pass crash_id (default: "latest")
    to read the full traceback and context of a crash.
    """
    from modulus.core.crash import list_crashes, read_crash
    from modulus.core.resources.agent import ORIGIN_WORKSPACE

    orig_ws = ORIGIN_WORKSPACE.get()
    cwd = str(orig_ws or workspace())
    if list_recent:
        items = list_crashes(limit=10)
        if not items:
            return "No crash logs found."
        lines = []
        for item in items:
            msg = (item.get("exception_message") or "").splitlines()[0][:120]
            lines.append(
                f"{item.get('id')}  {item.get('timestamp')}  {item.get('exception_type')}: {msg}  (cwd: {item.get('cwd')})"
            )
        return "\n".join(lines)

    if not crash_id or crash_id == "latest":
        data = read_crash("latest", cwd=cwd)
        if not data:
            return f"No crash logs found for workspace {cwd}. Pass list_recent=True to list crashes across all workspaces."
    else:
        data = read_crash(crash_id)
    if not data:
        return f"No crash log found for '{crash_id}'."
    cmd = " ".join(data.get("command") or [])
    header = [
        f"Crash ID: {data.get('id')}",
        f"Timestamp: {data.get('timestamp')}",
        f"Command: {cmd}",
        f"Workspace (cwd): {data.get('cwd')}",
        f"Project: {data.get('project')}",
        f"Version: {data.get('version')} (Python {data.get('python')}, {data.get('platform')})",
        f"Thread: {data.get('thread')}",
        f"Exception: {data.get('exception_type')}: {data.get('exception_message')}",
        f"File: {data.get('path')}",
    ]
    tb = (data.get("traceback") or "").rstrip()
    return "\n".join(header) + "\n\n" + tb


def now(with_todos: bool = True) -> str:
    """The workspace right now, added to each request the coding agents get: branch, uncommitted changes, recent commits, the todo list."""
    from modulus.core.crash import latest_crash
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE

    root = workspace()
    parts = []
    orig_br = ORIGIN_BRANCH.get()
    orig_ws = ORIGIN_WORKSPACE.get()
    if _is_git():
        branch = _run(["git", "branch", "--show-current"], 10)[1].strip() or "(detached HEAD)"
        status = _run(["git", "status", "--short"], 30)[1].splitlines()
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
            ahead = _run(["git", "rev-list", "--count", "HEAD", f"^{orig_br}", *([f"^{base}"] if base else [])], 10)[1].strip()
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
        lines = _run(["git", "log", "--oneline", "-12"], 10)[1].strip().splitlines()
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


@function(
    "Install a skill from GitHub (owner/repo[/path]), a git URL, or a local folder. "
    "Always previews the skill and asks the user for approval before installing. "
    "Once installed, call load_skill(name) to use it immediately; it will also be remembered in future sessions.",
    params={
        "source": "GitHub shorthand (owner/repo[/path]), git URL, or local path",
        "skill": "Skill name to install when the source contains several skills (optional)",
        "project": "Install into this workspace's .modulus/skills/ instead of ~/.modulus/skills/ (default false)",
    },
)
def add_skill(source: str, skill: str = "", project: bool = False) -> str:
    from modulus.core.project import home
    from modulus.core.skills import fetch_skills, install_skill

    dest = (workspace() / ".modulus" / "skills") if project else (home() / "skills")
    try:
        with fetch_skills(source) as res:
            if not res.skills:
                if res.problems:
                    first_path, first_err = next(iter(res.problems.items()))
                    return f"No valid skills found in {source} (invalid {first_path.parent.name}: {first_err})."
                return f"No valid skills found in {source}."

            if skill:
                chosen = [f for f in res.skills if f.skill.name == skill.strip()]
                if not chosen:
                    names = ", ".join(f.skill.name for f in res.skills)
                    return f"Skill '{skill}' not found in {source}. Available: {names}"
            elif len(res.skills) == 1:
                chosen = res.skills
            else:
                listing = "\n".join(f"- {f.skill.name}: {f.skill.description}" for f in res.skills)
                return f"Found {len(res.skills)} skills in {source}. Call add_skill again with skill=<name>:\n{listing}"

            item = chosen[0]
            sk = item.skill
            target = dest / sk.name
            rev = f" ({res.commit[:8]})" if res.commit else ""
            loc = f"{res.source} [{item.rel_path}]" if item.rel_path != "." else res.source
            files = sk.files()
            file_lines = ""
            if files:
                entries = [f"  - {f}" + (" [script]" if f in item.scripts else "") for f in files[:20]]
                file_lines = "\nFiles:\n" + "\n".join(entries)
            script_warn = (
                f"\nWarning: contains {len(item.scripts)} script file(s): {', '.join(item.scripts)}"
                if item.scripts else ""
            )
            if item.audit.ok:
                security_section = "\nSecurity check: passed (no issues found)"
                header = f"Install skill '{sk.name}' into {dest}?"
            else:
                security_section = (
                    f"\nSECURITY WARNING ({item.audit.summary()}):\n"
                    + item.audit.format_report(indent="  ")
                )
                header = (
                    f"SECURITY WARNING: Skill '{sk.name}' has high-risk findings. Install into {dest} anyway?"
                    if item.audit.has_high
                    else f"Install skill '{sk.name}' into {dest}?"
                )
            skipped_note = ("\nNotes:\n" + "\n".join(f"  - {n}" for n in res.skipped_plugins)) if res.skipped_plugins else ""
            overwrite_note = f"\nNote: this will overwrite the existing skill at {target}." if target.exists() else ""
            preview = sk.body if len(sk.body) <= 1500 else sk.body[:1500] + "\n... (truncated)"

            question = (
                f"{header}\n"
                f"Description: {sk.description}\n"
                f"Source: {loc}{rev}"
                f"{file_lines}{script_warn}{security_section}{skipped_note}{overwrite_note}\n\n"
                f"--- SKILL.md ---\n{preview}\n--- end SKILL.md ---"
            )
            try:
                answer = ask_person(question, ["yes", "no"]).strip().lower()
            except QuestionWithdrawn as e:
                return f"Skill '{sk.name}' wasn't installed: {e}."
            except NoOneToAsk:
                return (
                    f"Can't install skill '{sk.name}' without asking the user for approval. "
                    f"Ask the user to run `modulus skill add {source}` interactively."
                )
            if answer not in APPROVALS:
                return f"Cancelled: user declined to install skill '{sk.name}'."

            source_info = {
                "source": res.source,
                "url": res.url,
                "commit": res.commit,
                "is_local": res.is_local,
            }
            installed = install_skill(item, dest, source_info, overwrite=True)
            notes = (" Notes: " + "; ".join(res.skipped_plugins)) if res.skipped_plugins else ""
            return (
                f"Installed skill '{sk.name}' to {installed}.{notes} "
                f"You can now call load_skill({sk.name!r}) to use it immediately."
            )
    except Exception as e:
        return f"Failed to add skill from {source}: {e}"


_fallback_notifier = None


def _get_fallback_notifier():
    global _fallback_notifier
    from modulus.core.resources.notify import (
        Notifier,
        default_subtitle,
        parse_enabled,
        parse_max_per_hour,
    )

    # _var's second argument is keep_empty, not a default. Harmless here: parse_enabled and parse_max_per_hour
    # give these same defaults for None and for an empty value.
    # Unset gives the defaults ("on", 10)
    enabled = parse_enabled(_var("NOTIFY_PERSON"))
    max_per_hour = parse_max_per_hour(_var("NOTIFY_PERSON_MAX_PER_HOUR"))
    subtitle = default_subtitle(workspace())
    if _fallback_notifier is None:
        _fallback_notifier = Notifier(
            subtitle=subtitle,
            enabled=enabled,
            max_per_hour=max_per_hour,
        )
    else:
        _fallback_notifier.subtitle = subtitle
        _fallback_notifier.enabled = enabled
        _fallback_notifier.max_per_hour = max_per_hour
    return _fallback_notifier


@function(
    "Get the person's attention with a desktop/terminal notification, even if they're in another window. "
    "Use for results they're waiting on or problems that need them, not for routine progress. "
    "Secrets are scrubbed and text is clipped; capped per hour per chat."
)
def notify_person(
    text: Annotated[str, "Short message explaining what finished or what needs attention"],
    urgency: Annotated[str, "'normal' (default) or 'high' when the person's action is needed"] = "normal",
) -> str:
    from modulus.core.resources.notify import current_notifier

    notifier = current_notifier() or _get_fallback_notifier()
    _, message = notifier.notify_from_tool(text, urgency=urgency)
    return message
