# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Modulus Flow's tools (agents/flow.toml) and the checks its flow runs (flows/building.toml).

The tools read and write this project's files: agents, flows, prompts and functions.
Every file is checked as it's written, the same way `modulus verify` checks it, and Flow is
told what's wrong so it can fix it. try_flow runs a flow it built on an example, to see it work.
Flow's and the code agent's own files can't be changed through them (copy them to new names).
"""
import ast
import json
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, Literal

from modulus.core.resources.tool import function

ROOT = Path(__file__).resolve().parent.parent
WRITABLE = ("agents", "flows", "prompts", "functions")
TOML_KINDS = {"agents": "agent", "flows": "flow"}
# Changing these while Flow runs would change it under its own feet; the code agent's are protected so
# a new coding agent is built beside it (code2), and the one that works stays as it is
_CODE_AGENTS = ("code", "code_ask", "code_explore", "code_quick", "code_review", "code_triage", "code_worker",
                "modulus", "coordinator")
PROTECTED = {"agents/flow.toml", "agents/flow_review.toml", "flows/building.toml", "flows/flow.toml",
             "prompts/flow.prompt", "prompts/flow_review.prompt", "functions/flow.py", "functions/code.py",
             "flows/code.toml", "flows/coding.toml", "flows/modulus.toml", "flows/working.toml",
             *(f"agents/{n}.toml" for n in _CODE_AGENTS), *(f"prompts/{n}.prompt" for n in _CODE_AGENTS)}
# Model tiers agents can use, from modulus.toml's [vars]
TIERS = {"cheap": "MODEL_CHEAP", "mid": "MODEL_MID", "strong": "MODEL_STRONG"}
# What one try_flow run may cost, in dollars
TRY_FLOW_COST = 0.50
MAX_READ = 20000
# Tools try_tool ran without an error, with when their file last changed: the build check wants every
# tool written during a request tried after its last change
TRIED = ROOT / ".modulus" / "flow" / "tried.json"
FILE_CLOCK_SLACK = 0.1


def _problems(overrides=None) -> list[str]:
    """Every problem in the project, as `modulus verify` reports them ("path: what's wrong")."""
    from modulus.cli.commands.verify import verify_project
    from modulus.core.project import load_project
    return verify_project(load_project(ROOT, overrides))


def _relative(path: str) -> str:
    """A path inside the project, relative to it. Raises ValueError for anything outside it."""
    target = (ROOT / path.strip().lstrip("/")).resolve()
    if target == ROOT or ROOT not in target.parents:
        raise ValueError(f"'{path}' isn't inside the project")
    relative = target.relative_to(ROOT).as_posix()
    if relative.startswith(".") or "/." in relative:
        raise ValueError(f"'{path}' is one of Modulus's own files")
    return relative


def _functions_in(path: Path) -> list[str]:
    """The top-level functions in a Python file, with the first line of their docs (without running it)."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as e:
        return [f"(can't read: {e})"]
    found = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
            doc = (ast.get_docstring(node) or "").strip().splitlines()
            for decorator in node.decorator_list:
                if isinstance(decorator, ast.Call) and decorator.args and isinstance(decorator.args[0], ast.Constant):
                    doc = [str(decorator.args[0].value)]
            found.append(f"{node.name}: {doc[0]}" if doc else node.name)
    return found


