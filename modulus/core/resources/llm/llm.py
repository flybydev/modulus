# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import contextvars
import dataclasses
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any

from modulus.core.resources.llm.messages import LLMResponse, Message
from modulus.core.resources.provider import Provider
from modulus.core.resources.tool import ToolSpec

# The thread a model call is made for. The agent loop makes each call from a short-lived thread (so its watchdog can
# give up on a hung call), and sets this to its own thread: a provider that keeps work running between calls
# (claude_code, holding Claude Code while the agent runs its tools) must wait for that thread, not the call's.
CALLER_THREAD: contextvars.ContextVar[threading.Thread | None] = contextvars.ContextVar("llm_caller_thread", default=None)


def caller_thread() -> threading.Thread:
    """The thread the current model call is made for: the agent's, else the current one."""
    return CALLER_THREAD.get() or threading.current_thread()


def chat_tools(tools: list[ToolSpec]) -> list[dict[str, Any]]:
    """Tools in the format of OpenAI's chat completions, which Ollama and vLLM take too."""
    return [{"type": "function",
             "function": {"name": t.name, "description": t.description, "parameters": t.parameters}} for t in tools]


class LLM(ABC):
    # Dollars per million tokens ({"input", "output", ...}), set by build_llms; None when unknown
    price = None
    # Whether a subscription is known to cover the calls (they cost $0): said where costs are shown
    subscription = False
    # Whether the model's side keeps and shortens the conversation itself: the tokens it reports are then its own
    # context's, which shortening the agent's messages can't shrink, so the agent doesn't (compact_at)
    manages_context = False
    # Whether the tools offered are fixed for a whole request on the model's side (claude_code starts Claude Code
    # with its tool list): a tool loaded later in the request is called through call_tool (agent/deferred.py)
    tools_fixed_per_request = False

    def __init__(self, provider: Provider, model: str, params: dict | None = None):
        self.provider = provider
        self.model = model
        self.params = {} if params is None else params

    def get_model(self):
        return self.model

    @abstractmethod
    def chat(self, messages: list[Message], system: str | None = None,
             tools: list[ToolSpec] | None = None,
             on_delta: Callable[[str, str], None] | None = None, timeout: float | None = None,
             cancel: threading.Event | None = None) -> LLMResponse:
        """
        Send a conversation (and optionally tool definitions) to the model.
        Returns the model's text and any tool calls it wants to make.

        `on_delta(kind, text)` is called with the reply as it's generated, kind "thinking" or
        "text", by adapters that can stream. Others answer all at once and never call it.
        `timeout` is how many seconds the request may take. Adapters that can abort a request
        in flight do so once `cancel` is set (the caller then raises Stopped); others ignore it.
        """

    def accepts_images(self) -> bool:
        """Whether the model can take images; `images = false` in the [llm.*] block says it can't, and so does a
        server that refused them once (see images_refused)."""
        if getattr(self, "_images_refused", False):
            return False
        return (getattr(self, "params", None) or {}).get("images", True) is not False

    def images_refused(self, error: BaseException) -> bool:
        """
        Whether a provider's error says the model can't take images (a text-only model on a local server): if so,
        it isn't sent images again, and the caller can retry the request without them.
        """
        text = str(error).lower()
        if self.accepts_images() and any(w in text for w in ("content part", "image", "vision", "multimodal")):
            self._images_refused = True
            return True
        return False

    def without_unsupported_images(self, messages: list[Message]) -> list[Message]:
        """
        The messages as they are when the model takes images, else copies without them, with a one-line warning
        (once per model). A tool's images become a note in its result, so the model knows it didn't see them.
        The conversation itself keeps them.
        """
        def has_images(m: Message) -> bool:
            return bool(m.images) or any(r.images for r in m.tool_results)
        if self.accepts_images() or not any(has_images(m) for m in messages):
            return messages
        if not getattr(self, "_warned_images", False):
            self._warned_images = True
            print(f"[modulus] warning: model {self.get_model()} can't take images, so attached images are left out")
        out = []
        for m in messages:
            if not has_images(m):
                out.append(m)
                continue
            results = [dataclasses.replace(r, images=[], content=f"{r.content}\n[{len(r.images)} image(s) left out: "
                                           "this model can't take images]") if r.images else r
                       for r in m.tool_results]
            content = m.content
            if m.images:
                note = f"[{len(m.images)} image(s) attached but left out: this model can't take images]"
                content = f"{content}\n{note}" if content else note
            out.append(dataclasses.replace(m, images=[], tool_results=results, content=content))
        return out

    def context_window(self) -> int | None:
        """How many tokens the model can see at once, when the configuration says (Ollama's num_ctx)."""
        return None

    def query(self, prompt: str) -> str:
        """Send a single prompt and get a text response (no tools)."""
        return self.chat([Message(role="user", content=prompt)]).text
