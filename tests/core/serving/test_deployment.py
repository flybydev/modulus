# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a deployment does around each request's flow: whose turn it is, and what is saved of it as it runs."""
import threading

import pytest

from modulus.core import budget
from modulus.core.parser import TomlParser
from modulus.core.resources.agent import Agent
from modulus.core.resources.flow import Flow
from modulus.core.runs import RunStore
from modulus.core.serving.deployment import Deployment
from tests.support.deployments import deployment_with, parse_deployment
from tests.support.fakes import ScriptedLLM
from tests.support.projects import agents
from tests.support.waiting import happened, wait_until


@pytest.mark.parametrize("sessions, one_at_a_time, together", [
    (("alice", "bob"), False, True), (("alice", "alice"), False, False), (("alice", "bob"), True, False)])
def test_only_requests_of_one_conversation_take_turns_unless_all_have_to(tmp_path, sessions, one_at_a_time, together):
    answer = threading.Event()
    held = Agent("a", ScriptedLLM(*[lambda: answer.wait(30) and "ok"] * 2))
    deployment = deployment_with({"a": held}, tmp_path, '[node.a]\nagent = "a"')
    deployment.config.params["one_at_a_time"] = one_at_a_time
    events = [deployment.new_event("chat") for _ in sessions]
    threads = [threading.Thread(target=deployment.push, args=("chat", "hi", session), kwargs={"event": event})
               for session, event in zip(sessions, events, strict=True)]
    try:
        threads[0].start()
        wait_until(lambda: not events[0].waiting, "the first request's turn")
        threads[1].start()
        assert happened(lambda: not events[1].waiting, timeout=10 if together else 0.5) == together
    finally:
        answer.set()
        for thread in threads:
            thread.join(30)
    assert [event.response for event in events] == ["ok", "ok"]


def test_a_new_request_carries_on_in_the_worktree_its_conversation_left(tmp_path, monkeypatch):
    monkeypatch.setattr("modulus.core.git.worktree.has_work", lambda left: True)
    deployment = deployment_with(agents(a=["A"]), tmp_path, '[node.a]\nagent = "a"')
    left = {"branch": "modulus/left", "repo_root": str(tmp_path)}
    deployment.run_store.create("earlier", "chat", "go", "s1").set(status="paused", worktree=left)
    event = deployment.push("chat", "go on", "s1")
    assert event.response == "A" and event.record.data["worktree"] == {**left, "carried": True}


def test_a_project_whose_runs_cant_be_saved_still_answers(tmp_path, monkeypatch, capsys):
    def read_only(*_args, **_more):
        raise OSError("Read-only file system")
    monkeypatch.setattr(RunStore, "create", read_only)
    event = deployment_with(agents(a=["A"], b=["B"], c=["C"]), tmp_path).push("chat", "go")
    assert event.response == "C" and event.record is None
    assert "runs can't be saved, so they can't be resumed: Read-only file system" in capsys.readouterr().err


def test_a_run_over_the_budget_says_that_it_waits_where_nobody_can_be_told(tmp_path, capsys):
    (tmp_path / "modulus.toml").write_text("[budget]\nmonthly = 2.0\n")
    deployment = deployment_with(agents(a=["A"]), tmp_path, '[node.a]\nagent = "a"')
    budget.record_charge(deployment.state, "earlier", 3.0)
    event = deployment.push("chat", "go")
    assert event.error is None and event.record.status == "waiting" and event.record.data["wait"]["kind"] == "budget"
    assert ("[modulus] warning: Monthly budget ($2.00) is spent; this run is waiting. Raise [budget] monthly in "
            "modulus.toml to resume.") in capsys.readouterr().err


def test_a_runs_totals_dont_rewrite_its_file_after_every_model_call(tmp_path):
    deployment = deployment_with(agents(a=["A"]), tmp_path, '[node.a]\nagent = "a"')
    event, saved = deployment.new_event("chat"), []

    def watch(progress):
        if progress["event"] == "turn_done":
            saved.append((event.record.data["usage"], deployment.run_store.get(event.id).data.get("usage")))
    deployment.push("chat", "go", on_event=watch, event=event)
    [(counted, in_file)] = saved
    assert counted and in_file is None


def test_a_running_runs_record_says_which_of_its_own_steps_it_is_on(tmp_path):
    team, parser, flows = agents(a=["A"], b=["B"]), TomlParser(), {}
    flows["inner"] = Flow(parser.parse_flow_text("inner", '[node.a]\nagent = "a"'), team, flows=flows)
    flows["f"] = Flow(parser.parse_flow_text("f", '[node.first]\nflow = "inner"\nnext = ["b"]\n[node.b]\nagent = "b"'),
                      team, flows=flows)
    config = parse_deployment("d", '[terminal.chat]\ninput = "f"\n[flow.f]\ninput = "chat"')
    deployment = Deployment(config, flows, root=tmp_path)
    event, steps = deployment.new_event("chat"), []

    def watch(progress):
        if progress["event"] == "step":
            steps.append((event.step, event.record.data["step"]))
    deployment.push("chat", "go", on_event=watch, event=event)
    # What the person sees names the step inside the other flow too
    assert steps == [("first", "first"), ("a", "first"), ("b", "b")]
