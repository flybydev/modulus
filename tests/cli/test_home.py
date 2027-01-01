# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Where the project is, choosing a flow, terminal chats, the home template's agents, and `modulus` on its own.
"""

import io
import json
import shutil
import threading
import time
import tomllib
from pathlib import Path

from rich.console import Console
from typer.testing import CliRunner

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.cli.main import app
from modulus.cli.pick import choose_flow
from modulus.core.build import build_providers
from modulus.core.parser import TomlParser
from modulus.core.project import HOME_ENV, find_root, load_project
from modulus.core.resources.agent import Agent
from modulus.core.resources.agent.records import _event_arguments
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


# ----------------------------
# The agents in the home template
# ----------------------------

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
