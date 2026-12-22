# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
`modulus migrate`: move a project made for Modulus 0.22 or earlier to 0.23 (see MIGRATION.md).

- Flow files: [step.<name>] blocks are now [node.<name>] (comments and layout kept), and the code
  pack's reusable flow is code.coding (code.code before).
- The project's own node types: kind "source" is now "trigger", "sink" is now "reply".
- Each deployments/<name>.toml becomes flows/<name>.toml (or <name>_app when a flow already has
  that name): its api, web and terminal nodes become the bundled packs' triggers, with a reply node
  where the answer went back; its source and sink nodes become triggers and replies; console nodes
  become terminal.print and file nodes that write become write_file. The [deployment] port moves to
  each HTTP trigger, and its other settings to [flow]. The old file is kept in
  .modulus/migrated/deployments/.
- Evals (evals/*.toml) name the flow they run: `flow = "..."` (was `deployment = "..."`).

Running it again changes nothing. With write=False it only says what it would do.
"""
import shutil
from pathlib import Path
from typing import Any

import tomlkit
from tomlkit.exceptions import ParseError

from modulus.core.models.deployment import NODE_ALIASES, NODE_TYPES
from modulus.core.parser import TomlParser
from modulus.editor.document import read_blocks, rename_tables, update_table, write_blocks

MIGRATED_DIR = Path(".modulus") / "migrated"
OLD_KINDS = {"source": "trigger", "sink": "reply"}
RENAMED_FLOWS = {"code.code": "code.coding"}
# Deployment nodes before 0.23 -> the bundled packs' node types (trigger, and the reply that answers it)
CHATS = {"api": ("api.request", "api.response"), "web": ("web.chat", "web.reply"),
         "terminal": ("terminal.chat", "terminal.reply")}
# Settings of a [deployment] table that are now [flow] settings
SERVICE_SETTINGS = ("sweep_every", "one_at_a_time", "keep_runs", "description")


def migrate_project(root: str | Path = ".", write: bool = True) -> list[str]:
    """Migrate the project at `root` (see the module docstring). Returns what it did, one line each."""
    root = Path(root)
    actions: list[str] = []
    actions += _migrate_node_kinds(root, write)
    actions += _migrate_flows(root, write)
    actions += _migrate_deployments(root, write)
    actions += _migrate_evals(root, write)
    actions += _check_packs(root)
    return actions


def _migrate_node_kinds(root: Path, write: bool) -> list[str]:
    actions = []
    folder = root / "nodes"
    for manifest in sorted(folder.glob("*/node.toml")) if folder.is_dir() else []:
        text = manifest.read_text(encoding="utf-8")
        try:
            node = tomlkit.parse(text).unwrap().get("node", {})
        except ParseError:
            continue
        kind = node.get("kind") if isinstance(node, dict) else None
        if kind in OLD_KINDS:
            rel = manifest.relative_to(root)
            actions.append(f"{rel}: kind \"{kind}\" is now \"{OLD_KINDS[kind]}\"")
            if write:
                manifest.write_bytes(update_table(text, "node", {**node, "kind": OLD_KINDS[kind]}).encode("utf-8"))
    return actions


def _migrate_flows(root: Path, write: bool) -> list[str]:
    actions = []
    folder = root / "flows"
    for path in sorted(folder.glob("*.toml")) if folder.is_dir() else []:
        rel = path.relative_to(root)
        text = path.read_text(encoding="utf-8")
        new = rename_tables(text, "step", "node")
        if new != text:
            actions.append(f"{rel}: [step.<name>] blocks are now [node.<name>]")
        try:
            blocks = read_blocks(new, "flow")
        except ParseError:
            blocks = []
        renamed = False
        for block in blocks:
            target = block["values"].get("flow") if block["section"] == "node" else None
            if isinstance(target, str) and target in RENAMED_FLOWS:
                block["values"]["flow"] = RENAMED_FLOWS[target]
                actions.append(f"{rel}: node '{block['name']}' runs {RENAMED_FLOWS[target]} (was {target})")
                renamed = True
        if renamed:
            new = write_blocks(new, blocks, [], "flow")
        if write and new != text:
            path.write_bytes(new.encode("utf-8"))
    return actions


def _flow_name(root: Path, wanted: str, taken: set[str]) -> str:
    name, n = wanted, 1
    while name in taken or (root / "flows" / f"{name}.toml").exists():
        name = f"{wanted}_app" if n == 1 else f"{wanted}_app{n}"
        n += 1
    return name


def _node_kind(root: Path, node_type: str) -> str | None:
    """A deployment node's node type kind, read from the project's or an installed pack's manifest."""
    if "." in node_type:
        pack, name = node_type.split(".", 1)
        manifest = root / "packs" / pack / "nodes" / name / "node.toml"
    else:
        manifest = root / "nodes" / node_type / "node.toml"
    try:
        kind = tomlkit.parse(manifest.read_text(encoding="utf-8")).unwrap().get("node", {}).get("kind")
    except (OSError, ParseError, AttributeError):
        return None
    return OLD_KINDS.get(kind, kind)


def _serves_http(root: Path, node_type: str) -> bool:
    """Whether a trigger type's node.py defines routes() (so it needs a port)."""
    if "." in node_type:
        pack, name = node_type.split(".", 1)
        module = root / "packs" / pack / "nodes" / name / "node.py"
    else:
        module = root / "nodes" / node_type / "node.py"
    try:
        return "def routes(" in module.read_text(encoding="utf-8")
    except OSError:
        return False


def _migrate_deployments(root: Path, write: bool) -> list[str]:
    folder = root / "deployments"
    if not folder.is_dir():
        return []
    actions = []
    parser = TomlParser()
    taken: set[str] = set()
    for path in sorted(folder.glob("*.toml")):
        rel = path.relative_to(root)
        text = path.read_text(encoding="utf-8")
        try:
            config = parser.parse_deployment_text(path.stem, text, str(rel))
        except (ValueError, ParseError) as e:
            actions.append(f"{rel}: can't be read, so it wasn't migrated: {e}")
            continue
        name = _flow_name(root, path.stem, taken)
        taken.add(name)
        blocks, notes = _deployment_blocks(root, config)
        target = Path("flows") / f"{name}.toml"
        renamed = f" (a flow is already called {path.stem}; run it with `modulus run {name}`)" if name != path.stem else ""
        actions.append(f"{rel}: is now {target}{renamed}")
        actions += [f"{rel}: {note}" for note in notes]
        if write:
            (root / "flows").mkdir(exist_ok=True)
            (root / target).write_bytes(write_blocks("", blocks, [], "flow").encode("utf-8"))
            kept = root / MIGRATED_DIR / "deployments" / path.name
            kept.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(kept))
    if write and not any(folder.iterdir()):
        folder.rmdir()
    return actions


