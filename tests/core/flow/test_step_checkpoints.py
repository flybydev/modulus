# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Checkpoints inside a step: a crashed agent request resumes at the round it reached, without paying twice."""
import json
import threading

import pytest

from modulus.core.models.flow import FlowConfig, StepConfig
from modulus.core.parser import TomlParser
from modulus.core.resources.agent import Agent, current_request
from modulus.core.resources.agent import checkpoint as agent_checkpoint
from modulus.core.resources.flow import Flow, FlowError
from modulus.core.resources.human import steering
from modulus.core.resources.llm.messages import (
    Image,
    Message,
    ToolCall,
    ToolResult,
    message_from_dict,
    message_to_dict,
)
from modulus.core.resources.memory import LocalConversationMemory
from modulus.core.resources.tool import Function
from modulus.core.runs import Checkpoint, RunStore
from tests.support.fakes import PricedLLM, tool_call
from tests.support.projects import agents, node_functions


class Record:
    def __init__(self):
        self.data = {}

    def get(self, section, key):
        return self.data.get(section, {}).get(key)

    def put(self, section, key, state):
        self.data.setdefault(section, {})[key] = state


class Crash(Exception):
    pass


class CrashingLLM(PricedLLM):
    """Raises on the call after `crash_after` successful ones."""

    def __init__(self, *responses, crash_after):
        super().__init__(*responses)
        self.crash_after = crash_after
        self.calls = 0

    def chat(self, *args, **kwargs):
        if self.calls == self.crash_after:
            raise Crash("boom")
        self.calls += 1
        return super().chat(*args, **kwargs)


def make(llm, ran):
    def look():
        ran.append(1)
        return "seen"
    return Agent("a", llm, tools={"look": Function("look", look)}, max_iter=10)


def test_a_finished_run_gives_its_answer_again_without_running():
    checkpoint = Checkpoint(Record(), "flow")
    both = FlowConfig("f", steps={"a": StepConfig("a", "a"), "b": StepConfig("b", "b")})
    first = Flow(both, agents(a=["A"], b=["B"])).run("go", checkpoint=checkpoint)
    team = agents(a=["again"], b=["again"])
    second = Flow(both, team).run("go", checkpoint=checkpoint)
    assert second.output == first.output == "## a\n\nA\n\n## b\n\nB" and len(second.trace) == 2
    assert not team["a"].llm.messages and not team["b"].llm.messages


def test_a_run_stopped_between_two_steps_keeps_what_its_agents_answered():
    team, cancel = agents(a=["A"], b=["never"]), threading.Event()
    team["a"].memories = [LocalConversationMemory("chat")]
    flow = Flow(FlowConfig("f", steps={"a": StepConfig("a", "a", next=["b"]), "b": StepConfig("b", "b")}), team)
    with pytest.raises(FlowError, match="Stopped before step 'b'"):
        flow.run("go", session_id="s", cancel=cancel, on_event=lambda e: cancel.set() if e["event"] == "step_done" else None)
    assert [(t.user, t.reply) for t in team["a"].memories[0].history("s", "a")] == [("go", "A")]


def test_a_flow_whose_step_fails_beside_one_that_exits_has_failed_and_runs_that_batch_again(tmp_path):
    def refuse(text, cfg, ctx):
        raise ValueError("no")
    for how, exiting in (("an answer", 'type = "say"\nnext = ["@exit"]'), ("an error", 'type = "refuse"\non_error = "@exit"')):
        ran = []

        def flaky(text, cfg, ctx, ran=ran):
            ran.append(text)
            if len(ran) == 1:
                raise ValueError("the network was down")
            return "sent"
        flow = Flow(TomlParser().parse_flow_text("f", f"""
[node.a]
agent = "a"
next = ["send", "leave"]
[node.send]
type = "flaky"
[node.leave]
{exiting}
"""), agents(a=["A"]), node_functions(flaky=flaky, refuse=refuse, say=lambda *_: "bye"))
        memory = LocalConversationMemory("chat")
        flow.agents["a"].memories = [memory]
        checkpoint = RunStore(tmp_path, "d").create(how.replace(" ", "-"), "chat", "go", None).checkpoint("flow")
        with pytest.raises(FlowError, match="the network was down") as failed:
            flow.run("go", session_id="s", checkpoint=checkpoint)
        assert checkpoint.load()["done"] is False, how
        # What the step beside it answered is in the trace all the same, and what the agent said was saved once
        assert [entry["step"] for entry in failed.value.trace] == ["a", "send", "leave"], how
        assert [use["direction"] for use in failed.value.trace[0]["memory"]] == ["recall", "save"], how
        flow.run("go", session_id="s", checkpoint=checkpoint)
        assert ran == ["A", "A"], how
        assert [(t.user, t.reply) for t in memory.history("s", "a")] == [("go", "A")], how


