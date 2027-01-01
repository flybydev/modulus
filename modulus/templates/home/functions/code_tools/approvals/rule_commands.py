# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What /permissions shows and changes: what's allowed for the session (`session`, `forget <n>`), and the rules the person's
own answers suggest (`suggest`, `allow <n>`), which a question's hint counts too.
"""

from code_tools.approvals.actions import YES_ALWAYS, YES_SESSION, Action, can_be_saved
from code_tools.approvals.decision_log import decisions_file
from code_tools.approvals.saved_rules import PERMISSIONS, permission_workspace, rules_in_force, save_rule
from code_tools.state import approved_keys
from modulus.core.approvals.allow_rules import Suggestion, matches, suggestions

# What /permissions session and /permissions suggest listed last, by conversation and workspace, so a number means what
# the person saw
_listed_grants: dict[tuple[str, str], list[str]] = {}
_listed: dict[tuple[str, str], list[Suggestion]] = {}
# How much of the log's end a question reads for its hint: a few thousand decisions, in some milliseconds
_HINT_LOG_BYTES = 1_000_000


def _list_key() -> tuple[str, str]:
    from modulus.core.sessions.bus import current_conversation
    return current_conversation(), str(permission_workspace())


def session_approvals(_args: str = "") -> str:
    """/permissions session: what the person allowed for this chat session, numbered for /permissions forget."""
    listed = _listed_grants[_list_key()] = sorted(approved_keys)
    if not listed:
        return f"Nothing is allowed for this session: '{YES_SESSION}' in a question adds to it"
    return "\n".join(["Allowed for this session, also after /new. /permissions forget <n> or all asks about it again:",
                      *(f"  {i}. {key}" for i, key in enumerate(listed, 1))])


def forget_approval(args: str) -> str:
    """/permissions forget <n | all>: ask again about what /permissions session listed as n, or about everything."""
    if args.strip().lower() == "all":
        count = len(approved_keys)
        approved_keys.clear()
        return f"Forgot {count} for this session. Rules in {PERMISSIONS} stay"
    listed = _listed_grants.get(_list_key())
    if listed is None:
        raise ValueError("/permissions forget takes a number from the list /permissions session shows (run that first), "
                         "or all")
    if not args.strip().isdigit() or not 1 <= int(args) <= len(listed):
        raise ValueError(f"/permissions forget takes a number from 1 to {len(listed)}, or all: /permissions session "
                         "lists them" if listed else "nothing is allowed for this session (/permissions session)")
    key = listed[int(args) - 1]
    approved_keys.discard(key)
    return f"Forgot `{key}`: it's asked about again, unless a rule in {PERMISSIONS} covers it"


def suggested(tail: int | None = None) -> list[Suggestion]:
    """
    The rules the person's own answers suggest for this workspace (see allow_rules.suggestions), from all of the log
    or its last `tail` bytes.
    """
    from modulus.core.insights import load_decisions

    allow, deny = rules_in_force()

    def settled(pattern: str, _workspace: str | None) -> bool:
        return any(rule == pattern or matches(pattern, rule) for rule in (*allow, *deny))
    here = str(permission_workspace())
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


def hint(action: Action) -> str:
    """A line for a question about something the person always allows, or ""."""
    if not action.keys or not can_be_saved(action) or action.destructive:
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
