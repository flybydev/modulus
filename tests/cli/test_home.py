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
import os
import shutil
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console
from typer.testing import CliRunner

from modulus.cli.commands.init import HOME_TEMPLATE, init_home
from modulus.cli.main import app
from modulus.cli.pick import choose_flow
from modulus.core.build import build_providers, load_function
from modulus.core.parser import TomlParser
from modulus.core.project import HOME_ENV, find_root, load_project
from modulus.core.resources.agent import Agent, _event_arguments
from modulus.core.resources.flow import Flow
from modulus.core.resources.tool import Function, function
from modulus.core.serving.deployment import Deployment
from modulus.terminal import TerminalChat, short_args
from tests.support.deployments import parse_deployment
from tests.support.fakes import ScriptedLLM, tool_call
from tests.support.paths import ROOT
from tests.support.projects import AGENT, project_problems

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
    monkeypatch.chdir(tmp_path)
    shutil.rmtree(home)

    result = runner.invoke(app, ["update", "--home-only", "--ollama", "http://10.0.0.5:11434"])
    assert result.exit_code == 0, result.output

    def files(root):
        return {p.relative_to(root).as_posix() for p in root.rglob("*")
                if p.is_file() and not {".modulus", "__pycache__"} & set(p.relative_to(root).parts)}
    assert files(home) == files(HOME_TEMPLATE)
    assert 'OLLAMA_URL = "http://10.0.0.5:11434"' in (home / "modulus.toml").read_text()

    # From anywhere, verify checks the home project
    result = runner.invoke(app, ["verify"])
    agents, flows = (len(list((HOME_TEMPLATE / folder).glob("*.toml"))) for folder in ("agents", "flows"))
    assert result.exit_code == 0 and f"{agents} agents, {flows} flows" in result.output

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
    assert choose_flow(project, "web", "run") == "web"
    assert choose_flow(project, "nope", "run") is None
    assert choose_flow(project, None, "run", interactive=False) is None
    assert "modulus run <name>" in capsys.readouterr().out

    answers = iter(["9", "2"])
    assert choose_flow(project, None, "run", ask=lambda _: next(answers), interactive=True) == "web"
    listing = capsys.readouterr().out
    assert "terminal" in listing and "web :9100  On the web" in listing and "from 1 to 2" in listing
    assert choose_flow(project, None, "run", ask=lambda _: "", interactive=True) == "default"
    assert choose_flow(project, None, "run", ask=lambda _: "web", interactive=True) == "web"

    del project.flows["web"]
    assert choose_flow(project, None, "run", interactive=False) == "default"


def test_the_editor_shows_one_flows_files(tmp_path):
    from modulus.editor.project import Project as EditorProject

    two_apps(tmp_path)
    (tmp_path / "agents/unused.toml").write_text(AGENT)
    focus = EditorProject(tmp_path, "web").library()["focus"]
    assert focus == {"flow": "web", "flows": ["web", "f"], "agents": ["x"]}
    assert EditorProject(tmp_path).library()["focus"] is None


# ----------------------------
# Terminal chats
# ----------------------------

def test_verify_terminal_chats(tmp_path):
    chat, wrong = '[node.t]\ntype = "terminal.chat"\nnext = ["f"]\n[node.f]\nflow = "f"\n', []
    for n, (flow, message) in enumerate((
            (chat, "no terminal.reply node"),
            (chat + 'next = ["r"]\n[node.r]\ntype = "terminal.reply"\n[node.u]\ntype = "terminal.chat"\nnext = ["f"]',
             "take over the terminal"))):
        problems = project_problems(tmp_path / str(n), {"agents/x.toml": AGENT, "flows/f.toml": '[node.a]\nagent = "x"',
                                                        "flows/d.toml": flow})
        if not any(message in p for p in problems):
            wrong.append((message, problems))
    assert not wrong, wrong


@function("Read a file")
def read_file(path: str) -> str:
    return "def word_count(text):\n    return len(words(text))\n"


def terminal_chat(*explainer_replies):
    team = {"explainer": Agent("explainer", ScriptedLLM(*explainer_replies),
                               tools={"read_file": Function("read_file", read_file)})}
    parser = TomlParser()
    flows = {"ask": Flow(parser.parse_flow_text("ask", '[node.explainer]\nagent = "explainer"'), team)}
    config = parse_deployment("demo", '[terminal.main]\ntitle = "Ask"\ninput = "ask"\n[flow.ask]\ninput = "main"')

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

FLOWS_FILES = ("modulus.toml", "agents/flow.toml", "agents/flow_review.toml", "flows/flow.toml", "flows/building.toml",
               "prompts/flow.prompt", "prompts/flow_review.prompt", "functions/flow.py", "functions/web.py",
               "functions/documents.py", "functions/code_tools/models.py")