def _deployment_blocks(root: Path, config) -> tuple[list[dict[str, Any]], list[str]]:
    """A deployment's nodes as a flow's blocks, and notes about what couldn't be carried over."""
    notes: list[str] = []
    settings: dict[str, Any] = {k: config.params[k] for k in SERVICE_SETTINGS if k in config.params}
    if config.host and config.host != "0.0.0.0":
        settings["host"] = config.host
    nodes: dict[str, dict[str, Any]] = {}     # flow node name -> values
    # Where a deployment node's arriving values go in the flow: its own node, or its reply node
    receiver: dict[str, str] = {}
    sources: dict[str, str] = {}              # deployment node -> the flow node its output leaves from
    for node in config.nodes.values():
        kind = NODE_ALIASES.get(node.type, node.type)
        params = {k: v for k, v in node.params.items()}
        if kind in CHATS:
            trigger, reply = CHATS[kind]
            values: dict[str, Any] = {"type": trigger, **params}
            if kind in ("api", "web") and config.port is not None:
                values["port"] = config.port
            nodes[node.name] = values
            sources[node.name] = node.name
            if node.inputs:
                nodes[f"{node.name}_reply"] = {"type": reply}
                receiver[node.name] = f"{node.name}_reply"
        elif kind == "flow":
            nodes[node.name] = {"flow": node.flow, **{k: v for k, v in params.items() if k != "flow"}}
            sources[node.name] = receiver[node.name] = node.name
        elif kind == "node":
            node_type = str(params.pop("type", "") or "")
            values = {"type": node_type, **params}
            if _node_kind(root, node_type) == "trigger":
                if config.port is not None and _serves_http(root, node_type):
                    values["port"] = config.port
                sources[node.name] = node.name
            else:
                receiver[node.name] = node.name
            nodes[node.name] = values
        elif kind == "console":
            nodes[node.name] = {"type": "terminal.print"}
            receiver[node.name] = node.name
        elif kind == "file" and node.inputs:
            nodes[node.name] = {"type": "write_file", "path": str(params.get("path") or f"{node.name}.txt"),
                                **({"append": params["append"]} if "append" in params else {})}
            receiver[node.name] = node.name
        elif kind in ("text", "file"):
            notes.append(f"{kind}.{node.name} sent text through once at startup, which flows don't do: "
                         f"send it with `modulus run <flow> -p \"...\"` instead (it was left out)")
        elif kind in NODE_TYPES:
            notes.append(f"{kind}.{node.name} has no counterpart in flows (it was left out)")
    for node in config.nodes.values():
        target = receiver.get(node.name)
        if target is None:
            continue
        for source in node.inputs:
            start = sources.get(source)
            if start is None:
                continue
            nexts = nodes[start].setdefault("next", [])
            if target not in nexts:
                nexts.append(target)
    blocks = [{"section": "flow", "name": "flow", "values": settings}] if settings else []
    blocks += [{"section": "node", "name": name, "values": values} for name, values in nodes.items()]
    return blocks, notes


