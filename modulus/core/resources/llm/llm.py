# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import dataclasses
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable

from modulus.core.resources.llm.messages import LLMResponse, Message
from modulus.core.resources.provider import Provider
from modulus.core.resources.tool import ToolSpec


class LLM(ABC):
    # Dollars per million tokens ({"input", "output", ...}), set by build_llms; None when unknown
    price = None

    def __init__(self, provider: Provider, model: str, params: dict | None = None):
        pass

    @abstractmethod
    def get_model(self):
        pass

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
        """Whether the model can take images; `images = false` in the [llm.*] block says it can't."""
        return (getattr(self, "params", None) or {}).get("images", True) is not False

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
            out.append(dataclasses.replace(m, images=[], tool_results=results))
        return out

    def context_window(self) -> int | None:
        """How many tokens the model can see at once, when the configuration says (Ollama's num_ctx)."""
        return None

    def query(self, prompt: str) -> str:
        """Send a single prompt and get a text response (no tools)."""
        return self.chat([Message(role="user", content=prompt)]).text