@pytest.fixture
def flow_home(tmp_path, monkeypatch):
    """A home with Flow's own files. The code agent's would only make each check of the project slower."""
    home = tmp_path / "home"
    for rel in FLOWS_FILES:
        (home / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(HOME_TEMPLATE / rel, home / rel)
        # An hour old: on a fast machine, files just copied would count as written during the request
        old = time.time() - 3600
        os.utime(home / rel, (old, old))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test")
    monkeypatch.chdir(home)
    return home


def tools():
    return {n: load_function(f"functions/flow.{n}")
            for n in ("list_project", "read_file", "write_file", "check_project", "baseline", "check", "try_tool",
                      "create_agent", "create_flow", "undo")}


def test_flow_cant_write_bad_files(flow_home):
    write, wrong = tools()["write_file"], []
    for path, content, message in (
            ("agents/flow.toml", "x", "Flow's or the code agent's own files"),
            ("functions/code.py", "x", "Flow's or the code agent's own files"),
            ("../elsewhere.toml", "x", "isn't inside the project"),
            ("notes/x.txt", "x", "Files go directly in one of"),
            ("agents/bad name.toml", "x", "isn't a valid name"),
            ("agents/broken.toml", "[agent\n", "can't be read"),
            ("prompts/a.prompt", "[agent]\nllm = 'x'", "that's a TOML file, not a prompt"),
            ("functions/a.py", "def f(:\n    pass\n", "syntax error on line 1 (`def f(:`)")):
        try:
            write(path, content)
            said = "written"
        except ValueError as e:
            said = str(e)
        if message not in said:
            wrong.append((path, said))
    assert not wrong, wrong


def test_flow_writes_files_and_hears_whats_wrong(flow_home):
    t = tools()
    before = t["baseline"]("")
    result = t["write_file"]("flows/quiz.toml", '[node.a]\nagent = "quizzer"')
    # An agent that isn't written yet is for the next write, not a reason to write this file again
    assert result.startswith("Created flows/quiz.toml.\nStill to write (writing this file again won't fix these")
    assert "agent 'quizzer', which doesn't exist yet" in result

    ctx = SimpleNamespace(outputs={"baseline": before})
    verdict = json.loads(t["check"]("", ctx))
    assert verdict["ok"] is False and verdict["problems"] == [
        "flows/quiz.toml: Node 'a' uses agent 'quizzer', which doesn't exist yet (agents/quizzer.toml): "
        "create it, or use one of: flow, flow_review"]
    assert t["write_file"]("agents/quizzer.toml", AGENT) == "Created agents/quizzer.toml."
    assert json.loads(t["check"]("", ctx)) == {"ok": True}
    assert "quizzer" in t["list_project"]() and t["read_file"]("agents/quizzer.toml").startswith("\n[agent]")
    assert t["check_project"]() == "No problems."


def test_the_build_flow_sends_flow_back_until_its_work_checks_out(flow_home):
    from modulus.core.build import build_flows

    flows, built, _ = build_flows(load_project("."), ["building"])
    built["flow"].llm = ScriptedLLM(
        tool_call("write_file", path="flows/quiz.toml", content='[node.a]\nagent = "quizzer"'), "Made a quiz flow.",
        tool_call("write_file", path="agents/quizzer.toml", content=AGENT), "Added its agent too.",
        "Gave it a better prompt.")
    built["flow_review"].llm = ScriptedLLM("The quizzer's prompt is one word.\n\nROUTE: revise",
                                           "It does what was asked.\n\nROUTE: approved")
    result = flows["building"].run("make a quiz")
    assert [e["step"] for e in result.trace] == ["baseline", "flow", "check", "flow", "check", "review",
                                                 "flow", "check", "review", "done"]
    assert result.output == "Gave it a better prompt."


def test_create_agent_and_flow_write_a_working_app(flow_home):
    t = tools()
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
    assert t["create_flow"]("forecast", "Writes forecasts", ["forecaster"], terminal=False,
                            max_cost=1.25) == "Created flows/forecast.toml."
    assert "max_cost = 1.25" in (flow_home / "flows/forecast.toml").read_text()
    result = t["create_flow"]("weather", "Answers weather questions", ["weather"], title="Weather")
    assert result == "Created flows/weather.toml.\nStart it with: modulus run weather"
    # Each way in gets a name of its own, also beside an agent called chat
    t["create_flow"]("both", "x", ["weather"], web=True, api_path="ask", port=8300)
    assert t["check_project"]() == "No problems."
    t["create_flow"]("chat", "x", ["chat"], terminal=True)
    assert "[node.chat_in]" in (flow_home / "flows/chat.toml").read_text()
    project = load_project(flow_home)
    assert {(n, s.type) for n, s in project.flows["weather"].steps.items()} == {
        ("chat", "terminal.chat"), ("weather", "agent"), ("chat_reply", "terminal.reply")}
    assert project.flow_triggers("forecast") == []
    both = project.flows["both"].steps
    assert {(n, s.type) for n, s in both.items()} == {
        ("chat", "terminal.chat"), ("page", "web.chat"), ("api", "api.request"), ("weather", "agent"),
        ("chat_reply", "terminal.reply"), ("page_reply", "web.reply"), ("api_reply", "api.response")}
    assert both["api"].params == {"path": "/ask", "port": 8300}

    with pytest.raises(ValueError, match="needs a port"):
        t["create_flow"]("w2", "x", ["weather"], web=True)
    with pytest.raises(ValueError, match="Flow's or the code agent's own files"):
        t["create_agent"]("flow", "x", "y")
    # A tool whose file isn't written yet: the agent is written, and told what's still to write
    result = t["create_agent"]("news", "News", "You read the news.", tools=["functions/news.headlines"])
    assert "Still to write" in result and "functions/news.py doesn't exist yet" in result


def test_function_references_say_whats_wrong(flow_home):
    from modulus.core.verify.resources import function_problem, one_of
    wrong = []
    for ref, problem in (
            ("functions.weather.get_weather", '"functions.weather.get_weather" should be a path, then the function: '
                                              '"functions/weather.get_weather" (a / between the folder and the file)'),
            ("functions/nope.get", "functions/nope.py doesn't exist yet: create it, with a function get in it"),
            ("functions/web.get", "functions/web.py has no function get (it has: http_get)"),
            ("functions/web.http_get", None)):
        if (said := function_problem(ref)) != problem:
            wrong.append((ref, said))
    assert not wrong, wrong
    # The names to use instead, when there are many
    assert one_of("jihgfedcba") == ", or use one of: a, b, c, d, e, f, g, h (and 2 more)"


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


def test_what_is_wrong_with_a_file_is_said_when_its_written_or_tried(flow_home):
    t = tools()
    write, try_tool = t["write_file"], t["try_tool"]
    first = write("flows/loop.toml", '[node.a]\nagent = "flow"\nnext = ["nowhere"]')
    assert "Fix these in it, then write it again:\n- Node 'a' leads to node 'nowhere', which doesn't exist" in first
    again = write("flows/loop.toml", '[node.a]\nagent = "flow"\nnext = ["nowhere"]')
    assert "Writing it again didn't fix these" in again

    # The dice tool Flow once wrote: it uses Annotated without importing it
    result = write("functions/dice.py", 'from modulus.core.resources.tool import function\n\n'
                                        '@function("Roll dice")\ndef roll(dice: Annotated[str, "2d6"]) -> dict:\n'
                                        '    return {}\n')
    # Caught when the module loads, or (Python 3.14 and later, which read annotations only when asked) when its
    # tool's schema is made: either way before an agent uses it
    assert ("loading it fails, so no agent using it can start: NameError: name 'Annotated' is not defined" in result
            or "roll can't be a tool: NameError: name 'Annotated' is not defined" in result)
    assert "on line 4" in result

    # `join` is what a model sends when the \n in "\n".join(...) arrives as a real line break
    result = write("functions/dice.py", 'import random\nfrom typing import Annotated\n'
                                        'from modulus.core.resources.tool import function\n\n'
                                        '@function("Roll a die")\ndef roll(sides: Annotated[int, "Sides"] = 6) -> int:\n'
                                        '    return random.randint(1, sides)\n\n'
                                        '@function("Halve a number")\ndef halve(n: int) -> float:\n    return n / 0\n\n'
                                        'def join(items):\n    return "\n".join(items)\n')
    assert "were real new lines" in result and "Its tools: roll, halve. Try each with try_tool" in result
    assert load_function("functions/dice.join")(["a", "b"]) == "a\nb"
    assert "It returned: " in try_tool("functions/dice.roll", '{"sides": 20}')
    assert try_tool("functions/dice.halve", '{"n": 4}') == \
        "It raised ZeroDivisionError: division by zero on line 11 (`return n / 0`)"
    with pytest.raises(ValueError, match="no function nope"):
        try_tool("functions/dice.nope")
    with pytest.raises(ValueError, match="JSON object"):
        try_tool("functions/dice.halve", "[1]")


def test_the_build_check_wants_new_tools_that_load_and_were_tried(flow_home):
    t = tools()
    before = t["baseline"]("")
    t["write_file"]("functions/calc.py", 'from modulus.core.resources.tool import function\n\n'
                                         '@function("Double a number")\ndef double(n: int) -> int:\n    return n * 2\n')
    # The file system's coarser clock can stamp a file a few milliseconds before the request's start
    started = json.loads(before)["started"]
    os.utime(flow_home / "functions/calc.py", (started - 0.004, started - 0.004))
    (flow_home / "functions/broken.py").write_text("import nonexistent_package\n\ndef go(x: str) -> str:\n    return x\n")
    t["create_agent"]("doubler", "Doubles", "Use double.", tools=["functions/calc.double"])
    t["create_agent"]("user", "Uses it", "Use go.", tools=["functions/broken.go"])

    ctx = SimpleNamespace(outputs={"baseline": before})
    verdict = json.loads(t["check"]("", ctx))
    assert verdict["ok"] is False
    assert any(p.startswith("functions/broken.py: loading it fails") and "nonexistent_package" in p
               for p in verdict["problems"]), verdict
    assert [p for p in verdict["problems"] if "broken" not in p] == [
        "functions/calc.py: double hasn't been tried since it was written: call try_tool "
        "with realistic arguments, check the result is right, and fix it if it isn't"]
    (flow_home / "agents/user.toml").unlink()
    assert t["try_tool"]("functions/calc.double", '{"n": 4}') == "It returned: 8"
    assert json.loads(t["check"]("", ctx)) == {"ok": True}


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


def test_nothing_outside_the_home_template_is_written_for_the_code():
    """The code agent is an ordinary application of Modulus: only `modulus`, its alias, names it in code."""
    import ast
    import re

    package = ROOT / "modulus"
    allowed = {package / "cli/commands/code.py"}
    found = []
    for file in package.rglob("*.py"):
        source = file.read_text(encoding="utf-8")
        if "templates" in file.parts or file in allowed or not re.search("CODE_|code_review", source):
            continue
        tree = ast.parse(source)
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
    from modulus.terminal import Activity, diff_lines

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
    from modulus.terminal import Activity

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

    from modulus.terminal import Activity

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


def test_flow_undo_restores_modified_and_deletes_new_files(flow_home):
    import time

    t = tools()
    # Write a file before the undo window, then modify it and create a new file inside the window
    t["write_file"]("prompts/demo.prompt", "original prompt")
    since = time.time() + 0.001
    time.sleep(0.01)
    t["write_file"]("prompts/demo.prompt", "updated prompt")
    t["write_file"]("prompts/fresh.prompt", "brand new prompt")

    summary = t["undo"](since)
    assert "Put back 1 file(s): prompts/demo.prompt" in summary
    assert "Deleted 1 new file(s): prompts/fresh.prompt" in summary
    assert (flow_home / "prompts/demo.prompt").read_text(encoding="utf-8").strip() == "original prompt"
    assert not (flow_home / "prompts/fresh.prompt").exists()
    # Calling undo again has nothing left to revert
    assert "No files changed" in t["undo"](since)


# ----------------------------
# The agents in the home template
# ----------------------------

def _home_agents():
    """Each agent file of the home template, parsed, by its name without the ending."""
    files = sorted((HOME_TEMPLATE / "agents").glob("*.toml"))
    assert files
    return {path.stem: tomllib.loads(path.read_text(encoding="utf-8")) for path in files}


def test_quick_agent_uses_its_own_tier_defaulting_to_cheap():
    project = load_project(HOME_TEMPLATE)
    quick = _home_agents()["code_quick"]
    provider, llm = quick["provider"]["main"], quick["llm"]["cheap"]
    for name, used in (("PROVIDER", provider["type"]), ("PROVIDER_BASE_URL", provider["base_url"]),
                       ("MODEL", llm["model"]), ("EFFORT", llm["effort"])):
        assert used == f"@var:{name}_QUICK"
        assert project.vars.values[f"{name}_QUICK"] == f"@var:{name}_CHEAP"
    assert project.resolve("@var:MODEL_QUICK") == project.resolve("@var:MODEL_CHEAP")


def test_the_home_agents_prompts_have_the_rules_they_work_by():
    every = ("A model, version, API or tool you don't recognize may be newer than you: check it (a list, the docs, "
             "the web, or by running it) or ask, and don't refuse or \"correct\" it because of that.")
    rules = {"code": ["Tests are the specification.", "## Prefer a check to a rule", "When you delegate tests,"],
             "code_review": ["test_changes", "Weakened tests:", "Missing checks:"],
             "code_quick": ["Never change a test to make it pass.", 'starting with "ESCALATE:"'],
             "code_worker": ["Never delete, skip or loosen an existing test."],
             "code_triage": ['"the tests are failing, make them pass"']}
    agents = _home_agents()
    assert rules.keys() <= agents.keys()
    missing = []
    for name, agent in agents.items():
        prompt = agent["agent"]["prompt"]
        assert prompt.startswith("@file:"), name
        text = (HOME_TEMPLATE / prompt.removeprefix("@file:")).read_text(encoding="utf-8")
        missing += [(name, rule) for rule in (every, *rules.get(name, [])) if rule not in text]
    assert missing == []


def test_home_agents_list_the_tools_they_define_and_run_hooks_when_they_edit():
    # The read-only agents (ask, explore, review) deliberately run without hooks.
    read_only = {"code_ask", "code_explore", "code_review"}
    wrong = []
    for name, data in _home_agents().items():
        agent, defined = data.get("agent") or {}, set(data.get("tool") or {})
        listed = set(agent.get("tools") or [])
        wrong += [f"{name}: [tool.{tool}] is defined but not listed in [agent].tools" for tool in sorted(defined - listed)]
        wrong += [f"{name}: '{tool}' is listed in [agent].tools but has no [tool.{tool}] block"
                  for tool in sorted(listed - defined)]
        if name in read_only and agent.get("hooks"):
            wrong.append(f"{name} is read-only and should not run hooks")
        elif (name.startswith("code") and name not in read_only and agent.get("hooks") is not True
                and listed & {"edit_file", "write_file", "multi_edit", "run_command"}):
            wrong.append(f"{name} has edit or command tools but not hooks = true")
    assert not wrong, "\n".join(wrong)


def test_the_home_template_sets_only_what_has_no_default_in_the_code():
    """A default written into the person's file outlives a change of it: such a setting is a commented-out line."""
    import re

    from modulus.cli.commands.init import _template_setting, moved_defaults
    text = (HOME_TEMPLATE / "modulus.toml").read_text()
    files = [text, *(p.read_text() for folder in ("agents", "flows") for p in (HOME_TEMPLATE / folder).glob("*.toml"))]
    needed = {name for f in files for name in re.findall(r'"@var:(\w+)"', f)}
    # Setup's answers, and what the agents Modulus Flow writes refer to
    needed |= {"CODE_SETUP", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "OLLAMA_URL", "APP_MODEL"}
    assert set(tomllib.loads(text)["vars"]) - needed == set()
    for moved in moved_defaults():
        lines = _template_setting(text, moved.var)
        assert lines[0].startswith(moved.new_comment) and lines[-1] == f'# {moved.var} = "{moved.new}"'


# ----------------------------
# `modulus` on its own
# ----------------------------

def test_modulus_without_a_command_is_the_chat(tmp_path, monkeypatch):
    called = []

    def fake_code(setup, open_browser, carry_on, prompt, *args, **kwargs):
        called.append((Path.cwd(), prompt))
        return True
    monkeypatch.setattr("modulus.cli.commands.code", fake_code)
    runner = CliRunner()
    # --print's text isn't taken for the project
    for args, prompt in ((["--project", str(tmp_path)], None), (["--print", "hello world"], "hello world"),
                         (["-p", "fix X"], "fix X")):
        result = runner.invoke(app, args)
        assert result.exit_code == 0, (args, result.output)
        assert called.pop() == (tmp_path.resolve() if prompt is None else Path.cwd(), prompt) and not called, args

    # `modulus code` was once its name
    for args in (["code"], ["code", "-c"]):
        result = runner.invoke(app, args)
        assert result.exit_code != 0 and "No such command 'code'" in result.output, args
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0 and "\n  code " not in result.output


# ----------------------------
# A home from an older version
# ----------------------------

def _small_template(tmp_path, monkeypatch, *rels):
    """
    A home template with only modulus.toml and the template's `rels`, standing in for the next version's. Homes made from
    it are quick to make, and a test can change it.
    """
    init, template = importlib.import_module("modulus.cli.commands.init"), tmp_path / "template"
    for rel in ("modulus.toml", *rels):
        (template / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(HOME_TEMPLATE / rel, template / rel)
    monkeypatch.setattr(init, "HOME_TEMPLATE", template)
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 0)
    return init, template


def _folder(tmp_path, *case):
    """A folder of its own for one case of a test that loops."""
    folder = tmp_path / "-".join(str(part) for part in case)
    folder.mkdir()
    return folder


OLD_APPROVALS = ('# Command approval mode for run_command: "ask" (default), "classifier" (cheap-tier model judges every command), '
                 'or "allow" (run without asking; SANDBOX and secrets-file guard still apply)\nCODE_APPROVALS = "ask"\n')


def _old_home(tmp_path, monkeypatch, approvals=OLD_APPROVALS, whole=False):
    """
    A home project as Modulus 0.50 left it, with `approvals` as its lines for CODE_APPROVALS. It has only modulus.toml
    unless it's to be `whole`.
    """
    init = importlib.import_module("modulus.cli.commands.init")
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 0)
    if not whole:
        _small_template(tmp_path, monkeypatch)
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


