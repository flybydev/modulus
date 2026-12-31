# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from modulus.core.build import ollama_servers
from modulus.core.models.flow import EXIT
from modulus.core.nodes import load_node_types
from modulus.core.nodes.text import check_template
from modulus.core.parser import NAME_PATTERN
from modulus.core.project import CHAT_REPLIES, Project, relative_path
from modulus.core.resources.agent.structured import load_schema
from modulus.core.resources.flow import edge_targets, starts_of
from modulus.core.resources.llm.prices import price_for
from modulus.core.serving.polling import problems as polling_problems
from modulus.core.state.store import BACKENDS
from modulus.core.verify.agents import verify_agent_file, verify_agent_tools, verify_hooks, verify_skills
from modulus.core.verify.approvals import verify_permissions
from modulus.core.verify.resources import function_problem, one_of, positive_number, unresolved


def _calls_tool(blocks, tool: str) -> tuple[bool, list[str]]:
    """Whether an agent's model can call a tool by this name, and the names it's known to have (not an MCP server's)."""
    from modulus.core.resources.mcp import tool_name

    agent = blocks["agent"]
    names, servers = [], []
    for name in agent.tools:
        block = blocks.get("tool", {}).get(name)
        if block is None:
            names.append(name)      # verify_agent says it's missing
        elif block.type == "notes":
            names += ["read_note", "save_note", "delete_note"]
        elif block.type == "mcp" and isinstance(block.params.get("tools"), list):
            names += [tool_name(name, str(t)) for t in block.params["tools"]]
        elif block.type == "mcp":
            # Which tools the server has is known only once it runs
            servers.append(tool_name(name, ""))
        else:
            names.append(name)
    names += ["load_tools"] if agent.params.get("deferred_tools") else []
    names += ["load_skill"] if agent.params.get("skills") else []
    return tool in names or any(tool.startswith(s) for s in servers), names


def verify_condition(condition, where: str, step, project: Project) -> Iterator[str]:
    if condition.regex:
        try:
            re.compile(condition.regex)
        except re.error as e:
            yield f"{where} has an invalid regex: {e}"
    op = condition.op or ("==" if condition.value is not None else "exists")
    if condition.json is not None and op in (">", ">=", "<", "<=") and (
            isinstance(condition.value, bool) or not isinstance(condition.value, (int, float))):
        yield f"{where} compares {condition.json} {op} with something that isn't a number"
    if condition.json is not None and op == "in" and not isinstance(condition.value, list):
        yield f"{where} uses op = \"in\", so 'value' should be a list"
    if condition.function is not None:
        problem = function_problem(condition.function)
        if problem:
            yield f"{where}: 'function' {problem}"
    if condition.tool is not None and not step.is_agent:
        yield f"{where} tests for a call to tool '{condition.tool}', but only an agent node calls tools"
    elif condition.tool is not None and "agent" in project.agents.get(step.agent, {}):
        known, names = _calls_tool(project.agents[step.agent], condition.tool)
        if not known:
            yield (f"{where} tests for a call to tool '{condition.tool}', which agent '{step.agent}' doesn't have: "
                   f"add it to the agent's tools{one_of(names)}")


def flow_path(start: str, target: str, project: Project, seen=None) -> list[str]:
    """The flows from `start` to `target` through flow steps, or [] if its flow steps never get there."""
    if start == target:
        return [start]
    seen = (seen or set()) | {start}
    flow = project.flows.get(start)
    for step in flow.steps.values() if flow else []:
        if step.is_flow and step.flow not in seen:
            rest = flow_path(step.flow, target, project, seen)
            if rest:
                return [start] + rest
    return []


def node_kind(step, node_types) -> str | None:
    """A flow node's node type kind ("step", "trigger" or "reply"), or None for agents, flows and unknown types."""
    if step.is_agent or step.is_flow:
        return None
    nt = node_types.get(step.type)
    return nt.kind if nt is not None else None


