# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import json
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from modulus.core.resources.llm.llm import LLM
from modulus.core.resources.llm.messages import Message, ToolCall, ToolResult
from modulus.core.resources.memory import ConversationMemory, Memory, Turn, VectorMemory
from modulus.core.resources.tool import Tool, ToolArgumentError

DEFAULT_MAX_ITER = 5
REMEMBER_MODES = ("exchanges", "none")
# With tools attached, some models (qwen3:8b) answer "I don't have access to previous messages"
# even when the earlier turns are right there in the conversation; saying so fixes it
HISTORY_NOTE = ("## Conversation\n\nThis is an ongoing conversation. The messages before the latest one are "
                "earlier turns with this same user, and you can see all of them: use them to answer follow-ups "
                "and questions about what was said or done earlier.")
# Keep recalled text and tool results short so memory doesn't crowd out the actual request
NOTE_CHARS = 600
TOOL_RESULT_CHARS = 300


@dataclass
class ToolCallRecord:
    """What happened when the agent called a tool (for intermediate output / debugging)."""
    name: str
    arguments: Optional[Dict[str, Any]]
    result: str
    is_error: bool

    def summary(self) -> str:
        args = json.dumps(self.arguments) if self.arguments is not None else "?"
        return f"{self.name}({args}) -> {'ERROR ' if self.is_error else ''}{_clip(self.result, TOOL_RESULT_CHARS)}"

    def to_dict(self) -> Dict[str, Any]:
        """For conversation memory: enough to replay the call later, with the result shortened."""
        return {"name": self.name, "arguments": self.arguments or {},
                "result": _clip(self.result, TOOL_RESULT_CHARS), "is_error": self.is_error}


@dataclass
class MemoryEvent:
    """What the agent recalled from or saved to a memory (for intermediate output / debugging)."""
    memory: str
    direction: str      # "recall" or "save"
    detail: str
    is_error: bool = False


