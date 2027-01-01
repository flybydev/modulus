# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Which saved rules let a command through, and which ones auto mode sets aside because they're broad (allow_rules.broad):
for those the model decides, as it does without a rule. saved_rules.rules_in_force leaves them out for everyone who asks.
"""

from collections.abc import Collection, Iterator
from pathlib import Path

from code_tools.approvals.actions import ONLY_THIS, Action
from code_tools.approvals.delete_targets import rules_for
from code_tools.approvals.saved_rules import PERMISSIONS, all_rules, approval_mode, rules_in_force
from code_tools.shell.parsing import Known, folders_run_in, split_command
from code_tools.shell.rules import segment_safe
from code_tools.state import approved_keys
from modulus.core.approvals.allow_rules import broad

# The conversations that were told of a rule set aside
_told: set[str] = set()


def _open_parts(command: str, allow: list[str], unknown: bool = False, outer: Known | None = None,
                start: Collection[Path] | None = ()) -> Iterator[tuple[list[str], set[Path] | None, list[str]] | None]:
    """
    The parts of a command that need a rule, those in its substitutions too: each with the folders it may run in and
    the rules that count for it. None for a part that can't be read. `unknown`: where the command starts isn't known.
    """
    split = split_command(command, outer)
    if split is None:
        yield None
        return
    segments, inner, known = split
    folders = folders_run_in(command, segments, start)
    count = rules_for(command, segments, allow, None if unknown else start)
    for words in segments:
        if not segment_safe(words, [], folders=folders):
            yield words, folders, count(words)
    for text in inner:
        yield from _open_parts(text, allow, unknown, known, folders)


def rules_behind(command: str, typed: bool = False) -> list[str] | None:
    """
    The saved rules it takes to let a command through (none when the person's answers for the session do), or None when
    they don't. `typed`: into a pane, whose shell may be in any folder by now.
    """
    if ONLY_THIS + command in approved_keys:
        return []
    used: list[str] = []
    for part in _open_parts(command, rules_in_force()[0], unknown=typed):
        if part is None:
            return None
        words, folders, allow = part
        if not segment_safe(words, allow, folders=folders):
            return None
        found = [rule for rule in allow if segment_safe(words, [rule], folders=folders)][:1]
        if not found:
            # One command on another host can take several
            found = list(allow)
            for rule in allow:
                fewer = [other for other in found if other != rule]
                if segment_safe(words, fewer, folders=folders):
                    found = fewer
        used += [rule for rule in found if rule not in used]
    return used


def set_aside() -> dict[str, str]:
    """The person's allow rules that auto mode sets aside, with why. None in another mode: there they count."""
    if approval_mode() != "auto":
        return {}
    return {rule: why for rule in all_rules()[0] if (why := broad(rule))}


def say_set_aside(action: Action) -> None:
    """Say in one line, once in a session, that a rule that would have let an action through is set aside."""
    from modulus.core.resources.agent import report_progress
    from modulus.core.sessions.bus import current_conversation

    session = current_conversation()
    if session in _told or not action.command or action.person_decides or not (aside := set_aside()):
        return
    counted = rules_in_force()[0]
    for part in _open_parts(action.command, []):
        if part is None:
            return
        words, folders, _ = part
        if segment_safe(words, counted, folders=folders):
            continue
        for rule, why in aside.items():
            if segment_safe(words, [*counted, rule], folders=folders):
                _told.add(session)
                report_progress(f"Auto mode sets your rule `{rule}` aside ({why}), so the model decides. /permissions "
                                f"lists such rules")
                return


def set_aside_rules(_args: str = "") -> str:
    """What /permissions says about the rules set aside, or ""."""
    aside = set_aside()
    if not aside:
        return ""
    return "\n".join([f"Auto mode sets these allow rules in {PERMISSIONS} aside, and the model decides instead. A rule that "
                      f"says what to run counts (`npm run test`):", *(f"  {rule}: {why}" for rule, why in aside.items())])