def triggers_of(flow, node_types) -> list[str]:
    """The flow's trigger nodes, in file order: where its work comes in."""
    return [name for name, step in flow.steps.items() if node_kind(step, node_types) == "trigger"]


def _takes_over_terminal(step, node_types) -> bool:
    nt = node_types.get(step.type)
    try:
        return nt is not None and nt.has_callable("run")
    except Exception:
        return False   # reported with the node type's own problems


def _serves_http(step, node_types) -> bool:
    nt = node_types.get(step.type)
    try:
        return nt is not None and nt.has_callable("routes")
    except Exception:
        return False


def _verify_polled(step, project: Project, node_types) -> Iterator[str]:
    """The settings every polled trigger takes, with its type's defaults and references filled in."""
    nt = node_types.get(step.type)
    try:
        if nt is None or not nt.has_callable("poll"):
            return
    except Exception:
        return   # reported with the node type's own problems
    yield from polling_problems({key: project.resolve(value) for key, value in {**nt.defaults(), **step.params}.items()})


def _check_flow(flow, step, project: Project, node_type) -> list[str]:
    """What a node type's own check_flow() says about the flow a node of it is in. One that raises is a problem too."""
    try:
        check = getattr(node_type.module(), "check_flow", None)
    except Exception:
        return []   # reported with the node type's own problems
    if not callable(check):
        return []
    try:
        problems: Any = check(node_type.resolve_config(step.params, project.vars.values), flow, project)
        return [str(p) for p in problems or []]
    except Exception as e:
        return [f"couldn't be checked: check_flow() raised {type(e).__name__}: {' '.join(str(e).split())}"]


def verify_flow_step(flow, step, project: Project, node_types=None) -> Iterator[str]:
    if step.flow not in project.flows:
        yield (f"runs flow '{step.flow}', which doesn't exist yet (flows/{step.flow}.toml): create it"
               f"{one_of(n for n in project.flows if n != flow.name)}")
        return
    circle = flow_path(step.flow, flow.name, project)
    if circle:
        yield f"runs flow '{step.flow}', which leads back here ({' → '.join([flow.name] + circle)}), so it would never end"
    if node_types is not None:
        triggers = triggers_of(project.flows[step.flow], node_types)
        if triggers:
            yield (f"runs flow '{step.flow}', which has triggers ({', '.join(triggers)}), so it can't run as a "
                   f"node: move the work into a flow without triggers")
    template = step.params.get("input")
    if template is not None:
        problem = check_template(str(template))
        if problem:
            yield f"has a problem in its 'input' template: {problem}"
    workspace = step.params.get("workspace")
    if workspace is not None:
        if not isinstance(workspace, str) or not workspace.strip():
            yield "has invalid 'workspace': expected a folder path"
        else:
            extra = project.pack_vars.get(flow.name.split(".", 1)[0]) if "." in flow.name else None
            resolved = project.resolve(workspace, extra_vars=extra)
            if not resolved or resolved.startswith("@var:") or resolved.startswith("@env:"):
                yield f"has workspace '{workspace}', which couldn't be resolved to a folder"
            else:
                path = Path(resolved).expanduser()
                if not path.is_absolute():
                    path = (project.root / path).resolve()
                if not path.is_dir():
                    yield f"has workspace '{resolved}', which isn't an existing folder"
    for key in step.params:
        if key not in ("input", "workspace", "title"):
            yield f"has '{key}', which a flow node doesn't take (it takes 'flow', 'input', 'title' and 'workspace')"


def _verify_service_settings(flow) -> Iterator[str]:
    """[flow] settings for running a flow's triggers."""
    params = flow.params
    if "sweep_every" in params and not positive_number(params["sweep_every"]):
        yield "invalid 'sweep_every': expected how often to look for runs to resume, in seconds, like 30"
    if "one_at_a_time" in params and not isinstance(params["one_at_a_time"], bool):
        yield "invalid 'one_at_a_time': expected true or false"
    if "host" in params and (not isinstance(params["host"], str) or not params["host"]):
        yield "invalid 'host': expected the address to listen on, like \"0.0.0.0\""
    keep = params.get("keep_runs")
    if "keep_runs" in params and (isinstance(keep, bool) or not isinstance(keep, int) or keep < 0):
        yield "invalid 'keep_runs': expected how many finished runs to keep, like 200 (0: none)"


