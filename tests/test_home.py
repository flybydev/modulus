# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The home project (~/.modulus), choosing a deployment, terminal nodes and the terminal chat, and
Modulus Flow that the first run installs.
"""
import importlib
import io
import json
import shutil
import tomllib
from pathlib import Path

import pytest
from rich.console import Console
from typer.testing import CliRunner

from modulus.cli.commands.init import HOME_TEMPLATE, init_home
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
from tests.fakes import ScriptedLLM, tool_call
from tests.test_flow import AGENT, project_problems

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
    # The first command that needs the home project creates it
    result = runner.invoke(app, ["verify"])
    assert result.exit_code == 0 and (home / "modulus.toml").is_file(), result.output
    import shutil
    monkeypatch.chdir(tmp_path)
    shutil.rmtree(home)

    result = runner.invoke(app, ["update", "--home-only", "--ollama", "http://10.0.0.5:11434"])
    assert result.exit_code == 0, result.output
    codes = ["code", "code_ask", "code_commit", "code_explore", "code_quick", "code_review", "code_triage", "code_worker", "coordinator", "modulus"]
    code_tools = ["__init__.py", "escalate.py", "job.py", "minor_edits.py", "state.py", "files.py", "line_matcher.py", "permissions.py", "shell.py", "shell_read.py", "shell_danger.py", "shell_calls.py", "shell_rules.py", "shell_approve.py", "rex.py", "web.py", "git_flow.py", "stopping.py", "static_checks.py", "change_since.py", "held_back.py", "weakened.py", "choosing_tests.py", "running_tests.py", "told.py", "routing.py", "commit_step.py", "verify_merged.py", "asks.py", "checking.py", "commit_message.py", "meta.py", "helpers.py", "sessions.py", "claude.py", "repomap.py", "rewind.py", "update.py", "diagnostics.py", "impact.py", "language_server.py", "approval_eval.py", "review.py", "suite_watch.py", "pytest_progress.py", "last_change.py", "risks.py", "changes.py", "stopped_work.py", "ownership.py", "git_reach.py"]
    assert {p.relative_to(home).as_posix() for p in home.rglob("*") if p.is_file() and ".modulus" not in p.parts} == {
        "AGENTS.md", "modulus.toml", "agents/flow.toml", "flows/building.toml", "flows/flow.toml",
        "prompts/flow.prompt", "functions/flow.py", "functions/web.py", "functions/documents.py",
        "functions/code.py", "flows/code.toml", "flows/coding.toml", "flows/modulus.toml", "flows/working.toml",
        *(f"functions/code_tools/{n}" for n in code_tools),
        "agents/flow_review.toml", "prompts/flow_review.prompt", "prompts/unattended_classifier.prompt", "prompts/code_uncommitted.prompt",
        "skills/new-skill/SKILL.md", "skills/commit/SKILL.md",
        *(f"agents/{n}.toml" for n in codes), *(f"prompts/{n}.prompt" for n in codes)}
    assert 'OLLAMA_URL = "http://10.0.0.5:11434"' in (home / "modulus.toml").read_text()

    # From anywhere, verify checks the home project
    result = runner.invoke(app, ["verify"])
    assert result.exit_code == 0 and "12 agents, 6 flows" in result.output

    # update keeps edits and adds what's missing; --reset-home replaces the files, and keeps modulus.toml
    (home / "prompts/flow.prompt").write_text("old")
    (home / "functions/web.py").unlink()
    result = runner.invoke(app, ["update", "--home-only"])
    assert "functions/web.py: added" in result.output and (home / "prompts/flow.prompt").read_text() == "old"
    result = runner.invoke(app, ["update", "--home-only", "--reset-home"])
    assert "~ prompts/flow.prompt" in result.output
    assert (home / "prompts/flow.prompt").read_text() != "old"
    assert 'OLLAMA_URL = "http://10.0.0.5:11434"' in (home / "modulus.toml").read_text()


def test_init_points_to_update(tmp_path, monkeypatch):
    monkeypatch.setenv(HOME_ENV, str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["init", "--update"])
    assert "modulus update" in result.output and "Usage" not in result.output
    assert not (tmp_path / "home").exists()


def test_provider_settings_can_come_from_vars(tmp_path):
    project = '[vars]\nOLLAMA_URL = "http://10.0.0.5:11434"\n'
    agent = AGENT.replace('type = "ollama"', 'type = "ollama"\nbase_url = "@var:OLLAMA_URL"')
    assert project_problems(tmp_path, {"agents/x.toml": agent, "modulus.toml": project}) == []
    loaded = load_project(tmp_path)
    assert build_providers(loaded.agent_resources("x"))["p"].host == "http://10.0.0.5:11434"

    (tmp_path / "other").mkdir()
    problems = project_problems(tmp_path / "other", {"agents/x.toml": agent})
    assert any("has no OLLAMA_URL" in p for p in problems), problems


def test_quick_agent_uses_its_own_tier_defaulting_to_cheap():
    home = Path(__file__).parent.parent / "modulus" / "templates" / "home"
    project = load_project(home)
    for name in ("PROVIDER", "MODEL", "PROVIDER_BASE_URL"):
        assert project.vars.values[f"{name}_QUICK"] == f"@var:{name}_CHEAP"
    assert project.vars.values["EFFORT_QUICK"] == "@var:EFFORT_CHEAP"
    quick = tomllib.loads((home / "agents" / "code_quick.toml").read_text(encoding="utf-8"))
    assert quick["provider"]["main"]["type"] == "@var:PROVIDER_QUICK"
    assert quick["provider"]["main"]["base_url"] == "@var:PROVIDER_BASE_URL_QUICK"
    assert quick["llm"]["cheap"]["model"] == "@var:MODEL_QUICK"
    assert quick["llm"]["cheap"]["effort"] == "@var:EFFORT_QUICK"
    assert project.resolve("@var:MODEL_QUICK") == project.resolve("@var:MODEL_CHEAP")

    # Setting the QUICK var moves the quick agent without moving the cheap tier
    project.vars.values["MODEL_QUICK"] = "claude-haiku-5-5"
    assert project.resolve("@var:MODEL_QUICK") == "claude-haiku-5-5"
    assert project.resolve("@var:MODEL_CHEAP") != "claude-haiku-5-5"


# ----------------------------
# Choosing a flow to run
# ----------------------------

def two_apps(tmp_path):
    files = {"agents/x.toml": AGENT, "flows/f.toml": '[node.a]\nagent = "x"',
             "flows/default.toml": '[node.t]\ntype = "terminal.chat"\nnext = ["f"]\n[node.f]\nflow = "f"\n'
                                   'next = ["r"]\n[node.r]\ntype = "terminal.reply"',
             "flows/web.toml": '[flow]\ndescription = "On the web"\n[node.c]\ntype = "web.chat"\nport = 9100\n'
                               'next = ["f"]\n[node.f]\nflow = "f"\nnext = ["r"]\n[node.r]\ntype = "web.reply"'}
    assert project_problems(tmp_path, files) == []
    return load_project(tmp_path)


def test_choose_a_flow_to_run(tmp_path, capsys):
    project = two_apps(tmp_path)
    assert choose_deployment(project, "web", "run") == "web"
    assert choose_deployment(project, "nope", "run") is None
    assert choose_deployment(project, None, "run", interactive=False) is None
    assert "modulus run <name>" in capsys.readouterr().out

    answers = iter(["9", "2"])
    assert choose_deployment(project, None, "run", ask=lambda _: next(answers), interactive=True) == "web"
    listing = capsys.readouterr().out
    assert "terminal" in listing and "web :9100  On the web" in listing and "from 1 to 2" in listing
    assert choose_deployment(project, None, "run", ask=lambda _: "", interactive=True) == "default"
    assert choose_deployment(project, None, "run", ask=lambda _: "web", interactive=True) == "web"

    del project.flows["web"]
    assert choose_deployment(project, None, "run", interactive=False) == "default"


def test_the_editor_shows_one_flows_files(tmp_path):
    from modulus.editor.server import Project as EditorProject

    two_apps(tmp_path)
    (tmp_path / "agents/unused.toml").write_text(AGENT)
    focus = EditorProject(tmp_path, "web").library()["focus"]
    assert focus == {"flow": "web", "flows": ["web", "f"], "agents": ["x"]}
    assert EditorProject(tmp_path).library()["focus"] is None


# ----------------------------
# Terminal chats
# ----------------------------

@pytest.mark.parametrize("flow, message", [
    ('[node.t]\ntype = "terminal.chat"\nnext = ["f"]\n[node.f]\nflow = "f"', "no terminal.reply node"),
    ('[node.t]\ntype = "terminal.chat"\nnext = ["f"]\n[node.u]\ntype = "terminal.chat"\nnext = ["f"]\n'
     '[node.f]\nflow = "f"\nnext = ["r"]\n[node.r]\ntype = "terminal.reply"', "take over the terminal"),
])
def test_verify_terminal_chats(tmp_path, flow, message):
    problems = project_problems(tmp_path, {"agents/x.toml": AGENT, "flows/f.toml": '[node.a]\nagent = "x"',
                                           "flows/d.toml": flow})
    assert any(message in p for p in problems), problems


@function("Read a file")
def read_file(path: str) -> str:
    return "def word_count(text):\n    return len(words(text))\n"


def terminal_chat(*explainer_replies):
    team = {"explainer": Agent("explainer", ScriptedLLM(*explainer_replies),
                               tools={"read_file": Function("read_file", read_file)})}
    parser = TomlParser()
    flows = {"ask": Flow(parser.parse_flow_text("ask", '[node.explainer]\nagent = "explainer"'), team)}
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
    session, conversation = chat.session_id, chat.conversation
    assert chat.handle("/new") and chat.conversation != conversation and chat.session_id == session
    assert chat.show_thinking
    assert chat.handle("/thinking") and not chat.show_thinking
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
# Modulus Flow
# ----------------------------

@pytest.fixture
def flow_home(tmp_path, monkeypatch):
    init_home(tmp_path / "home")
    monkeypatch.chdir(tmp_path / "home")
    return tmp_path / "home"


def tools():
    return {n: load_function(f"functions/flow.{n}")
            for n in ("list_project", "read_file", "write_file", "check_project", "baseline", "check")}


@pytest.mark.parametrize("path, content, message", [
    ("agents/flow.toml", "x", "Flow's or the code agent's own files"),
    ("functions/code.py", "x", "Flow's or the code agent's own files"),
    ("../elsewhere.toml", "x", "isn't inside the project"),
    ("notes/x.txt", "x", "Files go directly in one of"),
    ("agents/bad name.toml", "x", "isn't a valid name"),
    ("agents/broken.toml", "[agent\n", "can't be read"),
    ("prompts/a.prompt", "[agent]\nllm = 'x'", "that's a TOML file, not a prompt"),
    ("functions/a.py", "def f(:\n", "syntax error"),
])
def test_flow_cant_write_bad_files(flow_home, path, content, message):
    with pytest.raises(ValueError, match=message):
        tools()["write_file"](path, content)


def test_flow_writes_files_and_hears_whats_wrong(flow_home):
    t = tools()
    before = t["baseline"]("")
    result = t["write_file"]("flows/quiz.toml", '[node.a]\nagent = "quizzer"')
    # An agent that isn't written yet is for the next write, not a reason to write this file again
    assert result.startswith("Created flows/quiz.toml.\nStill to write (writing this file again won't fix these")
    assert "agent 'quizzer', which doesn't exist yet" in result

    class Ctx:
        outputs = {"baseline": before}
    verdict = json.loads(t["check"]("", Ctx()))
    assert verdict["ok"] is False and verdict["problems"] == [
        "flows/quiz.toml: Node 'a' uses agent 'quizzer', which doesn't exist yet (agents/quizzer.toml): "
        "create it, or use one of: code, code_ask, code_commit, code_explore, code_quick, code_review, "
        "code_triage, code_worker (and 4 more)"]
    assert t["write_file"]("agents/quizzer.toml", AGENT) == "Created agents/quizzer.toml."
    assert json.loads(t["check"]("", Ctx())) == {"ok": True}
    assert "quizzer" in t["list_project"]() and t["read_file"]("agents/quizzer.toml").startswith("\n[agent]")
    assert t["check_project"]() == "No problems."


def test_the_build_flow_sends_flow_back_until_its_work_checks_out(flow_home):
    from modulus.core.build import build_flows
    from modulus.core.project import load_project

    project = load_project(".")
    flows, built, _ = build_flows(project, ["building"])
    agent_toml = (Path(__file__).parent / "test_flow.py").read_text().split('AGENT = """')[1].split('"""')[0]
    built["flow"].llm = ScriptedLLM(
        tool_call("write_file", path="flows/quiz.toml", content='[node.a]\nagent = "quizzer"'), "Made a quiz flow.",
        tool_call("write_file", path="agents/quizzer.toml", content=agent_toml), "Added its agent too.",
        "Gave it a better prompt.")
    built["flow_review"].llm = ScriptedLLM("The quizzer's prompt is one word.\n\nROUTE: revise",
                                           "It does what was asked.\n\nROUTE: approved")
    result = flows["building"].run("make a quiz")
    assert [e["step"] for e in result.trace] == ["baseline", "flow", "check", "flow", "check", "review",
                                                 "flow", "check", "review", "done"]
    assert result.output == "Gave it a better prompt."


def test_writing_the_same_mistake_again_is_pointed_out(flow_home):
    write = tools()["write_file"]
    first = write("flows/loop.toml", '[node.a]\nagent = "flow"\nnext = ["nowhere"]')
    assert "Fix these in it, then write it again:\n- Node 'a' leads to node 'nowhere', which doesn't exist" in first
    again = write("flows/loop.toml", '[node.a]\nagent = "flow"\nnext = ["nowhere"]')
    assert "Writing it again didn't fix these" in again


def test_create_agent_and_flow_write_a_working_app(flow_home):
    t = {n: load_function(f"functions/flow.{n}") for n in ("create_agent", "create_flow")}
    result = t["create_agent"]("weather", "Tells the current weather", "You tell people the weather.",
                               tools=["functions.web.http_get"])
    assert "don't contain any URL" in result
    result = t["create_agent"]("weather", "Tells the current weather",
                               "Get it from https://api.open-meteo.com/v1/forecast?latitude=<lat>&longitude=<lon>",
                               tools=["functions.web.http_get"], model="local")
    assert result == "Replaced prompts/weather.prompt.\nReplaced agents/weather.toml."
    agent = (flow_home / "agents/weather.toml").read_text()
    assert 'function = "functions/web.http_get"' in agent and 'base_url = "@var:OLLAMA_URL"' in agent
    assert 'model = "qwen3:14b"' in agent and "[memory.session]" in agent

    # On the project's provider, at a tier, handing work to another agent
    t["create_agent"]("forecaster", "Writes a forecast", "You write forecasts.", model="strong",
                      hands_work_to=["weather"], max_cost=0.5)
    forecaster = (flow_home / "agents/forecaster.toml").read_text()
    assert 'type = "@var:PROVIDER_STRONG"' in forecaster and 'model = "@var:MODEL_STRONG"' in forecaster
    assert '[tool.ask_weather]\ntype = "agent"\nagent = "weather"' in forecaster and "max_cost = 0.5" in forecaster
    assert t["create_flow"]("forecast", "Writes forecasts", ["forecaster"], terminal=False) == "Created flows/forecast.toml."
    result = t["create_flow"]("weather", "Answers weather questions", ["weather"], title="Weather")
    assert result == "Created flows/weather.toml.\nStart it with: modulus run weather"
    from modulus.cli.commands.verify import verify_project
    assert verify_project(load_project(flow_home)) == []
    flow = load_project(flow_home).flows["weather"]
    assert {(n, s.type) for n, s in flow.steps.items()} == {
        ("chat", "terminal.chat"), ("weather", "agent"), ("chat_reply", "terminal.reply")}
    assert load_project(flow_home).flow_triggers("forecast") == []

    with pytest.raises(ValueError, match="needs a port"):
        t["create_flow"]("w2", "x", ["weather"], web=True)
    with pytest.raises(ValueError, match="Flow's or the code agent's own files"):
        t["create_agent"]("flow", "x", "y")
    # A tool whose file isn't written yet: the agent is written, and told what's still to write
    result = t["create_agent"]("news", "News", "You read the news.", tools=["functions/news.headlines"])
    assert "Still to write" in result and "functions/news.py doesn't exist yet" in result


@pytest.mark.parametrize("ref, problem", [
    ("functions.weather.get_weather", '"functions.weather.get_weather" should be a path, then the function: '
                                      '"functions/weather.get_weather" (a / between the folder and the file)'),
    ("functions/nope.get", "functions/nope.py doesn't exist yet: create it, with a function get in it"),
    ("functions/web.get", "functions/web.py has no function get (it has: http_get)"),
    ("functions/web.http_get", None),
])
def test_function_references_say_whats_wrong(flow_home, ref, problem):
    from modulus.cli.commands.verify import function_problem
    assert function_problem(ref) == problem


def test_an_agent_repeating_itself_is_told_and_then_stopped():
    from modulus.core.resources.agent import REPEAT_STOP

    @function("Look something up")
    def look(q: str) -> str:
        return "nothing found"

    llm = ScriptedLLM(*[tool_call("look", q="x")] * REPEAT_STOP, "I couldn't find it.")
    agent = Agent("a", llm, tools={"look": Function("look", look)}, max_iter=10)
    assert agent.message("find x") == "I couldn't find it."
    results = [c.result for c in agent.last_tool_calls]
    assert len(results) == REPEAT_STOP
    assert "[modulus:" not in results[1] and "3th time" not in results[1] and "the 3th time" in results[2]
    assert "switched off" in llm.messages[-1][-1].content
    assert any("stopped calling tools" in w for w in agent.last_warnings)


def test_a_tool_that_cant_load_is_reported_when_its_written(flow_home):
    write = tools()["write_file"]
    # The dice tool Flow once wrote: it uses Annotated without importing it
    result = write("functions/dice.py", 'from modulus.core.resources.tool import function\n\n'
                                        '@function("Roll dice")\ndef roll(dice: Annotated[str, "2d6"]) -> dict:\n'
                                        '    return {}\n')
    # Caught when the module loads, or (Python 3.14 and later, which read annotations only when asked) when its
    # tool's schema is made: either way before an agent uses it
    assert ("loading it fails, so no agent using it can start: NameError: name 'Annotated' is not defined" in result
            or "roll can't be a tool: NameError: name 'Annotated' is not defined" in result)
    assert "on line 4" in result

    result = write("functions/dice.py", 'import random\nfrom typing import Annotated\n'
                                        'from modulus.core.resources.tool import function\n\n'
                                        '@function("Roll a die")\ndef roll(sides: Annotated[int, "Sides"] = 6) -> int:\n'
                                        '    return random.randint(1, sides)\n')
    assert "Its tools: roll. Try each with try_tool" in result
    assert "It returned: " in load_function("functions/flow.try_tool")("functions/dice.roll", '{"sides": 20}')


def test_line_breaks_inside_strings_are_repaired(flow_home):
    write = tools()["write_file"]
    # What a model sends when the \n in "\n".join(...) arrives as a real line break
    result = write("functions/lines.py", 'def join(items):\n    return "\n".join(items)\n')
    assert "were real new lines" in result
    assert load_function("functions/lines.join")(["a", "b"]) == "a\nb"
    with pytest.raises(ValueError, match=r"syntax error on line 1 \(`def f\(:`\)"):
        write("functions/bad.py", "def f(:\n    pass\n")


def test_try_tool_shows_the_error_and_its_line(flow_home):
    write, try_tool = tools()["write_file"], load_function("functions/flow.try_tool")
    write("functions/calc.py", 'from modulus.core.resources.tool import function\n\n'
                               '@function("Halve a number")\ndef halve(n: int) -> float:\n    return n / 0\n')
    assert try_tool("functions/calc.halve", '{"n": 4}') == \
        "It raised ZeroDivisionError: division by zero on line 5 (`return n / 0`)"
    with pytest.raises(ValueError, match="no function nope"):
        try_tool("functions/calc.nope")
    with pytest.raises(ValueError, match="JSON object"):
        try_tool("functions/calc.halve", "[1]")


def test_the_build_check_catches_tools_that_wont_load(flow_home):
    t = tools()
    before = t["baseline"]("")
    (flow_home / "functions/broken.py").write_text("import nonexistent_package\n\ndef go(x: str) -> str:\n    return x\n")
    load_function("functions/flow.create_agent")("user", "Uses it", "Use go.", tools=["functions/broken.go"])

    class Ctx:
        outputs = {"baseline": before}
    verdict = json.loads(t["check"]("", Ctx()))
    assert verdict["ok"] is False
    assert any(p.startswith("functions/broken.py: loading it fails") and "nonexistent_package" in p
               for p in verdict["problems"]), verdict


def test_a_web_node_was_once_called_chat():
    parser = TomlParser()
    old = parser.parse_deployment_text("d", '[deployment]\nport = 9\n[chat.page]\ninput = "f"\n[flow.f]\ninput = "page"')
    new = parser.parse_deployment_text("d", '[deployment]\nport = 9\n[web.page]\ninput = "f"\n[flow.f]\ninput = "page"')
    assert old.nodes["page"].type == new.nodes["page"].type == "web"


def test_create_flow_names_each_chat(flow_home):
    create = load_function("functions/flow.create_flow")
    create("both", "x", ["flow"], web=True, api_path="ask", port=8300)
    flow = load_project(flow_home).flows["both"]
    assert {(n, s.type) for n, s in flow.steps.items()} == {
        ("chat", "terminal.chat"), ("page", "web.chat"), ("api", "api.request"), ("flow", "agent"),
        ("chat_reply", "terminal.reply"), ("page_reply", "web.reply"), ("api_reply", "api.response")}
    assert flow.steps["api"].params == {"path": "/ask", "port": 8300}
    create("chat", "x", ["chat"], terminal=True)
    assert "[node.chat_in]" in (flow_home / "flows/chat.toml").read_text()


def test_the_build_check_wants_new_tools_tried(flow_home):
    t = tools()
    before = t["baseline"]("")
    t["write_file"]("functions/calc.py", 'from modulus.core.resources.tool import function\n\n'
                                         '@function("Double a number")\ndef double(n: int) -> int:\n    return n * 2\n')
    load_function("functions/flow.create_agent")("doubler", "Doubles", "Use double.", tools=["functions/calc.double"])

    class Ctx:
        outputs = {"baseline": before}
    verdict = json.loads(t["check"]("", Ctx()))
    assert verdict["problems"] == ["functions/calc.py: double hasn't been tried since it was written: call try_tool "
                                   "with realistic arguments, check the result is right, and fix it if it isn't"]
    assert load_function("functions/flow.try_tool")("functions/calc.double", '{"n": 4}') == "It returned: 8"
    assert json.loads(t["check"]("", Ctx())) == {"ok": True}


def test_new_creates_an_empty_flow_to_build(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv(HOME_ENV, str(home))
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    runner.invoke(app, ["init"])
    result = runner.invoke(app, ["new", "notes", "--description", 'Say "hi"'])
    assert result.exit_code == 0 and "modulus config notes" in result.output
    assert (home / "flows/notes.toml").read_text() == '[flow]\ndescription = "Say \\"hi\\""\n'
    flow = load_project(home).flows["notes"]
    assert flow.steps == {} and flow.description == 'Say "hi"'
    assert runner.invoke(app, ["new", "notes"]).exit_code == 1
    assert "isn't a valid name" in runner.invoke(app, ["new", "bad name"]).output


def test_undo_in_the_terminal_forgets_the_last_request_and_runs_the_nodes_undo(tmp_path, monkeypatch):
    from modulus.core.resources.memory import LocalConversationMemory

    (tmp_path / "functions").mkdir()
    (tmp_path / "functions/undo.py").write_text("def put_back(since):\n    return f'put back since {since > 0}'\n")
    monkeypatch.chdir(tmp_path)
    memory = LocalConversationMemory("chat")
    team = {"explainer": Agent("explainer", ScriptedLLM("first answer", "second answer", "again"), memories=[memory])}
    parser = TomlParser()
    flows = {"ask": Flow(parser.parse_flow_text("ask", '[node.explainer]\nagent = "explainer"'), team)}
    config = parser.parse_deployment_text("demo", '[terminal.main]\ninput = "ask"\nundo = "functions/undo.put_back"\n'
                                                  '[flow.ask]\ninput = "main"')

    class Source:
        deployment = Deployment(config, flows, memories={"explainer": {"chat": memory}})

    out = io.StringIO()
    chat = TerminalChat(Source(), "main", console=Console(file=out, width=100, color_system=None))
    chat.send("one")
    chat.send("two")
    chat.handle("/undo")
    assert "put back since True" in out.getvalue() and "Forgot the last request (1 saved turn)" in out.getvalue()
    assert [t.user for t in memory.history(chat.session_id, "explainer")] == ["one"]
    chat.handle("/undo")
    assert [t.user for t in memory.history(chat.session_id, "explainer")] == []
    chat.handle("/undo")
    assert "Nothing to undo yet" in out.getvalue()


def test_nothing_outside_the_home_template_is_written_for_the_code():
    """The code agent is an ordinary application of Modulus: only `modulus`, its alias, names it in code."""
    import ast
    import pathlib
    import re

    package = pathlib.Path(__file__).resolve().parents[1] / "modulus"
    allowed = {package / "cli/commands/code.py"}
    found = []
    for file in package.rglob("*.py"):
        if "templates" in file.parts or file in allowed:
            continue
        tree = ast.parse(file.read_text(encoding="utf-8"))
        docstrings = {id(n.body[0].value) for n in ast.walk(tree)
                      if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef)) and n.body
                      and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
        for node in ast.walk(tree):
            # String constants other than docstrings: names, keys, environment variables
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
                text = node.value
                # CLAUDE_CODE_ names are the Claude Code program's own settings, not the code agent's
                if text in ("code_review",) or re.search(r"(?<!CLAUDE_)CODE_", text):
                    found.append(f"{file.relative_to(package)}:{node.lineno}: {text[:60]!r}")
    assert not found, found


def test_a_change_shows_as_a_diff_with_line_numbers():
    from modulus.core.resources.runtime.terminal import Activity, diff_lines

    diff = ("--- a/calc.py\n+++ b/calc.py\n@@ -1,3 +1,3 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"
            " \n@@ -20,2 +20,3 @@\n x = 1\n+y = 2\n")
    rows, added, removed = diff_lines(diff, 80)
    plain = [r.plain.rstrip() for r in rows]
    assert (added, removed) == (2, 1)
    assert plain[:3] == ["   1   def add(a, b):", "   2 -     return a - b", "   2 +     return a + b"]
    assert "     ⋮" in plain and "  21 + y = 2" in plain
    # A new file shows its first lines, and how many more there are
    new = "--- a/n.py\n+++ b/n.py\n@@ -0,0 +1,30 @@\n" + "".join(f"+line {n}\n" for n in range(30))
    rows, added, _ = diff_lines(new, 80)
    assert added == 30 and rows[-1].plain.strip() == "… 18 more lines"

    out = io.StringIO()
    activity = Activity(Console(file=out, width=100, color_system=None))
    activity.on_event({"event": "step", "flow": "f", "step": "lead", "agent": "code"})
    activity.on_event({"event": "tool", "flow": "f", "step": "lead", "name": "edit_file", "arguments": '{"path": "calc.py"}'})
    activity.on_event({"event": "tool_done", "flow": "f", "step": "lead", "name": "edit_file", "is_error": False,
                       "result": "Edited calc.py:\n     2\t    return a + b", "diff": diff})
    text = out.getvalue()
    assert "⎿  Edited calc.py  +2 -1" in text and "   2 +     return a + b" in text


def test_the_status_line_says_what_is_happening_and_the_steps_so_far(monkeypatch):
    # Every step, plumbing too, as /trace and MODULUS_SHOW_STEPS=1 show them
    monkeypatch.setenv("MODULUS_SHOW_STEPS", "1")
    from modulus.core.resources.runtime.terminal import Activity

    out = io.StringIO()
    console = Console(file=out, width=100, color_system=None)
    activity = Activity(console)
    for step in ("rules", "triage"):
        activity.on_event({"event": "step", "flow": "f", "step": step, "agent": None, "type": "function"})
        activity.on_event({"event": "step_done", "flow": "f", "step": step, "next": ["x"], "elapsed": 0})
    activity.on_event({"event": "step", "flow": "f", "step": "lead", "agent": "code"})
    activity.on_event({"event": "tool", "flow": "f", "step": "lead", "name": "run_tests", "arguments": "{}"})
    activity.on_event({"event": "log", "flow": "f", "step": "lead", "text": "........ [ 61%]"})
    console.print(activity)
    frame = out.getvalue()
    assert "rules ✓ › triage ✓ › lead ●" in frame
    assert "code is running run_tests" in frame and "[ 61%]" in frame and "ctrl+c to stop" in frame
    # A blank line between the request's steps
    lines = frame.splitlines()
    at = next(n for n, line in enumerate(lines) if "⏺ triage" in line)
    assert lines[at - 1].strip() == ""


def test_a_tools_diff_reaches_the_screen_but_not_the_model():
    from modulus.core.resources.llm.messages import ToolOutput

    events = []
    agent = Agent("a", ScriptedLLM(tool_call("change"), "done"),
                  tools={"change": Function("change", lambda: ToolOutput("Edited x.py", diff="--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b"))})
    agent.on_event = events.append
    agent.message("go")
    done = next(e for e in events if e["event"] == "tool_done")
    assert done["diff"].endswith("+b")
    sent = agent.llm.messages[-1][-1].tool_results[0]
    assert sent.content == "Edited x.py"


def test_events_from_many_threads_never_deadlock_the_status_line():
    """A thread printing an event holds the activity's lock while the status line redraws: the redraw mustn't wait for it."""
    import threading
    import time

    from rich.live import Live

    from modulus.core.resources.runtime.terminal import Activity

    console = Console(file=io.StringIO(), force_terminal=True, width=100)
    activity = Activity(console)
    activity.on_event({"event": "step", "flow": "f", "step": "lead", "agent": "code"})

    def events(n):
        for _ in range(200):
            activity.on_event({"event": "tool", "flow": "f", "step": "lead", "name": f"t{n}", "arguments": "{}"})
            activity.on_event({"event": "tool_done", "flow": "f", "step": "lead", "name": f"t{n}", "result": "ok",
                               "is_error": False})
    with Live(activity, console=console, refresh_per_second=200, transient=True, redirect_stdout=False,
              redirect_stderr=False):
        threads = [threading.Thread(target=events, args=(n,), daemon=True) for n in range(4)]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 20
        for thread in threads:
            thread.join(max(0.1, deadline - time.monotonic()))
        assert not any(thread.is_alive() for thread in threads), "the status line and the events deadlocked"


def test_modulus_flow_command_ensures_home_and_runs_flow(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from modulus.cli.main import app

    home_dir = tmp_path / "home"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    monkeypatch.setenv("MODULUS_HOME", str(home_dir))
    monkeypatch.chdir(work_dir)

    seen = {}

    def fake_run(deployment_name=None, **kwargs):
        seen["deployment"] = deployment_name
        seen["cwd"] = Path.cwd()
        seen["kwargs"] = kwargs
        return True

    import importlib

    flow_mod = importlib.import_module("modulus.cli.commands.flow")
    monkeypatch.setattr(flow_mod, "run", fake_run)
    result = CliRunner().invoke(app, ["flow", "-p", "build a weather app", "--max-cost", "1.5"])
    assert result.exit_code == 0, result.output
    assert seen["deployment"] == "flow"
    assert seen["cwd"] == home_dir
    assert (home_dir / "flows" / "flow.toml").is_file()
    assert seen["kwargs"]["prompt"] == "build a weather app"
    assert seen["kwargs"]["max_cost"] == 1.5
    assert seen["kwargs"]["open_browser"] is False


def test_flow_undo_restores_modified_and_deletes_new_files(tmp_path):
    import importlib.util
    import time

    from modulus.cli.commands.init import init_home

    init_home(tmp_path, quiet=True)
    spec = importlib.util.spec_from_file_location("test_flow_undo_mod", tmp_path / "functions" / "flow.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Write a file before the undo window, then modify it and create a new file inside the window
    mod.write_file("prompts/demo.prompt", "original prompt")
    since = time.time() + 0.001
    time.sleep(0.01)
    mod.write_file("prompts/demo.prompt", "updated prompt")
    mod.write_file("prompts/fresh.prompt", "brand new prompt")

    summary = mod.undo(since)
    assert "Put back 1 file(s): prompts/demo.prompt" in summary
    assert "Deleted 1 new file(s): prompts/fresh.prompt" in summary
    assert (tmp_path / "prompts" / "demo.prompt").read_text(encoding="utf-8").strip() == "original prompt"
    assert not (tmp_path / "prompts" / "fresh.prompt").exists()
    # Calling undo again has nothing left to revert
    assert "No files changed" in mod.undo(since)
    # create_flow supports max_cost
    mod.create_flow("budgeted", "A flow with a budget", ["demo"], max_cost=1.25)
    assert "max_cost = 1.25" in (tmp_path / "flows" / "budgeted.toml").read_text(encoding="utf-8")


def test_init_home_migrates_legacy_builder_files(tmp_path):
    """Upgrading an older ~/.modulus removes retired builder files and updates flows/build.toml."""
    from modulus.cli.commands.init import _RETIRED_HOME_FILES

    # Simulate an older home directory before the builder -> flow rename
    (tmp_path / "modulus.toml").write_text('[vars]\nSTRONG_MODEL = "custom-model"\n', encoding="utf-8")
    for rel in _RETIRED_HOME_FILES:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# legacy\n", encoding="utf-8")
    (tmp_path / "flows").mkdir(parents=True, exist_ok=True)
    (tmp_path / "flows" / "build.toml").write_text('[flow]\nstart = "builder"\n[node.builder]\nagent = "builder"\n',
                                                   encoding="utf-8")

    # Even with update=False (as ensure_flow calls it), legacy files are migrated
    init_home(tmp_path, quiet=True)

    for rel in _RETIRED_HOME_FILES:
        assert not (tmp_path / rel).exists(), f"{rel} should have been removed"
    assert (tmp_path / "flows" / "flow.toml").is_file()
    assert (tmp_path / "agents" / "flow.toml").is_file()
    assert (tmp_path / "functions" / "flow.py").is_file()
    build_toml = (tmp_path / "flows" / "building.toml").read_text(encoding="utf-8")
    assert 'agent = "flow"' in build_toml
    assert 'agent = "builder"' not in build_toml
    # User's modulus.toml is preserved
    assert 'STRONG_MODEL = "custom-model"' in (tmp_path / "modulus.toml").read_text(encoding="utf-8")


def test_code_prompts_include_verification_rules_and_update(tmp_path):
    """Coder prompts load with the V16 verification rules and survive modulus update."""
    init_home(tmp_path, quiet=True)
    # Simulate an older home directory with stale prompt files, then update it
    prompts_dir = tmp_path / "prompts"
    for name in ("code.prompt", "code_review.prompt", "code_quick.prompt",
                 "code_worker.prompt", "code_triage.prompt"):
        (prompts_dir / name).write_text("old prompt\n", encoding="utf-8")

    init_home(tmp_path, update=True, quiet=True)

    code = (prompts_dir / "code.prompt").read_text(encoding="utf-8")
    review = (prompts_dir / "code_review.prompt").read_text(encoding="utf-8")
    quick = (prompts_dir / "code_quick.prompt").read_text(encoding="utf-8")
    worker = (prompts_dir / "code_worker.prompt").read_text(encoding="utf-8")
    triage = (prompts_dir / "code_triage.prompt").read_text(encoding="utf-8")

    assert "Tests are the specification." in code
    assert "## Prefer a check to a rule" in code
    assert "When you delegate tests," in code
    assert "test_changes" in review
    assert "Weakened tests:" in review
    assert "Missing checks:" in review
    assert "Never change a test to make it pass." in quick
    assert 'starting with "ESCALATE:"' in quick
    assert "Never delete, skip or loosen an existing test." in worker
    assert '"the tests are failing, make them pass"' in triage


def test_every_home_agent_is_told_to_check_what_it_doesnt_recognize():
    rule = ("A model, version, API or tool you don't recognize may be newer than you: check it (a list, the docs, "
            "the web, or by running it) or ask, and don't refuse or \"correct\" it because of that.")
    home = Path(__file__).parent.parent / "modulus" / "templates" / "home"
    agents = sorted((home / "agents").glob("*.toml"))
    assert agents
    missing = []
    for path in agents:
        prompt = tomllib.loads(path.read_text(encoding="utf-8"))["agent"]["prompt"]
        assert prompt.startswith("@file:"), path.name
        if rule not in (home / prompt.removeprefix("@file:")).read_text(encoding="utf-8"):
            missing.append(path.stem)
    assert missing == []


def test_default_command_invokes_code(tmp_path, monkeypatch):
    from modulus.cli import commands

    called = []

    def fake_code(*args, **kw):
        called.append((Path.cwd(), args, kw))
        return True

    monkeypatch.setattr(commands, "code", fake_code)
    result = CliRunner().invoke(app, ["--project", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert len(called) == 1
    assert called[0][0] == tmp_path.resolve()


def test_init_home_migrates_legacy_coder_files_and_state(tmp_path):
    """Upgrading an older ~/.modulus migrates coder files, flows/code.toml, sessions, runs, memory, and CODER_SETUP."""
    import json

    (tmp_path / "modulus.toml").write_text(
        '[vars]\nCODER_SETUP = "1"\n\n[setup]\ndone = "CODER_SETUP"\ncommand = "modulus code --setup"\n',
        encoding="utf-8",
    )
    for rel in ("deployments/coder.toml", "agents/coder.toml", "agents/coder_quick.toml", "prompts/coder.prompt"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# legacy coder\n", encoding="utf-8")
    (tmp_path / "flows").mkdir(parents=True, exist_ok=True)
    (tmp_path / "flows" / "code.toml").write_text(
        '[flow]\nstart = "triage"\n[node.triage]\nagent = "coder_triage"\n',
        encoding="utf-8",
    )
    # Persisted sessions, runs, and conversation memory under 'coder'
    sessions_dir = tmp_path / ".modulus" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    (sessions_dir / "coder.json").write_text(json.dumps({"/tmp/repo": [{"id": "s1"}]}), encoding="utf-8")

    runs_dir = tmp_path / ".modulus" / "runs" / "coder"
    runs_dir.mkdir(parents=True, exist_ok=True)
    (runs_dir / "run1.json").write_text(
        json.dumps({"id": "run1", "deployment": "coder", "status": "done", "started_at": 1.0}),
        encoding="utf-8",
    )

    mem_dir = tmp_path / ".modulus" / "memory" / "conversations" / "coder" / "session"
    mem_dir.mkdir(parents=True, exist_ok=True)
    (mem_dir / "s1.json").write_text('[{"role": "user", "content": "hi"}]', encoding="utf-8")

    # Stale code_tools file to verify implicit migration (update=False) replaces it
    stale_tool = tmp_path / "functions" / "code_tools" / "state.py"
    stale_tool.parent.mkdir(parents=True, exist_ok=True)
    stale_tool.write_text("# stale legacy code_tools\n", encoding="utf-8")

    # Pre-existing empty CODE_SETUP alongside CODER_SETUP = "1"
    (tmp_path / "modulus.toml").write_text(
        '[vars]\nCODER_SETUP = "1"\nCODE_SETUP = ""\n\n[setup]\ndone = "CODER_SETUP"\ncommand = "modulus code --setup"\n',
        encoding="utf-8",
    )

    init_home(tmp_path, update=False, quiet=True)

    assert not (tmp_path / "deployments" / "coder.toml").exists()
    assert not (tmp_path / "agents" / "coder.toml").exists()
    assert not (tmp_path / "prompts" / "coder.prompt").exists()
    assert (tmp_path / "flows" / "code.toml").is_file()
    assert (tmp_path / "agents" / "code.toml").is_file()
    code_flow = (tmp_path / "flows" / "coding.toml").read_text(encoding="utf-8")
    assert 'agent = "code_triage"' in code_flow
    assert 'agent = "coder_triage"' not in code_flow
    assert "# stale legacy code_tools" not in stale_tool.read_text(encoding="utf-8")

    # Sessions, runs, and memory migrated to 'code'
    assert not (sessions_dir / "coder.json").exists()
    assert json.loads((sessions_dir / "code.json").read_text(encoding="utf-8")) == {"/tmp/repo": [{"id": "s1"}]}
    assert not (tmp_path / ".modulus" / "runs" / "coder").exists()
    migrated_run = json.loads((tmp_path / ".modulus" / "runs" / "code" / "run1.json").read_text(encoding="utf-8"))
    assert migrated_run["id"] == "run1"
    assert migrated_run["deployment"] == "code"
    assert not (tmp_path / ".modulus" / "memory" / "conversations" / "coder").exists()
    assert (tmp_path / ".modulus" / "memory" / "conversations" / "code" / "session" / "s1.json").is_file()

    # CODER_SETUP migrated to CODE_SETUP even when empty CODE_SETUP existed
    settings = (tmp_path / "modulus.toml").read_text(encoding="utf-8")
    assert 'CODE_SETUP = "1"' in settings
    assert "CODER_SETUP" not in settings
    assert 'done = "CODE_SETUP"' in settings
    assert 'command = "modulus --setup"' in settings


def test_default_command_print_mode(monkeypatch):
    """Top-level `modulus --print "..."` runs headless mode without treating the prompt as --project."""
    captured = {}

    def fake_code(setup, open_browser, carry_on, prompt, output_format, max_cost, resume, *, profile=None, images=(), message=None, headless=False, reports_to=None, approvals=None, chat_name=None):
        captured["prompt"] = prompt
        captured["output_format"] = output_format
        return True

    monkeypatch.setattr("modulus.cli.commands.code", fake_code)
    result = CliRunner().invoke(app, ["--print", "hello world"])
    assert result.exit_code == 0, result.output
    assert captured["prompt"] == "hello world"

    captured.clear()
    result_short = CliRunner().invoke(app, ["-p", "fix X"])
    assert result_short.exit_code == 0, result_short.output
    assert captured["prompt"] == "fix X"


def test_modulus_code_subcommand_is_removed():
    result = CliRunner().invoke(app, ["code"])
    assert result.exit_code != 0
    assert "No such command 'code'" in result.output

    result_flags = CliRunner().invoke(app, ["code", "-c"])
    assert result_flags.exit_code != 0
    assert "No such command 'code'" in result_flags.output

    help_result = CliRunner().invoke(app, ["--help"])
    assert help_result.exit_code == 0
    assert "\n  code " not in help_result.output


def test_home_template_agent_tools_match_defined_blocks():
    import tomllib

    agents_dir = Path(__file__).resolve().parents[1] / "modulus" / "templates" / "home" / "agents"
    agent_files = sorted(agents_dir.glob("*.toml"))
    assert agent_files

    unlisted: list[str] = []
    missing_block: list[str] = []
    for path in agent_files:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        defined = set((data.get("tool") or {}).keys())
        listed = set((data.get("agent") or {}).get("tools") or [])
        for name in sorted(defined - listed):
            unlisted.append(f"{path.name}: [tool.{name}] is defined but not listed in [agent].tools")
        for name in sorted(listed - defined):
            missing_block.append(f"{path.name}: '{name}' is listed in [agent].tools but has no [tool.{name}] block")

    assert not unlisted, "\n".join(unlisted)
    assert not missing_block, "\n".join(missing_block)


def test_home_agents_that_edit_run_hooks():
    # The read-only agents (ask, explore, review) deliberately run without hooks.
    read_only = {"code_ask.toml", "code_explore.toml", "code_review.toml"}
    import tomllib

    from modulus.cli.commands.init import HOME_TEMPLATE
    for file in sorted(Path(HOME_TEMPLATE, "agents").glob("code*.toml")):
        agent = tomllib.loads(file.read_text()).get("agent", {})
        tools = set(agent.get("tools", []))
        if file.name in read_only:
            assert not agent.get("hooks"), f"{file.name} is read-only and should not run hooks"
        elif tools & {"edit_file", "write_file", "multi_edit", "run_command"}:
            assert agent.get("hooks") is True, f"{file.name} has edit or command tools but not hooks = true"


def _template_copy(tmp_path, monkeypatch):
    """A copy of the home template standing in for the next version's, so a test can change it."""
    import importlib
    init = importlib.import_module("modulus.cli.commands.init")
    template = tmp_path / "template"
    shutil.copytree(init.HOME_TEMPLATE, template, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(init, "HOME_TEMPLATE", template)
    return init, template


def test_a_new_version_reaches_the_home_project_and_keeps_the_persons_edits(tmp_path, monkeypatch):
    init, template = _template_copy(tmp_path, monkeypatch)
    home = tmp_path / "home"
    init.init_home(home, quiet=True)
    prompt, agent, flow = "prompts/code_quick.prompt", "agents/code_ask.toml", "prompts/code_review.prompt"
    # The person edits two files; the next version changes three
    (home / agent).write_text((home / agent).read_text().replace("max_tool_iterations", "# mine\nmax_tool_iterations", 1))
    (home / flow).write_text("My own review prompt.\n")
    (template / prompt).write_text((template / prompt).read_text() + "\nA new rule.\n")
    (template / agent).write_text((template / agent).read_text() + "\n# a new setting\n")
    (template / flow).write_text((template / flow).read_text() + "\nA new review rule.\n")

    notes = init.refresh_home(home)
    assert (home / prompt).read_text().endswith("A new rule.\n")                        # untouched: replaced
    assert "# mine" in (home / agent).read_text() and "# a new setting" in (home / agent).read_text()  # merged
    assert (home / flow).read_text() == "My own review prompt.\n"                       # conflict: left alone
    assert (home / (flow + ".new")).read_text().endswith("A new review rule.\n")
    assert any(flow in n for n in notes)
    again = init.refresh_home(home)
    assert len(again) == 1 and flow in again[0]    # the collision is said until it's resolved, the rest once


@pytest.mark.parametrize("command", ["start", "update"])
def test_a_home_from_before_the_modulus_chat_gets_it_and_keeps_everything_else(tmp_path, monkeypatch, command):
    """Starting `modulus` and `modulus update` both add the new flows, agents, prompts and tool to an existing home."""
    init = importlib.import_module("modulus.cli.commands.init")
    code_module = importlib.import_module("modulus.cli.commands.code")
    home = tmp_path / "home"
    init.init_home(home, quiet=True)
    new = ["flows/modulus.toml", "flows/working.toml", "agents/modulus.toml", "agents/coordinator.toml",
           "prompts/modulus.prompt", "prompts/coordinator.prompt", "functions/code_tools/escalate.py",
           "functions/code_tools/job.py"]
    for rel in new:
        (home / rel).unlink()
        (home / init.TEMPLATE_BASE / rel).unlink()
    (home / init.TEMPLATE_VERSION).write_text("0.55.0\n")
    # The person's: an edited prompt, a setting, and a flow of their own
    (home / "prompts/code.prompt").write_text("My own prompt.\n")
    (home / "modulus.toml").write_text((home / "modulus.toml").read_text().replace('APP_MODEL = "', 'APP_MODEL = "mine-', 1))
    (home / "flows/mine.toml").write_text("# mine\n")
    before = {p.relative_to(home) for p in home.rglob("*") if p.is_file()}
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 0)

    if command == "start":
        code_module.ensure_code(home)
    else:
        monkeypatch.setenv(HOME_ENV, str(home))
        assert CliRunner().invoke(app, ["update", "--home-only"]).exit_code == 0
    for rel in new:
        assert (home / rel).read_bytes() == (init.HOME_TEMPLATE / rel).read_bytes()
    assert (home / "prompts/code.prompt").read_text() == "My own prompt.\n"
    assert 'APP_MODEL = "mine-' in (home / "modulus.toml").read_text()
    assert before <= {p.relative_to(home) for p in home.rglob("*") if p.is_file()}