def test_starting_and_updating_add_new_files_and_move_an_old_default(tmp_path, monkeypatch):
    """A home from before the modulus chat, updated each way there is: the person's files and settings stay."""
    new = ["flows/modulus.toml", "flows/working.toml", "agents/modulus.toml", "agents/coordinator.toml",
           "prompts/modulus.prompt", "prompts/coordinator.prompt", "functions/code_tools/coordination/escalate.py",
           "functions/code_tools/coordination/job.py"]
    for command in ("start", "update", "reset"):
        monkeypatch.chdir(tmp_path)
        init, home, lines = _old_home(_folder(tmp_path, command), monkeypatch, whole=True)
        for rel in new:
            (home / rel).unlink()
            (home / init.TEMPLATE_BASE / rel).unlink()
        (home / "prompts/code.prompt").write_text("My own prompt.\n")
        (home / "flows/mine.toml").write_text("# mine\n")
        before = (home / "modulus.toml").read_text()
        files = {p.relative_to(home) for p in home.rglob("*") if p.is_file()}
        if command == "start":
            importlib.import_module("modulus.cli.commands.code").ensure_code(home)
        else:
            monkeypatch.setenv(HOME_ENV, str(home))
            args = ["update", "--home-only", *(["--reset-home"] if command == "reset" else [])]
            result = CliRunner().invoke(app, args)
            assert result.exit_code == 0 and 'CODE_APPROVALS = "ask" under [vars]' in result.output, command
        for rel in new:
            assert (home / rel).read_bytes() == (HOME_TEMPLATE / rel).read_bytes(), (command, rel)
        # The template's comment and commented-out default stand where the old lines were; nothing else changed
        assert (home / "modulus.toml").read_text() == before.replace(OLD_APPROVALS, lines), command
        assert _approvals(home) is None, command
        assert ((home / "prompts/code.prompt").read_text() == "My own prompt.\n") == (command != "reset"), command
        assert files <= {p.relative_to(home) for p in home.rglob("*") if p.is_file()}, command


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


