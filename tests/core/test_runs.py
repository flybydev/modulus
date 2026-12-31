# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Pausing and resuming runs: checkpoints after every step, so a stopped, failed or cut-off run carries on
from the step it was on.
"""
import io
import json
import os
import re
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

from modulus.core.parser import TomlParser
from modulus.core.resources.flow import Flow, FlowError
from modulus.core.runs import RunRecord, RunStore
from modulus.core.serving.deployment import Deployment
from modulus.core.state import locks
from modulus.terminal import TerminalChat
from tests.support.deployments import CHAIN, deployment_with, new_run, parse_deployment, stop_at
from tests.support.projects import agents, last_input, write_files


def test_a_stopped_flow_carries_on_from_the_step_it_was_on(tmp_path):
    team = agents(a=["A"], b=["B"], c=["C"])
    flow = Flow(TomlParser().parse_flow_text("f", CHAIN), team)
    record = new_run(tmp_path)
    cancel = threading.Event()
    with pytest.raises(FlowError) as stopped:
        flow.run("go", on_event=stop_at("b", cancel), cancel=cancel, checkpoint=record.checkpoint("f"))
    assert stopped.value.stopped and stopped.value.step == "b"
    assert team["b"].llm.messages == []

    events = []
    result = flow.run("go", on_event=events.append, checkpoint=record.checkpoint("f"))
    assert result.output == "C"
    assert len(team["a"].llm.messages) == 1          # a isn't run again
    assert last_input(team["b"]) == "## Request\n\ngo\n\n## From a\n\nA"
    assert [e["step"] for e in result.trace] == ["a", "b", "c"]
    assert events[0] == {"event": "resumed", "flow": "f", "done": 1, "pending": ["b"]}
    # Finished: a run that resumes again gets the saved answer without running anything
    assert flow.run("go", checkpoint=record.checkpoint("f")).output == "C" and len(team["c"].llm.messages) == 1


def test_a_loop_keeps_its_rounds_across_a_pause(tmp_path):
    text = '''
[flow]
start = "w"
max_rounds = 3

[node.w]
agent = "w"
next = ["v"]

[node.v]
agent = "v"
routes = [{ label = "again", to = "w", when = "w" }, { label = "ok", to = "@exit", when = "ok" }]
'''
    team = agents(w=["d1", "d2", "d3"], v=["no\nROUTE: again"] * 3)
    flow = Flow(TomlParser().parse_flow_text("f", text), team)
    record = new_run(tmp_path)
    cancel = threading.Event()
    seen = []

    def watch(event):
        if event["event"] == "step":
            seen.append(event["step"])
            if seen.count("w") == 2:
                cancel.set()
    with pytest.raises(FlowError):
        flow.run("q", on_event=watch, cancel=cancel, checkpoint=record.checkpoint("f"))
    result = flow.run("q", checkpoint=record.checkpoint("f"))
    # Three rounds in all, as max_rounds says, not three more after the pause
    assert [e["step"] for e in result.trace] == ["w", "v", "w", "v", "w", "v"]


def test_a_flow_inside_a_flow_carries_on_too(tmp_path):
    team = agents(router=["ROUTE: inner"], a=["A"], b=["B"])
    flows = {}
    parser = TomlParser()
    flows["outer"] = Flow(parser.parse_flow_text("outer", '''
[node.router]
agent = "router"
routes = [{ label = "inner", to = "inner", when = "x" }, { label = "no", to = "@exit", when = "y" }]
[node.inner]
flow = "inner"'''), team, flows=flows)
    flows["inner"] = Flow(parser.parse_flow_text("inner", '[node.a]\nagent = "a"\nnext = ["b"]\n[node.b]\nagent = "b"'),
                          team, flows=flows)
    record = new_run(tmp_path)
    cancel = threading.Event()
    with pytest.raises(FlowError):
        flows["outer"].run("go", on_event=stop_at("b", cancel), cancel=cancel, checkpoint=record.checkpoint("outer"))
    assert set(record.data["flows"]) == {"outer", "outer/inner"}
    result = flows["outer"].run("go", checkpoint=record.checkpoint("outer"))
    assert result.output == "B"
    assert len(team["router"].llm.messages) == 1 and len(team["a"].llm.messages) == 1


def test_a_deployment_keeps_paused_and_failed_runs_and_resumes_them(tmp_path):
    team = agents(a=["A"], b=["B"], c=["C"])
    deployment = deployment_with(team, tmp_path)
    event = deployment.new_event("chat")
    paused = deployment.push("chat", "go", "s1", on_event=stop_at("b", event.cancel), event=event)
    assert paused.error["stopped"]
    [record] = deployment.run_store.resumable()
    assert record.id == paused.id and record.status == "paused" and record.data["step"] == "b"

    resumed = deployment.resume(record.id[:4])
    assert resumed.response == "C" and resumed.id == paused.id and resumed.session_id == "s1"
    # Finished: nothing left to resume, kept as history with its answer, cost and trace
    assert deployment.run_store.resumable() == []
    [done] = deployment.run_store.list()
    assert done.status == "done" and done.data["output"] == "C" and "flows" not in done.data
    assert [s["step"] for s in done.data["trace"][0]["steps"]] == ["a", "b", "c"]

    # A failing step: the run is kept as failed, and resumes once the cause is fixed
    broken = agents(a=["A"], b=[], c=["C"])
    broken["b"].llm.chat = lambda *a, **k: (_ for _ in ()).throw(ConnectionError("model is down"))
    deployment = deployment_with(broken, tmp_path)
    failed = deployment.push("chat", "go")
    kept = deployment.run_store.find()
    assert kept is not None and kept.status == "failed" and "model is down" in kept.data["error"]
    assert [s["step"] for s in kept.data["trace"][0]["steps"]] == ["a", "b"] and kept.data["flows"]
    del broken["b"].llm.chat
    broken["b"].llm.responses = ["B again"]
    assert deployment.resume(failed.id).response == "C"
    with pytest.raises(ValueError, match="no paused run"):
        deployment.resume(failed.id)


@pytest.mark.parametrize("ended_by", [KeyboardInterrupt, SystemExit])
def test_a_run_that_ctrl_c_ends_is_paused_and_resumes_from_its_step(tmp_path, ended_by):
    # As in `modulus run -p`, `modulus replay` and `modulus eval`, where nothing turns Ctrl+C into a stop
    team: dict[str, Any] = agents(a=["A"], b=["B"], c=["C"])
    answer = team["b"].llm.chat
    team["b"].llm.chat = lambda *a, **k: (_ for _ in ()).throw(ended_by)
    deployment = deployment_with(team, tmp_path)
    event = deployment.new_event("chat")
    with pytest.raises(ended_by):
        deployment.push("chat", "go", "s1", event=event)
    [record] = deployment.run_store.list()
    assert record.status == "paused" and record.data["step"] == "b" and record.data["error"] == "Interrupted"
    assert event.cancel.is_set()        # what its parallel steps still do in the background ends too

    team["b"].llm.chat = answer
    assert deployment.resume(record.id).response == "C"
    assert len(team["a"].llm.messages) == 1          # a isn't run again
    assert [r.status for r in deployment.run_store.list()] == ["done"]


def test_a_runs_tokens_and_cost_are_saved_as_it_goes_and_carried_on_when_it_resumes(tmp_path, monkeypatch):
    from modulus.core.resources.llm.llm import LLMResponse

    monkeypatch.setattr("modulus.core.runs.USAGE_SAVE_INTERVAL", 0)
    team = agents(a=[LLMResponse(text="A", input_tokens=1200, output_tokens=30)],
                  b=[LLMResponse(text="B", input_tokens=2000, output_tokens=50)],
                  c=[LLMResponse(text="C", input_tokens=500, output_tokens=7)])
    # Each model call costs a cent, as a priced model's would
    monkeypatch.setattr(type(team["a"]), "_record_call_cost", lambda self, llm, response: self.budget.charge(0.01) or 0.01)
    deployment = deployment_with(team, tmp_path)
    event = deployment.new_event("chat")
    paused = deployment.push("chat", "go", "s1", on_event=stop_at("b", event.cancel), event=event)
    # Saved while it ran, not only once it stopped: a run whose process is killed keeps its count
    saved = json.loads((tmp_path / ".modulus/runs/d" / f"{paused.id}.json").read_text())
    assert saved["usage"] == {"cost": 0.01, "input_tokens": 1200, "output_tokens": 30}

    seen = []
    resumed = deployment.resume(paused.id, on_event=seen.append)
    assert seen[0] == {"event": "usage_carried", "cost": 0.01, "input_tokens": 1200, "output_tokens": 30}
    assert resumed.response == "C" and round(resumed.cost, 6) == 0.03
    [done] = deployment.run_store.list()
    assert done.data["usage"] == {"cost": 0.03, "input_tokens": 3700, "output_tokens": 87}
    assert done.data["cost"] == 0.03


@pytest.fixture
def a_cent_a_call(monkeypatch):
    """Each model call costs a cent, as a priced model's would."""
    from modulus.core.resources.agent import Agent
    monkeypatch.setattr(Agent, "_record_call_cost", lambda self, llm, response: self.budget.charge(0.01) or 0.01)


