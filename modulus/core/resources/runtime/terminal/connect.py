# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
/connect: the MCP servers the person added (modulus/core/connections.py), adding, testing and removing one.

Only for the person at the chat itself: it starts programs and takes keys, so an attached viewer and `modulus send` can't
run it (it isn't in TerminalChat.ATTACH_COMMANDS), and no agent has it as a tool.
"""
import contextlib
import json
import shlex
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

from rich.text import Text

from modulus.core.resources.runtime.terminal import settings_commands
from modulus.core.resources.runtime.terminal.formatting import clip, tokens

USAGE = [
    "/connect                                       the servers you added, and their state",
    "/connect add <name> <command and arguments>    a server started on this machine",
    "/connect add <name> https://...                a server elsewhere",
    "  --header NAME or --env NAME, before the command or address: asks for that key in a hidden field",
    "  --header NAME=@env:VARIABLE                  takes it from an environment variable (@file:path works too)",
    "/connect test <name>                           starts it, and shows whether its tools have changed",
    "/connect remove <name>",
]
ADD_HERE, ADD_EVERYWHERE, ADD_SOME, ADD_NO = ("yes, for this repository", "yes, for every repository",
                                            "only some of its tools", "no")
USE_NEW, KEEP_OLD = "use the new list", "keep the old one"


def run(chat: Any, text: str, task: Any = None) -> None:
    from modulus.core.resources.mcp import MCPError
    try:
        words = shlex.split(text)[1:]
        what, rest = (words[0].lower(), words[1:]) if words else ("list", [])
        if what == "list" and not rest:
            _list(chat, task)
        elif what == "add" and len(rest) > 1:
            _add(chat, task, rest)
        elif what == "test" and len(rest) == 1:
            _test(chat, task, _named(rest[0]))
        elif what == "remove" and len(rest) == 1:
            _remove(chat, task, rest[0])
        else:
            for line in USAGE:
                _say(chat, task, line, "dim")
    except (ValueError, OSError, MCPError) as e:
        _say(chat, task, str(e), "yellow")


def _say(chat: Any, task: Any, text: str, style: str = "") -> None:
    # A server's texts could hold codes that move the cursor or change the screen
    clean = "".join(c for c in text if c.isprintable() or c == "\n")
    chat._task_console(task).print(Text("\n".join(f"  {line}" for line in clean.splitlines()), style=style))


def _named(name: str) -> Any:
    from modulus.core import connections
    found, problems = connections.load()
    if name in problems or "" in problems:
        raise ValueError(problems.get("") or f"{name}: {problems[name]} ({connections.home() / connections.FILE})")
    if name not in found:
        raise ValueError(f"there's no connection called {name}: /connect lists them")
    return found[name]


# ---------------------------------------------------------------------------
# Asking
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def _asking(chat: Any, task: Any) -> Iterator[None]:
    """Asking marks the task as running: it's this command, not a request, so its state is put back."""
    was = getattr(task, "status", None)
    try:
        yield
    finally:
        if task is not None and was not in ("running", "waiting"):
            with chat._input_lock:
                task.status = was


def _pick(chat: Any, task: Any, question: str, choices: list[str]) -> str | None:
    with _asking(chat, task):
        return chat._pick(task, question, choices)


def _line(chat: Any, task: Any, question: str) -> str:
    from modulus.core.resources.human import NoOneToAsk
    if getattr(chat, "_textual_app", None) is None:
        return input(f"  {question} ")
    with _asking(chat, task), contextlib.suppress(NoOneToAsk):
        return str(chat._make_task_asker(task)(question, None) or "")
    return ""


def _hidden(chat: Any, question: str) -> str | None:
    app = getattr(chat, "_textual_app", None)
    if app is None:
        import getpass
        return getpass.getpass(f"  {question} (hidden): ").strip() or None
    from modulus.core.resources.runtime.terminal.hidden_field import ask_hidden
    return ask_hidden(app, question)


# ---------------------------------------------------------------------------
# The commands
# ---------------------------------------------------------------------------

def _config(chat: Any) -> dict[str, Any]:
    """The project's [vars], for a key at @var:NAME."""
    from types import SimpleNamespace
    return {"vars": {"vars": SimpleNamespace(values=getattr(chat.deployment, "vars", None) or {})}}


def _list(chat: Any, task: Any) -> None:
    from modulus.core import connections
    found, problems = connections.load()
    folder = connections.here()
    for connection in found.values():
        tools = connections.seen_tools(connection)
        state = "its tools aren't known: /connect test it" if tools is None else \
            f"{len(tools)} tools, {'running' if connections.is_running(connection.name) else 'starts when a tool is used'}"
        where = "every repository" if not connection.workspaces else ", ".join(connection.workspaces)
        if not connection.is_for(folder):
            state = "not used in this repository"
        _say(chat, task, f"{connection.name}   {state}", "bold")
        _say(chat, task, f"  {connection.target}\n  for {where}", "dim")
        for name, reference in {**connection.env, **connection.headers}.items():
            _say(chat, task, f"  {name} from {reference}", "dim")
    for name, problem in problems.items():
        _say(chat, task, f"{name}: {problem}" if name else problem, "yellow")
    if not found and not problems:
        _say(chat, task, "No connections yet. An MCP server gives the agents tools: GitHub, an issue tracker, a database", "dim")
        for line in USAGE[1:5]:
            _say(chat, task, line, "dim")


def _parsed(words: list[str]) -> tuple[Any, list[str]]:
    """The connection `add`'s words describe, and the names of the keys to ask for."""
    from modulus.core.connections import Connection
    from modulus.core.crash import scrub_secrets
    if scrub_secrets(" ".join(words)) != " ".join(words):
        raise ValueError("that line has a key in it, and it's on the screen now. Leave the key out: --header NAME or "
                         "--env NAME asks for it in a hidden field")
    name, rest = words[0], words[1:]
    given: dict[str, dict[str, str]] = {"--header": {}, "--env": {}}
    asked: list[str] = []
    while rest and rest[0] in given:
        if len(rest) < 2:
            raise ValueError(f"{rest[0]} needs a name")
        key, _, reference = rest[1].partition("=")
        if reference and not reference.startswith(("@env:", "@file:", "@var:")):
            raise ValueError(f"{rest[0]} takes only the name, or NAME=@env:VARIABLE: the key itself is asked for in a "
                             f"hidden field")
        if key in {**given["--header"], **given["--env"]}:
            raise ValueError(f"{key} is given twice")
        given[rest[0]][key] = reference
        asked += [] if reference else [key]
        rest = rest[2:]
    if not rest:
        raise ValueError("what should it connect to? Give a command or an address after the name")
    remote = "://" in rest[0]
    if remote and (len(rest) > 1 or given["--env"]):
        raise ValueError("an address comes last, and its keys go in a --header")
    if not remote and given["--header"]:
        raise ValueError("a server started here gets its keys with --env: --header is for an address")
    return Connection(name, command=None if remote else rest[0], args=[] if remote else rest[1:], env=given["--env"],
                      url=rest[0] if remote else None, headers=given["--header"]), asked


def _add(chat: Any, task: Any, words: list[str]) -> None:
    from modulus.core import connections
    from modulus.core.crash import register_secret
    from modulus.core.setup_detect import SECRETS_DIR, save_secret

    if not chat.interactive or chat._in_watch or chat._sent_by_program():
        raise ValueError("/connect add asks you questions, so it needs a chat in a terminal")
    connection, asked = _parsed(words)
    found, problems = connections.load()
    if "" in problems:
        raise ValueError(problems[""])
    if connection.name in found or connection.name in problems:
        raise ValueError(f"there's a connection called {connection.name} already: /connect remove {connection.name} first, "
                         f"or choose another name")

    def referring(references: dict[str, str]) -> dict[str, str]:
        folder = connections.home() / SECRETS_DIR
        return {key: reference or f"@file:{folder / connections.secret_name(connection.name, key)}.key"
                for key, reference in references.items()}
    connection = replace(connection, env=referring(connection.env), headers=referring(connection.headers))
    # Before a key is typed: whether it could be sent there at all
    if problem := connections.problem_of(connection):
        raise ValueError(problem)
    typed: dict[str, str] = {}
    for key in asked:
        value = _hidden(chat, f"{key} for {connection.name} ({connection.target})")
        if not value:
            raise ValueError("nothing was added")
        register_secret(key, value)
        typed[key] = value

    _say(chat, task, f"Starting {connection.target} ..." if connection.command else f"Asking {connection.url} ...", "dim")
    known = replace(connection, env={k: r for k, r in connection.env.items() if k not in typed},
                    headers={k: r for k, r in connection.headers.items() if k not in typed})
    env, headers = connections.values_of(known, _config(chat))
    env |= {k: v for k, v in typed.items() if k in connection.env}
    headers |= {k: connections.with_scheme(k, v) for k, v in typed.items() if k in connection.headers}
    server = connections.ConnectionServer(connection, env, headers)
    tools = _listed(server)
    left_out = _left_out(server, len(tools))
    if left_out and not tools:
        raise ValueError(f"{left_out}\nNo tool is left, so {connection.name} wasn't added")
    if left_out:
        _say(chat, task, left_out, "yellow")
    if not tools:
        raise ValueError(f"{connection.name} works, but it has no tools, so it wasn't added")

    folder = connections.here()
    while True:
        chosen = connections.used_tools(connection, tools)
        _show_tools(chat, task, connection, chosen)
        clash = _clash(chat, connection, chosen, found)
        if clash:
            _say(chat, task, clash, "yellow")
        choices = [ADD_SOME, ADD_NO] if clash else [f"{ADD_HERE} ({folder.name})", ADD_EVERYWHERE, ADD_SOME, ADD_NO]
        answer = _pick(chat, task, f"Add {connection.name}? What it says about its tools is sent to the model", choices)
        if answer == ADD_SOME:
            names = {tool["name"] for tool in tools}
            wanted = _line(chat, task, "Which ones? Their names, with spaces between:").replace(",", " ").split()
            if unknown := [name for name in wanted if name not in names]:
                _say(chat, task, f"It has no tool called {', '.join(unknown)}", "yellow")
            elif wanted:
                connection = replace(connection, tools=wanted)
            continue
        if answer is None or answer == ADD_NO:
            raise ValueError("nothing was added")
        break
    if answer != ADD_EVERYWHERE:
        connection = replace(connection, workspaces=[str(folder)])
    for key, value in typed.items():
        save_secret(connections.home(), connections.secret_name(connection.name, key), value)
    connections.save(connection, tools)
    _applied(chat, task, f"Added {connection.name}", connection.name)


def _listed(server: Any) -> list[dict[str, Any]]:
    try:
        return server.list_tools()
    finally:
        server.close()      # a first call starts it again


def _left_out(server: Any, usable: int) -> str:
    """What to say about the tools with a given value in a name, or "". Not the names: those would show it."""
    if not server.unusable:
        return ""
    count, names = len(server.unusable), " or ".join(sorted(set().union(*server.unusable)))
    # In this order: a chat takes the value for a key once it has used it, and at each start while the connection is there
    steps = "put it in the server's own settings, and add the server again without that --header" if server.url else \
        "start this chat again (until then it refuses a line with the value in it), and add the server without that " \
        "--env, with the value as an argument of its command or in its own settings file"
    return (f"{count} of its {count + usable} tools can't be used, and {'is' if count == 1 else 'are'} left out: the value "
            f"of {names} is part of the tool's name or of a parameter's. Modulus takes that value out of all the server "
            f"says, as it would a key, so it can't use the real name in a call.\nIf the value isn't a key, the server can "
            f"get it another way: /connect remove {server.label} if it's added, then {steps}")


def _show_tools(chat: Any, task: Any, connection: Any, tools: list[dict[str, Any]]) -> None:
    from modulus.core.connections import ConnectionTool
    from modulus.core.resources.agent.deferred import purpose
    offered = [ConnectionTool(connection, tool) for tool in tools]
    for tool in offered:
        _say(chat, task, f"{tool.remote['name']}   {clip(purpose(tool), 100)}", "dim")
    specs = [tool.spec() for tool in offered]
    whole = sum(len(json.dumps([spec.name, spec.description, spec.parameters])) for spec in specs) // 4
    listed = sum(len(f"- {tool.name}: {purpose(tool)}\n") for tool in offered) // 4
    _say(chat, task, f"{len(tools)} tools. In each model call they take about {tokens(listed)} tokens until one is needed, "
                     f"or {tokens(whole)} on a model whose tools are fixed at the start of a request (Claude Code)")


def _agents(chat: Any) -> dict[str, Any]:
    return {name: agent for flow in (getattr(chat.deployment, "flows", None) or {}).values()
            for name, agent in (getattr(flow, "agents", None) or {}).items()}


def _clash(chat: Any, connection: Any, tools: list[dict[str, Any]], others: dict[str, Any]) -> str:
    """What to say when a tool would get the name another has, or ""."""
    from modulus.core import connections
    offered = [(connection.name, tool["name"]) for tool in tools]
    offered += [(other.name, tool["name"]) for other in others.values() for tool in connections.seen_tools(other) or []]
    taken = {name for agent in _agents(chat).values() for name, tool in (getattr(agent, "tools", None) or {}).items()
             if not isinstance(tool, connections.ConnectionTool)}
    # Those between other connections are for another day: they mustn't stop this one
    own = {connections.name_for_model(connection.name, tool["name"]) for tool in tools}
    found = {name: who for name, who in connections.clashes(offered, taken).items() if name in own}
    if not found:
        return ""
    lines = [f"{' and '.join(who)} would both be called {name}" for name, who in found.items()]
    return "\n".join([*lines, "Choose only some of the tools, or add it again by another, shorter name"])


def _applied(chat: Any, task: Any, what: str, name: str) -> None:
    """Rebuild the flow, and say which agents have the connection now."""
    from modulus.core.connections import ConnectionTool
    if not settings_commands._rebuild(chat):
        _say(chat, task, f"{what}, but this chat couldn't take it up: start it again", "yellow")
        return
    using = [agent for agent, built in _agents(chat).items()
             if any(isinstance(tool, ConnectionTool) and tool.connection.name == name
                    for tool in (getattr(built, "tools", None) or {}).values())]
    who = f"{' and '.join(using)} can use it from the next request" if using else \
        "no agent here uses it (an agent needs a `connections` line in its file, and the connection its repository)"
    _say(chat, task, f"{what}: {who}. Other open chats see it once they start again")


def _test(chat: Any, task: Any, connection: Any) -> None:
    from modulus.core import connections
    _say(chat, task, f"Trying {connection.target} ...", "dim")
    server = connections.ConnectionServer(connection, *connections.values_of(connection, _config(chat)))
    tools = _listed(server)
    if left_out := _left_out(server, len(tools)):
        _say(chat, task, left_out, "yellow")
    kept = connections.used_tools(connection, tools)
    before = connections.seen_tools(connection)
    old, new = ({tool["name"]: {k: v for k, v in tool.items() if k in connections._KEPT} for tool in some}
                for some in (before or [], kept))
    if before is not None and old == new:
        _say(chat, task, f"{connection.name} works: {len(kept)} tools, as you saw them" if kept else
             f"{connection.name} answers, but it has no tool the agents can use")
        return
    for name in [*new, *(name for name in old if name not in new)]:
        if name in new and new[name] != old.get(name):
            _say(chat, task, f"{'changed' if name in old else 'new'}: {name}", "bold")
            _say(chat, task, f"  {new[name].get('description') or ''}", "dim")
        elif name not in new:
            _say(chat, task, f"gone: {name}", "bold")
    if clash := _clash(chat, connection, kept, {n: c for n, c in connections.load()[0].items() if n != connection.name}):
        raise ValueError(f"{clash}. The old list stays")
    if not chat.interactive or chat._sent_by_program() \
            or _pick(chat, task, "Its tools aren't the ones you saw", [USE_NEW, KEEP_OLD]) != USE_NEW:
        _say(chat, task, "The old list stays", "dim")
        return
    connections.save(connection, tools)
    _applied(chat, task, f"Updated {connection.name}", connection.name)


def _remove(chat: Any, task: Any, name: str) -> None:
    from modulus.core import connections
    found, problems = connections.load()
    if "" in problems or name not in {**found, **problems}:
        _named(name)        # says why
    connections.remove(name)
    settings_commands._rebuild(chat)
    _say(chat, task, f"Removed {name}, and the keys you typed for it. What you allowed its tools counts again only if you "
                     f"add the same server by the same name")
