# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Modulus Flow, the agent that writes applications: its tools, the check of its work, and the command that starts it.
"""

import importlib
import json
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.cli.main import app
from modulus.core.build import load_function
from modulus.core.project import HOME_ENV, load_project
from tests.support.fakes import ScriptedLLM, tool_call
from tests.support.projects import AGENT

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