@function("List what this project has: agents, flows, node types, functions and prompts")
def list_project() -> str:
    from modulus.core.nodes import load_node_types
    from modulus.core.project import load_project

    project = load_project(ROOT)
    lines = [f"Project: {ROOT}", "", "## Agents"]
    for name, blocks in sorted(project.agents.items()):
        agent = blocks["agent"]
        llm = blocks.get("llm", {}).get(agent.llm)
        lines.append(f"- {name}: {agent.description or '(no description)'} "
                     f"[model {llm.model if llm else '?'}; tools: {', '.join(agent.tools) or 'none'}]")
    node_types = load_node_types(ROOT)
    lines += ["", "## Flows (those with triggers run with `modulus run <flow>`)"]
    for name, flow in sorted(project.flows.items()):
        steps = [f"{s.name} ({s.agent if s.is_agent else 'flow ' + s.flow if s.is_flow else s.type})"
                 for s in flow.steps.values()]
        triggers = project.flow_triggers(name, node_types)
        served = f" [triggers: {', '.join(triggers)}]" if triggers else ""
        lines.append(f"- {name}: {flow.description or '(no description)'} [nodes: {', '.join(steps)}]{served}")
    lines += ["", "## Node types (for flow nodes with `type = ...`)"]
    for node_type in node_types.types.values():
        lines.append(f"- {node_type.name} ({node_type.kind}): {node_type.description}")
    lines += ["", "## Python functions (functions/*.py, for tools and function steps)"]
    for path in sorted((ROOT / "functions").glob("*.py")):
        if path.name == "flow.py":
            continue
        for entry in _functions_in(path):
            lines.append(f"- functions/{path.stem}.{entry}")
    lines += ["", "## Prompts", *[f"- prompts/{p.name}" for p in sorted((ROOT / "prompts").glob("*.prompt"))]]
    if project.errors:
        lines += ["", "## Files that can't be read", *[f"- {path}: {error}" for path, error in project.errors.items()]]
    return "\n".join(lines)


@function("Read a file of this project, e.g. agents/researcher.toml or prompts/researcher.prompt")
def read_file(path: Annotated[str, "Path inside the project"]) -> str:
    target = ROOT / _relative(path)
    if not target.is_file():
        raise ValueError(f"There's no file {path}")
    text = target.read_text(encoding="utf-8")
    return text if len(text) <= MAX_READ else text[:MAX_READ] + f"\n... ({len(text) - MAX_READ} more characters)"


@function("Create or replace a file: agents/<name>.toml, flows/<name>.toml, "
          "prompts/<name>.prompt or functions/<name>.py. The file is checked, and its problems are returned. "
          "For new agents and simple flows, create_agent and create_flow are easier")
def write_file(path: Annotated[str, "Where, e.g. functions/weather.py"],
               content: Annotated[str, "The whole content of the file"]) -> str:
    return _write(_checked_path(path), content)


def _checked_path(path: str) -> str:
    """The project-relative path a file may be written to. Raises ValueError for any other."""
    from modulus.core.parser import NAME_PATTERN

    relative = _relative(path)
    folder, _, filename = relative.partition("/")
    if folder not in WRITABLE or "/" in filename:
        raise ValueError(f"Files go directly in one of: {', '.join(f + '/' for f in WRITABLE)}")
    if relative in PROTECTED:
        raise ValueError(f"{relative} is one of Flow's or the code agent's own files; it can't be changed from "
                         f"here. To build on it, copy it to a new name (read it, then write the copy)")
    stem, dot, extension = filename.rpartition(".")
    expected = {"prompts": "prompt", "functions": "py"}.get(folder, "toml")
    if not dot or extension != expected:
        raise ValueError(f"Files in {folder}/ end in .{expected}")
    if not NAME_PATTERN.match(stem):
        raise ValueError(f"'{stem}' isn't a valid name: use letters, digits, - and _")
    return relative


# What each file's last write was told was wrong with it, to notice when writing it again didn't help
_last_problems: dict[str, list[str]] = {}
# Previous contents of files written during this session, so /undo can put them back
_undo_log: list[tuple[float, str, str | None]] = []


