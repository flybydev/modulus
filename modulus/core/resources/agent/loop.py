# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The agent's loop: ask the model, run the tools it calls, and ask again with their results, until it answers or has to answer
without tools (its rounds or its budget are used up, or it goes round in circles). `_work` has the steps in order, and each
is in a module of its own: rounds.py, model_call.py, tool_calls.py, compaction.py and checkpoint.py. What they share about
the request is in run.py, and what can end it from outside (a stop, a stall, a time limit) in stopping.py.
"""

from typing import TYPE_CHECKING

from modulus.core.hooks import MAX_STOP_CONTINUES
from modulus.core.resources.agent import structured
from modulus.core.resources.agent.budget import Budget, used_up
from modulus.core.resources.agent.checkpoint import save_checkpoint
from modulus.core.resources.agent.compaction import Compaction
from modulus.core.resources.agent.deferred import CALL_SPEC
from modulus.core.resources.agent.model_call import reply_to
from modulus.core.resources.agent.rounds import Rounds
from modulus.core.resources.agent.run import AgentRun
from modulus.core.resources.agent.tool_calls import REPEAT_STOP, ToolCalls
from modulus.core.resources.agent.with_results import give_again
from modulus.core.resources.llm.messages import LLMResponse, Message
from modulus.core.resources.tool import ToolSpec, with_purpose

if TYPE_CHECKING:
    from modulus.core.resources.agent.agent import Agent

# Why an agent had to answer before it was finished with its tools (Agent.last_cut_short), in words
CUT_SHORT = {"rounds": "it reached its limit of rounds of tool calls", "budget": "its budget was used up",
             "repeats": "it kept making the same tool call with the same result"}


def answer(agent: "Agent", messages: list[Message], system: str | None, start: int) -> tuple[str, bool]:
    """
    Answer the request at `start` in these messages, which grow with the work on it. Returns the reply and whether the model
    actually answered.
    """
    tool_specs = _tools_to_send(agent, messages)
    agent.last_cut_short = None
    run = AgentRun(agent, messages, system, start, tool_specs, Rounds(agent._round_limit()))
    # Images the person attached that this model can't take are left out of what it's sent (see
    # LLM.without_unsupported_images): say so where the person sees it, instead of only on stderr
    accepts = getattr(agent.llm, "accepts_images", None)
    if agent.last_images and callable(accepts) and not accepts():
        run.warn(f"{agent.llm.get_model()} can't take images, so the {len(agent.last_images)} attached image(s) were "
                 "left out: use a profile whose model reads images")
    with run.guard.watching():
        answered = _work(run)
    if agent.depth == 0 and agent.last_cut_short is None:
        agent.budget.finished(agent.name)
    return answered


def _tools_to_send(agent: "Agent", messages: list[Message]) -> list[ToolSpec]:
    """The tools the model is told of. The agent adds the deferred ones to this list when the model loads them."""
    specs = [with_purpose(tool.spec()) for name, tool in agent.tools.items() if name not in agent.deferred]
    agent._loaded, agent._tool_specs = [], specs
    if agent.deferred and agent.tools_fixed:
        specs.append(with_purpose(CALL_SPEC))
    # A kept conversation already loaded some tools in earlier rounds: send them again.
    for message in messages:
        for call in message.tool_calls:
            # A call whose JSON was invalid has no arguments
            names = call.arguments.get("names") if isinstance(call.arguments, dict) else None
            if call.name == "load_tools" and isinstance(names, list):
                agent.load_tools([n for n in names if isinstance(n, str)])
    return specs


def _work(run: AgentRun) -> tuple[str, bool]:
    agent = run.agent
    # Nothing left to spend before it starts (the flow, or the agent that handed it this task, used it up)
    if (spent := used_up(agent)) is not None:
        agent.last_cut_short = "budget"
        if agent.depth == 0:         # what a helper left is for the agent that called it, which is told
            agent.budget.cut_short(agent.name, started=False)
        return (f"[{agent.name} didn't start: the {spent.what} of {spent.amount(spent.limit)} is used up "
                f"({spent.amount(spent.spent)} spent)]"), False

    tools, compaction, answers = ToolCalls(run), Compaction(run), Answers(run)
    broke = None
    while run.rounds.take(run):
        response = _next_reply(run)
        if response is None:
            continue
        if not response.tool_calls:
            if (final := answers.take(response.text)) is not None:
                return final
            continue
        tools.do(response.tool_calls)
        if tools.stuck:
            run.warn(f"stopped calling tools: it made the same {tools.stuck} call {REPEAT_STOP} times with the same result")
            break
        if (broke := used_up(agent)) is not None:
            if agent.depth == 0:
                agent.budget.cut_short(agent.name)
            run.warn(f"stopped calling tools: spent {broke.amount(broke.spent)} of its {broke.amount(broke.limit)} "
                     f"{broke.what} ({broke.setting})")
            break
        compaction.after(response)
        save_checkpoint(agent, run.messages, run.start, run.system)
    return _answer_without_tools(run, tools.stuck, broke)


def _next_reply(run: AgentRun) -> LLMResponse | None:
    """The model's reply to the conversation so far, added to it. None when the person cut it off with a message."""
    agent, messages = run.agent, run.messages
    # Other sessions' questions go last (reply_to), because the end of a long result is never cut. The person's own
    # message goes first, and so does the request when it's given again
    newest, run.unsent = run.unsent if messages[-1].role == "tool" else [], []
    response = reply_to(run, newest)
    if response is None:
        # Told with results that the interrupted call got (after a person's message, it goes on whole)
        if agent._restate == "told" and messages[-2].role == "tool":
            give_again(messages, run.start)
        return None
    if response.compacted is not None:      # it replied to a summary of them
        run.questions.take_back()
    elif response.replied and (notes := run.questions.read()):
        run.emit({"event": "interject", "text": notes})
    messages.append(response.to_message())
    if response.compacted is not None:
        agent._restate = "due"
    elif agent._restate == "told":
        agent._restate = ""
    return response


