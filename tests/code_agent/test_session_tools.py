# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a session keeps for its agent: its folder, its todo list, its plan, and the hooks around its tools."""
import json

import pytest
from code_tools import todos

from modulus.core.resources.human import asking
from tests.support.fakes import ScriptedLLM, tool_call
from tests.support.tool_parts import code


def test_a_session_folder_is_the_agents_own_across_requests(repo, tmp_path, monkeypatch):
    from modulus.core.resources.agent import WORKSPACE_OVERRIDE
    from modulus.core.resources.human import asking
    from modulus.core.sessions.bus import with_session_context

    monkeypatch.setenv("MODULUS_HOME", str(tmp_path / "home"))
    asked = []

    def person(question, choices):
        asked.append(question)
        return "no"
    worktree = tmp_path / "wt"
    worktree.mkdir()
    with with_session_context("abc123def456", 1, str(repo)), asking(person):
        inside = WORKSPACE_OVERRIDE.set(str(worktree))
        try:
            now = code("now")()
            folder = (tmp_path / "home" / ".modulus" / "session-files" / "abc123def456").resolve()
            assert f"Your session folder: {folder}" in now
            # Written in one request's worktree, read in the next, without a question
            code("write_file")(str(folder / "brief.md"), "Task 3: /permissions mode\n")
            assert "Task 3" in code("read_file")(str(folder / "brief.md"))
            # Nothing else outside the worktree opens up: that still asks, and "no" refuses
            with pytest.raises(ValueError):
                code("write_file")(str(tmp_path / "elsewhere.md"), "x\n")
        finally:
            WORKSPACE_OVERRIDE.reset(inside)
    assert len(asked) == 1 and "elsewhere.md" in asked[0]


def test_a_new_task_starts_without_the_last_tasks_todo_list(repo):
    from types import SimpleNamespace

    code("todo_write")(["[x] Old task"])
    code("baseline")("fix it", SimpleNamespace(outputs={"route": '{"route": "task"}'}))
    assert "Old task" not in code("now")()


def test_a_plan_request_changes_nothing_until_the_person_approves_the_plan(repo):
    from types import SimpleNamespace

    assert json.loads(code("route_rules")("@plan add a subtract function"))["route"] == "plan"
    rules = SimpleNamespace(outputs={"rules": code("route_rules")("@plan add subtract")})
    assert json.loads(code("route")("", rules))["route"] == "plan"
    started = json.loads(code("baseline")("@plan add subtract", SimpleNamespace(outputs={"route": '{"route": "plan"}'})))
    assert "approve" in started["plan_first"]

    code("read_file")("pkg/calc.py")
    with pytest.raises(ValueError, match="this is a @plan request"):
        code("edit_file")("pkg/calc.py", "a - b", "a + b")
    with asking(lambda question, choices: "change it: use a new file"):
        assert code("ask_user")("Plan: 1. fix add. Approve?", ["approve", "change it"]).startswith("change it")
    with pytest.raises(ValueError, match="this is a @plan request"):
        code("write_file")("pkg/sub.py", "x = 1\n")
    with asking(lambda question, choices: "approve"):
        assert "carry it out now" in code("ask_user")("Plan: 1. fix add. Approve?", ["approve", "change it"])
    assert code("edit_file")("pkg/calc.py", "a - b", "a + b").startswith("Edited")

    # With no one to approve it, the plan is the answer
    code("baseline")("@plan more", SimpleNamespace(outputs={"route": '{"route": "plan"}'}))
    with pytest.raises(ValueError, match="report the plan as your answer"):
        code("ask_user")("Approve?", ["approve", "change it"])


def _hooked_agent(tmp_path, repo, *tables):
    from modulus.core.hooks import HookSet
    from modulus.core.resources.agent import Agent
    from modulus.core.resources.tool import Function
    proj = tmp_path / "hookproj"
    proj.mkdir()
    (proj / "hooks.toml").write_text("".join(tables))
    tools = {n: Function(n, code(n)) for n in ("run_command", "read_file", "edit_file")}
    hooks = HookSet.for_project(proj, lambda: str(repo))
    return lambda *replies: (lambda llm: (Agent("a", llm, "p", tools=tools, hooks=hooks), llm))(ScriptedLLM(*replies))


def test_hooks_gate_and_follow_the_coders_real_tools(repo, tmp_path):
    block = '[[hook]]\nevent = "pre_tool"\nmatch = "run_command"\ncommand = "echo no >&2; exit 2"\n'
    after = '[[hook]]\nevent = "post_tool"\nmatch = "edit_file"\ncommand = "echo lint-diagnostics"\n'
    make = _hooked_agent(tmp_path, repo, block, after)
    agent, llm = make(tool_call("run_command", command="touch made-by-command"), tool_call("read_file", path="pkg/calc.py"),
                      tool_call("edit_file", path="pkg/calc.py", old="a - b", new="a + b"), "done")
    with asking(lambda q, c=None: "yes"):
        agent.message("go")
    assert not (repo / "made-by-command").exists()
    assert "blocked by a hook" in str(llm.messages[1][-1])
    assert "return a + b" in (repo / "pkg/calc.py").read_text()
    assert "Edited pkg/calc.py" in str(llm.messages[3][-1]) and "lint-diagnostics" in str(llm.messages[3][-1])


def test_the_todo_list_survives_a_restart(repo):
    code("todo_write")(["[x] Read the parser", "[>] Add the check", "[ ] Run the tests"])
    todos._todos.clear()      # a new process: nothing in memory
    shown = code("now")()
    assert "[>] Add the check" in shown and "[ ] Run the tests" in shown
    # A new task starts with no list
    code("todo_write")([])
    todos._todos.clear()
    assert "todo list" not in code("now")()