GRANTS_MORE_ROUNDS = """
[flow]
start = ["work"]
max_rounds = 2
on_max_rounds = "ask"
[node.work]
type = "note"
next = ["check"]
[node.check]
type = "note"
next = ["work"]
[node.ask]
type = "note"
next = [{ to = "work", if = { contains = "more" } }]
"""
GIVES_UP_ONCE = """
[flow]
start = ["work"]
max_rounds = 2
on_max_rounds = "report"
[node.work]
type = "note"
next = ["work"]
[node.report]
type = "note"
next = ["polish"]
[node.polish]
type = "note"
next = ["polish"]
"""


def test_a_run_resumed_after_its_rounds_ran_out_goes_on_as_if_it_had_not_stopped(tmp_path):
    for text, whole in ((GRANTS_MORE_ROUNDS, ["work", "check"] * 2 + ["ask"] + ["work", "check"] * 2 + ["ask"]),
                        (GIVES_UP_ONCE, ["work"] * 2 + ["report"] + ["polish"] * 2)):
        for stop_after in range(1, len(whole)):
            ran, cancel = [], threading.Event()
            checkpoint = RunStore(tmp_path, "d").create(f"{len(whole)}-{stop_after}", "chat", "go", None).checkpoint("flow")

            def note(text, cfg, ctx, ran=ran, cancel=cancel, stop_after=stop_after):
                ran.append(ctx.step)
                if len(ran) == stop_after:
                    cancel.set()
                if ran.count("ask") == 1 and ctx.step == "ask":
                    ctx.more_rounds()
                    return "more"
                return "done"
            flow = Flow(TomlParser().parse_flow_text("f", text), {}, node_functions(note=note))
            with pytest.raises(FlowError, match="Stopped before step"):
                flow.run("go", cancel=cancel, checkpoint=checkpoint)
            flow.run("go", checkpoint=checkpoint)
            assert ran == whole, f"stopped after {stop_after} steps"


def test_a_crashed_request_resumes_at_its_turn_and_is_not_charged_twice():
    checkpoint = Checkpoint(Record(), "flow/a")
    ran = []
    first = make(CrashingLLM(tool_call("look"), tool_call("look"), "never", crash_after=2), ran)
    with pytest.raises(Crash):
        first.message("go", checkpoint=checkpoint)
    assert len(ran) == 2
    saved = checkpoint.load()
    assert saved["spent"] == pytest.approx(1.55 * 2) and not saved["done"]

    second_llm = PricedLLM("finished")
    second = make(second_llm, ran)
    assert second.message("go", checkpoint=checkpoint) == "finished"
    # No tool ran again, the model was called once, and the two earlier calls are counted once
    assert len(ran) == 2
    assert len(second_llm.messages) == 1 and len(second_llm.messages[0]) == 5
    assert second.last_cost == pytest.approx(1.55 * 3)
    assert len(second.last_tool_calls) == 2
    assert checkpoint.load() == {"done": True}


def test_only_the_provider_that_returned_a_turn_gets_it_back_as_it_was_after_a_resume():
    """Another provider can't take a thinking block or its signature."""
    first = tool_call("look")
    first.raw = {"content": "a signed thought"}
    # An LLM's provider is the module its class is in: PricedLLM is from another one
    for llm, raw in ((CrashingLLM("finished", crash_after=1), first.raw), (PricedLLM("finished"), None)):
        checkpoint = Checkpoint(Record(), "flow/a")
        with pytest.raises(Crash):
            make(CrashingLLM(first, crash_after=1), []).message("go", checkpoint=checkpoint)
        assert make(llm, []).message("go", checkpoint=checkpoint) == "finished"
        assert llm.messages[0][1].raw == raw, type(llm).__name__


def _looks(llm, seen):
    def look() -> str:
        """Look"""
        seen.append(current_request())
        return "seen"
    return Agent("a", llm, tools={"look": Function("look", look)}, max_iter=10)