OLD_APPROVALS = ('# Command approval mode for run_command: "ask" (default), "classifier" (cheap-tier model judges every command), '
                 'or "allow" (run without asking; SANDBOX and secrets-file guard still apply)\nCODE_APPROVALS = "ask"\n')


def _old_home(tmp_path, monkeypatch, approvals=OLD_APPROVALS):
    """A home project as Modulus 0.50 left it, with `approvals` as its lines for CODE_APPROVALS."""
    init = importlib.import_module("modulus.cli.commands.init")
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 0)
    home = tmp_path / "home"
    init.init_home(home, quiet=True)
    text = (home / "modulus.toml").read_text()
    lines = "\n".join(init._template_setting(text, "CODE_APPROVALS")) + "\n"
    assert lines in text
    (home / "modulus.toml").write_text(text.replace(lines, approvals).replace('APP_MODEL = "', 'APP_MODEL = "mine-'))
    (home / init.MOVED_RECORD).unlink()
    (home / init.TEMPLATE_VERSION).write_text("0.50.1\n")
    return init, home, lines


def _approvals(home):
    return tomllib.loads((home / "modulus.toml").read_text())["vars"].get("CODE_APPROVALS")


@pytest.mark.parametrize("command", ["start", "update", "reset"])
def test_a_value_that_is_still_an_old_default_moves_to_the_new_one(tmp_path, monkeypatch, command):
    init, home, lines = _old_home(tmp_path, monkeypatch)
    before = (home / "modulus.toml").read_text()
    if command == "start":
        importlib.import_module("modulus.cli.commands.code").ensure_code(home)
    else:
        monkeypatch.setenv(HOME_ENV, str(home))
        args = ["update", "--home-only", *(["--reset-home"] if command == "reset" else [])]
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 0 and 'CODE_APPROVALS = "ask" under [vars]' in result.output
    # The template's comment and commented-out default stand where the old lines were; nothing else changed
    assert (home / "modulus.toml").read_text() == before.replace(OLD_APPROVALS, lines)
    assert _approvals(home) is None