def calls_of(team: dict[str, Any]) -> dict[str, int]:
    return {name: len(agent.llm.messages) for name, agent in team.items()}


@pytest.mark.parametrize("how", ["resume", "answered", "sweeper", "a limit set now", "saved without one", "automatic"])
def test_a_resumed_run_keeps_its_max_cost_and_counts_what_it_spent_before(tmp_path, monkeypatch, a_cent_a_call, how):
    team: dict[str, Any] = agents(a=["A"], b=["B"], c=["C"])
    deployment = deployment_with(team, tmp_path)
    event = deployment.new_event("chat")
    if how == "automatic":
        # The chat gives an automatic turn what is left for automatic work, which isn't the run's own limit
        with monkeypatch.context() as during:
            during.setenv("AUTO_MAX_COST", "0.02")
            during.setattr(deployment, "new_event", lambda node: event)
            during.setattr(team["b"].llm, "chat", lambda *a, **k: (_ for _ in ()).throw(ConnectionError("model is down")))
            source = SimpleNamespace(deployment=deployment, name="d", root=tmp_path)
            chat = TerminalChat(source, "chat", console=Console(file=io.StringIO()))
            chat._run_request(chat.tasks.current, "[automatic] go")
    else:
        event.max_cost = 0.02
        deployment.push("chat", "go", on_event=stop_at("b", event.cancel), event=event)
    [record] = deployment.run_store.list()
    assert event.max_cost == 0.02 and record.data.get("max_cost") == (None if how == "automatic" else 0.02)
    assert calls_of(team) == {"a": 1, "b": 0, "c": 0}
    if how == "saved without one":          # by an earlier Modulus
        del record.data["max_cost"]
        record.save()
    if how in ("answered", "sweeper"):
        # As a run that stopped to wait is saved, and carried on by its own thread
        kind = {"kind": "budget"} if how == "sweeper" else {"key": "k"}
        record.data.update(status="waiting", wait=kind)
        record.save()
        ended = threading.Event()
        real = deployment.push
        monkeypatch.setattr(deployment, "push", lambda *a, **k: (real(*a, **k), ended.set()))
        assert deployment.resume_waiting("k", "yes") if how == "answered" else deployment.sweeper.sweep()
        assert ended.wait(15)
    else:
        again = deployment.new_event("chat")
        again.max_cost = 0.03 if how == "a limit set now" else None
        deployment.resume(record.id, event=again)
    # Two cents: a's call before the stop and b's after it, so c finds nothing left
    assert calls_of(team) == {"a": 1, "b": 1, "c": 0 if how in ("resume", "answered", "sweeper") else 1}


