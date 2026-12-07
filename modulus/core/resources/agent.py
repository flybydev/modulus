# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import contextvars
import copy
import inspect
import os
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
import datetime
import json
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from modulus.core.resources.human import ask_user, can_ask, drain_interjections, steer_requested, steering
from modulus.core.resources.llm.llm import LLM
from modulus.core.resources.llm.messages import Message, ToolCall, ToolResult
from modulus.core.resources.llm.prices import cost, money
from modulus.core.resources.memory import ConversationMemory, Memory, Turn, VectorMemory
from modulus.core.resources.tool import Tool, ToolArgumentError, ToolSpec

# Per-call workspace override (used by AgentTool/Flow isolation = "worktree") so concurrent workers don't share os.environ
WORKSPACE_OVERRIDE: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("modulus_workspace", default=None)
ORIGIN_WORKSPACE: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("modulus_origin_workspace", default=None)
ORIGIN_BRANCH: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("modulus_origin_branch", default=None)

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
# Progress events show this much of a tool call's arguments and result, and of a change's diff
EVENT_CHARS = 240
DIFF_CHARS = 20000
# The same tool call, with the same result, this many times in one step: probably going round in circles.
# The model is told so (not just the person watching), and after REPEAT_STOP times it has to answer.
REPEAT_WARNING = 3
REPEAT_STOP = 5
REPEAT_NOTE = ("\n\n[modulus: this is the {n}th time you've made exactly this call and got exactly this result. "
               "Doing it again won't change anything: read the result above, and fix what it says needs fixing "
               "somewhere else, or try another approach.]")
# Warn once a model's request fills this much of its context window
CONTEXT_WARNING = 0.8
# Errors after which a model's fallback is tried (`fallback` on an [llm] block): overloaded, rate limited,
# a server error or a connection that failed or stalled. Not errors in the request itself (a 400)
RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}
RETRYABLE_NAMES = ("Timeout", "Connection", "Overloaded", "RateLimit", "ServiceUnavailable", "InternalServer",
                   "Stall", "ServerError", "DeadlineExceeded", "ResourceExhausted", "Unavailable", "APIStatusError")


def worth_retrying(error: BaseException) -> bool:
    """Whether a model call's error is the provider's trouble (try another model) rather than the request's."""
    for e in (error, error.__cause__):
        if e is None:
            continue
        status = getattr(e, "status_code", None) or getattr(e, "code", None) or getattr(getattr(e, "response", None), "status_code", None)
        if isinstance(status, int) and status in RETRYABLE_STATUS:
            return True
        if isinstance(status, int) and 400 <= status < 500:
            return False
        if any(n in type(e).__name__ for n in RETRYABLE_NAMES) or isinstance(e, (ConnectionError, OSError)):
            return True
    return False


# How deep agents may hand tasks to agents (lead -> worker -> helper ...)
MAX_AGENT_DEPTH = 4
# Compacting a long request (compact_at): tool results older than the last few rounds are cleared first,
# and if that isn't enough, the work so far is summarized, keeping the last few rounds as they were
KEEP_ROUNDS = 3
# How much of each tool result the summary model is shown
SUMMARY_RESULT_CHARS = 4000
CLEARED = "[cleared to keep the conversation short: call the tool again if you need this]"
SUMMARY_REQUEST = (
    "The conversation is getting long, so it will be shortened. Write a summary of the work so far that "
    "lets you carry on without it: the task, what you found out (files, functions, line numbers and facts "
    "that matter), every change made so far and where, commands and tests run and their results, decisions "
    "and why, and what's left to do. Be specific and complete; leave out what no longer matters. Don't call "
    "any tools: answer with the summary only.")


# The agent whose tool is running, so a tool that runs models itself (Flow's try_flow) can spend
# from that agent's budget and report under it
_running: "contextvars.ContextVar[Optional[Agent]]" = contextvars.ContextVar("modulus_running_agent", default=None)


def running_agent() -> Optional["Agent"]:
    """The agent whose tool call is running now, if any."""
    return _running.get()


@dataclass
class Conversation:
    """
    An agent's request as it stood when it answered: every message (the request at `start`, earlier
    turns before it), and the system prompt it was sent with. A flow step that goes round a loop with
    keep_context = true carries on from it, rather than starting over from a summary of its last answer.
    """
    messages: List[Message]
    start: int
    system: Optional[str]