def test_a_moved_default_is_moved_once_and_can_be_set_back(tmp_path, monkeypatch):
    init, home, _ = _old_home(tmp_path, monkeypatch)
    notes = [n for n in init.refresh_home(home) if "CODE_APPROVALS" in n]
    assert len(notes) == 1 and "\n" not in notes[0]
    assert 'was "ask"' in notes[0] and 'now "auto"' in notes[0] and str(home / "modulus.toml") in notes[0]
    # Set back by hand, without the comment that came with the new default
    (home / "modulus.toml").write_text('[vars]\nCODE_APPROVALS = "ask"\n')
    assert init.refresh_home(home) == [] and _approvals(home) == "ask"


def test_moving_a_default_keeps_the_persons_comments(tmp_path, monkeypatch):
    mine = "# we agreed on this in the team\n" + OLD_APPROVALS.replace('"ask"\n', '"ask"  # see the wiki\n')
    init, home, lines = _old_home(tmp_path, monkeypatch, mine)
    before = (home / "modulus.toml").read_text()
    init.refresh_home(home)
    assert (home / "modulus.toml").read_text() == before.replace(
        mine, "# we agreed on this in the team\n" + lines.rstrip("\n") + "  # see the wiki\n")


@pytest.mark.parametrize("value", ["allow", "classifier"])
def test_a_value_that_was_never_the_default_stays(tmp_path, monkeypatch, value):
    init, home, _ = _old_home(tmp_path, monkeypatch, OLD_APPROVALS.replace('= "ask"', f'= "{value}"'))
    before = (home / "modulus.toml").read_text()
    assert init.refresh_home(home) == [] and (home / "modulus.toml").read_text() == before