def _verify_edges(flow, step, where: str, project: Project) -> Iterator[str]:
    """Problems with the nodes a step's `next` leads to, and with the conditions on the way."""
    targets = set()
    for edge in step.next:
        if edge.to == EXIT:
            yield f"{where}: leave 'next' empty to finish the flow there (\"@exit\" is for routes)"
        elif edge.to not in flow.steps:
            yield f"{where} leads to node '{edge.to}', which doesn't exist: add a [node.{edge.to}] block{one_of(flow.steps)}"
        elif edge.to in targets:
            yield f"{where} leads to '{edge.to}' twice; combine the conditions, or use one edge"
        targets.add(edge.to)
        if edge.condition is not None:
            yield from verify_condition(edge.condition, f"{where} edge to '{edge.to}'", step, project)
    if any(e.otherwise for e in step.next) and not any(e.conditional for e in step.next):
        yield f"{where} has an 'else' edge but no conditional ('if') edges for it to be the alternative to"


def _verify_routes(flow, step, where: str, project: Project) -> Iterator[str]:
    """Problems with the routes a step chooses between: their labels, where they lead and how one is chosen."""
    labels = set()
    for route in step.routes:
        if not NAME_PATTERN.match(route.label):
            yield f"{where} has a route with an invalid label '{route.label}' (letters, digits, - and _ only)"
        elif route.label.lower() in labels:
            yield f"{where} has two routes labelled '{route.label}'"
        labels.add(route.label.lower())
        if route.to != EXIT and route.to not in flow.steps:
            yield (f"{where} route '{route.label}' leads to node '{route.to}', which doesn't exist: add a "
                   f"[node.{route.to}] block, or lead to \"@exit\" to end the flow{one_of(flow.steps)}")
        if route.condition is not None:
            yield from verify_condition(route.condition, f"{where} route '{route.label}'", step, project)
        if not step.is_agent and route.when and route.condition is None:
            yield (f"{where} route '{route.label}' is chosen by 'when', but a {step.type} node has no agent "
                   f"to choose: give it a condition (if, contains or regex)")
    if len(step.routes) == 1:
        yield f"{where} has a single route: add another to choose between, or use 'next'"


def _reachable(flow, starts: list[str]) -> set[str]:
    """The nodes a run can come to from these, themselves included."""
    reached, todo = set(starts), list(starts)
    while todo:
        for target in edge_targets(flow.steps[todo.pop()]):
            if target in flow.steps and target not in reached:
                reached.add(target)
                todo.append(target)
    return reached


