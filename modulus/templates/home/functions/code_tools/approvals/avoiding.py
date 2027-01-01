# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The classifier's third answer, `avoid`: the task doesn't need the action, or it has a safer form. The agent hears why and
looks for another way. When it tries the same action again, the person is asked, without asking the model again.

What was avoided is kept per run of an agent and per request: a task, a flow's step and each helper have a run of their
own, so none uses up another's second try, and a new message from the person starts from zero.
"""

import threading
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

from code_tools.approvals import classifier, permissions
from code_tools.approvals.decision_log import log_decision
from modulus.core.resources.human import can_ask_now, is_unattended
from modulus.core.resources.inbox import current_inbox

if TYPE_CHECKING:
    from code_tools.approvals.actions import Action, Verdict
    from modulus.core.resources.agent import Agent, Request

# After this many in a row, or in one request, the person is asked straight away: the agent and the model don't agree
MOST_IN_A_ROW = 3
MOST_IN_A_REQUEST = 20
# How the agent is told. `modulus insights` finds the calls it was said to by these words (insights.AVOIDED)
ADVISED = "not done: the model that checks actions advises against this"


@dataclass
class _Avoided:
    """What one run of an agent was told to avoid in the request it works on."""
    request: "Request"
    tried: "dict[str, Verdict]" = field(default_factory=dict)
    row: int = 0
    total: int = 0


_runs: "WeakKeyDictionary[Agent, _Avoided]" = WeakKeyDictionary()
_lock = threading.Lock()    # an agent's tool calls run side by side


def _here() -> _Avoided | None:
    """What the running agent avoided in this request (call it with the lock), or None outside an agent's run."""
    from modulus.core.resources.agent import current_request, running_agent
    agent, request = running_agent(), current_request()
    if agent is None or request is None:
        return None
    avoided = _runs.get(agent)
    if avoided is None or avoided.request is not request:
        avoided = _runs[agent] = _Avoided(request)
    return avoided


def _tried(action: "Action") -> "Verdict | None":
    """What the classifier said when this same action was avoided earlier in the request."""
    with _lock:
        avoided = _here()
        if avoided is None or not avoided.tried:
            return None
    key = permissions.action_identity(action)
    with _lock:
        return avoided.tried.get(key)


def _count(action: "Action", verdict: "Verdict") -> bool:
    """Count an answer of the classifier. Whether it's an `avoid` that the agent may still act on by itself."""
    key = permissions.action_identity(action) if verdict.answer == "avoid" else ""
    with _lock:
        avoided = _here()
        if avoided is None:
            return False
        if not key:
            avoided.row = 0
            return False
        avoided.row += 1
        avoided.total += 1
        avoided.tried[key] = verdict
        return avoided.row <= MOST_IN_A_ROW and avoided.total <= MOST_IN_A_REQUEST


def _second_try_is_asked() -> bool:
    """
    Whether a second try would reach the person: now, or in an automatic turn once they're back. Elsewhere `avoid` is
    treated as `ask`: with no one to ask there's no second try to offer, and a run that stops for an answer and starts
    again later has forgotten the first try by then.
    """
    return current_inbox() is not None if is_unattended() else can_ask_now()


def judge(action: "Action") -> "tuple[Verdict, str | None]":
    """
    What the classifier says about an action, and what to tell the agent when it should find another way. Without that,
    anything but "allow" is for the person.
    """
    if (before := _tried(action)) is not None:
        return replace(before, again=True), None
    verdict = classifier.classify(action)
    if not _count(action, verdict) or not _second_try_is_asked():
        return verdict, None
    log_decision(action, verdict, None, "avoided")
    return verdict, (f"{ADVISED} ({verdict.reason}). Do it another way, or do without it. If it's really needed, try "
                     f"exactly the same again: the person is asked then")
