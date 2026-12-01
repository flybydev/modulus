from abc import ABC, abstractmethod
from typing import List, Optional

from modulus.core.resources.provider import Provider
from modulus.core.resources.llm.messages import Message, LLMResponse
from modulus.core.resources.tool import ToolSpec


class LLM(ABC):
    def __init__(self, provider: Provider, model: str, params: dict = None):
        pass

    @abstractmethod
    def get_model(self):
        pass

    @abstractmethod
    def chat(self, messages: List[Message], system: Optional[str] = None,
             tools: Optional[List[ToolSpec]] = None) -> LLMResponse:
        """
        Send a conversation (and optionally tool definitions) to the model.
        Returns the model's text and any tool calls it wants to make.
        """

    def query(self, prompt: str) -> str:
        """Send a single prompt and get a text response (no tools)."""
        return self.chat([Message(role="user", content=prompt)]).text