def verify_flow(flow, project: Project, node_types=None) -> Iterator[str]:
    if not flow.steps:
        yield "The flow has no nodes yet: add an agent"
        return
    node_types = node_types if node_types is not None else load_node_types(project.root)

    if flow.max_rounds < 1:
        yield "max_rounds must be at least 1"
    if not positive_number(flow.params.get("max_cost")):
        yield "invalid 'max_cost': expected the most one run may cost, in dollars, like 2.00"
    if flow.on_max_rounds is not None and flow.on_max_rounds not in flow.steps:
        yield f"on_max_rounds names node '{flow.on_max_rounds}', which doesn't exist{one_of(flow.steps)}"
    yield from _verify_service_settings(flow)

    triggers = triggers_of(flow, node_types)
    for name, step in flow.steps.items():
        where = f"Node '{name}'"
        kind = node_kind(step, node_types)
        if (step.is_agent or step.is_flow) and step.params.get("title") is not None and step.title is None:
            yield (f"{where} has invalid 'title': expected the name people see for it, as text"
                   + (" (only a node that runs a flow can have \"\")" if step.is_agent else ""))
        if step.is_agent:
            if not isinstance(step.params.get("previous_answer", True), bool):
                yield f"{where} has invalid 'previous_answer': true (the default) or false"
            if step.params.get("output_schema"):
                try:
                    load_schema(step.params["output_schema"], project.root)
                except ValueError as e:
                    yield f"{where}: {e}"
            if step.agent not in project.agents:
                yield (f"{where} uses agent '{step.agent}', which doesn't exist yet (agents/{step.agent}.toml): "
                       f"create it{one_of(project.agents)}")
        elif step.is_flow:
            yield from (f"{where} {p}" for p in verify_flow_step(flow, step, project, node_types))
        elif (node_type := node_types.get(step.type)) is None:
            yield (f"{where} has type '{step.type}', which isn't a node type "
                   f"(available: agent, flow, {', '.join(sorted(node_types.types))})")
        else:
            yield from (f"{where} ({step.type}) {p}" for p in node_type.check(step.params))
            yield from (f"{where} ({step.type}) {p}" for p in _check_flow(flow, step, project, node_type))
        if step.next and step.routes:
            yield f"{where} has both 'next' and 'routes': use routes alone to choose between paths"
        if kind == "trigger" and not step.next and not step.routes:
            yield f"{where} is a trigger with nowhere to go: set next"
        if kind == "trigger":
            yield from (f"{where} ({step.type}) {p}" for p in _verify_polled(step, project, node_types))
        if kind == "trigger" and step.params.get("port") is None and _serves_http(step, node_types):
            yield f"{where} serves HTTP: set port, the port its server listens on (triggers with the same port share one)"
        if kind == "reply" and (step.next or step.routes):
            yield f"{where} is a reply, which ends its path: remove its next/routes"
        for target in edge_targets(step):
            if target in triggers:
                yield (f"{where} leads to trigger '{target}': work only comes into a flow through a trigger, "
                       f"so nothing can lead to one")
        yield from _verify_edges(flow, step, where, project)
        yield from _verify_routes(flow, step, where, project)
        if step.on_error is not None:
            if step.on_error == name:
                yield f"{where} sends its errors to itself; use 'retries' to try it again"
            elif step.on_error != EXIT and step.on_error not in flow.steps:
                yield f"{where} sends errors to node '{step.on_error}', which doesn't exist"
        if step.timeout is not None and step.timeout <= 0:
            yield f"{where} has timeout {step.timeout:g}; leave it out for no limit"
        if step.lock is not None and not NAME_PATTERN.match(step.lock):
            yield f"{where} has invalid lock '{step.lock}': use letters, digits, '-' and '_' only"
        if step.lock_ttl <= 0:
            yield f"{where} has invalid lock_ttl {step.lock_ttl:g}: expected a positive number of seconds"

    # A chat (terminal, chat page, API request) waits for its answer: a reply of its pack must be reachable
    for name in triggers:
        wanted = CHAT_REPLIES.get(flow.steps[name].type)
        if wanted is None:
            continue
        if not any(flow.steps[n].type == wanted for n in _reachable(flow, [name])):
            yield (f"Node '{name}' is a chat waiting for an answer, but no {wanted} node can be reached from it: "
                   f"add one where its answer is ready")
    if flow.on_max_rounds in triggers:
        yield (f"on_max_rounds leads to trigger '{flow.on_max_rounds}': work only comes into a flow through a "
               f"trigger, so nothing can lead to one")
    terminal = [name for name in triggers if _takes_over_terminal(flow.steps[name], node_types)]
    if len(terminal) > 1:
        yield (f"Nodes {', '.join(repr(n) for n in terminal)} are all triggers that take over the terminal; "
               f"a flow can only have one")

    for name in flow.start:
        if name not in flow.steps:
            yield f"start names node '{name}', which doesn't exist"
    if triggers and flow.start:
        yield (f"start is set, but a flow with triggers starts at its triggers ({', '.join(triggers)}): "
               f"remove start")

    starts = triggers or [s for s in starts_of(flow) if s in flow.steps]
    if not starts:
        yield "Every node has another leading into it, so the flow can't tell where to begin: set 'start'"
        return

    # The on_max_rounds node is reached when a loop runs out of rounds
    if flow.on_max_rounds is not None and flow.on_max_rounds in flow.steps:
        starts = [*starts, flow.on_max_rounds]
    reached = _reachable(flow, starts)
    for name in flow.steps:
        if name not in reached:
            yield f"Node '{name}' is never reached from the start"