@pytest.mark.parametrize("setting", ['CODE_APPROVALS = "ask"', '\nCODE_APPROVALS = "ask"'])
@pytest.mark.parametrize("indent", ["", "  "])
def test_an_old_default_the_person_chose_after_it_changed_stays(tmp_path, monkeypatch, setting, indent):
    # In a home written with the new default (its comment says so), from before moves were recorded
    init, home, lines = _old_home(tmp_path, monkeypatch, approvals="")
    text = (home / "modulus.toml").read_text()
    chosen = "".join(indent + line for line in
                     lines.replace('# CODE_APPROVALS = "auto"', setting).splitlines(keepends=True))
    (home / "modulus.toml").write_text(text.replace("[vars]\n", "[vars]\n" + chosen, 1))
    assert init.refresh_home(home) == [] and _approvals(home) == "ask"
    # ... and in a new home, even without that comment
    new = tmp_path / "new"
    init.init_home(new, quiet=True)
    (new / "modulus.toml").write_text('[vars]\nCODE_APPROVALS = "ask"\n')
    assert init.refresh_home(new) == [] and _approvals(new) == "ask"


def test_a_default_waits_for_other_sessions_and_for_a_file_that_can_be_read(tmp_path, monkeypatch):
    init, home, _ = _old_home(tmp_path, monkeypatch)
    text = (home / "modulus.toml").read_text()
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 1)
    init.refresh_home(home)
    init.init_home(home, update=True)                       # --reset-home
    assert (home / "modulus.toml").read_text() == text      # the other session would reload it, and stop asking
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 0)
    (home / "modulus.toml").write_text(text + "broken = \n")
    init.refresh_home(home)
    assert (home / "modulus.toml").read_text() == text + "broken = \n"
    (home / "modulus.toml").write_text(text)
    assert any("CODE_APPROVALS" in n for n in init.refresh_home(home)) and _approvals(home) is None


