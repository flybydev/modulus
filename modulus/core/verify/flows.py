# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import re
from collections.abc import Iterator
from pathlib import Path

from modulus.core.build import ollama_servers
from modulus.core.models.deployment import INPUT_NODES, OUTPUT_NODES, REPLY_NODES, SERVER_NODES
from modulus.core.models.flow import EXIT
from modulus.core.nodes import load_node_types
from modulus.core.nodes.text import check_template
from modulus.core.parser import NAME_PATTERN
from modulus.core.project import Project, relative_path
from modulus.core.resources.flow import edge_targets, starts_of
from modulus.core.resources.llm.prices import price_for
from modulus.core.state import BACKENDS
from modulus.core.verify.agents import verify_agent_file, verify_agent_tools, verify_hooks, verify_skills
from modulus.core.verify.resources import function_problem, one_of, positive_number, unresolved


def verify_condition(condition, where: str) -> Iterator[str]:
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


def verify_flow_step(flow, step, project: Project) -> Iterator[str]:
    if step.flow not in project.flows:
        yield (f"runs flow '{step.flow}', which doesn't exist yet (flows/{step.flow}.toml): create it"
               f"{one_of(n for n in project.flows if n != flow.name)}")
        return
    circle = flow_path(step.flow, flow.name, project)
    if circle:
        yield f"runs flow '{step.flow}', which leads back here ({' → '.join([flow.name] + circle)}), so it would never end"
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
        if key not in ("input", "workspace"):
            yield f"has '{key}', which a flow step doesn't take (it takes 'flow', 'input' and 'workspace')"