def _budgeted_agents(project: Project) -> set[str]:
    """Agents whose calls count toward a [budget] or a flow's max_cost."""
    if project.vars.budget:
        return set(project.agents)
    flows_to_walk = [name for name, flow in project.flows.items() if flow.params.get("max_cost") is not None]
    seen_flows: set[str] = set()
    agents: set[str] = set()
    while flows_to_walk:
        fname = flows_to_walk.pop()
        if fname in seen_flows or fname not in project.flows:
            continue
        seen_flows.add(fname)
        for step in project.flows[fname].steps.values():
            if step.agent and step.agent in project.agents:
                agents.add(step.agent)
            if step.flow and step.flow not in seen_flows:
                flows_to_walk.append(step.flow)
    # Also include sub-agents invoked via agent tools from those agents
    queue = list(agents)
    while queue:
        aname = queue.pop()
        for tool in project.agents[aname].get("tool", {}).values():
            target = tool.params.get("agent") if tool.type == "agent" else None
            if isinstance(target, str) and target in project.agents and target not in agents:
                agents.add(target)
                queue.append(target)
    return agents


def _verify_budget(budget: dict[str, Any]) -> Iterator[str]:
    for key in budget:
        if key not in ("monthly", "warn_at"):
            yield f"modulus.toml: [budget] has unknown key '{key}'; allowed keys are monthly and warn_at"
    if "monthly" not in budget:
        yield "modulus.toml: [budget] is missing 'monthly'; set monthly to a positive number of dollars (e.g. monthly = 50.0)"
    else:
        monthly = budget["monthly"]
        if not isinstance(monthly, (int, float)) or isinstance(monthly, bool) or monthly <= 0:
            yield "modulus.toml: [budget] monthly must be a positive number of dollars (e.g. monthly = 50.0)"
    if "warn_at" in budget:
        warn_at = budget["warn_at"]
        if not isinstance(warn_at, (int, float)) or isinstance(warn_at, bool) or not (0 < warn_at < 1):
            yield "modulus.toml: [budget] warn_at must be a fraction between 0 and 1 (e.g. warn_at = 0.8)"


def _verify_node_type(nt, project: Project) -> Iterator[str]:
    """Problems with a node type's code: that it loads, and has the functions its kind is called with."""
    if not nt.builtin and (cause := nt.load_error()):
        file = os.path.relpath(nt.folder / nt.entry.split(":", 1)[0], project.root)
        yield f"{file}: node type '{nt.name}' {cause}"
        return
    where = f"nodes/{nt.name}/node.py"
    try:
        if nt.kind == "trigger" and not any(nt.has_callable(n) for n in ("routes", "run", "due", "poll")):
            yield f"{where}: trigger node type '{nt.name}' has none of routes(), run(), due() or poll()"
        elif nt.kind == "trigger" and nt.has_callable("poll") and (
                others := [n for n in ("routes", "run", "due") if nt.has_callable(n)]):
            yield (f"{where}: trigger node type '{nt.name}' defines poll() and "
                   f"{', '.join(f'{n}()' for n in others)}: a polled trigger has only poll(), so make them "
                   f"two node types")
        elif nt.kind == "reply" and not nt.has_callable("send"):
            yield f"{where}: reply node type '{nt.name}' has no send() function"
        elif nt.kind == "reply" and not nt.builtin:
            hooks = [h for h in ("ask", "progress", "failed", "notify") if nt.has_callable(h)]
            if hooks:
                yield (f"{where}: reply node type '{nt.name}' defines {', '.join(f'{h}()' for h in hooks)}, "
                       f"which only a trigger's module gets called with: move them to the "
                       f"trigger that starts the runs")
    except Exception as e:
        yield f"{where}: {e}"