class Answers:
    """Decides whether a reply without tool calls ends the request, and remembers how often it was sent back."""

    def __init__(self, run: AgentRun):
        self._run = run
        self._continued = 0         # by a stop hook
        self._corrections = 0

    def take(self, text: str) -> tuple[str, bool] | None:
        """
        What `answer` returns, or None when the model has to go on: the person said something, a stop hook asks for more, or
        the answer doesn't match the output schema. What it goes on with is in the conversation then.
        """
        run, agent = self._run, self._run.agent
        if run.interject():
            return None
        if agent.hooks is not None and self._continued < MAX_STOP_CONTINUES:
            ended = agent._run_hooks("stop", {"reply": text})
            asked = [o for o in (ended.outcomes if ended else []) if o.decision == "continue"]
            if asked:
                self._continued += 1
                run.messages.append(Message(role="user", content=asked[0].reason))
                return None
        if not agent.output_schema:
            return text, bool(text)
        value, problem = structured.parse_answer(text, agent.output_schema)
        if problem is None:
            return structured.as_text(value), True
        if self._corrections >= structured.RETRIES:
            raise structured.StructuredOutputError(
                f"{agent.name}'s answer didn't match its output schema after {self._corrections} corrections: {problem}")
        self._corrections += 1
        run.warn(f"{agent.name}'s answer doesn't match its output schema ({problem}): asking again")
        run.messages.append(Message(role="user", content=structured.correction(problem)))
        return None


def _answer_without_tools(run: AgentRun, stuck: str | None, broke: Budget | None) -> tuple[str, bool]:
    """
    One last reply: `stuck` in the same call of this tool, over this budget, or out of rounds. Tools stay defined (providers
    require it when history contains tool calls), but the model is told to stop calling them, and further calls are ignored.
    """
    agent = run.agent
    run.questions.take_back()
    if stuck:
        agent.last_cut_short = "repeats"
        ask = (f"You have made the same {stuck} call {REPEAT_STOP} times with the same result, so tools are "
               "switched off. Answer now with what you have, and say plainly what didn't work and why.")
    elif broke is not None:
        agent.last_cut_short = "budget"
        ask = (f"The {broke.what} for this request ({broke.amount(broke.limit)}) is used up, so tools are switched off. Answer "
               "now: say what you finished, what's left to do, and how to carry on.")
    else:
        agent.last_cut_short = "rounds" if run.rounds.used else None
        ask = ("You have reached the tool call limit. Do not call any more tools; "
               "answer now using the information you have, and say what is still open or wasn't checked.")
    run.messages.append(Message(role="user", content=ask))
    while (response := reply_to(run, [])) is None:
        pass        # the person's message is in: once more
    agent.last_turns[-1]["text"] = ""    # it's the answer, also when it came with tool calls
    if not response.text:
        if stuck:
            return f"[{agent.name} stopped: it kept making the same {stuck} call]", False
        if broke is not None:
            return (f"[{agent.name} stopped: its {broke.what} of {broke.amount(broke.limit)} is used up "
                    f"({broke.amount(broke.spent)} spent)]"), False
        return f"[{agent.name} stopped after {run.rounds.limit} rounds of tool calls without answering]", False
    if not agent.output_schema:
        return response.text, True
    # No rounds left to correct it: a matching answer is used, anything else fails the step
    value, problem = structured.parse_answer(response.text, agent.output_schema)
    if problem is not None:
        raise structured.StructuredOutputError(f"{agent.name}'s last answer didn't match its output schema: {problem}")
    return structured.as_text(value), True
