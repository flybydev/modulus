# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The flow's step for when the rounds of fixing run out: the person decides how to go on, or the work stays on its branch."""

import json

from code_tools.checks.running_tests import known_failures
from code_tools.coordination.ownership import note_outside
from code_tools.git import rewind
from code_tools.git.change_report import current_branch, keep_change, merge_proof, not_merged, tell_merge
from code_tools.git.change_since import changed_files_since_baseline
from code_tools.state import baselines, is_git, workspace
from modulus.core.resources.human import ask_user


def give_up(text: str, ctx) -> str:
    """
    Flow step when the rounds of fixing run out. A person watching decides: keep going, leave the failures
    as known issues, or stop; their own words go to the lead agent with another set of rounds. With nobody
    to ask it stops. JSON with "verdict" ("continue", "known" or "stopped"), and for "stopped" the "answer":
    why, and the branch keeping the work.
    """
    from modulus.core.resources.human import can_ask_now

    lead = (ctx.outputs.get("lead") or "") if ctx is not None else ""
    branch = current_branch() if is_git() else ""
    try:
        data = json.loads(text) if text else {}
    except ValueError:
        data = {}
    failures: list[str] = []
    if isinstance(data, dict) and (data.get("summary") or data.get("command")):
        details = (f"The checks still fail after every round of fixing (`{data.get('command') or 'check'}`): "
                   f"{data.get('summary') or ''}")
        failures = [str(f) for f in data.get("new_failures") or []]
        if failures:
            details += "\n\nNew failures:\n" + "\n".join(f"- {f}" for f in failures[:20])
            if len(failures) > 20:
                details += f"\n- and {len(failures) - 20} more"
        # The summary says why; they can be left as known issues like the new ones
        failures += [str(f) for f in data.get("not_compared") or []]
    else:
        data = {}
        details = "The flow reached its round limit before the changes could be checked and merged."
    if ctx is not None and can_ask_now():
        more, known, stop = "keep fixing", "leave them as known issues and carry on", "stop here"
        said = ask_user(f"{details}\n\nKeep going?", [more, known, stop] if failures else [more, stop]).strip()
        if failures and said == known:
            baselines.setdefault(workspace(), {})["known"] = sorted(known_failures() | set(failures))
            ctx.more_rounds()
            return json.dumps({"verdict": "known", "known_issues": failures})
        if said.lower().rstrip(".!") not in ("", "no", "stop", stop):
            ctx.more_rounds()
            note = "The person was asked and wants you to keep going."
            if said != more:
                note = f"The person was asked how to go on, and said: {said}"
            return json.dumps({**data, "verdict": "continue", "note": note})
    failing = " ".join(str(data.get("summary") or "").split())[:500]
    facts = not_merged(("the checks still fail" + (f": {failing}" if failing else "")) if data else
                        "the rounds of fixing ran out before it could be checked and merged", branch)
    changed = changed_files_since_baseline() or []
    note_outside(changed)
    tell_merge(ctx, {**facts, **merge_proof(changed)})
    keep_change(ctx, facts)
    where = f"on branch `{branch}`" if branch else "in the workspace"
    parts = [lead, "---", details, f"The changes were kept {where} (`git diff` shows them), and your next message "
                                   f"here carries on from them. Tell me how to proceed.",
             rewind.outside_note()]
    return json.dumps({"verdict": "stopped", "answer": "\n\n".join(p for p in parts if p)})
