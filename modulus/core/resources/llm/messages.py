# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Provider-neutral conversation types. Each LLM adapter translates these to and from its
provider's wire format (OpenAI Responses items, Anthropic content blocks, Ollama messages, Gemini contents).
"""
from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass
class ToolCall:
    """A request from the model to run a tool."""
    id: str
    name: str
    # Parsed JSON arguments, or None if the model sent arguments that aren't valid JSON
    arguments: dict[str, Any] | None
    # The raw argument string as the model produced it (for error reporting)
    raw_arguments: str | None = None
    # Opaque state the provider wants back with the call on the next turn (Gemini's thought signature)
    signature: bytes | None = None


@dataclass
class Image:
    """An image for the model to look at: one a tool returns (a screenshot, a diagram) or a person attached."""
    media_type: str     # image/png, image/jpeg, image/gif or image/webp
    data: bytes
    name: str = ""      # a file name to show people, when there is one

    def base64(self) -> str:
        import base64
        return base64.b64encode(self.data).decode("ascii")


class ToolOutput(str):
    """
    A tool's text with extras attached: images the model gets with it, in the format its provider takes
    (ToolOutput("screenshot of the page", images=[...])), and a `diff` (unified diff text) of a change the
    tool made, for the person watching: the terminal chat shows it with line numbers. The model gets only
    the text and the images. Anywhere else it's the text.
    """
    images: list[Image]
    diff: str | None

    def __new__(cls, text: str, images: list[Image] | None = None, diff: str | None = None):
        value = super().__new__(cls, text)
        value.images = list(images or [])
        value.diff = diff
        return value


@dataclass
class ToolResult:
    """The output of one tool call, sent back to the model."""
    tool_call_id: str
    name: str
    content: str
    is_error: bool = False
    # Images to show the model with the text, and a diff of the change it made for the person (see ToolOutput)
    images: list[Image] = field(default_factory=list)
    diff: str | None = None
    # What the end of the content is, while the model may not have it whole yet: a checkpoint leaves it out
    unread: str = ""


@dataclass
class Message:
    """
    One turn in the conversation.

    - role="user":      `content` is the user's text, `images` any images attached to it
    - role="assistant": `content` is the model's text, `tool_calls` any tools it asked for
    - role="tool":      `tool_results` holds the results for the previous assistant turn's calls
    """
    role: Literal["user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_results: list[ToolResult] = field(default_factory=list)
    images: list[Image] = field(default_factory=list)
    # An assistant turn exactly as its provider returned it, {"provider": ..., "content": ...}, for the
    # adapter that made it to send back unchanged (Claude needs its thinking blocks back as they were).
    # Dropped when earlier messages are edited (compaction), so the turn is rebuilt from the fields above.
    raw: dict[str, Any] | None = None


def _b64(data: bytes | None) -> str | None:
    import base64
    return None if data is None else base64.b64encode(data).decode("ascii")


def _unb64(text: str | None) -> bytes | None:
    import base64
    return None if text is None else base64.b64decode(text)


def message_to_dict(message: Message, keep_raw: bool = True) -> dict[str, Any]:
    """A message as JSON (bytes are base64), for a checkpoint inside an agent's request."""
    return {
        "role": message.role, "content": message.content,
        "tool_calls": [{"id": c.id, "name": c.name, "arguments": c.arguments, "raw_arguments": c.raw_arguments,
                        "signature": _b64(c.signature)} for c in message.tool_calls],
        "tool_results": [{"tool_call_id": r.tool_call_id, "name": r.name, "content": r.content.removesuffix(r.unread),
                          "is_error": r.is_error, "diff": r.diff,
                          "images": [{"media_type": i.media_type, "data": _b64(i.data)} for i in r.images]}
                         for r in message.tool_results],
        "images": [{"media_type": i.media_type, "data": _b64(i.data)} for i in message.images],
        "raw": message.raw if keep_raw else None,
    }


def message_from_dict(data: dict[str, Any]) -> Message:
    return Message(
        role=data["role"], content=data.get("content", ""),
        tool_calls=[ToolCall(c["id"], c["name"], c["arguments"], c.get("raw_arguments"), _unb64(c.get("signature")))
                    for c in data.get("tool_calls", [])],
        tool_results=[ToolResult(r["tool_call_id"], r["name"], r["content"], r.get("is_error", False),
                                 [Image(i["media_type"], _unb64(i["data"]) or b"") for i in r.get("images", [])],
                                 r.get("diff"))
                      for r in data.get("tool_results", [])],
        images=[Image(i["media_type"], _unb64(i["data"]) or b"") for i in data.get("images", [])],
        raw=data.get("raw"))


# Separates the system prompt's text that stays the same between requests (before it) from what changes
# per request (after it). Providers with prompt caching put a cache breakpoint here; for the others
# `join_system` turns it into a blank line.
SYSTEM_BOUNDARY = "\n\n\x1e\n\n"


def split_system(system: str | None) -> tuple[str, str]:
    """(the part that stays the same, the part that changes per request) of a system prompt."""
    if not system:
        return "", ""
    static, found, dynamic = system.partition(SYSTEM_BOUNDARY)
    return (static, dynamic) if found else (system, "")


def join_system(system: str | None) -> str | None:
    return system.replace(SYSTEM_BOUNDARY, "\n\n") if system else system


@dataclass
class LLMResponse:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    # Normalized: "end_turn", "tool_use", "max_tokens", or the provider's raw value
    stop_reason: str | None = None
    # A reasoning model's thinking, when the provider returns it (Ollama with think = true)
    thinking: str = ""
    # Tokens in the request (the whole conversation so far) and in the reply, when the provider says
    input_tokens: int | None = None
    output_tokens: int | None = None
    # The parts of input_tokens read from and written to the provider's prompt cache (they cost less / more)
    cached_input_tokens: int | None = None
    cache_write_tokens: int | None = None
    # The reply as the provider returned it, for Message.raw
    raw: dict[str, Any] | None = None
    # The model that wrote the reply, when the provider says (a server-side fallback can answer with another)
    model: str | None = None
    # When the provider shortened the conversation it keeps itself since the last reply: the tokens it had before
    # (0 when it doesn't say)
    compacted: int | None = None
    # Whether the model wrote it after it was given the newest tool results. Claude Code can still be making the calls of
    # one message when the first of them is answered
    replied: bool = True

    def to_message(self) -> Message:
        return Message(role="assistant", content=self.text, tool_calls=list(self.tool_calls), raw=self.raw)
