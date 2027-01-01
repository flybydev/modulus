# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What the answer says a change provably did: which tests ran on it and their result, and the files it changed."""

import json

from code_tools.git.change_since import numstat
from code_tools.state import baselines, workspace


def record_evidence(reported: str) -> None:
    """Keep a passing check's command and result for the answer, with the files it was about (checked_state)."""
    try:
        data = json.loads(reported)
    except ValueError:
        return
    if isinstance(data, dict) and data.get("passed"):
        what = data.get("summary") or ""
        base = baselines.setdefault(workspace(), {})
        if what.startswith("no files changed"):
            base.pop("evidence", None)
            return
        base["evidence"] = f"`{data['command']}`: {what}" if data.get("command") else what
        if data.get("output"):
            base["evidence"] += f"\nThe end of its output:\n```text\n{data['output']}\n```"
        # A result from before a later change isn't shown as this change's (see _checked_lines)
        base["evidence_state"] = base.get("checked_state")


def _checked_lines() -> list[str]:
    """Which tests ran on the change, for the answer: the last check's command and result, and the merge's full run."""
    base = baselines.get(workspace(), {})
    lines = []
    checked = base.get("evidence")
    if checked and base.get("evidence_state") == base.get("checked_state"):
        lines.append(f"Checked: {checked}")
    if base.get("merge_run"):
        lines.append(base["merge_run"])
    elif base.get("full_run_due"):
        lines.append("The whole suite hasn't passed on this change: it was left to the merge.")
    return lines


def with_checks(answer: str) -> str:
    """The answer for a change that isn't merged, with which tests ran on it (nothing for documentation only)."""
    ran = [line for line in _checked_lines() if not line.startswith("Checked: only documentation changed")]
    return "\n\n".join(part for part in (answer, *ran) if part)


def change_evidence(since: str) -> str:
    """
    What a change provably did, for the end of the answer, a paragraph each: which tests ran and their result, and
    each changed file with its added and removed lines, from git rather than from what the agent said it did.
    """
    lines = _checked_lines()
    files = []
    for row in numstat(f"{since}..HEAD"):
        parts = row.split("\t")
        if len(parts) == 3:
            added, removed, name = parts
            files.append(f"{name} (+{added} -{removed})" if added != "-" else f"{name} (binary)")
    if files:
        more = f" and {len(files) - 12} more" if len(files) > 12 else ""
        lines.append(f"Changed: {', '.join(files[:12])}{more}")
    return "\n\n".join(lines)