class Budget:
    """
    Dollars a request may spend (`max_cost`), with the budgets it's part of: an agent's is inside
    the flow's, and an agent it hands a task to spends from both. Every model call is charged all
    the way up, so a limit anywhere in the chain stops the work under it.
    """

    def __init__(self, limit: Optional[float] = None, parent: Optional["Budget"] = None):
        self.limit = limit
        self.parent = parent
        self.spent = 0.0
        self._lock = threading.Lock()

    def charge(self, dollars: float) -> None:
        budget = self
        while budget is not None:
            with budget._lock:
                budget.spent += dollars
            budget = budget.parent

    def exceeded(self) -> Optional["Budget"]:
        """The innermost budget that's used up, or None."""
        budget = self
        while budget is not None:
            with budget._lock:
                if budget.limit is not None and budget.spent >= budget.limit:
                    return budget
            budget = budget.parent
        return None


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

    def to_dict(self, result_chars: int = TOOL_RESULT_CHARS) -> Dict[str, Any]:
        """For conversation memory: enough to replay the call later, with the result shortened."""
        return {"name": self.name, "arguments": self.arguments or {},
                "result": _clip(self.result, result_chars), "is_error": self.is_error}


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
                 today: bool = True, max_cost: Optional[float] = None,
                 context: Optional[Callable[[], str]] = None, compact_at: Optional[int] = None,
                 compact_llm: Optional[LLM] = None, turn_context: Optional[Callable[[], str]] = None,
                 skills=None):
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
        # A function whose text joins the system prompt on every request (`context` in the agent's file):
        # what it should know about where it works right now, like a repository's branch and guide
        self.context = context
        # A function whose text is added to each new message instead (`turn_context`): what changes between
        # requests, like uncommitted files. In the system prompt it would change the start of every request,
        # and the provider's prompt cache of the conversation would be lost each time
        self.turn_context = turn_context
        # The skills it may load (modulus.core.skills.SkillSet): their names and descriptions join the system
        # prompt, and its load_skill tool returns one's instructions
        self.skills = skills
        if skills is not None:
            from modulus.core.skills import TOOL_NAME, load_skill_tool
            self.tools = {**self.tools, TOOL_NAME: load_skill_tool(skills)}
        # Once a model call's prompt has this many tokens, older work in the request is shortened (see _compact),
        # summarized by compact_llm when it has one (a cheaper model), else by its own
        self.compact_at = compact_at
        self.compact_llm = compact_llm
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
        # How many agents up the chain handed this one its task (0: a flow step runs it), and their names,
        # so an agent tool can't hand a task to an agent that's waiting on it (a loop)
        self.depth = 0
        self.chain: Tuple[str, ...] = ()
        # True while a request runs
        self.busy = False
        # Dollars one request may spend, including what agents it hands tasks to spend; None: no limit
        self.max_cost = max_cost
        # The budget of whatever runs this agent (its flow, or the agent that handed it the task)
        self.parent_budget: Optional[Budget] = None
        # The last request's whole conversation, to carry on from (see Conversation)
        self.last_conversation: Optional[Conversation] = None
        self.budget = Budget()

    def fork(self) -> "Agent":
        """
        A copy for one request: the same model, prompt, tools, memories and settings, with its own
        per-request state (what it last did, its budget, events, stop flag). Flow steps and agent tools
        run a fork, so one agent can work on several requests, or several parts of one, at the same time.
        """
        twin = copy.copy(self)
        twin.last_tool_calls, twin.last_memory_events, twin.last_thinking = [], [], []
        twin.last_turns, twin.last_warnings = [], []
        twin.last_answered, twin.last_stop_reason, twin.last_conversation = False, None, None
        twin.on_event, twin.cancel, twin.parent_budget = None, None, None
        twin.depth, twin.chain, twin.busy = 0, (), False
        twin.budget = Budget()
        return twin

    def adopt(self, fork: "Agent") -> None:
        """Take on what a fork of this agent last did, so `last_*` here describe its latest request."""
        for key in ("last_tool_calls", "last_memory_events", "last_thinking", "last_turns", "last_warnings",
                    "last_answered", "last_stop_reason", "last_conversation", "budget"):
            setattr(self, key, getattr(fork, key))

    def _context(self, function: Optional[Callable[[], str]], key: str) -> Optional[str]:
        if function is None:
            return None
        try:
            return str(function() or "").strip() or None
        except Exception as e:
            # Without it the agent knows less, but can still work (and find out with its tools)
            self.last_warnings.append(f"its {key} function failed: {type(e).__name__}: {e}")
            if self.on_event:
                self.on_event({"event": "warning", "text": self.last_warnings[-1]})
            return None

    def _system_prompt(self, injected_prompt: Optional[str], memory_context: Optional[str] = None) -> Optional[str]:
        # The date only, not the time, so the prompt (and a provider's prompt cache) changes once a day
        date = f"Today is {datetime.date.today():%A, %-d %B %Y (%Y-%m-%d)}." if self.today else None
        context = self._context(self.context, "context")
        skills = self._context(self.skills.prompt, "skills") if self.skills is not None else None
        parts = [p for p in (self.prompt, injected_prompt, context, skills, memory_context, date) if p]
        return "\n\n".join(parts) if parts else None

    def _with_turn_context(self, text: str) -> str:
        """The new message, with what the turn_context function says about right now after it."""
        now = self._context(self.turn_context, "turn_context")
        return f"{text}\n\n{now}" if now else text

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
                        chars = getattr(memory, "tool_result_chars", TOOL_RESULT_CHARS)
                        tools = [record.to_dict(chars) for record in self.last_tool_calls]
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

        token = _running.set(self)
        try:
            result = tool.call(call.arguments, caller=self) if isinstance(tool, AgentTool) else tool.call(call.arguments)
            return ToolResult(call.id, call.name, str(result), images=list(getattr(result, "images", None) or []),
                              diff=getattr(result, "diff", None))
        except Stopped:
            raise
        except ToolArgumentError as e:
            return ToolResult(call.id, call.name, f"Error: invalid arguments: {e}", is_error=True)
        except ValueError as e:
            return ToolResult(call.id, call.name, f"Error: {e}", is_error=True)
        except Exception as e:
            # Report tool failures to the model so it can recover, rather than crashing the task
            return ToolResult(call.id, call.name, f"Error: {type(e).__name__}: {e}", is_error=True)
        finally:
            _running.reset(token)

    def message(self, input_text: str, injected_prompt: str = None, session_id: Optional[str] = None,
                query: Optional[str] = None, save: bool = True, timeout: Optional[float] = None,
                resume: Optional[Conversation] = None) -> str:
        """
        Answer `input_text`, calling tools as needed. `query` is the user's request in plain words,
        used to search memory and to save the exchange (defaults to `input_text`); `session_id`
        selects the conversation history, if the agent has conversation memory. With save=False
        the exchange isn't saved to memory (see `save`). With a `timeout` (seconds), raises
        TimeoutError once the model calls have taken that long. With `resume`, it carries on from an
        earlier request's conversation: `input_text` is added to it as the next message, sent with the
        same system prompt, so the provider's prompt cache still covers everything before it.
        """
        self.busy = True
        try:
            return self._message(input_text, injected_prompt, session_id, query, save, timeout, resume)
        finally:
            self.busy = False

    def _message(self, input_text: str, injected_prompt: Optional[str], session_id: Optional[str],
                 query: Optional[str], save: bool, timeout: Optional[float],
                 resume: Optional[Conversation] = None) -> str:
        query = query if query is not None else input_text
        self.budget = Budget(self.max_cost, self.parent_budget)
        self.last_tool_calls = []
        self.last_memory_events = []
        self.last_thinking = []
        self.last_turns = []
        self.last_warnings = []
        self._deadline = time.monotonic() + timeout if timeout else None
        self._timeout = timeout
        # Memory searches and saves the request as asked (`query`), without the context added to it
        input_text = self._with_turn_context(input_text)
        if resume is not None:
            reply, self.last_answered = self._answer(input_text, resume.system, resume.messages, resume.start)
            return reply
        if not self.memories:
            reply, self.last_answered = self._answer(input_text, self._system_prompt(injected_prompt))
            return reply

        notes, history = self._recall(query, session_id)
        # From the first request of a conversation, not only once there's history: the system prompt then
        # stays the same from one request to the next, and the provider's prompt cache keeps working
        keeps_conversation = session_id and any(isinstance(m, ConversationMemory) for m in self.memories)
        if history or keeps_conversation:
            notes = HISTORY_NOTE + ("\n\n" + notes if notes else "")
        reply, self.last_answered = self._answer(input_text, self._system_prompt(injected_prompt, notes), history)
        if save:
            self._save(query, reply, session_id, self.last_answered)
        return reply

    def _compact(self, messages: List[Message], start: int, cleared: bool, chat_raw, warn, tokens: int) -> bool:
        """
        Shorten this request's work in `messages` (everything after index `start`, the request) in place.
        The first time, clear the results of tool calls older than the last KEEP_ROUNDS rounds; if the
        prompt is still too long after that (cleared=True), summarize everything but those last rounds
        into the request. Returns whether results were cleared since the last summary.
        """
        rounds = [i for i in range(start + 1, len(messages)) if messages[i].role == "assistant"]
        if len(rounds) <= KEEP_ROUNDS:
            return cleared
        keep_from = rounds[-KEEP_ROUNDS]
        if not cleared:
            count = 0
            for message in messages[start + 1:keep_from]:
                for result in message.tool_results:
                    if result.content != CLEARED and (len(result.content) > len(CLEARED) or result.images):
                        result.content = CLEARED
                        result.images = []
                        count += 1
            if count:
                _rebuild(messages)
                warn(f"the request reached {tokens} tokens (compact_at = {self.compact_at}): cleared {count} older tool results")
                return True
        if self.compact_llm is not None:
            summary = self._summarize(messages[:keep_from])
        else:
            summary = chat_raw(messages[:keep_from] + [Message(role="user", content=SUMMARY_REQUEST)]).text.strip()
        if not summary:
            return cleared
        request = messages[start]
        messages[start] = Message(role="user", content=(
            f"{request.content}\n\n## Your work on this so far (summarized to keep the conversation short)\n\n{summary}"))
        del messages[start + 1:keep_from]
        _rebuild(messages)
        warn(f"the request reached {tokens} tokens (compact_at = {self.compact_at}): summarized the work so far")
        return False

    def _summarize(self, messages: List[Message]) -> str:
        """The work so far, summarized by compact_llm from a plain-text transcript (any model can read it)."""
        lines = []
        for message in messages:
            if message.role == "user":
                lines.append(f"### Request or feedback\n{message.content}")
            elif message.role == "assistant":
                calls = "".join(f"\n[called {c.name}({_clip(json.dumps(c.arguments), 400)})]" for c in message.tool_calls)
                lines.append(f"### You\n{message.content}{calls}")
            else:
                lines += [f"### Result of {r.name}\n{_clip(r.content, SUMMARY_RESULT_CHARS)}" for r in message.tool_results]
        response = self.compact_llm.chat([Message(role="user", content=SUMMARY_REQUEST + "\n\n" + "\n\n".join(lines))])
        dollars = cost(getattr(self.compact_llm, "price", None), response.input_tokens, response.output_tokens,
                       response.cached_input_tokens, response.cache_write_tokens)
        if dollars:
            self.budget.charge(dollars)
            if self.on_event:
                self.on_event({"event": "turn_done", "turn": len(self.last_turns), "max": 0, "elapsed": 0,
                               "input_tokens": response.input_tokens, "output_tokens": response.output_tokens,
                               "cost": dollars, "text": None, "tools": []})
        return response.text.strip()

    @property
    def last_cost(self) -> float:
        """Dollars the last request spent, with the agents it handed tasks to (0 when prices are unknown)."""
        return self.budget.spent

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

    def _answer(self, input_text: str, system: Optional[str], history: Optional[List[Message]] = None,
                start: Optional[int] = None) -> Tuple[str, bool]:
        """
        Run the tool loop after any earlier turns. Returns the reply and whether the model actually answered.
        `start` is where the request's own work begins when it carries on from an earlier conversation.
        """
        messages: List[Message] = [*(history or []), Message(role="user", content=input_text)]
        start = len(messages) - 1 if start is None else start
        try:
            return self._loop(messages, system, start)
        finally:
            self.last_conversation = Conversation(messages, start, system)

    def _loop(self, messages: List[Message], system: Optional[str], start: int) -> Tuple[str, bool]:
        tool_specs = [tool.spec() for tool in self.tools.values()]
        emit = self.on_event or (lambda event: None)
        context = self.llm.context_window() if hasattr(self.llm, "context_window") else None
        max_turns = self.max_iter + 1
        repeats: Dict[str, int] = {}

        def warn(text: str) -> None:
            if text not in self.last_warnings:
                self.last_warnings.append(text)
                emit({"event": "warning", "text": text})

        class _SteerNow(Exception):
            pass

        def check():
            if self.cancel is not None and self.cancel.is_set():
                raise Stopped()

        def interject() -> bool:
            queued = drain_interjections()
            if not queued:
                return False
            text = "\n\n".join(queued)
            messages.append(Message(role="user", content=text))
            emit({"event": "interject", "text": text})
            return True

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
                    if steer_requested():
                        raise _SteerNow()
                    if deadline is not None and time.monotonic() > deadline:
                        raise TimeoutError(f"timed out after {self._timeout:g}s")
                    if self.on_event:
                        self.on_event({"event": "delta", "kind": kind, "text": text})
                extra["on_delta"] = on_delta
            llm = self.llm
            while True:
                call = dict(extra)
                if self.cancel is not None and _accepts(llm.chat, "cancel"):
                    call["cancel"] = self.cancel
                try:
                    response = llm.chat(messages, system=system, tools=tool_specs or None, **call)
                    break
                except (Stopped, _SteerNow):
                    raise
                except Exception as e:
                    # Stopping closes the connection under the request, which surfaces as a network error
                    if self.cancel is not None and self.cancel.is_set():
                        raise Stopped() from e
                    # Each provider's own timeout error, as one kind of error
                    if deadline is not None and time.monotonic() >= deadline and not isinstance(e, TimeoutError):
                        raise TimeoutError(f"timed out after {self._timeout:g}s") from e
                    fallback = getattr(llm, "fallback", None)
                    if fallback is not None and worth_retrying(e):
                        warn(f"{llm.get_model()} failed ({type(e).__name__}: {str(e)[:120]}): this turn uses its "
                             f"fallback, {fallback.get_model()}")
                        if type(fallback) is not type(llm):
                            # Turns as another provider returned them (thinking blocks, signatures) can't be sent on
                            _rebuild(messages)
                        llm = fallback
                        continue
                    if can_ask():
                        detail = str(e).strip()
                        if len(detail) > 200:
                            detail = detail[:197] + "..."
                        model_name = llm.get_model() if hasattr(llm, "get_model") else self.name
                        question = (f"Model call failed ({model_name}: {type(e).__name__}: {detail}). "
                                    f"How would you like to proceed?")
                        choice = ask_user(question, ["Retry", "Stop"])
                        if self.cancel is not None and self.cancel.is_set():
                            raise Stopped() from e
                        if choice.strip().lower() == "retry":
                            continue
                        if choice.strip().lower() == "stop":
                            raise Stopped() from e
                    raise
            if llm is not self.llm:
                turn["model"] = llm.get_model()
            if response.thinking:
                self.last_thinking.append(response.thinking)
            self.last_stop_reason = response.stop_reason
            dollars = cost(getattr(llm, "price", None), response.input_tokens, response.output_tokens,
                           response.cached_input_tokens, response.cache_write_tokens)
            if dollars:
                self.budget.charge(dollars)
            turn.update(elapsed=round(time.monotonic() - started, 3), input_tokens=response.input_tokens,
                        output_tokens=response.output_tokens, cached_input_tokens=response.cached_input_tokens,
                        cost=dollars)
            # What the model wrote next to its tool calls ("the test fails because..."): its reasoning, for
            # models that don't think out loud. A final answer is the step's output instead.
            if response.tool_calls and response.text.strip():
                turn["text"] = response.text.strip()
            emit({"event": "turn_done", "turn": turn["turn"], "max": max_turns, "elapsed": turn["elapsed"],
                  "input_tokens": response.input_tokens, "output_tokens": response.output_tokens, "context": context,
                  "cached_input_tokens": response.cached_input_tokens, "cost": dollars,
                  "text": turn["text"] or None, "tools": [c.name for c in response.tool_calls]})
            full = not any("of the model's context" in w for w in self.last_warnings)
            if full and context and response.input_tokens and response.input_tokens >= CONTEXT_WARNING * context:
                warn(f"the conversation fills {response.input_tokens * 100 // context}% of the model's context "
                     f"({response.input_tokens} of num_ctx = {context} tokens): it may lose track of the start")
            return response

        def chat_raw(history: List[Message]):
            check()
            response = self.llm.chat(history, system=system, tools=tool_specs or None)
            dollars = cost(getattr(self.llm, "price", None), response.input_tokens, response.output_tokens,
                           response.cached_input_tokens, response.cache_write_tokens)
            if dollars:
                self.budget.charge(dollars)
            emit({"event": "turn_done", "turn": len(self.last_turns), "max": max_turns, "elapsed": 0,
                  "input_tokens": None, "output_tokens": response.output_tokens, "context": context,
                  "cost": dollars, "text": None, "tools": []})
            return response

        # Nothing left to spend before it starts (the flow, or the agent that handed it this task, used it up)
        spent = self.budget.exceeded()
        if spent is not None:
            return (f"[{self.name} didn't start: the budget of {money(spent.limit)} is used up "
                    f"({money(spent.spent)} spent)]"), False

        # Up to max_iter rounds of tool use, then one final turn without tools to force an answer
        stuck = None
        broke = None
        cleared = False
        for _ in range(self.max_iter):
            try:
                response = chat()
            except _SteerNow:
                if interject():
                    continue
                raise
            messages.append(response.to_message())

            if not response.tool_calls:
                if interject():
                    continue
                return response.text, bool(response.text)

            results = []
            # Several calls that only look (reading files, searching) or run in isolated worktrees run at the same time
            together = len(response.tool_calls) > 1 and all(
                getattr(self.tools.get(c.name), "read_only", False)
                or getattr(self.tools.get(c.name), "isolation", None) == "worktree"
                for c in response.tool_calls)
            if together:
                check()
                for call in response.tool_calls:
                    emit({"event": "tool", "name": call.name, "arguments": _event_arguments(call.arguments, json.dumps(call.arguments))})
                started = time.monotonic()
                with ThreadPoolExecutor(max_workers=min(8, len(response.tool_calls))) as pool:
                    # Copy context on the calling thread so worker threads inherit WORKSPACE_OVERRIDE,
                    # ORIGIN_WORKSPACE, ORIGIN_BRANCH, Budget, and asking() contextvars.
                    futures = [pool.submit(contextvars.copy_context().run, self._run_tool, c) for c in response.tool_calls]
                    ran = [f.result() for f in futures]
            for i, call in enumerate(response.tool_calls):
                check()
                arguments = json.dumps(call.arguments, ensure_ascii=False) if call.arguments is not None else call.raw_arguments
                if together:
                    result = ran[i]
                elif steer_requested():
                    result = ToolResult(tool_call_id=call.id, content="Skipped: user interjected with a new message.", is_error=True)
                else:
                    emit({"event": "tool", "name": call.name, "arguments": _event_arguments(call.arguments, arguments)})
                    started = time.monotonic()
                    result = self._run_tool(call)
                results.append(result)
                emit({"event": "tool_done", "name": call.name, "is_error": result.is_error,
                      "result": _clip(result.content, EVENT_CHARS), "elapsed": round(time.monotonic() - started, 3),
                      **({"diff": result.diff[:DIFF_CHARS]} if result.diff else {})})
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
            interject()
            if stuck:
                warn(f"stopped calling tools: it made the same {stuck} call {REPEAT_STOP} times with the same result")
                break
            broke = self.budget.exceeded()
            if broke is not None:
                warn(f"stopped calling tools: spent {money(broke.spent)} of its {money(broke.limit)} budget (max_cost)")
                break
            # Between rounds (never inside one: a tool call and its result stay together)
            if self.compact_at and (response.input_tokens or 0) >= self.compact_at:
                cleared = self._compact(messages, start, cleared, chat_raw, warn, response.input_tokens)

        # Out of tool budget (or going round in circles): tools stay defined (providers require it
        # when history contains tool calls), but we tell the model to stop calling them and ignore
        # any further calls.
        messages.append(Message(role="user", content=(
            f"You have made the same {stuck} call {REPEAT_STOP} times with the same result, so tools are "
            "switched off. Answer now with what you have, and say plainly what didn't work and why."
            if stuck else
            f"The budget for this request ({money(broke.limit)}) is used up, so tools are switched off. Answer "
            "now: say what you finished, what's left to do, and how to carry on."
            if broke is not None else
            "You have reached the tool call limit. Do not call any more tools; "
            "answer now using the information you have."
        )))
        while True:
            try:
                response = chat()
                break
            except _SteerNow:
                if not interject():
                    from modulus.core.resources.llm.messages import LLMResponse
                    response = LLMResponse(text="")
                    break
        text = response.text or (f"[{self.name} stopped: it kept making the same {stuck} call]" if stuck else
                                 f"[{self.name} stopped: its budget of {money(broke.limit)} is used up "
                                 f"({money(broke.spent)} spent)]" if broke is not None else
                                 f"[{self.name} stopped after {self.max_iter} rounds of tool calls without answering]")
        return text, bool(response.text)


