# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
/usage: how much of each provider's plan is used, then what this chat has used itself (as /cost says it).

Providers say what their limits are (Provider.plan_usage), which may take seconds: the chat's own screen is never the
one that waits.
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from rich.text import Text

from modulus.core.resources.provider import Provider
from modulus.core.resources.provider.provider import PlanLimit, PlanUsage
from modulus.core.resources.runtime.dashboard.inspector import _iter_deployment_agents
from modulus.core.resources.runtime.terminal.formatting import ACCENT, clip, duration

BAR = 20
# Limits seen longer ago than this say how old they are (seconds)
FRESH = 10


def providers_in_use(deployment: Any) -> list[Provider]:
    """One provider of each account the deployment's agents use, those of agents that are tools of others included."""
    found: dict[Any, Provider] = {}
    seen: set[int] = set()
    waiting = [agent for _, agent in _iter_deployment_agents(deployment)]
    while waiting:
        agent = waiting.pop(0)
        if agent is None or id(agent) in seen:
            continue
        seen.add(id(agent))
        provider = getattr(getattr(agent, "llm", None), "provider", None)
        if isinstance(provider, Provider):
            found.setdefault(provider.account(), provider)
        tools = getattr(agent, "tools", None)
        waiting += [getattr(tool, "agent", None) for tool in (tools.values() if isinstance(tools, dict) else ())]
    return list(found.values())


def _ask(provider: Provider) -> PlanUsage:
    try:
        return provider.plan_usage()
    except Exception as e:
        return PlanUsage(reason=f"its plan limits couldn't be read ({type(e).__name__})")


def _resets(at: float, now: float) -> str:
    """When a limit starts over, in local time, with the day unless it's today."""
    when, today = time.localtime(at), time.localtime(now)
    return time.strftime("%H:%M" if when[:3] == today[:3] else "%a %b %d %H:%M", when)


def limit_lines(limit: PlanLimit, width: int, now: float) -> list[Text]:
    """A limit as its name, then a bar with the percentage, the reset time and, when it isn't new, its age."""
    size = min(BAR, max(5, width - 60))
    filled = min(size, round(size * limit.percent / 100))
    line = Text.assemble("    ", ("█" * filled, ACCENT), ("░" * (size - filled), "dim"),
                         (f" {limit.percent:3.0f}% used", "bold"))
    if limit.resets_at is not None:
        line.append(f" · resets {_resets(limit.resets_at, now)}", style="dim")
    if now - limit.seen_at > FRESH:
        line.append(f" · as of {duration(now - limit.seen_at)} ago", style="dim")
    return [Text("    " + clip(limit.name, max(width - 4, 10))), line]


def _show(chat: Any, out: Any) -> None:
    providers = providers_in_use(chat.deployment)
    if providers:
        with ThreadPoolExecutor(max_workers=len(providers)) as pool:
            answers = list(pool.map(_ask, providers))
        now = time.time()
        for provider, usage in zip(providers, answers, strict=True):
            if not usage.limits:
                out.print(Text.assemble((f"  {provider.title()}", "bold"), (f": {usage.reason}", "dim")))
                continue
            out.print(Text(f"  {provider.title()}", style="bold"))
            for limit in usage.limits:
                for line in limit_lines(limit, out.width, now):
                    out.print(line)
            if usage.reason:
                out.print(Text(f"    From earlier requests; asked now: {usage.reason}", style="dim"))
        out.print()
    chat.print_cost(out)
    out.print()


def print_usage(chat: Any, task: Any = None) -> None:
    """Show the limits and totals: at once for a program that waits for the output, else as soon as they're known."""
    if chat._sent_by_program():
        _show(chat, chat.console)
        return
    out = chat._task_console(task)
    if getattr(chat, "_textual_app", None) is None and getattr(chat, "_active_activity", None) is None:
        _show(chat, out)
        return
    # Typed during a request, this runs on the thread that draws the screen and reads the keys
    threading.Thread(target=_show, args=(chat, out), name="modulus-usage", daemon=True).start()