def test_a_value_the_person_chose_stays(tmp_path, monkeypatch):
    wrong = []
    # One that was never the default
    for value in ("allow", "classifier"):
        init, home, _ = _old_home(_folder(tmp_path, value), monkeypatch, OLD_APPROVALS.replace('= "ask"', f'= "{value}"'))
        before = (home / "modulus.toml").read_text()
        notes = init.refresh_home(home)
        if notes or (home / "modulus.toml").read_text() != before:
            wrong.append((value, notes, _approvals(home)))
    # The old default in a home written with the new one (its comment says so), from before moves were recorded
    for n, (setting, indent) in enumerate((s, i) for s in ('CODE_APPROVALS = "ask"', '\nCODE_APPROVALS = "ask"')
                                          for i in ("", "  ")):
        init, home, lines = _old_home(_folder(tmp_path, n), monkeypatch, approvals="")
        text = (home / "modulus.toml").read_text()
        chosen = "".join(indent + line for line in
                         lines.replace('# CODE_APPROVALS = "auto"', setting).splitlines(keepends=True))
        (home / "modulus.toml").write_text(text.replace("[vars]\n", "[vars]\n" + chosen, 1))
        notes = init.refresh_home(home)
        if notes or _approvals(home) != "ask":
            wrong.append(((setting, indent), notes, _approvals(home)))
    assert not wrong, wrong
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
    _, home, _ = _old_home(tmp_path, monkeypatch, whole=True)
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
    from tests.support.deployments import deployment_with
    from tests.support.projects import agents
    out = io.StringIO()
    chat = TerminalChat(SimpleNamespace(deployment=deployment_with(agents(a=["A"], b=["B"], c=["C"]), tmp_path)), "chat",
                        console=Console(file=out, width=200, color_system=None), notes=lambda: ["X was 1 and is now 2"])
    chat.banner()
    assert "  X was 1 and is now 2\n" in out.getvalue()


