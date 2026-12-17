# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Setup hook for the discord pack: registers slash and message commands with Discord."""

from __future__ import annotations

import importlib.util
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

_API_PATH = Path(__file__).resolve().parent / "_api.py"
_SPEC = importlib.util.spec_from_file_location("discord_pack_api", _API_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_api = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_api)

# Send Messages (1<<11) | Read Message History (1<<16)
# | Create Public Threads (1<<35) | Send Messages in Threads (1<<38)
_BOT_PERMISSIONS = (1 << 11) | (1 << 16) | (1 << 35) | (1 << 38)


def _resolve_value(value: Any, project: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    vars_config = getattr(project, "vars", None)
    try:
        from modulus.core.build import resolve_value
        config_data = {"vars": {"vars": vars_config}} if vars_config is not None else {}
        return str(resolve_value(text, config_data) or "").strip()
    except ImportError:
        if text.startswith("@env:"):
            return os.environ.get(text[5:], "").strip()
        if text.startswith("@var:"):
            vars_map = dict(getattr(vars_config, "values", {}) or {})
            return str(vars_map.get(text[5:], "")).strip()
        return text


def _build_commands(params: dict[str, Any]) -> list[dict[str, Any]]:
    payload: list[dict[str, Any]] = []
    commands = params.get("commands") or {}
    if isinstance(commands, dict):
        for name in commands:
            payload.append({
                "name": str(name),
                "type": 1,
                "description": f"Run {name}",
                "options": [
                    {
                        "name": "description",
                        "description": "What you want done",
                        "type": 3,
                        "required": True,
                    }
                ],
            })
    if params.get("status_commands", True):
        payload.append({
            "name": "status",
            "type": 1,
            "description": "List active and waiting runs",
        })
        payload.append({
            "name": "cancel",
            "type": 1,
            "description": "Stop a running or waiting run",
            "options": [
                {
                    "name": "run",
                    "description": "Run ID (or prefix)",
                    "type": 3,
                    "required": True,
                }
            ],
        })
    message_command = str(params.get("message_command") or "").strip()
    if message_command:
        payload.append({
            "name": message_command,
            "type": 3,
        })
    return payload


def setup(project: Any, log: Callable[[str], Any] = print) -> None:
    """Register Discord commands for every discord.interactions node in the project."""
    app_id = _api.application_id()
    deployments = getattr(project, "deployments", None) or {}

    found = False
    for dep in deployments.values():
        nodes = getattr(dep, "nodes", None) or {}
        for node in nodes.values():
            if getattr(node, "node_type", None) != "discord.interactions":
                continue
            found = True
            params = getattr(node, "params", None) or {}
            guild_id = _resolve_value(params.get("guild_id"), project)
            commands = _build_commands(params)
            if guild_id:
                path = f"/applications/{app_id}/guilds/{guild_id}/commands"
                scope = f"guild {guild_id}"
            else:
                path = f"/applications/{app_id}/commands"
                scope = "global"
            _api.request("PUT", path, commands, timeout=10.0)
            invite = (
                f"https://discord.com/oauth2/authorize?client_id={app_id}"
                f"&permissions={_BOT_PERMISSIONS}&scope=bot%20applications.commands"
            )
            log(f"Registered {len(commands)} Discord commands ({scope}) for node '{node.name}'.")
            log(f"Interactions Endpoint URL path: /hooks/{node.name}/interactions")
            log(f"Bot invite link: {invite}")

    if not found:
        log("No discord.interactions nodes found in project deployments.")
