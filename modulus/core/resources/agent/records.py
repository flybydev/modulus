# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What is kept and shown of an agent's work: its tool calls and memory events, shortened for a trace, a memory or an event."""

import json
from dataclasses import dataclass
from typing import Any

TOOL_RESULT_CHARS = 300
# Progress events show this much of a tool call's arguments and result, and of a change's diff
EVENT_CHARS = 240
DIFF_CHARS = 20000
# How much of an agent's answer its step_done carries, for whoever shows it
MAX_ANSWER = 20_000


@dataclass
class ToolCallRecord:
    """What happened when the agent called a tool (for intermediate output / debugging)."""
    name: str
    arguments: dict[str, Any] | None
    result: str
    is_error: bool
    # Seconds it took, and the part of them it waited for the person's answer (an approval), for modulus insights
    elapsed: float | None = None
    waited: float | None = None
    # Why the model made the call, in its words, for the person (taken out of the arguments: see with_purpose)
    purpose: str | None = None

    def summary(self) -> str:
        args = json.dumps(self.arguments) if self.arguments is not None else "?"
        return f"{self.name}({args}) -> {'ERROR ' if self.is_error else ''}{clip_result(self.result, TOOL_RESULT_CHARS)}"

    def to_dict(self, result_chars: int = TOOL_RESULT_CHARS) -> dict[str, Any]:
        """For conversation memory: enough to replay the call later, with the result shortened."""
        return {"name": self.name, "arguments": self.arguments or {},
                "result": clip_result(self.result, result_chars), "is_error": self.is_error,
                **({"purpose": self.purpose} if self.purpose else {})}

    def to_trace(self) -> dict[str, Any]:
        """For a run's trace: the call, its whole result and how long it took, when that's known."""
        times = {"elapsed": self.elapsed, "waited": self.waited}
        return (self.to_dict(len(self.result)) | {"arguments": self.arguments}
                | {name: seconds for name, seconds in times.items() if seconds is not None})


@dataclass
class MemoryEvent:
    """What the agent recalled from or saved to a memory (for intermediate output / debugging)."""
    memory: str
    direction: str      # "recall" or "save"
    detail: str
    is_error: bool = False


def clip_result(text: str, limit: int) -> str:
    """Not start_of() of core/text.py: tool results end in line breaks, which would put the mark on its own line."""
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def tool_event(name: str, arguments: dict[str, Any] | None, text: str | None, purpose: str | None) -> dict[str, Any]:
    return {"event": "tool", "name": name, "arguments": event_arguments(arguments, text),
            **({"purpose": purpose} if purpose else {})}


def event_arguments(parsed, text: str | None) -> str:
    """
    A tool call's arguments for progress events: each long value is shortened rather than the whole
    JSON, so every argument (a file's path next to its long contents) still shows, as valid JSON.
    """
    if not isinstance(parsed, dict):
        return clip_result(text or "", EVENT_CHARS)
    share = max(40, EVENT_CHARS // max(1, len(parsed)))
    short = {k: clip_result(v, share) if isinstance(v, str) else v for k, v in parsed.items()}
    return clip_result(json.dumps(short, ensure_ascii=False), EVENT_CHARS * 2)