@pytest.mark.parametrize("before", ["a finished subflow", "a call after the last checkpoint"])
def test_a_resumed_run_counts_what_no_checkpoint_says_it_spent(tmp_path, monkeypatch, a_cent_a_call, before):
    monkeypatch.setattr("modulus.core.runs.USAGE_SAVE_INTERVAL", 0)
    team: dict[str, Any] = agents(a=["A", "A again"], b=["B"], c=["C"])
    parser = TomlParser()
    flows: dict[str, Flow] = {}
    flows["inner"] = Flow(parser.parse_flow_text("inner", '[node.a]\nagent = "a"'), team, flows=flows)
    first = 'flow = "inner"' if before == "a finished subflow" else 'agent = "a"'
    flows["f"] = Flow(parser.parse_flow_text(
        "f", f'[flow]\nmax_cost = 0.02\n[node.first]\n{first}\nnext = ["b"]\n[node.b]\nagent = "b"\nnext = ["c"]\n'
             '[node.c]\nagent = "c"'), team, flows=flows)
    config = parse_deployment("d", '[terminal.chat]\ninput = "f"\n[flow.f]\ninput = "chat"')
    deployment = Deployment(config, flows, root=tmp_path)
    event = deployment.new_event("chat")
    if before == "a finished subflow":
        deployment.push("chat", "go", on_event=stop_at("b", event.cancel), event=event)
        calls = {"a": 1, "b": 1, "c": 0}
    else:
        # The process ends as a's answer comes: its cost is saved, and nothing says that a is done
        file = tmp_path / ".modulus/runs/d" / f"{event.id}.json"
        kept = []
        deployment.push("chat", "go", event=event,
                        on_event=lambda e: kept.append(file.read_text()) if e["event"] == "turn_done" and not kept else None)
        file.write_text(json.dumps({**json.loads(kept[0]), "pid": 0}))
        for agent in team.values():
            agent.llm.messages.clear()
        team["a"].llm.responses, team["b"].llm.responses = ["A again"], ["B"]
        calls = {"a": 1, "b": 0, "c": 0}         # a's second call uses the rest
    [record] = deployment.run_store.list()
    assert record.data["usage"]["cost"] == 0.01
    resumed = deployment.resume(record.id)
    assert calls_of(team) == calls
    [done] = deployment.run_store.list()
    assert resumed.cost == pytest.approx(0.02) and done.data["cost"] == pytest.approx(0.02)


