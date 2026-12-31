# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Work that stopped at a limit of its brief (modulus/core/sessions/brief.py) and stays on its branch, also in later requests: whether
a request says to merge it all the same. Only one that says "merge it" and nothing else does: anything more could be a
condition.
"""

from __future__ import annotations

import re

from modulus.core.approvals.scope import person_said
from modulus.core.sessions.brief import FILES_HEAD, current_brief


def says_to_merge(text: str, branch: str, origin: str) -> bool:
    """
    Whether a request says to merge the work that's on `branch`, and nothing else, which could be a condition, an exception,
    or what somebody else was asked.
    """
    named = rf"(?:branch\s+)?{re.escape(branch)}(?![\w/-])|" if branch else ""
    into = rf"(?:in)?to\s+{re.escape(origin)}(?![\w/-])|" if origin else ""
    asks = re.compile(
        r"(?:(?:@\w+|please|ok|okay|yes|looks\s+good|now|then|and|just|go\s+ahead\s+and|you\s+can|you\s+may)"
        rf"[,.!\s]+)*merge\s+(?:it|this|that|them|everything|{named}"
        r"(?:the|your|this|that)\s+(?:(?:held[- ]back|stopped|unfinished|half-finished|earlier)\s+)?(?:work|branch|changes?))"
        rf"(?:,?\s+(?:{into}now|please|anyway|too|as\s+it\s+is|as\s+is))*\s*[.!]*", re.IGNORECASE)
    return asks.fullmatch(text.strip()) is not None


def on_hold() -> str:
    """Why work of this conversation must not be merged, or ""."""
    work = current_brief()
    return work.hold() if work is not None else ""


def no_work_left() -> None:
    """The branch has no work that isn't merged, so nothing of it is held back."""
    if (work := current_brief()) is not None:
        work.release()


def held_back(asked: str, branch: str, origin: str, untouched: bool) -> str:
    """
    Why the work on the branch must not be merged, and how to have it merged, or "". `asked` is what this request says. Its
    words count when they came from the person or the session this one reports to, and not for what this request itself
    left halfway: `untouched` says that it changed no files. They count for this request: what doesn't merge in it, because
    a check fails, say, is held back in the next one again.
    """
    work = current_brief()
    if work is None or not (why := work.hold()):
        return ""
    said = person_said()
    vouched = bool(said) and said[-1].strip() == asked.strip()
    if vouched and says_to_merge(asked.partition(FILES_HEAD)[0], branch, origin):
        if untouched or not work.halfway:
            return ""
        why += ", and this request had to stop too"
    finish = " or raise the limit when it asks, so that the agent that stopped can finish," if work.cut else ""
    return f"{why}. To have it merged, send a request that says \"merge it\" and nothing else (it's merged as it is){finish}".rstrip(",")
