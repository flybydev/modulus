# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Keeping long requests and conversations within bounds: compact_at, context functions and tool_result_chars."""
from modulus.core.resources.agent import CLEARED, Agent
from modulus.core.resources.memory import LocalConversationMemory
from modulus.core.resources.tool import Function
from tests.support.fakes import PRICE, ScriptedLLM, look


class Growing(ScriptedLLM):
    """Each call's prompt is 1000 tokens per message in it, so the request grows as tools run."""

    def chat(self, messages, system=None, tools=None, on_delta=None):
        response = super().chat(messages, system, tools, on_delta)
        response.input_tokens = 1000 * len(messages)
        return response


def agent(*replies, compact_at=8000):
    return Agent("a", Growing(*replies), tools={"look": Function("look", lambda n: f"result {n} " + "x" * 500)},
                 max_iter=20, compact_at=compact_at)


def test_old_tool_results_are_cleared_first_then_the_work_is_summarized():
    a = agent(*[look(n) for n in range(8)], "Summary: looked at 0 to 5", look(8), "done")
    assert a.message("investigate") == "done"
    warnings = " ".join(a.last_warnings)
    assert "cleared" in warnings and "summarized the work so far" in warnings
    # The summary was asked for with the work so far, and replaced it in the request
    summary_call = next(m for m in a.llm.messages if "will be shortened" in m[-1].content)
    assert any(CLEARED in r.content for m in summary_call for r in m.tool_results)
    last = a.llm.messages[-1]
    assert last[0].content.startswith("investigate") and "Summary: looked at 0 to 5" in last[0].content
    # What's left starts with a model turn whose tool calls still have their results
    assert last[1].role == "assistant" and last[1].tool_calls and last[2].role == "tool"
    assert len(last) < 10


def test_without_compact_at_nothing_is_shortened():
    a = agent(*[look(n) for n in range(8)], "done", compact_at=None)
    assert a.message("investigate") == "done"
    assert not a.last_warnings
    assert not any(CLEARED in r.content for m in a.llm.messages[-1] for r in m.tool_results)


class Sized(ScriptedLLM):
    """Each call reports the next of `sizes` as its prompt's tokens, whatever the messages hold."""

    def __init__(self, sizes, *responses):
        super().__init__(*responses)
        self.sizes = iter(sizes)

    def chat(self, messages, system=None, tools=None, on_delta=None):
        response = super().chat(messages, system, tools, on_delta)
        response.input_tokens = next(self.sizes)
        return response


def sized_agent(sizes):
    a = Agent("a", Sized(sizes, *[look(n) for n in range(len(sizes) - 1)], "done"), max_iter=30, compact_at=8000,
              tools={"look": Function("look", lambda n: f"result {n} " + "x" * 500)})
    a.compact_llm = ScriptedLLM(*["a summary"] * len(sizes))
    return a


def test_a_model_that_manages_its_own_context_is_left_to_it():
    a = sized_agent([9000 + 1000 * n for n in range(12)])
    a.llm.manages_context = True
    assert a.message("investigate") == "done"
    assert not a.last_warnings and not a.compact_llm.messages
    assert not any(CLEARED in r.content for m in a.llm.messages[-1] for r in m.tool_results)
    assert a.context_report()["compact_at"] is None


def test_a_fallback_that_does_not_manage_its_context_is_compacted():
    class Down(ScriptedLLM):
        manages_context = True

        def chat(self, *args, **kwargs):
            raise ConnectionError("overloaded")
    a = sized_agent([9000] * 8)
    fallback, a.llm = a.llm, Down()
    a.llm.fallback = fallback
    assert a.message("investigate") == "done"
    assert any("cleared" in w for w in a.last_warnings)


def test_a_summary_that_comes_back_empty_is_asked_for_only_once_more():
    a = sized_agent([9000] * 16)
    a.compact_llm = ScriptedLLM(*[""] * 16)
    assert a.message("investigate") == "done"
    assert len(a.compact_llm.messages) == 2