def _verify_prices(project: Project) -> Iterator[str]:
    """
    One line per model without a price, with the agents that use it: the same model across eight agents is one thing
    to fix. A model on the person's own server (Ollama, vLLM) is free, which is just what budgets count it as.
    """
    unpriced: dict[str, list[str]] = {}
    for name in sorted(_budgeted_agents(project)):
        blocks = project.agents[name]
        for llm_cfg in blocks.get("llm", {}).values():
            model = llm_cfg.model
            if not model or unresolved(model) or name in unpriced.get(model, []):
                continue
            provider = blocks.get("provider", {}).get(getattr(llm_cfg, "provider", ""))
            if provider is not None and str(getattr(provider, "type", "")).lower() in LOCAL_PROVIDERS:
                continue
            if price_for(model, llm_cfg.params, project.vars.prices) is None:
                unpriced.setdefault(model, []).append(relative_path("agent", name))
    for model, where in unpriced.items():
        shown = ", ".join(where[:3]) + (f" and {len(where) - 3} more" if len(where) > 3 else "")
        yield (f"{shown}: model '{model}' has no price, so budgets will count its calls as free; "
               f"add it to [prices] in modulus.toml")


def verify_project(project: Project) -> list[str]:
    """Every problem in the project, each starting with the file it's in."""
    problems = [f"{path}: {error}" for path, error in project.errors.items()]
    backend = project.vars.state.get("backend", "local")
    if not isinstance(backend, str) or backend not in BACKENDS:
        problems.append(f"modulus.toml: [state] backend {backend!r} is unknown; available backends: "
                        f"{', '.join(sorted(BACKENDS))}")
    if project.vars.telemetry:
        from modulus.core.telemetry import check as check_telemetry
        problems += [f"modulus.toml: {p}" for p in check_telemetry(project.vars.telemetry)]
    if project.vars.budget:
        problems += _verify_budget(project.vars.budget)
    memory_paths: dict[str, str] = {}
    for name in project.agents:
        problems += [f"{relative_path('agent', name)}: {p}" for p in verify_agent_file(project.agent_resources(name), name, memory_paths)]
    problems += verify_agent_tools(project)
    problems += verify_hooks(project)
    problems += verify_skills(project)
    problems += verify_permissions(project)
    from modulus.core.packs.installer import verify_packs
    problems += project.pack_errors
    problems += verify_packs(project.root)
    node_types = load_node_types(project.root)
    problems += [f"{path}: {error}" for path, error in node_types.errors.items()]
    for nt in node_types.types.values():
        problems += _verify_node_type(nt, project)
    for name, flow in project.flows.items():
        problems += [f"{relative_path('flow', name)}: {p}" for p in verify_flow(flow, project, node_types)]
    problems += _verify_prices(project)
    return problems


# Providers that run on the person's own machine or network: their calls cost nothing
LOCAL_PROVIDERS = {"ollama", "vllm"}
# Problems that are advice rather than errors: the flow still works (budgets count an unpriced model as free)
ADVISORY = (" has no price, ",)


def is_advisory(problem: str) -> bool:
    """Whether a problem verify reports is advice that shouldn't stop a flow from starting."""
    return any(mark in problem for mark in ADVISORY)


def verify_ollama_online(project: Project) -> list[str]:
    """Check that every Ollama server is reachable and has the models the agents use."""
    problems = []
    for provider, models, users in ollama_servers(project, project.agents):
        try:
            available = provider.list_models()
        except Exception as e:
            problems.append(f"Cannot reach Ollama at {provider.host} ({', '.join(users)}): {e}")
            continue
        for model in sorted(models - available):
            problems.append(f"Ollama at {provider.host}: model '{model}' is not pulled (run `modulus apply`)")
    return problems
