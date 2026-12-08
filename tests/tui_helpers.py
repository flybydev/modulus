# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import io
from types import SimpleNamespace

from rich.console import Console

from modulus.core.resources.runtime.terminal import TerminalChat


def _chat(memories=None, deployment_name="coder", session_id="sess1"):
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, color_system=None)
    deployment = SimpleNamespace(name=deployment_name, memories=memories or {}, config=SimpleNamespace(nodes={}))
    chat = TerminalChat(SimpleNamespace(deployment=deployment), "chat", session_id=session_id, console=console)
    return chat, buf


def _render_activity_to_text(activity) -> str:
    buf = io.StringIO()
    c = Console(file=buf, force_terminal=False, color_system=None, width=100)
    c.print(activity._render())
    return buf.getvalue()


def _get_kb_handlers(chat):
    import pytest
    pytest.importorskip("prompt_toolkit")
    session = chat._prompt_session()
    assert session is not None
    handlers = {}
    for binding in session.key_bindings.bindings:
        key_tuple = tuple(getattr(k, "value", k) for k in binding.keys)
        handlers[key_tuple] = binding.handler
    return handlers

