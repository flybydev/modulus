# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
One conversation in the `modulus` chat, whoever answers: what the person was told by one agent is known to the next one
who gets their message ("do all 3"), with an API model and with Claude Code, which carries on sessions of its own.
Scripted models, and the stand-in `claude` of test_claude_code.py.
"""
import threading
import time

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from modulus.core.models.flow import FlowConfig, StepConfig
from modulus.core.resources.agent import Agent
from modulus.core.resources.agent.loop import Stopped, _check_tool_call_results, _replay
from modulus.core.resources.attachments import with_images
from modulus.core.resources.flow import Flow, FlowError
from modulus.core.resources.llm.anthropic_llm import AnthropicLLM
from modulus.core.resources.llm.claude_code_llm import ClaudeCodeLLM
from modulus.core.resources.llm.messages import Image, LLMResponse, ToolCall
from modulus.core.resources.llm.openai_llm import OpenAILLM
from modulus.core.resources.memory import LocalConversationMemory, Turn, conversation
from modulus.core.resources.memory.conversation import COMPACTED
from modulus.core.runs import RunStore
from tests.fakes import ScriptedLLM, tool_call
from tests.test_claude_code import _resumed, fake_claude  # noqa: F401
from tests.test_escalation import REPORT, _home, _scripted, _worker, working_flow  # noqa: F401
from tests.test_merge_gate import Scripted

LIST = "Three things are left:\n1. rename the parser\n2. cache the index\n3. document the flags"
ITEMS = ("rename the parser", "cache the index", "document the flags")
# As in a profile with one strong model: the coder's lead and the coordinator run the same one
MODELS = {"modulus": "claude-sonnet-5-5", "code": "claude-opus-5-6", "coordinator": "claude-opus-5-6"}


def call(name, **arguments):
    return {"name": name, "arguments": arguments}


class Api:
    """Runs a request with scripted models, and returns all that each agent's first call was given."""

    def __init__(self, script, agents):
        self.script, self.agents = script, agents

    def say(self, text, **steps):
        flow = self.script()
        for name, replies in steps.items():
            self.agents[name].llm = self.agents[name].escalate_llm = ScriptedLLM(*[
                LLMResponse(text="", tool_calls=[ToolCall(f"c{n}", r["name"], r["arguments"])])
                if isinstance(r, dict) else r for n, r in enumerate(replies)])
        flow.run(text, session_id="s")
        return {name: _text(self.agents[name].llm.messages[0]) for name in steps}


def _text(messages):
    return "\n".join(part for m in messages for part in [
        m.content or "", *(str(c.arguments) for c in m.tool_calls or []), *(r.content for r in m.tool_results or [])])


class Claude:
    """The same with Claude Code: a run is given its prompt, after all that the session it resumes holds."""

    def __init__(self, script, agents, fake):
        self.script, self.agents, self.fake, self.steps = script, agents, fake, []

    def say(self, text, **steps):
        flow = self.script()
        first = len(self.steps)
        for replies in steps.values():
            self.steps.append([{"call": [r]} if isinstance(r, dict) else {"answer": r} for r in replies])
        llm, runs = self.fake(*self.steps)
        for name in steps:
            self.agents[name].llm = self.agents[name].escalate_llm = ClaudeCodeLLM(llm.provider, MODELS[name])
        flow.run(text, session_id="s")
        held, given_to = {}, []
        for run, script in zip(runs(), self.steps, strict=True):
            given_to.append(f"{held.get(_resumed(run), '')}\n{run['prompt']}")
            held[run["session"]] = f"{given_to[-1]}\n{script}\n{run['results']}"
        return dict(zip(steps, given_to[first:], strict=True))


@pytest.fixture(params=["api", "claude_code"])
def chat(request, working_flow):  # noqa: F811
    script, agents = working_flow
    return Api(script, agents) if request.param == "api" else Claude(script, agents, request.getfixturevalue("fake_claude"))


def knows(given_to, items=ITEMS):
    return all(item in given_to for item in items)


def _handed_to(who, task="Do the three things just listed"):
    return [call("escalate", to=who, task=task), "Handed over"]


def _reading(repo, count, answer):
    """An agent's work that fills 2,000 characters of the conversation for each of `count` files."""
    for n in range(count):
        (repo / f"big{n}.txt").write_text("x = 1\n" * 330)
    return [*[call("run_command", command=f"cat big{n}.txt") for n in range(count)], answer]


# ---------- "do all 3", after a change of role ----------