class AgentTool(Tool):
    """
    Another agent as a tool (`[tool.x] type = "agent"`): the calling agent hands it a task, it works
    on it with its own model, prompt and tools, starting from nothing but the task, and its answer is
    the tool's result. A lead agent on a strong model can hand simple, well-described work to agents
    on cheaper ones, and keep its own context for the decisions.

    The agent is set by build_flows once every agent is built (`agent_name` names its file).
    """

    def __init__(self, name: str, agent_name: str, description: Optional[str] = None,
                 read_only: bool = False, isolation: Optional[str] = None):
        super().__init__(name)
        self.agent_name = agent_name
        self.description = description
        self.agent: Optional[Agent] = None
        # The agent only looks (searches, reads): several tasks for it asked for in one turn run at the same time
        self.read_only = read_only
        # "worktree": each call runs in its own temporary git worktree (in parallel) and appends its diff
        self.isolation = isolation

    def spec(self) -> ToolSpec:
        about = self.description or (
            f"Hand a task to the {self.agent_name} agent and get its answer back. It sees nothing of this "
            "conversation, only the task you write, so include what it needs: the goal, the files and facts "
            "involved, constraints, and what to report back.")
        return ToolSpec(name=self.name, description=about, parameters={
            "type": "object",
            "properties": {"task": {"type": "string", "description": (
                "The complete task: what to do, the context it needs (files, names, decisions made), "
                "and what its answer should contain")}},
            "required": ["task"],
            "additionalProperties": False,
        })

    def run(self, arguments: Dict[str, Any]) -> Any:
        raise RuntimeError(f"agent tool '{self.name}' runs through call(), from an agent")

    def call(self, arguments: Dict[str, Any], caller: Optional[Agent] = None) -> str:
        from modulus.core.resources.tool import validate_arguments

        task = validate_arguments(arguments, self.spec().parameters)["task"]
        agent = self.agent
        if agent is None:
            raise RuntimeError(f"agent tool '{self.name}': agent '{self.agent_name}' wasn't built")
        depth = (caller.depth if caller is not None else 0) + 1
        if depth > MAX_AGENT_DEPTH:
            raise ValueError(f"agents can hand tasks on at most {MAX_AGENT_DEPTH} levels deep: do this one yourself")
        if caller is not None and agent.name in (*caller.chain, caller.name):
            raise ValueError(f"{agent.name} is already working on a task higher up the chain: do this one yourself")
        # A copy of its own: the same agent can take several tasks at once (several searches in one turn)
        agent = agent.fork()

        emit = caller.on_event if caller is not None else None
        where = {"step": self.name, "agent": agent.name, "type": "agent", "round": 1}
        if emit:
            emit({"event": "step", **where, "depth": 1, "from": [caller.name]})
        # Its events show nested under the caller; ones from agents it hands work to keep their own names
        agent.on_event = (lambda event: emit({**where, **event, "depth": event.get("depth", 0) + 1})) if emit else None
        agent.cancel = caller.cancel if caller is not None else None
        agent.depth = depth
        agent.chain = (*caller.chain, caller.name) if caller is not None else ()
        # It spends from the caller's budget, and the caller's sees what it spent
        agent.parent_budget = caller.budget if caller is not None else None
        deadline = getattr(caller, "_deadline", None)
        remaining = None if deadline is None else max(0.001, deadline - time.monotonic())
        started = time.monotonic()
        error = None
        try:
            with steering(None):
                if self.isolation == "worktree":
                    return self._run_in_worktree(agent, task, remaining)
                return agent.message(task, save=False, timeout=remaining)
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            raise
        finally:
            if emit:
                emit({"event": "step_done", **where, "depth": 1, "elapsed": round(time.monotonic() - started, 3),
                      "route": None, "next": [], "cost": agent.last_cost or None, **({"error": error} if error else {})})

    def _run_in_worktree(self, agent: "Agent", task: str, remaining: Optional[float]) -> str:
        """
        Run the sub-agent in a detached temporary git worktree snapshotted from the current working
        tree (including uncommitted edits and untracked files), then apply its diff back automatically.
        """
        base = WORKSPACE_OVERRIDE.get() or os.environ.get("MODULUS_CWD") or os.getcwd()
        top = subprocess.run(["git", "-C", base, "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True)
        if top.returncode != 0 or not top.stdout.strip():
            return agent.message(task, save=False, timeout=remaining)
        repo_root = top.stdout.strip()
        with _WORKTREE_APPLY_LOCK:
            snap_oid = _snapshot_working_tree(repo_root)
        wt_dir = tempfile.mkdtemp(prefix="modulus-worktree-")
        added = subprocess.run(["git", "-C", repo_root, "worktree", "add", "--detach", wt_dir, snap_oid],
                               capture_output=True, text=True)
        if added.returncode != 0:
            shutil.rmtree(wt_dir, ignore_errors=True)
            raise RuntimeError(f"couldn't create git worktree: {added.stderr.strip() or added.stdout.strip()}")
        token = WORKSPACE_OVERRIDE.set(wt_dir)
        diff_bytes = b""
        changed_files: List[str] = []
        try:
            reply = agent.message(task, save=False, timeout=remaining)
            subprocess.run(["git", "-C", wt_dir, "add", "-N", "."], capture_output=True, text=True)
            diff_bytes = subprocess.run(["git", "-C", wt_dir, "diff", "--binary", snap_oid],
                                        capture_output=True).stdout
            names = subprocess.run(["git", "-C", wt_dir, "diff", "--name-only", snap_oid],
                                   capture_output=True, text=True).stdout.strip()
            if names:
                changed_files = [line for line in names.splitlines() if line.strip()]
        finally:
            WORKSPACE_OVERRIDE.reset(token)
            subprocess.run(["git", "-C", repo_root, "worktree", "remove", "--force", wt_dir],
                           capture_output=True, text=True)
            shutil.rmtree(wt_dir, ignore_errors=True)
        if not diff_bytes.strip():
            return reply
        with _WORKTREE_APPLY_LOCK:
            applied = subprocess.run(["git", "-C", repo_root, "apply", "--binary"],
                                     input=diff_bytes, capture_output=True)
        if applied.returncode == 0:
            files_note = ", ".join(changed_files) if changed_files else "workspace"
            return f"{reply}\n\n[worktree changes applied: {files_note}]"
        err = (applied.stderr or applied.stdout).decode("utf-8", errors="replace").strip()
        diff_text = diff_bytes.decode("utf-8", errors="replace").strip()
        return f"{reply}\n\n[worktree patch failed to apply: {err}]\n```diff\n{diff_text}\n```"


_WORKTREE_APPLY_LOCK = threading.Lock()


def _snapshot_working_tree(repo_root: str) -> str:
    """Create a temporary commit of the working tree (tracked + untracked) without touching the real index."""
    fd, tmp_idx = tempfile.mkstemp(prefix="modulus-idx-")
    os.close(fd)
    os.unlink(tmp_idx)
    env = {
        **os.environ,
        "GIT_INDEX_FILE": tmp_idx,
        "GIT_AUTHOR_NAME": os.environ.get("GIT_AUTHOR_NAME", "Modulus"),
        "GIT_AUTHOR_EMAIL": os.environ.get("GIT_AUTHOR_EMAIL", "modulus@local"),
        "GIT_COMMITTER_NAME": os.environ.get("GIT_COMMITTER_NAME", "Modulus"),
        "GIT_COMMITTER_EMAIL": os.environ.get("GIT_COMMITTER_EMAIL", "modulus@local"),
    }
    try:
        add = subprocess.run(["git", "-C", repo_root, "add", "-A"], capture_output=True, text=True, env=env)
        if add.returncode != 0:
            raise RuntimeError(f"couldn't snapshot working tree: {add.stderr.strip() or add.stdout.strip()}")
        tree = subprocess.run(["git", "-C", repo_root, "write-tree"], capture_output=True, text=True, env=env)
        if tree.returncode != 0:
            raise RuntimeError(f"couldn't write snapshot tree: {tree.stderr.strip() or tree.stdout.strip()}")
        tree_oid = tree.stdout.strip()
        has_head = subprocess.run(["git", "-C", repo_root, "rev-parse", "--verify", "HEAD"],
                                  capture_output=True, text=True).returncode == 0
        cmd = ["git", "-C", repo_root, "commit-tree", tree_oid, "-m", "modulus worktree snapshot"]
        if has_head:
            cmd[4:4] = ["-p", "HEAD"]
        commit = subprocess.run(cmd, capture_output=True, text=True, env=env)
        if commit.returncode != 0:
            raise RuntimeError(f"couldn't create snapshot commit: {commit.stderr.strip() or commit.stdout.strip()}")
        return commit.stdout.strip()
    finally:
        if os.path.exists(tmp_idx):
            os.unlink(tmp_idx)


def _rebuild(messages: List[Message]) -> None:
    """
    After earlier messages were edited: send every turn rebuilt from its text and tool calls, not as the
    provider returned it. Claude's thinking blocks are only valid after the exact conversation that
    produced them, so turns that keep them after an edit would be refused.
    """
    for message in messages:
        message.raw = None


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
