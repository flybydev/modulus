# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Runs a flow: agents wired into a graph, with branches, joins and loops.

Steps with `next` pass their output to every step listed. Steps with `routes` pass it to exactly
one: a route whose `contains`/`regex` matches the output, else the one the agent picked by ending
its reply with "ROUTE: <label>", else a fallback. A route to "@exit" ends the flow.

Edges that lead back to a step that's still upstream (found by a depth-first walk from the start
steps) are loops; each may be followed at most max_rounds - 1 times. The other edges form a DAG,
and a step only runs once no other pending step can still reach it through them, so a step that
several branches lead to waits for all of them.
"""
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from modulus.core.models.flow import EXIT, FlowConfig, RouteConfig, StepConfig
from modulus.core.resources.agent import Agent

MAX_STEP_RUNS = 200
INPUT = "@input"
# "ROUTE: approved", also inside the Markdown models like to add (**ROUTE: approved**, `ROUTE: approved`)
ROUTE_LINE = re.compile(r"^[\s>*_`#-]*ROUTE\s*:\s*[*_`\"']*([A-Za-z0-9_-]+)[*_`\"'.]*\s*$", re.IGNORECASE | re.MULTILINE)


@dataclass
class FlowResult:
    output: str
    trace: List[Dict[str, Any]] = field(default_factory=list)


def starts_of(flow: FlowConfig) -> List[str]:
    """The steps the flow's input goes to: `start`, or every step nothing points to."""
    if flow.start:
        return list(flow.start)
    targets = {t for s in flow.steps.values() for t in edge_targets(s)}
    return [name for name in flow.steps if name not in targets]


def edge_targets(step: StepConfig) -> List[str]:
    """Steps this one can pass its output to (not @exit), in file order."""
    names = list(step.next) + [r.to for r in step.routes]
    return [n for n in dict.fromkeys(names) if n != EXIT]


def back_edges(flow: FlowConfig, starts: List[str]) -> Set[Tuple[str, str]]:
    """Edges (from, to) that close a loop: they lead to a step still on the depth-first path."""
    found: Set[Tuple[str, str]] = set()
    done: Set[str] = set()
    on_path: Set[str] = set()

    def visit(name: str) -> None:
        on_path.add(name)
        for target in edge_targets(flow.steps[name]):
            if target not in flow.steps:
                continue
            if target in on_path:
                found.add((name, target))
            elif target not in done:
                visit(target)
        on_path.discard(name)
        done.add(name)

    for name in [*starts, *flow.steps]:
        if name in flow.steps and name not in done:
            visit(name)
    return found


def forward_reach(flow: FlowConfig, loops: Set[Tuple[str, str]]) -> Dict[str, Set[str]]:
    """For each step, the steps it can reach without following a loop edge."""
    reach: Dict[str, Set[str]] = {}

    def visit(name: str) -> Set[str]:
        if name in reach:
            return reach[name]
        reach[name] = set()
        result: Set[str] = set()
        for target in edge_targets(flow.steps[name]):
            if target in flow.steps and (name, target) not in loops:
                result |= {target} | visit(target)
        reach[name] = result
        return result

    for name in flow.steps:
        visit(name)
    return reach


def route_prompt(routes: List[RouteConfig]) -> Optional[str]:
    """Instructions for picking a route, if any route is up to the agent."""
    choices = [r for r in routes if r.when]
    if not choices:
        return None
    lines = "\n".join(f"- {r.label}: {r.when}" for r in choices)
    return ("## What happens next\n\n"
            "After your answer, decide what should happen next. End your reply with one final line in "
            "exactly this form:\n\nROUTE: <label>\n\nwhere <label> is one of:\n" + lines)


