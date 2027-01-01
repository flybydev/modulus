# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The tools for an agent's own session: asking the person or getting their attention, handing the request over, coming back to a
checkpoint, and reading the crash log of an earlier run.
"""

from typing import Annotated

from code_tools.git import rewind
from code_tools.routing import APPROVALS
from code_tools.state import is_git, plans, project_var, workspace
from modulus.core.resources.human import NoOneToAsk, QuestionWithdrawn, ask_later, can_ask_now, question_summary
from modulus.core.resources.human import ask_user as ask_person
from modulus.core.resources.inbox import KeptQuestion, current_inbox
from modulus.core.resources.tool import function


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
    if plans.get(root) != "pending" and (kept := ask_later(question, choices, _answer_later)):
        return (f"The person is away. Your question ({kept.id}) is waiting for them, and their answer will reach you as an "
                "automatic message. Don't ask it again. Go on with everything that doesn't depend on it, and say in your final "
                "answer what is waiting for them")
    try:
        answer = ask_person(question, choices or None)
    except QuestionWithdrawn as e:
        raise ValueError(f"{e}. Go on without an answer")
    except NoOneToAsk:
        if plans.get(root) == "pending":
            raise ValueError("no one can approve the plan here: report the plan as your answer, without changing files")
        raise ValueError("no one can answer questions here: make the most sensible choice, and say what you assumed")
    if plans.get(root) == "pending" and answer.strip().lower() in APPROVALS:
        plans[root] = "approved"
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
    choices = ["yes, run it in a worktree" if is_git() else "yes, run it", "no, just answer from reading"]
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


_fallback_notifier = None


def _get_fallback_notifier():
    global _fallback_notifier
    from modulus.core.resources.notify import (
        Notifier,
        default_subtitle,
        parse_enabled,
        parse_max_per_hour,
    )

    # Unset gives the defaults ("on", 10)
    enabled = parse_enabled(project_var("NOTIFY_PERSON"))
    max_per_hour = parse_max_per_hour(project_var("NOTIFY_PERSON_MAX_PER_HOUR"))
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
