# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Agent tools (`[tool.x] type = "agent"`): one agent handing a task to another and getting its answer back."""
import threading
import time

import pytest

from modulus.core.resources.agent import Agent, AgentTool, Stopped
from modulus.core.resources.llm.messages import LLMResponse, ToolCall
from tests.core.flow.test_flow import AGENT, project_problems
from tests.support.fakes import ScriptedLLM, tool_call


def delegating(lead_replies, worker_replies):
    worker = Agent("worker", ScriptedLLM(*worker_replies))
    tool = AgentTool("delegate", "worker")
    tool.agent = worker
    lead = Agent("lead", ScriptedLLM(*lead_replies), tools={"delegate": tool})
    return lead, worker


def test_the_worker_gets_only_the_task_and_its_answer_is_the_result():
    lead, worker = delegating([tool_call("delegate", task="Rename foo to bar in a.py"), "Done: renamed"],
                              ["Renamed foo to bar on line 3"])
    assert lead.message("please rename foo", session_id="s") == "Done: renamed"
    assert [m.content for m in worker.llm.messages[0]] == ["Rename foo to bar in a.py"]
    assert lead.last_tool_calls[0].result == "Renamed foo to bar on line 3"
    assert not worker.busy and worker.depth == 0


def test_its_activity_shows_nested_under_the_caller():
    lead, _ = delegating([tool_call("delegate", task="t"), "ok"], ["worked"])
    events = []
    lead.on_event = events.append
    lead.message("go")
    nested = [e for e in events if e.get("depth") == 1]
    assert nested[0]["event"] == "step" and nested[0]["step"] == "delegate" and nested[0]["agent"] == "worker"
    assert nested[-1]["event"] == "step_done"
    assert any(e["event"] == "turn" and e["step"] == "delegate" for e in nested)


def test_every_event_of_a_helper_carries_its_own_id():
    """Two calls of one tool at the same time are told apart by it, and a helper's own helper has another."""
    searcher = Agent("searcher", ScriptedLLM("s1", "s2"))
    search = AgentTool("search", "searcher", read_only=True)
    search.agent = searcher
    explorer = Agent("explorer", ScriptedLLM(tool_call("search", task="deeper"), "found a"), tools={"search": search})
    explore = AgentTool("explore", "explorer", read_only=True)
    explore.agent = explorer
    lead = Agent("lead", ScriptedLLM(tool_call("explore", task="look"), "summary"), tools={"explore": explore})
    events = []
    lead.on_event = events.append
    lead.message("survey")

    ids = {step: {e.get("helper") for e in events if e.get("step") == step} for step in ("explore", "search", None)}
    assert ids[None] == {None}          # the lead's own events have none
    assert len(ids["explore"]) == len(ids["search"]) == 1 and ids["explore"] != ids["search"]
    assert all(isinstance(e["helper"], str) for e in events if e.get("depth"))
    # A helper's own helper says whose it is
    assert all(e.get("within") == (list(ids["explore"]) if e["step"] == "search" else None)
               for e in events if e.get("depth"))


def test_helpers_running_at_the_same_time_have_different_ids():
    explorer = Agent("explorer", ScriptedLLM("found a", "found b"))
    tool = AgentTool("explore", "explorer", read_only=True)
    tool.agent = explorer
    two = LLMResponse(text="", tool_calls=[ToolCall(id=str(n), name="explore", arguments={"task": f"look {n}"})
                                           for n in range(2)])
    lead = Agent("lead", ScriptedLLM(two, "summary"), tools={"explore": tool})
    events = []
    lead.on_event = events.append
    lead.message("survey")
    started = [e["helper"] for e in events if e["event"] == "step"]
    ended = [e["helper"] for e in events if e["event"] == "step_done"]
    assert len(set(started)) == 2 and sorted(started) == sorted(ended)


def test_a_failed_task_is_an_error_the_caller_can_read():
    class Broken(ScriptedLLM):
        def chat(self, *args, **kwargs):
            raise ConnectionError("model is down")

    worker = Agent("worker", Broken())
    tool = AgentTool("delegate", "worker")
    tool.agent = worker
    lead = Agent("lead", ScriptedLLM(tool_call("delegate", task="t"), "it failed"), tools={"delegate": tool})
    assert lead.message("go") == "it failed"
    assert lead.last_tool_calls[0].is_error and "model is down" in lead.last_tool_calls[0].result