def pick_route(routes: List[RouteConfig], reply: str) -> Tuple[RouteConfig, str, str]:
    """
    Returns the route taken, the reply without its ROUTE line, and how the route was chosen
    ("matched", "agent" or "fallback").
    """
    chosen = [m.group(1) for m in ROUTE_LINE.finditer(reply)]
    output = ROUTE_LINE.sub("", reply).strip() if chosen else reply.strip()

    for route in routes:
        if route.contains and route.contains.lower() in output.lower():
            return route, output, "matched"
        if route.regex and re.search(route.regex, output, re.IGNORECASE):
            return route, output, "matched"

    if chosen:
        by_label = {r.label.lower(): r for r in routes}
        route = by_label.get(chosen[-1].lower())
        if route is not None:
            return route, output, "agent"

    open_routes = [r for r in routes if not r.deterministic]
    return (open_routes or routes)[0], output, "fallback"


class Flow:
    def __init__(self, config: FlowConfig, agents: Dict[str, Agent]):
        """`agents` maps the agent names the steps use to built agents."""
        self.name = config.name
        self.config = config
        self.agents = agents
        self.starts = starts_of(config)
        self.loops = back_edges(config, self.starts)
        self.reach = forward_reach(config, self.loops)
        order = self._topological_order()
        self.rank = {name: i for i, name in enumerate(order)}

    def _topological_order(self) -> List[str]:
        """Steps ordered so each comes after the steps that lead to it (loop edges aside)."""
        order: List[str] = []
        seen: Set[str] = set()

        def visit(name: str) -> None:
            if name in seen:
                return
            seen.add(name)
            # Visited back to front, so that after the final reversal siblings keep their file order
            for target in reversed(edge_targets(self.config.steps[name])):
                if target in self.config.steps and (name, target) not in self.loops:
                    visit(target)
            order.append(name)

        for name in reversed([*self.starts, *self.config.steps]):
            visit(name)
        return list(reversed(order))

    def agent_names(self) -> List[str]:
        return list(dict.fromkeys(step.agent for step in self.config.steps.values()))

    def run(self, input_text: str, session_id: Optional[str] = None, query: Optional[str] = None,
            on_event: Optional[Callable[[Dict[str, Any]], None]] = None) -> FlowResult:
        """
        Run the flow on `input_text`. `on_event` is called as it goes: {"event": "step"} when a
        step's agent starts, "tool" when it calls a tool, and "step_done" with where its answer went.
        """
        query = query if query is not None else input_text
        emit = on_event or (lambda event: None)
        if not self.starts:
            what = "has no steps: add an agent to it" if not self.config.steps else "has no start step"
            raise ValueError(f"Flow '{self.name}' {what} (flows/{self.name}.toml)")
        pending: Dict[str, List[Tuple[str, str]]] = {name: [(INPUT, input_text)] for name in self.starts}
        last_output: Dict[str, str] = {}
        runs: Dict[str, int] = {}
        loop_counts: Dict[Tuple[str, str], int] = {}
        results: List[Tuple[str, str]] = []
        trace: List[Dict[str, Any]] = []
        # Each step's latest run, saved to its agent's memory when the flow ends
        final: Dict[str, Tuple[Agent, str, bool, list, Dict[str, Any]]] = {}

        for _ in range(MAX_STEP_RUNS):
            if not pending:
                break
            name = self._next_ready(pending)
            inbox = pending.pop(name)
            step = self.config.steps[name]
            agent = self.agents[step.agent]

            message = self._compose(input_text, inbox, last_output.get(name))
            started = time.monotonic()
            where = {"flow": self.name, "step": name, "agent": agent.name, "round": runs.get(name, 0) + 1}
            emit({"event": "step", **where, "from": [source for source, _ in inbox if source != INPUT]})
            # Only when someone is watching: it also makes the agent stream its reply
            agent.on_event = (lambda event: emit({**event, **where})) if on_event else None
            try:
                reply = agent.message(message, injected_prompt=route_prompt(step.routes),
                                      session_id=session_id, query=query, save=False)
            finally:
                agent.on_event = None
            runs[name] = runs.get(name, 0) + 1

            entry: Dict[str, Any] = {
                "step": name, "agent": agent.name, "model": agent.llm.get_model(), "round": runs[name],
                "tool_calls": [{"name": r.name, "arguments": r.arguments, "result": r.result, "is_error": r.is_error}
                               for r in agent.last_tool_calls],
                "memory": [vars(e) for e in agent.last_memory_events],
                "route": None, "next": [], "dropped": [], "exit": False,
            }

            if step.routes:
                route, output, how = pick_route(step.routes, reply)
                entry["route"] = {"label": route.label, "to": route.to, "how": how}
                targets = [route.to]
            else:
                output = reply.strip()
                targets = list(step.next)
            last_output[name] = output
            entry["output"] = output
            if agent.last_thinking:
                entry["thinking"] = "\n\n".join(agent.last_thinking)
            if agent.last_stop_reason == "max_tokens":
                # Reasoning models spend max_tokens on thinking too, and can run out before answering
                entry["truncated"] = True
            entry["elapsed"] = round(time.monotonic() - started, 3)
            trace.append(entry)
            final[name] = (agent, output, agent.last_answered, list(agent.last_tool_calls), entry)

            if EXIT in targets:
                entry["exit"] = True
                emit({"event": "step_done", **where, "elapsed": entry["elapsed"], "route": entry["route"],
                      "next": [], "dropped": [], "exit": True})
                self._save(final, query, session_id)
                return FlowResult(output, trace)

            delivered = []
            for target in targets:
                if target not in self.config.steps:
                    continue
                if (name, target) in self.loops:
                    count = loop_counts.get((name, target), 0)
                    if count + 1 >= self.config.max_rounds:
                        entry["dropped"].append(target)
                        continue
                    loop_counts[(name, target)] = count + 1
                pending.setdefault(target, []).append((name, output))
                delivered.append(target)
            entry["next"] = delivered
            emit({"event": "step_done", **where, "elapsed": entry["elapsed"], "route": entry["route"],
                  "next": delivered, "dropped": entry["dropped"], "exit": False})

            if not delivered:
                results.append((name, output))
        else:
            trace.append({"step": None, "error": f"stopped after {MAX_STEP_RUNS} steps"})

        self._save(final, query, session_id)
        if not results:
            return FlowResult(trace[-1].get("output", "") if trace else "", trace)
        if len(results) == 1:
            return FlowResult(results[0][1], trace)
        return FlowResult("\n\n".join(f"## {name}\n\n{text}" for name, text in results), trace)

    @staticmethod
    def _save(final, query: str, session_id: Optional[str]) -> None:
        """Save each step's final answer, so rounds of a loop don't each become a memory."""
        for agent, output, answered, tool_calls, entry in final.values():
            if agent.memories:
                entry["memory"] += [vars(e) for e in agent.save(query, output, session_id, answered, tool_calls)]

    def _next_ready(self, pending: Dict[str, List[Tuple[str, str]]]) -> str:
        """The first pending step (in topological order) that no other pending step can still reach."""
        candidates = sorted(pending, key=lambda n: self.rank.get(n, 0))
        for name in candidates:
            if not any(name in self.reach.get(other, ()) for other in pending if other != name):
                return name
        return candidates[0]

    @staticmethod
    def _compose(input_text: str, inbox: List[Tuple[str, str]], previous: Optional[str]) -> str:
        """What a step's agent is sent: the request alone, or the request with what led here."""
        if previous is None and len(inbox) == 1 and inbox[0][0] == INPUT:
            return input_text
        parts = [f"## Request\n\n{input_text}"]
        if previous is not None:
            parts.append(f"## Your previous answer\n\n{previous}")
        for source, text in inbox:
            if source != INPUT:
                parts.append(f"## From {source}\n\n{text}")
        return "\n\n".join(parts)


def plain_text(body: Any) -> str:
    """A request in plain words: a lone field's value rather than its JSON."""
    if isinstance(body, str):
        return body
    if isinstance(body, dict) and len(body) == 1 and isinstance(next(iter(body.values())), str):
        return next(iter(body.values()))
    return json.dumps(body)
