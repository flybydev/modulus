# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from collections.abc import Iterator
from pathlib import Path
from typing import Any

from modulus.core.build import CONVERSATION_MEMORY_TYPES
from modulus.core.models.flow import clean_title
from modulus.core.project import Project, relative_path
from modulus.core.resources.agent import REMEMBER_MODES
from modulus.core.resources.agent.structured import load_schema
from modulus.core.skills import SKILL_FILE
from modulus.core.verify.resources import (
    function_problem,
    one_of,
    positive_number,
    verify_embedding,
    verify_llm,
    verify_memory,
    verify_prompt,
    verify_provider,
    verify_tool,
)


def verify_agent(resource, config, root: Path | None = None) -> Iterator[str]:
    if config.get("llm", {}).get(resource.llm) is None:
        yield (f"Agent references non-existent LLM '{resource.llm}': add an [llm.{resource.llm}] block"
               f"{one_of(config.get('llm', {}))}")

    for tool in resource.tools:
        if config.get("tool", {}).get(tool) is None:
            yield f"Agent references non-existent tool '{tool}': add a [tool.{tool}] block, or take it out of tools"

    deferred = resource.params.get("deferred_tools")
    if deferred is not None:
        if not isinstance(deferred, list) or not all(isinstance(name, str) for name in deferred):
            yield "Agent has invalid 'deferred_tools': expected a list of tool names"
        else:
            for name in deferred:
                if name not in resource.tools:
                    yield (f"Agent's deferred_tools names '{name}', which isn't in its tools: "
                           f"add it to tools, or take it out of deferred_tools")

    if resource.params.get("output_schema"):
        try:
            load_schema(resource.params["output_schema"], root)
        except ValueError as e:
            yield f"Agent has {e}" if not str(e).startswith("output_schema:") else f"Agent's {e}"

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

    for key in ("context", "turn_context", "max_tool_iterations_function", "connections"):
        context = resource.params.get(key)
        if context is not None:
            problem = "it should be \"functions/<file>.<function>\"" if not isinstance(context, str) or "." not in context \
                else function_problem(context)
            if problem:
                yield f"Agent's {key} = {context!r} can't be used: {problem}"

    again = resource.params.get("continue_at_limit", 0)
    if not isinstance(again, int) or isinstance(again, bool) or again < 0:
        yield ("Agent has invalid 'continue_at_limit': expected how many times it may go on at its limit of tool rounds, "
               "like 2, or 0 for never")
    if not positive_number(resource.params.get("max_cost")):
        yield "Agent has invalid 'max_cost': expected the most one request may cost, in dollars, like 0.50"
    if not positive_number(resource.params.get("stall_timeout")):
        yield "Agent has invalid 'stall_timeout': expected a positive number of seconds, like 180"
    if not positive_number(resource.params.get("tool_timeout")):
        yield "Agent has invalid 'tool_timeout': expected a positive number of seconds, like 120"
    for key in ("compact_llm", "escalate_llm"):
        named = resource.params.get(key)
        if named is not None and config.get("llm", {}).get(named) is None:
            yield f"Agent's {key} = {named!r} isn't an [llm.<name>] block in its file"

    compact_at = resource.params.get("compact_at")
    if compact_at is not None and (not isinstance(compact_at, int) or isinstance(compact_at, bool)
                                   or (compact_at < 1000 and compact_at != 0)):
        yield "Agent has invalid 'compact_at': expected a number of tokens, like 150000, or 0 for never"

    remember = resource.params.get("remember")
    if remember is not None and remember not in REMEMBER_MODES:
        yield (f"Agent has invalid 'remember' value '{remember}' "
               f"(use {' or '.join(repr(m) for m in REMEMBER_MODES)})")

    if not isinstance(resource.params.get("today", True), bool):
        yield "Agent has invalid 'today': true (the default) tells the model today's date, false doesn't"

    title = resource.params.get("title")
    if title is not None and not clean_title(title):
        yield "Agent has invalid 'title': expected the name people see for it, as text"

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


def verify_agent_file(config: dict[str, Any], agent: str = "", memory_paths=None) -> Iterator[str]:
    """Check one agent file's blocks (as returned by TomlParser.parse_agent_text)."""
    for section, check in AGENT_CHECKS.items():
        yield from check(config.get(section, {}), config)
    yield from verify_memory(config.get("memory", {}), config, agent, memory_paths)
    yield from verify_agent(config["agent"], config)


def verify_agent_tools(project: Project) -> list[str]:
    """Agent tools (`type = "agent"`) name an agent that exists, and never lead back to the agent using them."""
    problems = []
    targets: dict[str, list[str]] = {}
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
            apply = tool.params.get("apply")
            if apply is not None and not isinstance(apply, bool):
                problems.append(f"{where} 'apply' must be true or false")
            elif apply is False and isolation != "worktree":
                problems.append(f"{where} has apply = false, which needs isolation = \"worktree\": without it the agent "
                                f"changes the files themselves")
            bg = tool.params.get("background")
            if bg is not None and not isinstance(bg, bool):
                problems.append(f"{where} 'background' must be true or false")

    def chain(start: str) -> list[str] | None:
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


def verify_hooks(project: Project) -> list[str]:
    """A hooks.toml that can't be parsed (bad event, bad regex, no command) is reported when an agent turns hooks on."""
    if not any((block := agent.get("agent")) is not None and block.params.get("hooks")
               for agent in project.agents.values()):
        return []
    from modulus.core.hooks import HookSet
    return list(HookSet.for_project(project.root).errors)


def verify_skills(project: Project) -> list[str]:
    """Every skill folder Modulus would look in: each SKILL.md has a name, a description, instructions, and no high-risk security findings."""
    from modulus.core.skills import audit_skill, scan, search_path
    # Skip account-wide external folders (~/.claude/skills, ~/.agents/skills): they are owned by other tools
    # and may contain non-skill subfolders that should not fail this project's `modulus verify`.
    extra = [d for name in project.agents
             if (agent := project.agents[name].get("agent")) is not None
             for d in (agent.params.get("skill_dirs") or [])
             if isinstance(d, str) and not d.startswith("~")]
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
