# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The version and the message types of the protocol Modulus sessions talk to each other: requests over a session's socket
(modulus/core/session_bus.py) and reports in a coordinator's mailbox (modulus/core/reports.py).

docs/protocol.md is its spec, and says when to raise VERSION. tests/test_protocol.py fails when the page, these lists and
what the code sends disagree.
"""

from __future__ import annotations

from typing import Any

VERSION = 1
# What a session or report that names no version speaks: Modulus 0.59 and earlier
UNVERSIONED = 0

# The one-line requests a session's socket takes
REQUESTS = ("message", "message_status", "withdraw", "attach", "output")
# What an interactive client sends once it's attached, and what only the client that sent it gets back
ATTACH_REQUESTS = ("input", "answer", "stop")
ATTACH_REPLIES = ("input_result", "answer_result", "stop_result", "error")
# What every attached client gets
STREAM = ("snapshot", "event", "line", "agent_line", "agents", "question", "question_answered", "notification",
          "task_done", "tasks", "conversation", "closed")
# The kinds of reports (reports.Report.kind)
QUESTION = "question"
OUTCOME = "outcome"
ANSWER = "answer"
REPORTS = (QUESTION, OUTCOME, ANSWER)

# An outcome's `data` and text have the answers of the request's earlier rounds, when its flow tells them
OUTCOME_ROUNDS = "outcome.rounds"

# A `message` or `input` with an `id` is kept on disk until it's handled, and handled once (messages.py)
MESSAGE_KEPT = "message.kept"
# It goes by the `priority` of a `message` or `input`
MESSAGE_PRIORITY = "message.priority"
# It takes the `brief` of an `input` from the session it reports to (brief.py)
MESSAGE_BRIEF = "message.brief"

# An `event` of a step and the `agents` have the `title` people see, when the project gives one
EVENT_TITLE = "event.title"
# Its `session_id` is an address that /new doesn't change (addresses.py)
SESSION_ADDRESS = "session.address"

CAPABILITIES = (*REQUESTS, *ATTACH_REQUESTS, *(f"report.{kind}" for kind in REPORTS), OUTCOME_ROUNDS, MESSAGE_KEPT,
                MESSAGE_PRIORITY, MESSAGE_BRIEF, EVENT_TITLE, SESSION_ADDRESS)
# What only a session that keeps its messages speaks
_WITH_KEPT = ("withdraw", MESSAGE_KEPT, MESSAGE_PRIORITY, MESSAGE_BRIEF)


def spoken(keeps: bool = True) -> dict[str, Any]:
    """What a session says of itself in its registry entry and its snapshot; `keeps`: it keeps its messages."""
    return {"protocol": VERSION,
            "capabilities": [c for c in CAPABILITIES if keeps or c not in _WITH_KEPT]}


def unknown(what: str, kind: Any) -> str:
    """Why a request or report of a type that isn't in these lists isn't handled."""
    return f"unknown {what} type: {str(kind)[:80]!r} (this session speaks protocol {VERSION})"