class Agent:
    def __init__(self, name: str, llm: LLM, prompt: str = None, tools: Dict[str, Tool] = None,
                 max_iter: int = DEFAULT_MAX_ITER, memories: List[Memory] = None, remember: str = "exchanges"):
        self.name = name
        self.llm = llm
        self.prompt = prompt
        self.tools = tools or {}
        # Max number of model turns that may request tools before the agent must answer
        self.max_iter = max_iter
        self.memories = memories or []
        # "exchanges": save each request and answer to the agent's (writable) vector memories
        self.remember = remember
        self.last_tool_calls: List[ToolCallRecord] = []
        self.last_memory_events: List[MemoryEvent] = []
        self.last_answered = False
        self.last_thinking: List[str] = []       # a reasoning model's thinking, one entry per model turn
        self.last_stop_reason: Optional[str] = None
        # Called with {"event": "tool", ...} as tools run, so a chat can show what's happening
        self.on_event: Optional[Callable[[Dict[str, Any]], None]] = None

    def _system_prompt(self, injected_prompt: Optional[str], memory_context: Optional[str] = None) -> Optional[str]:
        parts = [p for p in (self.prompt, injected_prompt, memory_context) if p]
        return "\n\n".join(parts) if parts else None

    # ----------------------------
    # Memory
    # ----------------------------

    def _recall(self, query: str, session_id: Optional[str]) -> Tuple[Optional[str], List[Message]]:
        """
        Returns notes for the system prompt (from vector memories) and this session's earlier
        turns as chat messages (from conversation memory). The turns are replayed as real
        messages, tool calls included: models treat a transcript pasted into the system prompt
        as background, and answer "I don't have access to previous messages".
        """
        sections = []
        history: List[Message] = []
        for memory in self.memories:
            try:
                if isinstance(memory, ConversationMemory):
                    if not session_id:
                        continue
                    turns = memory.history(session_id, self.name)
                    self.last_memory_events.append(MemoryEvent(memory.name, "recall", f"{len(turns)} earlier turns"))
                    history = _replay(turns)
                elif isinstance(memory, VectorMemory):
                    # Exchanges from this session are already in the conversation history above
                    hits = [h for h in memory.search(query, k=memory.top_k + 5)
                            if not (session_id and h.metadata.get("session_id") == session_id)][:memory.top_k]
                    scores = ", ".join(f"{h.score:.2f}" for h in hits)
                    self.last_memory_events.append(MemoryEvent(
                        memory.name, "recall", f"{len(hits)} recalled" + (f" ({scores})" if hits else "")))
                    if hits:
                        notes = "\n".join(
                            ("- From an earlier, separate conversation:\n  " if h.metadata.get("kind") == "exchange" else "- ")
                            + _clip(h.text, NOTE_CHARS).replace("\n", "\n  ")
                            for h in hits)
                        sections.append(f"Notes recalled from memory `{memory.name}`, most relevant first:\n{notes}")
            except Exception as e:
                # A memory that can't be reached (e.g. the embedding server is down) shouldn't fail the request
                self.last_memory_events.append(MemoryEvent(memory.name, "recall", f"{type(e).__name__}: {e}", True))

        # Saved exchanges include past answers, and models copy them, wrong ones included
        # ("I don't have access to previous messages"), so frame notes as background only
        notes = ("## Memory\n\nBackground from earlier conversations and saved notes. It is not part of the "
                 "current conversation, it can be out of date, and earlier answers are not a template for "
                 "yours: answer from the current conversation and tool results, using these only for facts.\n\n"
                 + "\n\n".join(sections)) if sections else None
        return notes, history

    def _save(self, query: str, reply: str, session_id: Optional[str], answered: bool) -> None:
        failed = any(record.is_error for record in self.last_tool_calls)
        for memory in self.memories:
            try:
                if isinstance(memory, ConversationMemory):
                    if session_id:
                        tools = [record.to_dict() for record in self.last_tool_calls]
                        memory.append(session_id, self.name, Turn(query, reply, tools, time.time()))
                        self.last_memory_events.append(MemoryEvent(memory.name, "save", "saved turn"))
                elif isinstance(memory, VectorMemory) and self.remember == "exchanges" and not memory.read_only:
                    # Failed exchanges ("the gimbal didn't respond") would be recalled later as if
                    # they were facts, so only successful ones are kept
                    if failed or not answered:
                        self.last_memory_events.append(MemoryEvent(
                            memory.name, "save", "skipped (a tool failed)" if failed else "skipped (no answer)"))
                        continue
                    tools = "".join(f"Tool: {record.summary()}\n" for record in self.last_tool_calls)
                    text = f"User: {query}\n{tools}{self.name}: {reply}"
                    memory.add(text, {"kind": "exchange", "agent": self.name, "session_id": session_id})
                    self.last_memory_events.append(MemoryEvent(memory.name, "save", "saved exchange"))
            except Exception as e:
                self.last_memory_events.append(MemoryEvent(memory.name, "save", f"{type(e).__name__}: {e}", True))

    def _run_tool(self, call: ToolCall) -> ToolResult:
        tool = self.tools.get(call.name)

        if tool is None:
            content = f"Error: unknown tool '{call.name}'. Available tools: {', '.join(self.tools) or 'none'}"
            return ToolResult(call.id, call.name, content, is_error=True)

        if call.arguments is None:
            content = f"Error: arguments were not valid JSON: {call.raw_arguments!r}"
            return ToolResult(call.id, call.name, content, is_error=True)

        try:
            return ToolResult(call.id, call.name, tool.call(call.arguments))
        except ToolArgumentError as e:
            return ToolResult(call.id, call.name, f"Error: invalid arguments: {e}", is_error=True)
        except Exception as e:
            # Report tool failures to the model so it can recover, rather than crashing the task
            return ToolResult(call.id, call.name, f"Error: {type(e).__name__}: {e}", is_error=True)

    def message(self, input_text: str, injected_prompt: str = None, session_id: Optional[str] = None,
                query: Optional[str] = None, save: bool = True, timeout: Optional[float] = None) -> str:
        """
        Answer `input_text`, calling tools as needed. `query` is the user's request in plain words,
        used to search memory and to save the exchange (defaults to `input_text`); `session_id`
        selects the conversation history, if the agent has conversation memory. With save=False
        the exchange isn't saved to memory (see `save`). With a `timeout` (seconds), raises
        TimeoutError once the model calls have taken that long.
        """
        query = query if query is not None else input_text
        self.last_tool_calls = []
        self.last_memory_events = []
        self.last_thinking = []
        self._deadline = time.monotonic() + timeout if timeout else None
        self._timeout = timeout
        if not self.memories:
            reply, self.last_answered = self._answer(input_text, self._system_prompt(injected_prompt))
            return reply

        notes, history = self._recall(query, session_id)
        if history:
            notes = HISTORY_NOTE + ("\n\n" + notes if notes else "")
        reply, self.last_answered = self._answer(input_text, self._system_prompt(injected_prompt, notes), history)
        if save:
            self._save(query, reply, session_id, self.last_answered)
        return reply

    def save(self, query: str, reply: str, session_id: Optional[str], answered: bool,
             tool_calls: List[ToolCallRecord]) -> List[MemoryEvent]:
        """
        Save an exchange that was answered earlier with save=False. A flow that loops runs an agent
        several times per request, and saves only its final answer, once the flow is done.
        """
        self.last_tool_calls = list(tool_calls)
        self.last_memory_events = []
        self._save(query, reply, session_id, answered)
        return self.last_memory_events

    def _answer(self, input_text: str, system: Optional[str],
                history: Optional[List[Message]] = None) -> Tuple[str, bool]:
        """Run the tool loop after any earlier turns. Returns the reply and whether the model actually answered."""
        tool_specs = [tool.spec() for tool in self.tools.values()]
        messages: List[Message] = [*(history or []), Message(role="user", content=input_text)]

        def chat():
            extra = {}
            deadline = getattr(self, "_deadline", None)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"timed out after {self._timeout:g}s")
                extra["timeout"] = remaining
            # Stream only when someone is watching (a chat with live progress)
            if self.on_event:
                def on_delta(kind, text):
                    if deadline is not None and time.monotonic() > deadline:
                        raise TimeoutError(f"timed out after {self._timeout:g}s")
                    self.on_event({"event": "delta", "kind": kind, "text": text})
                extra["on_delta"] = on_delta
            try:
                response = self.llm.chat(messages, system=system, tools=tool_specs or None, **extra)
            except Exception as e:
                # Each provider's own timeout error, as one kind of error
                if deadline is not None and time.monotonic() >= deadline and not isinstance(e, TimeoutError):
                    raise TimeoutError(f"timed out after {self._timeout:g}s") from e
                raise
            if response.thinking:
                self.last_thinking.append(response.thinking)
            self.last_stop_reason = response.stop_reason
            return response

        # Up to max_iter rounds of tool use, then one final turn without tools to force an answer
        for _ in range(self.max_iter):
            response = chat()
            messages.append(response.to_message())

            if not response.tool_calls:
                return response.text, bool(response.text)

            results = []
            for call in response.tool_calls:
                if self.on_event:
                    self.on_event({"event": "tool", "name": call.name})
                results.append(self._run_tool(call))
            for call, result in zip(response.tool_calls, results):
                self.last_tool_calls.append(ToolCallRecord(call.name, call.arguments, result.content, result.is_error))
            messages.append(Message(role="tool", tool_results=results))

        # Out of tool budget: tools stay defined (providers require it when history contains tool
        # calls), but we tell the model to stop calling them and ignore any further calls.
        messages.append(Message(role="user", content=(
            "You have reached the tool call limit. Do not call any more tools; "
            "answer now using the information you have."
        )))
        response = chat()
        text = response.text or f"[{self.name} stopped after {self.max_iter} rounds of tool calls without answering]"
        return text, bool(response.text)


def _replay(turns: List[Turn]) -> List[Message]:
    """Earlier turns as the messages they were: user, tool calls and their results, reply."""
    messages: List[Message] = []
    for i, turn in enumerate(turns):
        messages.append(Message(role="user", content=turn.user))
        if turn.tools:
            calls = [ToolCall(f"history_{i}_{j}", t["name"], t["arguments"]) for j, t in enumerate(turn.tools)]
            messages.append(Message(role="assistant", tool_calls=calls))
            messages.append(Message(role="tool", tool_results=[
                ToolResult(call.id, call.name, t["result"], t["is_error"]) for call, t in zip(calls, turn.tools)]))
        messages.append(Message(role="assistant", content=turn.reply))
    return messages


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + "…"
