# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Agent tools for posting to and reading from a Discord run's thread."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from modulus.core.reply import current_reply_to

_API_PATH = Path(__file__).resolve().parents[1] / "_api.py"
_SPEC = importlib.util.spec_from_file_location("discord_pack_api", _API_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_api = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_api)

_MAX_MESSAGE = 2000


def _require_thread_id(tool_name: str) -> str:
    reply_to = current_reply_to()
    if isinstance(reply_to, dict):
        thread_id = reply_to.get("thread_id") or reply_to.get("channel_id")
        if thread_id:
            return str(thread_id)
    raise RuntimeError(f"{tool_name} can only be used in runs started from Discord.")


def post(text: str) -> str:
    """Post a message to the current run's Discord thread."""
    thread_id = _require_thread_id("discord.post")
    content = str(text)
    if len(content) <= _MAX_MESSAGE:
        _api.post_message(thread_id, content, timeout=5.0)
    else:
        for i in range(0, len(content), _MAX_MESSAGE):
            _api.post_message(thread_id, content[i:i + _MAX_MESSAGE], timeout=5.0)
    return "Posted to thread."


def read_thread(limit: int = 20) -> str:
    """Read recent messages from the current run's Discord thread."""
    thread_id = _require_thread_id("discord.read_thread")
    messages = _api.get_messages(thread_id, limit=limit, timeout=5.0)
    if not messages:
        return "No messages in thread."
    lines: list[str] = []
    for msg in reversed(messages):
        if not isinstance(msg, dict):
            continue
        author = msg.get("author")
        if isinstance(author, dict):
            name = str(author.get("username") or author.get("id") or "unknown")
        else:
            name = "bot"
        content = str(msg.get("content") or "")
        lines.append(f"{name}: {content}")
    return "\n".join(lines) if lines else "No messages in thread."