def test_the_coordinator_knows_what_the_first_agent_listed_after_an_escalation(chat):
    chat.say("what is left?", modulus=[LIST])
    given_to = chat.say("do all 3", modulus=_handed_to("coordinator"), coordinator=["On it"])["coordinator"]
    assert knows(given_to) and "do all 3" in given_to and "(answered by modulus)" in given_to


def test_the_coordinator_knows_it_when_the_message_goes_straight_to_it(chat):
    chat.say("migrate it", modulus=_handed_to("coordinator"), coordinator=["Started a worker"])
    with _worker():
        chat.say("@modulus what is left?", modulus=[LIST])
        assert knows(chat.say("do all 3", coordinator=["On it"])["coordinator"])


def test_the_first_agent_knows_what_the_coordinator_said_before_a_long_report(chat, repo):
    chat.say("migrate it", modulus=_handed_to("coordinator"), coordinator=["Started a worker"])
    with _worker():
        chat.say("what is left?", coordinator=[LIST])
        chat.say(REPORT, coordinator=_reading(repo, 14, "Worker b1 is done"))
        assert knows(chat.say("@modulus explain the second one", modulus=["It keeps the index"])["modulus"])


def test_the_coordinator_knows_what_the_first_agent_said_before_long_reports(chat, repo):
    chat.say("migrate it", modulus=_handed_to("coordinator"), coordinator=["Started a worker"])
    with _worker():
        chat.say("@modulus what is left?", modulus=[LIST])
        for _ in range(2):
            chat.say(REPORT, coordinator=_reading(repo, 30, "Worker b1 is done"))
        assert knows(chat.say("do all 3", coordinator=["On it"])["coordinator"])


def test_the_coordinator_doesnt_take_the_coders_session_for_the_conversation(chat, repo):
    # The coder is sent less of the conversation than the coordinator, on the same model
    chat.say("what is left?", modulus=[LIST])
    for n in range(2):
        chat.say(f"look around {n}", modulus=_reading(repo, 14, "Looked"))
    chat.say("read the notes", modulus=_handed_to("coder", "Read the notes"), code=["Nothing to change"])
    assert knows(chat.say("do the three things from before", modulus=_handed_to("coordinator"),
                          coordinator=["On it"])["coordinator"])


def test_the_first_agent_knows_what_the_coder_answered(chat):
    chat.say("what is left?", modulus=_handed_to("coder", "Find out what is left"), code=[LIST])
    given_to = chat.say("explain the second one", modulus=["It keeps the index"])["modulus"]
    # Its own note was written first, so it comes first
    assert knows(given_to) and given_to.rindex("Handed over") < given_to.rindex(ITEMS[0])


# ---------- requests that were stopped ----------

def _stopped(working_flow, tmp_path):  # noqa: F811
    """A request of the first agent, stopped after its first tool call, and its run."""
    script, agents = working_flow
    stop = threading.Event()
    flow = script()
    agents["modulus"].llm = Scripted(LLMResponse(text=LIST, tool_calls=[ToolCall("c1", "list_files", {})]),
                                     lambda: stop.set() or "never")
    record = RunStore(tmp_path / "home", "modulus").create("r1", "chat", "what is left?", "s")
    with pytest.raises(FlowError):
        flow.run("what is left?", session_id="s", cancel=stop, checkpoint=record.checkpoint("working"))
    return flow, agents, record


def test_what_was_said_before_a_stop_is_known(working_flow, tmp_path):  # noqa: F811
    _stopped(working_flow, tmp_path)
    given_to = Api(*working_flow).say("do all 3", modulus=_handed_to("coordinator"), coordinator=["On it"])
    assert knows(given_to["coordinator"]) and "[stopped by the person]" in given_to["coordinator"]


def test_a_stopped_request_that_is_carried_on_is_in_the_conversation_once(working_flow, tmp_path):  # noqa: F811
    before = time.time()
    flow, agents, record = _stopped(working_flow, tmp_path)
    memory = agents["modulus"].memories[0]
    assert [t.stopped for t in memory.history("s", "modulus")] == [True]
    agents["modulus"].llm = ScriptedLLM("That's all")
    assert flow.run("what is left?", session_id="s", checkpoint=record.checkpoint("working")).output == "That's all"
    [turn] = memory.history("s", "modulus")
    assert (turn.reply, turn.stopped) == ("That's all", False)
    assert memory.forget_since("s", before) == 1       # /undo


