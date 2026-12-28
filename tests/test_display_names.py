# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
`title`: the name people see for an agent or a flow node. The three chats of the home project show one name per role, a
project without titles looks as it always did, and everything a program reads keeps the real names.
"""
import io
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from modulus.core import build
from modulus.core.build import build_flows, load_function
from modulus.core.models.flow import FlowConfig, StepConfig
from modulus.core.nodes import load_node_types
from modulus.core.project import load_project
from modulus.core.resources.agent import Agent
from modulus.core.resources.deployment import Deployment
from modulus.core.resources.flow import Flow
from modulus.core.resources.runtime.dashboard.inspector import collect_dashboard_items
from modulus.core.resources.runtime.terminal import Activity, TerminalChat
from modulus.core.verify import verify_project
from modulus.editor.document import read_blocks, write_blocks
from tests.fakes import ScriptedLLM, tool_call
from tests.test_escalation import _home, _worker  # noqa: F401


@pytest.fixture
def chat_of(tmp_path, repo, monkeypatch, _home):  # noqa: F811
    """A chat of the home project with scripted models: say(text, agent=[replies]) returns what it printed."""
    home = tmp_path / "home"
    shutil.copytree(_home, home)
    monkeypatch.chdir(home)
    build._shared_conversations.clear()

    def start(name):
        project = load_project(home)
        config = project.flow_service(name)
        assert config is not None
        flows, agents, memories = build_flows(project, project.deployment_flows(config))

        class Source:
            deployment = Deployment(config, flows, memories, root=home, vars=project.vars.values)
        out = io.StringIO()
        chat = TerminalChat(Source(), "chat", session_id="s", console=Console(file=out, width=160, color_system=None))

        def say(text, **replies):
            for agent in agents.values():
                agent.llm = agent.escalate_llm = ScriptedLLM("should not run")
            for who, said in replies.items():
                agents[who].llm = agents[who].escalate_llm = ScriptedLLM(*said)
            out.seek(0)
            out.truncate()
            chat.send(text)
            return [re.sub(r"^(\s*)\d\d:\d\d:\d\d ", r"\1", line).rstrip() for line in out.getvalue().splitlines()]
        return say, chat, out
    return start


def _named(lines):
    """The step lines and notices, without what goes with them."""
    return [line.strip() for line in lines if re.match(r"\s*(⏺ \w+(  round \d+)?$|→ )", line)]


INTERNAL = re.compile(r"\b(working|coding|building|lead|hand_off|ended|code_\w+|code)\b|runs flow|→ (check|answer|job|baseline)")


def test_the_modulus_chat_shows_one_name_for_each_role(chat_of):
    say, _, _ = chat_of("modulus")
    seen = [say("what is left?", modulus=["The parser, the index"]),
            say("do the first", modulus=[tool_call("escalate", to="coder", task="Fix the parser"), "One file"],
                code=[tool_call("write_file", path="README.md", content="# Calc\n"), "Fixed the parser"]),
            say("do it all", modulus=[tool_call("escalate", to="coordinator", task="Two parts"), "Two"],
                coordinator=["Started a worker"])]
    with _worker():
        seen += [say("how is it?", coordinator=["The first is testing"]), say("@modulus where is add?", modulus=["In calc.py"])]
    seen.append(say("thanks", modulus=["Sure thing"]))
    assert [_named(lines) for lines in seen] == [
        ["⏺ modulus"],
        ["⏺ modulus", '→ The coder takes this over: Fix the parser. To keep it here, stop it and say "just do it".', "⏺ coder"],
        ["⏺ modulus", '→ The coordinator takes this over: Two parts. To keep it here, stop it and say "just do it".',
         "⏺ coordinator"],
        ["→ The coordinator answers while its workers run. Start a message with @modulus to ask modulus instead.",
         "⏺ coordinator"],
        ["⏺ modulus"],
        ["→ modulus answers again: the coordinator's job is done.", "⏺ modulus"]]
    assert not [line for lines in seen for line in lines if INTERNAL.search(line)]


@pytest.mark.parametrize("name, agent, shown", [("code", "code", ["⏺ coder"]), ("flow", "flow", ["⏺ flow", "⏺ review"])])
def test_the_other_chats_show_one_name_too(chat_of, name, agent, shown):
    say, _, _ = chat_of(name)
    lines = say("@task look around", **{agent: ["Nothing to change"]})
    assert _named(lines) == shown and not [line for line in lines if INTERNAL.search(line)]


def test_the_task_list_names_the_role_at_work(chat_of, monkeypatch):
    say, chat, _ = chat_of("modulus")
    doing = set()
    monkeypatch.setattr(chat, "publish_attach", lambda line: doing.add(chat.tasks.current.doing))
    # Not on the main thread, as in the full-screen chat
    with ThreadPoolExecutor(1) as pool:
        pool.submit(say, "do the first", modulus=[tool_call("escalate", to="coder", task="Fix the parser"), "One file"],
                    code=["Nothing to change"]).result()
    assert {"step modulus", "step coder"} <= doing
    assert not doing & {"step working", "step coding", "step lead", "step code"}


@pytest.mark.parametrize("name, replies", [
    ("modulus", {"modulus": [tool_call("escalate", to="coder", task="Fix the parser"), "One file"], "code": ["Nothing"]}),
    ("code", {"code": ["Nothing"]}), ("flow", {"flow": ["Nothing"]})])
def test_the_steps_so_far_name_no_plumbing_of_the_chats(chat_of, monkeypatch, name, replies):
    say, _, _ = chat_of(name)
    drawn, steps, on_event = set(), [], Activity.on_event

    def watch(self, event):
        on_event(self, event)
        drawn.add(str(self._trail()))
        steps[:] = [item[0] for item in self.trail]
    monkeypatch.setattr(Activity, "on_event", watch)
    say("do the first" if name == "modulus" else "@task look around", **replies)
    # Each chat has one step with a name for people, and a line of one step says nothing
    assert len(steps) == 2 and steps[-1] == "answer" and drawn == {"None"}


@pytest.mark.parametrize("title, line", [
    ("author", "  author ✓ › editor ●"), (None, "  rules ✓ › draft ✓ › edit ●")])
def test_the_steps_so_far_go_by_their_titles(title, line):
    activity = Activity(Console(file=io.StringIO()))
    for step, agent in (("rules", None), ("draft", "writer"), ("edit", "editor")):
        shown = {"title": {"draft": title, "edit": "editor"}[step]} if title and agent else {}
        where = {"flow": "pages", "step": step, "agent": agent, "type": "agent" if agent else "function", "depth": 0}
        activity.on_event({"event": "step", **where, **shown})
        if step != "edit":
            activity.on_event({"event": "step_done", **where, "next": [], "elapsed": 1})
    assert str(activity._trail()) == line


def test_a_pause_names_the_role_and_the_real_step(chat_of):
    _, chat, out = chat_of("modulus")
    event = SimpleNamespace(error={"message": "Stopped", "flow": "modulus", "step": "working", "stopped": True}, response=None)
    activity = Activity(chat.console)

    def paused():
        out.seek(0)
        out.truncate()
        chat.print_reply(event, activity)
        return out.getvalue().splitlines()[0]
    assert "Paused during working  /resume" in paused()
    for step in ({"flow": "modulus", "step": "working", "title": "", "subflow": "working", "depth": 0},
                 {"flow": "working", "step": "coder", "title": "coder", "subflow": "coding", "depth": 1},
                 {"flow": "coding", "step": "rules", "depth": 2}):
        activity.on_event({"event": "step", "agent": None, "type": "function", **step})
    assert "Paused during coder  (flow modulus, step working)  /resume" in paused()
    # A step the project gives no title is named as it is
    activity.on_event({"event": "step", "flow": "f", "step": "writer", "agent": "writer", "type": "agent", "depth": 0})
    assert "Paused during working  /resume" in paused()


def test_the_dashboard_names_the_role_and_not_its_plumbing():
    activity = Activity(Console(file=io.StringIO()))
    for step in ({"flow": "modulus", "step": "working", "title": "", "subflow": "working", "depth": 0},
                 {"flow": "working", "step": "coder", "title": "coder", "subflow": "coding", "depth": 1},
                 {"flow": "coding", "step": "rules", "depth": 2}):
        activity.on_event({"event": "step", "agent": None, "type": "function", **step})
    items = collect_dashboard_items(SimpleNamespace(_active_activity=activity))
    assert [item["title"] for item in items] == ["subagent coder"]


def test_trace_gives_the_real_names_after_the_title(chat_of):
    _, chat, out = chat_of("modulus")
    step = {"step": "lead", "agent": "code", "model": "m", "elapsed": 1}
    chat._trace_step({**step, "title": "coder"}, 0)
    chat._trace_step({**step, "title": ""}, 0)
    chat._trace_step(step, 0)       # a run saved before there were titles
    assert [line.rstrip() for line in out.getvalue().splitlines()] == [
        "⏺ coder  code · as lead · m · 1s", "⏺ code  as lead · m · 1s", "⏺ code  as lead · m · 1s"]


def test_the_name_of_who_listens_is_the_one_the_next_steps_go_by(chat_of):
    say, _, _ = chat_of("modulus")
    listening = load_function("functions/code.listening")
    assert listening("s") == ""
    say("do the first", modulus=[tool_call("escalate", to="coder", task="Fix the parser"), "One file"],
        code=["Which name do you want?"])
    who = listening("s")
    assert _named(say("the old one", code=["Nothing to change"]))[-1] == f"⏺ {who}" == "⏺ coder"
    say("do it all", modulus=[tool_call("escalate", to="coordinator", task="Two parts"), "Two"],
        coordinator=["Started a worker"])
    with _worker():
        who = listening("s")
        assert _named(say("how is it?", coordinator=["The first is testing"]))[-1] == f"⏺ {who}" == "⏺ coordinator"


# ---------- any project ----------

def _flow(title=None, node=None):
    """A flow whose step runs a flow of two agents, then a template, whose line nobody sees."""
    agent = Agent("writer", ScriptedLLM("A page"), title=title)  # type: ignore[arg-type]
    inner = Flow(FlowConfig("pages", steps={
        "draft": StepConfig("draft", "writer", next=["edit"]), "edit": StepConfig("edit", "editor", next=["save"]),
        "save": StepConfig("save", type="template", params={"template": "{input}"})}),
        {"writer": agent, "editor": Agent("editor", ScriptedLLM("Better"))}, load_node_types(Path(".")))  # type: ignore[arg-type]
    params = {} if node is None else {"title": node}
    return Flow(FlowConfig("site", steps={"make": StepConfig("make", flow="pages", type="flow", params=params)}),
                {}, flows={"pages": inner})


def _drawn(flow):
    console = Console(width=100, record=True, file=io.StringIO(), force_terminal=True, color_system=None)
    activity, events = Activity(console), []

    def on_event(event):
        events.append(event)
        activity.on_event(event)
    result = flow.run("go", on_event=on_event)
    return re.sub(r"  \d+(\.\d+)?m?s", "", console.export_text()).rstrip(), events, result


def test_a_project_without_titles_looks_as_it_did():
    text, events, result = _drawn(_flow())
    assert [line.rstrip() for line in text.splitlines()] == [
        "⏺ make  runs flow pages", "  ⏺ writer  as draft", "    ⎿  → editor", "  ⏺ editor  as edit",
        # Only the arrow to a step without a line of its own is gone: it said "→ save"
        "    ⎿  done", "  ⎿  answered", "    Better"]
    assert not any("title" in e for e in [*events, *result.trace, *result.trace[0]["trace"]])


def test_a_title_is_an_extra_field_beside_the_real_names():
    _, plain, before = _drawn(_flow())
    text, events, after = _drawn(_flow(title="author", node="site"))
    assert "⏺ site" in text and "⏺ author" in text and "writer" not in text and "draft" not in text

    def without(rows):
        return [{k: v for k, v in row.items() if k not in ("title", "elapsed", "trace", "turns", "at", "next_shown")} for row in rows]
    assert without(events) == without(plain) and without(after.trace) == without(before.trace)
    inner = after.trace[0]["trace"]
    assert [(e["step"], e["agent"], e.get("title")) for e in inner] == [
        ("draft", "writer", "author"), ("edit", "editor", None), ("save", None, None)]


def test_a_flow_node_with_an_empty_title_shows_only_what_runs_in_it():
    text, _, _ = _drawn(_flow(title="author", node=""))
    assert text.lstrip().startswith("⏺ author") and "make" not in text and "pages" not in text


def test_a_title_cant_change_the_screen():
    config = StepConfig("make", flow="pages", type="flow", params={"title": "[red]a\x1b[2J\r\nb\u202e[/]"})
    assert config.title == "[red]a [2J b [/]"
    text, _, _ = _drawn(_flow(node="[red]a\x1b[2J\r\nb[/]"))
    assert "⏺ [red]a [2J b[/]" in text


@pytest.mark.parametrize("agent, node, wrong", [
    ('"author"', '""', 0), ("3", '"site"', 1), ('""', '"site"', 1), ('"author"', "3", 1)])
def test_verify_checks_titles(tmp_path, agent, node, wrong):
    for folder in ("agents", "flows"):
        (tmp_path / folder).mkdir()
    (tmp_path / "modulus.toml").write_text("")
    (tmp_path / "agents/writer.toml").write_text(
        f'[agent]\nprompt = "Write"\nllm = "m"\ntitle = {agent}\n[provider.p]\ntype = "ollama"\n[llm.m]\nprovider = "p"\nmodel = "x"\n')
    (tmp_path / "flows/pages.toml").write_text('[node.draft]\nagent = "writer"\n')
    (tmp_path / "flows/site.toml").write_text(f'[node.make]\nflow = "pages"\ntitle = {node}\n')
    problems = [p for p in verify_project(load_project(tmp_path)) if "title" in p]
    assert len(problems) == wrong, problems


def test_the_editor_keeps_an_empty_title():
    text = '[node.make]\nflow = "pages"\ntitle = ""\n'
    blocks = read_blocks(text, "flow")
    blocks[0]["values"]["timeout"] = 5
    saved = write_blocks(text, blocks, [], "flow")
    assert 'title = ""' in saved and "timeout = 5" in saved
