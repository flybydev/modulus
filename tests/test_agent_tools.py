# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Agent tools (`[tool.x] type = "agent"`): one agent handing a task to another and getting its answer back."""
import threading

import pytest

from modulus.core.resources.agent import Agent, AgentTool, Stopped
from modulus.core.resources.llm.messages import LLMResponse, ToolCall

from tests.test_flow import AGENT, project_problems
from tests.test_memory import ScriptedLLM, tool_call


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
    (tmp_path / "flows/f.toml").write_text('[flow]\n[step.lead]\nagent = "lead"\n')
    project = load_project(tmp_path)
    assert project.flow_agents(["f"]) == ["lead", "worker"]
    _, agents, _ = build_flows(project, ["f"])
    assert agents["lead"].tools["ask_worker"].agent is agents["worker"]


def test_verify_checks_the_agent_exists_and_chains_dont_loop(tmp_path):
    tool = '\n[tool.t]\ntype = "agent"\nagent = "{}"\n'
    with_tool = lambda target: AGENT.replace("[agent]", '[agent]\ntools = ["t"]') + tool.format(target)
    (tmp_path / "missing").mkdir()
    problems = project_problems(tmp_path / "missing", {"agents/a.toml": with_tool("nobody")})
    assert any("hands tasks to agent 'nobody', but there's no agents/nobody.toml" in p for p in problems)

    (tmp_path / "loop").mkdir()
    problems = project_problems(tmp_path / "loop", {"agents/a.toml": with_tool("b"), "agents/b.toml": with_tool("a")})
    assert any("agent tools lead back to a (a -> b -> a)" in p for p in problems)
