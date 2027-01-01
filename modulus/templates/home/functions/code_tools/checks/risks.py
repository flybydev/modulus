# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
What a request of the coding flow left open, for the session this one reports to. Only from steps that say it as data:
an agent's words aren't searched for it.
"""

from typing import Any

from code_tools.checks.review import not_read
from code_tools.git.change_report import coding_steps
from code_tools.state import loads_dict


def risks(trace: list[dict]) -> list[str]:
    """
    The chat's `risks` function: the failures the person chose to leave as known issues (give_up), and the files the
    last review didn't read and the problems it listed, although it approved the change.
    """
    known: dict[str, None] = {}
    review: dict[str, Any] = {}
    for step in coding_steps(trace):
        data = loads_dict(step.get("output"))
        if step.get("step") == "give_up" and data.get("verdict") == "known":
            known.update(dict.fromkeys(str(name) for name in data.get("known_issues") or []))
        elif step.get("step") == "review":
            review = data
    if review.get("verdict") != "approved":
        review = {}
    remarks = review.get("problems") or []
    unread = not_read(review)
    return [*(f"left failing as a known issue: {name}" for name in known),
            *([f"the review didn't read: {', '.join(unread)}"] if unread else []),
            *(f"the review's remark on {one.get('where')}: {one.get('problem')}" for one in remarks if isinstance(one, dict))]
