# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import contextvars
import copy
import dataclasses
import datetime
import hashlib
import inspect
import json
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Optional

from modulus.core.approvals.scope import persons_words
from modulus.core.budget import has_active_budget
from modulus.core.hooks import MAX_STOP_CONTINUES
from modulus.core.invariants import invariant
from modulus.core.resources.agent import structured
from modulus.core.resources.agent.budget import Budget
from modulus.core.resources.agent.deferred import CALL_SPEC, unwrapped
from modulus.core.resources.agent.watchdog import StallError, StallWatchdog
from modulus.core.resources.agent.with_results import Questions, give_again
from modulus.core.resources.attachments import take_images
from modulus.core.resources.human import (
    NoOneToAsk,
    PausableClock,
    QuestionWithdrawn,
    Waiting,
    ask_user,
    asking_together,
    can_ask,
    can_ask_now,
    drain_interjections,
    is_unattended,
    pause_on_ask,
    steer_requested,
)
from modulus.core.resources.llm.llm import CALLER_THREAD, LLM
from modulus.core.resources.llm.messages import (
    SYSTEM_BOUNDARY,
    Image,
    LLMResponse,
    Message,
    ToolCall,
    ToolResult,
    join_system,
    message_from_dict,
    message_to_dict,
)
from modulus.core.resources.llm.prices import cost, warn_unpriced
from modulus.core.resources.memory import ConversationMemory, Memory, NotesMemory, Turn, VectorMemory
from modulus.core.resources.tool import (
    PURPOSE,
    Tool,
    ToolArgumentError,
    ToolSpec,
    calling_for,
    split_purpose,
    with_purpose,
)
from modulus.core.text import clip

# Per-call workspace override (used by AgentTool/Flow isolation = "worktree") so concurrent workers don't share os.environ
WORKSPACE_OVERRIDE: contextvars.ContextVar[str | None] = contextvars.ContextVar("modulus_workspace", default=None)
ORIGIN_WORKSPACE: contextvars.ContextVar[str | None] = contextvars.ContextVar("modulus_origin_workspace", default=None)
ORIGIN_BRANCH: contextvars.ContextVar[str | None] = contextvars.ContextVar("modulus_origin_branch", default=None)
# The commit a flow's worktree started from when the person's checkout had uncommitted files: a snapshot of their
# working tree on top of the origin branch, so the work since it is the change (None: it started from the branch)
ORIGIN_BASE: contextvars.ContextVar[str | None] = contextvars.ContextVar("modulus_origin_base", default=None)

DEFAULT_MAX_ITER = 5
REMEMBER_MODES = ("exchanges", "none")
# With tools attached, some models (qwen3:8b) answer "I don't have access to previous messages"
# even when the earlier turns are right there in the conversation; saying so fixes it
HISTORY_NOTE = ("## Conversation\n\nThis is an ongoing conversation. The messages before the latest one are "
                "earlier turns with this same user, and you can see them: use them to answer follow-ups "
                "and questions about what was said or done earlier. Where something was left out of them or cut, "
                "it says so.")
# Keep recalled text and tool results short so memory doesn't crowd out the actual request
NOTE_CHARS = 600
TOOL_RESULT_CHARS = 300
# How much a saved turn keeps of what the agent wrote before its tool calls
SAID_CHARS = 3000
# Progress events show this much of a tool call's arguments and result, and of a change's diff
EVENT_CHARS = 240
DIFF_CHARS = 20000
# The same tool call, with the same result, this many times in one step: probably going round in circles.
# The model is told so (not just the person watching), and after REPEAT_STOP times it has to answer.
REPEAT_WARNING = 3
REPEAT_STOP = 5
# Tool calls failing one after another, each a little different (an edit whose old text never matches, a command
# retried with new flags): no repeat above catches it, so after this many the model is told to step back
FAILURE_STREAK = 6
FAILURE_NOTE = ("\n\n[modulus: your last {n} tool calls all failed. Stop and rethink rather than trying another "
                "variation: read the file or the error again, check your assumptions, or ask the person.]")
_STREAK = "\0failed in a row"
REPEAT_NOTE = ("\n\n[modulus: this is the {n}th time you've made exactly this call and got exactly this result. "
               "Doing it again won't change anything: read the result above, and fix what it says needs fixing "
               "somewhere else, or try another approach.]")
# How many rounds of tool calls before its limit an agent is told of it (fewer when the limit is under
# LONG_ITER), and again at the last one
ROUNDS_AHEAD = 5
ROUNDS_AHEAD_SHORT = 2
LONG_ITER = 25
ROUNDS_NOTE = ("\n\n[modulus: {left} left for this request, then your tools are switched off and you have to answer. Finish "
               "what matters most, and say in your answer what is still open or wasn't checked.]")
# The most rounds an agent gets each time it goes on at its limit (`continue_at_limit`): with a high limit of its own,
# nothing else might stop it, because a subscription's calls cost nothing
CONTINUE_ROUNDS = 80
CONTINUE_NOTE = ("\n\n[modulus: you reached your limit of {used} rounds of tool calls, and go on with {more} more ({which}). "
                 "If the work is done, answer now; otherwise carry on with what's left.]")
LIMIT_NOTE = ("\n\n[modulus: {spent} of the {limit} ({what}) of {owner} is used. At the limit it's asked whether you may go on, "
              "and your tools can be switched off. Finish what matters most, and say in your answer what is still open.]")
# Why an agent had to answer before it was finished with its tools (Agent.last_cut_short), in words
CUT_SHORT = {"rounds": "it reached its limit of rounds of tool calls", "budget": "its budget was used up",
             "repeats": "it kept making the same tool call with the same result"}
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


# A refused or expired sign-in, by the error's class name or its words (401 counts by status; 403 only by words,
# since it also means a project without access, which signing in again doesn't fix)
SIGN_IN_NAMES = ("Authentication", "Unauthenticated", "RefreshError", "DefaultCredentialsError", "ReauthFailError")
SIGN_IN_WORDS = re.compile(r"invalid_grant|reauthenticat|token (?:has )?(?:been )?expired|expired or (?:been )?revoked|"
                           r"invalid authentication credentials|unauthenticated|credentials (?:have )?expired|"
                           r"oauth token|invalid x-api-key|invalid api.?key", re.IGNORECASE)
# How often an unattended helper tries again while waiting for someone to sign in, and for how long at most
SIGN_IN_POLL = 30.0
SIGN_IN_WAIT = 900.0


class SignInExpired(RuntimeError):
    """A model call refused for its sign-in, with no one to ask: says how to sign in again."""


def sign_in_refused(error: BaseException) -> bool:
    """Whether a model call failed because its credentials expired or were refused (sign in again to fix it)."""
    for e in (error, error.__cause__):
        if e is None:
            continue
        status = getattr(e, "status_code", None) or getattr(e, "code", None) or getattr(getattr(e, "response", None), "status_code", None)
        if status == 401 or any(n in type(e).__name__ for n in SIGN_IN_NAMES):
            return True
        if (status in (None, 403) or not isinstance(status, int)) and SIGN_IN_WORDS.search(str(e)):
            return True
    return False


def _sign_in_hint(llm: Any) -> str:
    provider = getattr(llm, "provider", None)
    hint = getattr(provider, "sign_in_hint", None)
    # str(): a provider's hint is untyped here, and it ends up in a message either way
    return str(hint()) if callable(hint) else "check the provider's credentials"


def _reset_client(llm: Any) -> None:
    reset = getattr(getattr(llm, "provider", None), "reset", None)
    if callable(reset):
        reset()


# Waits before calling a model again after an error that's the provider's trouble (overloaded, rate limited, a
# dropped connection), when it has no fallback: a moment's outage shouldn't end a request, and with no one to
# ask (-p, evals, unattended sessions) it would lose the work done so far
MODEL_RETRY_DELAYS = (2.0, 5.0, 15.0, 30.0)
# The most a provider's retry-after may make it wait
MAX_RETRY_AFTER = 120.0


def _retry_delay(error: BaseException, attempt: int) -> float:
    """Seconds to wait before retry number `attempt` (0 first): the provider's retry-after, else the next delay."""
    for e in (error, error.__cause__):
        headers = getattr(getattr(e, "response", None), "headers", None)
        if headers is None:
            continue
        try:
            value = headers.get("retry-after")
            if value is not None:
                return min(MAX_RETRY_AFTER, max(0.0, float(value)))
        except (TypeError, ValueError, AttributeError):
            pass
    return MODEL_RETRY_DELAYS[min(attempt, len(MODEL_RETRY_DELAYS) - 1)]


def _wait_to_retry(seconds: float, cancel: "threading.Event | None") -> bool:
    """Wait before a retry; True when the request was stopped meanwhile."""
    if cancel is None:
        time.sleep(seconds)
        return False
    return cancel.wait(seconds)


# How deep agents may hand tasks to agents (lead -> worker -> helper ...)
MAX_AGENT_DEPTH = 4
# Compacting a long request (compact_at): tool results older than the last few rounds are cleared first,
# and if that isn't enough, the work so far is summarized, keeping the last few rounds as they were
KEEP_ROUNDS = 3
# For estimating a message's tokens without a tokenizer
CHARS_PER_TOKEN = 4


def _message_chars(message: Message) -> int:
    """About how much of the prompt a message takes, in characters."""
    size = len(message.content or "")
    size += sum(len(call.raw_arguments or "") or len(str(call.arguments or "")) for call in message.tool_calls)
    size += sum(len(result.content or "") for result in message.tool_results)
    return size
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
_running: "contextvars.ContextVar[Agent | None]" = contextvars.ContextVar("modulus_running_agent", default=None)


def running_agent() -> Optional["Agent"]:
    """The agent whose tool call is running now, if any."""
    return _running.get()


@dataclass(frozen=True)
class Request:
    """
    What the person asked, for a tool that judges an action by it (a permission check): their latest message, and
    the (role, text) messages before it. In a sub-agent it's still the person's request, not the task an agent
    wrote for it, so a model can't grant itself permission by how it words a task.

    `session_id` is the conversation it belongs to, for a tool or context function that keeps something per
    conversation (a chat has one for each of its tasks, so the chat's own id doesn't say which).
    """
    text: str
    earlier: tuple[tuple[str, str], ...] = ()
    session_id: str | None = None


_request: "contextvars.ContextVar[Request | None]" = contextvars.ContextVar("modulus_request", default=None)