def test_a_home_from_before_bases_gets_new_files_and_this_versions_tools(tmp_path, monkeypatch):
    """Installed before 0.30: new tool files are added, its Python tools replaced (kept as .old), its edits kept."""
    tool, old_flow = "functions/code_tools/coordination/claude_sessions.py", "functions/code_tools/git/merge_step.py"
    agent = "agents/code.toml"
    init, template = _small_template(tmp_path, monkeypatch, tool, old_flow, agent)
    home = tmp_path / "home"
    init.init_home(home, quiet=True)
    shutil.rmtree(home / init.TEMPLATE_BASE)                # no bases: as old homes are
    (home / init.TEMPLATE_VERSION).unlink()
    (home / tool).unlink()                                  # a tool file that version didn't have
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
REL = "flows/coding.toml"


def _edited_home(tmp_path, monkeypatch, mine, was=CODING, new=CODING_NEXT):
    """A home whose flows/coding.toml came from template text `was`, is now `mine`, with `new` in this version's template."""
    init, template = _small_template(tmp_path, monkeypatch)
    (template / REL).parent.mkdir()
    (template / REL).write_text(was)
    home = tmp_path / "home"
    init.init_home(home, quiet=True)
    (home / REL).write_text(mine)
    (template / REL).write_text(new)
    return init, template, home, home / REL, home / (REL + ".new")


def test_the_home_project_is_left_alone_while_another_session_uses_it(tmp_path, monkeypatch):
    init, _, home, file, _ = _edited_home(tmp_path, monkeypatch, CODING)
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 1)
    assert init.refresh_home(home) == []                    # same version: nothing to say
    (home / init.TEMPLATE_VERSION).write_text("0.28.1\n")    # installed by an older Modulus
    notes = init.refresh_home(home)
    assert file.read_text() == CODING
    assert notes and "from Modulus 0.28.1" in notes[0] and "another Modulus session" in notes[0]


def test_a_commented_out_line_is_merged_with_the_new_version(tmp_path, monkeypatch):
    """The template changed the line below it, which left such a home three releases behind."""
    monkeypatch.setenv("PATH", "")      # without git
    # Beside it since an earlier version, which couldn't merge it: nothing, this version's, or an older one's
    for n, left_over in enumerate((None, CODING_NEXT, "an older version's\n")):
        init, _, home, file, new = _edited_home(_folder(tmp_path, n), monkeypatch, CODING.replace("max_cost", "# max_cost"))
        if left_over:
            new.write_text(left_over)
        *said, merged = init.refresh_home(home)
        assert merged == "flows/coding.toml: this version's changes merged into your edited copy", left_over
        assert file.read_text() == CODING_NEXT.replace("max_cost", "# max_cost") and not new.exists(), left_over
        assert init.refresh_home(home) == [], left_over
        # A .new Modulus can't tell from one the person worked in is put aside, not lost, and it says where
        aside = home / init.REPLACED / (REL + ".new")
        assert aside.is_file() == (left_over == "an older version's\n"), left_over
        assert [str(aside) in note for note in said] == ([True] if aside.is_file() else []), left_over


def test_an_edit_that_would_break_the_file_is_not_merged(tmp_path, monkeypatch):
    # Both added the same key, in different places
    init, _, home, file, new = _edited_home(tmp_path, monkeypatch, "[flow]\nretries = 2\n" + CODING.removeprefix("[flow]\n"),
                                            new=CODING + "retries = 1\n")
    before = file.read_text()
    assert len(init.refresh_home(home)) == 1 and file.read_text() == before and new.is_file()