def test_compaction_that_does_not_help_is_tried_again_only_once_the_request_has_grown_or_was_short_again():
    # Cleared, summarized and still 9000: held until 13000 (half of compact_at more), then tried again
    grown = sized_agent([9000] * 8 + [12_900] * 3 + [13_000] * 6)
    grown.message("investigate")
    assert len(grown.compact_llm.messages) == 2
    assert len([w for w in grown.last_warnings if "didn't bring it under" in w]) == 1
    # Under compact_at in between: the next time over it is an ordinary one
    short = sized_agent([9000] * 8 + [5000] * 3 + [9000] * 6)
    short.message("investigate")
    assert len(short.compact_llm.messages) == 2


def test_a_context_function_joins_the_prompt_and_a_failing_one_only_warns():
    a = Agent("a", ScriptedLLM("ok", "ok"), context=lambda: "Workspace: /repo, branch main")
    a.message("hi")
    assert "Workspace: /repo, branch main" in a.llm.systems[0]

    def broken():
        raise OSError("git isn't installed")
    a.context = broken
    assert a.message("hi") == "ok"
    assert any("git isn't installed" in w for w in a.last_warnings)


def test_a_turn_context_joins_each_new_message_so_the_system_prompt_stays_the_same():
    state = {"n": 0}

    def now():
        state["n"] += 1
        return f"2 files changed (look {state['n']})"
    memory = LocalConversationMemory("chat")
    a = Agent("a", ScriptedLLM("one", "two"), context=lambda: "Workspace: /repo", turn_context=now,
              memories=[memory], today=False)
    a.message("first", session_id="s")
    a.message("second", session_id="s")
    # Same system prompt both times: the provider's cache of the conversation still applies
    assert a.llm.systems[0] == a.llm.systems[1] and "files changed" not in a.llm.systems[0]
    first, second = a.llm.messages
    assert first[-1].content == "first\n\n2 files changed (look 1)"
    assert second[-1].content == "second\n\n2 files changed (look 2)"
    # The conversation remembers what was asked, not the state of the files then
    assert second[0].content == "first"
    assert [t.user for t in memory.history("s", "a")] == ["first", "second"]


def test_conversation_memory_keeps_as_much_of_tool_results_as_it_is_told():
    memory = LocalConversationMemory("s", tool_result_chars=2000)
    tool = Function("look", lambda n: "y" * 1500)
    a = Agent("a", ScriptedLLM(look(1), "first", "second"), tools={"look": tool}, memories=[memory])
    a.message("one", session_id="s")
    assert len(memory.history("s", "a")[0].tools[0]["result"]) == 1500


def test_a_shared_conversation_is_one_history_for_every_agent():
    memory = LocalConversationMemory("s", shared=True)
    first = Agent("quick", ScriptedLLM("did the quick fix"), memories=[memory])
    second = Agent("lead", ScriptedLLM("carried on"), memories=[memory])
    first.message("fix the typo", session_id="s")
    second.message("now add a test", session_id="s")
    contents = [m.content for m in second.llm.messages[0]]
    assert contents[:2] == ["fix the typo\n\n(answered by quick)", "did the quick fix"]