def test_the_next_chat_says_once_that_a_default_moved(tmp_path, monkeypatch):
    _, home, _ = _old_home(tmp_path, monkeypatch)
    code_module = importlib.import_module("modulus.cli.commands.code")
    monkeypatch.setenv(HOME_ENV, str(home))
    monkeypatch.chdir(tmp_path)
    shown = []
    opens = True
    monkeypatch.setattr(code_module, "run", lambda name, **kw: shown.append(
        kw["notes"]() if opens and kw["notes"] else None) or True)

    def start(*args):
        monkeypatch.chdir(tmp_path)
        assert CliRunner().invoke(app, list(args)).exit_code == 0
        return shown[-1]
    # Nobody watches these, and then a chat that doesn't get as far as opening: the line is kept
    assert start("-p", "hi") is None and start("--headless") is None
    opens = False
    start()
    opens = True
    said = start()
    assert len(said) == 1 and said[0].startswith('CODE_APPROVALS was "ask"')
    assert start() == []


def test_the_chat_shows_the_lines_it_was_started_with(tmp_path):
    from types import SimpleNamespace

    from tests.test_runs import agents, deployment_with
    out = io.StringIO()
    chat = TerminalChat(SimpleNamespace(deployment=deployment_with(agents(a=["A"], b=["B"], c=["C"]), tmp_path)), "chat",
                        console=Console(file=out, width=200, color_system=None), notes=lambda: ["X was 1 and is now 2"])
    chat.banner()
    assert "  X was 1 and is now 2\n" in out.getvalue()


