# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Shortening one long request (the agent's compact_at): tool results older than the last few rounds are cleared first, and if
that isn't enough, the work so far is summarized into the request, keeping the last few rounds as they were.
"""

import json
from typing import TYPE_CHECKING

from modulus.core.resources.agent.conversation import rebuild_turns
from modulus.core.resources.agent.model_call import supported, system_for
from modulus.core.resources.agent.records import clip_result
from modulus.core.resources.llm.messages import LLMResponse, Message

if TYPE_CHECKING:
    from modulus.core.resources.agent.run import AgentRun

# The rounds of tool calls that are kept as they are
KEEP_ROUNDS = 3
# For estimating a message's tokens without a tokenizer
CHARS_PER_TOKEN = 4
# How much of each tool result the summary model is shown
SUMMARY_RESULT_CHARS = 4000
CLEARED = "[cleared to keep the conversation short: call the tool again if you need this]"
SUMMARY_REQUEST = (
    "The conversation is getting long, so it will be shortened. Write a summary of the work so far that "
    "lets you carry on without it: the task, what you found out (files, functions, line numbers and facts "
    "that matter), every change made so far and where, commands and tests run and their results, decisions "
    "and why, and what's left to do. Be specific and complete; leave out what no longer matters. Don't call "
    "any tools: answer with the summary only.")


class Compaction:
    """Keeps one request under its agent's compact_at, and remembers how far shortening it has gone."""

    def __init__(self, run: "AgentRun"):
        self._run = run
        # Results were cleared since the last summary: a summary is next
        self._cleared = False
        # What it did last (see _shorten)
        self._did = ""
        # It went as far as it can: the next call shows if that was enough
        self._exhausted = False
        # After one that wasn't enough, the size at which it's worth trying again
        self._again_at = 0

    def after(self, response: LLMResponse) -> None:
        """
        Shorten the request if the call that gave this response was too long. Between rounds, never inside one: a tool call
        and its result stay together.
        """
        run, limit = self._run, self._run.agent.compact_at
        size = response.input_tokens or 0
        if not limit or not size or run.manages_context:
            return
        if size < limit:
            self._again_at = 0
        elif self._exhausted:
            # What's left (the system prompt, the tools, the newest rounds) is too long by itself
            if not any("shortening it didn't" in w for w in run.agent.last_warnings):
                run.warn(f"the request still has {size} tokens: shortening it didn't bring it under compact_at = "
                         f"{limit}, so it's tried again only once the request has grown a good deal")
            self._again_at = size + limit // 2
        self._exhausted = False
        if size >= max(limit, self._again_at):
            before, self._did = self._did, self._shorten(size)
            # An empty summary is asked for once more
            self._exhausted = self._did == "summarized" or self._did == before == "empty"

    def _shorten(self, tokens: int) -> str:
        """
        Shorten this request's work (everything after the request) in place: clear the older results, or summarize when
        that's done already. Returns what it did: "summarized" (there's nothing more it can do if the request is still
        too long after that), "empty" (the model gave no summary), "cleared", or "" (nothing is old enough to shorten).
        """
        run = self._run
        messages, start = run.messages, run.start
        keep_from = self._keep_from()
        if keep_from is None:
            return ""
        reached = f"the request reached {tokens} tokens (compact_at = {run.agent.compact_at})"
        if not self._cleared:
            count = 0
            for message in messages[start + 1:keep_from]:
                for result in message.tool_results:
                    if result.content != CLEARED and (len(result.content) > len(CLEARED) or result.images):
                        result.content = CLEARED
                        result.images = []
                        count += 1
            if count:
                rebuild_turns(messages)
                run.warn(f"{reached}: cleared {count} older tool results")
                self._cleared = True
                return "cleared"
        older = messages[:keep_from]
        summary = self._summary(older) if run.agent.compact_llm is None else self._summary_by_compact_llm(older)
        if not summary:
            return "empty"
        request = messages[start]
        messages[start] = Message(role="user", images=request.images, content=(
            f"{request.content}\n\n## Your work on this so far (summarized to keep the conversation short)\n\n{summary}"))
        del messages[start + 1:keep_from]
        rebuild_turns(messages)
        run.warn(f"{reached}: summarized the work so far")
        self._cleared = False
        return "summarized"

    def _keep_from(self) -> int | None:
        """
        Where the rounds kept as they are begin: the last KEEP_ROUNDS, or fewer when they alone would take more
        than half of compact_at (an agent that reads a dozen files a round fills it in three rounds, and keeping
        them whole would leave nothing to shorten). The last round is always kept. None when nothing is older.
        """
        messages = self._run.messages
        rounds = [i for i in range(self._run.start + 1, len(messages)) if messages[i].role == "assistant"]
        if len(rounds) < 2:
            return None
        most = (self._run.agent.compact_at or 0) * CHARS_PER_TOKEN // 2
        keep = rounds[-1]
        size = sum(_message_chars(m) for m in messages[keep:])
        for begin in reversed(rounds[-KEEP_ROUNDS:-1]):
            more = sum(_message_chars(m) for m in messages[begin:keep])
            if most and size + more > most:
                break
            size, keep = size + more, begin
        return keep if keep > rounds[0] else None

    def _summary(self, messages: list[Message]) -> str:
        """The work so far, summarized by the agent's own model, which has most of it in its prompt cache."""
        run, agent, guard = self._run, self._run.agent, self._run.guard
        history = [*messages, Message(role="user", content=SUMMARY_REQUEST)]
        guard.check()
        guard.touch("compaction")
        options = supported(agent.llm.chat, timeout=guard.time_left(), cancel=guard.cancel)
        response = guard.run(lambda: agent.llm.chat(history, system=system_for(agent.llm, run.system),
                                                    tools=run.tool_specs or None, **options))
        guard.touch("processing")
        dollars = agent._record_call_cost(agent.llm, response)
        run.emit({"event": "turn_done", "turn": len(agent.last_turns), "max": run.max_turns, "elapsed": 0,
                  "input_tokens": None, "output_tokens": response.output_tokens, "context": run.context,
                  "cost": dollars, "text": None, "tools": []})
        return response.text.strip()

    def _summary_by_compact_llm(self, messages: list[Message]) -> str:
        """The work so far, summarized by compact_llm from a plain-text transcript (any model can read it)."""
        agent, guard = self._run.agent, self._run.guard
        compact_llm = agent.compact_llm
        assert compact_llm is not None
        question = Message(role="user", content=f"{SUMMARY_REQUEST}\n\n{_transcript(messages)}")
        guard.touch("compaction")
        options = supported(compact_llm.chat, timeout=guard.time_left(), cancel=guard.cancel)
        try:
            response = guard.run(lambda: compact_llm.chat([question], **options))
        finally:
            guard.touch("processing")
        dollars = agent._record_call_cost(compact_llm, response)
        if dollars and agent.on_event:
            agent.on_event({"event": "turn_done", "turn": len(agent.last_turns), "max": 0, "elapsed": 0,
                            "input_tokens": response.input_tokens, "output_tokens": response.output_tokens,
                            "cost": dollars, "text": None, "tools": []})
        return response.text.strip()


def _message_chars(message: Message) -> int:
    """About how much of the prompt a message takes, in characters."""
    size = len(message.content or "")
    size += sum(len(call.raw_arguments or "") or len(str(call.arguments or "")) for call in message.tool_calls)
    size += sum(len(result.content or "") for result in message.tool_results)
    return size


def _transcript(messages: list[Message]) -> str:
    parts = []
    for message in messages:
        if message.role == "user":
            parts.append(f"### Request or feedback\n{message.content}")
        elif message.role == "assistant":
            calls = "".join(f"\n[called {c.name}({clip_result(json.dumps(c.arguments), 400)})]" for c in message.tool_calls)
            parts.append(f"### You\n{message.content}{calls}")
        else:
            parts += [f"### Result of {r.name}\n{clip_result(r.content, SUMMARY_RESULT_CHARS)}" for r in message.tool_results]
    return "\n\n".join(parts)
