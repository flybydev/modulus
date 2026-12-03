# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import inspect
import datetime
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
# Progress events show this much of a tool call's arguments and result
EVENT_CHARS = 240
# The same tool call, with the same result, this many times in one step: probably going round in circles.
# The model is told so (not just the person watching), and after REPEAT_STOP times it has to answer.
REPEAT_WARNING = 3
REPEAT_STOP = 5
REPEAT_NOTE = ("\n\n[modulus: this is the {n}th time you've made exactly this call and got exactly this result. "
               "Doing it again won't change anything: read the result above, and fix what it says needs fixing "
               "somewhere else, or try another approach.]")
# Warn once a model's request fills this much of its context window
CONTEXT_WARNING = 0.8


class Stopped(Exception):
    """Someone stopped the request (the Stop button, or the page that asked went away)."""

    def __init__(self, message: str = "Stopped"):
        super().__init__(message)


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
                 max_iter: int = DEFAULT_MAX_ITER, memories: List[Memory] = None, remember: str = "exchanges",
                 today: bool = True):
        self.name = name
        self.llm = llm
        self.prompt = prompt
        self.tools = tools or {}
        # Max number of model turns that may request tools before the agent must answer
        self.max_iter = max_iter
        self.memories = memories or []
        # "exchanges": save each request and answer to the agent's (writable) vector memories
        self.remember = remember
        # Tell the model today's date: it doesn't know it, and takes its training year for "now"
        self.today = today
        self.last_tool_calls: List[ToolCallRecord] = []
        self.last_memory_events: List[MemoryEvent] = []
        self.last_answered = False
        self.last_thinking: List[str] = []       # a reasoning model's thinking, one entry per model turn
        self.last_stop_reason: Optional[str] = None
        # Each model call of the last request: {turn, text, calls (indexes into last_tool_calls), tokens, elapsed}
        self.last_turns: List[Dict[str, Any]] = []
        # Signs the last request was stuck: the same tool call over and over, a context that's nearly full
        self.last_warnings: List[str] = []
        # Called with {"event": "tool", ...} as tools run, so a chat can show what's happening
        self.on_event: Optional[Callable[[Dict[str, Any]], None]] = None
        # Set while a request runs; once it's set, the agent stops at the next model call, tool or token
        self.cancel = None

    def _system_prompt(self, injected_prompt: Optional[str], memory_context: Optional[str] = None) -> Optional[str]:
        # The date only, not the time, so the prompt (and a provider's prompt cache) changes once a day
        date = f"Today is {datetime.date.today():%A, %-d %B %Y (%Y-%m-%d)}." if self.today else None
        parts = [p for p in (self.prompt, injected_prompt, memory_context, date) if p]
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
        self.last_turns = []
        self.last_warnings = []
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
        emit = self.on_event or (lambda event: None)
        context = self.llm.context_window() if hasattr(self.llm, "context_window") else None
        max_turns = self.max_iter + 1
        repeats: Dict[str, int] = {}

        def warn(text: str) -> None:
            if text not in self.last_warnings:
                self.last_warnings.append(text)
                emit({"event": "warning", "text": text})

        def check():
            if self.cancel is not None and self.cancel.is_set():
                raise Stopped()

        def chat():
            check()
            turn = {"turn": len(self.last_turns) + 1, "text": "", "calls": []}
            self.last_turns.append(turn)
            emit({"event": "turn", "turn": turn["turn"], "max": max_turns})
            started = time.monotonic()
            extra = {}
            deadline = getattr(self, "_deadline", None)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"timed out after {self._timeout:g}s")
                extra["timeout"] = remaining
            # Stream when someone is watching (a chat with live progress), or could stop the request:
            # a streamed reply can be cut off between tokens
            if self.on_event or self.cancel is not None:
                def on_delta(kind, text):
                    check()
                    if deadline is not None and time.monotonic() > deadline:
                        raise TimeoutError(f"timed out after {self._timeout:g}s")
                    if self.on_event:
                        self.on_event({"event": "delta", "kind": kind, "text": text})
                extra["on_delta"] = on_delta
            if self.cancel is not None and _accepts(self.llm.chat, "cancel"):
                extra["cancel"] = self.cancel
            try:
                response = self.llm.chat(messages, system=system, tools=tool_specs or None, **extra)
            except Stopped:
                raise
            except Exception as e:
                # Stopping closes the connection under the request, which surfaces as a network error
                if self.cancel is not None and self.cancel.is_set():
                    raise Stopped() from e
                # Each provider's own timeout error, as one kind of error
                if deadline is not None and time.monotonic() >= deadline and not isinstance(e, TimeoutError):
                    raise TimeoutError(f"timed out after {self._timeout:g}s") from e
                raise
            if response.thinking:
                self.last_thinking.append(response.thinking)
            self.last_stop_reason = response.stop_reason
            turn.update(elapsed=round(time.monotonic() - started, 3), input_tokens=response.input_tokens,
                        output_tokens=response.output_tokens)
            # What the model wrote next to its tool calls ("the test fails because..."): its reasoning, for
            # models that don't think out loud. A final answer is the step's output instead.
            if response.tool_calls and response.text.strip():
                turn["text"] = response.text.strip()
            emit({"event": "turn_done", "turn": turn["turn"], "max": max_turns, "elapsed": turn["elapsed"],
                  "input_tokens": response.input_tokens, "output_tokens": response.output_tokens, "context": context,
                  "text": turn["text"] or None, "tools": [c.name for c in response.tool_calls]})
            full = not any("of the model's context" in w for w in self.last_warnings)
            if full and context and response.input_tokens and response.input_tokens >= CONTEXT_WARNING * context:
                warn(f"the conversation fills {response.input_tokens * 100 // context}% of the model's context "
                     f"({response.input_tokens} of num_ctx = {context} tokens): it may lose track of the start")
            return response

        # Up to max_iter rounds of tool use, then one final turn without tools to force an answer
        stuck = None
        for _ in range(self.max_iter):
            response = chat()
            messages.append(response.to_message())

            if not response.tool_calls:
                return response.text, bool(response.text)

            results = []
            for call in response.tool_calls:
                check()
                arguments = json.dumps(call.arguments, ensure_ascii=False) if call.arguments is not None else call.raw_arguments
                emit({"event": "tool", "name": call.name, "arguments": _event_arguments(call.arguments, arguments)})
                started = time.monotonic()
                result = self._run_tool(call)
                results.append(result)
                emit({"event": "tool_done", "name": call.name, "is_error": result.is_error,
                      "result": _clip(result.content, EVENT_CHARS), "elapsed": round(time.monotonic() - started, 3)})
                key = f"{call.name} {arguments} -> {result.content}"
                repeats[key] = repeats.get(key, 0) + 1
                if repeats[key] == REPEAT_WARNING:
                    warn(f"called {call.name}({_clip(arguments or '', 80)}) {REPEAT_WARNING} times with the same result")
                if repeats[key] >= REPEAT_WARNING:
                    result.content += REPEAT_NOTE.format(n=repeats[key])
                if repeats[key] >= REPEAT_STOP:
                    stuck = call.name
            for call, result in zip(response.tool_calls, results):
                self.last_turns[-1]["calls"].append(len(self.last_tool_calls))
                self.last_tool_calls.append(ToolCallRecord(call.name, call.arguments, result.content, result.is_error))
            messages.append(Message(role="tool", tool_results=results))
            if stuck:
                warn(f"stopped calling tools: it made the same {stuck} call {REPEAT_STOP} times with the same result")
                break

        # Out of tool budget (or going round in circles): tools stay defined (providers require it
        # when history contains tool calls), but we tell the model to stop calling them and ignore
        # any further calls.
        messages.append(Message(role="user", content=(
            f"You have made the same {stuck} call {REPEAT_STOP} times with the same result, so tools are "
            "switched off. Answer now with what you have, and say plainly what didn't work and why."
            if stuck else
            "You have reached the tool call limit. Do not call any more tools; "
            "answer now using the information you have."
        )))
        response = chat()
        text = response.text or (f"[{self.name} stopped: it kept making the same {stuck} call]" if stuck else
                                 f"[{self.name} stopped after {self.max_iter} rounds of tool calls without answering]")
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


def _accepts(fn, name: str) -> bool:
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _event_arguments(parsed, text: Optional[str]) -> str:
    """
    A tool call's arguments for progress events: each long value is shortened rather than the whole
    JSON, so every argument (a file's path next to its long contents) still shows, as valid JSON.
    """
    if not isinstance(parsed, dict):
        return _clip(text or "", EVENT_CHARS)
    share = max(40, EVENT_CHARS // max(1, len(parsed)))
    short = {k: _clip(v, share) if isinstance(v, str) else v for k, v in parsed.items()}
    return _clip(json.dumps(short, ensure_ascii=False), EVENT_CHARS * 2)