def verify_flow(flow, project: Project, node_types=None) -> Iterator[str]:
    if not flow.steps:
        yield "The flow has no steps yet: add an agent"
        return
    node_types = node_types if node_types is not None else load_node_types(project.root)

    if flow.max_rounds < 1:
        yield "max_rounds must be at least 1"
    if not positive_number(flow.params.get("max_cost")):
        yield "invalid 'max_cost': expected the most one run may cost, in dollars, like 2.00"
    if flow.on_max_rounds is not None and flow.on_max_rounds not in flow.steps:
        yield f"on_max_rounds names step '{flow.on_max_rounds}', which doesn't exist{one_of(flow.steps)}"

    for name, step in flow.steps.items():
        where = f"Step '{name}'"
        if step.is_agent:
            if not isinstance(step.params.get("previous_answer", True), bool):
                yield f"{where} has invalid 'previous_answer': true (the default) or false"
            if step.agent not in project.agents:
                yield (f"{where} uses agent '{step.agent}', which doesn't exist yet (agents/{step.agent}.toml): "
                       f"create it{one_of(project.agents)}")
        elif step.is_flow:
            yield from (f"{where} {p}" for p in verify_flow_step(flow, step, project))
        elif (node_type := node_types.get(step.type)) is None:
            yield (f"{where} has type '{step.type}', which isn't a node type "
                   f"(available: agent, flow, {', '.join(sorted(node_types.types))})")
        elif node_type.kind != "step":
            yield (f"{where} uses node type '{step.type}' (kind '{node_type.kind}'), "
                   f"which is for deployments, not flow steps")
        else:
            yield from (f"{where} ({step.type}) {p}" for p in node_type.check(step.params))
        if step.next and step.routes:
            yield f"{where} has both 'next' and 'routes': use routes alone to choose between paths"
        targets = set()
        for edge in step.next:
            if edge.to == EXIT:
                yield f"{where}: leave 'next' empty to finish the flow there (\"@exit\" is for routes)"
            elif edge.to not in flow.steps:
                yield f"{where} leads to step '{edge.to}', which doesn't exist: add a [step.{edge.to}] block{one_of(flow.steps)}"
            elif edge.to in targets:
                yield f"{where} leads to '{edge.to}' twice; combine the conditions, or use one edge"
            targets.add(edge.to)
            if edge.condition is not None:
                yield from verify_condition(edge.condition, f"{where} edge to '{edge.to}'")
        if any(e.otherwise for e in step.next) and not any(e.conditional for e in step.next):
            yield f"{where} has an 'else' edge but no conditional ('if') edges for it to be the alternative to"
        labels = set()
        for route in step.routes:
            if not NAME_PATTERN.match(route.label):
                yield f"{where} has a route with an invalid label '{route.label}' (letters, digits, - and _ only)"
            elif route.label.lower() in labels:
                yield f"{where} has two routes labelled '{route.label}'"
            labels.add(route.label.lower())
            if route.to != EXIT and route.to not in flow.steps:
                yield (f"{where} route '{route.label}' leads to step '{route.to}', which doesn't exist: add a "
                       f"[step.{route.to}] block, or lead to \"@exit\" to end the flow{one_of(flow.steps)}")
            if route.condition is not None:
                yield from verify_condition(route.condition, f"{where} route '{route.label}'")
            if not step.is_agent and route.when and route.condition is None:
                yield (f"{where} route '{route.label}' is chosen by 'when', but a {step.type} step has no agent "
                       f"to choose: give it a condition (if, contains or regex)")
        if len(step.routes) == 1:
            yield f"{where} has a single route: add another to choose between, or use 'next'"
        if step.on_error is not None:
            if step.on_error == name:
                yield f"{where} sends its errors to itself; use 'retries' to try it again"
            elif step.on_error != EXIT and step.on_error not in flow.steps:
                yield f"{where} sends errors to step '{step.on_error}', which doesn't exist"
        if step.timeout is not None and step.timeout <= 0:
            yield f"{where} has timeout {step.timeout:g}; leave it out for no limit"
        if step.lock is not None and not NAME_PATTERN.match(step.lock):
            yield f"{where} has invalid lock '{step.lock}': use letters, digits, '-' and '_' only"
        if step.lock_ttl <= 0:
            yield f"{where} has invalid lock_ttl {step.lock_ttl:g}: expected a positive number of seconds"

    for name in flow.start:
        if name not in flow.steps:
            yield f"start names step '{name}', which doesn't exist"

    starts = [s for s in starts_of(flow) if s in flow.steps]
    if not starts:
        yield "Every step has another leading into it, so the flow can't tell where to begin: set 'start'"
        return

    # The on_max_rounds step is reached when a loop runs out of rounds
    first = starts + [flow.on_max_rounds] if flow.on_max_rounds in flow.steps else starts
    reached, todo = set(first), list(first)
    while todo:
        for target in edge_targets(flow.steps[todo.pop()]):
            if target in flow.steps and target not in reached:
                reached.add(target)
                todo.append(target)
    for name in flow.steps:
        if name not in reached:
            yield f"Step '{name}' is never reached from the start"