MINE = CODING.replace("max_cost = 5.0", "max_cost = 9.0")
COLLIDES = CODING.replace("max_cost = 5.0", "max_cost = 7.0")


def test_a_collision_is_said_at_every_start_until_it_is_resolved(tmp_path, monkeypatch):
    for resolve in ("delete", "move", "copy", "reset"):
        init, template, home, file, new = _edited_home(_folder(tmp_path, resolve), monkeypatch, MINE, new=COLLIDES)
        said = init.refresh_home(home)
        assert len(said) == 1 and "\n" not in said[0], (resolve, said)
        assert str(file) in said[0] and "delete coding.toml.new" in said[0], (resolve, said)
        assert file.read_text() == MINE and new.read_text() == COLLIDES, resolve
        assert init.refresh_home(home) == said and init.home_notes(home) == said == init.home_notes(home), resolve
        monkeypatch.setattr(init, "_live_sessions_on", lambda root: 1)
        assert init.refresh_home(home) == said, resolve     # while another session uses the home, too
        monkeypatch.setattr(init, "_live_sessions_on", lambda root: 0)
        if resolve == "delete":
            new.unlink()
        elif resolve == "move":
            new.replace(file)
        elif resolve == "copy":
            file.write_text(COLLIDES)
        else:
            init.init_home(home, update=True, quiet=True)       # --reset-home
            assert not new.exists(), resolve
        kept = file.read_text()
        assert kept == (MINE if resolve == "delete" else COLLIDES), resolve
        assert init.home_notes(home) == [] == init.refresh_home(home), resolve
        assert file.read_text() == kept and not new.exists(), resolve
        # The next version is merged against the one that was settled on
        (template / REL).write_text(COLLIDES + "# more\n")
        init.refresh_home(home)
        assert file.read_text() == kept + "# more\n" and not new.exists(), resolve


def test_a_collision_takes_a_later_version_when_it_can_be_merged(tmp_path, monkeypatch):
    init, template, home, file, new = _edited_home(tmp_path, monkeypatch, MINE, new=COLLIDES)
    init.refresh_home(home)
    (template / REL).write_text(COLLIDES + "# more\n")
    assert len(init.refresh_home(home)) == 1 and new.read_text() == COLLIDES + "# more\n"
    # A .new the person worked in is put aside when a later version takes its place
    new.write_text("my notes\n")
    (template / REL).write_text(CODING_NEXT)
    init.refresh_home(home)
    assert file.read_text() == CODING_NEXT.replace("5.0", "9.0") and not new.exists()
    assert (home / init.REPLACED / (REL + ".new")).read_text() == "my notes\n"


def test_taking_the_new_version_counts_even_when_the_next_one_comes_first(tmp_path, monkeypatch):
    init, template, home, file, new = _edited_home(tmp_path, monkeypatch, MINE, new=COLLIDES)
    init.refresh_home(home)
    file.write_text(COLLIDES)           # copied, with the .new still there and no start in between
    latest = CODING.replace("max_cost = 5.0", "max_cost = 8.0")
    (template / REL).write_text(latest)
    assert init.refresh_home(home) == [] and file.read_text() == latest and not new.exists()


def test_each_new_file_the_person_worked_in_is_kept(tmp_path, monkeypatch):
    init, template, home, _, new = _edited_home(tmp_path, monkeypatch, MINE, new=COLLIDES)
    for n in (1, 2):
        init.refresh_home(home)
        new.write_text(f"notes {n}\n")
        (template / REL).write_text(COLLIDES + f"# version {n}\n")
        said = init.refresh_home(home)
        # Said as it happens, with the name of the copy, and once more in the next chat
        copy = home / init.REPLACED / (REL + ".new" + (".2" if n == 2 else ""))
        assert copy.read_text() == f"notes {n}\n"
        assert [str(copy) in note and "\n" not in note for note in said] == [True, False]
        assert init.home_notes(home) == said and init.home_notes(home) == said[1:]
    assert init.refresh_home(home) == said[1:]


class Stopped(BaseException):
    """The process ended here."""


def _stop_at(monkeypatch, n):
    """Stop at the nth change to a file: a write leaves half the data. Returns the changes made so far."""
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


def test_an_update_stopped_anywhere_is_finished_by_the_next_start(tmp_path, monkeypatch):
    for start in ("edited", "untouched", "colliding"):
        for then in ("same version", "next version", "edited"):
            # Merged, the two changes are side by side: compared with the old base again, they look like one that collides
            new, edit = NEIGHBOURS.replace("c = 3", "c = 4"), start != "untouched"
            mine = NEIGHBOURS.replace("b = 2", "b = 9") if edit else NEIGHBOURS
            merged = new.replace("b = 2", "b = 9") if edit else new
            n, stopped = 0, True
            while stopped:
                n += 1
                case = (start, then, n)
                with monkeypatch.context() as patch:
                    init, template, home, file, pending = _edited_home(_folder(tmp_path, *case), patch, mine, was=NEIGHBOURS,
                                                                       new=new)
                    if start == "colliding":        # with an earlier version, whose .new the person wrote in
                        (template / REL).write_text(NEIGHBOURS.replace("b = 2", "b = 5"))
                        init.refresh_home(home)
                        pending.write_text("notes\n")
                        (template / REL).write_text(new)
                    with patch.context() as stop:
                        done = _stop_at(stop, n)
                        try:
                            init.refresh_home(home)
                            stopped = False
                        except Stopped:
                            pass
                    assert file.read_text() in (mine, merged), case        # never half a file
                    expected = merged
                    if then == "next version":
                        (template / REL).write_text(new.replace("c = 4", "c = 5") + "d = 1\n")
                        expected = merged.replace("c = 4", "c = 5") + "d = 1\n"
                    elif then == "edited" and file.read_text() == merged and (home / init.TEMPLATE_BASE / REL).read_text() == new:
                        file.write_text(merged.replace("a = 1", "a = 7"))
                        expected = merged.replace("a = 1", "a = 7")
                    init.refresh_home(home)
                    assert file.read_text() == expected and not pending.exists(), (case, done)
                    assert init.refresh_home(home) == [] and init.unresolved_notes(home) == [], (case, done)
                    assert not [p for p in (home / init.TEMPLATE_UPDATING).rglob("*") if p.is_file()], (case, done)
                    if start == "colliding":
                        copies = [p.read_text() for p in (home / init.REPLACED).rglob("*") if p.is_file() and p.suffix != ".part"]
                        assert copies == ["notes\n"], (case, done)
                        assert len(init.take_moved_notes(home)) == 1, (case, done)
            assert n > 6, (start, then)     # the loop did stop at each write, not only run through