def test_the_home_template_sets_only_what_has_no_default_in_the_code(tmp_path):
    """A default written into the person's file outlives a change of it: such a setting is a commented-out line."""
    import re

    from modulus.cli.commands.init import HOME_TEMPLATE, _template_setting, moved_defaults
    text = (HOME_TEMPLATE / "modulus.toml").read_text()
    files = [text, *(p.read_text() for folder in ("agents", "flows") for p in (HOME_TEMPLATE / folder).glob("*.toml"))]
    needed = {name for f in files for name in re.findall(r'"@var:(\w+)"', f)}
    # Setup's answers, and what the agents Modulus Flow writes refer to
    needed |= {"CODE_SETUP", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "OLLAMA_URL", "APP_MODEL"}
    assert set(tomllib.loads(text)["vars"]) - needed == set()
    for moved in moved_defaults():
        lines = _template_setting(text, moved.var)
        assert lines[0].startswith(moved.new_comment) and lines[-1] == f'# {moved.var} = "{moved.new}"'


def test_the_home_project_is_left_alone_while_another_session_uses_it(tmp_path, monkeypatch):
    init, template = _template_copy(tmp_path, monkeypatch)
    home = tmp_path / "home"
    init.init_home(home, quiet=True)
    (template / "prompts/code_quick.prompt").write_text("Changed.\n")
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 1)
    assert init.refresh_home(home) == []                    # same version: nothing to say
    (home / init.TEMPLATE_VERSION).write_text("0.28.1\n")    # installed by an older Modulus
    notes = init.refresh_home(home)
    assert (home / "prompts/code_quick.prompt").read_text() != "Changed.\n"
    assert notes and "from Modulus 0.28.1" in notes[0] and "another Modulus session" in notes[0]