def verify_deployment(deployment, project: Project, node_types=None) -> Iterator[str]:
    nodes = deployment.nodes
    if not nodes:
        yield "The deployment has no nodes yet"
        return
    node_types = node_types if node_types is not None else load_node_types(project.root)

    def node_kind(n) -> str | None:
        if n.type != "node":
            return None
        nt = node_types.get(n.node_type)
        return nt.kind if nt is not None else None

    def has_output(n) -> bool:
        if n.type == "node":
            return node_kind(n) == "source"
        return n.type in OUTPUT_NODES and not (n.type == "file" and n.inputs)

    servers = [n for n in nodes.values() if n.type in SERVER_NODES or node_kind(n) == "source"]
    if servers and deployment.port is None:
        yield "Set a port under [deployment] to serve its api, web, and source nodes"
    if not isinstance(deployment.params.get("one_at_a_time", False), bool):
        yield "[deployment] has invalid 'one_at_a_time': expected true or false"
    keep = deployment.params.get("keep_runs")
    if keep is not None and (isinstance(keep, bool) or not isinstance(keep, int) or keep < 0):
        yield "[deployment] has invalid 'keep_runs': expected how many finished runs to keep, like 200 (0: none)"
    terminals = [n.name for n in nodes.values() if n.type == "terminal"]
    if len(terminals) > 1:
        yield f"It has {len(terminals)} terminal nodes ({', '.join(terminals)}); a deployment can only chat in one terminal"

    paths: dict[str, str] = {}
    consumers: dict[str, list[str]] = {}
    for node in nodes.values():
        where = f"{node.type}.{node.name}"
        if node.type == "node":
            if not node.node_type:
                yield f"{where} has no 'type': set type = \"<node_type>\""
                continue
            nt = node_types.get(node.node_type)
            if nt is None:
                yield (f"{where} has type '{node.node_type}', which isn't a node type "
                       f"(available: {', '.join(sorted(node_types.types))})")
                continue
            if nt.kind == "step":
                yield (f"{where} uses node type '{node.node_type}' (kind 'step'), "
                       f"which is for flow steps; deployment nodes must be a source or sink")
                continue
            params = {k: v for k, v in node.params.items() if k != "type"}
            yield from (f"{where} ({node.node_type}) {p}" for p in nt.check(params))
            if nt.kind == "source":
                if node.inputs:
                    yield f"{where} doesn't take an input"
            elif nt.kind == "sink":
                if not node.inputs:
                    yield f"{where} isn't connected: set its input"
                for source in node.inputs:
                    if source not in nodes:
                        yield f"{where} takes its input from '{source}', which isn't a node in this deployment"
                    elif not has_output(nodes[source]):
                        what = "writes to its file and has no output" if nodes[source].type == "file" else "has no output"
                        yield f"{where} takes its input from {nodes[source].type}.{source}, which {what}"
                    else:
                        consumers.setdefault(source, []).append(node.name)
            continue

        if node.type in INPUT_NODES:
            if not node.inputs and node.type != "file":
                yield f"{where} isn't connected: set its input"
            for source in node.inputs:
                if source not in nodes:
                    yield f"{where} takes its input from '{source}', which isn't a node in this deployment"
                elif not has_output(nodes[source]):
                    what = "writes to its file and has no output" if nodes[source].type == "file" else "has no output"
                    yield f"{where} takes its input from {nodes[source].type}.{source}, which {what}"
                else:
                    consumers.setdefault(source, []).append(node.name)
        elif node.inputs:
            yield f"{where} doesn't take an input"

        if node.type == "flow" and node.flow not in project.flows:
            yield (f"{where} runs flow '{node.flow}', which doesn't exist yet (flows/{node.flow}.toml): "
                   f"create it{one_of(project.flows)}")
        if node.type == "terminal" and node.params.get("undo") is not None:
            undo = node.params["undo"]
            problem = ("it should be \"functions/<file>.<function>\"" if not isinstance(undo, str) or "." not in undo
                       else function_problem(undo))
            if problem:
                yield f"{where}'s undo = {undo!r} can't be used: {problem}"
        if node.type == "text" and not str(node.params.get("text", "")).strip():
            yield f"{where} has no text"
        if node.type == "file" and not node.inputs:
            # An input: it reads its file when the deployment starts
            if not node.params.get("path"):
                yield f"{where} has no input, so it reads a file when the deployment starts: set its path"
            else:
                path = Path(str(node.params["path"])).expanduser()
                path = path if path.is_absolute() else project.root / path
                if not path.is_file():
                    yield f"{where} reads {node.params['path']}, which doesn't exist"
                elif not any(node.name in n.inputs for n in nodes.values()):
                    yield f"{where} reads {node.params['path']}, but no node takes it as input"
        if node.type in SERVER_NODES:
            if node.path.startswith("/_modulus"):
                yield f"{where}: paths under /_modulus are reserved"
            elif node.path in paths:
                yield f"{where} and {paths[node.path]} both use the path {node.path}"
            paths[node.path] = where

    def downstream(start: str) -> set:
        seen, todo = set(), [start]
        while todo:
            for name in consumers.get(todo.pop(), []):
                if name not in seen:
                    seen.add(name)
                    # A value that reaches an api, web or terminal node becomes a response there; it goes no further
                    if nodes[name].type not in REPLY_NODES:
                        todo.append(name)
        return seen

    for node in (n for n in nodes.values() if n.type in REPLY_NODES):
        if node.inputs and node.name not in downstream(node.name):
            yield (f"{node.type}.{node.name}: its requests never come back to it, so it would never respond. "
                   f"Connect its output to the flow whose output is its input")
    for node in nodes.values():
        if node.type == "flow" and node.name in downstream(node.name):
            yield f"flow.{node.name} feeds back into itself; to repeat agents, use a loop inside the flow"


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