def current_request() -> Request | None:
    """The person's request that the running tool call works on, if an agent is running."""
    return _request.get()


@contextmanager
def answering(request: Request, agent: "Agent") -> Iterator[None]:
    """
    Run code as a tool call of `agent` would while it works on `request`, without running the agent: an eval of a
    permission check, say. Model calls the code makes are charged to the agent's budget.
    """
    asked, running = _request.set(request), _running.set(agent)
    try:
        yield
    finally:
        _running.reset(running)
        _request.reset(asked)


def _said(messages: list[Message]) -> tuple[tuple[str, str], ...]:
    return tuple((m.role, persons_words(m.content) if m.role == "user" else m.content)
                 for m in messages if m.role in ("user", "assistant") and m.content)


def report_progress(text: str = "", *, agent: Optional["Agent"] = None) -> None:
    """Record forward progress from a running tool: touches the agent's watchdog and emits a log event."""
    target = agent if agent is not None else _running.get()
    if target is None:
        return
    # The agents waiting on this one are making progress too
    agent = target
    while agent is not None:
        if (watchdog := agent._watchdog) is not None:
            watchdog.touch()
        agent = agent.caller
    if text and target.on_event is not None:
        target.on_event({"event": "log", "text": text})


def report_current_step(text: str | None) -> None:
    """
    Say which step of its own plan the agent is on, from a running tool that keeps one (a todo list): the status
    line shows it until the next report. None or empty: no step is in progress.
    """
    agent = _running.get()
    if agent is not None and agent.on_event is not None:
        agent.on_event({"event": "current_step", "text": " ".join((text or "").split())})


@dataclass
class Conversation:
    """
    An agent's request as it stood when it answered: every message (the request at `start`, earlier
    turns before it), and the system prompt it was sent with. A flow step that goes round a loop with
    keep_context = true carries on from it, rather than starting over from a summary of its last answer.
    """
    messages: list[Message]
    start: int
    system: str | None
    request: Request | None = None    # with what the person added while it worked