def test_stopping_the_caller_stops_the_worker_too():
    cancel = threading.Event()

    class StopsMidTask(ScriptedLLM):
        def chat(self, *args, **kwargs):
            cancel.set()
            return super().chat(*args, **kwargs)

    worker = Agent("worker", StopsMidTask(tool_call("anything")))
    tool = AgentTool("delegate", "worker")
    tool.agent = worker
    lead = Agent("lead", ScriptedLLM(tool_call("delegate", task="t")), tools={"delegate": tool})
    lead.cancel = cancel
    with pytest.raises(Stopped):
        lead.message("go")


def test_an_agent_waiting_on_a_task_cant_be_handed_another():
    lead = Agent("lead", ScriptedLLM(tool_call("delegate", task="t"), "fine"))
    tool = AgentTool("delegate", "lead")
    tool.agent = lead
    lead.tools = {"delegate": tool}
    assert lead.message("go") == "fine"
    assert "already working" in lead.last_tool_calls[0].result


def test_flows_build_the_agents_that_tools_hand_tasks_to(tmp_path):
    from modulus.core.build import build_flows
    from modulus.core.project import load_project

    lead = AGENT + '\n[tool.ask_worker]\ntype = "agent"\nagent = "worker"\n'
    (tmp_path / "modulus.toml").write_text("")
    (tmp_path / "agents").mkdir()
    (tmp_path / "flows").mkdir()
    (tmp_path / "agents/lead.toml").write_text(lead.replace('tools', 'x').replace('[agent]', '[agent]\ntools = ["ask_worker"]'))
    (tmp_path / "agents/worker.toml").write_text(AGENT)
    (tmp_path / "flows/f.toml").write_text('[flow]\n[node.lead]\nagent = "lead"\n')
    project = load_project(tmp_path)
    assert project.flow_agents(["f"]) == ["lead", "worker"]
    _, agents, _ = build_flows(project, ["f"])
    assert agents["lead"].tools["ask_worker"].agent is agents["worker"]


def test_verify_checks_the_agent_exists_and_chains_dont_loop(tmp_path):
    tool = '\n[tool.t]\ntype = "agent"\nagent = "{}"\n'
    def with_tool(target):
        return AGENT.replace("[agent]", '[agent]\ntools = ["t"]') + tool.format(target)
    (tmp_path / "missing").mkdir()
    problems = project_problems(tmp_path / "missing", {"agents/a.toml": with_tool("nobody")})
    assert any("hands tasks to agent 'nobody', but there's no agents/nobody.toml" in p for p in problems)

    (tmp_path / "loop").mkdir()
    problems = project_problems(tmp_path / "loop", {"agents/a.toml": with_tool("b"), "agents/b.toml": with_tool("a")})
    assert any("agent tools lead back to a (a -> b -> a)" in p for p in problems)


class Slow(ScriptedLLM):
    """Takes a while to answer, and notes which threads it ran on."""

    def __init__(self, *responses, seconds=0.3):
        super().__init__(*responses)
        self.seconds = seconds
        self.threads = set()

    def chat(self, *args, **kwargs):
        import time
        self.threads.add(threading.current_thread().name)
        time.sleep(self.seconds)
        return super().chat(*args, **kwargs)


def test_several_tasks_for_a_read_only_agent_tool_run_at_the_same_time():
    import time

    explorer = Agent("explorer", Slow("found a", "found b", "found c"))
    tool = AgentTool("explore", "explorer", read_only=True)
    tool.agent = explorer
    three = LLMResponse(text="", tool_calls=[ToolCall(id=str(n), name="explore", arguments={"task": f"look {n}"})
                                             for n in range(3)])
    lead = Agent("lead", ScriptedLLM(three, "summary"), tools={"explore": tool})
    started = time.monotonic()
    assert lead.message("survey") == "summary"
    assert time.monotonic() - started < 0.8          # one at a time would take 0.9s
    assert sorted(c.result for c in lead.last_tool_calls) == ["found a", "found b", "found c"]
    assert len(explorer.llm.threads) == 3
    # The agent itself was never busy: each task ran on its own copy
    assert not explorer.busy and explorer.depth == 0