@pytest.mark.parametrize("usage", [0.02, 0.005, None])
def test_a_stop_between_an_agents_checkpoint_and_its_end_counts_nothing_twice(tmp_path, a_cent_a_call, usage):
    from modulus.core.resources.llm.llm import LLMResponse
    from modulus.core.resources.llm.messages import ToolCall

    team = agents(a=["A"], b=[LLMResponse(text="", tool_calls=[ToolCall("1", "nothing", {})]), "B"], c=["C"])
    deployment = deployment_with(team, tmp_path)
    event = deployment.new_event("chat")
    turns = []

    def stop_in_b(e):
        turns.extend([e] if e["event"] == "turn_done" else [])
        if e["event"] == "tool":
            event.cancel.set()
    deployment.push("chat", "go", on_event=stop_in_b, event=event)
    [record] = deployment.run_store.list()
    # a's step says a cent and b's own checkpoint another; the record counts both, fewer, or (an old one) nothing
    assert len(turns) == 2 and record.data["agent_steps"]["f/b"]["spent"] == 0.01
    record.data.pop("cost")
    record.data.update(usage={"cost": usage} if usage else None)
    record.save()
    resumed = deployment.resume(record.id)
    assert resumed.response == "C" and resumed.cost == pytest.approx(0.04)


@pytest.mark.parametrize("own", [True, False])
def test_a_run_resumed_at_its_limit_says_so_before_any_model_call(tmp_path, monkeypatch, a_cent_a_call, own):
    from typer.testing import CliRunner

    from modulus.cli.main import app

    team = agents(a=["A"], b=["B"], c=["C"])
    deployment = deployment_with(team, tmp_path, "[flow]\nmax_cost = 0.01\n" + CHAIN if own else CHAIN)
    event = deployment.new_event("chat")
    event.max_cost = None if own else 0.01
    deployment.push("chat", "go", event=event,
                    on_event=lambda e: event.cancel.set() if e["event"] == "step_done" else None)
    refused = deployment.resume(event.id)
    assert refused.error and refused.error["message"] == (
        "The run had spent $0.0100 before it was resumed, and its max_cost is $0.0100, so no model was called. To go on, "
        f"give it a higher limit for the whole run: modulus resume d {event.id} --max-cost <dollars>"
        + (", or raise max_cost in flows/d.toml" if own else ""))
    assert calls_of(team) == {"a": 1, "b": 0, "c": 0} and refused.cost == pytest.approx(0.01)
    # The command it names goes on with the run, up to the new limit
    (tmp_path / "modulus.toml").write_text("")
    (tmp_path / "flows").mkdir()
    (tmp_path / "flows/d.toml").write_text('[node.chat]\ntype = "terminal.chat"\nnext = ["r"]\n[node.r]\ntype = "terminal.reply"')
    monkeypatch.chdir(tmp_path)
    live = SimpleNamespace(start=lambda: None, deployment=deployment, name="d", root=tmp_path)
    monkeypatch.setattr("modulus.core.serving.live.LiveDeployment", lambda name, root: live)
    result = CliRunner().invoke(app, ["resume", "d", event.id, "--max-cost", "0.04"])
    assert result.exit_code == 0, result.output
    [done] = deployment.run_store.list()
    assert calls_of(team) == {"a": 1, "b": 1, "c": 1} and done.data["max_cost"] == 0.04