def verify_project(project: Project) -> list[str]:
    """Every problem in the project, each starting with the file it's in."""
    problems = [f"{path}: {error}" for path, error in project.errors.items()]
    backend = project.vars.state.get("backend", "local")
    if not isinstance(backend, str) or backend not in BACKENDS:
        problems.append(f"modulus.toml: [state] backend {backend!r} is unknown; available backends: "
                        f"{', '.join(sorted(BACKENDS))}")
    if project.vars.budget:
        budget = project.vars.budget
        for key in budget:
            if key not in ("monthly", "warn_at"):
                problems.append(
                    f"modulus.toml: [budget] has unknown key '{key}'; allowed keys are monthly and warn_at"
                )
        if "monthly" not in budget:
            problems.append(
                "modulus.toml: [budget] is missing 'monthly'; set monthly to a positive number of dollars (e.g. monthly = 50.0)"
            )
        else:
            monthly = budget["monthly"]
            if not isinstance(monthly, (int, float)) or isinstance(monthly, bool) or monthly <= 0:
                problems.append(
                    "modulus.toml: [budget] monthly must be a positive number of dollars (e.g. monthly = 50.0)"
                )
        if "warn_at" in budget:
            warn_at = budget["warn_at"]
            if not isinstance(warn_at, (int, float)) or isinstance(warn_at, bool) or not (0 < warn_at < 1):
                problems.append(
                    "modulus.toml: [budget] warn_at must be a fraction between 0 and 1 (e.g. warn_at = 0.8)"
                )
    memory_paths: dict[str, str] = {}
    for name in project.agents:
        problems += [f"{relative_path('agent', name)}: {p}" for p in verify_agent_file(project.agent_resources(name), name, memory_paths)]
    problems += verify_agent_tools(project)
    problems += verify_hooks(project)
    problems += verify_skills(project)
    from modulus.core.packs import verify_packs
    problems += project.pack_errors
    problems += verify_packs(project.root)
    node_types = load_node_types(project.root)
    problems += [f"{path}: {error}" for path, error in node_types.errors.items()]
    for nt in node_types.types.values():
        if nt.kind in ("source", "sink"):
            required = "routes" if nt.kind == "source" else "send"
            try:
                if not nt.has_callable(required):
                    problems.append(
                        f"nodes/{nt.name}/node.py: {nt.kind} node type '{nt.name}' has no {required}() function"
                    )
            except Exception as e:
                problems.append(f"nodes/{nt.name}/node.py: {e}")
    for name, flow in project.flows.items():
        problems += [f"{relative_path('flow', name)}: {p}" for p in verify_flow(flow, project, node_types)]
    for name in sorted(_budgeted_agents(project)):
        blocks = project.agents[name]
        where = relative_path("agent", name)
        seen_models: set[str] = set()
        for llm_cfg in blocks.get("llm", {}).values():
            model = llm_cfg.model
            if not model or unresolved(model) or model in seen_models:
                continue
            if price_for(model, llm_cfg.params, project.vars.prices) is None:
                seen_models.add(model)
                problems.append(
                    f"{where}: model '{model}' has no price, so budgets will count its calls as free; "
                    f"add it to [prices] in modulus.toml"
                )
    ports: dict[int, str] = {}
    for name, deployment in project.deployments.items():
        problems += [f"{relative_path('deployment', name)}: {p}" for p in verify_deployment(deployment, project, node_types)]
        # `modulus run` starts every deployment, so two can't share a port
        serves_http = any(
            n.type in SERVER_NODES or (n.type == "node" and (nt := node_types.get(n.node_type)) is not None and nt.kind == "source")
            for n in deployment.nodes.values()
        )
        if deployment.port is not None and serves_http:
            other = ports.setdefault(deployment.port, name)
            if other != name:
                problems.append(f"{relative_path('deployment', name)}: port {deployment.port} is also used by "
                                f"deployment {other}; modulus run starts every deployment, so give it another port")
    return problems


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
