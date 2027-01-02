# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
One permission model for everything the code agent does that a person may want a say in: `permit(action)`.

Whatever the action (a command, a path, a terminal pane, the network), the first step that decides wins:

1. a deny rule the person saved refuses it, and what an ask rule of theirs names goes to them: yes or no, each time, and
   only their own (`_ask_by_rule`). The same goes for everything while a rules file can't be read;
2. hard limits (secrets, dangerous commands) ask the person, with only yes or no; the first read of Claude Code's
   transcripts asks them too, and counts for the session at most (transcripts.py); what only a person decides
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
step 1 refuses never becomes a question, and what an ask rule names and a hard limit (2) are marked so that answer_session
refuses a yes to them.
"""

import json
import os
import re
import sys
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Literal, NamedTuple

from code_tools.approvals import rule_commands
from code_tools.approvals.actions import (
    NO,
    OTHER_KEYS,
    YES,
    YES_ALWAYS,
    YES_EVERYWHERE,
    YES_SESSION,
    YES_WORKSPACE,
    Action,
    Verdict,
    can_be_saved,
)
from code_tools.approvals.classifier import why_unclear
from code_tools.approvals.decision_log import log_decision
from code_tools.approvals.paths import (
    added_folders,
    decides_what_runs,
    in_workspace,
    keep_to_worktree,
    path_action,
    project_settings,
)
from code_tools.approvals.saved_rules import (
    PERMISSIONS,
    approval_mode,
    ask_rules,
    permission_workspace,
    rules_in_force,
    save_rule,
    setting_value,
    unattended_approval_policy,
    unread_rules,
)
from code_tools.approvals.secret_names import SENSITIVE
from code_tools.approvals.transcripts import TRANSCRIPTS, transcripts_action, where
from code_tools.state import approved_keys, in_session_folder, plans, readable_outside, session_folder, workspace
from modulus.core.approvals.allow_rules import matches_pane
from modulus.core.approvals.scope import current_scope
from modulus.core.git.flow_worktree import in_read_only_checkout
from modulus.core.resources.human import (
    FROM_SESSION,
    PERSON,
    BatchedAnswer,
    BatchItem,
    NoOneToAsk,
    QuestionWithdrawn,
    Waiting,
    answerer,
    ask_later,
    is_unattended,
    only_the_person,
    report_unattended,
    unattended,
)
from modulus.core.resources.human import ask_user as ask_person
from modulus.core.resources.inbox import KeptQuestion, current_inbox
from modulus.core.text import one_line

# How the refusal starts when the question was taken back: nobody said no
WITHDRAWN = "not done: the question about it was withdrawn"


# ---------------------------------------------------------------------------
# The ladder
# ---------------------------------------------------------------------------

def permit(action: Action) -> str | None:
    """None when the action may go ahead, else why not, for the agent (see the module's docstring for the steps)."""
    if rule := deny_rule(action):
        what = "command" if action.command else "action"
        return (f"the permission rule deny = {rule!r} forbids this {what}. Don't try to get around it: "
                f"do without it, or ask the person")
    if (named := ask_rule(action)) or (unread := unread_rules()):
        return _ask_by_rule(action, f"Your rule ask = {named!r} has you asked about this each time" if named else unread)
    if hard_limit(action):
        return _ask(action, hard=True)
    if TRANSCRIPTS in action.keys:
        if TRANSCRIPTS not in approved_keys:
            return _ask_them(action)
        log_decision(action, None, None, "allowed", by="session")
        return None
    if (saved := _saved(action)) is not None:
        if saved.rules:
            log_decision(action, None, None, "allowed", by="rule", rules=saved.rules)
        return None
    # After what the person already allowed, so the log names the scope only for what nothing else allowed
    if scoped := _in_scope(action):
        log_decision(action, None, None, "allowed", scope=scoped)
        return None
    inbox = current_inbox()
    if inbox is not None and inbox.use_allowed(action_identity(action)):
        return None
    mode = approval_mode()
    near = action.in_workspace if action.path is None else in_workspace(action.path)
    if mode == "allow" and near and not action.destructive and not action.person_decides:
        log_decision(action, None, None, "allowed", by="mode")
        return None
    if action.contained:
        return None
    if mode == "auto":
        from code_tools.approvals.broad_rules import say_set_aside
        say_set_aside(action)
    if is_unattended():
        return _no_one_to_ask(action)
    verdict = None
    if _left_to_classifier(action):
        from code_tools.approvals.avoiding import judge
        verdict, another_way = judge(action)
        if verdict.answer == "allow":
            log_decision(action, verdict, None, "allowed")
            return None
        if another_way:
            return another_way
    return _ask(action, verdict)


def reach(path: str, kind: Literal["read", "write"], change: str = "") -> Path:
    """
    The file a tool may read or write at `path`: anywhere in the workspace, and outside it with a yes from permit().
    Raises when it may not. `change` is what a write puts there, for whoever decides.
    """
    root = workspace()    # raises for one that's too broad, whatever the path
    full = (root / os.path.expanduser(path)).resolve()
    if place := where(full):
        if refused := permit(transcripts_action(f"{kind} {full}", full)):
            raise ValueError(refused)
        if kind == "read" and place == "in":
            return full
    unasked = in_workspace(full) or in_session_folder(full) or any(folder in full.parents for folder in added_folders())
    settings = kind == "write" and project_settings(full)    # files._keep asks about these, with the change
    asks = ask_rule(path_action(kind, full)) is not None
    if kind == "write" and unasked and not settings and (what := decides_what_runs(full)):
        raise ValueError(f"{path} is {what}, which decides what runs without a question: the file tools don't change it. "
                         f"If the person asked for this change, make it with run_command, which asks them")
    near = in_workspace(full)
    if not near and in_session_folder(full):
        # The session's own folder: the agent's to read and write, like the workspace
        session_folder(create=True)
        near = True
    if not asks and (near or kind == "read" and readable_outside(full) and deny_rule(path_action(kind, full)) is None):
        return full
    if kind == "write" and not near:
        if in_read_only_checkout():
            raise ValueError(f"{path} is outside the workspace, and this request only reads: nothing was written. "
                             f"Changing it takes sending the request again with @quick")
        if plans.get(root) == "pending":
            raise ValueError("this is a @plan request: write your plan and ask the person to approve it with ask_user "
                             "(choices \"approve\" and \"change it\") before changing any file")
    if not near:
        keep_to_worktree(path, full)
    if settings:
        return full
    if refused := permit(path_action(kind, full, change)):
        raise ValueError(refused)
    return full


def _ask_by_rule(action: Action, why: str) -> str | None:
    """
    Ask the person, and no one else, about an action that has to be asked about each time: nothing allows it beforehand, and
    a yes isn't remembered.
    """
    def marked(shown: Action) -> Action:
        details = {**shown.details, "needs": [], "hint": why} if shown.details else None
        return replace(shown, question=f"{shown.question}\n\n{why}.", keys=(), contained=False, yes_lasts=False, details=details,
                       person_decides=True, person_only=True, otherwise="", needs=f"{why}, and no one can answer here")
    asked = action.asked
    action = replace(marked(action), asked=(lambda: marked(asked())) if asked else None)
    return _ask_them(action, hard_limit(action))


def _ask_them(action: Action, hard: bool = False) -> str | None:
    """
    Ask about what only the person answers, unless they said yes to it while away. A worker leaves the question and goes on,
    as it may be long before someone looks.
    """
    from modulus.core.sessions.bus import coordinator_of
    if not hard and (inbox := current_inbox()) is not None:
        if inbox.use_allowed(action_identity(action)):
            return None
        if coordinator_of() is not None:
            with unattended():
                return _ask(action)
    return _ask(action, hard=hard)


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
    if hard_limit(action) or action.secrets or action.person_decides or unattended_approval_policy() == "deny":
        return False
    return _left_to_classifier(action) or action.kind == "command" and bool(setting_value("UNATTENDED_APPROVAL_POLICY"))


# ---------------------------------------------------------------------------
# What the person allowed or refused before
# ---------------------------------------------------------------------------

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


def deny_rule(action: Action) -> str | None:
    if action.denied or action.kind == "command":
        return action.denied
    return _rule_about(action, rules_in_force()[1])


def ask_rule(action: Action) -> str | None:
    """
    The ask rule that names an action, if any. One for a folder counts inside the workspace too, for the same folder of
    the repository when this is a worktree of it, and when a folder around it is read (a search goes through all of it).
    """
    if action.asks or action.kind == "command" or not (rules := ask_rules()):
        return action.asks
    if action.path is None:
        return _rule_about(action, rules)
    paths = [action.path.resolve()]
    if in_workspace(action.path):
        paths.append(permission_workspace() / paths[0].relative_to(workspace().resolve()))
    inside = [rule for rule in rules if (found := _folder_rule(rule)) and found[0] == action.kind == "read"
              and any(path in found[1].parents for path in paths)]
    return next((rule for path in paths if (rule := _rule_about(replace(action, path=path), rules))), None) or next(iter(inside), None)


def _rule_about(action: Action, rules: list[str]) -> str | None:
    return next((rule for rule in rules for key in action.keys or ("",) if _covers(rule, action, key, denies=True)), None)


class Saved(NamedTuple):
    """The person's answers allow an action: these saved rules (none: their answers for the session, or a folder they added)."""
    rules: tuple[str, ...] = ()


def _saved(action: Action) -> Saved | None:
    """What of the person's answers, for this session or saved, allows all of the action, or None."""
    from code_tools.approvals.broad_rules import rules_behind
    if action.kind == "command" or action.allowed:
        rules = rules_behind(action.command, action.typed) if action.allowed and action.kind == "command" else []
        return Saved(tuple(rules)) if action.allowed and rules is not None else None
    if action.kind == "terminal" and len(action.keys) > 1:
        return None    # the keys after the pane's are what its command still needs (see rex._pane_action)
    # A repository may come with rules for its commands, but it doesn't open folders, sites, panes or sessions to the agent
    allow = rules_in_force(own=True)[0]
    if action.path is not None:
        if _only_now(action):
            return None
        path = action.path.resolve()
        if any(_covers(rule, action, "") for rule in approved_keys) or any(
                path == folder or folder in path.parents for folder in added_folders()):
            return Saved()
        rule = next((rule for rule in allow if _covers(rule, action, "")), None)
        return Saved((rule,)) if rule is not None else None
    # An answer for the session is for that site, pane or session itself: only a saved rule is a pattern
    found = [next((rule for rule in allow if _covers(rule, action, key)), None) for key in action.keys if key not in approved_keys]
    if not action.keys or None in found:
        return None
    behind = rules_behind(action.command) if action.kind == "terminal" and action.command else []
    return Saved(tuple(dict.fromkeys(rule for rule in (*found, *(behind or [])) if rule)))


# ---------------------------------------------------------------------------
# The question, and its answer
# ---------------------------------------------------------------------------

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
        log_decision(action, verdict, None, "waiting", hard)
        raise
    inbox = current_inbox()
    if inbox is not None:
        inbox.drop_question(action_identity(action))    # asked while they were away too: this answer settles it
    return _answered(action, answer, verdict, hard)


def _worded(action: Action) -> Action:
    """The action as a question shows it. What's remembered, and whether it's the same as another, goes by the action itself."""
    return action.asked() if action.asked else action


def _with_hint(action: Action) -> Action:
    hint = why_unclear(action) if approval_mode() != "ask" else ""
    hint = hint or rule_commands.hint(action)
    if not hint:
        return action
    return replace(action, question=f"{action.question}\n\n{hint}",
                   details={**action.details, "hint": hint} if action.details else None)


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
    if not (keys and can_be_saved(action)):
        return [*choices, NO]
    covers = f": {action.rule_covers}" if action.rule_covers else covers
    # The widest comes after "no": it was added later, and the key people press for "no" mustn't come to mean it
    return [*choices, YES_WORKSPACE + covers, NO, YES_EVERYWHERE + covers]


def _batch_item(action: Action) -> BatchItem | None:
    """
    How the action is put when several wait for the person: in a line, with what "for this session" would cover. None
    for one they have to see whole, or that only they may say yes to, which is asked about by itself.
    """
    if _only_now(action) or action.person_only:
        return None
    lines = (action.command or action.brief).strip().splitlines() or [""]
    text = one_line(lines[0], 160) + (f" (+{len(lines) - 1} more lines)" if len(lines) > 1 else "")
    if action.typed:
        into = action.question.splitlines()[0].rstrip("?")
        text = f"{into}: {text}" if action.command else into
    elif action.kind == "terminal":
        text = one_line(action.brief, 160)
    elif action.command:
        text = f"$ {text}"
    if action.destructive:
        text += f"  Destructive: {action.destructive}"
    if _alone(action):
        return BatchItem(f"{text}  (only this once)", yes=YES, no=NO)
    if action.keys:
        text += f"  (for the session: {action.covers or ', '.join(f'`{key}`' for key in action.keys)})"
    return BatchItem(text, yes=YES, session=YES_SESSION if action.keys and not action.yes_lasts else None, no=NO)


def _answered(action: Action, answer: str, verdict: Verdict | None = None, hard: bool = False, question: str = "") -> str | None:
    """Log and remember the person's answer. None when it's a yes, else what to tell the agent."""
    chosen, by = _choice(action, answer, hard), answerer(answer)
    not_theirs = chosen not in (None, NO) and (hard or action.person_only) and by.startswith(FROM_SESSION)
    log_decision(action, verdict, chosen or "other", "declined" if chosen in (None, NO) or not_theirs else "allowed", hard, question,
         batched=isinstance(answer, BatchedAnswer), answered_by=by)
    if not_theirs:
        return "not done: only the person's own yes allows this, and the answer came from another session's agent"
    if chosen is None or chosen == NO:
        return _declined(action, answer if chosen is None else "")
    if hard or not _remembers(action, answer):
        return None
    approved_keys.update(action.keys)
    if can_be_saved(action) and chosen == YES_ALWAYS and by != PERSON:
        print(f"[modulus] warning: no rule was saved, as the answer didn't come from the person, as far as can be told: "
              f"{', '.join(action.keys)} is allowed for this session only", file=sys.stderr)
    elif can_be_saved(action) and chosen == YES_ALWAYS:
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
    A question from before an update may have offered other words, so any choice about commands counts.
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
    return None


def action_identity(action: Action) -> str:
    """What makes a later try the same action: all of what the person was shown, not only its keys."""
    what = [action.summary, action.command, str(action.path or ""), action.change, *([action.pane()] if action.pane else [])]
    asks = ["the person"] if action.person_only else []    # a yes that wasn't theirs, to the same action before, isn't it
    return json.dumps([str(permission_workspace()), action.kind, *asks, *(what if any(what) else [action.question])])


def _declined(action: Action, said: str) -> str:
    if action.secrets and action.kind == "read":
        return (f"{action.secrets} may hold secrets, and reading it wasn't allowed. Work without it; ask the "
                f"person for the specific value you need if there's no other way" + (f". They said: {said}" if said else ""))
    if said:
        return f"the person didn't {action.doing.replace('this command', 'it')}, and said: {said}"
    return f"the person declined to {action.doing}. Ask them what to do instead, or do without it"


# ---------------------------------------------------------------------------
# With the person away, or no one to ask
# ---------------------------------------------------------------------------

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
            inbox.allow_once(action_identity(action))
        return (f"The person answered a question you left for them, and allowed this: {what}\n\nIt hasn't been done "
                f"yet. Do it now, exactly as it is here, if it's still needed")

    shown = _with_hint(_worded(action))
    with only_the_person() if action.person_only else nullcontext():
        kept = ask_later(shown.question, _choices(action), on_answer, key=action_identity(action),
                         danger=action.destructive, details=shown.details, batch=_batch_item(shown))
    if kept is None:
        return None
    log_decision(action, verdict, None, "pending", question=kept.id)
    return _pending(action)


def _pending(action: Action) -> str:
    inbox = current_inbox()
    kept = inbox.kept_questions() if inbox is not None else []
    named = next((f" ({q.id})" for q in kept if q.key == action_identity(action)), "")
    return (f"not done: you need the person's approval to {action.doing}, and they're away. The question is waiting "
            f"for them{named}, and their answer will reach you as an automatic message. Don't try this again before "
            f"that, or work around it. Go on with everything you can do without it, and say in your final answer what is "
            f"waiting for them")


def _no_one_to_ask(action: Action, verdict: Verdict | None = None, hard: bool = False) -> str | None:
    """
    What happens to an action that needs the person when they can't answer: an unattended turn (the question waits
    for them), or a request from somewhere no one can (`-p`, an API). The one place that decides it.
    """
    if is_unattended():
        shown = one_line(action.command or action.brief, 80)
        shown = f"run `{shown}`" if action.kind == "command" else shown
        if action.danger:
            report_unattended(f"automatic turn refused: {shown} (dangerous: {action.danger})")
            log_decision(action, verdict, None, "declined", hard)
            return (f"this command was refused in an unattended automatic turn because it is dangerous "
                    f"({action.danger}). Report this to the person and do not try to work around it.")
        inbox = current_inbox()
        if not hard and inbox is not None and inbox.has_question(action_identity(action)):
            return _pending(action)
        if not hard and _classifier_may_decide(action):
            from code_tools.approvals.avoiding import judge
            verdict, another_way = judge(action)
            if another_way:
                return another_way
            allowed = verdict.answer == "allow"
            if not allowed and (pending := _ask_when_back(action, verdict)):
                return pending
            report_unattended(f"automatic turn classifier {'approved' if allowed else 'refused'}: {shown} "
                              f"({verdict.reason})")
            log_decision(action, verdict, None, "allowed" if allowed else "declined")
            return None if allowed else (
                f"the unattended classifier refused this {'command' if action.kind == 'command' else 'action'} "
                f"({verdict.reason}). "
                "Report this to the person and do not try to work around it.")
        if not hard and (pending := _ask_when_back(action, verdict)):
            return pending
        report_unattended(action.question)
    log_decision(action, verdict, None, "declined", hard)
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
    if action.keys and can_be_saved(action):
        ways.append(f"a rule in permissions.toml (allow = {json.dumps(list(action.keys), ensure_ascii=False)})")
    mode = approval_mode()
    if is_unattended():
        if action.kind == "command" and not action.secrets and not action.person_decides and not _classifier_may_decide(action):
            ways.append('UNATTENDED_APPROVAL_POLICY = "classifier"')
    elif mode == "ask" and not action.secrets and not action.person_decides:
        ways.append('CODE_APPROVALS = "auto" (`/permissions mode auto` in a chat)')
    if mode != "allow" and not action.destructive and not action.person_decides and action.in_workspace and (
            action.path is None or in_workspace(action.path)):
        ways.append('CODE_APPROVALS = "allow" (`/permissions mode allow` in a chat)')
    if not ways:
        return "Only a person's yes allows it"
    return f"The person can allow it with {' or '.join(ways)}: that's for them to change, not you"