def test_an_offer_stopped_anywhere_is_still_reported(tmp_path, monkeypatch):
    """Stopped while a newer .new takes an older one's place, a collision never reads as settled."""
    latest = CODING.replace("max_cost = 5.0", "max_cost = 8.0")
    n, stopped = 0, True
    while stopped:
        n += 1
        with monkeypatch.context() as patch:
            init, template, home, file, new = _edited_home(_folder(tmp_path, n), patch, MINE, new=COLLIDES)
            init.refresh_home(home)
            (template / REL).write_text(latest)
            with patch.context() as stop:
                _stop_at(stop, n)
                try:
                    init.refresh_home(home)
                    stopped = False
                except Stopped:
                    pass
            assert len(init.refresh_home(home)) == 1 and file.read_text() == MINE and new.read_text() == latest, n
    assert n > 4


def test_a_version_taken_after_its_offer_was_stopped_is_settled(tmp_path, monkeypatch):
    """The .new was replaced and the process stopped; the person copied it over their file before the next start."""
    second, third = COLLIDES + "# second\n", CODING.replace("max_cost = 5.0", "max_cost = 8.0")
    for then, latest in (("same version", second), ("next version", third)):
        n, stopped, taken = 0, True, 0
        while stopped:
            n += 1
            with monkeypatch.context() as patch:
                init, template, home, file, new = _edited_home(_folder(tmp_path, then, n), patch, MINE, new=COLLIDES)
                init.refresh_home(home)
                (template / REL).write_text(second)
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
                (template / REL).write_text(latest)
                assert init.refresh_home(home) == [], (then, n)
                assert file.read_text() == latest and not new.exists() and not (home / init.REPLACED).exists(), (then, n)
        assert taken > 3, then


def test_a_moved_default_stopped_anywhere_is_moved_and_said_once(tmp_path, monkeypatch):
    init, home, lines = _old_home(tmp_path, monkeypatch)
    before = (home / "modulus.toml").read_text()
    after = before.replace(OLD_APPROVALS, lines)
    n, stopped = 0, True
    while stopped:
        n += 1
        root = _folder(tmp_path, n)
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
    init, template, _, _, _ = _edited_home(tmp_path, monkeypatch, CODING)
    n, stopped = 0, True
    while stopped:
        n += 1
        root = tmp_path / str(n)
        (template / REL).write_text(CODING)
        with monkeypatch.context() as stop:
            _stop_at(stop, n)
            try:
                init.init_home(root, quiet=True)
                stopped = False
            except Stopped:
                pass
        (template / REL).write_text(CODING_NEXT)
        init.init_home(root, quiet=True)
        init.refresh_home(root)
        assert (root / REL).read_text() == CODING_NEXT and init.unresolved_notes(root) == [], n
    assert n > 6


GONE = "functions/tools/old.py"


def _home_with_a_departed_file(tmp_path, monkeypatch, mine=NEIGHBOURS):
    """A home whose functions/tools/old.py came from a template that had it, is now `mine`, and has left the template."""
    init, template = _small_template(tmp_path, monkeypatch)
    (template / GONE).parent.mkdir(parents=True)
    (template / GONE).write_text(NEIGHBOURS)
    home = tmp_path / "home"
    init.init_home(home, quiet=True)
    (home / GONE).write_text(mine)
    (template / GONE).unlink()
    return init, template, home, home / GONE


def _records(init, home):
    """The records an update keeps, of files other than modulus.toml."""
    return [path for folder in (init.TEMPLATE_BASE, init.TEMPLATE_OFFERED, init.TEMPLATE_UPDATING)
            for path in (home / folder).rglob("*") if path.is_file() and path.name != "modulus.toml" and path.suffix != ".part"]


def test_a_file_that_left_the_template_is_removed_with_its_records(tmp_path, monkeypatch):
    init, _, home, file = _home_with_a_departed_file(tmp_path, monkeypatch)
    own = home / "functions" / "mine.py"        # never installed by Modulus
    own.write_text(NEIGHBOURS)
    compiled = file.parent / "__pycache__" / "old.cpython-312.pyc"      # it has been run
    compiled.parent.mkdir()
    compiled.write_bytes(b"compiled")
    settings = (home / "modulus.toml").read_bytes()
    assert init.refresh_home(home) == ["1 file removed that this version of Modulus no longer has"]
    assert not file.parent.exists() and _records(init, home) == [] and not (home / init.REPLACED).exists()
    assert own.read_text() == NEIGHBOURS and (home / "modulus.toml").read_bytes() == settings
    assert (home / init.TEMPLATE_BASE / "modulus.toml").is_file()
    assert init.refresh_home(home) == []
    # The person's own file of that name, made later, isn't Modulus's
    file.parent.mkdir()
    file.write_text(NEIGHBOURS)
    assert init.refresh_home(home) == [] and file.read_text() == NEIGHBOURS


def test_an_edited_file_that_left_the_template_is_kept_aside_and_said(tmp_path, monkeypatch):
    init, _, home, file = _home_with_a_departed_file(tmp_path, monkeypatch, "mine\n")
    earlier = home / init.REPLACED / GONE       # another copy, of an earlier edit
    earlier.parent.mkdir(parents=True)
    earlier.write_text("earlier\n")
    said, removed = init.refresh_home(home)
    copy = home / init.REPLACED / (GONE + ".2")
    assert copy.read_text() == "mine\n" and earlier.read_text() == "earlier\n"
    assert str(file) in said and str(copy) in said and "edited" in said and "\n" not in said and "1 file" in removed
    assert not file.exists() and _records(init, home) == []
    assert init.home_notes(home) == [said] and init.home_notes(home) == [] == init.refresh_home(home)


