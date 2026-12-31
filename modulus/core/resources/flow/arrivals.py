# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a step receives (the flow's input, other steps' outputs and errors), and how a node or an agent is told it."""

import json
from dataclasses import dataclass
from typing import Any

INPUT = "@input"


@dataclass
class Arrival:
    """Something a step receives: the flow's input, another step's output, or another step's error."""
    source: str
    text: str
    error: bool = False


def plain_text(body: Any) -> str:
    """A request in plain words: a lone field's value rather than its JSON."""
    if isinstance(body, str):
        return body
    if isinstance(body, dict) and len(body) == 1 and isinstance(next(iter(body.values())), str):
        return next(iter(body.values()))
    return json.dumps(body)


def node_input(inbox: list[Arrival]) -> str:
    """A node's input: what arrived, or each arrival under its sender's name when several did."""
    if len(inbox) == 1:
        return inbox[0].text
    return "\n\n".join(f"## {'Error from' if a.error else 'From'} {a.source}\n\n{a.text}"
                       if a.source != INPUT else f"## Request\n\n{a.text}" for a in inbox)


def feedback(inbox: list[Arrival]) -> str:
    """What an agent carrying on its conversation is sent: what came back since its last answer."""
    parts = [f"## {'Error from' if a.error else 'From'} {a.source}\n\n{a.text}" for a in inbox
             if a.source != INPUT and (a.error or a.text.strip())]
    return "\n\n".join(parts) or "Carry on."


def compose(input_text: str, inbox: list[Arrival], previous: str | None) -> str:
    """What a step's agent is sent: the request alone, or the request with what led here."""
    # A step that answered with nothing (a router that only picked a route) adds nothing
    inbox = [a for a in inbox if a.source == INPUT or a.error or a.text.strip()]
    if previous is None and all(a.source == INPUT for a in inbox):
        return input_text
    parts = [f"## Request\n\n{input_text}"]
    if previous is not None:
        parts.append(f"## Your previous answer\n\n{previous}")
    for arrival in inbox:
        if arrival.source != INPUT:
            parts.append(f"## {'Error from' if arrival.error else 'From'} {arrival.source}\n\n{arrival.text}")
    return "\n\n".join(parts)