def test_what_the_person_added_is_still_their_latest_request_after_a_resume():
    record, seen = Record(), []
    queue = [["don't push"]]
    with steering(lambda: queue.pop(0) if queue else []), pytest.raises(Crash):
        _looks(CrashingLLM(tool_call("look"), tool_call("look"), "never", crash_after=2), seen).message(
            "fix and push", checkpoint=Checkpoint(record, "flow/a"))
    record.data = json.loads(json.dumps(record.data))    # as it is on disk
    seen.clear()
    _looks(PricedLLM(tool_call("look"), "done"), seen).message("fix and push", checkpoint=Checkpoint(record, "flow/a"))
    assert [r.text for r in seen] == ["don't push"] and ("user", "fix and push") in seen[0].earlier


def test_what_the_person_added_is_still_their_latest_request_when_work_is_sent_back():
    seen = []
    agent = _looks(PricedLLM(tool_call("look"), "one", tool_call("look"), "two"), seen)
    queue = [["don't push"]]
    with steering(lambda: queue.pop(0) if queue else []):
        agent.message("fix and push")
    seen.clear()
    agent.message("The tests failed: fix them", query="fix and push", resume=agent.last_conversation)
    assert [r.text for r in seen] == ["don't push"] and ("user", "fix and push") in seen[0].earlier


def test_a_finished_request_runs_again_from_scratch():
    checkpoint = Checkpoint(Record(), "flow/a")
    make(PricedLLM(tool_call("look"), "one"), []).message("go", checkpoint=checkpoint)
    again = PricedLLM("two")
    agent = make(again, [])
    assert agent.message("go", checkpoint=checkpoint) == "two"
    assert agent.last_cost == pytest.approx(1.55)


def test_messages_round_trip_through_json_with_bytes():
    message = Message(role="user", content="x", tool_calls=[ToolCall("1", "t", {"a": 1}, None, b"\x00\xff")],
                      tool_results=[ToolResult("1", "t", "ok", False, [Image("image/png", b"\x89PNG")], None)],
                      raw={"k": [1]})
    back = message_from_dict(json.loads(json.dumps(message_to_dict(message))))
    assert back == message


def test_an_attached_image_survives_a_crash_and_resume():
    from modulus.core.resources.attachments import with_images
    checkpoint = Checkpoint(Record(), "flow/a")
    image = Image("image/png", b"\x89PNG-attached")
    with with_images([image]), pytest.raises(Crash):
        make(CrashingLLM(tool_call("look"), tool_call("look"), "never", crash_after=2), []).message("go", checkpoint=checkpoint)

    # The resumed request has no attachments of its own: the image has to come from the checkpoint
    llm = PricedLLM("finished")
    assert make(llm, []).message("go", checkpoint=checkpoint) == "finished"
    assert llm.messages[0][0].images == [image]


def one_step(**options):
    return FlowConfig("f", steps={"a": StepConfig("a", "a", **options)})


class CrashOnce(CrashingLLM):
    def chat(self, *args, **kwargs):
        try:
            return super().chat(*args, **kwargs)
        except Crash:
            self.crash_after = -1
            raise


def test_a_retry_in_the_same_process_does_not_charge_the_flow_twice():
    llm = CrashOnce(tool_call("look"), tool_call("look"), "finished", crash_after=2)
    ran = []
    flow = Flow(one_step(retries=1, retry_delay=0), {"a": make(llm, ran)})
    result = flow.run("go", checkpoint=Checkpoint(Record(), "f"))
    assert result.output == "finished" and len(ran) == 2
    assert flow.last_budget.spent == pytest.approx(1.55 * 3)


def test_a_resumed_run_continues_the_step_and_charges_the_new_flow_once(monkeypatch):
    record = Record()
    flow = Flow(one_step(), {"a": make(CrashingLLM(tool_call("look"), tool_call("look"), "x", crash_after=2), [])})
    with pytest.raises(Exception):
        flow.run("go", checkpoint=Checkpoint(record, "f"))
    assert record.data["agent_steps"]

    # A new process has a new flow budget that the saved spending has to go back into
    monkeypatch.setattr(agent_checkpoint, "_PROCESS", "another process")
    ran = []
    resumed = Flow(one_step(), {"a": make(PricedLLM("finished"), ran)})
    assert resumed.run("go", checkpoint=Checkpoint(record, "f")).output == "finished"
    assert ran == [] and resumed.last_budget.spent == pytest.approx(1.55 * 3)


def test_parallel_saves_to_one_record_do_not_race(tmp_path):
    record = RunStore(tmp_path, "d").create("r", "chat", "go", None)
    errors = []

    def hammer(n):
        try:
            for i in range(150):
                Checkpoint(record, f"f/s{n}-{i}", "agent_steps").save({"i": i})
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=hammer, args=(n,)) for n in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == [] and len(record.data["agent_steps"]) == 600