def test_a_home_from_before_bases_gets_new_files_and_this_versions_tools(tmp_path, monkeypatch):
    """Installed before 0.30: new tool files are added, its Python tools replaced (kept as .old), its edits kept."""
    init, template = _template_copy(tmp_path, monkeypatch)
    home = tmp_path / "home"
    init.init_home(home, quiet=True)
    shutil.rmtree(home / init.TEMPLATE_BASE)                # no bases: as old homes are
    (home / init.TEMPLATE_VERSION).unlink()
    tool, agent = "functions/code_tools/claude.py", "agents/code.toml"
    (home / tool).unlink()                                  # a tool file that version didn't have
    old_flow = "functions/code_tools/git_flow.py"
    (home / old_flow).write_text("# the old merge code\n")
    (home / agent).write_text((home / agent).read_text().replace("compact_at = 60000", "compact_at = 200000"))
    notes = init.refresh_home(home)
    assert (home / tool).read_bytes() == (template / tool).read_bytes()
    assert (home / old_flow).read_bytes() == (template / old_flow).read_bytes()
    assert (home / (old_flow + ".old")).read_text() == "# the old merge code\n"
    assert "compact_at = 200000" in (home / agent).read_text()        # the person's setting is kept
    assert (home / (agent + ".new")).is_file()
    assert any(tool in n and "added" in n for n in notes)
    # What it can't merge without a base is said until it's resolved, the rest once
    assert [agent in n for n in init.refresh_home(home)] == [True]
    # Resolved, that version is the base, so the next one merges
    (home / (agent + ".new")).unlink()
    assert init.refresh_home(home) == []
    (template / agent).write_text((template / agent).read_text() + "\n# a new setting\n")
    init.refresh_home(home)
    assert "compact_at = 200000" in (home / agent).read_text() and "# a new setting" in (home / agent).read_text()


CODING = """[flow]
# The most one request may cost, in dollars, across every agent in it
max_cost = 5.0
# Run each flow in its own git branch/worktree so concurrent runs don't collide
isolation = "worktree"
"""
CODING_NEXT = CODING.replace("""concurrent runs don't collide
""", """concurrent runs don't collide. It's made when the first node that
# can change files is reached
""") + '\n[node.rules]\nisolation = "none"\n'


def _edited_home(tmp_path, monkeypatch, mine, rel="flows/coding.toml", was=CODING, new=CODING_NEXT, alone=False):
    """
    A home whose `rel` came from template text `was`, is now `mine`, with `new` in this version's template. `alone`:
    the template has only that file and modulus.toml, for a test that makes many homes.
    """
    if alone:
        init, template = importlib.import_module("modulus.cli.commands.init"), tmp_path / "template"
        (template / rel).parent.mkdir(parents=True)
        shutil.copy(HOME_TEMPLATE / "modulus.toml", template)
        monkeypatch.setattr(init, "HOME_TEMPLATE", template)
    else:
        init, template = _template_copy(tmp_path, monkeypatch)
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 0)
    (template / rel).write_text(was)
    home = tmp_path / "home"
    init.init_home(home, quiet=True)
    (home / rel).write_text(mine)
    (template / rel).write_text(new)
    return init, template, home, home / rel, home / (rel + ".new")


@pytest.mark.parametrize("left_over", [None, CODING_NEXT, "an older version's\n"])
def test_a_commented_out_line_is_merged_with_the_new_version(tmp_path, monkeypatch, left_over):
    """The template changed the line below it, which left such a home three releases behind."""
    init, _, home, file, new = _edited_home(tmp_path, monkeypatch, CODING.replace("max_cost", "# max_cost"))
    if left_over:       # beside it since an earlier version, which couldn't merge it
        new.write_text(left_over)
    monkeypatch.setenv("PATH", "")      # without git
    *said, merged = init.refresh_home(home)
    assert merged == "flows/coding.toml: this version's changes merged into your edited copy"
    assert file.read_text() == CODING_NEXT.replace("max_cost", "# max_cost") and not new.exists()
    assert init.refresh_home(home) == []
    # A .new Modulus can't tell from one the person worked in is put aside, not lost, and it says where
    aside = home / init.REPLACED / "flows/coding.toml.new"
    assert aside.is_file() == (left_over == "an older version's\n")
    assert [str(aside) in note for note in said] == ([True] if aside.is_file() else [])


def test_an_edit_that_would_break_the_file_is_not_merged(tmp_path, monkeypatch):
    # Both added the same key, in different places
    init, _, home, file, new = _edited_home(tmp_path, monkeypatch, "[flow]\nretries = 2\n" + CODING.removeprefix("[flow]\n"),
                                            new=CODING + "retries = 1\n")
    before = file.read_text()
    assert len(init.refresh_home(home)) == 1 and file.read_text() == before and new.is_file()


MINE = CODING.replace("max_cost = 5.0", "max_cost = 9.0")
COLLIDES = CODING.replace("max_cost = 5.0", "max_cost = 7.0")


@pytest.mark.parametrize("resolve", ["delete", "move", "copy"])
def test_a_collision_is_said_at_every_start_until_it_is_resolved(tmp_path, monkeypatch, resolve):
    init, template, home, file, new = _edited_home(tmp_path, monkeypatch, MINE, new=COLLIDES)
    said = init.refresh_home(home)
    assert len(said) == 1 and "\n" not in said[0] and str(file) in said[0] and "delete coding.toml.new" in said[0]
    assert file.read_text() == MINE and new.read_text() == COLLIDES
    assert init.refresh_home(home) == said and init.home_notes(home) == said == init.home_notes(home)
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 1)
    assert init.refresh_home(home) == said      # while another session uses the home, too
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 0)
    if resolve == "delete":
        new.unlink()
    elif resolve == "move":
        new.replace(file)
    else:
        file.write_text(COLLIDES)
    kept = file.read_text()
    assert init.home_notes(home) == [] == init.refresh_home(home)
    assert file.read_text() == kept and not new.exists()
    # The next version is merged against the one that was settled on
    (template / "flows/coding.toml").write_text(COLLIDES + "# more\n")
    init.refresh_home(home)
    assert file.read_text() == kept + "# more\n" and not new.exists()


def test_a_collision_takes_a_later_version_when_it_can_be_merged(tmp_path, monkeypatch):
    init, template, home, file, new = _edited_home(tmp_path, monkeypatch, MINE, new=COLLIDES)
    init.refresh_home(home)
    (template / "flows/coding.toml").write_text(COLLIDES + "# more\n")
    assert len(init.refresh_home(home)) == 1 and new.read_text() == COLLIDES + "# more\n"
    # A .new the person worked in is put aside when a later version takes its place
    new.write_text("my notes\n")
    (template / "flows/coding.toml").write_text(CODING_NEXT)
    init.refresh_home(home)
    assert file.read_text() == CODING_NEXT.replace("5.0", "9.0") and not new.exists()
    assert (home / init.REPLACED / "flows/coding.toml.new").read_text() == "my notes\n"


def test_taking_the_new_version_counts_even_when_the_next_one_comes_first(tmp_path, monkeypatch):
    init, template, home, file, new = _edited_home(tmp_path, monkeypatch, MINE, new=COLLIDES)
    init.refresh_home(home)
    file.write_text(COLLIDES)           # copied, with the .new still there and no start in between
    latest = CODING.replace("max_cost = 5.0", "max_cost = 8.0")
    (template / "flows/coding.toml").write_text(latest)
    assert init.refresh_home(home) == [] and file.read_text() == latest and not new.exists()


def test_each_new_file_the_person_worked_in_is_kept(tmp_path, monkeypatch):
    init, template, home, _, new = _edited_home(tmp_path, monkeypatch, MINE, new=COLLIDES)
    for n in (1, 2):
        init.refresh_home(home)
        new.write_text(f"notes {n}\n")
        (template / "flows/coding.toml").write_text(COLLIDES + f"# version {n}\n")
        said = init.refresh_home(home)
        # Said as it happens, with the name of the copy, and once more in the next chat
        copy = home / init.REPLACED / ("flows/coding.toml.new" + (".2" if n == 2 else ""))
        assert copy.read_text() == f"notes {n}\n"
        assert [str(copy) in note and "\n" not in note for note in said] == [True, False]
        assert init.home_notes(home) == said and init.home_notes(home) == said[1:]
    assert init.refresh_home(home) == said[1:]


class Stopped(BaseException):
    """The process ended here."""