def _write(relative: str, content: str) -> str:
    """Check and write one file, and say what's still wrong: in it, or in files it needs that aren't written yet."""
    folder, _, filename = relative.partition("/")
    stem = filename.rsplit(".", 1)[0]
    if folder in TOML_KINDS:
        # A file that can't be read isn't written at all, so nothing that worked before breaks
        from modulus.core.project import load_project
        error = load_project(ROOT, {(TOML_KINDS[folder], stem): content}).errors.get(relative)
        if error:
            raise ValueError(f"Not written: {relative} can't be read: {error}")
    elif folder == "prompts" and content.lstrip().startswith(("[agent]", "[flow]", "[node.", "[step.", "[deployment]")):
        raise ValueError(f"Not written: that's a TOML file, not a prompt. A prompt is plain text: the "
                         f"agent's instructions. The agent's own file goes in agents/{stem}.toml")
    elif folder == "functions":
        content, repaired = _repair_line_breaks(content, relative)
        try:
            compile(content, relative, "exec")
        except SyntaxError as e:
            raise ValueError(f"Not written: {relative} has a syntax error {_where(content, e.lineno)}: {e.msg}") from None

    target = ROOT / relative
    existed = target.exists()
    previous = target.read_text(encoding="utf-8") if existed else None
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content if content.endswith("\n") else content + "\n", encoding="utf-8")
    _undo_log.append((time.time(), relative, previous))
    result = f"{'Replaced' if existed else 'Created'} {relative}."
    if folder == "functions" and repaired:
        result += (f" (Line breaks inside strings on line(s) {', '.join(map(str, repaired))} were real new lines, "
                   f"which Python doesn't allow; they're now \\n.)")

    mine = [p.split(": ", 1)[1] for p in _problems() if p.startswith(relative + ": ")]
    if folder == "functions":
        mine += _tool_problems(relative)
        if not mine:
            tools = [name for name, fn in _tools_in(_load(relative)).items()]
            result += (f" Its tools: {', '.join(tools)}. Try each with try_tool before an agent uses it." if tools else
                       " It has no tools: mark each function agents should call with @function(\"what it does\").")
    # A file it refers to that isn't written yet is fixed by writing that file, not this one again
    pending = [p for p in mine if "doesn't exist yet" in p]
    wrong = [p for p in mine if p not in pending]
    if wrong:
        again = _last_problems.get(relative) == wrong
        result += ("\nWriting it again didn't fix these; read them closely and change what they say:" if again
                   else "\nFix these in it, then write it again:") + "".join(f"\n- {p}" for p in wrong)
    if pending:
        result += ("\nStill to write (writing this file again won't fix these; write the files they name):"
                   + "".join(f"\n- {p}" for p in pending))
    _last_problems[relative] = wrong
    return result


def _where(content: str, line: int | None) -> str:
    """'on line 16 (`code`)', to show which line a problem is on."""
    lines = content.splitlines()
    code = lines[line - 1].strip() if line and 0 < line <= len(lines) else ""
    return f"on line {line}" + (f" (`{code[:120]}`)" if code else "")


def _repair_line_breaks(content: str, relative: str):
    """
    Models often send a "\\n" inside a Python string as a real line break, which Python doesn't allow
    in a quoted string. Join such lines back with \\n. Returns the content and the lines repaired.
    """
    repaired = []
    for _ in range(50):
        try:
            compile(content, relative, "exec")
            return content, repaired
        except SyntaxError as e:
            if "unterminated string" not in str(e.msg) or not e.lineno:
                return content, repaired
            lines = content.split("\n")
            if e.lineno >= len(lines):
                return content, repaired
            candidate = "\n".join(lines[:e.lineno - 1] + [lines[e.lineno - 1] + "\\n" + lines[e.lineno]] + lines[e.lineno + 1:])
            content = candidate
            repaired.append(e.lineno)
    return content, repaired


def _load(relative: str):
    """Load a functions/ file as a fresh module, the way a running agent loads its tools."""
    import importlib.util
    path = ROOT / relative
    spec = importlib.util.spec_from_file_location(f"_flow_{path.stem}", path)
    # A path ending in .py always gets a spec with a loader
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tools_in(module) -> dict[str, Callable[..., Any]]:
    """The functions a module marks as tools (@function), and the ones agents' tools refer to."""
    tools = {name: fn for name, fn in vars(module).items()
             if callable(fn) and hasattr(fn, "_tool_description") and getattr(fn, "__module__", None) == module.__name__}
    for name in _referenced_functions().get(f"functions/{Path(module.__file__).stem}", []):
        if callable(getattr(module, name, None)):
            tools.setdefault(name, getattr(module, name))
    return tools