def test_max_cost_has_to_be_an_amount_and_nothing_starts_without_one(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from modulus.cli import commands
    from modulus.cli.main import app

    (tmp_path / "modulus.toml").write_text("")
    monkeypatch.chdir(tmp_path)
    started = []
    for name in ("run", "resume", "code", "flow"):
        monkeypatch.setattr(commands, name, lambda *_args, **_more: started.append(True) or True)
    wrong = []
    for command in (["run", "d", "-p", "hi"], ["resume", "d", "r1"], ["-p", "hi"], ["flow", "-p", "hi"]):
        for amount in ("0", "-1", "nan"):
            result = CliRunner().invoke(app, [*command, f"--max-cost={amount}"])
            if result.exit_code != 2 or "more than 0" not in result.output or started:
                wrong.append((command, amount, result.exit_code, result.output))
            started.clear()
    assert not wrong
    assert CliRunner().invoke(app, ["resume", "d", "r1", "--max-cost", "0.5"]).exit_code == 0 and started


def test_a_run_saved_without_its_totals_resumes_from_its_cost_or_from_zero():
    assert RunRecord("r", {"cost": 4.22}).usage() == {"cost": 4.22, "input_tokens": 0, "output_tokens": 0}
    assert RunRecord("r", {}).usage() == {"cost": 0.0, "input_tokens": 0, "output_tokens": 0}


def test_the_status_line_always_shows_tokens_and_cost_a_phone_too():
    from modulus.terminal import Activity

    for width, expected in ((100, ["↑ 0", "↓ 0", "$0.0000", "ctrl+c to stop"]), (40, ["↑0 ↓0", "$0.0000"])):
        out = io.StringIO()
        console = Console(file=out, width=width, color_system=None)
        activity = Activity(console)
        activity.on_event({"event": "step", "flow": "f", "step": "merge", "agent": None, "type": "function"})
        console.print(activity)
        assert all(part in out.getvalue() for part in expected), out.getvalue()
    # A resumed run's line says what the whole run has spent
    out = io.StringIO()
    console = Console(file=out, width=100, color_system=None)
    activity = Activity(console)
    activity.on_event({"event": "usage_carried", "cost": 4.22, "input_tokens": 1_148_300, "output_tokens": 32_900})
    activity.on_event({"event": "step", "flow": "f", "step": "merge", "agent": None, "type": "function"})
    console.print(activity)
    assert "↑ 1148.3k" in out.getvalue() and "$4.22" in out.getvalue()
    # Not counted again in the session's spending: that was counted when it was spent
    assert activity.cost == 0 and activity.input_tokens == 0


def _newer_format_run(tmp_path):
    store = RunStore(tmp_path, "d")
    record = store.create("f1", "chat", "go", None)
    record.set(status="paused", format=10_000)
    return store


def test_terminal_resume_reports_a_run_from_a_newer_modulus(tmp_path):
    class Source:
        pass
    Source.deployment = SimpleNamespace(run_store=_newer_format_run(tmp_path))
    out = io.StringIO()
    chat = TerminalChat(Source(), "chat", console=Console(file=out, width=100, color_system=None))
    chat.handle("/resume f1")
    assert "newer Modulus" in out.getvalue()


def test_a_run_whose_process_ended_can_be_resumed(tmp_path):
    record = RunStore(tmp_path, "d").create("abc", "chat", "go", None)
    assert record.status == "running"
    record.set(pid=999999)             # a process that's gone
    assert RunStore(tmp_path, "d").find().status == "interrupted"


@pytest.mark.parametrize("claim, wait", [
    (lambda runs: runs.claim_lock_wait("r1", "door"), {"kind": "lock", "lock": "door"}),
    (lambda runs: runs.claim_budget_wait("r1"), {"kind": "budget"}),
    (lambda runs: runs.stop_waiting("r1"), {"kind": "lock", "lock": "door"})], ids=["lock", "budget", "stop"])
def test_a_waiting_run_that_another_process_takes_first_is_left_to_it(tmp_path, monkeypatch, claim, wait):
    runs = RunStore(tmp_path, "d")
    record = runs.create("r1", "chat", "go", None)
    locks.enqueue(runs.store, "door", "r1")
    record.set(status="waiting", wait=wait)
    read = runs.store.get

    def then_taken(name):
        entry = read(name)
        if name == record.name and record.status == "waiting":
            record.set(status="running", wait=None, step="taken")
        return entry
    with monkeypatch.context() as meanwhile:
        meanwhile.setattr(runs.store, "get", then_taken)
        assert not claim(runs)
    assert runs.get("r1").data["step"] == "taken" and runs.get("r1").status == "running"

    record.set(status="waiting", wait=wait)
    assert claim(runs) and runs.get("r1").status != "waiting" and "wait" not in runs.get("r1").data
    # A stopped run leaves the queue too: one that is carried on is taken out by who carries it on
    assert locks.peek_queue(runs.store, "door") == ([] if runs.get("r1").status == "paused" else ["r1"])


def test_a_claim_takes_only_a_run_that_waits_for_that_and_gives_it_to_this_process(tmp_path):
    runs = RunStore(tmp_path, "d")
    door = {"kind": "lock", "lock": "door"}
    for run_id, wait in (("r1", door), ("r2", {"kind": "budget"})):
        runs.create(run_id, "chat", "go", None).set(status="waiting", wait=wait, pid=1, error="an earlier one")
    runs.create("r3", "chat", "go", None).set(status="failed", wait=door)
    runs.store.put("runs/d/apart/r4.json", runs.store.get("runs/d/r1.json").data)   # isn't a run of this flow
    assert sorted(r.id for r in runs.list()) == ["r1", "r2", "r3"]

    assert runs.claim_lock_wait("r1", "window") is None and runs.claim_budget_wait("r1") is None
    assert runs.claim_lock_wait("r3", "door") is None and runs.claim_lock_wait("gone", "door") is None
    assert runs.stop_waiting("r2") == ["r2"] and runs.get("r1").status == "waiting"
    assert runs.claim_lock_wait("r1", "door")
    assert runs.get("r1").data["pid"] == os.getpid() and runs.get("r1").data["error"] is None


def test_removing_a_run_leaves_the_worktree_another_run_works_in_now(tmp_path):
    folder = tmp_path / "worktree"
    folder.mkdir()
    runs = RunStore(tmp_path, "d")
    left = runs.create("r1", "chat", "go", None)
    left.set(worktree={"path": str(folder), "branch": "work"})
    runs.create("r2", "chat", "go on", None).own_worktree(str(folder))
    assert runs.get("r1").data["worktree"] == {"branch": "work"}


def test_the_terminal_chat_lists_and_resumes_runs(tmp_path):
    team = agents(a=["A"], b=["B"], c=["C"])
    deployment = deployment_with(team, tmp_path)
    event = deployment.new_event("chat")
    deployment.push("chat", "please go", on_event=stop_at("b", event.cancel), event=event)

    class Source:
        pass
    Source.deployment = deployment
    out = io.StringIO()
    chat = TerminalChat(Source(), "chat", console=Console(file=out, width=100, color_system=None))
    chat.banner()
    assert "1 unfinished run: /runs to see it, /resume to carry on" in out.getvalue()
    chat.handle("/runs")
    assert "1. " + event.id[:8] in out.getvalue() and "paused" in out.getvalue() and "please go" in out.getvalue()
    chat.handle("/resume")
    text = out.getvalue()
    assert "Resuming " + event.id[:8] + " from b" in text and "↻ f  carrying on: 1 step done before, next b" in text
    assert "C" in text.splitlines()[-3] or "⏺ C" in text
    chat.handle("/resume")
    assert "No unfinished runs" in out.getvalue()


def test_modulus_runs_and_resume(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from modulus.cli.main import app

    write_files(tmp_path, {
        "modulus.toml": "",
        "functions/steps.py": "import os\n\ndef check(text):\n    if not os.path.exists('ready'):\n"
                              "        raise RuntimeError('not ready yet')\n    return text + ' checked'\n",
        "flows/f.toml": '[node.first]\ntype = "template"\ntemplate = "{input} once"\nnext = ["second"]\n'
                        '[node.second]\ntype = "function"\nfunction = "functions/steps.check"',
        "flows/d.toml": '[node.go]\ntype = "api.request"\nport = 8999\nnext = ["f"]\n[node.f]\nflow = "f"\n'
                        'next = ["out", "answer"]\n[node.out]\ntype = "write_file"\npath = "out.txt"\n'
                        '[node.answer]\ntype = "api.response"',
    })
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    from modulus.core.serving.live import LiveDeployment
    assert LiveDeployment("d", tmp_path).start().push("go", "data").error is not None
    listing = re.sub(r"\x1b\[[0-9;]*m", "", runner.invoke(app, ["runs"]).output)
    assert "d\n  1. " in listing and "failed at f" in listing

    (tmp_path / "ready").write_text("")
    result = runner.invoke(app, ["resume", "d"])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "out.txt").read_text() == "data once checked"
    assert "No unfinished runs" in runner.invoke(app, ["runs"]).output


def test_finished_runs_are_kept_as_history_up_to_keep_runs(tmp_path):
    team = agents(a=["A1", "A2", "A3"], b=["B1", "B2", "B3"], c=["C1", "C2", "C3"])
    deployment = deployment_with(team, tmp_path)
    deployment.config.params["keep_runs"] = 2
    ids = [deployment.push("chat", f"go {n}").id for n in range(3)]
    kept = deployment.run_store.list()
    # The newest two, each with its answer and the steps it ran
    assert {r.id for r in kept} == set(ids[1:]) and all(r.status == "done" for r in kept)
    newest = deployment.run_store.lookup(ids[2][:5])
    assert newest.data["output"] == "C3" and newest.data["text"] == "go 2" and newest.data["finished"]

    deployment.config.params["keep_runs"] = 0
    deployment.push("chat", "go again")
    assert deployment.run_store.list() == []      # keep_runs = 0: no finished runs are kept


def test_runs_lists_shows_and_replays_kept_runs(tmp_path, monkeypatch, capsys):
    from modulus.cli.commands.runs import replay, runs

    write_files(tmp_path, {
        "modulus.toml": "",
        "flows/echo.toml": '[node.chat]\ntype = "terminal.chat"\nnext = ["say"]\n\n[node.say]\ntype = "template"\n'
                           'template = "You said: {input}"\nnext = ["answer"]\n\n[node.answer]\ntype = "terminal.reply"\n',
    })
    monkeypatch.chdir(tmp_path)
    from modulus.core.serving.live import LiveDeployment
    event = LiveDeployment("echo", tmp_path).start().push("chat", "hello")
    capsys.readouterr()
    def plain():
        return re.sub(r"\x1b\[[0-9;]*m", "", capsys.readouterr().out)

    assert runs()
    assert "No unfinished runs" in capsys.readouterr().out
    assert runs(all_=True)
    listing = capsys.readouterr().out
    assert event.id[:8] in listing and "done" in listing and "hello" in listing

    assert runs(event.id[:6])
    shown = plain()
    assert "Request\nhello" in shown and "say (template)" in shown and "Answer\nYou said: hello" in shown
    assert runs("echo", "1", all_=True)
    assert event.id in capsys.readouterr().out
    assert runs(event.id[:6], output_format="json")
    assert json.loads(capsys.readouterr().out)["output"] == "You said: hello"

    # Replayed against a changed flow: both answers side by side
    echo = tmp_path / "flows/echo.toml"
    echo.write_text(echo.read_text().replace("You said: {input}", "Heard: {input}"))
    assert replay(event.id[:6])
    out = plain()
    assert "Before  done" in out and "You said: hello" in out and "Now  done" in out and "Heard: hello" in out
    assert not runs("nothing-like-this")


def test_modulus_runs_delete_keeps_runs_that_are_still_going(tmp_path, monkeypatch, capsys):
    import importlib
    runs_cmd = importlib.import_module("modulus.cli.commands.runs")

    monkeypatch.chdir(tmp_path)
    store = RunStore(tmp_path, "dep")
    store.create("aaaa1111", "chat", "one", None).set(status="done")
    store.create("bbbb2222", "chat", "two", None)   # running, and this process is alive
    project = SimpleNamespace(flows={})

    # --all reaches the finished run but leaves the live one alone
    assert runs_cmd.delete_runs(project, "dep", None, True, False) is True
    assert "still running" in capsys.readouterr().out
    assert [r.id for r in store.list()] == ["bbbb2222"]

    # naming a live run directly deletes nothing either
    assert runs_cmd.delete_runs(project, "dep", "bbbb", True, False) is False
    assert [r.id for r in store.list()] == ["bbbb2222"]

    # a run found by id alone is deleted once it is finished
    store.get("bbbb2222").set(status="done")
    assert runs_cmd.delete_runs(project, "bbbb2222", None, False, False) is True
    assert store.list() == []


def test_run_record_cost_rounding_and_error_clearing(tmp_path):
    store = RunStore(tmp_path, "dep")
    rec = store.create("r1", "chat", "hi", None)
    rec.set(status="failed", error="boom")
    rec.record_outcome(0.1234567, [{"step": "a"}])
    assert rec.data["cost"] == 0.123457
    rec.set(status="running")
    rec.finish("ok", 0.2345678, [{"step": "a"}])
    reloaded = store.get("r1")
    assert reloaded.status == "done"
    assert reloaded.data["cost"] == 0.234568
    assert reloaded.data["error"] is None


def test_run_store_prune_by_age_and_count(tmp_path):
    import json
    import time

    from modulus.core.runs import KEEP_DAYS, KEEP_RUNS

    store = RunStore(tmp_path, "dep", keep_finished=1)
    now = time.time()

    def set_updated(rec, ts: float) -> None:
        rec.data["started"] = ts
        rec.data["updated"] = ts
        rec.path.write_text(json.dumps(rec.data))

    for i in range(KEEP_RUNS + 1):
        r = store.create(f"u{i:03d}", "chat", "x", None)
        r.set(status="paused")
        set_updated(r, now - i)

    too_old = store.create("u_old", "chat", "x", None)
    too_old.set(status="paused")
    set_updated(too_old, now - KEEP_DAYS * 86400 - 1)

    for i in range(2):
        f = store.create(f"f{i}", "chat", "x", None)
        f.set(status="done")
        set_updated(f, now - i)

    store.prune(now=now)
    remaining_ids = {r.id for r in store.list()}
    assert "u_old" not in remaining_ids
    assert f"u{KEEP_RUNS:03d}" not in remaining_ids
    assert "f0" in remaining_ids and "f1" not in remaining_ids
    assert sum(1 for r in store.list() if r.status == "paused") == KEEP_RUNS

    # A single unfinished run right at KEEP_DAYS * 86400 is kept; 1 second older is pruned
    store2 = RunStore(tmp_path / "edge", "dep_edge")
    edge = store2.create("u_edge", "chat", "x", None)
    edge.set(status="paused")
    set_updated(edge, now - KEEP_DAYS * 86400)
    store2.prune(now=now)
    assert [r.id for r in store2.list()] == ["u_edge"]
    set_updated(edge, now - KEEP_DAYS * 86400 - 1)
    store2.prune(now=now)
    assert store2.list() == []


def test_run_store_find_and_lookup_by_index(tmp_path):
    store = RunStore(tmp_path, "dep")
    r1 = store.create("aaaa1111", "chat", "one", None)
    r1.set(status="paused", updated=100.0)
    r2 = store.create("bbbb2222", "chat", "two", None)
    r2.set(status="paused", updated=200.0)

    # list() is newest-first: index "1" -> r2, index "2" -> r1
    assert store.find("1").id == "bbbb2222"
    assert store.find("2").id == "aaaa1111"
    assert store.find("0") is None
    assert store.find("3") is None
    assert store.find("1000") is None

    assert store.lookup("1").id == "bbbb2222"
    assert store.lookup("2").id == "aaaa1111"
    assert store.lookup("0") is None
    assert store.lookup("3") is None
    assert store.lookup("1000") is None
    # A 4-digit string is treated as a run id, not a 1-based list index
    assert store.lookup("0001") is None
    assert store.find("0001") is None


def test_checkpoint_save_serializes_non_json_values(tmp_path):
    store = RunStore(tmp_path, "dep")
    rec = store.create("r_ckpt", "chat", "hi", None)
    rec.checkpoint("main").save({"path": tmp_path / "a.txt", "text": "café"})
    loaded = store.get("r_ckpt").checkpoint("main").load()
    assert loaded == {"path": str(tmp_path / "a.txt"), "text": "café"}


def test_run_store_list_handles_missing_started(tmp_path):
    import json

    store = RunStore(tmp_path, "dep")
    rec = store.create("r_norm", "chat", "hi", None)
    legacy = store.folder / "r_legacy.json"
    legacy.write_text(json.dumps({"id": "r_legacy", "status": "done"}))
    listed = store.list()
    assert [r.id for r in listed] == [rec.id, "r_legacy"]


def test_run_record_describe_and_idempotent_remove(tmp_path):
    store = RunStore(tmp_path, "dep")
    rec = store.create("r_desc", "chat", "hello", None)
    rec.set(step="draft", error="oops", cost=0.25)
    info = rec.describe()
    assert info["id"] == "r_desc"
    assert info["status"] == "running"
    assert info["node"] == "chat"
    assert info["text"] == "hello"
    assert isinstance(info["started"], float)
    assert isinstance(info["updated"], float)
    assert info["step"] == "draft"
    assert info["error"] == "oops"
    assert info["cost"] == 0.25

    # Missing optional text defaults to ""
    rec.data.pop("text", None)
    assert rec.describe()["text"] == ""

    # Removing twice is a no-op (missing_ok=True)
    rec.remove()
    rec.remove()
    assert store.get("r_desc") is None


def test_run_store_create_initial_fields_and_save_non_json(tmp_path):
    import json

    store = RunStore(tmp_path, "dep")
    rec = store.create("r_init", "chat", "hello", "sess1")
    raw = json.loads((store.folder / "r_init.json").read_text(encoding="utf-8"))
    assert raw["status"] == "running"
    assert raw["node"] == "chat"
    assert raw["text"] == "hello"
    assert raw["session_id"] == "sess1"
    assert raw["flows"] == {}
    assert raw["updated"] >= raw["started"]

    # Non-JSON values stored on a record serialize via default=str
    rec.data["extra"] = tmp_path / "file.txt"
    rec.save()
    reloaded = store.get("r_init")
    assert reloaded.data["extra"] == str(tmp_path / "file.txt")

    # prune() with default now=None keeps recent runs
    store.prune()
    assert store.get("r_init") is not None
