# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Chat commands that change a setting for this session: /effort, /compact <size>, /turns, /set for any [vars]
value or agent setting, and the commands a flow declares for its own settings (`settings` on its terminal.chat
node: the code agent's /review, /tests, /sandbox ...). /settings lists them.

Each one without a value shows the current one; `default` puts the file's value back. Changes go to
modulus.core.settings, and the flow is rebuilt at once so the next request uses them; [vars] that tools read as
they run (the code agent's) apply mid-request too.

One setting can be the chat's mode (`status`, see flow_commands): the status line shows it and shift+tab cycles it.
"""

import os
import threading
from typing import Any

from rich.text import Text

from modulus.core import settings
from modulus.core.text import whole_number

DEFAULT_WORDS = ("default", "reset", "unset")

# Commands that set one agent setting for every agent: (param, what it is)
AGENT_COMMANDS: dict[str, tuple[str, str]] = {
    "/compact": ("compact_at", "tokens a request may reach before older work is shortened"),
    "/turns": ("max_tool_iterations", "rounds of tool calls an agent may make per request"),
}
COMMANDS = ("/settings", "/set", "/effort", *AGENT_COMMANDS)


def chat_node_settings(chat: Any) -> dict[str, Any]:
    """The flow's terminal.chat node's settings (its params), or {}."""
    deployment = getattr(chat, "deployment", None)
    nodes = getattr(getattr(deployment, "config", None), "nodes", None) or {}
    node = nodes.get(getattr(chat, "node", None)) if hasattr(nodes, "get") else None
    params = getattr(node, "params", None)
    return params if isinstance(params, dict) else {}


def flow_commands(chat: Any) -> dict[str, dict[str, Any]]:
    """
    The setting commands the flow declares on its chat node, by command: `settings = {review = {var =
    "REVIEW_LINES", number = true, off = "0", help = "..."}, tests = {var = "TEST_SCOPE", values = [...]}}`.

    A setting with `values` can also have `describe` (a line on each value), `command = "permissions mode"` (a command
    and subcommand it answers to as well), `status = "{value} mode"` (it's the chat's mode: how the status line shows
    it), `env = true` (its tools read the environment before the file), and `reads_as` (what its tools take other
    values for: "" when unset, "*" for any other). One with `command` can have `subcommands`, functions of the flow's
    beside the setting (`suggest = {function = "functions/x.suggest", help = "..."}`, and `args = "<n>"` for one that
    takes something): each gets what was typed after it, and returns what to print. `note`: a function of the flow's whose
    text, if any, is shown with the setting's values.
    """
    declared = chat_node_settings(chat).get("settings")
    commands: dict[str, dict[str, Any]] = {}
    longer: dict[str, dict[str, Any]] = {}
    for name, spec in (declared.items() if isinstance(declared, dict) else []):
        if isinstance(spec, dict) and isinstance(spec.get("var"), str) and f"/{name}" not in COMMANDS:
            commands[f"/{name}"] = spec
            words = str(spec.get("command") or "").lower().split()
            if len(words) == 2 and f"/{words[0]}" not in COMMANDS:
                longer[f"/{words[0]}"] = {**spec, "subcommand": words[1], "short": f"/{name}"}
    return {**longer, **commands}


def help_rows(chat: Any) -> list[tuple[str, str]]:
    """The flow's setting commands as /help shows them."""
    rows = []
    for command, spec in flow_commands(chat).items():
        allowed = " | ".join(spec.get("values") or []) or (
            "a number" if spec.get("number") else "a folder to add" if spec.get("folders") else "a value")
        if spec.get("subcommand"):
            rows.append((command, f"{spec['subcommand']} {allowed}: the same as {spec['short']}"))
            for name, extra in _subcommands(spec).items():
                takes = f" {extra['args']}" if extra.get("args") else ""
                rows.append((f"{command} {name}", f"{takes.strip() + ': ' if takes else ''}{extra.get('help') or name}"))
            continue
        rows.append((command, f"{spec.get('help') or spec['var']} ({spec['var']}: {allowed}; this chat)"))
    mode = _mode_setting(chat)
    if mode is not None:
        rows.append(("shift+tab", f"the next of {', '.join(mode['values'])}: {mode.get('help') or mode['var']}"))
    return rows


def _subcommands(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    declared = spec.get("subcommands")
    return {str(name).lower(): extra for name, extra in (declared.items() if isinstance(declared, dict) else [])
            if isinstance(extra, dict) and extra.get("function")}


def declared_setting(params: dict[str, Any], name: str) -> dict[str, Any] | None:
    """The setting a terminal.chat node with these `params` declares as `name`, or None."""
    declared = params.get("settings")
    spec = declared.get(name) if isinstance(declared, dict) else None
    return spec if isinstance(spec, dict) and isinstance(spec.get("var"), str) else None


def set_at_start(params: dict[str, Any], name: str, value: str) -> None:
    """
    Set a flow's setting before its chat starts (`modulus run --approvals`), with the values and checks of the chat's
    own command. ValueError for a value the command wouldn't take, or a flow without the setting.
    """
    spec = declared_setting(params, name)
    if spec is None:
        raise ValueError(f"--{name}: this flow has no terminal chat with a /{name} setting")
    settings.set_var(spec["var"], _taken(f"--{name}", spec, value.strip().lower()))


def _taken(command: str, spec: dict[str, Any], word: str) -> str | None:
    """What `word` sets a flow's setting to (None: the file's value back). ValueError when it isn't one it takes."""
    allowed = [str(v) for v in spec.get("values") or []]
    if word in DEFAULT_WORDS:
        return None
    if word == "off" and "off" in spec:
        word = str(spec["off"])
    if spec.get("number") and not allowed:
        if whole_number(word) is None:
            raise ValueError(f"{command} takes a number{', off' if 'off' in spec else ''}, or default")
    elif allowed and word not in allowed:
        raise ValueError(f"{command} takes {', '.join(allowed)} or default")
    return word


def _said_by(chat: Any, function: str, args: str = "") -> str:
    """What a function the flow declares returns, run as part of the chat's session."""
    from modulus.core.functions import load_function
    from modulus.core.sessions.bus import with_session_context

    with with_session_context(str(getattr(chat, "session_id", None) or ""), 1, os.environ.get("MODULUS_CWD") or os.getcwd(),
                              str(getattr(chat, "conversation", None) or "")):
        return "\n".join(f"  {line}" for line in str(load_function(function)(args)).splitlines())


def _run_subcommand(chat: Any, command: str, spec: dict[str, Any], args: list[str]) -> None:
    """Run a function the flow declares as a subcommand, and print what it returns."""
    extra = _subcommands(spec)[args[0].lower()]
    if extra.get("args") and len(args) < 2:
        raise ValueError(f"{command} {args[0]} takes {extra['args']}: {extra.get('help') or ''}. "
                         f"For the setting: {command} {spec['subcommand']} {' | '.join(map(str, spec.get('values') or []))}")
    chat.console.print(Text(_said_by(chat, str(extra["function"]), " ".join(args[1:]))))


def handles(chat: Any, command: str) -> bool:
    return command in COMMANDS or command in flow_commands(chat)


# Agent settings and the Agent attribute that holds each, for showing what's in force
_ATTRIBUTES = {"compact_at": "compact_at", "max_tool_iterations": "max_iter", "stall_timeout": "stall_timeout",
               "max_cost": "max_cost", "tool_timeout": "tool_timeout"}


def _size(n: Any) -> str:
    """A token count for people: 60k, 1.5M."""
    if not isinstance(n, (int, float)):
        return str(n)
    if n >= 1_000_000:
        return f"{n / 1_000_000:g}M"
    if n >= 1_000:
        return f"{n / 1_000:g}k"
    return str(int(n))


def run(chat: Any, command: str, args: list[str]) -> None:
    """Run one of COMMANDS for `chat` (a TerminalChat)."""
    out = chat.console
    try:
        if command == "/settings":
            show(chat)
            return
        if command == "/effort":
            _effort(chat, args)
        elif command == "/set":
            _set(chat, args)
        elif command in flow_commands(chat):
            _var_command(chat, command, args)
        elif command in AGENT_COMMANDS:
            _agent_command(chat, command, args)
    except ValueError as e:
        out.print(Text(f"  {e}", style="yellow"))


def rebuild_flow(chat: Any) -> bool:
    """Rebuild the flow with the changed settings, so the next request uses them. False when it couldn't."""
    apply = getattr(chat.source, "apply_settings", None)
    if apply is None:
        return True
    result = apply()
    if result.get("ok"):
        return True
    for problem in result.get("problems", ["couldn't apply the change"]):
        chat.console.print(Text(f"  {problem}", style="yellow"))
    return False


def running(chat: Any) -> bool:
    """Whether any task of the chat has a request going."""
    tasks = getattr(chat, "tasks", None)
    if tasks is None:
        return False
    with chat._input_lock:
        return any(t.status in ("running", "waiting") for t in tasks.tasks.values())


def _done(chat: Any, what: str, live: bool) -> None:
    """Say what changed, and when it takes effect."""
    when = "now" if live or not running(chat) else "from the next request (the running one keeps its settings)"
    chat.console.print(Text.assemble(("  ", ""), (what, "bold"), (f" for this chat, {when}", "dim")))


def _effort(chat: Any, args: list[str]) -> None:
    if not args:
        level = settings.effort()
        chat.console.print(Text.assemble(("  Effort: ", "dim"), (level, "bold"),
                                         ("  (low, medium or high: /effort high; /settings shows what each sets)",
                                          "dim")))
        return
    word = args[0].lower()
    level = None if word in DEFAULT_WORDS else word
    extra = chat_node_settings(chat).get("effort")
    applied = settings.set_effort(level, extra if isinstance(extra, dict) else None)
    if rebuild_flow(chat):
        parts = [f"{k}={v}" for k, v in [*applied["vars"].items(), *applied["agents"].items()]]
        _done(chat, f"Effort {level or 'medium'}", live=False)
        if parts:
            chat.console.print(Text(f"  {', '.join(parts)}", style="dim"))


def _value(chat: Any, spec: dict[str, Any]) -> str | None:
    """What a flow's setting is now, as the tools that read it take it (its `env` and `reads_as`)."""
    name = spec["var"]
    value = settings.var(name) or (os.environ.get(name) if spec.get("env") else None) or _var_value(chat, name)
    reads_as = spec.get("reads_as")
    if not isinstance(reads_as, dict):
        return value
    value = (value or "").strip().lower()
    return value if value in spec.get("values", []) else reads_as.get(value, reads_as.get("*", value))


def _mode_setting(chat: Any) -> dict[str, Any] | None:
    """The setting the flow declares as the chat's mode (`status`), or None."""
    return next((spec for spec in flow_commands(chat).values()
                 if isinstance(spec.get("status"), str) and spec.get("values")), None)


def _mode_text(chat: Any, spec: dict[str, Any]) -> str:
    return spec["status"].replace("{value}", _value(chat, spec) or "(not set)")


def mode_text(chat: Any) -> str | None:
    """The chat's mode for the status line (`auto mode`), or None for a flow that doesn't declare one."""
    spec = _mode_setting(chat)
    return None if spec is None else _mode_text(chat, spec)


def cycle_mode(chat: Any) -> bool:
    """Go to the chat's next mode. False for a flow that doesn't declare one."""
    spec = _mode_setting(chat)
    if spec is None:
        return False
    values = [str(v) for v in spec["values"]]
    now = _value(chat, spec)
    settings.set_var(spec["var"], values[(values.index(now) + 1) % len(values)] if now in values else values[0])
    _done(chat, _mode_text(chat, spec), live=True)
    # Tools read the new value from here on; the rebuild, for what's built from it, mustn't hold up the keyboard
    threading.Thread(target=rebuild_flow, args=(chat,), name="modulus-apply-mode", daemon=True).start()
    return True


def _show_values(chat: Any, command: str, spec: dict[str, Any]) -> None:
    """A setting's value now, and a line on each value it takes."""
    from rich.padding import Padding
    from rich.table import Table

    now = _value(chat, spec)
    keys = "; shift+tab cycles them" if spec.get("status") else ""
    chat.console.print(Text.assemble((f"  {spec.get('help') or spec['var']}: ", "dim"), (now or "(not set)", "bold"),
                                     (f"  ({spec['var']}; {command} <value> or default{keys})", "dim")))
    grid = Table.grid(padding=(0, 2))
    grid.add_column(no_wrap=True)
    grid.add_column(style="dim")
    for value in map(str, spec["values"]):
        grid.add_row(Text(value, style="bold" if value == now else ""), str(spec["describe"].get(value, "")))
    chat.console.print(Padding(grid, (0, 0, 0, 4)))
    if spec.get("status"):
        # The mode says what's asked about; these are what the person's requests allowed on top of it
        for task in list(chat.tasks.tasks.values()):
            if task.scope is not None:
                chat.console.print(Text(f"  Task #{task.id}'s job may, without asking (@scope): {task.scope}", style="dim"))
    if spec.get("note") and (note := _said_by(chat, str(spec["note"]))):
        chat.console.print(Text(note, style="dim"))
    if spec.get("subcommand"):
        base = command.split()[0]
        for name, extra in _subcommands(spec).items():
            takes = f" {extra['args']}" if extra.get("args") else ""
            chat.console.print(Text(f"  {base} {name}{takes}: {extra.get('help') or name}", style="dim"))


def _var_command(chat: Any, command: str, args: list[str]) -> None:
    spec = flow_commands(chat)[command]
    name, allowed = spec["var"], [str(v) for v in spec.get("values") or []]
    what = spec.get("help") or name
    subcommand = spec.get("subcommand")
    if subcommand:
        if args and args[0].lower() in _subcommands(spec):
            _run_subcommand(chat, command, spec, args)
            return
        if args and args[0].lower() != subcommand:
            others = "".join(f", or {name}" for name in _subcommands(spec))
            raise ValueError(f"{command} takes {subcommand}: {command} {subcommand} {' | '.join(allowed)}{others}")
        command, args = f"{command} {subcommand}", args[1:]
    if spec.get("folders"):
        _folders_command(chat, command, name, " ".join(args).strip("'\""))
        return
    if not args and allowed and isinstance(spec.get("describe"), dict):
        _show_values(chat, command, spec)
        return
    if not args:
        chat.console.print(Text.assemble((f"  {what}: ", "dim"), (_value(chat, spec) or "(not set)", "bold"),
                                         (f"  ({name}; " + (" | ".join(allowed) if allowed else "a number")
                                          + " | default)", "dim")))
        return
    settings.set_var(name, _taken(command, spec, args[0].lower()))
    if rebuild_flow(chat):
        _done(chat, f"{name} = {_value(chat, spec) or '(not set)'}", live=True)


def _folders_command(chat: Any, command: str, name: str, given: str) -> None:
    """A setting that lists folders (`folders = true`): each use adds one, and without one it lists them."""
    from pathlib import Path

    listed = [f for f in (settings.var(name) or "").split(os.pathsep) if f]
    if not given:
        started = [f"{f} (from {name} in the environment)" for f in os.environ.get(name, "").split(os.pathsep) if f]
        shown = "\n".join(f"  {f}" for f in [*listed, *started]) or f"  No folders added ({command} <path> adds one, for this chat)"
        chat.console.print(Text(shown, style="dim"))
        return
    if given.lower() in DEFAULT_WORDS:
        listed = []
    else:
        base = Path(os.environ.get("MODULUS_CWD") or os.getcwd())
        folder, home = (base / os.path.expanduser(given)).resolve(), Path.home().resolve()
        if not folder.is_dir():
            raise ValueError(f"{folder} {'is a file, not a folder' if folder.exists() else 'does not exist'}")
        if folder == home or folder in home.parents or folder == Path(folder.anchor):
            raise ValueError(f"{folder} is too broad: it holds nearly everything. Add the folder you mean inside it")
        if os.pathsep in str(folder):
            raise ValueError(f"{folder} can't be added: its name has a {os.pathsep!r} in it")
        listed = [*(f for f in listed if f != str(folder)), str(folder)]
    settings.set_var(name, os.pathsep.join(listed) or None)
    if rebuild_flow(chat):
        _done(chat, f"{name} = {', '.join(listed) or '(none)'}", live=True)


def _agent_command(chat: Any, command: str, args: list[str]) -> None:
    param, what = AGENT_COMMANDS[command]
    if not args:
        _show_agent_param(chat, param, what)
        return
    word = args[0].lower()
    if word in DEFAULT_WORDS:
        settings.set_agent_param(param, None)
    else:
        value = settings.parse_size(word, zero=param == "compact_at")
        settings.set_agent_param(param, value)
    if rebuild_flow(chat):
        value = settings.all_agent_params().get(param)
        shown = (_size(value) if param == "compact_at" else str(value)) if value is not None else "each agent's own"
        _done(chat, f"{param} = {shown}{_managed_limit(chat, param, value)}", live=False)


def _managed_limit(chat: Any, param: str, value: Any) -> str:
    """What a `compact_at` comes to for the agents whose model shortens its conversation itself, when that's another size."""
    if param != "compact_at" or not value:
        return ""
    real = [getattr(getattr(agent, "llm", None), "compact_limit", None) for agent in agents_by_name(chat).values()]
    limits = {limit(value) for limit in real if callable(limit)} - {value}
    shown = " or ".join(sorted("its own limit" if n is None else _size(n) for n in limits))
    return f" (under Claude Code: {shown})" if shown else ""


def _set(chat: Any, args: list[str]) -> None:
    if not args:
        show(chat)
        return
    name = args[0]
    value = " ".join(args[1:]).strip()
    # NAME (upper case) is a [vars] value; param or agent.param an agent setting
    if name.isupper() or (name.replace("_", "").isupper()):
        if not value:
            chat.console.print(Text.assemble((f"  {name}: ", "dim"), (_var_value(chat, name) or "(not set)", "bold")))
            return
        settings.set_var(name, None if value.lower() in DEFAULT_WORDS else value)
        if rebuild_flow(chat):
            _done(chat, f"{name} = {_var_value(chat, name) or '(not set)'}", live=True)
        return
    agent, _, param = name.rpartition(".")
    if not value:
        _show_agent_param(chat, param, param, only=agent or None)
        return
    parsed = None if value.lower() in DEFAULT_WORDS else 0 if param == "compact_at" and value == "0" else _parse_value(value)
    settings.set_agent_param(param, parsed, agent or None)
    if rebuild_flow(chat):
        _done(chat, f"{name} = {value}{_managed_limit(chat, param, parsed)}", live=False)


def _parse_value(text: str) -> Any:
    """A setting's value from what was typed: a size or number, true or false, else the text."""
    lowered = text.lower()
    if lowered in ("true", "on", "yes"):
        return True
    if lowered in ("false", "off", "no"):
        return False
    try:
        return settings.parse_size(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return text


def _var_value(chat: Any, name: str) -> str | None:
    changed = settings.var(name)
    if changed is not None:
        return changed
    values = getattr(getattr(chat, "deployment", None), "vars", None) or {}
    value = values.get(name)
    return None if value in (None, "") else str(value)


def agents_by_name(chat: Any) -> dict[str, Any]:
    """The agents of the deployment's flows. Of two with the same name, the first flow's."""
    agents: dict[str, Any] = {}
    for flow in (getattr(chat.deployment, "flows", None) or {}).values():
        for name, agent in (getattr(flow, "agents", None) or {}).items():
            agents.setdefault(name, agent)
    return agents


def _agent_values(chat: Any, param: str, only: str | None = None) -> str:
    """What each agent has for `param` now: `code 60.0k · code_ask 60.0k`."""
    attribute = _ATTRIBUTES.get(param, param)
    rows = []
    for name, agent in sorted(agents_by_name(chat).items()):
        if only and name != only:
            continue
        limit = getattr(agent, "compact_limit", None) if param == "compact_at" else None
        value = limit() if callable(limit) else getattr(agent, attribute, None)
        if value is None:
            continue
        rows.append(f"{name} {_size(value) if param == 'compact_at' else value}")
    return " · ".join(rows) or "(not set)"


def _show_agent_param(chat: Any, param: str, what: str, only: str | None = None) -> None:
    chat.console.print(Text.assemble((f"  {what}: ", "dim"), (_agent_values(chat, param, only), "bold")))


def show(chat: Any) -> None:
    """/settings: each setting command with what's in force, and what this chat changed."""
    from rich.padding import Padding
    from rich.table import Table

    # A grid, so long values wrap under their own column instead of at the left edge
    grid = Table.grid(padding=(0, 2))
    grid.add_column(no_wrap=True, style="bold")
    grid.add_column()
    grid.add_column(style="dim")
    grid.add_row("/effort", settings.effort(), "low, medium or high: model effort, compaction and the flow's own")
    for command, (param, what) in AGENT_COMMANDS.items():
        grid.add_row(command, _agent_values(chat, param), what)
    for command, spec in flow_commands(chat).items():
        if spec.get("subcommand"):
            continue     # the same setting as its short command
        grid.add_row(command, _value(chat, spec) or "(not set)",
                     f"{spec.get('help') or spec['var']} ({spec['var']})")
    out = chat.console
    out.print(Padding(grid, (0, 0, 0, 2)))
    changed = [f"{k}={v}" for k, v in settings.all_vars().items()]
    changed += [f"{k}={v}" for k, v in settings.all_agent_params().items()]
    out.print(Padding(Text(f"Changed for this chat: {', '.join(changed) if changed else 'nothing'}", style="dim"),
                      (0, 0, 0, 2)))
    out.print(Padding(Text("/set NAME value changes any [vars] value (NAME) or agent setting (compact_at, "
                           "code.max_tool_iterations); /set NAME default puts the file's back", style="dim"),
                      (0, 0, 0, 2)))