@pytest.mark.parametrize("how", ["stopped", "failed"])
def test_an_escalated_request_that_is_carried_on_has_one_turn_for_each_agent(working_flow, tmp_path, how):  # noqa: F811
    script, agents = working_flow
    stop = threading.Event()

    def end():
        if how == "failed":
            raise ValueError("the model broke")
        stop.set()
        return "never"
    session = {"provider": "claude_code", "session": "x", "model": "m"}
    flow = script(modulus=[LLMResponse(text=LIST, tool_calls=[ToolCall("c1", "escalate", {"to": "coordinator", "task": "All"})]),
                           LLMResponse(text="Handed over", raw=session)])
    agents["coordinator"].llm = Scripted(end)
    record = RunStore(tmp_path / "home", "modulus").create("r1", "chat", "migrate it", "s")
    picture = Image("image/png", b"png", "plan.png")
    with pytest.raises(FlowError), with_images([picture]):
        flow.run("migrate it", session_id="s", cancel=stop, checkpoint=record.checkpoint("working"))
    agents["coordinator"].llm = ScriptedLLM("Done")
    flow.run("migrate it", session_id="s", checkpoint=record.checkpoint("working"))
    turns = agents["modulus"].memories[0].history("s", "modulus")
    assert [(t.agent, t.reply, t.stopped) for t in turns] == [("modulus", "Handed over", False), ("coordinator", "Done", False)]
    # All of the turn that was answered before, not only its reply
    assert turns[0].said == LIST and turns[0].session == session and turns[0].images == [picture]


def test_what_was_said_before_a_failure_is_known_without_the_errors_secrets(working_flow, tmp_path):  # noqa: F811
    script, agents = working_flow

    def fail():
        raise ValueError("refused:\n api_key=abcdef123456 " + "x" * 2000)
    flow = script()
    agents["modulus"].llm = Scripted(LLMResponse(text=LIST, tool_calls=[ToolCall("c1", "list_files", {})]), fail)
    record = RunStore(tmp_path / "home", "modulus").create("r1", "chat", "what is left?", "s")
    with pytest.raises(FlowError):
        flow.run("what is left?", session_id="s", checkpoint=record.checkpoint("working"))
    memory = agents["modulus"].memories[0]
    [turn] = memory.history("s", "modulus")
    assert turn.stopped and [call["name"] for call in turn.tools] == ["list_files"]
    assert turn.reply.startswith("[failed: ValueError: refused: api_key=<redacted>") and len(turn.reply) < 600
    given_to = Api(script, agents).say("do all 3", modulus=_handed_to("coordinator"), coordinator=["On it"])
    assert knows(given_to["coordinator"]) and "abcdef123456" not in given_to["coordinator"]
    # Carried on, the whole turn takes its place
    agents["modulus"].llm = ScriptedLLM("That's all")
    flow.run("what is left?", session_id="s", checkpoint=record.checkpoint("working"))
    assert [t.reply for t in memory.history("s", "modulus") if t.user == "what is left?"] == ["That's all"]


def test_a_failed_step_that_the_flow_goes_on_from_leaves_no_failed_turn():
    memory = LocalConversationMemory("chat", shared=True)
    first = Agent("first", Scripted(lambda: 1 / 0), memories=[memory])  # type: ignore[arg-type]
    second = Agent("second", ScriptedLLM("Took over"), memories=[memory])  # type: ignore[arg-type]
    config = FlowConfig("f", start=["a"], steps={"a": StepConfig("a", "first", on_error="b"),
                                                 "b": StepConfig("b", "second")})
    assert Flow(config, {"first": first, "second": second}).run("go", session_id="s").output == "Took over"
    assert [(t.agent, t.stopped) for t in memory.history("s", "x")] == [("second", False)]


@pytest.mark.parametrize("how", ["failed", "crashed"])
def test_a_request_carried_on_by_a_new_process_has_the_whole_turn_of_who_had_answered(
        working_flow, tmp_path, how):  # noqa: F811
    script, agents = working_flow
    agents["modulus"].tools["explore"] = agents["code"].tools["explore"]     # it has no helpers of its own

    class Crash(BaseException):
        """Ends the process before anything is saved, as far as the flow can tell."""

    def end():
        raise ValueError("the model broke") if how == "failed" else Crash()
    flow = script(modulus=[LLMResponse(text=LIST, tool_calls=[ToolCall("c1", "explore", {"task": "Look around"})]),
                           tool_call("escalate", to="coordinator", task="All"), "Handed over"],
                  code_explore=["Nothing there"])
    agents["coordinator"].llm = Scripted(end)
    record = RunStore(tmp_path / "home", "modulus").create("r1", "chat", "migrate it", "s")
    with pytest.raises((FlowError, Crash)):
        flow.run("migrate it", session_id="s", checkpoint=record.checkpoint("working"))
    before = agents["modulus"].memories[0].history("s", "modulus")
    assert [t.agent for t in before] == (["modulus", "coordinator"] if how == "failed" else [])

    script, agents = _scripted(tmp_path / "home")
    record = RunStore(tmp_path / "home", "modulus").get("r1")
    assert record is not None
    script(coordinator=["Done"]).run("migrate it", session_id="s", checkpoint=record.checkpoint("working"))
    turns = agents["modulus"].memories[0].history("s", "modulus")
    assert [(t.agent, t.reply, t.stopped) for t in turns] == [("modulus", "Handed over", False), ("coordinator", "Done", False)]
    assert turns[0].said == LIST and [call["name"] for call in turns[0].tools] == ["explore", "escalate"]
    assert [(h["agent"], h["tool"]) for h in turns[0].helpers] == [("code_explore", "explore")]