def test_a_step_sent_back_round_a_loop_carries_on_its_conversation_and_moves_to_the_stronger_model():
    """keep_context and escalate_after on the node, escalate_llm on the agent: a stuck round moves up a tier."""
    from modulus.core.models import FlowConfig, StepConfig
    from modulus.core.models.flow import ConditionConfig, EdgeConfig
    from modulus.core.resources.flow import Flow

    llm = ScriptedLLM(look(1), "first try", "second try")
    strong = ScriptedLLM("try 3, by the strong model", "try 4, still the strong model")
    versions = iter(["ctx v1", "ctx v2", "ctx v3", "ctx v4"])   # what the context function says changes each time it's asked
    lead = Agent("lead", llm, tools={"look": Function("look", lambda n: f"contents of {n}")}, context=lambda: next(versions),
                 escalate_llm=strong)
    checks = iter(['{"passed": false, "why": "test_x fails"}', '{"passed": false}', '{"passed": false}', '{"passed": true}'])
    config = FlowConfig("f", start=["lead"], max_rounds=5, steps={
        "lead": StepConfig("lead", agent="lead", next=["check"], params={"keep_context": True, "escalate_after": 2}),
        "check": StepConfig("check", type="function", params={"function": "x"},
                            next=[EdgeConfig("lead", condition=ConditionConfig(json="passed", value=False)),
                                  EdgeConfig("@exit", condition=ConditionConfig(json="passed", value=True))]),
    })
    flow = Flow(config, {"lead": lead})
    flow._run_node = lambda step, *a, **k: next(checks)   # the check, without a function file
    events = []
    flow.run("fix the bug", on_event=events.append)
    told = [e for e in events if e["event"] == "warning"]
    assert [(e["round"], "(sent back 2 times)" in e["text"]) for e in told if e["step"] == "lead"] == [(3, True), (4, True)]
    second = llm.messages[-1]
    # Round 2: round 1 as it was (the request, the tool call and its result, the answer), then only the feedback
    assert second[0].content == "fix the bug" and second[2].tool_results[0].content == "contents of 1"
    assert second[3].content == "first try" and second[4].content.startswith("## From check") and "test_x fails" in second[4].content
    assert llm.systems[-1] == llm.systems[0] and "ctx v1" in llm.systems[-1]   # same system prompt: the cache still matches
    # Rounds 1 (two calls) and 2; from round 3, the strong one, with the same conversation
    assert len(llm.messages) == 3 and len(strong.messages) == 2
    contents = [m.content for m in strong.messages[0]]
    assert contents[0] == "fix the bug" and "first try" in contents and "second try" in contents


def test_a_cheaper_model_writes_the_summary_from_a_plain_transcript():
    summarizer = ScriptedLLM("Summary by the cheap model")
    a = agent(*[look(n) for n in range(8)], look(8), "done")
    a.compact_llm = summarizer
    assert a.message("investigate") == "done"
    assert "Summary by the cheap model" in a.llm.messages[-1][0].content
    # It got one plain message: the request to summarize, then the work as text (no tool calls to read)
    sent = summarizer.messages[0]
    assert len(sent) == 1 and "will be shortened" in sent[0].content and "[called look(" in sent[0].content
    assert not any("will be shortened" in m[-1].content for m in a.llm.messages)


def test_a_summary_is_paid_for_and_reported_whichever_model_writes_it():
    for by in ("itself", "compact_llm"):
        summarizer = Growing("a summary")
        # The request reaches compact_at on the fifth call (older results are cleared), and still does on the sixth
        a = agent(*[look(n) for n in range(6)], *(["a summary"] if by == "itself" else []), look(6), "done")
        if by == "compact_llm":
            a.compact_llm = summarizer
        a.llm.price = summarizer.price = PRICE
        events = []
        a.on_event = events.append
        assert a.message("investigate") == "done"
        assert any("summarized the work so far" in w for w in a.last_warnings), by
        calls = [*a.llm.messages, *summarizer.messages]
        done = [e for e in events if e["event"] == "turn_done"]
        # Every call is reported, the summary's among them, and what they cost adds up to what the request spent
        assert len(done) == len(calls) == len(a.last_turns) + 1, by
        paid = sum(1000 * len(messages) * PRICE["input"] / 1_000_000 for messages in calls)
        assert abs(a.last_cost - paid) < 1e-9 and abs(sum(e["cost"] for e in done) - paid) < 1e-9, by


def test_a_summary_gets_the_time_the_request_has_left():
    class Timed(Growing):
        def __init__(self, *responses):
            super().__init__(*responses)
            self.summary_timeouts = []

        def chat(self, messages, system=None, tools=None, on_delta=None, timeout=None):
            if "will be shortened" in messages[-1].content:
                self.summary_timeouts.append(timeout)
            return super().chat(messages, system, tools, on_delta)

    for by in ("itself", "compact_llm"):
        a = agent()
        summary = ["a summary"] if by == "itself" else []
        a.llm = Timed(*[look(n) for n in range(6)], *summary, look(6), "done")
        summarizer = a.llm
        if by == "compact_llm":
            summarizer = a.compact_llm = Timed("a summary")
        assert a.message("investigate", timeout=60) == "done"
        assert len(summarizer.summary_timeouts) == 1 and 0 < (summarizer.summary_timeouts[0] or 0) <= 60, by


