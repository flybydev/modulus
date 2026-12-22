# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The thread reply: posts what reaches it in the Discord thread of the run a discord.interactions
trigger started, or in its `channel` for a run started some other way.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from modulus.core.nodes import SinkContext

_THREADS_PATH = Path(__file__).resolve().parents[2] / "_threads.py"
_THREADS_SPEC = importlib.util.spec_from_file_location("discord_pack_threads", _THREADS_PATH)
assert _THREADS_SPEC is not None and _THREADS_SPEC.loader is not None
_threads = importlib.util.module_from_spec(_THREADS_SPEC)
_THREADS_SPEC.loader.exec_module(_threads)


def send(reply_to: Any, message: str, config: dict[str, Any], ctx: SinkContext) -> None:
    thread_id = _threads._thread_id(reply_to) or (str(config.get("channel") or "") or None)
    if not thread_id:
        ctx.log("nowhere to post: the run wasn't started from Discord, and this node has no channel")
        return
    prefix = _threads._mention(reply_to, bool(config.get("mention_on_done", True)))
    _threads._post_chunks(thread_id, f"{prefix}{message}")