def _referenced_functions() -> dict[str, list[str]]:
    """'functions/<file>' -> the function names agents' function tools call in it."""
    from modulus.core.project import load_project
    found: dict[str, list[str]] = {}
    for blocks in load_project(ROOT).agents.values():
        for tool in blocks.get("tool", {}).values():
            ref = tool.params.get("function")
            if tool.type == "function" and isinstance(ref, str) and "." in ref:
                module, name = ref.rsplit(".", 1)
                found.setdefault(module, []).append(name)
    return found


def _error_text(error: BaseException, relative: str) -> str:
    """An exception, with the line of the given file it happened on."""
    import traceback
    path = str(ROOT / relative)
    frames = [f for f in traceback.extract_tb(error.__traceback__) if f.filename == path]
    where = f" on line {frames[-1].lineno} (`{(frames[-1].line or '').strip()[:120]}`)" if frames else ""
    return f"{type(error).__name__}: {error}{where}"


def _tool_problems(relative: str) -> list[str]:
    """What stops a functions/ file's tools from working when an agent starts: loading it, or describing them."""
    from modulus.core.resources.tool import Function
    try:
        module = _load(relative)
    except Exception as e:
        return [f"loading it fails, so no agent using it can start: {_error_text(e, relative)}"]
    problems = []
    for name, fn in _tools_in(module).items():
        try:
            Function(name, fn).spec()
        except Exception as e:
            problems.append(f"{name} can't be a tool: {_error_text(e, relative)}")
    return problems


@function("Run a tool from functions/ on example arguments, to check it works before an agent relies on it. "
          "Returns what it returned, or the error and the line it happened on")
def try_tool(function_name: Annotated[str, "The tool, as \"functions/<file>.<function>\""],
             arguments: Annotated[Any, "Its arguments: an object like {\"dice\": \"2d6+3\"}"] = None) -> str:
    from modulus.core.resources.tool import Function
    ref = _function_ref(function_name)
    module_path, name = ref.rsplit(".", 1)
    relative = _relative(module_path + ".py")
    if not (ROOT / relative).is_file():
        raise ValueError(f"{relative} doesn't exist yet: write it first")
    try:
        values = json.loads(arguments or "{}") if isinstance(arguments, str) or arguments is None else arguments
    except ValueError as e:
        raise ValueError(f"arguments isn't a JSON object: {e}") from None
    if not isinstance(values, dict):
        raise ValueError("arguments should be a JSON object, like {\"city\": \"Paris\"}")
    try:
        module = _load(relative)
    except Exception as e:
        raise ValueError(f"Loading {relative} fails: {_error_text(e, relative)}") from None
    fn = getattr(module, name, None)
    if not callable(fn):
        raise ValueError(f"{relative} has no function {name}")
    tool = Function(name, fn)
    try:
        result = tool.run(values)
    except Exception as e:
        return f"It raised {_error_text(e, relative)}"
    tried = _tried()
    tried[ref] = (ROOT / relative).stat().st_mtime
    TRIED.parent.mkdir(parents=True, exist_ok=True)
    TRIED.write_text(json.dumps(tried, indent=1), encoding="utf-8")
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
    return f"It returned: {text[:4000]}"


def _default_model() -> str:
    """The model new agents use on Ollama: APP_MODEL in modulus.toml's [vars], else qwen3:14b."""
    from modulus.core.project import load_project
    return str(load_project(ROOT).vars.values.get("APP_MODEL") or "qwen3:14b")


def _description_of(agent: str) -> str:
    from modulus.core.project import load_project
    blocks = load_project(ROOT).agents.get(agent)
    return blocks["agent"].description if blocks else ""


