# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The home project (~/.modulus), choosing a deployment, terminal nodes and the terminal chat, and the
flow builder that `modulus init` installs.
"""
import io
import json
import os
from pathlib import Path

import pytest
from rich.console import Console
from typer.testing import CliRunner

from modulus.cli.commands.init import init_home
from modulus.cli.main import app
from modulus.cli.pick import choose_deployment
from modulus.core.build import build_providers, load_function
from modulus.core.parser import TomlParser
from modulus.core.project import HOME_ENV, find_root, load_project
from modulus.core.resources.agent import Agent, _event_arguments
from modulus.core.resources.deployment import Deployment
from modulus.core.resources.flow import Flow
from modulus.core.resources.runtime.terminal import TerminalChat, short_args
from modulus.core.resources.tool import Function, function

from tests.test_flow import AGENT, agents, project_problems
from tests.test_memory import ScriptedLLM, tool_call


# ----------------------------
# Where the project is
# ----------------------------

def test_the_project_is_the_one_named_else_here_else_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv(HOME_ENV, str(home))
    monkeypatch.chdir(tmp_path)
    assert find_root() == home
    (tmp_path / "modulus.toml").write_text("")
    assert find_root() == tmp_path
    assert find_root(tmp_path / "other") == tmp_path / "other"


def test_commands_run_in_the_home_project(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv(HOME_ENV, str(home))
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    result = runner.invoke(app, ["verify"])
    assert result.exit_code == 1 and "modulus init" in result.output

    result = runner.invoke(app, ["init", "--ollama", "http://10.0.0.5:11434"])
    assert result.exit_code == 0, result.output
    assert {p.relative_to(home).as_posix() for p in home.rglob("*") if p.is_file()} == {
        "modulus.toml", "agents/builder.toml", "flows/build.toml", "deployments/builder.toml",
        "prompts/builder.prompt", "functions/builder.py"}
    assert 'OLLAMA_URL = "http://10.0.0.5:11434"' in (home / "modulus.toml").read_text()

    # From anywhere, verify checks the home project
    result = runner.invoke(app, ["verify"])
    assert result.exit_code == 0 and "1 agents, 1 flows, 1 deployments" in result.output
    assert "already set up" in runner.invoke(app, ["init"]).output


def test_provider_settings_can_come_from_vars(tmp_path):
    project = '[vars]\nOLLAMA_URL = "http://10.0.0.5:11434"\n'
    agent = AGENT.replace('type = "ollama"', 'type = "ollama"\nbase_url = "@var:OLLAMA_URL"')
    assert project_problems(tmp_path, {"agents/x.toml": agent, "modulus.toml": project}) == []
    loaded = load_project(tmp_path)
    assert build_providers(loaded.agent_resources("x"))["p"].host == "http://10.0.0.5:11434"

    (tmp_path / "other").mkdir()
    problems = project_problems(tmp_path / "other", {"agents/x.toml": agent})
    assert any("has no OLLAMA_URL" in p for p in problems), problems


# ----------------------------
# Choosing a deployment
# ----------------------------

def two_deployments(tmp_path):
    files = {"agents/x.toml": AGENT, "flows/f.toml": '[step.a]\nagent = "x"',
             "deployments/default.toml": '[terminal.t]\ninput = "f"\n[flow.f]\ninput = "t"',
             "deployments/web.toml": '[deployment]\nport = 9100\ndescription = "On the web"\n'
                                     '[chat.c]\ninput = "f"\n[flow.f]\ninput = "c"'}
    assert project_problems(tmp_path, files) == []
    return load_project(tmp_path)


def test_choose_a_deployment(tmp_path, capsys):
    project = two_deployments(tmp_path)
    assert choose_deployment(project, "web", "run") == "web"
    assert choose_deployment(project, "nope", "run") is None
    assert choose_deployment(project, None, "run", interactive=False) is None
    assert "modulus run <name>" in capsys.readouterr().out

    answers = iter(["9", "2"])
    assert choose_deployment(project, None, "run", ask=lambda _: next(answers), interactive=True) == "web"
    listing = capsys.readouterr().out
    assert "terminal → f" in listing and "chat :9100 → f  On the web" in listing and "from 1 to 2" in listing
    assert choose_deployment(project, None, "run", ask=lambda _: "", interactive=True) == "default"
    assert choose_deployment(project, None, "run", ask=lambda _: "web", interactive=True) == "web"

    del project.deployments["web"]
    assert choose_deployment(project, None, "run", interactive=False) == "default"


def test_the_editor_shows_one_deployments_files(tmp_path):
    from modulus.editor.server import Project as EditorProject

    two_deployments(tmp_path)
    (tmp_path / "agents/unused.toml").write_text(AGENT)
    focus = EditorProject(tmp_path, "web").library()["focus"]
    assert focus == {"deployment": "web", "flows": ["f"], "agents": ["x"]}
    assert EditorProject(tmp_path).library()["focus"] is None


# ----------------------------
# Terminal nodes
# ----------------------------

@pytest.mark.parametrize("deployment, message", [
    ('[terminal.t]\ninput = "f"\n[flow.f]\ninput = "q"\n[text.q]\ntext = "hi"', "never respond"),
    ('[terminal.t]\ninput = "f"\n[terminal.u]\ninput = "f"\n[flow.f]\ninput = ["t", "u"]', "only chat in one terminal"),
])
def test_verify_terminal_nodes(tmp_path, deployment, message):
    problems = project_problems(tmp_path, {"agents/x.toml": AGENT, "flows/f.toml": '[step.a]\nagent = "x"',
                                           "deployments/d.toml": deployment})
    assert any(message in p for p in problems), problems


@function("Read a file")
def read_file(path: str) -> str:
    return "def word_count(text):\n    return len(words(text))\n"


def terminal_chat(*explainer_replies):
    team = {"explainer": Agent("explainer", ScriptedLLM(*explainer_replies),
                               tools={"read_file": Function("read_file", read_file)})}
    parser = TomlParser()
    flows = {"ask": Flow(parser.parse_flow_text("ask", '[step.explainer]\nagent = "explainer"'), team)}
    config = parser.parse_deployment_text("demo", '[terminal.main]\ntitle = "Ask"\ninput = "ask"\n[flow.ask]\ninput = "main"')

    class Source:
        deployment = Deployment(config, flows)
        reloads = []

        def reload(self):
            self.reloads.append(1)
            return {"ok": False, "problems": ["agents/explainer.toml: something's off"]}

    out = io.StringIO()
    chat = TerminalChat(Source(), "main", console=Console(file=out, width=100, color_system=None))
    return chat, out, team


def test_the_terminal_chat_shows_steps_tools_and_the_reply():
    chat, out, team = terminal_chat(tool_call("read_file", path="textstats.py"), "It returns **0**.")
    event = chat.send("what does word_count return for ''?")
    text = out.getvalue()
    assert event.response == "It returns **0**."
    assert "this runs the previous version" in text and "something's off" in text   # the reload failed
    assert "⏺ explainer" in text and "read_file(textstats.py)" in text and "⎿  def word_count(text):" in text
    assert "It returns 0." in text and "1 step" in text
    # The request went in through the terminal node, with the chat's session
    assert team["explainer"].llm.messages[0][-1].content == "what does word_count return for ''?"

    chat.handle("/trace")
    assert "flow ask" in out.getvalue() and "return len(words(text))" in out.getvalue()


def test_terminal_commands():
    chat, out, _ = terminal_chat()
    session = chat.session_id
    assert chat.handle("/new") and chat.session_id != session
    assert chat.handle("/thinking") and chat.show_thinking
    assert chat.handle("/help") and "/trace" in out.getvalue()
    assert chat.handle("/bogus") and "Unknown command" in out.getvalue()
    assert chat.handle("/quit") is False


def test_tool_calls_are_shown_by_what_theyre_about():
    assert short_args('{"path": "agents/a.toml", "content": "[agent]"}') == "agents/a.toml, …"
    assert short_args('{"city": "Paris"}') == "Paris"
    assert short_args('{"a": 1, "b": [2]}') == "a=1, b=[2]"
    # Long values are shortened one by one, so the JSON stays whole and the path still shows
    arguments = _event_arguments({"content": "x" * 5000, "path": "agents/a.toml"}, None)
    assert json.loads(arguments)["path"] == "agents/a.toml"
    assert short_args(arguments) == "agents/a.toml, …"


# ----------------------------
# The flow builder
# ----------------------------

@pytest.fixture
def builder_home(tmp_path, monkeypatch):
    init_home(tmp_path / "home")
    monkeypatch.chdir(tmp_path / "home")
    return tmp_path / "home"


def tools():
    return {n: load_function(f"functions/builder.{n}")
            for n in ("list_project", "read_file", "write_file", "check_project", "baseline", "check")}


@pytest.mark.parametrize("path, content, message", [
    ("agents/builder.toml", "x", "builder's own files"),
    ("../elsewhere.toml", "x", "isn't inside the project"),
    ("notes/x.txt", "x", "Files go directly in one of"),
    ("agents/bad name.toml", "x", "isn't a valid name"),
    ("agents/broken.toml", "[agent\n", "can't be read"),
    ("prompts/a.prompt", "[agent]\nllm = 'x'", "that's a TOML file, not a prompt"),
    ("functions/a.py", "def f(:\n", "syntax error"),
])
def test_the_builder_cant_write_bad_files(builder_home, path, content, message):
    with pytest.raises(ValueError, match=message):
        tools()["write_file"](path, content)


def test_the_builder_writes_files_and_hears_whats_wrong(builder_home):
    t = tools()
    before = t["baseline"]("")
    result = t["write_file"]("flows/quiz.toml", '[step.a]\nagent = "quizzer"')
    assert result.startswith("Created flows/quiz.toml") and "agent 'quizzer', which doesn't exist" in result

    class Ctx:
        outputs = {"baseline": before}
    verdict = json.loads(t["check"]("", Ctx()))
    assert verdict["ok"] is False and verdict["problems"] == ["flows/quiz.toml: Step 'a' uses agent 'quizzer', "
                                                              "which doesn't exist (agents/quizzer.toml)"]
    assert t["write_file"]("agents/quizzer.toml", AGENT) == "Created agents/quizzer.toml."
    assert json.loads(t["check"]("", Ctx())) == {"ok": True}
    assert "quizzer" in t["list_project"]() and t["read_file"]("agents/quizzer.toml").startswith("\n[agent]")
    assert t["check_project"]() == "No problems."


def test_the_build_flow_sends_the_builder_back_until_its_work_checks_out(builder_home):
    from modulus.core.build import build_flows
    from modulus.core.project import load_project

    project = load_project(".")
    flows, built, _ = build_flows(project, ["build"])
    agent_toml = (Path(__file__).parent / "test_flow.py").read_text().split('AGENT = """')[1].split('"""')[0]
    built["builder"].llm = ScriptedLLM(
        tool_call("write_file", path="flows/quiz.toml", content='[step.a]\nagent = "quizzer"'), "Made a quiz flow.",
        tool_call("write_file", path="agents/quizzer.toml", content=agent_toml), "Added its agent too.")
    result = flows["build"].run("make a quiz")
    assert [e["step"] for e in result.trace] == ["baseline", "builder", "check", "builder", "check", "done"]
    assert result.output == "Added its agent too."
