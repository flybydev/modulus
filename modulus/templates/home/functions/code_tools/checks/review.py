# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
The reviewer (agents/code_review.toml): how many rounds of tool calls it gets for a change, and the files it says it
didn't get to read.
"""

from typing import Any

# Rounds of tool calls for a review: ROUNDS, and one more for each LINES_PER_ROUND changed lines, MAX_ROUNDS at most
ROUNDS = 12
LINES_PER_ROUND = 100
MAX_ROUNDS = 30


def review_rounds() -> int:
    """The reviewer's `max_tool_iterations_function`: a larger change takes more reading."""
    from code_tools.git.change_since import changes_since_baseline

    return min(MAX_ROUNDS, ROUNDS + changes_since_baseline()[2] // LINES_PER_ROUND)


def not_read(review: dict[str, Any]) -> list[str]:
    """The files a review names as not read, each once."""
    named = review.get("not_read")
    return list(dict.fromkeys(str(name).strip() for name in named if str(name).strip())) if isinstance(named, list) else []


def tell_not_read(ctx: Any, review: dict[str, Any]) -> None:
    """Say in the chat which files an approving review didn't read: the change goes on without another review."""
    files = not_read(review) if review.get("verdict") == "approved" else []
    if files:
        more = f" and {len(files) - 10} more" if len(files) > 10 else ""
        ctx.notice(f"The review approved the change but didn't read all of it: {', '.join(files[:10])}{more}")
