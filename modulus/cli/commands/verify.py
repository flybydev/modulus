# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import ast
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from modulus.core.build import CONVERSATION_MEMORY_TYPES, MEMORY_TYPES, VECTOR_MEMORY_TYPES, memory_path, ollama_servers
from modulus.core.models.deployment import INPUT_NODES, OUTPUT_NODES, REPLY_NODES, SERVER_NODES
from modulus.core.models.flow import EXIT
from modulus.core.parser import NAME_PATTERN
from modulus.core.project import PROJECT_FILE, Project, load_project, relative_path
from modulus.core.resources.agent import REMEMBER_MODES
from modulus.core.nodes import load_node_types
from modulus.core.nodes.text import check_template
from modulus.core.resources.flow import edge_targets, starts_of
from modulus.core.resources.registry import BACKENDS
from modulus.core.resources.tool import TOOL_NAME_PATTERN
from modulus.core.skills import SKILL_FILE

# Each check yields the problems it finds, as sentences


def one_of(names, limit: int = 8) -> str:
    """", or use one of: a, b, c" when there are any, to end a message about a name that doesn't exist."""
    names = sorted(names)
    if not names:
        return ""
    shown = ", ".join(names[:limit]) + (f" (and {len(names) - limit} more)" if len(names) > limit else "")
    return f", or use one of: {shown}"