def _function_ref(ref: str) -> str:
    """ "functions/weather.get_weather" from that, "functions.weather.get_weather" or "weather.get_weather"."""
    ref = ref.strip().removesuffix(".py")
    if "/" in ref:
        return ref
    parts = ref.split(".")
    if parts[0] == "functions":
        parts = parts[1:]
    if len(parts) < 2:
        raise ValueError(f"'{ref}' should name a file in functions/ and a function in it, "
                         f"like \"functions/web.http_get\"")
    return "functions/" + "/".join(parts[:-1]) + "." + parts[-1]


def _toml_string(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


@function("Create (or replace) an agent: writes its instructions to prompts/<name>.prompt and the agent to "
          "agents/<name>.toml. It runs on the project's provider at the model tier you pick, or on the local Ollama server")
def create_agent(name: Annotated[str, "Lowercase, e.g. weather"],
                 description: Annotated[str, "One line: what it does"],
                 instructions: Annotated[str, "Its prompt: who it is, what it does, how it answers, and which "
                                              "tools to use when (with any URLs they should call)"],
                 tools: Annotated[list[str] | None, "Python functions it can call, as \"functions/<file>.<function>\", "
                                             "e.g. [\"functions/web.http_get\"]"] = None,
                 model: Annotated[Literal["cheap", "mid", "strong", "local"],
                                  "cheap: routing, classifying, searching, simple lookups. mid: most work. strong: hard "
                                  "reasoning, planning, coding, reviewing. local: the Ollama model (free, weaker)"] = "mid",
                 hands_work_to: Annotated[list[str] | None, "Other agents it can hand tasks to as tools (each starts "
                                                               "from the task alone and answers back)"] = None,
                 remember_conversation: Annotated[bool, "Remember earlier messages of the chat"] = True,
                 max_tool_iterations: Annotated[int, "Most rounds of tool calls per request"] = 12,
                 max_cost: Annotated[float, "Most one request may cost, in dollars (0: no limit)"] = 0,
                 think: Annotated[bool, "For model=local: reason before answering (slower, better at hard problems)"] = False) -> str:
    _checked_path(f"agents/{name}.toml")
    refs = [_function_ref(t) for t in tools or []]
    tool_names = [ref.rsplit(".", 1)[1] for ref in refs]
    helpers = [h.strip() for h in hands_work_to or []]
    helper_tools = [f"ask_{h.replace('-', '_')}" for h in helpers]
    if name in helpers:
        raise ValueError("An agent can't hand work to itself")
    if len(set(tool_names + helper_tools)) != len(tool_names + helper_tools):
        raise ValueError("Two tools have the same name; use functions with different names")
    lines = [
        "[agent]",
        f"description = {_toml_string(description)}",
        f'prompt = "@file:prompts/{name}.prompt"',
        'llm = "default"',
        f"tools = {json.dumps(tool_names + helper_tools)}",
        f'memory = {json.dumps(["session"] if remember_conversation else [])}',
        f"max_tool_iterations = {int(max_tool_iterations)}",
    ]
    if max_cost:
        lines.append(f"max_cost = {float(max_cost)}")
    if model == "local":
        lines += ["", "[provider.ollama]", 'type = "ollama"', 'base_url = "@var:OLLAMA_URL"', "",
                  "[llm.default]", 'provider = "ollama"', f"model = {_toml_string(_default_model())}",
                  "max_tokens = 4096", "num_ctx = 16384", f"think = {'true' if think else 'false'}"]
    else:
        lines += ["", "# The provider and model come from modulus.toml's [vars]", "[provider.main]",
                  f'type = "@var:PROVIDER_{model.upper()}"', 'project = "@var:GCP_PROJECT"', 'location = "@var:GCP_LOCATION"', "",
                  "[llm.default]", 'provider = "main"', f'model = "@var:{TIERS[model]}"', "max_tokens = 16384"]
    if remember_conversation:
        lines += ["", "[memory.session]", 'type = "conversation"', "max_turns = 10"]
    for tool_name, ref in zip(tool_names, refs):
        lines += ["", f"[tool.{tool_name}]", 'type = "function"', f'function = "{ref}"']
    for helper, tool_name in zip(helpers, helper_tools):
        about = _description_of(helper)
        lines += ["", f"[tool.{tool_name}]", 'type = "agent"', f"agent = {_toml_string(helper)}"]
        if about:
            lines.append(f"description = {_toml_string(f'Hand a task to {helper}: {about}. It sees only the task you write, so include what it needs.')}")
    prompt = _write(_checked_path(f"prompts/{name}.prompt"), instructions.strip())
    result = prompt + "\n" + _write(f"agents/{name}.toml", "\n".join(lines))
    if "functions/web.http_get" in refs and "http" not in instructions:
        # It can't guess an API's URLs: it calls ones that don't exist, and every answer fails
        result += ("\nIts instructions don't contain any URL, but it fetches with http_get: it can't know an API's "
                   "URLs by itself. Call create_agent again with the exact URLs to call (with placeholders like "
                   "<city>) written into its instructions.")
    return result


@function("Create (or replace) a flow in which agents work one after another, each getting the answer before "
          "it; the last one's answer is the reply. By default people chat with it in the terminal "
          "(`modulus run <name>`); a chat page or an HTTP endpoint can be added, or none of them for a flow other "
          "flows run as a node. For loops, routes or branches, use write_file instead")
def create_flow(name: Annotated[str, "Lowercase, e.g. weather"],
                description: Annotated[str, "One line: what it does"],
                agents: Annotated[list[str], "The agents, in order. Often just one"],
                max_cost: Annotated[float, "Most one request may cost, in dollars (0: no limit)"] = 0,
                title: Annotated[str, "The chat's title"] = "",
                terminal: Annotated[bool, "Chat in the terminal"] = True,
                web: Annotated[bool, "A chat page in the browser too (needs a port)"] = False,
                api_path: Annotated[str, "An HTTP endpoint too, e.g. /ask (needs a port)"] = "",
                port: Annotated[int, "For a web chat or endpoint: from 8200 up, unused by others"] = 0) -> str:
    _checked_path(f"flows/{name}.toml")
    if not agents:
        raise ValueError("A flow needs at least one agent")
    if (web or api_path) and not port:
        raise ValueError("A web chat or HTTP endpoint needs a port: pick one from 8200 up")
    lines = ["[flow]", f"description = {_toml_string(description)}"]
    if max_cost:
        lines.append(f"max_cost = {float(max_cost)}")
    seen: dict[str, int] = {}
    steps = []
    for agent in agents:
        seen[agent] = seen.get(agent, 0) + 1
        steps.append(agent if seen[agent] == 1 else f"{agent}_{seen[agent]}")
    # Each way in is a trigger before the first agent, with the reply that answers it after the last
    chats = []
    if terminal:
        chats.append(("chat", "terminal.chat", "terminal.reply", [f"title = {_toml_string(title or name)}"]))
    if web:
        chats.append(("page", "web.chat", "web.reply", [f"title = {_toml_string(title or name)}", f"port = {int(port)}"]))
    if api_path:
        path = api_path if api_path.startswith("/") else "/" + api_path
        chats.append(("api", "api.request", "api.response", [f'path = "{path}"', f"port = {int(port)}"]))
    names = set(steps)
    chats = [(n if n not in names else f"{n}_in", t, r, s) for n, t, r, s in chats]
    for node, trigger, _, settings in chats:
        lines += ["", f"[node.{node}]", f"type = {_toml_string(trigger)}", *settings, f"next = [{_toml_string(steps[0])}]"]
    replies = [f"{node}_reply" for node, *_ in chats]
    for i, (step, agent) in enumerate(zip(steps, agents)):
        lines += ["", f"[node.{step}]", f"agent = {_toml_string(agent)}"]
        if i + 1 < len(steps):
            lines.append(f"next = [{_toml_string(steps[i + 1])}]")
        elif replies:
            lines.append("next = [" + ", ".join(_toml_string(r) for r in replies) + "]")
    for (node, _, reply, _), reply_name in zip(chats, replies):
        lines += ["", f"[node.{reply_name}]", f"type = {_toml_string(reply)}"]
    result = _write(f"flows/{name}.toml", "\n".join(lines))
    return result + (f"\nStart it with: modulus run {name}" if chats else "")


@function("Change part of a file: replace the exact text `old` with `new` (it must appear exactly once). The file "
          "is checked like write_file checks it. Read the file first")
def edit_file(path: Annotated[str, "The file, e.g. flows/quiz.toml"],
              old: Annotated[str, "Exact text to replace, copied from the file"],
              new: Annotated[str, "Text to put in its place"]) -> str:
    relative = _checked_path(path)
    target = ROOT / relative
    if not target.is_file():
        raise ValueError(f"There's no file {path}: create it with write_file")
    text = target.read_text(encoding="utf-8")
    count = text.count(old) if old else 0
    if count != 1:
        raise ValueError(f"`old` appears {count} times in {path}; copy it exactly from the file, with enough "
                         f"around it to be unique")
    return _write(relative, text.replace(old, new, 1))


@function("Search this project's files (agents, flows, prompts, functions) for a regular expression")
def search(pattern: Annotated[str, "Regular expression, e.g. http_get|max_cost"]) -> str:
    regex = re.compile(pattern)
    found = []
    for folder in WRITABLE:
        for file in sorted((ROOT / folder).glob("*")):
            if not file.is_file() or file.suffix not in (".toml", ".prompt", ".py"):
                continue
            for n, line in enumerate(file.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if regex.search(line):
                    found.append(f"{folder}/{file.name}:{n}: {line.strip()[:200]}")
    if len(found) > 150:
        return "\n".join(found[:150]) + f"\n[... {len(found) - 150} more]"
    return "\n".join(found) or "No matches."


@function("Run a flow on an example message, the way a person would use it, and see what each step did and what "
          f"it answered. Its models are really called (at most ${TRY_FLOW_COST:.2f} per run). Use it on what you built")
def try_flow(flow: Annotated[str, "The flow, e.g. weather"],
             message: Annotated[str, "A realistic message, like one from the user's request"]) -> str:
    from modulus.core.build import build_flows
    from modulus.core.project import load_project
    from modulus.core.reply import without_replies
    from modulus.core.resources.agent import Budget, running_agent
    from modulus.core.resources.flow import FlowError

    project = load_project(ROOT)
    if flow not in project.flows:
        raise ValueError(f"There's no flow {flow}")
    if flow in ("building", "flow") or "code" in project.flow_agents([flow]) or "flow" in project.flow_agents([flow]):
        raise ValueError("Flow's and the code agent's flows can't be tried from here")
    # Like `modulus run <flow> -p`: in through the first trigger's next nodes, replies not sent
    triggers = project.flow_triggers(flow)
    key = flow
    if triggers:
        project.flow_service(flow)
        key = f"{flow}@{triggers[0]}"
    flows, _, _ = build_flows(project, [key])
    # Spent from Flow's own budget too, and shown nested under it, like an agent it hands work to
    caller = running_agent()
    budget = Budget(TRY_FLOW_COST, caller.budget if caller is not None else None)
    nested: Callable[[dict], Any] | None = None
    if caller is not None and caller.on_event:
        parent_events = caller.on_event

        def nested_events(event):
            return parent_events({**event, "depth": event.get("depth", 0) + 1})
        nested = nested_events
    try:
        with without_replies():
            result = flows[key].run(message, session_id="flow-try", budget=budget, on_event=nested)
        trace, output, error = result.trace, result.output, None
    except FlowError as e:
        trace, output, error = e.trace, "", str(e)
    lines = []
    for entry in trace:
        what = entry.get("agent") or entry.get("type")
        lines.append(f"- {entry.get('step')} ({what})" + (f": ERROR {entry['error']}" if entry.get("error") else ""))
        for call in entry.get("tool_calls", []):
            mark = "ERROR " if call.get("is_error") else ""
            lines.append(f"    {call['name']}({json.dumps(call.get('arguments'))[:150]}) -> {mark}{str(call.get('result'))[:200]}")
        if entry.get("route"):
            lines.append(f"    route: {entry['route'].get('label')} -> {entry['route'].get('to')}")
        for warning in entry.get("warnings", []):
            lines.append(f"    warning: {warning}")
    cost = sum(e.get("cost", 0) for e in trace)
    head = f"Failed: {error}" if error else f"Answer:\n{output[:3000]}"
    return f"{head}\n\nSteps:\n" + "\n".join(lines) + (f"\n\nCost: ${cost:.4f}" if cost else "")


@function("Check the whole project, like `modulus verify`. Returns every problem, or that there are none")
def check_project() -> str:
    problems = _problems()
    return "No problems." if not problems else "\n".join(f"- {p}" for p in problems)


# ----------------------------
# The build flow's checks
# ----------------------------

def baseline(text: str) -> str:
    """The problems the project has before Flow starts, so only the ones it causes count."""
    return json.dumps({"problems_before": _all_problems(), "started": time.time(),
                       "note": "Problems the project already had. They aren't yours to fix unless the user asks."},
                      indent=1)


def _tried() -> dict[str, float]:
    try:
        return json.loads(TRIED.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _untried(since: float) -> list[str]:
    """Tools agents use whose file changed since `since`, and that try_tool hasn't run since the change."""
    tried = _tried()
    problems = []
    for module, names in _referenced_functions().items():
        path = ROOT / (module + ".py")
        # A little slack: a file's time comes from a coarser clock than time.time() (on Linux, a few ms), so one
        # written just after the request began can carry a time from just before it
        if not path.is_file() or path.name == "flow.py" or path.stat().st_mtime < since - FILE_CLOCK_SLACK:
            continue
        for name in dict.fromkeys(names):
            ref = f"{module}.{name}"
            if tried.get(ref, 0) < path.stat().st_mtime:
                problems.append(f"{module}.py: {name} hasn't been tried since it was written: call try_tool "
                                f"with realistic arguments, check the result is right, and fix it if it isn't")
    return problems


def _all_problems() -> list[str]:
    """`modulus verify`'s problems, and tools that won't load when an agent starts."""
    problems = _problems()
    for module in _referenced_functions():
        relative = module + ".py"
        if (ROOT / relative).is_file() and relative != "functions/flow.py":
            problems += [f"{relative}: {p}" for p in _tool_problems(relative)]
    return problems


def check(text: str, ctx) -> str:
    """JSON with "ok": true when Flow's changes left no new problems, else the new ones."""
    try:
        baseline = json.loads(ctx.outputs.get("baseline") or "{}")
    except ValueError:
        baseline = {}
    before = set(baseline.get("problems_before", []))
    new = [p for p in _all_problems() if p not in before] + _untried(baseline.get("started", time.time()))
    if not new:
        return json.dumps({"ok": True})
    return json.dumps({"ok": False, "problems": new,
                       "note": "These problems appeared after your changes. Fix each one with write_file, "
                               "then give your summary again."}, indent=1)


def undo(since: float) -> str:
    """
    /undo in the terminal chat: put back files changed since `since` and delete files created since `since`.
    """
    earliest: dict[str, str | None] = {}
    for ts, relative, previous in _undo_log:
        if ts >= since and relative not in earliest:
            earliest[relative] = previous
    if not earliest:
        return "No files changed since the last request started."
    restored, deleted = [], []
    for relative, previous in sorted(earliest.items()):
        target = ROOT / relative
        if previous is None:
            try:
                target.unlink()
                deleted.append(relative)
            except OSError:
                pass
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(previous, encoding="utf-8")
            restored.append(relative)
    _undo_log[:] = [entry for entry in _undo_log if entry[0] < since]
    lines = []
    if restored:
        lines.append(f"Put back {len(restored)} file(s): {', '.join(restored[:10])}")
    if deleted:
        lines.append(f"Deleted {len(deleted)} new file(s): {', '.join(deleted[:10])}")
    return "\n".join(lines) or "No files changed since the last request started."