def test_an_agent_can_hand_a_task_to_an_agent_that_is_busy_elsewhere_but_not_up_its_own_chain():
    # a hands to b, b hands back to a: refused, even though a's copy is the one working
    a = Agent("a", ScriptedLLM(tool_call("to_b", task="x"), "a done"))
    b = Agent("b", ScriptedLLM(tool_call("to_a", task="y"), "b done"))
    to_b, to_a = AgentTool("to_b", "b"), AgentTool("to_a", "a")
    to_b.agent, to_a.agent = b, a
    a.tools, b.tools = {"to_b": to_b}, {"to_a": to_a}
    assert a.message("go") == "a done"
    assert "already working" in b.llm.messages[-1][-1].tool_results[0].content


def test_worktree_isolation_runs_in_parallel_and_returns_patches(tmp_path, monkeypatch):
    import subprocess
    from pathlib import Path

    from modulus.core.resources.agent import WORKSPACE_OVERRIDE
    from modulus.core.resources.tool import Function

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    (repo / "a.txt").write_text("hello\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    monkeypatch.setenv("MODULUS_CWD", str(repo))

    def edit_in_ws(filename: str, text: str) -> str:
        ws = Path(WORKSPACE_OVERRIDE.get())
        (ws / filename).write_text(text)
        return f"wrote {filename}"

    class _TaskLLM:
        def chat(self, messages, system="", tools=None, on_delta=None, timeout=None):
            if any(m.role == "tool" for m in messages):
                return LLMResponse(text="done")
            prompt = messages[0].content
            if "update a" in prompt:
                return tool_call("edit", filename="a.txt", text="changed\n")
            return tool_call("edit", filename="b.txt", text="new file\n")

    worker = Agent("worker", _TaskLLM(), tools={"edit": Function("edit", edit_in_ws)})
    tool = AgentTool("delegate", "worker", isolation="worktree")
    tool.agent = worker
    two = LLMResponse(text="", tool_calls=[
        ToolCall(id="1", name="delegate", arguments={"task": "update a"}),
        ToolCall(id="2", name="delegate", arguments={"task": "create b"}),
    ])
    lead = Agent("lead", ScriptedLLM(two, "merged"), tools={"delegate": tool})
    assert lead.message("do both") == "merged"
    results = [_delegate_result(c.result) for c in lead.last_tool_calls]
    assert [r["status"] for r in results] == ["applied", "applied"]
    assert sorted(f for r in results for f in r["files_changed"]) == ["a.txt", "b.txt"]
    assert {r["diff_stat"] for r in results} == {"1 file, +1 -1", "1 file, +1 -0"} and results[0]["tests"] is None
    # Both parallel workers' changes landed in the main workspace
    assert (repo / "a.txt").read_text() == "changed\n"
    assert (repo / "b.txt").read_text() == "new file\n"


def test_worktree_sees_uncommitted_and_untracked_and_reports_conflicts(tmp_path, monkeypatch):
    import subprocess
    from pathlib import Path

    from modulus.core.resources.agent import WORKSPACE_OVERRIDE
    from modulus.core.resources.tool import Function

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    (repo / "a.txt").write_text("line1\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    # Uncommitted edit and untracked file in the workspace before delegation
    (repo / "a.txt").write_text("line1-uncommitted\n")
    (repo / "untracked.txt").write_text("draft\n")
    monkeypatch.setenv("MODULUS_CWD", str(repo))

    seen = {}

    def inspect_and_edit(filename: str, text: str) -> str:
        ws = Path(WORKSPACE_OVERRIDE.get())
        seen["a"] = (ws / "a.txt").read_text()
        seen["untracked"] = (ws / "untracked.txt").read_text()
        (ws / filename).write_text(text)
        return f"wrote {filename}"

    worker = Agent("worker", ScriptedLLM(
        tool_call("edit", filename="a.txt", text="line1-from-worker\n"), "done",
    ), tools={"edit": Function("edit", inspect_and_edit)})
    tool = AgentTool("delegate", "worker", isolation="worktree")
    tool.agent = worker
    lead = Agent("lead", ScriptedLLM(tool_call("delegate", task="update a"), "ok"), tools={"delegate": tool})
    assert lead.message("go") == "ok"
    assert seen["a"] == "line1-uncommitted\n"
    assert seen["untracked"] == "draft\n"
    assert (repo / "a.txt").read_text() == "line1-from-worker\n"

    # Two parallel workers editing the same line: one applies, the other reports a conflict with the diff
    barrier = threading.Barrier(2)

    def edit_same_line(text: str) -> str:
        barrier.wait(timeout=5)
        ws = Path(WORKSPACE_OVERRIDE.get())
        (ws / "a.txt").write_text(text)
        return "edited"

    conflict_worker = Agent("worker", ScriptedLLM(
        tool_call("edit", text="worker-one\n"),
        tool_call("edit", text="worker-two\n"),
        "done 1",
        "done 2",
    ), tools={"edit": Function("edit", edit_same_line)})
    ctool = AgentTool("delegate", "worker", isolation="worktree")
    ctool.agent = conflict_worker
    two = LLMResponse(text="", tool_calls=[
        ToolCall(id="1", name="delegate", arguments={"task": "one"}),
        ToolCall(id="2", name="delegate", arguments={"task": "two"}),
    ])
    clead = Agent("lead", ScriptedLLM(two, "handled"), tools={"delegate": ctool})
    assert clead.message("conflict") == "handled"
    cresults = [c.result for c in clead.last_tool_calls]
    statuses = sorted(_delegate_result(r)["status"] for r in cresults)
    assert statuses == ["applied", "conflict"]
    conflict = next(r for r in cresults if _delegate_result(r)["status"] == "conflict")
    assert _delegate_result(conflict)["conflicts"] == _delegate_result(conflict)["files_changed"] != []
    assert "Nothing was applied" in conflict and "```diff" in conflict


def test_verify_rejects_unknown_isolation(tmp_path):
    from modulus.cli.commands.verify import verify_agent_tools
    from modulus.core.project import load_project

    (tmp_path / "modulus.toml").write_text("")
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "worker.toml").write_text("[agent]\nprompt = 'w'\nllm = 'm'\n[llm.m]\nprovider = 'p'\nmodel = 'x'\n[provider.p]\ntype = 'ollama'\n")
    (tmp_path / "agents" / "lead.toml").write_text(
        "[agent]\nprompt = 'l'\nllm = 'm'\ntools = ['d']\n"
        "[llm.m]\nprovider = 'p'\nmodel = 'x'\n[provider.p]\ntype = 'ollama'\n"
        "[tool.d]\ntype = 'agent'\nagent = 'worker'\nisolation = 'docker'\n"
    )
    problems = verify_agent_tools(load_project(tmp_path))
    assert any("unknown isolation 'docker'" in p for p in problems)


def test_parallel_read_only_tools_inherit_workspace_override(tmp_path):
    from modulus.core.resources.agent import WORKSPACE_OVERRIDE
    from modulus.core.resources.tool import Function

    seen = []
    lock = threading.Lock()

    def read_ws(label: str) -> str:
        with lock:
            seen.append((label, WORKSPACE_OVERRIDE.get()))
        return f"ok:{label}"

    class ReadOnlyFunction(Function):
        read_only = True

    tool = ReadOnlyFunction("read_ws", read_ws)
    three = LLMResponse(text="", tool_calls=[
        ToolCall(id=str(n), name="read_ws", arguments={"label": f"t{n}"})
        for n in range(3)
    ])
    agent = Agent("lead", ScriptedLLM(three, "done"), tools={"read_ws": tool})

    token = WORKSPACE_OVERRIDE.set(str(tmp_path))
    try:
        assert agent.message("go") == "done"
    finally:
        WORKSPACE_OVERRIDE.reset(token)

    assert len(seen) == 3
    assert all(ws == str(tmp_path) for _, ws in seen)


# ---- Phase F: background helper agents ----


def test_background_helper_returns_at_once_and_helper_result_collects():
    from modulus.core.resources.agent.helpers import helper_result
    from modulus.core.resources.tool import Function

    gate = threading.Event()

    class BlockingLLM(ScriptedLLM):
        def chat(self, messages, *args, **kwargs):
            gate.wait(timeout=5.0)
            return super().chat(messages, *args, **kwargs)

    worker = Agent("explorer", BlockingLLM("found 42"))
    explore = AgentTool("explore", "explorer", read_only=True, background=True)
    explore.agent = worker

    lead = Agent(
        "lead",
        ScriptedLLM(
            tool_call("explore", task="find the answer", background=True),
            "started helper",
        ),
        tools={"explore": explore, "helper_result": Function("helper_result", helper_result)},
    )
    reply = lead.message("go")
    assert reply == "started helper"
    start_out = lead.last_tool_calls[0].result
    assert "in background" in start_out
    # Extract helper id (hN)
    hid = start_out.split()[2]
    assert helper_result(hid, wait=0) == f"helper {hid} (explore) is still running"
    gate.set()
    collected = helper_result(hid, wait=5.0)
    assert "found 42" in collected


def _lead_with_background_helper(worker_llm, *lead_replies, tools=None):
    explore = AgentTool("explore", "explorer", read_only=True, background=True)
    explore.agent = Agent("explorer", worker_llm)
    lead = Agent("lead", ScriptedLLM(tool_call("explore", task="look", background=True), *lead_replies),
                 tools={"explore": explore, **(tools or {})})
    events = []
    lead.on_event = events.append
    return lead, events


def test_a_background_helper_reports_its_start_and_its_end_and_marks_everything_in_between():
    from modulus.core.resources.agent.helpers import get_helper
    from modulus.core.resources.tool import Function

    def wait_for_it() -> str:
        helper = get_helper(next(e["helper"] for e in events if e.get("helper")))
        assert helper is not None and helper.done.wait(timeout=5.0)
        return "ended"

    lead, events = _lead_with_background_helper(ScriptedLLM("found 42"), tool_call("wait_for_it"), "ok",
                                                tools={"wait_for_it": Function("wait_for_it", wait_for_it)})
    lead.message("go")
    hid = lead.last_tool_calls[0].result.split()[2]
    mine = [e for e in events if e.get("depth")]
    assert [e["event"] for e in mine if not e.get("in_background")] == ["step", "step_done"]
    assert all(e["helper"] == hid and e["agent"] == "explorer" for e in mine)
    start, *between, end = mine
    assert start["background"] is True and end["background"] is True and end["answer"] == "found 42"
    assert "still_running" not in end and "error" not in end and "cost" not in end
    assert between and all(e["in_background"] is True and "background" not in e for e in between)


def test_a_background_helper_that_outlives_its_caller_is_closed_before_the_reply_and_says_nothing_after():
    from modulus.core.resources.agent.helpers import helper_result

    gate = threading.Event()

    class BlockingLLM(ScriptedLLM):
        def chat(self, messages, *args, **kwargs):
            gate.wait(timeout=5.0)
            return super().chat(messages, *args, **kwargs)

    lead, events = _lead_with_background_helper(BlockingLLM("late"), "replied early")
    assert lead.message("go") == "replied early"
    ended = [e for e in events if e["event"] == "step_done"]
    assert len(ended) == 1 and ended[0]["still_running"] is True
    before = len(events)
    gate.set()
    assert "late" in helper_result(ended[0]["helper"], wait=5.0)
    assert len(events) == before


def test_a_background_helper_finishes_even_when_its_watcher_fails():
    from modulus.core.resources.agent.helpers import HelperHandle

    handle = HelperHandle(id="h", tool_name="explore", agent_name="explorer", task="t")
    said = []

    def broken(how):
        said.append(how)
        raise OSError("the screen is gone")

    handle.emit_done = broken
    handle.report_done()
    handle.report_done(still_running=True)
    assert said == [{}]


def test_background_helper_message_helper_reaches_running_helper():
    from modulus.core.resources.agent.helpers import helper_result, message_helper
    from modulus.core.resources.tool import Function

    step1_done = threading.Event()
    step2_go = threading.Event()
    seen_messages: list[list[str]] = []

    def pause_tool() -> str:
        step1_done.set()
        step2_go.wait(timeout=5.0)
        return "paused"

    class RecordingLLM(ScriptedLLM):
        def chat(self, messages, *args, **kwargs):
            seen_messages.append([m.content for m in messages if m.role == "user"])
            return super().chat(messages, *args, **kwargs)

    worker = Agent(
        "explorer",
        RecordingLLM(tool_call("pause_tool"), "saw steering"),
        tools={"pause_tool": Function("pause_tool", pause_tool)},
    )
    explore = AgentTool("explore", "explorer", read_only=True, background=True)
    explore.agent = worker

    lead = Agent(
        "lead",
        ScriptedLLM(
            tool_call("explore", task="initial task", background=True),
            "launched",
        ),
        tools={"explore": explore},
    )
    lead.message("go")
    hid = lead.last_tool_calls[0].result.split()[2]
    assert step1_done.wait(timeout=5.0)
    assert "sent message" in message_helper(hid, "also check bar.py")
    step2_go.set()
    out = helper_result(hid, wait=5.0)
    assert "saw steering" in out
    assert any("also check bar.py" in turn for turn in seen_messages)


def test_background_helper_stop_helper_stops_it():
    from modulus.core.resources.agent.helpers import helper_result, stop_helper
    from modulus.core.resources.tool import Function

    started = threading.Event()
    release = threading.Event()

    def slow_tool() -> str:
        started.set()
        release.wait(timeout=5.0)
        return "done"

    worker = Agent(
        "explorer",
        ScriptedLLM(tool_call("slow_tool"), "finished"),
        tools={"slow_tool": Function("slow_tool", slow_tool)},
    )
    explore = AgentTool("explore", "explorer", read_only=True, background=True)
    explore.agent = worker

    lead = Agent(
        "lead",
        ScriptedLLM(tool_call("explore", task="long search", background=True), "ok"),
        tools={"explore": explore},
    )
    lead.message("go")
    hid = lead.last_tool_calls[0].result.split()[2]
    assert started.wait(timeout=5.0)
    stop_msg = stop_helper(hid)
    assert "stopped" in stop_msg
    release.set()
    res = helper_result(hid, wait=5.0)
    assert res == "" or "stopped" in res.lower()


def test_background_read_only_helper_outliving_reply_delivers_via_inbox():
    from modulus.core.resources.inbox import TaskInbox, with_inbox

    gate = threading.Event()
    delivered: list[str] = []
    delivered_ev = threading.Event()

    def on_deliver(msg: str) -> None:
        delivered.append(msg)
        delivered_ev.set()

    inbox = TaskInbox(on_deliver)

    class BlockingLLM(ScriptedLLM):
        def chat(self, messages, *args, **kwargs):
            gate.wait(timeout=5.0)
            return super().chat(messages, *args, **kwargs)

    worker = Agent("explorer", BlockingLLM("async findings"))
    explore = AgentTool("explore", "explorer", read_only=True, background=True)
    explore.agent = worker
    lead = Agent(
        "lead",
        ScriptedLLM(tool_call("explore", task="check later", background=True), "replied early"),
        tools={"explore": explore},
    )

    with with_inbox(inbox):
        assert lead.message("go") == "replied early"
        # While still running, it shows in /watchers
        watchers = inbox.list_watchers()
        assert any("helper" in w["kind"] and "explore" in w["label"] for w in watchers)
        gate.set()
        assert delivered_ev.wait(timeout=5.0)

    assert len(delivered) == 1
    assert "[automatic] helper" in delivered[0]
    assert "(explore) finished:" in delivered[0]
    assert "async findings" in delivered[0]


def test_a_background_helper_that_fails_after_the_reply_does_not_wake_the_task():
    """Its failure would start a request with nothing to do but report it, carrying on whatever was unfinished."""
    from modulus.core.resources.inbox import TaskInbox, with_inbox

    gate, finished = threading.Event(), threading.Event()
    delivered: list[str] = []
    inbox = TaskInbox(delivered.append)

    class FailingLLM(ScriptedLLM):
        def chat(self, messages, *args, **kwargs):
            gate.wait(timeout=5.0)
            try:
                raise AttributeError("'_CombinedEvent' object has no attribute 'wait'")
            finally:
                finished.set()

    worker = Agent("explorer", FailingLLM("never"))
    explore = AgentTool("explore", "explorer", read_only=True, background=True)
    explore.agent = worker
    lead = Agent("lead", ScriptedLLM(tool_call("explore", task="look", background=True), "replied early"),
                 tools={"explore": explore})
    with with_inbox(inbox):
        assert lead.message("go") == "replied early"
        gate.set()
        assert finished.wait(timeout=5.0)
        time.sleep(0.3)
    assert delivered == []


def test_background_worktree_delegate_waited_for_and_applied_at_step_end(tmp_path):
    import subprocess

    from modulus.core.resources.agent import WORKSPACE_OVERRIDE
    from modulus.core.resources.tool import Function

    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "a.txt").write_text("before\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    def edit_file_in_ws() -> str:
        ws = WORKSPACE_OVERRIDE.get()
        assert ws is not None
        import pathlib
        import time

        time.sleep(0.15)
        (pathlib.Path(ws) / "a.txt").write_text("after\n")
        return "edited"

    worker = Agent(
        "worker",
        ScriptedLLM(tool_call("edit_file_in_ws"), "done editing"),
        tools={"edit_file_in_ws": Function("edit_file_in_ws", edit_file_in_ws)},
    )
    delegate = AgentTool("delegate", "worker", isolation="worktree", background=True)
    delegate.agent = worker
    lead = Agent(
        "lead",
        ScriptedLLM(tool_call("delegate", task="update a.txt", background=True), "lead done"),
        tools={"delegate": delegate},
    )
    events = []
    lead.on_event = events.append

    token = WORKSPACE_OVERRIDE.set(str(tmp_path))
    try:
        assert lead.message("go") == "lead done"
    finally:
        WORKSPACE_OVERRIDE.reset(token)

    # The worktree helper was waited for before lead.message returned and its diff applied
    assert (tmp_path / "a.txt").read_text() == "after\n"
    assert any(
        e.get("event") == "tool" and "waiting for helper" in str(e.get("summary", ""))
        for e in events
    )


def test_background_helper_costs_land_in_caller_budget():
    from modulus.core.resources.agent.helpers import helper_result

    class PricedLLM(ScriptedLLM):
        price = {"input": 1_000_000.0, "output": 1_000_000.0}

    worker_llm = PricedLLM(LLMResponse(text="done", input_tokens=1, output_tokens=1))
    worker = Agent("explorer", worker_llm)
    explore = AgentTool("explore", "explorer", read_only=True, background=True)
    explore.agent = worker

    lead_llm = PricedLLM(
        LLMResponse(
            text="",
            tool_calls=[ToolCall(id="1", name="explore", arguments={"task": "t", "background": True})],
            input_tokens=1,
            output_tokens=0,
        ),
        LLMResponse(text="ok", input_tokens=1, output_tokens=0),
    )
    lead = Agent("lead", lead_llm, tools={"explore": explore}, max_cost=10.0)
    lead.message("go")
    hid = lead.last_tool_calls[0].result.split()[2]
    helper_result(hid, wait=5.0)
    assert lead.budget is not None
    assert abs(lead.budget.spent - 4.0) < 1e-6


def test_a_worktree_helper_says_plainly_when_nothing_reached_the_workspace(tmp_path, monkeypatch):
    import subprocess
    from pathlib import Path

    from modulus.core.resources.agent import WORKSPACE_OVERRIDE
    from modulus.core.resources.tool import Function

    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "T"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    (repo / ".gitignore").write_text("build/\n*.log\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    monkeypatch.setenv("MODULUS_CWD", str(repo))

    def write(filename: str) -> str:
        path = Path(WORKSPACE_OVERRIDE.get()) / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n")
        return f"wrote {filename}"

    worker = Agent("worker", ScriptedLLM(tool_call("write", filename="build/out.bin"),
                                         tool_call("write", filename="run.log"), "All done, files written"),
                   tools={"write": Function("write", write)})
    tool = AgentTool("delegate", "worker", isolation="worktree")
    tool.agent = worker
    lead = Agent("lead", ScriptedLLM(tool_call("delegate", task="build it"), "ok"), tools={"delegate": tool})
    lead.message("go")
    result = lead.last_tool_calls[0].result
    found = _delegate_result(result)
    assert found["status"] == "no_changes" and found["files_changed"] == []
    assert set(found["not_applied"]) == {"build/out.bin", "run.log"}
    assert not (repo / "build").exists()


def test_a_helper_that_isnt_to_apply_its_changes_only_hands_back_a_patch(tmp_path, monkeypatch):
    import subprocess
    from pathlib import Path

    from modulus.core.resources.agent import WORKSPACE_OVERRIDE
    from modulus.core.resources.tool import Function

    folder = tmp_path / "work"
    folder.mkdir()
    (folder / "a.txt").write_text("one\n")
    monkeypatch.setenv("MODULUS_CWD", str(folder))

    def write(text: str) -> str:
        (Path(WORKSPACE_OVERRIDE.get() or folder) / "a.txt").write_text(text)
        return "wrote it"

    def delegate(text):
        tool = AgentTool("delegate", "worker", isolation="worktree", apply=False)
        tool.agent = Agent("worker", ScriptedLLM(tool_call("write", text=text), "Done"),
                           tools={"write": Function("write", write)})
        lead = Agent("lead", ScriptedLLM(tool_call("delegate", task="change it"), "ok"), tools={"delegate": tool})
        lead.message("go")
        return lead.last_tool_calls[0]

    # Outside a repository there's no worktree to keep the change in, so it isn't made
    refused = delegate("two\n")
    assert refused.is_error and "needs a git repository" in refused.result
    assert (folder / "a.txt").read_text() == "one\n"

    for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "T"],
                 ["add", "."], ["commit", "-q", "-m", "init"]):
        subprocess.run(["git", "-C", str(folder), *args], check=True)
    result = delegate("two\n").result
    assert '"status": "patch"' in result and '"files_changed": ["a.txt"]' in result and "+two" in result
    assert (folder / "a.txt").read_text() == "one\n"
    # One too long to be worth sending is only counted
    result = delegate("long\n" * 10_000).result
    assert "isn't shown" in result and len(result) < 1000