def test_a_request_that_nearly_fills_the_models_context_warns_once():
    def warnings(sizes):
        a = sized_agent(sizes)
        a.compact_at = None
        a.llm.context_window = lambda: 10_000
        assert a.message("investigate") == "done"
        return a.last_warnings

    assert warnings([5000, 7999]) == []
    [warning] = warnings([5000, 8000, 9000])
    assert "fills 80% of the model's context" in warning and "num_ctx = 10000" in warning


def test_a_persisted_conversation_survives_a_restart(tmp_path):
    import time as clock

    from modulus.core.resources.memory import Turn

    first = LocalConversationMemory("s", shared=True, path=str(tmp_path / "conv"))
    first.append("chat-1", "lead", Turn("fix the typo", "fixed it", [], clock.time()))
    again = LocalConversationMemory("s", shared=True, path=str(tmp_path / "conv"))      # after a restart
    assert [t.user for t in again.history("chat-1", "quick")] == ["fix the typo"]
    again.append("chat-1", "quick", Turn("and the test", "added", [], clock.time()))
    assert [t.user for t in LocalConversationMemory("s", shared=True, path=str(tmp_path / "conv"))
            .history("chat-1", "x")] == ["fix the typo", "and the test"]

    idle = LocalConversationMemory("s", ttl_minutes=1, shared=True, path=str(tmp_path / "old"))
    idle.append("chat-2", "lead", Turn("long ago", "yes", [], clock.time() - 3600))
    assert LocalConversationMemory("s", ttl_minutes=1, shared=True, path=str(tmp_path / "old")).history("chat-2", "x") == []

    again.clear("chat-1")
    assert not list((tmp_path / "conv").glob("*.json"))


def test_a_conversation_is_replayed_up_to_its_history_budget():
    memory = LocalConversationMemory("chat", max_history_chars=250)
    for n in range(5):
        memory.append("s", "a", __import__("modulus.core.resources.memory", fromlist=["Turn"]).Turn(f"question {n} " + "x" * 50, f"answer {n} " + "y" * 50, [], 0.0 + n))
    kept = memory.history("s", "a")
    # Only the newest turns that fit, oldest first
    assert [t.user.split()[1] for t in kept] == ["3", "4"]
    # Even one turn larger than the budget is kept, so a follow-up always has the last exchange
    tight = LocalConversationMemory("chat", max_history_chars=10)
    tight.append("s", "a", kept[-1])
    assert len(tight.history("s", "a")) == 1


def test_an_agent_reports_what_fills_its_context():
    from modulus.core.resources.memory.memory import Turn

    def look(path: str) -> str:
        """Read a file."""
        return path

    memory = LocalConversationMemory("chat")
    memory.append("s", "a", Turn("fix it " * 200, "done " * 100, [], 1.0))
    agent = Agent("a", ScriptedLLM("ok"), "You fix code. " * 100, tools={"look": Function("look", look)},
                  memories=[memory], compact_at=60000)
    report = agent.context_report("s")
    assert report["system"] >= 300 and report["tools"] > 10 and report["history"] >= 400
    assert report["tool_count"] == 1 and report["compact_at"] == 60000
    assert agent.context_report("other")["history"] == 0


def test_rounds_too_big_to_keep_whole_are_cleared_too():
    """A dozen file reads a round fills compact_at in three rounds: those can't all be kept as they are."""
    a = Agent("a", Growing(*[look(n) for n in range(5)], "done"),
              tools={"look": Function("look", lambda n: f"result {n} " + "x" * 20_000)}, max_iter=20, compact_at=8000)
    assert a.message("read everything") == "done"
    assert any("cleared" in w for w in a.last_warnings)
    last = a.llm.messages[-1]
    results = [r for m in last for r in m.tool_results]
    # Only the newest round's result is kept whole; the round before it, within the last three, was cleared
    assert results[-1].content.startswith("result 4") and results[-2].content == CLEARED