def _migrate_evals(root: Path, write: bool) -> list[str]:
    """An eval names the flow it runs (`flow = "..."`), not a deployment."""
    import re
    actions = []
    folder = root / "evals"
    for path in sorted(folder.glob("*.toml")) if folder.is_dir() else []:
        text = path.read_text(encoding="utf-8")
        new = re.sub(r"^deployment(\s*=)", r"flow\1", text, count=1, flags=re.M)
        if new != text:
            actions.append(f"{path.relative_to(root)}: deployment = ... is now flow = ...")
            if write:
                path.write_bytes(new.encode("utf-8"))
    return actions


def _check_packs(root: Path) -> list[str]:
    """Installed packs are copies: one made for 0.22 or earlier is reinstalled, not edited."""
    actions = []
    folder = root / "packs"
    for pack in sorted(p for p in folder.iterdir() if p.is_dir()) if folder.is_dir() else []:
        old = False
        for manifest in pack.glob("nodes/*/node.toml"):
            try:
                kind = tomlkit.parse(manifest.read_text(encoding="utf-8")).unwrap().get("node", {}).get("kind")
            except (ParseError, AttributeError):
                continue
            old = old or kind in OLD_KINDS
        for flow in pack.glob("flows/*.toml"):
            old = old or "[step." in flow.read_text(encoding="utf-8")
        if old:
            actions.append(f"packs/{pack.name}: made for Modulus 0.22 or earlier: reinstall it with "
                           f"`modulus install {pack.name}`")
    return actions


def migrate(path: str = ".", check: bool = False) -> bool:
    """`modulus migrate [--check]`: print what was (or would be) changed. Returns True."""
    actions = migrate_project(path, write=not check)
    if not actions:
        print("Nothing to migrate: the project is ready for Modulus 0.23. See MIGRATION.md for what changed.")
        return True
    print("Would change:" if check else "Migrated to Modulus 0.23:")
    for action in actions:
        print(f"  {action}")
    print("Check the result with `modulus verify`. MIGRATION.md explains each change.")
    return True