class Stopped(Exception):
    """Someone stopped the request (the Stop button, or the page that asked went away)."""

    def __init__(self, message: str = "Stopped"):
        super().__init__(message)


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
        return f"{self.name}({args}) -> {'ERROR ' if self.is_error else ''}{_clip(self.result, TOOL_RESULT_CHARS)}"

    def to_dict(self, result_chars: int = TOOL_RESULT_CHARS) -> dict[str, Any]:
        """For conversation memory: enough to replay the call later, with the result shortened."""
        return {"name": self.name, "arguments": self.arguments or {},
                "result": _clip(self.result, result_chars), "is_error": self.is_error,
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


class _CombinedEvent:
    """Read-only Event-like view that is set when any constituent event is set."""

    def __init__(self, *events: threading.Event | None):
        self._events = [e for e in events if e is not None]

    def is_set(self) -> bool:
        return any(e.is_set() for e in self._events)

    def wait(self, timeout: float | None = None) -> bool:
        """Like Event.wait: True once any constituent is set, else False after `timeout` (a retry's pause uses it)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                return False
            time.sleep(0.05 if left is None else min(0.05, left))
        return True


class _TimerPause:
    """Tracks whether a tool is waiting on human input so tool_timeout pauses too."""

    def __init__(self):
        self._lock = threading.Lock()
        self._count = 0

    def pause(self) -> None:
        with self._lock:
            self._count += 1

    def resume(self) -> None:
        with self._lock:
            if self._count > 0:
                self._count -= 1

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._count > 0


class _DeadlineShift:
    """Moves the agent's request deadline later by the time `ask_user` waited, so answering slowly isn't a timeout."""

    def __init__(self, agent: Any):
        self._agent = agent
        self._clock = PausableClock()
        self._shifted = 0.0

    def pause(self) -> None:
        self._clock.pause()

    def resume(self) -> None:
        self._clock.resume()
        waited = self._clock.waited
        if getattr(self._agent, "_deadline", None) is not None and waited > self._shifted:
            self._agent._deadline += waited - self._shifted
        self._shifted = waited


def _prompt_key(system: str | None, tool_specs: list[Any]) -> str:
    """A short key of what comes before the conversation in a model call: the system prompt and the tools."""
    tools = sorted(json.dumps({"name": t.name, "description": t.description, "parameters": t.parameters},
                              sort_keys=True, default=str) for t in tool_specs or [])
    return hashlib.sha256(json.dumps([system or "", tools]).encode()).hexdigest()[:12]


def _check_tool_call_results(messages: list[Message]) -> None:
    """Verify every assistant tool call has exactly one matching tool result before the next model call."""
    for idx, msg in enumerate(messages):
        if msg.role != "assistant" or not msg.tool_calls:
            continue
        next_msg = messages[idx + 1] if idx + 1 < len(messages) else None
        has_tool_msg = next_msg is not None and next_msg.role == "tool"
        results = (next_msg.tool_results or []) if has_tool_msg and next_msg is not None else []
        ok = (
            has_tool_msg
            and len(results) == len(msg.tool_calls)
            and {r.tool_call_id for r in results} == {c.id for c in msg.tool_calls}
        )
        invariant(
            ok,
            "assistant tool calls do not have exactly one result each before next model call",
            lambda msg=msg, results=results: f"expected={[c.id for c in msg.tool_calls]}, got={[r.tool_call_id for r in results]}",
        )


# Tells a retry in this process (the flow budget already holds the spending) from a resume in a new one
_PROCESS = uuid.uuid4().hex


class Agent:
    def __init__(self, name: str, llm: LLM, prompt: str | None = None, tools: dict[str, Tool] | None = None,
                 max_iter: int = DEFAULT_MAX_ITER, memories: list[Memory] | None = None, remember: str = "exchanges",
                 today: bool = True, max_cost: float | None = None,
                 context: Callable[[], str] | None = None, compact_at: int | None = None,
                 compact_llm: LLM | None = None, turn_context: Callable[[], str] | None = None,
                 escalate_llm: LLM | None = None,
                 skills=None, stall_timeout: float | None = None,
                 tool_timeout: float | None = None, hooks=None, deferred_tools: list[str] | None = None,
                 output_schema: dict[str, Any] | None = None, continue_at_limit: int = 0,
                 rounds_function: Callable[[], int] | None = None, title: str | None = None):
        self.name = name
        # The name people see, when it isn't `name`
        self.title = title or None
        # A JSON Schema its final answer must match (see structured.py); a flow node can set its own
        self.output_schema = output_schema
        # Lifecycle hooks (modulus.core.hooks.HookSet): shell commands run around tool calls and replies
        self.hooks = hooks
        self.llm = llm
        self.prompt = prompt
        self.tools = tools or {}
        # Max number of model turns that may request tools before the agent must answer
        self.max_iter = max_iter
        # A function that says it for each request instead (`max_tool_iterations_function`), by the size of the work
        self.rounds_function = rounds_function
        # How many times it goes on at that limit, with as many rounds again (CONTINUE_ROUNDS at most)
        self.continue_at_limit = continue_at_limit
        # Why the last request had to answer before it was finished with its tools: a key of CUT_SHORT. None: it
        # ended by itself
        self.last_cut_short: str | None = None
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
        # Tool call id -> (seconds, seconds waiting for the person), until the call's record takes them
        self._timings: dict[str, tuple[float, float]] = {}
        # The skills it may load (modulus.core.skills.SkillSet): their names and descriptions join the system
        # prompt, and its load_skill tool returns one's instructions
        self.skills = skills
        if skills is not None:
            from modulus.core.skills import TOOL_NAME, load_skill_tool
            self.tools = {**self.tools, TOOL_NAME: load_skill_tool(skills)}
        # Tools not sent with every call: the model loads the ones it needs with load_tools (see deferred.py)
        self.deferred = [name for name in (deferred_tools or []) if name in self.tools and name != "load_tools"]
        self._loaded: list[str] = []
        self._tool_specs: list[ToolSpec] = []
        if self.deferred:
            from modulus.core.resources.agent.deferred import LoadTools
            self.tools = {**self.tools, "load_tools": LoadTools({n: self.tools[n] for n in self.deferred})}
        # Once a model call's prompt has this many tokens, older work in the request is shortened (see _compact),
        # summarized by compact_llm when it has one (a cheaper model), else by its own
        self.compact_at = compact_at
        self.compact_llm = compact_llm
        # A stronger model for a round its flow step marks as stuck (escalate_after on the node), with the same
        # conversation: a cheaper lead does most of the work, and a hard round still gets the strong model
        self.escalate_llm = escalate_llm
        # Watchdog: warn after stall_timeout seconds with no progress, abort after 2 * stall_timeout
        self.stall_timeout = stall_timeout
        # Optional per-tool execution limit in seconds; None relies on the tool's own timeout / watchdog
        self.tool_timeout = tool_timeout
        self._watchdog: StallWatchdog | None = None
        self._effective_cancel: Any = None
        self.last_tool_calls: list[ToolCallRecord] = []
        self.last_memory_events: list[MemoryEvent] = []
        self.last_answered = False
        self.last_thinking: list[str] = []       # a reasoning model's thinking, one entry per model turn
        self.last_stop_reason: str | None = None
        # Each model call of the last request: {turn, text, calls (indexes into last_tool_calls), tokens, elapsed}
        self.last_turns: list[dict[str, Any]] = []
        # Scrubbed traces of sub-agents invoked via AgentTool during the last request
        self.last_subagents: list[dict[str, Any]] = []
        self._subagents_lock = threading.Lock()
        # Signs the last request was stuck: the same tool call over and over, a context that's nearly full
        self.last_warnings: list[str] = []
        # Called with {"event": "tool", ...} as tools run, so a chat can show what's happening
        self.on_event: Callable[[dict[str, Any]], None] | None = None
        # Set while a request runs; once it's set, the agent stops at the next model call, tool or token
        self.cancel: threading.Event | None = None
        # How many agents up the chain handed this one its task (0: a flow step runs it), and their names,
        # so an agent tool can't hand a task to an agent that's waiting on it (a loop)
        self.depth = 0
        self.chain: tuple[str, ...] = ()
        # The agent waiting for this one's answer, when it's working on a task from it
        self.caller: Agent | None = None
        # True while a request runs
        self.busy = False
        # Dollars one request may spend, including what agents it hands tasks to spend; None: no limit
        self.max_cost = max_cost
        # The budget of whatever runs this agent (its flow, or the agent that handed it the task)
        self.parent_budget: Budget | None = None
        # The last request's whole conversation, to carry on from (see Conversation)
        self.last_conversation: Conversation | None = None
        # When the last request was answered (or stopped): its turn can be saved later, with others in between
        self.answered_at: float | None = None
        self.last_images: list[Image] = []
        self.budget = Budget()
        # Where a flow step saves this agent's progress after each round of tool calls (runs.Checkpoint)
        self._checkpoint: Any = None
        self._original_input = ""
        # After the provider shortened its conversation: "due" until the request is given to the model again, "told" until
        # a reply shows that it arrived
        self._restate = ""

    def fork(self) -> "Agent":
        """
        A copy for one request: the same model, prompt, tools, memories and settings, with its own
        per-request state (what it last did, its budget, events, stop flag). Flow steps and agent tools
        run a fork, so one agent can work on several requests, or several parts of one, at the same time.
        """
        twin = copy.copy(self)
        twin.last_tool_calls, twin.last_memory_events, twin.last_thinking = [], [], []
        twin.last_turns, twin.last_warnings, twin.last_cut_short = [], [], None
        twin.last_subagents = []
        twin._subagents_lock = threading.Lock()
        twin.last_answered, twin.last_stop_reason, twin.last_conversation = False, None, None
        twin.answered_at = None
        twin.on_event, twin.cancel, twin.parent_budget = None, None, None
        twin._watchdog, twin._effective_cancel = None, None
        twin.depth, twin.chain, twin.caller, twin.busy = 0, (), None, False
        twin._loaded, twin._tool_specs = [], []
        twin._timings = {}
        twin._restate = ""
        twin.budget = Budget()
        return twin

    def adopt(self, fork: "Agent") -> None:
        """Take on what a fork of this agent last did, so `last_*` here describe its latest request."""
        for key in ("last_tool_calls", "last_memory_events", "last_thinking", "last_turns", "last_subagents",
                    "last_warnings", "last_answered", "last_stop_reason", "last_cut_short", "last_conversation",
                    "budget"):
            setattr(self, key, getattr(fork, key))

    def _context(self, function: Callable[[], str] | None, key: str) -> str | None:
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

    def _round_limit(self) -> int:
        """How many rounds of tool calls this request may take."""
        if self.rounds_function is None:
            return self.max_iter
        try:
            return max(1, int(self.rounds_function()))
        except Exception as e:
            self.last_warnings.append(f"its max_tool_iterations_function failed, so its limit is {self.max_iter} rounds: "
                                      f"{type(e).__name__}: {e}")
            if self.on_event:
                self.on_event({"event": "warning", "text": self.last_warnings[-1]})
            return self.max_iter

    def context_report(self, session_id: str | None = None) -> dict[str, Any]:
        """
        Roughly what fills this agent's context before a request's own work: its system prompt, its tools'
        definitions (deferred ones are sent only once loaded), and the conversation it carries for `session_id`,
        in tokens estimated at four characters each. For /context: the place to look when requests grow large.
        """
        import json as _json

        def tokens(chars: int) -> int:
            return chars // 4

        try:
            system = self._system_prompt(None) or ""
        except Exception:
            system = self.prompt or ""
        sent = [t for name, t in self.tools.items() if name not in self.deferred]
        tool_chars = sum(len(_json.dumps(with_purpose(t.spec()).__dict__, default=str)) for t in sent)
        history = 0
        if session_id:
            for memory in self.memories:
                if isinstance(memory, ConversationMemory):
                    try:
                        turns = memory.replayed(session_id, self.name)
                    except Exception:
                        continue
                    history += sum(len(t.user) + len(t.reply) + len(_json.dumps(t.tools, default=str))
                                   for t in turns)
        return {"system": tokens(len(system)), "tools": tokens(tool_chars), "tool_count": len(sent),
                "deferred": len(self.deferred), "history": tokens(history),
                "compact_at": self.compact_limit()}

    def compact_limit(self) -> int | None:
        """The tokens at which its requests are really shortened: a model that does that itself has limits of its own."""
        if not getattr(self.llm, "manages_context", False):
            return self.compact_at
        limit = getattr(self.llm, "compact_limit", None)
        return None if limit is None else limit(self.compact_at)

    def _system_prompt(self, injected_prompt: str | None, memory_context: str | None = None) -> str | None:
        # The date only, not the time, so the prompt (and a provider's prompt cache) changes once a day
        date = f"Today is {datetime.date.today():%A, %-d %B %Y (%Y-%m-%d)}." if self.today else None
        context = self._context(self.context, "context")
        skills = self._context(self.skills.prompt, "skills") if self.skills is not None else None
        # What never changes first, then what can change per request, with a boundary between them so a
        # provider with prompt caching can cache the first part across requests (see SYSTEM_BOUNDARY)
        shape = structured.instructions(self.output_schema) if self.output_schema else None
        static = "\n\n".join(p for p in (self.prompt, skills, shape) if p)
        dynamic = "\n\n".join(p for p in (injected_prompt, context, memory_context, date) if p)
        if static and dynamic:
            return static + SYSTEM_BOUNDARY + dynamic
        return static or dynamic or None

    @staticmethod
    def _system_for(llm, system: str | None) -> str | None:
        """The system prompt as this model takes it: with the boundary where it caches, else joined."""
        return system if getattr(llm, "caches_system_prefix", False) else join_system(system)

    def _with_turn_context(self, text: str) -> str:
        """The new message, with what the turn_context function says about right now after it."""
        now = self._context(self.turn_context, "turn_context")
        return f"{text}\n\n{now}" if now else text

    # ----------------------------
    # Memory
    # ----------------------------

    def _recall(self, query: str, session_id: str | None) -> tuple[str | None, list[Message]]:
        """
        Returns notes for the system prompt (from vector memories) and this session's earlier
        turns as chat messages (from conversation memory). The turns are replayed as real
        messages, tool calls included: models treat a transcript pasted into the system prompt
        as background, and answer "I don't have access to previous messages".
        """
        sections = []
        history: list[Message] = []
        for memory in self.memories:
            try:
                if isinstance(memory, ConversationMemory):
                    if not session_id:
                        continue
                    turns = memory.replayed(session_id, self.name)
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
                elif isinstance(memory, NotesMemory):
                    index_text, total, truncated = memory.render_index()
                    self.last_memory_events.append(MemoryEvent(
                        memory.name, "recall", f"{total} notes" + (" (truncated)" if truncated else "")))
                    if index_text:
                        sections.append(
                            f"Persistent notes index (`{memory.name}`, read full notes on demand with `read_note`):\n"
                            f"{index_text}"
                        )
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

    def _save(self, query: str, reply: str, session_id: str | None, answered: bool, run: str = "",
              stopped: bool = False) -> None:
        failed = any(record.is_error for record in self.last_tool_calls)
        for memory in self.memories:
            try:
                if isinstance(memory, ConversationMemory):
                    if session_id:
                        chars = getattr(memory, "tool_result_chars", TOOL_RESULT_CHARS)
                        tools = [record.to_dict(chars) for record in self.last_tool_calls]
                        helpers = [{"agent": sub.get("agent"), "tool": sub.get("tool"),
                                    "calls": [{**call, "result": str(call.get("result") or "")[:chars]}
                                              for call in sub.get("tool_calls") or []]}
                                   for sub in self.last_subagents]
                        memory.append(session_id, self.name,
                                      Turn(query, reply, tools, self.answered_at or time.time(),
                                           getattr(self, "last_images", []), helpers, self._provider_session(),
                                           agent=self.name, said=self._said_before(), run=run, stopped=stopped))
                        self.last_memory_events.append(MemoryEvent(memory.name, "save", "saved turn"))
                elif isinstance(memory, VectorMemory) and self.remember == "exchanges" and not memory.read_only:
                    # Failed exchanges ("the gimbal didn't respond") would be recalled later as if
                    # they were facts, so only successful ones are kept. A stopped one is saved when it's carried on
                    if stopped:
                        continue
                    if failed or not answered:
                        self.last_memory_events.append(MemoryEvent(
                            memory.name, "save", "skipped (a tool failed)" if failed else "skipped (no answer)"))
                        continue
                    tools = "".join(f"Tool: {record.summary()}\n" for record in self.last_tool_calls)
                    text = f"User: {persons_words(query)}\n{tools}{self.name}: {reply}"
                    memory.add(text, {"kind": "exchange", "agent": self.name, "session_id": session_id})
                    self.last_memory_events.append(MemoryEvent(memory.name, "save", "saved exchange"))
            except Exception as e:
                self.last_memory_events.append(MemoryEvent(memory.name, "save", f"{type(e).__name__}: {e}", True))

    def _said_before(self) -> str:
        """What the last request wrote before its tool calls, or before it was stopped: the end of it when it's long."""
        said = "\n\n".join(turn["text"] for turn in self.last_turns if turn.get("text"))
        return said if len(said) <= SAID_CHARS else f"[cut: {len(said)} characters in all] {said[-SAID_CHARS:]}"

    def _provider_session(self) -> dict[str, Any] | None:
        """The last request's final reply as its provider returned it, when it names a session the provider keeps."""
        messages = self.last_conversation.messages if self.last_conversation is not None else []
        # One that was stopped with calls still open can't be carried on
        raw = messages[-1].raw if messages and messages[-1].role == "assistant" and not messages[-1].tool_calls else None
        return raw if raw and raw.get("session") else None

    def _run_hooks(self, event: str, payload: dict[str, Any], tool_name: str | None = None):
        """Run the hooks for `event`, show each run as an event, and return them (None without hooks)."""
        if self.hooks is None:
            return None
        from modulus.core.hooks import HookStopped
        from modulus.core.sessions.bus import current_conversation, current_session_context
        context = current_session_context() or {}
        full = {"session_id": current_conversation() or None, "task_id": context.get("task_id"), **payload}
        if tool_name is not None:
            full["tool_name"] = tool_name
        try:
            run = self.hooks.run(event, full, tool_name, self._effective_cancel or self.cancel)
        except HookStopped:
            raise Stopped()
        emit = self.on_event
        if emit is not None:
            for outcome in run.outcomes:
                status = outcome.warning or (outcome.decision or "ok")
                emit({"event": "hook", "hook": event, "command": outcome.hook.command, "text": status,
                      "warning": outcome.warning is not None})
            for note in run.notes:
                emit({"event": "warning", "text": note})
        return run

    def _run_tool(self, call: ToolCall) -> ToolResult:
        """Run one tool call, keeping how long it took and how much of that it waited for the person (_timings)."""
        clock = PausableClock()
        try:
            with pause_on_ask(clock), calling_for(self._split_purpose(call.name, call.arguments)[1]):
                return self._run_tool_now(call)
        finally:
            self._timings[call.id] = (round(clock.elapsed() + clock.waited, 3), round(clock.waited, 3))

    def _split_purpose(self, name: str, arguments: dict[str, Any] | None) -> tuple[dict[str, Any] | None, str | None]:
        """A call's arguments as its tool takes them, and the purpose the model gave for the call."""
        if not isinstance(arguments, dict) or PURPOSE not in arguments:
            return arguments, None
        tool = self.tools.get(name)
        return split_purpose(arguments, tool.spec() if tool is not None else None)

    def _run_tool_now(self, call: ToolCall) -> ToolResult:
        # The conversation keeps the call as the model wrote it; the tool's arguments and the hooks never have its purpose
        call = dataclasses.replace(call, arguments=self._split_purpose(call.name, call.arguments)[0])
        if self.hooks is None or call.name not in self.tools or call.arguments is None:
            return self._call_tool(call)
        payload = {"arguments": call.arguments}
        before = self._run_hooks("pre_tool", payload, call.name)
        for outcome in before.outcomes if before else []:
            if outcome.decision == "block":
                return ToolResult(call.id, call.name, f"Error: blocked by a hook: {outcome.reason}", is_error=True)
        result = self._call_tool(call)
        after = self._run_hooks("post_tool", {**payload, "result": result.content, "is_error": result.is_error},
                                call.name)
        extra = [o.stdout.strip() for o in (after.outcomes if after else []) if o.stdout.strip()]
        if extra:
            result.content = result.content + "\n\n" + "\n".join(extra)
        return result

    def load_tools(self, names: list[str]) -> None:
        """Send these deferred tools with the model's next calls, after the ones already sent (see deferred.py)."""
        for name in names:
            if name in self.deferred and name not in self._loaded:
                self._loaded.append(name)
                if not self.tools_fixed:
                    self._tool_specs.append(with_purpose(self.tools[name].spec()))

    @property
    def tools_fixed(self) -> bool:
        """Whether its model takes no new tools during a request."""
        return bool(getattr(self.llm, "tools_fixed_per_request", False))

    def _call_tool(self, call: ToolCall) -> ToolResult:
        tool = self.tools.get(call.name)
        if tool is not None and call.name in self.deferred and call.name not in self._loaded:
            content = f"Error: tool '{call.name}' isn't loaded yet. Call load_tools with names=[\"{call.name}\"] first, then use it."
            return ToolResult(call.id, call.name, content, is_error=True)

        if tool is None:
            content = f"Error: unknown tool '{call.name}'. Available tools: {', '.join(self.tools) or 'none'}"
            return ToolResult(call.id, call.name, content, is_error=True)

        if call.arguments is None:
            content = f"Error: arguments were not valid JSON: {call.raw_arguments!r}"
            return ToolResult(call.id, call.name, content, is_error=True)

        from modulus.core.resources.agent.subagent import AgentTool

        token = _running.set(self)
        try:
            result = tool.call(call.arguments, caller=self) if isinstance(tool, AgentTool) else tool.call(call.arguments)
            return ToolResult(call.id, call.name, str(result), images=list(getattr(result, "images", None) or []),
                              diff=getattr(result, "diff", None))
        except (Stopped, Waiting):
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

    def message(self, input_text: str, injected_prompt: str | None = None, session_id: str | None = None,
                query: str | None = None, save: bool = True, timeout: float | None = None,
                resume: Conversation | None = None, checkpoint: Any = None) -> str:
        """
        Answer `input_text`, calling tools as needed. `query` is the user's request in plain words,
        used to search memory and to save the exchange (defaults to `input_text`); `session_id`
        selects the conversation history, if the agent has conversation memory. With save=False
        the exchange isn't saved to memory (see `save`). With a `timeout` (seconds), raises
        TimeoutError once the model calls have taken that long. With `resume`, it carries on from an
        earlier request's conversation: `input_text` is added to it as the next message, sent with the
        same system prompt, so the provider's prompt cache still covers everything before it. With a
        `checkpoint`, it saves its work after each round of tool calls, and a request that was stopped or
        crashed carries on from the round it reached (its spending included, not charged twice).
        """
        self.busy = True
        self._background_helpers: list[Any] = []
        self._checkpoint = checkpoint
        asked = _request.set(_request.get())    # _message sets it; put back when this request is done
        try:
            reply = self._message(input_text, injected_prompt, session_id, query, save, timeout, resume)
            if checkpoint is not None:
                checkpoint.save({"done": True})
            return reply
        finally:
            _request.reset(asked)
            self._checkpoint = None
            from modulus.core.resources.agent.helpers import on_caller_done
            on_caller_done(self._background_helpers, emit=self.on_event, cancel=self.cancel)
            self._background_helpers = []
            self.busy = False

    def _message(self, input_text: str, injected_prompt: str | None, session_id: str | None,
                 query: str | None, save: bool, timeout: float | None,
                 resume: Conversation | None = None) -> str:
        query = query if query is not None else input_text
        asked_for = persons_words(query)
        saved = self._checkpoint.load() if self._checkpoint is not None else None
        saved = saved if saved and not saved.get("done") and saved.get("input") == input_text else None
        self._original_input = input_text
        self._restate = ""
        self.budget = Budget(self.max_cost, self.parent_budget, owner=f"the agent {self.name}")
        self.last_tool_calls = []
        self._timings = {}
        self.last_memory_events = []
        self.last_thinking = []
        self.last_turns = []
        self.last_subagents = []
        self.last_warnings = []
        self._deadline = time.monotonic() + timeout if timeout else None
        self._timeout = timeout
        if self.depth == 0:
            before = (saved["messages"][:saved["start"]] if saved is not None else [])
            earlier = resume.messages[:resume.start] if resume is not None else [message_from_dict(m) for m in before]
            asked = resume.request if resume is not None else None
            if saved is not None and saved.get("request"):
                asked = Request(saved["request"]["text"], tuple((r, t) for r, t in saved["request"]["earlier"]))
            _request.set(dataclasses.replace(asked or Request(asked_for, _said(earlier)), session_id=session_id))
        if saved is not None:
            return self._continue(saved)
        # Memory searches and saves the request as asked (`query`), without the context added to it
        input_text = self._with_turn_context(input_text)
        if self.hooks is not None:
            from modulus.core.sessions.bus import current_conversation
            sid = current_conversation() or None
            started = self._run_hooks("session_start", {}) if resume is None and self.hooks.first_start(sid) else None
            prompted = self._run_hooks("user_prompt", {"prompt": asked_for})
            extra = [o.stdout.strip() for run in (started, prompted) if run for o in run.outcomes if o.stdout.strip()]
            if extra:
                input_text = input_text + "\n\n" + "\n\n".join(extra)
        if resume is not None:
            reply, self.last_answered = self._answer(input_text, resume.system, resume.messages, resume.start)
            return reply
        if not self.memories:
            reply, self.last_answered = self._answer(input_text, self._system_prompt(injected_prompt))
            return reply

        notes, history = self._recall(asked_for, session_id)
        if self.depth == 0:
            _request.set(Request(asked_for, _said(history), session_id))
        # From the first request of a conversation, not only once there's history: the system prompt then
        # stays the same from one request to the next, and the provider's prompt cache keeps working
        keeps_conversation = session_id and any(isinstance(m, ConversationMemory) for m in self.memories)
        if history or keeps_conversation:
            notes = HISTORY_NOTE + ("\n\n" + notes if notes else "")
        reply, self.last_answered = self._answer(input_text, self._system_prompt(injected_prompt, notes), history)
        if save:
            self._save(query, reply, session_id, self.last_answered)
        return reply

    def _provider_key(self) -> str:
        return type(self.llm).__module__

    def _save_checkpoint(self, input_text: str, messages: list[Message], start: int, system: str | None,
                         pending_wait: dict[str, Any] | None = None) -> None:
        if self._checkpoint is None:
            return
        state: dict[str, Any] = {
            "done": False, "process": _PROCESS, "input": input_text, "provider": self._provider_key(), "start": start, "system": system,
            "messages": [message_to_dict(m) for m in messages], "spent": self.budget.spent,
            "flow_budget": self.budget.parent.id if self.budget.parent is not None else None,
            "last_turns": self.last_turns, "tool_calls": [vars(c) for c in self.last_tool_calls],
            "thinking": self.last_thinking,
        }
        request = _request.get()
        if self.depth == 0 and request is not None:
            state["request"] = {"text": request.text, "earlier": request.earlier}
        if pending_wait is not None:
            state["pending_wait"] = pending_wait
        if self._restate:
            state["restate"] = self._restate
        self._checkpoint.save(state)

    def _continue(self, saved: dict[str, Any]) -> str:
        """Carry on a request from its checkpoint: its conversation, spending and records as they were."""
        messages = [message_from_dict(m) for m in saved["messages"]]
        # Thinking blocks only hold for the provider that made them
        if saved.get("provider") != self._provider_key():
            _rebuild(messages)
        spent = saved.get("spent", 0.0)
        if spent:
            same_flow_budget = (
                saved.get("process") == _PROCESS
                and saved.get("flow_budget") is not None
                and self.budget.parent is not None
                and saved.get("flow_budget") == self.budget.parent.id
            )
            if same_flow_budget:
                # A retry in the same flow.run(): the chain above was charged live for these rounds
                self.budget.spent = spent
            else:
                # A resumed run (same or new process): this flow.run()'s budget started at 0
                self.budget.carry(spent)
        self.last_turns = list(saved.get("last_turns", []))
        self.last_tool_calls = [ToolCallRecord(**c) for c in saved.get("tool_calls", [])]
        self.last_thinking = list(saved.get("thinking", []))
        self._restate = saved.get("restate", "")
        pw = saved.get("pending_wait")
        if isinstance(pw, dict):
            wait_key = pw.get("wait_key", "")
            answers = self._checkpoint.record.data.get("wait_answers", {}) if self._checkpoint is not None else {}
            answer = answers.get(wait_key, "")
            results: list[ToolResult] = []
            args_by_id: dict[str, Any] = {}
            for r in pw.get("completed_results", []):
                results.append(ToolResult(r["id"], r["name"], r["content"], r.get("is_error", False)))
                args_by_id[r["id"]] = r.get("arguments", {})
            call_id = pw["call_id"]
            call_name = pw["call_name"]
            call_args = pw.get("call_arguments", {})
            results.append(ToolResult(call_id, call_name, answer))
            args_by_id[call_id] = call_args
            remaining = list(pw.get("remaining_calls", []))
            for idx, rc in enumerate(remaining):
                rc_call = ToolCall(rc["id"], rc["name"], rc.get("arguments", {}))
                try:
                    rc_result = self._run_tool(rc_call)
                except Waiting as w:
                    self._save_checkpoint(
                        saved["input"], messages, saved["start"], saved.get("system"),
                        pending_wait={
                            "call_id": rc_call.id,
                            "call_name": rc_call.name,
                            "call_arguments": rc_call.arguments,
                            "wait_key": w.wait_key,
                            "completed_results": [
                                {
                                    "id": res.tool_call_id,
                                    "name": res.name,
                                    "arguments": args_by_id.get(res.tool_call_id, {}),
                                    "content": res.content,
                                    "is_error": res.is_error,
                                }
                                for res in results
                            ],
                            "remaining_calls": remaining[idx + 1:],
                        },
                    )
                    raise
                results.append(rc_result)
                args_by_id[rc_call.id] = rc_call.arguments
            for r in results:
                if self.last_turns:
                    self.last_turns[-1].setdefault("calls", []).append(len(self.last_tool_calls))
                own, purpose = self._split_purpose(r.name, args_by_id.get(r.tool_call_id, {}))
                self.last_tool_calls.append(ToolCallRecord(r.name, own, r.content, r.is_error,
                                                           *self._timings.pop(r.tool_call_id, (None, None)),
                                                           purpose=purpose))
            messages.append(Message(
                role="tool",
                content="\n".join(r.content for r in results),
                tool_results=results,
            ))
        if self._restate and messages[-1].role == "tool":
            # The provider's process may be gone, and a new one gets long tool results cut: as a message of its own
            messages.append(Message(role="user", content=""))
            give_again(messages, saved["start"])
            self._restate = "told"
        reply, self.last_answered = self._answer(saved["input"], saved.get("system"), messages, saved["start"],
                                                 continuing=True)
        return reply

    def _compact(self, messages: list[Message], start: int, cleared: bool, chat_raw, warn, tokens: int | None,
                 run_guarded: Callable | None = None, touch: Callable[[str | None], None] | None = None,
                 effective_cancel: Any = None) -> tuple[bool, str]:
        """
        Shorten this request's work in `messages` (everything after index `start`, the request) in place.
        The first time, clear the results of tool calls older than the last KEEP_ROUNDS rounds; if the
        prompt is still too long after that (cleared=True), summarize everything but those last rounds
        into the request. Returns whether results were cleared since the last summary, and what it did:
        "summarized" (there's nothing more it can do if the request is still too long after that), "empty" (the
        model gave no summary), "cleared", or "" (nothing is old enough to shorten).
        """
        rounds = [i for i in range(start + 1, len(messages)) if messages[i].role == "assistant"]
        keep_from = self._keep_from(messages, rounds)
        if keep_from is None:
            return cleared, ""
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
                return True, "cleared"
        if self.compact_llm is not None:
            summary = self._summarize(
                messages[:keep_from],
                run_guarded=run_guarded, touch=touch, effective_cancel=effective_cancel,
            )
        else:
            summary = chat_raw(messages[:keep_from] + [Message(role="user", content=SUMMARY_REQUEST)]).text.strip()
        if not summary:
            return cleared, "empty"
        request = messages[start]
        messages[start] = Message(role="user", images=request.images, content=(
            f"{request.content}\n\n## Your work on this so far (summarized to keep the conversation short)\n\n{summary}"))
        del messages[start + 1:keep_from]
        _rebuild(messages)
        warn(f"the request reached {tokens} tokens (compact_at = {self.compact_at}): summarized the work so far")
        return False, "summarized"

    def _keep_from(self, messages: list[Message], rounds: list[int]) -> int | None:
        """
        Where the rounds kept as they are begin: the last KEEP_ROUNDS, or fewer when they alone would take more
        than half of compact_at (an agent that reads a dozen files a round fills it in three rounds, and keeping
        them whole would leave nothing to shorten). The last round is always kept. None when nothing is older.
        """
        if len(rounds) < 2:
            return None
        budget = (self.compact_at or 0) * CHARS_PER_TOKEN // 2
        keep = rounds[-1]
        size = sum(_message_chars(m) for m in messages[keep:])
        for begin in reversed(rounds[-KEEP_ROUNDS:-1]):
            more = sum(_message_chars(m) for m in messages[begin:keep])
            if budget and size + more > budget:
                break
            size, keep = size + more, begin
        return keep if keep > rounds[0] else None

    def _summarize(self, messages: list[Message],
                   run_guarded: Callable | None = None, touch: Callable[[str | None], None] | None = None,
                   effective_cancel: Any = None) -> str:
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
        compact_llm = self.compact_llm
        # Only called when the agent has a compact_llm (see _compact)
        assert compact_llm is not None
        if touch is not None:
            touch("compaction")
        call: dict[str, Any] = {}
        deadline = getattr(self, "_deadline", None)
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"timed out after {self._timeout:g}s")
            if _accepts(compact_llm.chat, "timeout"):
                call["timeout"] = remaining
        if effective_cancel is not None and _accepts(compact_llm.chat, "cancel"):
            call["cancel"] = effective_cancel
        def invoke():
            return compact_llm.chat(
                [Message(role="user", content=SUMMARY_REQUEST + "\n\n" + "\n\n".join(lines))], **call
            )
        try:
            response = run_guarded(invoke) if run_guarded is not None else invoke()
        finally:
            if touch is not None:
                touch("processing")
        dollars = self._record_call_cost(compact_llm, response)
        if dollars:
            if self.on_event:
                self.on_event({"event": "turn_done", "turn": len(self.last_turns), "max": 0, "elapsed": 0,
                               "input_tokens": response.input_tokens, "output_tokens": response.output_tokens,
                               "cost": dollars, "text": None, "tools": []})
        return response.text.strip()

    def _record_call_cost(self, llm: Any, response: Any) -> float | None:
        price = getattr(llm, "price", None)
        if price is None and (self.budget.has_limit() or has_active_budget()):
            get_model = getattr(llm, "get_model", None)
            model = get_model() if callable(get_model) else getattr(llm, "model", "")
            if isinstance(model, str) and model:
                warn_unpriced(model)
        dollars = cost(price, response.input_tokens, response.output_tokens,
                       response.cached_input_tokens, response.cache_write_tokens)
        if dollars:
            self.budget.charge(dollars)
        return dollars

    def _used_up(self) -> Budget | None:
        """
        The budget that stops this request, or None. When one is used up and a person is watching, they're
        asked whether to raise it first, so a cap pauses long work instead of ending it.
        """
        while (broke := self.budget.exceeded()) is not None:
            if not can_ask_now():
                return broke
            # Agents working side by side can run into the same limit: the first one asks, the others wait
            while not broke.ask_lock.acquire(timeout=0.1):
                report_progress(agent=self)
                if self.cancel is not None and self.cancel.is_set():
                    raise Stopped()
            try:
                if broke.declined:
                    return broke
                if self.budget.exceeded() is not broke:
                    continue
                if self.cancel is not None and self.cancel.is_set():
                    raise Stopped()
                more = f"Raise it by {broke.amount(broke.step)}"
                try:
                    answer = ask_user(f"The {broke.what} of {broke.owner} ({broke.amount(broke.limit)}) is used up: "
                                      f"{broke.amount(broke.spent)} spent, and {self.name} isn't done. Raise the limit?",
                                      [more, "No limit for this request", "Stop here"]).strip().lower()
                except QuestionWithdrawn:
                    return broke        # this agent stops, but nobody declined: the next one that gets here asks
                except NoOneToAsk:
                    answer = ""
                if self.cancel is not None and self.cancel.is_set():
                    raise Stopped()
                if answer.startswith(("raise", "yes")):
                    broke.raise_limit()
                elif answer.startswith("no limit"):
                    broke.root().lift()
                else:
                    broke.declined = True
                    return broke
            finally:
                broke.ask_lock.release()
        return None

    @property
    def last_cost(self) -> float:
        """Dollars the last request spent, with the agents it handed tasks to (0 when prices are unknown)."""
        return self.budget.spent

    def save(self, query: str, reply: str, session_id: str | None, answered: bool,
             tool_calls: list[ToolCallRecord], run: str = "", stopped: bool = False) -> list[MemoryEvent]:
        """
        Save an exchange that was answered earlier with save=False. A flow that loops runs an agent
        several times per request, and saves only its final answer, once the flow is done. With `stopped`, the
        request was stopped or failed: its turn is replaced when it's carried on and saved again with the same `run`.
        """
        self.last_tool_calls = list(tool_calls)
        self.last_memory_events = []
        self._save(query, reply, session_id, answered, run, stopped)
        return self.last_memory_events

    def _answer(self, input_text: str, system: str | None, history: list[Message] | None = None,
                start: int | None = None, continuing: bool = False) -> tuple[str, bool]:
        """
        Run the tool loop after any earlier turns. Returns the reply and whether the model actually answered.
        `start` is where the request's own work begins when it carries on from an earlier conversation.
        """
        self.last_images = take_images()
        messages: list[Message] = list(history or []) if continuing else \
            [*(history or []), Message(role="user", content=input_text, images=self.last_images)]
        start = len(messages) - 1 if start is None else start
        try:
            return self._loop(messages, system, start)
        finally:
            self.last_conversation = Conversation(messages, start, system, _request.get())
            self.answered_at = time.time()

    def _loop(self, messages: list[Message], system: str | None, start: int) -> tuple[str, bool]:
        tool_specs = [with_purpose(tool.spec()) for name, tool in self.tools.items() if name not in self.deferred]
        self._loaded, self._tool_specs = [], tool_specs
        if self.deferred and self.tools_fixed:
            tool_specs.append(with_purpose(CALL_SPEC))
        # A kept conversation already loaded some tools in earlier rounds: send them again.
        for message in messages:
            for call in message.tool_calls:
                # A call whose JSON was invalid has no arguments
                names = call.arguments.get("names") if isinstance(call.arguments, dict) else None
                if call.name == "load_tools" and isinstance(names, list):
                    self.load_tools([n for n in names if isinstance(n, str)])
        emit = self.on_event or (lambda event: None)
        context = self.llm.context_window() if hasattr(self.llm, "context_window") else None
        self.last_cut_short = None
        max_turns = self._round_limit() + 1
        repeats: dict[str, int] = {}

        def warn(text: str) -> None:
            if text not in self.last_warnings:
                self.last_warnings.append(text)
                emit({"event": "warning", "text": text})

        # Images the person attached that this model can't take are left out of what it's sent (see
        # LLM.without_unsupported_images): say so where the person sees it, instead of only on stderr
        accepts = getattr(self.llm, "accepts_images", None)
        if self.last_images and callable(accepts) and not accepts():
            warn(f"{self.llm.get_model()} can't take images, so the {len(self.last_images)} attached image(s) were "
                 "left out: use a profile whose model reads images")

        stall_cancel = threading.Event()
        effective_cancel = (
            _CombinedEvent(self.cancel, stall_cancel)
            if self.cancel is not None
            else (stall_cancel if self.stall_timeout else None)
        )
        watchdog: StallWatchdog | None = None
        if self.stall_timeout and self.stall_timeout > 0:
            watchdog = StallWatchdog(
                self.stall_timeout,
                on_warn=lambda phase, elapsed: warn(
                    f"no progress for {elapsed:.0f}s (stuck in {phase})"
                ),
                on_abort=lambda phase, elapsed: stall_cancel.set(),
            )
            self._watchdog = watchdog
            watchdog.start()

        self._effective_cancel = effective_cancel
        try:
            with pause_on_ask(watchdog), pause_on_ask(_DeadlineShift(self)):
                answered = self._loop_body(
                    messages, system, start, tool_specs, emit, context, max_turns,
                    repeats, warn, watchdog, effective_cancel,
                )
            if self.depth == 0 and self.last_cut_short is None:
                self.budget.finished(self.name)
            return answered
        finally:
            if watchdog is not None:
                watchdog.stop()
            self._watchdog = None
            self._effective_cancel = None

    def _loop_body(self, messages: list[Message], system: str | None, start: int,
                   tool_specs: list[ToolSpec], emit: Callable[[dict[str, Any]], None],
                   context: int | None, max_turns: int, repeats: dict[str, int],
                   warn: Callable[[str], None], watchdog: StallWatchdog | None,
                   effective_cancel: Any) -> tuple[str, bool]:
        class _SteerNow(Exception):
            pass

        def touch(phase: str | None = None) -> None:
            if watchdog is not None:
                watchdog.touch(phase)

        def check():
            if self.cancel is not None and self.cancel.is_set():
                raise Stopped()
            if watchdog is not None and watchdog.stalled:
                raise StallError(watchdog.stall_reason or f"stalled for {self.stall_timeout:g}s")

        tool_timeout = self.tool_timeout if (self.tool_timeout and self.tool_timeout > 0) else None

        # Any: it returns whatever fn returns (or a ToolResult when a tool call times out)
        def run_guarded(fn: Callable, *args, timeout_limit: float | None = None,
                        tool_call: ToolCall | None = None) -> Any:
            """Run fn(*args) in a daemon thread when a watchdog or timeout_limit is active,
            polling check() so a hung LLM SDK or deadlocked tool cannot hang the agent."""
            if timeout_limit is not None and timeout_limit <= 0:
                timeout_limit = None
            if watchdog is None and timeout_limit is None:
                return fn(*args)
            box: dict[str, Any] = {}
            done = threading.Event()
            timer_pause = _TimerPause() if timeout_limit is not None else None
            with pause_on_ask(timer_pause):
                ctx = contextvars.copy_context()
            # The call runs in its own thread, but it's made for this one (see CALLER_THREAD)
            ctx.run(CALLER_THREAD.set, threading.current_thread())

            def _worker():
                try:
                    box["value"] = ctx.run(fn, *args)
                except BaseException as exc:
                    box["error"] = exc
                finally:
                    done.set()

            thread = threading.Thread(target=_worker, daemon=True)
            thread.start()
            poll = 0.05
            if watchdog is not None:
                poll = min(poll, watchdog._poll)
            if timeout_limit is not None:
                poll = min(poll, max(0.01, timeout_limit / 4.0))
            active_elapsed = 0.0
            last_tick = time.monotonic()
            while not done.wait(poll):
                now = time.monotonic()
                if timer_pause is None or not timer_pause.paused:
                    active_elapsed += now - last_tick
                last_tick = now
                check()
                if timeout_limit is not None and active_elapsed >= timeout_limit:
                    if tool_call is not None:
                        return ToolResult(
                            tool_call.id, tool_call.name,
                            f"Error: tool '{tool_call.name}' timed out after {timeout_limit:g}s",
                            is_error=True,
                        )
                    raise TimeoutError(f"timed out after {timeout_limit:g}s")
            check()
            if "error" in box:
                raise box["error"]
            return box["value"]

        def interject(taken: Sequence[str] = ()) -> bool:
            queued = [*taken, *drain_interjections()]
            if not queued:
                return False
            text = "\n\n".join(queued)
            messages.append(Message(role="user", content=text))
            # What the person adds while it works counts as their latest message (a helper's come from its caller)
            for said in queued if self.depth == 0 else []:
                before = _request.get()
                _request.set(Request(said, (*before.earlier, ("user", before.text)), before.session_id)
                             if before is not None else Request(said))
            emit({"event": "interject", "text": text})
            return True

        questions = Questions()

        def chat(interruptible: bool = True) -> LLMResponse:
            nonlocal manages_context
            check()
            # `at` (when the call started) and `prompt` (a key of the tools and system prompt it was sent with) let
            # `modulus insights` tell why a call missed the provider's prompt cache: a long gap, or a changed prefix
            turn = {"turn": len(self.last_turns) + 1, "text": "", "calls": [], "at": round(time.time(), 3),
                    "prompt": _prompt_key(system, tool_specs)}
            self.last_turns.append(turn)
            touch(f"llm turn {turn['turn']}")
            emit({"event": "turn", "turn": turn["turn"], "max": max_turns})
            started = time.monotonic()
            extra = {}
            written: list[str] = []
            deadline = getattr(self, "_deadline", None)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"timed out after {self._timeout:g}s")
                extra["timeout"] = remaining
            # Stream when someone is watching (a chat with live progress), could stop the request,
            # or a stall watchdog is tracking token progress: a streamed reply can be cut off between tokens
            if self.on_event or self.cancel is not None or watchdog is not None:
                def on_delta(kind, text):
                    touch()
                    if kind == "text":
                        written.append(text)
                    check()
                    if interruptible and steer_requested():
                        raise _SteerNow()
                    if deadline is not None and time.monotonic() > deadline:
                        raise TimeoutError(f"timed out after {self._timeout:g}s")
                    if self.on_event:
                        self.on_event({"event": "delta", "kind": kind, "text": text})
                extra["on_delta"] = on_delta
            _check_tool_call_results(messages)
            llm = self.llm
            retries = 0
            sign_in_waited = 0.0
            while True:
                written.clear()
                call = dict(extra)
                if effective_cancel is not None and _accepts(llm.chat, "cancel"):
                    call["cancel"] = effective_cancel
                if self.compact_at and _accepts(llm.chat, "compact_at"):
                    call["compact_at"] = self.compact_at
                try:
                    response = run_guarded(lambda: llm.chat(messages, system=self._system_for(llm, system), tools=tool_specs or None, **call))
                    break
                except (Stopped, StallError, _SteerNow):
                    turn["text"] = "".join(written).strip()     # the person saw it
                    raise
                except Exception as e:
                    questions.take_back()
                    # Stopping closes the connection under the request, which surfaces as a network error
                    if self.cancel is not None and self.cancel.is_set():
                        turn["text"] = "".join(written).strip()
                        raise Stopped() from e
                    if watchdog is not None and watchdog.stalled:
                        raise StallError(watchdog.stall_reason or f"stalled for {self.stall_timeout:g}s") from e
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
                    if worth_retrying(e) and retries < len(MODEL_RETRY_DELAYS):
                        delay = _retry_delay(e, retries)
                        if deadline is None or time.monotonic() + delay < deadline:
                            retries += 1
                            warn(f"{llm.get_model() if hasattr(llm, 'get_model') else self.name} failed "
                                 f"({type(e).__name__}: {str(e)[:120]}): retrying in {delay:g}s "
                                 f"({retries} of {len(MODEL_RETRY_DELAYS)})")
                            if watchdog is not None:
                                watchdog.pause()
                            try:
                                stopped = _wait_to_retry(delay, effective_cancel or self.cancel)
                            finally:
                                if watchdog is not None:
                                    watchdog.resume()
                            if stopped:
                                raise Stopped() from e
                            continue
                    if sign_in_refused(e):
                        model_name = llm.get_model() if hasattr(llm, "get_model") else self.name
                        hint = _sign_in_hint(llm)
                        if can_ask():
                            if watchdog is not None:
                                watchdog.pause()
                            try:
                                choice = ask_user(f"The sign-in for {model_name} expired or was refused "
                                                  f"({type(e).__name__}). To sign in again, {hint}, then choose "
                                                  f"Retry: the request carries on where it stopped.", ["Retry", "Stop"])
                            finally:
                                if watchdog is not None:
                                    watchdog.resume()
                            if (self.cancel is not None and self.cancel.is_set()) or choice.strip().lower() != "retry":
                                raise Stopped() from e
                            _reset_client(llm)
                            continue
                        if is_unattended() and sign_in_waited < SIGN_IN_WAIT and (
                                deadline is None or time.monotonic() + SIGN_IN_POLL < deadline):
                            # A helper in a chat: the person sees the warning, and the work waits for them
                            if sign_in_waited == 0:
                                warn(f"the sign-in for {model_name} expired or was refused: {hint}. Waiting up to "
                                     f"{SIGN_IN_WAIT / 60:g} minutes, trying again every {SIGN_IN_POLL:g}s")
                            if watchdog is not None:
                                watchdog.pause()
                            try:
                                stopped = _wait_to_retry(SIGN_IN_POLL, effective_cancel or self.cancel)
                            finally:
                                if watchdog is not None:
                                    watchdog.resume()
                            if stopped:
                                raise Stopped() from e
                            sign_in_waited += SIGN_IN_POLL
                            _reset_client(llm)
                            continue
                        raise SignInExpired(f"the sign-in for {model_name} expired or was refused "
                                            f"({type(e).__name__}: {str(e)[:160]}): {hint}") from e
                    if can_ask():
                        detail = clip(str(e).strip(), 200)
                        model_name = llm.get_model() if hasattr(llm, "get_model") else self.name
                        question = (f"Model call failed ({model_name}: {type(e).__name__}: {detail}). "
                                    f"How would you like to proceed?")
                        if watchdog is not None:
                            watchdog.pause()
                        try:
                            choice = ask_user(question, ["Retry", "Stop"])
                        finally:
                            if watchdog is not None:
                                watchdog.resume()
                        if self.cancel is not None and self.cancel.is_set():
                            raise Stopped() from e
                        if choice.strip().lower() == "retry":
                            continue
                        if choice.strip().lower() == "stop":
                            raise Stopped() from e
                    raise
            touch("processing")
            manages_context = getattr(llm, "manages_context", False)
            if llm is not self.llm:
                turn["model"] = llm.get_model()
            asked_for = llm.get_model() if hasattr(llm, "get_model") else None
            if response.model and asked_for and response.model != asked_for and not response.model.startswith(asked_for):
                turn["served_by"] = response.model
            if response.compacted is not None:
                turn["compacted"] = response.compacted
                at = f" at {response.compacted / 1000:.0f}k tokens" if response.compacted else ""
                warn(f"Claude Code shortened the conversation{at}")
            if response.thinking:
                self.last_thinking.append(response.thinking)
            response.tool_calls = [unwrapped(call) for call in response.tool_calls]
            self.last_stop_reason = response.stop_reason
            dollars = self._record_call_cost(llm, response)
            turn.update(elapsed=round(time.monotonic() - started, 3), input_tokens=response.input_tokens,
                        output_tokens=response.output_tokens, cached_input_tokens=response.cached_input_tokens,
                        cache_write_tokens=response.cache_write_tokens, cost=dollars)
            # What the model wrote next to its tool calls ("the test fails because..."): its reasoning, for
            # models that don't think out loud. A final answer is the step's output instead.
            if response.tool_calls and response.text.strip():
                turn["text"] = response.text.strip()
            emit({"event": "turn_done", "turn": turn["turn"], "max": max_turns, "elapsed": turn["elapsed"],
                  "model": llm.get_model() if hasattr(llm, "get_model") else None,
                  "input_tokens": response.input_tokens, "output_tokens": response.output_tokens, "context": context,
                  "cached_input_tokens": response.cached_input_tokens,
                  "cache_write_tokens": response.cache_write_tokens, "cost": dollars,
                  "text": turn["text"] or None, "tools": [c.name for c in response.tool_calls]})
            full = not any("of the model's context" in w for w in self.last_warnings)
            if full and context and response.input_tokens and response.input_tokens >= CONTEXT_WARNING * context:
                warn(f"the conversation fills {response.input_tokens * 100 // context}% of the model's context "
                     f"({response.input_tokens} of num_ctx = {context} tokens): it may lose track of the start")
            return response

        def reply_to(results: list[ToolResult]) -> LLMResponse | None:
            """
            The model's reply to the messages, the newest of which are these results (if any). None when the person cut it
            off with a message, which is the newest one then. Cut off for nothing (they selected that message, to edit it),
            it's asked the same again.
            """
            interruptible = True
            while True:
                # Each time: a provider that was cut off can start over, and gets the results cut
                questions.add(results, self.llm, self.tools if self.depth == 0 and not self._restate else ())
                try:
                    return chat(interruptible)
                except _SteerNow:
                    if interject():
                        return None
                    # Taking in clears the request to interrupt. One that's still there mustn't cut off every reply
                    interruptible = not steer_requested()

        def chat_raw(history: list[Message]) -> LLMResponse:
            check()
            touch("compaction")
            call: dict[str, Any] = {}
            deadline = getattr(self, "_deadline", None)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"timed out after {self._timeout:g}s")
                if _accepts(self.llm.chat, "timeout"):
                    call["timeout"] = remaining
            if effective_cancel is not None and _accepts(self.llm.chat, "cancel"):
                call["cancel"] = effective_cancel
            response = run_guarded(lambda: self.llm.chat(history, system=self._system_for(self.llm, system), tools=tool_specs or None, **call))
            touch("processing")
            dollars = self._record_call_cost(self.llm, response)
            emit({"event": "turn_done", "turn": len(self.last_turns), "max": max_turns, "elapsed": 0,
                  "input_tokens": None, "output_tokens": response.output_tokens, "context": context,
                  "cost": dollars, "text": None, "tools": []})
            return response

        # Nothing left to spend before it starts (the flow, or the agent that handed it this task, used it up)
        spent = self._used_up()
        if spent is not None:
            self.last_cut_short = "budget"
            if self.depth == 0:         # what a helper left is for the agent that called it, which is told
                self.budget.cut_short(self.name, started=False)
            return (f"[{self.name} didn't start: the {spent.what} of {spent.amount(spent.limit)} is used up "
                    f"({spent.amount(spent.spent)} spent)]"), False

        # Up to `limit` rounds of tool use, then one final turn without tools to force an answer
        own_limit = limit = max_turns - 1
        used = continued = 0
        unsent: list[ToolResult] = []      # the newest round's results, until the model is sent them

        def tell(note: str) -> None:
            # With the newest thing the model hasn't seen, not in the system prompt: the provider's prompt cache stays
            # valid. After a pass without tool calls that's a user message: the person's, a hook's or a correction
            newest = unsent[-1] if unsent else messages[-1]
            newest.content += note

        near: set[tuple[str, float | None]] = set()     # the limits it was told are near
        stuck = None
        broke = None
        cleared = False
        manages_context = False     # whether the model that answered last keeps its own context (a fallback may not)
        compacted = ""              # what the last compaction did (see _compact)
        exhausted = False           # it went as far as it can: the next call shows if that was enough
        compact_again_at = 0        # after one that wasn't enough, the size at which it's worth trying again
        stop_continues = 0
        corrections = 0
        while True:
            if used >= limit:
                if not used or continued >= self.continue_at_limit:
                    break
                continued += 1
                more = min(own_limit, CONTINUE_ROUNDS)
                limit += more
                max_turns += more
                which = f"{continued} of {self.continue_at_limit}"
                warn(f"{self.name} reached its limit of {used} rounds of tool calls with work open: it goes on with "
                     f"{more} more ({which})")
                tell(CONTINUE_NOTE.format(used=used, more=more, which=which))
            elif used and continued >= self.continue_at_limit:
                left = limit - used
                if left in (1, ROUNDS_AHEAD if own_limit >= LONG_ITER else ROUNDS_AHEAD_SHORT):
                    tell(ROUNDS_NOTE.format(
                        left="1 round of tool calls is" if left == 1 else f"{left} rounds of tool calls are"))
            for budget in self.budget.nearly_used() if used else ():
                if (budget.id, budget.limit) not in near:
                    near.add((budget.id, budget.limit))
                    tell(LIMIT_NOTE.format(spent=budget.amount(budget.spent), limit=budget.amount(budget.limit),
                                           what=budget.what, owner=budget.owner))
            # Other sessions' questions go last (reply_to), because the end of a long result is never cut. The person's own
            # message goes first, and so does the request when it's given again
            newest, unsent = unsent if messages[-1].role == "tool" else [], []
            used += 1
            response = reply_to(newest)
            if response is None:
                # Told with results that the interrupted call got (after a person's message, it goes on whole)
                if self._restate == "told" and messages[-2].role == "tool":
                    give_again(messages, start)
                continue
            if response.compacted is not None:      # it replied to a summary of them
                questions.take_back()
            elif response.replied and (notes := questions.read()):
                emit({"event": "interject", "text": notes})
            messages.append(response.to_message())
            if response.compacted is not None:
                self._restate = "due"
            elif self._restate == "told":
                self._restate = ""

            if not response.tool_calls:
                if interject():
                    continue
                if self.hooks is not None and stop_continues < MAX_STOP_CONTINUES:
                    ended = self._run_hooks("stop", {"reply": response.text})
                    asked = [o for o in (ended.outcomes if ended else []) if o.decision == "continue"]
                    if asked:
                        stop_continues += 1
                        messages.append(Message(role="user", content=asked[0].reason))
                        continue
                if self.output_schema:
                    value, problem = structured.parse_answer(response.text, self.output_schema)
                    if problem is None:
                        return structured.as_text(value), True
                    if corrections < structured.RETRIES:
                        corrections += 1
                        warn(f"{self.name}'s answer doesn't match its output schema ({problem}): asking again")
                        messages.append(Message(role="user", content=structured.correction(problem)))
                        continue
                    raise structured.StructuredOutputError(
                        f"{self.name}'s answer didn't match its output schema after {corrections} corrections: "
                        f"{problem}")
                return response.text, bool(response.text)

            results = []
            # Each call's arguments as its tool takes them, and its purpose
            given = [self._split_purpose(c.name, c.arguments) for c in response.tool_calls]
            # Several calls that only look (reading files, searching) or run in isolated worktrees run at the same time
            together = len(response.tool_calls) > 1 and all(
                getattr(self.tools.get(c.name), "read_only", False)
                or getattr(self.tools.get(c.name), "isolation", None) == "worktree"
                for c in response.tool_calls)
            if together:
                check()
                touch(f"tools:{','.join(c.name for c in response.tool_calls)}")
                for call, (own, purpose) in zip(response.tool_calls, given):
                    emit(_tool_event(call.name, own, json.dumps(own), purpose))
                started = time.monotonic()
                # Run parallel tool calls on daemon threads (bounded by a semaphore) rather than
                # ThreadPoolExecutor, because concurrent.futures._python_exit joins all pool worker
                # threads at interpreter shutdown and would hang quitting on a stuck tool.
                sem = threading.Semaphore(min(8, len(response.tool_calls)))
                slots: list[dict[str, Any]] = [
                    {"done": threading.Event(), "result": None, "error": None}
                    for _ in response.tool_calls
                ]

                def _run_slot(slot: dict[str, Any], ctx: contextvars.Context, call_obj) -> None:
                    with sem:
                        try:
                            slot["result"] = ctx.run(self._run_tool, call_obj)
                        except BaseException as exc:
                            slot["error"] = exc
                        finally:
                            slot["done"].set()

                timer_pause = _TimerPause() if tool_timeout is not None else None
                with pause_on_ask(timer_pause), asking_together():
                    for slot, c in zip(slots, response.tool_calls):
                        t = threading.Thread(
                            target=_run_slot,
                            args=(slot, contextvars.copy_context(), c),
                            daemon=True,
                        )
                        t.start()
                poll = 0.05
                if watchdog is not None:
                    poll = min(poll, watchdog._poll)
                if tool_timeout is not None:
                    poll = min(poll, max(0.01, tool_timeout / 4.0))
                active_elapsed = 0.0
                last_tick = time.monotonic()
                while not all(s["done"].is_set() for s in slots):
                    now = time.monotonic()
                    if timer_pause is None or not timer_pause.paused:
                        active_elapsed += now - last_tick
                    last_tick = now
                    check()
                    if tool_timeout is not None and active_elapsed >= tool_timeout:
                        break
                    time.sleep(poll)
                check()
                ran = []
                args_by_id = {tc.id: tc.arguments for tc in response.tool_calls}
                for idx, (c, s) in enumerate(zip(response.tool_calls, slots)):
                    if s["done"].is_set():
                        if s["error"] is not None:
                            if isinstance(s["error"], Waiting):
                                self._save_checkpoint(
                                    self._original_input, messages, start, system,
                                    pending_wait={
                                        "call_id": c.id,
                                        "call_name": c.name,
                                        "call_arguments": c.arguments,
                                        "wait_key": s["error"].wait_key,
                                        "completed_results": [
                                            {
                                                "id": r.tool_call_id,
                                                "name": r.name,
                                                "arguments": args_by_id.get(r.tool_call_id, {}),
                                                "content": r.content,
                                                "is_error": r.is_error,
                                            }
                                            for r in ran
                                        ],
                                        "remaining_calls": [
                                            {"id": rem.id, "name": rem.name, "arguments": rem.arguments}
                                            for rem in response.tool_calls[idx + 1:]
                                        ],
                                    },
                                )
                            raise s["error"]
                        ran.append(s["result"])
                    else:
                        ran.append(ToolResult(
                            c.id, c.name,
                            f"Error: tool '{c.name}' timed out after {tool_timeout:g}s",
                            is_error=True,
                        ))
                touch("processing")
            taken: list[str] = []       # what the person interrupted these calls with: it goes after their results
            for i, call in enumerate(response.tool_calls):
                check()
                own, purpose = given[i]
                arguments = json.dumps(own, ensure_ascii=False) if own is not None else call.raw_arguments
                if together:
                    result = ran[i]
                # Interrupted for nothing (they selected that message, to edit it), the calls go on
                elif taken or steer_requested() and (taken := drain_interjections()):
                    result = ToolResult(tool_call_id=call.id, name=call.name,
                                        content="Skipped: user interjected with a new message.", is_error=True)
                else:
                    touch(f"tool:{call.name}")
                    emit(_tool_event(call.name, own, arguments, purpose))
                    started = time.monotonic()
                    try:
                        result = run_guarded(self._run_tool, call, timeout_limit=tool_timeout, tool_call=call)
                    except Waiting as w:
                        args_by_id = {tc.id: tc.arguments for tc in response.tool_calls}
                        self._save_checkpoint(
                            self._original_input, messages, start, system,
                            pending_wait={
                                "call_id": call.id,
                                "call_name": call.name,
                                "call_arguments": call.arguments,
                                "wait_key": w.wait_key,
                                "completed_results": [
                                    {
                                        "id": r.tool_call_id,
                                        "name": r.name,
                                        "arguments": args_by_id.get(r.tool_call_id, {}),
                                        "content": r.content,
                                        "is_error": r.is_error,
                                    }
                                    for r in results
                                ],
                                "remaining_calls": [
                                    {"id": rem.id, "name": rem.name, "arguments": rem.arguments}
                                    for rem in response.tool_calls[i + 1:]
                                ],
                            },
                        )
                        raise
                    touch("processing")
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
                repeats[_STREAK] = repeats.get(_STREAK, 0) + 1 if result.is_error else 0
                if repeats[_STREAK] == FAILURE_STREAK:
                    warn(f"{FAILURE_STREAK} tool calls failed in a row: it may be stuck")
                    result.content += FAILURE_NOTE.format(n=FAILURE_STREAK)
            for call, (own, purpose), result in zip(response.tool_calls, given, results):
                self.last_turns[-1]["calls"].append(len(self.last_tool_calls))
                self.last_tool_calls.append(ToolCallRecord(call.name, own, result.content, result.is_error,
                                                           *self._timings.pop(call.id, (None, None)),
                                                           purpose=purpose))
            messages.append(Message(role="tool", tool_results=results))
            unsent = results
            interject(taken)
            if self._restate:
                give_again(messages, start)
                self._restate = "told"
            if stuck:
                warn(f"stopped calling tools: it made the same {stuck} call {REPEAT_STOP} times with the same result")
                break
            broke = self._used_up()
            if broke is not None:
                if self.depth == 0:
                    self.budget.cut_short(self.name)
                warn(f"stopped calling tools: spent {broke.amount(broke.spent)} of its {broke.amount(broke.limit)} "
                     f"{broke.what} ({broke.setting})")
                break
            # Between rounds (never inside one: a tool call and its result stay together)
            size = response.input_tokens or 0
            if self.compact_at and size and not manages_context:
                if size < self.compact_at:
                    compact_again_at = 0
                elif exhausted:
                    # What's left (the system prompt, the tools, the newest rounds) is too long by itself
                    if not any("shortening it didn't" in w for w in self.last_warnings):
                        warn(f"the request still has {size} tokens: shortening it didn't bring it under compact_at = "
                             f"{self.compact_at}, so it's tried again only once the request has grown a good deal")
                    compact_again_at = size + self.compact_at // 2
                exhausted = False
                if size >= max(self.compact_at, compact_again_at):
                    before = compacted
                    cleared, compacted = self._compact(
                        messages, start, cleared, chat_raw, warn, size,
                        run_guarded=run_guarded, touch=touch, effective_cancel=effective_cancel,
                    )
                    # An empty summary is asked for once more
                    exhausted = compacted == "summarized" or compacted == before == "empty"
            if self._checkpoint is not None:
                self._save_checkpoint(self._original_input, messages, start, system)

        questions.take_back()
        # Out of tool budget (or going round in circles): tools stay defined (providers require it
        # when history contains tool calls), but we tell the model to stop calling them and ignore
        # any further calls.
        self.last_cut_short = "repeats" if stuck else "budget" if broke is not None else "rounds" if used else None
        messages.append(Message(role="user", content=(
            f"You have made the same {stuck} call {REPEAT_STOP} times with the same result, so tools are "
            "switched off. Answer now with what you have, and say plainly what didn't work and why."
            if stuck else
            f"The {broke.what} for this request ({broke.amount(broke.limit)}) is used up, so tools are switched off. Answer "
            "now: say what you finished, what's left to do, and how to carry on."
            if broke is not None else
            "You have reached the tool call limit. Do not call any more tools; "
            "answer now using the information you have, and say what is still open or wasn't checked."
        )))
        while (response := reply_to([])) is None:
            pass        # the person's message is in: once more
        self.last_turns[-1]["text"] = ""    # it's the answer, also when it came with tool calls
        text = response.text or (f"[{self.name} stopped: it kept making the same {stuck} call]" if stuck else
                                 f"[{self.name} stopped: its {broke.what} of {broke.amount(broke.limit)} is used up "
                                 f"({broke.amount(broke.spent)} spent)]" if broke is not None else
                                 f"[{self.name} stopped after {limit} rounds of tool calls without answering]")
        if self.output_schema and response.text:
            # No rounds left to correct it: a matching answer is used, anything else fails the step
            value, problem = structured.parse_answer(response.text, self.output_schema)
            if problem is not None:
                raise structured.StructuredOutputError(
                    f"{self.name}'s last answer didn't match its output schema: {problem}")
            return structured.as_text(value), True
        return text, bool(response.text)