@pytest.mark.parametrize("settings, problem", [("apply = false", "needs isolation"),
                                               ("isolation = 'worktree'\napply = 'no'", "must be true or false"),
                                               ("isolation = 'worktree'\napply = false", None)])
def test_verify_checks_apply_on_an_agent_tool(tmp_path, settings, problem):
    from modulus.core.project import load_project
    from modulus.core.verify.agents import verify_agent_tools

    (tmp_path / "modulus.toml").write_text("")
    (tmp_path / "agents").mkdir()
    model = "llm = 'm'\n{}[llm.m]\nprovider = 'p'\nmodel = 'x'\n[provider.p]\ntype = 'ollama'\n"
    (tmp_path / "agents/worker.toml").write_text("[agent]\nprompt = 'w'\n" + model.format(""))
    (tmp_path / "agents/lead.toml").write_text("[agent]\nprompt = 'l'\n" + model.format("tools = ['d']\n")
                                               + f"[tool.d]\ntype = 'agent'\nagent = 'worker'\n{settings}\n")
    problems = verify_agent_tools(load_project(tmp_path))
    assert (len(problems) == 1 and problem in problems[0]) if problem else problems == []


def test_arguments_a_smaller_model_sends_as_text_are_read_as_what_the_schema_wants():
    from modulus.core.resources.tool import ToolArgumentError, validate_arguments

    schema = {"type": "object", "properties": {
        "paths": {"type": "array", "items": {"type": "string"}},
        "options": {"type": "object"},
        "count": {"type": "integer"}}}
    assert validate_arguments({"paths": '["tests/test_ledger.py"]'}, schema) == {"paths": ["tests/test_ledger.py"]}
    assert validate_arguments({"paths": "tests/test_ledger.py"}, schema) == {"paths": ["tests/test_ledger.py"]}
    assert validate_arguments({"options": '{"verbose": true}'}, schema) == {"options": {"verbose": True}}
    assert validate_arguments({"count": "3"}, schema) == {"count": 3}
    flag = {"type": "object", "properties": {"background": {"type": "boolean"}}}
    assert validate_arguments({"background": "True"}, flag) == {"background": True}
    assert validate_arguments({"background": "false"}, flag) == {"background": False}
    with pytest.raises(ToolArgumentError):
        validate_arguments({"background": "maybe"}, flag)
    with pytest.raises(ToolArgumentError):
        validate_arguments({"paths": '[1, 2]'}, schema)           # still checked against the items' type
    with pytest.raises(ToolArgumentError):
        validate_arguments({"options": "verbose"}, schema)        # not JSON: no guessing for objects


def _delegate_result(text: str) -> dict:
    """The structured line a worktree delegate's result ends with."""
    import json

    from modulus.core.resources.agent.subagent import RESULT_TAG
    line = next(ln for ln in text.splitlines() if ln.startswith(RESULT_TAG))
    return json.loads(line[len(RESULT_TAG):])


def test_a_delegate_result_reports_the_helpers_last_test_run():
    from types import SimpleNamespace

    from modulus.core.resources.agent.subagent import _diff_stat, _last_tests

    calls = [SimpleNamespace(name="run_tests", result="$ pytest\nResult: 1 failed, 3 passed", is_error=False),
             SimpleNamespace(name="read_file", result="x", is_error=False),
             SimpleNamespace(name="run_tests", result="$ pytest\nResult: 4 passed", is_error=False)]
    assert _last_tests(SimpleNamespace(last_tool_calls=calls)) == "4 passed"
    assert _last_tests(SimpleNamespace(last_tool_calls=calls[1:2])) is None
    assert _diff_stat("3\t1\ta.py\n-\t-\timg.png\n") == "2 files, +3 -1"
