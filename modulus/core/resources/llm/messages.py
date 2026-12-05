# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Provider-neutral conversation types. Each LLM adapter translates these to and from its
provider's wire format (OpenAI Responses items, Anthropic content blocks, Ollama messages, Gemini contents).
"""
from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional


@dataclass
class ToolCall:
    """A request from the model to run a tool."""
    id: str
    name: str
    # Parsed JSON arguments, or None if the model sent arguments that aren't valid JSON
    arguments: Optional[Dict[str, Any]]
    # The raw argument string as the model produced it (for error reporting)
    raw_arguments: Optional[str] = None
    # Opaque state the provider wants back with the call on the next turn (Gemini's thought signature)
    signature: Optional[bytes] = None


@dataclass
class ToolResult:
    """The output of one tool call, sent back to the model."""
    tool_call_id: str
    name: str
    content: str
    is_error: bool = False


@dataclass
class Message:
    """
    One turn in the conversation.

    - role="user":      `content` is the user's text
    - role="assistant": `content` is the model's text, `tool_calls` any tools it asked for
    - role="tool":      `tool_results` holds the results for the previous assistant turn's calls
    """
    role: Literal["user", "assistant", "tool"]
    content: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    tool_results: List[ToolResult] = field(default_factory=list)
    # An assistant turn exactly as its provider returned it, {"provider": ..., "content": ...}, for the
    # adapter that made it to send back unchanged (Claude needs its thinking blocks back as they were).
    # Dropped when earlier messages are edited (compaction), so the turn is rebuilt from the fields above.
    raw: Optional[Dict[str, Any]] = None


@dataclass
class LLMResponse:
    text: str
    tool_calls: List[ToolCall] = field(default_factory=list)
    # Normalized: "end_turn", "tool_use", "max_tokens", or the provider's raw value
    stop_reason: Optional[str] = None
    # A reasoning model's thinking, when the provider returns it (Ollama with think = true)
    thinking: str = ""
    # Tokens in the request (the whole conversation so far) and in the reply, when the provider says
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    # The parts of input_tokens read from and written to the provider's prompt cache (they cost less / more)
    cached_input_tokens: Optional[int] = None
    cache_write_tokens: Optional[int] = None
    # The reply as the provider returned it, for Message.raw
    raw: Optional[Dict[str, Any]] = None

    def to_message(self) -> Message:
        return Message(role="assistant", content=self.text, tool_calls=list(self.tool_calls), raw=self.raw)