def _stop_at(monkeypatch, n):
    """Stop at the nth change to a file: a write leaves half the data. Returns the changes made so far."""
    import os
    done = []

    def stopping(what, change, half=None):
        def changed(*args, **kwargs):
            done.append(what)
            if len(done) == n:
                if half:
                    half(*args)
                raise Stopped
            return change(*args, **kwargs)
        return changed
    write = Path.write_bytes
    monkeypatch.setattr(Path, "write_bytes", stopping("write", write, lambda path, data: write(path, data[:len(data) // 2])))
    monkeypatch.setattr(Path, "unlink", stopping("unlink", Path.unlink))
    monkeypatch.setattr(os, "replace", stopping("replace", os.replace))
    return done


NEIGHBOURS = "a = 1\nb = 2\nc = 3\n"


@pytest.mark.parametrize("then", ["same version", "next version", "edited"])
@pytest.mark.parametrize("start", ["edited", "untouched", "colliding"])
def test_an_update_stopped_anywhere_is_finished_by_the_next_start(tmp_path, monkeypatch, start, then):
    # Merged, the two changes are side by side: compared with the old base again, they look like one that collides
    new, edit = NEIGHBOURS.replace("c = 3", "c = 4"), start != "untouched"
    mine = NEIGHBOURS.replace("b = 2", "b = 9") if edit else NEIGHBOURS
    merged = new.replace("b = 2", "b = 9") if edit else new
    n = 0
    while True:
        n += 1
        folder = tmp_path / str(n)
        folder.mkdir()
        with monkeypatch.context() as patch:
            init, template, home, file, pending = _edited_home(folder, patch, mine, was=NEIGHBOURS, new=new, alone=True)
            if start == "colliding":        # with an earlier version, whose .new the person wrote in
                (template / "flows/coding.toml").write_text(NEIGHBOURS.replace("b = 2", "b = 5"))
                init.refresh_home(home)
                pending.write_text("notes\n")
                (template / "flows/coding.toml").write_text(new)
            with patch.context() as stop:
                done = _stop_at(stop, n)
                try:
                    init.refresh_home(home)
                    stopped = False
                except Stopped:
                    stopped = True
            assert file.read_text() in (mine, merged), n        # never half a file
            expected = merged
            if then == "next version":
                (template / "flows/coding.toml").write_text(new.replace("c = 4", "c = 5") + "d = 1\n")
                expected = merged.replace("c = 4", "c = 5") + "d = 1\n"
            elif then == "edited" and file.read_text() == merged and (home / init.TEMPLATE_BASE / "flows/coding.toml").read_text() == new:
                file.write_text(merged.replace("a = 1", "a = 7"))
                expected = merged.replace("a = 1", "a = 7")
            init.refresh_home(home)
            assert file.read_text() == expected and not pending.exists(), (n, done)
            assert init.refresh_home(home) == [] and init.unresolved_notes(home) == [], (n, done)
            assert not [p for p in (home / init.TEMPLATE_UPDATING).rglob("*") if p.is_file()], (n, done)
            if start == "colliding":
                copies = [p.read_text() for p in (home / init.REPLACED).rglob("*") if p.is_file() and p.suffix != ".part"]
                assert copies == ["notes\n"], (n, done)
                assert len(init.take_moved_notes(home)) == 1, (n, done)
        if not stopped:
            break
    assert n > 6    # the loop did stop at each write, not only run through


def test_an_offer_stopped_anywhere_is_still_reported(tmp_path, monkeypatch):
    """Stopped while a newer .new takes an older one's place, a collision never reads as settled."""
    latest = CODING.replace("max_cost = 5.0", "max_cost = 8.0")
    n, stopped = 0, True
    while stopped:
        n += 1
        folder = tmp_path / str(n)
        folder.mkdir()
        with monkeypatch.context() as patch:
            init, template, home, file, new = _edited_home(folder, patch, MINE, new=COLLIDES, alone=True)
            init.refresh_home(home)
            (template / "flows/coding.toml").write_text(latest)
            with patch.context() as stop:
                _stop_at(stop, n)
                try:
                    init.refresh_home(home)
                    stopped = False
                except Stopped:
                    pass
            assert len(init.refresh_home(home)) == 1 and file.read_text() == MINE and new.read_text() == latest, n
    assert n > 4


@pytest.mark.parametrize("then", ["same version", "next version"])
def test_a_version_taken_after_its_offer_was_stopped_is_settled(tmp_path, monkeypatch, then):
    """The .new was replaced and the process stopped; the person copied it over their file before the next start."""
    second, third = COLLIDES + "# second\n", CODING.replace("max_cost = 5.0", "max_cost = 8.0")
    n, stopped, taken = 0, True, 0
    while stopped:
        n += 1
        folder = tmp_path / str(n)
        folder.mkdir()
        with monkeypatch.context() as patch:
            init, template, home, file, new = _edited_home(folder, patch, MINE, new=COLLIDES, alone=True)
            init.refresh_home(home)
            (template / "flows/coding.toml").write_text(second)
            with patch.context() as stop:
                _stop_at(stop, n)
                try:
                    init.refresh_home(home)
                    stopped = False
                except Stopped:
                    pass
            if new.read_text() != second:
                continue
            taken += 1
            file.write_text(second)
            latest = second if then == "same version" else third
            (template / "flows/coding.toml").write_text(latest)
            assert init.refresh_home(home) == [], n
            assert file.read_text() == latest and not new.exists() and not (home / init.REPLACED).exists(), n
    assert taken > 3


def test_a_moved_default_stopped_anywhere_is_moved_and_said_once(tmp_path, monkeypatch):
    init, home, lines = _old_home(tmp_path, monkeypatch)
    # Only what this is about: a home for each stop would be slow with all the template's files
    template = tmp_path / "template"
    template.mkdir()
    shutil.copy(HOME_TEMPLATE / "modulus.toml", template)
    monkeypatch.setattr(init, "HOME_TEMPLATE", template)
    before = (home / "modulus.toml").read_text()
    after = before.replace(OLD_APPROVALS, lines)
    n, stopped = 0, True
    while stopped:
        n += 1
        root = tmp_path / str(n)
        root.mkdir()
        (root / "modulus.toml").write_text(before)
        with monkeypatch.context() as stop:
            _stop_at(stop, n)
            try:
                init.refresh_home(root)
                stopped = False
            except Stopped:
                pass
        assert (root / "modulus.toml").read_text() in (before, after), n
        init.refresh_home(root)
        assert (root / "modulus.toml").read_text() == after, n
        said = [note for note in init.take_moved_notes(root) if "CODE_APPROVALS" in note]
        assert len(said) == 1 and 'was "ask"' in said[0], n
    assert n > 6


def test_a_new_home_stopped_anywhere_has_no_files_that_look_edited(tmp_path, monkeypatch):
    init, template, _, _, _ = _edited_home(tmp_path, monkeypatch, CODING, alone=True)
    n, stopped = 0, True
    while stopped:
        n += 1
        root = tmp_path / str(n)
        (template / "flows/coding.toml").write_text(CODING)
        with monkeypatch.context() as stop:
            _stop_at(stop, n)
            try:
                init.init_home(root, quiet=True)
                stopped = False
            except Stopped:
                pass
        (template / "flows/coding.toml").write_text(CODING_NEXT)
        init.init_home(root, quiet=True)
        init.refresh_home(root)
        assert (root / "flows/coding.toml").read_text() == CODING_NEXT and init.unresolved_notes(root) == [], n
    assert n > 6


def test_setting_up_a_home_again_keeps_the_line_on_a_copy_for_the_next_chat(tmp_path, monkeypatch):
    init, _, home, file, new = _edited_home(tmp_path, monkeypatch, CODING, alone=True)
    new.write_text("notes\n")
    file.unlink()
    (home / "modulus.toml").unlink()
    init.init_home(home, quiet=True)
    copy = home / init.REPLACED / "flows/coding.toml.new"
    assert copy.read_text() == "notes\n" and [str(copy) in note for note in init.take_moved_notes(home)] == [True]


def test_a_read_only_file_left_by_a_stopped_write_doesnt_block_the_next(tmp_path, monkeypatch):
    init, _, home, file, _ = _edited_home(tmp_path, monkeypatch, CODING, alone=True)
    part = file.with_name(file.name + ".part")
    part.write_text("half")
    part.chmod(0o444)
    init.refresh_home(home)
    assert file.read_text() == CODING_NEXT and not part.exists()


def test_a_merge_that_cant_be_written_leaves_the_persons_file_whole(tmp_path, monkeypatch):
    mine = CODING.replace("max_cost", "# max_cost")
    init, _, home, file, _ = _edited_home(tmp_path, monkeypatch, mine)
    linked = tmp_path / "dotfiles.toml"     # kept elsewhere, as people do with settings
    file.replace(linked)
    file.symlink_to(linked)
    replace = init.os.replace

    def full_disk(*args):
        raise OSError("no space left")
    monkeypatch.setattr(init.os, "replace", full_disk)
    with pytest.raises(OSError):
        init.refresh_home(home)
    assert file.read_text() == mine
    monkeypatch.setattr(init.os, "replace", replace)
    init.refresh_home(home)
    assert file.is_symlink() and linked.read_text() == CODING_NEXT.replace("max_cost", "# max_cost")


def test_reset_home_resolves_a_collision(tmp_path, monkeypatch):
    init, _, home, file, new = _edited_home(tmp_path, monkeypatch, MINE, new=COLLIDES)
    init.refresh_home(home)
    init.init_home(home, update=True, quiet=True)
    assert file.read_text() == COLLIDES and not new.exists() and init.refresh_home(home) == []


@pytest.mark.parametrize("flow, where, shown", [("code", "home", True), ("flow", "home", True), ("code", "other", False)])
def test_every_chat_in_the_home_shows_an_unresolved_collision(tmp_path, monkeypatch, flow, where, shown):
    from types import SimpleNamespace
    init = importlib.import_module("modulus.cli.commands.init")
    run_module = importlib.import_module("modulus.cli.commands.run")
    home = tmp_path / "home"
    init.init_home(home, quiet=True)
    (home / "flows/coding.toml.new").write_text("newer\n")
    monkeypatch.setenv(HOME_ENV, str(home if where == "home" else tmp_path / "elsewhere"))
    monkeypatch.chdir(home)
    given = []

    def chat(*args, notes=None, **kwargs):
        given.extend(notes() if notes else [])
        return SimpleNamespace(run=lambda: None, restart_argv=None, session_settings=dict, update_first=False)
    monkeypatch.setattr("modulus.core.resources.runtime.terminal.TerminalChat", chat)
    monkeypatch.setattr(run_module, "setup_if_needed", lambda *args, **kwargs: True)
    monkeypatch.setattr(run_module.signal, "signal", lambda *args: None)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test")
    assert run_module.run(flow, open_browser=False, pull=False)
    assert ["coding.toml.new" in note for note in given] == ([True] if shown else [])


def test_a_tool_written_just_after_the_request_began_still_counts_as_new(flow_home, monkeypatch):
    import os
    t = tools()
    before = t["baseline"]("")
    t["write_file"]("functions/calc.py", 'from modulus.core.resources.tool import function\n\n'
                                         '@function("Double a number")\ndef double(n: int) -> int:\n    return n * 2\n')
    # The file system's coarser clock stamps it a few milliseconds before the request's start
    started = json.loads(before)["started"]
    os.utime(flow_home / "functions/calc.py", (started - 0.004, started - 0.004))
    load_function("functions/flow.create_agent")("doubler", "Doubles", "Use double.", tools=["functions/calc.double"])

    class Ctx:
        outputs = {"baseline": before}
    assert "hasn't been tried" in json.dumps(json.loads(t["check"]("", Ctx())))