def function_problem(function: str) -> Optional[str]:
    """
    What's wrong with a "functions/<file>.<function>" reference, if anything: its form, a file that
    doesn't exist yet, or a file without that function (found without running the file).
    """
    if "." not in function:
        return f'should name a file and a function, like "functions/tools.{function or "fn"}"'
    module, name = function.rsplit(".", 1)
    if "/" not in module and "." in module:
        # functions.weather.get_weather: the file is a path, so its folders are separated by /
        return (f'"{function}" should be a path, then the function: "{module.replace(".", "/")}.{name}" '
                f'(a / between the folder and the file)')
    if not os.path.isfile(module + ".py"):
        return f"{module}.py doesn't exist yet: create it, with a function {name} in it"
    try:
        tree = ast.parse(Path(module + ".py").read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as e:
        return f"{module}.py can't be read: {e}"
    defined = [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    defined += [t.id for n in tree.body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)]
    if name not in defined and not any(isinstance(n, (ast.Import, ast.ImportFrom)) and
                                       any((a.asname or a.name) == name for a in n.names) for n in tree.body):
        has = [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
               and not n.name.startswith("_")]
        return f"{module}.py has no function {name}" + (f" (it has: {', '.join(has)})" if has else "")
    return None


def positive_number(value) -> bool:
    """True for a number above 0, and for no value at all (the setting is optional)."""
    return value is None or (isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0)


def provider_key(resource, config):
    """Whether the provider has a key configured: its own api_key, or <TYPE>_API_KEY in [vars] (set or not yet)."""
    defined = config.get("vars", {}).get("vars")
    return resource.api_key or (defined is not None and defined.values.get(f"{resource.type.upper()}_API_KEY"))


def unresolved(value) -> Optional[str]:
    """Why a `@var:` / `@env:` reference left as written (project.resolve couldn't) has no value, or None."""
    if isinstance(value, str) and value.startswith("@var:"):
        return f"modulus.toml's [vars] has no {value[len('@var:'):]}"
    if isinstance(value, str) and value.startswith("@env:"):
        return f"the environment variable {value[len('@env:'):]} isn't set"
    return None


def _setting(value, config):
    """A provider setting with @var: and @env: resolved, as build_providers resolves it."""
    if isinstance(value, str) and value.startswith("@var:"):
        defined = config.get("vars", {}).get("vars")
        return defined.values.get(value[len("@var:"):]) if defined is not None else None
    if isinstance(value, str) and value.startswith("@env:"):
        return os.environ.get(value[len("@env:"):])
    return value


def verify_provider(resources, config) -> Iterator[str]:
    for resource_name, resource in resources.items():
        backend = BACKENDS.get(resource.type)
        if unresolved(resource.type):
            yield f"Provider '{resource_name}' sets type = \"{resource.type}\", but {unresolved(resource.type)}"
        elif backend is None:
            yield (f"Provider '{resource_name}' has unsupported type '{resource.type}' "
                   f"(available: {', '.join(BACKENDS)})")
        elif resource.type == "vertex" and not resource.api_key and not _setting(resource.params.get("project"), config) \
                and not os.environ.get("GOOGLE_CLOUD_PROJECT"):
            # Without a project the request fails when it's made, deep inside a flow
            via = f" ({resource.params['project'][len('@var:'):]} in modulus.toml)" \
                if str(resource.params.get("project", "")).startswith("@var:") else ""
            yield (f"Provider '{resource_name}' of type 'vertex' needs a Google Cloud project: set project{via}, "
                   f"or GOOGLE_CLOUD_PROJECT in the environment")
        elif resource.type == "anthropic":
            from modulus.cli.setup import anthropic_signed_in
            has_env = any(os.environ.get(k) for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"))
            has_profile = bool(_setting(resource.params.get("profile"), config))
            if not provider_key(resource, config) and not has_env and not has_profile and not anthropic_signed_in():
                yield (f"Provider '{resource_name}' of type 'anthropic' requires an 'api_key', "
                       f"ANTHROPIC_API_KEY in modulus.toml's [vars] or the environment, or `ant auth login`")
        elif backend.requires_api_key and not provider_key(resource, config) and not any(os.environ.get(k) for k in backend.key_env):
            also = f" (or set {' or '.join(backend.key_env)} in the environment)" if backend.key_env else ""
            yield (f"Provider '{resource_name}' of type '{resource.type}' requires an 'api_key', or "
                   f"{resource.type.upper()}_API_KEY in modulus.toml's [vars]{also}")
        defined = config.get("vars", {}).get("vars")
        for key, value in resource.params.items():
            if isinstance(value, str) and value.startswith("@var:") and defined is not None and \
                    value[len("@var:"):] not in defined.values:
                yield (f"Provider '{resource_name}' sets {key} = \"{value}\", but modulus.toml's [vars] "
                       f"has no {value[len('@var:'):]}")


def verify_llm(resources, config) -> Iterator[str]:
    for resource_name, resource in resources.items():
        fallback = resource.params.get("fallback")
        if fallback is not None and (fallback == resource_name or fallback not in resources):
            yield (f"LLM '{resource_name}' has fallback = {fallback!r}, which "
                   + ("is itself" if fallback == resource_name else "isn't an [llm.<name>] block in this file")
                   + ": name another [llm.<name>] block")
        if unresolved(resource.model):
            yield f"LLM '{resource_name}' sets model = \"{resource.model}\", but {unresolved(resource.model)}"
        provider = config.get("provider", {}).get(resource.provider)
        if provider is None:
            yield (f"LLM '{resource_name}' references non-existent provider '{resource.provider}': add a "
                   f"[provider.{resource.provider}] block{one_of(config.get('provider', {}))}")
            continue
        backend = BACKENDS.get(provider.type)
        if backend is not None and backend.llm is None:
            yield (f"LLM '{resource_name}' uses provider '{resource.provider}', "
                   f"but type '{provider.type}' does not support llms")


def verify_embedding(resources, config) -> Iterator[str]:
    for resource_name, resource in resources.items():
        if unresolved(resource.model):
            yield f"Embedding '{resource_name}' sets model = \"{resource.model}\", but {unresolved(resource.model)}"
        provider = config.get("provider", {}).get(resource.provider)
        if provider is None:
            yield (f"Embedding '{resource_name}' references non-existent provider '{resource.provider}': add a "
                   f"[provider.{resource.provider}] block{one_of(config.get('provider', {}))}")
            continue
        backend = BACKENDS.get(provider.type)
        if backend is not None and backend.embedding is None:
            yield (f"Embedding '{resource_name}' uses provider '{resource.provider}', "
                   f"but type '{provider.type}' does not support embeddings")


MEMORY_NUMBERS = {
    "local": {"top_k": int, "min_score": (int, float), "max_items": int},
    "conversation": {"max_turns": int, "ttl_minutes": (int, float)},
}


def verify_memory(resources, config, agent: str = "", paths=None) -> Iterator[str]:
    # Folders vector memories store data in, across every agent: two memories can't share one
    paths = {} if paths is None else paths
    for resource_name, resource in resources.items():
        if resource.type not in MEMORY_TYPES:
            yield (f"Memory '{resource_name}' has unsupported type '{resource.type}' "
                   f"(available: {', '.join(sorted(MEMORY_TYPES))})")
            continue

        if "embedding_model" in resource.params:
            yield (f"Memory '{resource_name}' uses 'embedding_model', which is no longer supported: "
                   f"define an [embedding.<name>] block and set embedding = \"<name>\"")
            continue

        bad_number = next((key for key, expected in MEMORY_NUMBERS[resource.type].items()
                           if (value := resource.params.get(key)) is not None
                           and (isinstance(value, bool) or not isinstance(value, expected) or value < 0)), None)
        if bad_number:
            yield f"Memory '{resource_name}' has invalid '{bad_number}': expected a positive number"
            continue

        if resource.type in CONVERSATION_MEMORY_TYPES:
            if resource.embedding is not None:
                yield f"Memory '{resource_name}' is a conversation memory, which doesn't use an embedding"
            continue

        embedding = resource.embedding
        if embedding is None:
            yield f"Memory '{resource_name}' needs an 'embedding' (the name of an [embedding.<name>] block)"
            continue
        if config.get("embedding", {}).get(embedding) is None:
            yield f"Memory '{resource_name}' references non-existent embedding '{embedding}'"
            continue

        sources = resource.params.get("sources")
        if sources is not None and (not isinstance(sources, list) or not all(isinstance(x, str) for x in sources)):
            yield f"Memory '{resource_name}' has invalid 'sources': expected a list of file paths or globs"
            continue

        path = memory_path(resource, agent)
        if path is not None:
            owner = f"{agent}/{resource_name}" if agent else resource_name
            other = paths.setdefault(os.path.normpath(path), owner)
            if other != owner:
                yield (f"Memories '{other}' and '{owner}' would both store their data in '{path}'; "
                       f"give one a different 'path' or 'namespace'")


def verify_tool(resources, config) -> Iterator[str]:
    for resource_name, resource in resources.items():
        if not TOOL_NAME_PATTERN.match(resource_name):
            yield (f"Tool '{resource_name}' has an invalid name: tool names may only contain "
                   f"letters, digits, '_' and '-' (max 64 characters)")
            continue

        if resource.type not in ["function", "api", "vector_lookup", "memory_write", "agent", "mcp"]:
            yield f"Tool '{resource_name}' references unavailable type '{resource.type}'"
            continue

        if resource.type == "mcp":
            from modulus.core.resources.mcp import check_settings
            problem = check_settings(resource.params)
            if problem:
                yield f"MCP tool '{resource_name}' {problem}"

        if resource.type == "function":
            function = resource.params.get("function")
            if not isinstance(function, str) or "." not in function:
                yield f"Tool '{resource_name}' needs a 'function' like \"functions/foo.foofn\""
                continue
            problem = None if function.startswith("@builtin:") else function_problem(function)
            if problem:
                yield f"Tool '{resource_name}' runs {function}, but {problem}"

        if resource.type in ("vector_lookup", "memory_write"):
            memory = resource.params.get("memory")
            if memory is None:
                yield f"Tool '{resource_name}' of type '{resource.type}' needs a 'memory'"
                continue
            memory_config = config.get("memory", {}).get(memory)
            if memory_config is None:
                yield f"Tool '{resource_name}' references non-existent memory '{memory}'"
            elif memory_config.type not in VECTOR_MEMORY_TYPES:
                yield (f"Tool '{resource_name}' of type '{resource.type}' needs a vector memory, "
                       f"but '{memory}' is a {memory_config.type} memory")


def verify_prompt(prompt: str) -> bool:
    if prompt.startswith("@file:"):
        file_path = prompt[len("@file:"):]
        return os.path.isfile(file_path)
    return True


def verify_agent(resource, config) -> Iterator[str]:
    if config.get("llm", {}).get(resource.llm) is None:
        yield (f"Agent references non-existent LLM '{resource.llm}': add an [llm.{resource.llm}] block"
               f"{one_of(config.get('llm', {}))}")

    for tool in resource.tools:
        if config.get("tool", {}).get(tool) is None:
            yield f"Agent references non-existent tool '{tool}': add a [tool.{tool}] block, or take it out of tools"

    conversations = 0
    for memory in resource.memory:
        memory_config = config.get("memory", {}).get(memory)
        if memory_config is None:
            yield (f"Agent references non-existent memory '{memory}': add a [memory.{memory}] block "
                   f"(type = \"conversation\" to remember the chat), or take it out of memory")
            continue
        conversations += memory_config.type in CONVERSATION_MEMORY_TYPES
    if conversations > 1:
        yield "Agent has more than one conversation memory; use one"

    for key in ("context", "turn_context"):
        context = resource.params.get(key)
        if context is not None:
            problem = "it should be \"functions/<file>.<function>\"" if not isinstance(context, str) or "." not in context \
                else function_problem(context)
            if problem:
                yield f"Agent's {key} = {context!r} can't be used: {problem}"

    if not positive_number(resource.params.get("max_cost")):
        yield "Agent has invalid 'max_cost': expected the most one request may cost, in dollars, like 0.50"
    compact_llm = resource.params.get("compact_llm")
    if compact_llm is not None and config.get("llm", {}).get(compact_llm) is None:
        yield f"Agent's compact_llm = {compact_llm!r} isn't an [llm.<name>] block in its file"

    compact_at = resource.params.get("compact_at")
    if compact_at is not None and (not isinstance(compact_at, int) or isinstance(compact_at, bool) or compact_at < 1000):
        yield "Agent has invalid 'compact_at': expected a number of tokens, like 150000"

    remember = resource.params.get("remember")
    if remember is not None and remember not in REMEMBER_MODES:
        yield (f"Agent has invalid 'remember' value '{remember}' "
               f"(use {' or '.join(repr(m) for m in REMEMBER_MODES)})")

    if not isinstance(resource.params.get("today", True), bool):
        yield "Agent has invalid 'today': true (the default) tells the model today's date, false doesn't"

    yield from verify_agent_skills(resource)

    if not verify_prompt(resource.prompt):
        path = resource.prompt[len("@file:"):]
        yield (f"The prompt file {path} doesn't exist yet: create it, or write the instructions inline "
               f"(prompt = \"...\")")


AGENT_CHECKS = {
    "provider": verify_provider,
    "llm": verify_llm,
    "embedding": verify_embedding,
    "tool": verify_tool,
}


def verify_agent_file(config: Dict[str, Any], agent: str = "", memory_paths=None) -> Iterator[str]:
    """Check one agent file's blocks (as returned by TomlParser.parse_agent_text)."""
    for section, check in AGENT_CHECKS.items():
        yield from check(config.get(section, {}), config)
    yield from verify_memory(config.get("memory", {}), config, agent, memory_paths)
    yield from verify_agent(config["agent"], config)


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


def flow_path(start: str, target: str, project: Project, seen=None) -> List[str]:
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
    for key in step.params:
        if key != "input":
            yield f"has '{key}', which a flow step doesn't take (it takes 'flow' and 'input')"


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
        elif step.type not in node_types:
            yield (f"{where} has type '{step.type}', which isn't a node type "
                   f"(available: agent, flow, {', '.join(sorted(node_types.types))})")
        else:
            yield from (f"{where} ({step.type}) {p}" for p in node_types.get(step.type).check(step.params))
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


def verify_deployment(deployment, project: Project) -> Iterator[str]:
    nodes = deployment.nodes
    if not nodes:
        yield "The deployment has no nodes yet"
        return

    servers = [n for n in nodes.values() if n.type in SERVER_NODES]
    if servers and deployment.port is None:
        yield "Set a port under [deployment] to serve its api and web nodes"
    if not isinstance(deployment.params.get("one_at_a_time", False), bool):
        yield "[deployment] has invalid 'one_at_a_time': expected true or false"
    keep = deployment.params.get("keep_runs")
    if keep is not None and (isinstance(keep, bool) or not isinstance(keep, int) or keep < 0):
        yield "[deployment] has invalid 'keep_runs': expected how many finished runs to keep, like 200 (0: none)"
    terminals = [n.name for n in nodes.values() if n.type == "terminal"]
    if len(terminals) > 1:
        yield f"It has {len(terminals)} terminal nodes ({', '.join(terminals)}); a deployment can only chat in one terminal"

    paths: Dict[str, str] = {}
    consumers: Dict[str, List[str]] = {}
    for node in nodes.values():
        where = f"{node.type}.{node.name}"
        if node.type in INPUT_NODES:
            if not node.inputs and node.type != "file":
                yield f"{where} isn't connected: set its input"
            for source in node.inputs:
                if source not in nodes:
                    yield f"{where} takes its input from '{source}', which isn't a node in this deployment"
                elif nodes[source].type not in OUTPUT_NODES or (nodes[source].type == "file" and nodes[source].inputs):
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


def verify_agent_tools(project: Project) -> List[str]:
    """Agent tools (`type = "agent"`) name an agent that exists, and never lead back to the agent using them."""
    problems = []
    targets: Dict[str, List[str]] = {}
    for name, blocks in project.agents.items():
        for tool_name, tool in blocks.get("tool", {}).items():
            if tool.type != "agent":
                continue
            where = f"{relative_path('agent', name)}: Tool '{tool_name}'"
            target = tool.params.get("agent")
            if not isinstance(target, str) or not target:
                problems.append(f"{where} of type 'agent' needs an 'agent': the name of a file in agents/")
            elif target not in project.agents:
                problems.append(f"{where} hands tasks to agent '{target}', but there's no agents/{target}.toml"
                                f"{one_of(project.agents)}")
            else:
                targets.setdefault(name, []).append(target)
            isolation = tool.params.get("isolation")
            if isolation not in (None, "", "worktree"):
                problems.append(f"{where} has unknown isolation '{isolation}': use 'worktree' or omit it")

    def chain(start: str) -> Optional[List[str]]:
        """A path of agent tools from start back to start, if there is one."""
        stack = [(start, [start])]
        seen = set()
        while stack:
            current, path = stack.pop()
            for nxt in targets.get(current, []):
                if nxt == start:
                    return path + [start]
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append((nxt, path + [nxt]))
        return None

    for name in sorted(targets):
        loop = chain(name)
        if loop:
            problems.append(f"{relative_path('agent', name)}: agent tools lead back to {name} ({' -> '.join(loop)}); "
                            f"an agent can't hand a task to one that's waiting on it")
    return problems


def verify_project(project: Project) -> List[str]:
    """Every problem in the project, each starting with the file it's in."""
    problems = [f"{path}: {error}" for path, error in project.errors.items()]
    memory_paths: Dict[str, str] = {}
    for name in project.agents:
        problems += [f"{relative_path('agent', name)}: {p}" for p in verify_agent_file(project.agent_resources(name), name, memory_paths)]
    problems += verify_agent_tools(project)
    problems += verify_skills(project)
    node_types = load_node_types(project.root)
    problems += [f"{path}: {error}" for path, error in node_types.errors.items()]
    for name, flow in project.flows.items():
        problems += [f"{relative_path('flow', name)}: {p}" for p in verify_flow(flow, project, node_types)]
    ports: Dict[int, str] = {}
    for name, deployment in project.deployments.items():
        problems += [f"{relative_path('deployment', name)}: {p}" for p in verify_deployment(deployment, project)]
        # `modulus run` starts every deployment, so two can't share a port
        if deployment.port is not None and any(n.type in SERVER_NODES for n in deployment.nodes.values()):
            other = ports.setdefault(deployment.port, name)
            if other != name:
                problems.append(f"{relative_path('deployment', name)}: port {deployment.port} is also used by "
                                f"deployment {other}; modulus run starts every deployment, so give it another port")
    return problems


def verify_agent_skills(resource) -> Iterator[str]:
    """An agent's `skills` and `skill_dirs`: the right shapes, and skills that exist where it looks."""
    from modulus.core.skills import available
    wanted, dirs = resource.params.get("skills"), resource.params.get("skill_dirs")
    if dirs is not None and not (isinstance(dirs, list) and all(isinstance(d, str) for d in dirs)):
        yield "Agent's skill_dirs should be a list of folders, like [\"@cwd/.modulus/skills\"]"
        dirs = []
    if wanted is None:
        if dirs:
            yield "Agent has skill_dirs but no skills: add skills = \"all\" or a list of skill names"
        return
    if wanted != "all" and not (isinstance(wanted, list) and all(isinstance(w, str) for w in wanted)):
        yield "Agent's skills should be \"all\" or a list of skill names, like [\"release\"]"
        return
    if wanted == "all":
        return
    found = available(Path("."), dirs or [])
    # Skills in a folder that depends on where the command starts (@cwd) can't all be known here
    for name in wanted:
        if name not in found and not any(str(d).startswith("@cwd") for d in dirs or []):
            yield (f"Agent's skills names {name!r}, which isn't a skill: add skills/{name}/{SKILL_FILE} (or "
                   f"~/.modulus/skills/{name}/{SKILL_FILE}){one_of(found)}")


def verify_skills(project: Project) -> List[str]:
    """Every skill folder Modulus would look in: each SKILL.md has a name, a description, instructions, and no high-risk security findings."""
    from modulus.core.skills import audit_skill, scan, search_path
    extra = [d for name in project.agents
             for d in (project.agents[name].get("agent").params.get("skill_dirs") or []
                       if project.agents[name].get("agent") is not None else [])
             if isinstance(d, str)]
    problems = []
    root = Path(project.root).resolve()
    for folder in search_path(project.root, extra):
        found, scan_problems = scan(folder)
        for file, problem in scan_problems.items():
            try:
                shown = file.resolve().relative_to(root).as_posix()
            except ValueError:
                shown = str(file).replace(str(Path.home()), "~", 1)
            problems.append(f"{shown}: {problem}")
        for sk in found.values():
            audit = audit_skill(sk)
            for finding in audit.high:
                target_file = sk.folder / finding.file
                try:
                    shown = target_file.resolve().relative_to(root).as_posix()
                except ValueError:
                    shown = str(target_file).replace(str(Path.home()), "~", 1)
                loc = f"{shown}:{finding.line}" if finding.line else shown
                problems.append(f"{loc}: security [{finding.category}]: {finding.message}")
    return problems


def verify_ollama_online(project: Project) -> List[str]:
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


def verify(online: bool = False) -> bool:
    if not os.path.isfile(PROJECT_FILE):
        print(f"No {PROJECT_FILE} in this directory. Run `modulus init` first.")
        return False
    project = load_project(".")
    problems = verify_project(project)

    if not problems and online:
        problems = verify_ollama_online(project)

    for problem in problems:
        print(problem)
    if problems:
        print("\nThe Modulus project is not valid")
        return False
    print(f"\nThe Modulus project is valid ({len(project.agents)} agents, {len(project.flows)} flows, "
          f"{len(project.deployments)} deployments)")
    return True