def test_a_file_that_left_the_template_stays_when_its_not_known_to_be_modulus_s_or_is_in_use(tmp_path, monkeypatch):
    init, _, home, file = _home_with_a_departed_file(tmp_path, monkeypatch)
    before = _records(init, home)
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 1)
    assert init.refresh_home(home) == [] and file.is_file() and _records(init, home) == before != []
    # A home from before the records were kept
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 0)
    shutil.rmtree(home / init.TEMPLATE_BASE)
    assert init.refresh_home(home) == [] and file.read_text() == NEIGHBOURS


def test_a_file_that_left_the_template_while_its_new_version_waited(tmp_path, monkeypatch):
    """The .new beside it goes too, except one the person wrote in; the version they took from it isn't an edit."""
    for then, copies in (("waits", [MINE]), ("taken", []), ("worked in", [MINE, "notes\n"])):
        init, template, home, file, new = _edited_home(_folder(tmp_path, then), monkeypatch, MINE, new=COLLIDES)
        init.refresh_home(home)
        if then == "taken":
            new.replace(file)
        elif then == "worked in":
            new.write_text("notes\n")
        (template / REL).unlink()
        init.refresh_home(home)
        assert not file.exists() and not new.exists() and _records(init, home) == [], then
        assert [p.read_text() for p in sorted((home / init.REPLACED).rglob("*")) if p.is_file()] == copies, then


def test_an_edited_file_that_imports_what_left_the_template_is_replaced_and_kept_aside(tmp_path, monkeypatch):
    """Kept or merged, it couldn't load: `tools/old.py` is now `moved/new.py`."""
    was, new = "from tools.old import b\nx = 1\ny = 2\n", "from moved.new import b\nx = 1\ny = 2\n"
    late = "def late():\n    from tools import old\n    return old\n"
    for case, mine, template_now, replaced in (
            ("collides", was.replace("import b", "import b  # mine"), new, True),
            ("merges", was + late, new, True),
            ("unchanged in the template", "y = 2\n" + late, "y = 2\n", True),
            ("merges without it", was + "z = 3\n", new, False)):
        init, template, home, _ = _home_with_a_departed_file(_folder(tmp_path, case), monkeypatch)
        rel = "functions/main.py"
        file, moved = home / rel, template / "functions/moved/new.py"
        first = "y = 2\n" if case == "unchanged in the template" else was
        for path in (file, home / init.TEMPLATE_BASE / rel):
            path.write_text(first)
        file.write_text(mine)
        moved.parent.mkdir()
        moved.write_text(NEIGHBOURS)
        (template / rel).write_text(template_now)
        said = [note for note in init.refresh_home(home) if str(file) in note]
        copy = home / init.REPLACED / rel
        if replaced:
            assert file.read_text() == template_now and copy.read_text() == mine, case
            assert len(said) == 1 and str(copy) in said[0] and not (home / (rel + ".new")).exists(), (case, said)
        else:
            assert file.read_text() == new + "z = 3\n" and not copy.exists() and said == [], case
        load_function(f"{home}/functions/main.__name__")
        assert init.home_notes(home) == said and init.refresh_home(home) == [], case


def test_a_removal_stopped_anywhere_is_finished_and_loses_no_edit(tmp_path, monkeypatch):
    for mine in (NEIGHBOURS, "mine\n"):
        n, stopped = 0, True
        while stopped:
            n += 1
            case = ("same" if mine == NEIGHBOURS else "edited", n)
            with monkeypatch.context() as patch:
                init, _, home, file = _home_with_a_departed_file(_folder(tmp_path, *case), patch, mine)
                with patch.context() as stop:
                    _stop_at(stop, n)
                    try:
                        init.refresh_home(home)
                        stopped = False
                    except Stopped:
                        pass
                copy = home / init.REPLACED / GONE
                assert file.is_file() and file.read_text() == mine or mine == NEIGHBOURS or copy.read_text() == mine, case
                init.refresh_home(home)
                assert not file.parent.exists() and _records(init, home) == [], case
                kept = [p for p in (home / init.REPLACED).rglob("*") if p.is_file()]
                assert kept == ([] if mine == NEIGHBOURS else [copy]) and all(p.read_text() == mine for p in kept), case
                assert [str(copy) in note for note in init.take_moved_notes(home)] == [True] * len(kept), case
        assert n > (3 if mine == NEIGHBOURS else 8), mine


def test_setting_up_a_home_again_keeps_the_line_on_a_copy_for_the_next_chat(tmp_path, monkeypatch):
    init, _, home, file, new = _edited_home(tmp_path, monkeypatch, CODING)
    new.write_text("notes\n")
    file.unlink()
    (home / "modulus.toml").unlink()
    init.init_home(home, quiet=True)
    copy = home / init.REPLACED / (REL + ".new")
    assert copy.read_text() == "notes\n" and [str(copy) in note for note in init.take_moved_notes(home)] == [True]


def test_a_read_only_file_left_by_a_stopped_write_doesnt_block_the_next(tmp_path, monkeypatch):
    init, _, home, file, _ = _edited_home(tmp_path, monkeypatch, CODING)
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


def test_every_chat_in_the_home_shows_an_unresolved_collision(tmp_path, monkeypatch):
    run_module = importlib.import_module("modulus.cli.commands.run")
    home = tmp_path / "home"
    init_home(home, quiet=True)
    (home / "flows/coding.toml.new").write_text("newer\n")
    given = []

    def chat(*args, notes=None, **kwargs):
        given.extend(notes() if notes else [])
        return SimpleNamespace(run=lambda: None, restart_argv=None, session_settings=dict, update_first=False)
    monkeypatch.setattr("modulus.terminal.TerminalChat", chat)
    monkeypatch.setattr(run_module, "setup_if_needed", lambda *args, **kwargs: True)
    monkeypatch.setattr(run_module.signal, "signal", lambda *args: None)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test")
    for flow, where, shown in (("code", "home", True), ("flow", "home", True), ("code", "elsewhere", False)):
        monkeypatch.setenv(HOME_ENV, str(tmp_path / where))
        monkeypatch.chdir(home)
        given.clear()
        assert run_module.run(flow, open_browser=False, pull=False)
        assert ["coding.toml.new" in note for note in given] == ([True] if shown else []), (flow, where)