def test_only_the_request_that_was_carried_on_replaces_its_stopped_turn():
    memory = _memory([Turn("continue", "[stopped by the person]", said=LIST, agent="code", run="r1/f/lead", stopped=True),
                      Turn("[automatic] wake-up", "noted", agent="code", run="r2/f/lead"),
                      Turn("continue", "did two", agent="code", run="r3/f/lead")], 24_000)
    # The same words as a new request leave it, and what came in between doesn't
    assert [t.reply for t in memory.history("s", "code")] == ["[stopped by the person]", "noted", "did two"]
    memory.append("s", "code", Turn("continue", "did one", agent="code", run="r1/f/lead", at=1e10 + 9))
    assert [t.reply for t in memory.history("s", "code")] == ["noted", "did two", "did one"]


def test_an_answer_that_was_stopped_halfway_is_known():
    stop = threading.Event()

    class Streaming(ScriptedLLM):
        def chat(self, messages, system=None, tools=None, on_delta=lambda *_: None):
            on_delta("text", LIST)
            stop.set()
            on_delta("text", " and")

    memory = LocalConversationMemory("chat")
    agent = Agent("a", Streaming(), memories=[memory])  # type: ignore[arg-type]
    agent.cancel = stop
    with pytest.raises(Stopped):
        agent.message("what is left?", session_id="s", save=False)
    agent.save("what is left?", "[stopped by the person]", "s", False, [], stopped=True)
    [turn] = memory.history("s", "a")
    assert knows(turn.said) and knows(_text(_replay([turn])))


def test_what_was_said_before_a_tool_call_is_known(working_flow):  # noqa: F811
    script, agents = working_flow
    flow = script()
    agents["modulus"].llm = ScriptedLLM(LLMResponse(text=LIST, tool_calls=[ToolCall("c1", "list_files", {})]),
                                        "Which of them should I do?")
    flow.run("what is left?", session_id="s")
    assert knows(Api(script, agents).say("do all 3", modulus=_handed_to("coordinator"),
                                         coordinator=["On it"])["coordinator"])


# ---------- what the memory sends ----------

def _tool(n, size):
    return {"name": "read_file", "arguments": {"path": f"f{n}"}, "result": "r" * size, "is_error": False}


def _memory(turns, limit, **kwargs):
    memory = LocalConversationMemory("chat", max_turns=100, shared=True, max_history_chars=limit, **kwargs)
    for n, turn in enumerate(turns):
        turn.at = 1e10 + n
        memory.append("s", turn.agent, turn)
    return memory


def test_each_request_repeats_what_the_last_one_was_sent_until_the_limit():
    memory = _memory([], 20_000)
    sent, shortened, repeated = [], 0, 0
    for n in range(40):
        now = _replay(memory.replayed("s", "coordinator"))
        if now[:len(sent)] == sent:
            repeated += 1
        else:
            shortened += 1
            assert len(_text(now)) <= 11_000      # room for the turns to come
        sent = now
        memory.append("s", "", Turn(f"question {n}", "a" * 500, [_tool(n, 1000)], 1e10 + n,
                                    agent="modulus" if n % 2 else "coordinator"))
    assert shortened <= 7 and repeated == 40 - shortened


def _blocks(sent):
    return [block for m in sent if not isinstance(m["content"], str) for block in m["content"]]


