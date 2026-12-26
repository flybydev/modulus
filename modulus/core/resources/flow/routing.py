# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import re
from collections.abc import Collection

from modulus.core.models.flow import RouteConfig
from modulus.core.resources.flow.graph import condition_holds

# "ROUTE: approved", also inside the Markdown models like to add (**ROUTE: approved**, `ROUTE: approved`)
ROUTE_LINE = re.compile(r"^[\s>*_`#-]*ROUTE\s*:\s*[*_`\"']*([A-Za-z0-9_-]+)[*_`\"'.]*\s*$", re.IGNORECASE | re.MULTILINE)


def route_prompt(routes: list[RouteConfig]) -> str | None:
    """Instructions for picking a route, if any route is up to the agent."""
    choices = [r for r in routes if r.when]
    if not choices:
        return None
    lines = "\n".join(f"- {r.label}: {r.when}" for r in choices)
    return ("## What happens next\n\n"
            "After your answer, decide what should happen next. End your reply with one final line in "
            "exactly this form:\n\nROUTE: <label>\n\nwhere <label> is one of:\n" + lines)


def pick_route(routes: list[RouteConfig], reply: str, called: Collection[str] = ()) -> tuple[RouteConfig, str, str]:
    """
    Returns the route taken, the reply without its ROUTE line, and how the route was chosen
    ("matched", "agent" or "fallback"). `called` is as for condition_holds.
    """
    chosen = [m.group(1) for m in ROUTE_LINE.finditer(reply)]
    output = ROUTE_LINE.sub("", reply).strip() if chosen else reply.strip()

    for route in routes:
        if route.condition is not None and condition_holds(route.condition, output, called):
            return route, output, "matched"

    if chosen:
        by_label = {r.label.lower(): r for r in routes}
        route = by_label.get(chosen[-1].lower())
        if route is not None:
            return route, output, "agent"

    open_routes = [r for r in routes if not r.deterministic]
    return (open_routes or routes)[0], output, "fallback"
