# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Discord thread sink node (discord.thread)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from modulus.core.nodes import SinkContext

_API_PATH = Path(__file__).resolve().parents[2] / "_api.py"
_SPEC = importlib.util.spec_from_file_location("discord_pack_api", _API_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_api = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_api)

_MAX_MESSAGE = 2000
_MAX_CUSTOM_ID = 100
_MAX_BUTTON_LABEL = 80
_MAX_BUTTONS_PER_ROW = 5
_MAX_ROWS = 5


def _thread_id(reply_to: Any) -> str | None:
    if not isinstance(reply_to, dict):
        return None
    tid = reply_to.get("thread_id") or reply_to.get("channel_id")
    return str(tid) if tid else None


def _mention(reply_to: Any, enabled: bool) -> str:
    if not enabled or not isinstance(reply_to, dict):
        return ""
    user_id = reply_to.get("user_id")
    return f"<@{user_id}> " if user_id else ""


def _split_message(text: str, limit: int = _MAX_MESSAGE) -> list[str]:
    """Split text into chunks of at most `limit` characters on paragraph boundaries."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for para in text.split("\n\n"):
        candidate = f"{current}\n\n{para}" if current else para
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
            current = ""
        if len(para) <= limit:
            current = para
            continue
        # Paragraph itself exceeds limit: split on lines, then hard-cut.
        for line in para.split("\n"):
            line_cand = f"{current}\n{line}" if current else line
            if len(line_cand) <= limit:
                current = line_cand
                continue
            if current:
                chunks.append(current)
                current = ""
            while len(line) > limit:
                chunks.append(line[:limit])
                line = line[limit:]
            current = line
    if current:
        chunks.append(current)
    return chunks or [""]


def _post_chunks(thread_id: str, text: str) -> None:
    for chunk in _split_message(text):
        _api.post_message(thread_id, chunk, timeout=5.0)


def send(reply_to: Any, message: str, config: dict[str, Any], ctx: SinkContext) -> None:
    thread_id = _thread_id(reply_to)
    if not thread_id:
        return
    prefix = _mention(reply_to, bool(config.get("mention_on_done", True)))
    _post_chunks(thread_id, f"{prefix}{message}")


def progress(reply_to: Any, event: dict[str, Any], config: dict[str, Any], ctx: SinkContext) -> None:
    thread_id = _thread_id(reply_to)
    if not thread_id:
        return
    mode = str(config.get("progress", "milestones"))
    if mode == "none":
        return
    kind = event.get("event")
    if kind == "step" and (event.get("depth") or 0) == 0:
        step = event.get("step")
        if step:
            _api.post_message(thread_id, f"Step: {step}", timeout=5.0)
    elif mode == "all" and kind == "tool_call":
        tool = event.get("tool") or event.get("name")
        if tool:
            _api.post_message(thread_id, f"Tool: {tool}", timeout=5.0)


def ask(
    reply_to: Any,
    question: str,
    choices: list[str] | None,
    wait_key: str,
    config: dict[str, Any],
    ctx: SinkContext,
) -> None:
    thread_id = _thread_id(reply_to)
    if not thread_id:
        return
    prefix = _mention(reply_to, bool(config.get("mention_on_question", True)))
    buttons: list[dict[str, Any]] = []
    max_choices = _MAX_BUTTONS_PER_ROW * _MAX_ROWS - 1
    for idx, choice in enumerate((choices or [])[:max_choices]):
        label = str(choice)[:_MAX_BUTTON_LABEL]
        custom_id = f"c:{wait_key}:{idx}:{choice}"[:_MAX_CUSTOM_ID]
        buttons.append({
            "type": 2,
            "style": 1,
            "label": label,
            "custom_id": custom_id,
        })
    buttons.append({
        "type": 2,
        "style": 2,
        "label": "Answer",
        "custom_id": f"a:{wait_key}"[:_MAX_CUSTOM_ID],
    })
    rows = [
        {"type": 1, "components": buttons[i:i + _MAX_BUTTONS_PER_ROW]}
        for i in range(0, len(buttons), _MAX_BUTTONS_PER_ROW)
    ]
    content = f"{prefix}{question}"[:_MAX_MESSAGE]
    _api.post_message(thread_id, content, components=rows, timeout=5.0)


def failed(reply_to: Any, error: str, config: dict[str, Any], ctx: SinkContext) -> None:
    thread_id = _thread_id(reply_to)
    if not thread_id:
        return
    prefix = _mention(reply_to, True)
    _post_chunks(thread_id, f"{prefix}Failed: {error}")


def notify(reply_to: Any, message: str, config: dict[str, Any], ctx: SinkContext) -> None:
    thread_id = _thread_id(reply_to)
    if not thread_id:
        return
    _post_chunks(thread_id, str(message))
