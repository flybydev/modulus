"""
The flow builder's tools (agents/builder.toml) and the checks its flow runs (flows/build.toml).

The tools read and write this project's files: agents, flows, deployments, prompts and functions.
Every file is checked as it's written, the same way `modulus verify` checks it, and the builder is
told what's wrong so it can fix it. The builder's own files can't be changed through them.
"""
import ast
import json
from pathlib import Path
from typing import Annotated, List

from modulus.core.resources.tool import function

ROOT = Path(__file__).resolve().parent.parent
WRITABLE = ("agents", "flows", "deployments", "prompts", "functions")
TOML_KINDS = {"agents": "agent", "flows": "flow", "deployments": "deployment"}
# Changing these while the builder runs would change it under its own feet
PROTECTED = {"agents/builder.toml", "flows/build.toml", "deployments/builder.toml", "prompts/builder.prompt",
             "functions/builder.py"}
MAX_READ = 20000


def _problems(overrides=None) -> List[str]:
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


def _functions_in(path: Path) -> List[str]:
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


@function("List what this project has: agents, flows, deployments, node types, functions and prompts")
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
    lines += ["", "## Flows"]
    for name, flow in sorted(project.flows.items()):
        steps = [f"{s.name} ({s.agent if s.is_agent else 'flow ' + s.flow if s.is_flow else s.type})"
                 for s in flow.steps.values()]
        lines.append(f"- {name}: {flow.description or '(no description)'} [steps: {', '.join(steps)}]")
    lines += ["", "## Deployments"]
    for name, deployment in sorted(project.deployments.items()):
        nodes = [f"{n.type}.{n.name}" + (f"={n.flow}" if n.type == "flow" else "") for n in deployment.nodes.values()]
        description = deployment.params.get("description") or "(no description)"
        lines.append(f"- {name}: {description} [nodes: {', '.join(nodes)}]")
    lines += ["", "## Node types (for flow steps with `type = ...`)"]
    for node_type in load_node_types(ROOT).types.values():
        lines.append(f"- {node_type.name}: {node_type.description}")
    lines += ["", "## Python functions (functions/*.py, for tools and function steps)"]
    for path in sorted((ROOT / "functions").glob("*.py")):
        if path.name == "builder.py":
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


@function("Create or replace a file: agents/<name>.toml, flows/<name>.toml, deployments/<name>.toml, "
          "prompts/<name>.prompt or functions/<name>.py. The file is checked, and its problems are returned")
def write_file(path: Annotated[str, "Where, e.g. agents/planner.toml"],
               content: Annotated[str, "The whole content of the file"]) -> str:
    from modulus.core.parser import NAME_PATTERN

    relative = _relative(path)
    folder, _, filename = relative.partition("/")
    if folder not in WRITABLE or "/" in filename:
        raise ValueError(f"Files go directly in one of: {', '.join(f + '/' for f in WRITABLE)}")
    if relative in PROTECTED:
        raise ValueError(f"{relative} is one of the builder's own files; it can't be changed from here")
    stem, dot, extension = filename.rpartition(".")
    expected = {"prompts": "prompt", "functions": "py"}.get(folder, "toml")
    if not dot or extension != expected:
        raise ValueError(f"Files in {folder}/ end in .{expected}")
    if not NAME_PATTERN.match(stem):
        raise ValueError(f"'{stem}' isn't a valid name: use letters, digits, - and _")

    if folder in TOML_KINDS:
        # A file that can't be read isn't written at all, so nothing that worked before breaks
        from modulus.core.project import load_project
        error = load_project(ROOT, {(TOML_KINDS[folder], stem): content}).errors.get(relative)
        if error:
            raise ValueError(f"Not written: {relative} can't be read: {error}")
    elif folder == "prompts" and content.lstrip().startswith(("[agent]", "[flow]", "[step.", "[deployment]")):
        raise ValueError(f"Not written: that's a TOML file, not a prompt. A prompt is plain text: the "
                         f"agent's instructions. The agent's own file goes in agents/{stem}.toml")
    elif folder == "functions":
        try:
            compile(content, relative, "exec")
        except SyntaxError as e:
            raise ValueError(f"Not written: {relative} has a syntax error on line {e.lineno}: {e.msg}")

    target = ROOT / relative
    existed = target.exists()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content if content.endswith("\n") else content + "\n", encoding="utf-8")
    result = f"{'Replaced' if existed else 'Created'} {relative}."
    mine = [p.split(": ", 1)[1] for p in _problems() if p.startswith(relative + ": ")]
    if mine:
        result += " It has problems; fix them by writing it again:\n" + "\n".join(f"- {p}" for p in mine)
    return result


@function("Check the whole project, like `modulus verify`. Returns every problem, or that there are none")
def check_project() -> str:
    problems = _problems()
    return "No problems." if not problems else "\n".join(f"- {p}" for p in problems)


# ----------------------------
# The build flow's checks
# ----------------------------

def baseline(text: str) -> str:
    """The problems the project has before the builder starts, so only the ones it causes count."""
    return json.dumps({"problems_before": _problems(),
                       "note": "Problems the project already had. They aren't yours to fix unless the user asks."},
                      indent=1)


def check(text: str, ctx) -> str:
    """JSON with "ok": true when the builder's changes left no new problems, else the new ones."""
    try:
        before = set(json.loads(ctx.outputs.get("baseline") or "{}").get("problems_before", []))
    except ValueError:
        before = set()
    new = [p for p in _problems() if p not in before]
    if not new:
        return json.dumps({"ok": True})
    return json.dumps({"ok": False, "problems": new,
                       "note": "These problems appeared after your changes. Fix each one with write_file, "
                               "then give your summary again."}, indent=1)