@pytest.mark.parametrize("convert, calls, results", [
    (AnthropicLLM._to_messages, lambda sent: [b["id"] for b in _blocks(sent) if b["type"] == "tool_use"],
     lambda sent: [b["tool_use_id"] for b in _blocks(sent) if b["type"] == "tool_result"]),
    (OpenAILLM._to_input, lambda sent: [i["call_id"] for i in sent if i.get("type") == "function_call"],
     lambda sent: [i["call_id"] for i in sent if i.get("type") == "function_call_output"]),
], ids=["anthropic", "openai"])
def test_no_call_is_sent_without_its_result_when_some_are_left_out(convert, calls, results):
    memory = _memory([Turn(f"q{n}", "a" * 200, [_tool(i, 900) for i in range(5)], agent="code") for n in range(4)], 9000)
    messages = _replay(memory.replayed("s", "modulus"))
    _check_tool_call_results(messages)
    sent = convert(messages)
    assert 0 < len(calls(sent)) < 20 and calls(sent) == results(sent)
    assert "tool calls left out" in _text(messages)


TEXT = st.integers(0, 12_000).map(lambda size: "w" * size)
TURNS = st.lists(st.builds(
    Turn, st.one_of(TEXT, TEXT.map(lambda text: f"[automatic] {text}")), TEXT,
    st.lists(st.builds(_tool, st.integers(0, 9), st.integers(0, 4000)), max_size=4),
    agent=st.sampled_from(["modulus", "coordinator", ""]), said=TEXT), min_size=1, max_size=12)


@settings(max_examples=150, deadline=None)
@given(turns=TURNS, limit=st.integers(1, 30_000), looked_at=st.sets(st.integers(0, 12)))
def test_an_agent_is_never_sent_more_than_the_limit_nor_nothing(turns, limit, looked_at):
    memory = _memory([], limit)
    for n, turn in enumerate(turns):
        turn.at = 1e10 + n
        memory.append("s", turn.agent, turn)
        if n in looked_at or n == len(turns) - 1:
            sent = memory.replayed("s", "modulus")
            assert sent and sum(map(conversation._size, sent)) <= limit
            assert sent[-1].at == turn.at       # the last turn is always there
            _check_tool_call_results(_replay(sent))


def test_an_answer_that_is_cut_says_so_and_the_last_ones_are_whole():
    turns = [Turn("old", "o" * 5000, agent="modulus"), Turn("one", "1" * 7000, agent="modulus"),
             Turn("two", "2" * 7000, agent="modulus"), *[Turn(f"[automatic] {n}", "n" * 100, [_tool(n, 9000)])
                                                         for n in range(9)]]
    sent = {t.user.split("\n")[0]: t.reply for t in _memory(turns, 60_000).replayed("s", "modulus")}
    assert sent["one"] == "1" * 7000 and sent["two"] == "2" * 7000
    assert sent["old"].endswith("[cut: 5000 characters in all]") and len(sent["old"]) == 3000


def test_compacting_keeps_the_persons_last_exchanges_and_marks_what_it_cuts():
    turns = [Turn("old", "o" * 500, agent="modulus"), Turn("what is left?", LIST, agent="modulus"),
             Turn("fine", "ok", agent="modulus"),
             *[Turn(f"[automatic] {n}", "noted", agent="coordinator") for n in range(9)]]
    memory = _memory(turns, 24_000)
    assert memory.compact("s") == 8
    sent = memory.replayed("s", "coordinator")
    assert sent[0].user == COMPACTED and "[cut: 500 characters in all]" in sent[0].reply
    assert "modulus: ooo" in sent[0].reply and knows(sent[1].reply)
    # Again and again: it stays small, with the newest
    for n in range(200):
        memory.append("s", "coordinator", Turn(f"[automatic] later {n}", "noted " * 40, at=1e10 + 50 + n))
        memory.compact("s")
    summary = memory.history("s", "coordinator")[0].reply
    assert len(summary) <= 8100 and "later 197" in summary


def test_undo_after_compacting_leaves_the_summary():
    # The person's exchanges stay although a wake-up between them and the end is summarized
    memory = _memory([Turn("old", "done"), Turn("one", "1"), Turn("two", "2"),
                      *[Turn(f"[automatic] {n}", "noted") for n in range(3)]], 24_000)
    assert memory.compact("s") == 2
    memory.forget_since("s", 1e10 + 0.5)
    [summary] = memory.history("s", "x")
    assert summary.user == COMPACTED and "old" in summary.reply


def test_turns_an_older_modulus_saved_are_still_read(tmp_path):
    memory = _memory([Turn("q", "a", session={"provider": "claude_code", "session": "x", "model": "m"})], 1000,
                     path=str(tmp_path / "chat"))
    [file] = (tmp_path / "chat").glob("*.json")
    assert '"agent"' not in file.read_text()
    again = LocalConversationMemory("chat", shared=True, path=str(tmp_path / "chat"))
    [turn] = again.replayed("s", "modulus")
    assert (turn.user, turn.agent, turn.session) == ("q", "", memory.replayed("s", "modulus")[0].session)