def _rebuild(messages: list[Message]) -> None:
    """
    After earlier messages were edited: send every turn rebuilt from its text and tool calls, not as the
    provider returned it. Claude's thinking blocks are only valid after the exact conversation that
    produced them, so turns that keep them after an edit would be refused.
    """
    for message in messages:
        message.raw = None


def _replay(turns: list[Turn]) -> list[Message]:
    """Earlier turns as the messages they were: user, tool calls and their results, reply."""
    messages: list[Message] = []
    for i, turn in enumerate(turns):
        messages.append(Message(role="user", content=turn.user, images=list(turn.images)))
        reply = turn.reply
        if turn.said and not turn.tools:
            reply = f"{turn.said}\n\n{reply}"
        if turn.tools:
            # With their purposes, as the model wrote them: it goes on giving one when its earlier calls have one
            calls = [ToolCall(f"history_{i}_{j}", t["name"],
                              {**t["arguments"], PURPOSE: t["purpose"]} if t.get("purpose") else t["arguments"])
                     for j, t in enumerate(turn.tools)]
            messages.append(Message(role="assistant", content=turn.said, tool_calls=calls))
            messages.append(Message(role="tool", tool_results=[
                ToolResult(call.id, call.name, t["result"], t["is_error"]) for call, t in zip(calls, turn.tools)]))
        messages.append(Message(role="assistant", content=reply, raw=turn.session))
    return messages


def _accepts(fn, name: str) -> bool:
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _clip(text: str, limit: int) -> str:
    """Not start_of() from core/text.py: tool results end in line breaks, which would put the mark on a line of its own."""
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _tool_event(name: str, arguments: dict[str, Any] | None, text: str | None, purpose: str | None) -> dict[str, Any]:
    return {"event": "tool", "name": name, "arguments": _event_arguments(arguments, text),
            **({"purpose": purpose} if purpose else {})}


def _event_arguments(parsed, text: str | None) -> str:
    """
    A tool call's arguments for progress events: each long value is shortened rather than the whole
    JSON, so every argument (a file's path next to its long contents) still shows, as valid JSON.
    """
    if not isinstance(parsed, dict):
        return _clip(text or "", EVENT_CHARS)
    share = max(40, EVENT_CHARS // max(1, len(parsed)))
    short = {k: _clip(v, share) if isinstance(v, str) else v for k, v in parsed.items()}
    return _clip(json.dumps(short, ensure_ascii=False), EVENT_CHARS * 2)
