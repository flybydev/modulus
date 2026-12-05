# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import threading
from abc import ABC, abstractmethod
from typing import Callable, List, Optional

from modulus.core.resources.provider import Provider
from modulus.core.resources.llm.messages import Message, LLMResponse
from modulus.core.resources.tool import ToolSpec


class LLM(ABC):
    # Dollars per million tokens ({"input", "output", ...}), set by build_llms; None when unknown
    price = None

    def __init__(self, provider: Provider, model: str, params: dict = None):
        pass

    @abstractmethod
    def get_model(self):
        pass

    @abstractmethod
    def chat(self, messages: List[Message], system: Optional[str] = None,
             tools: Optional[List[ToolSpec]] = None,
             on_delta: Optional[Callable[[str, str], None]] = None, timeout: Optional[float] = None,
             cancel: Optional[threading.Event] = None) -> LLMResponse:
        """
        Send a conversation (and optionally tool definitions) to the model.
        Returns the model's text and any tool calls it wants to make.

        `on_delta(kind, text)` is called with the reply as it's generated, kind "thinking" or
        "text", by adapters that can stream. Others answer all at once and never call it.
        `timeout` is how many seconds the request may take. Adapters that can abort a request
        in flight do so once `cancel` is set (the caller then raises Stopped); others ignore it.
        """

    def context_window(self) -> Optional[int]:
        """How many tokens the model can see at once, when the configuration says (Ollama's num_ctx)."""
        return None

    def query(self, prompt: str) -> str:
        """Send a single prompt and get a text response (no tools)."""
        return self.chat([Message(role="user", content=prompt)]).text
