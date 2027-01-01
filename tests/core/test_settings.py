# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Settings changed for a chat session (/set, /effort, /compact 2m, ...): the store, and the commands."""
import os
from types import SimpleNamespace

import pytest
from code_tools.state import project_var

from modulus.core import settings
from tests.support.tui import _chat


@pytest.mark.parametrize("text, size", [("2000000", 2_000_000), ("2m", 2_000_000), ("200k", 200_000),
                                        ("1.5M", 1_500_000), ("60_000", 60_000), ("60,000", 60_000)])
def test_sizes_are_read_as_people_write_them(text, size):
    assert settings.parse_size(text) == size


@pytest.mark.parametrize("text", ["", "two", "-5", "0", "5x"])
def test_a_size_that_isnt_one_is_refused(text):
    with pytest.raises(ValueError):
        settings.parse_size(text)


def _project():
    def agent(**params):
        return {"agent": SimpleNamespace(params=params)}
    return SimpleNamespace(vars=SimpleNamespace(values={"REVIEW_LINES": "60", "EFFORT_MID": "low"}),
                           agents={"code": agent(compact_at=60_000, max_tool_iterations=80),
                                   "code_triage": agent(max_tool_iterations=1)})


def test_changes_are_laid_over_the_project_for_every_agent_or_one():
    settings.set_var("REVIEW_LINES", "100")
    settings.set_agent_param("compact_at", 2_000_000)
    settings.set_agent_param("max_tool_iterations", 40)
    settings.set_agent_param("compact_at", 90_000, agent="code_triage")
    project = _project()
    settings.apply_to_project(project)
    assert project.vars.values == {"REVIEW_LINES": "100", "EFFORT_MID": "low"}
    code, triage = project.agents["code"]["agent"].params, project.agents["code_triage"]["agent"].params
    assert code == {"compact_at": 2_000_000, "max_tool_iterations": 40}
    assert triage["compact_at"] == 90_000                # its own wins over every agent's
    assert triage["max_tool_iterations"] == 1            # a single-call agent keeps its one call


def test_an_effort_level_sets_its_bundle_and_another_level_replaces_it():
    flows_own = {"low": {"REVIEW_LINES": "200"}, "high": {"REVIEW_LINES": "30", "TEST_SCOPE": "full"}}
    settings.set_effort("high", flows_own)
    assert settings.effort() == "high"
    assert settings.var("EFFORT_STRONG") == "high" and settings.var("TEST_SCOPE") == "full"
    assert settings.all_agent_params()["compact_at"] == 120_000
    settings.set_effort("low", flows_own)
    assert settings.var("EFFORT_STRONG") == "low" and settings.all_agent_params()["compact_at"] == 40_000
    assert settings.var("TEST_SCOPE") is None and settings.var("REVIEW_LINES") == "200"   # high's are gone
    settings.set_effort(None)
    assert settings.effort() == "medium" and not settings.all_vars() and not settings.all_agent_params()
    with pytest.raises(ValueError):
        settings.set_effort("extreme")


def _settings_chat():
    chat, buf = _chat()
    agent = SimpleNamespace(compact_at=60_000, max_iter=80)
    chat.deployment.flows = {"coding": SimpleNamespace(agents={"code": agent})}
    chat.deployment.vars = {"REVIEW_LINES": "60", "TEST_SCOPE": "auto"}
    # The flow's chat node declares its own setting commands, as the code agent's does
    chat.deployment.config.nodes = {chat.node: SimpleNamespace(params={
        "settings": {"review": {"var": "REVIEW_LINES", "number": True, "off": "0", "help": "reviewer threshold"},
                     "tests": {"var": "TEST_SCOPE", "values": ["auto", "related", "full"]},
                     "sandbox": {"var": "SANDBOX", "values": ["on", "off"]}},
        "effort": {"high": {"TEST_SCOPE": "full"}}})}
    rebuilt = []
    chat.source.apply_settings = lambda: rebuilt.append(1) or {"ok": True}
    return chat, buf, rebuilt


@pytest.mark.parametrize("flow", ["code", "modulus"])
def test_settings_the_home_leaves_out_show_the_default_it_names(flow):
    import re
    import tomllib

    from modulus.cli.commands.init import HOME_TEMPLATE
    from modulus.terminal.commands import settings_commands
    chat, _, _ = _settings_chat()
    text = (HOME_TEMPLATE / "modulus.toml").read_text()
    chat.deployment.vars = tomllib.loads(text)["vars"]
    chat.deployment.config.nodes = {chat.node: SimpleNamespace(
        params=tomllib.loads((HOME_TEMPLATE / "flows" / f"{flow}.toml").read_text())["node"]["chat"])}
    defaults = dict(re.findall(r'^# ([A-Z_]+) = "(.*)"$', text, re.MULTILINE))
    commands = settings_commands.flow_commands(chat)
    for command in ("/review", "/tests", "/sandbox", "/web", "/approvals"):
        spec = commands[command]
        assert settings_commands._value(chat, spec) == defaults[spec["var"]], command
    settings.set_var("REVIEW_LINES", "100")
    assert settings_commands._value(chat, commands["/review"]) == "100"


def test_compact_with_a_size_sets_compact_at_and_rebuilds_without_compacting():
    chat, buf, rebuilt = _settings_chat()
    compacted = []
    chat.compact = lambda task=None: compacted.append(task)
    chat.handle("/compact 2m", task=chat.tasks.current)
    assert settings.all_agent_params() == {"compact_at": 2_000_000} and rebuilt == [1] and not compacted
    assert "compact_at = 2M" in buf.getvalue()
    chat.handle("/compact", task=chat.tasks.current)
    assert compacted                                     # alone, it still shortens memory now
    chat.handle("/compact default", task=chat.tasks.current)
    assert settings.all_agent_params() == {}


def test_compact_0_turns_shortening_off_and_turns_0_is_still_refused():
    chat, buf, _ = _settings_chat()
    chat.handle("/compact 0", task=chat.tasks.current)
    assert settings.all_agent_params() == {"compact_at": 0}
    chat.handle("/set code.compact_at 0", task=chat.tasks.current)
    value = settings.all_agent_params()["code.compact_at"]
    assert value == 0 and isinstance(value, int)         # modulus verify takes no 0.0
    chat.handle("/turns 0", task=chat.tasks.current)
    assert "max_tool_iterations" not in settings.all_agent_params() and "must be more than 0" in buf.getvalue()


def test_the_chat_shows_the_limit_claude_code_really_gets(monkeypatch):
    from modulus.core.resources.agent import Agent
    from modulus.core.resources.llm.claude_code_llm import OWN_WINDOW_ENV, ClaudeCodeLLM
    from modulus.core.resources.provider.claude_code_provider import ClaudeCodeProvider

    for name in OWN_WINDOW_ENV:
        monkeypatch.delenv(name, raising=False)
    chat, buf, _ = _settings_chat()
    agents = chat.deployment.flows["coding"].agents
    agents["lead"] = Agent("lead", ClaudeCodeLLM(ClaudeCodeProvider(params={}), "claude-opus-5-6"), compact_at=60_000)
    chat.handle("/settings", task=chat.tasks.current)
    assert "code 60k · lead 200k" in buf.getvalue()
    chat.handle("/compact 120k", task=chat.tasks.current)
    assert "compact_at = 120k (under Claude Code: 200k)" in buf.getvalue()
    chat.handle("/compact 300k", task=chat.tasks.current)
    assert "compact_at = 300k for this chat" in buf.getvalue()


@pytest.mark.parametrize("value, taken", [(0, True), (1000, True), (999, False), (-1, False), (False, False), ("0", False)])
def test_verify_takes_0_for_no_shortening(value, taken):
    from modulus.core.models.agent import AgentConfig
    from modulus.core.verify.agents import verify_agent

    agent = AgentConfig(name="a", llm="m", prompt="hi", params={"compact_at": value})
    problems = [p for p in verify_agent(agent, {"llm": {"m": object()}, "agent": agent}) if "compact_at" in p]
    assert (not problems) == taken


def test_add_dir_adds_a_folder_lists_them_and_refuses_broad_or_missing_ones(tmp_path, monkeypatch):
    import tomllib

    from modulus.cli.commands.init import HOME_TEMPLATE
    from modulus.terminal.commands import settings_commands
    home = tmp_path / "home"
    (home / "My Notes").mkdir(parents=True)
    (home / "b").mkdir()
    (home / "a.txt").write_text("x")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MODULUS_CWD", str(home / "b"))
    chat, buf, _ = _settings_chat()
    node = chat.deployment.config.nodes[chat.node]
    with open(f"{HOME_TEMPLATE}/flows/code.toml", "rb") as f:
        node.params["settings"] = tomllib.load(f)["node"]["chat"]["settings"]
    said = lambda text: (buf.truncate(0), buf.seek(0), chat.handle(text, task=chat.tasks.current), " ".join(buf.getvalue().split()))[-1]  # noqa: E731
    assert "No folders added" in said("/add-dir")
    for given, why in (("~/gone", "does not exist"), ("~", "too broad"), ("/", "too broad"), (str(tmp_path), "too broad"),
                       ("~/a.txt", "not a folder")):
        assert why in said(f"/add-dir {given}") and settings.var("CODE_ADDED_DIRS") is None
    said("/add-dir ~/My Notes")
    said("/add-dir ../b")
    both = [str((home / name).resolve()) for name in ("My Notes", "b")]
    assert settings.var("CODE_ADDED_DIRS") == ":".join(both)
    listed = said("/add-dir").replace(" ", "")
    assert all(folder.replace(" ", "") in listed for folder in both)
    assert "/add-dir" in dict(settings_commands.help_rows(chat))
    monkeypatch.setenv("CODE_ADDED_DIRS", "/from/env")
    assert "/from/env" in said("/add-dir")
    said("/add-dir default")
    assert settings.var("CODE_ADDED_DIRS") is None


def test_setting_commands_change_vars_and_refuse_values_they_dont_take():
    chat, buf, rebuilt = _settings_chat()
    chat.handle("/tests related", task=chat.tasks.current)
    chat.handle("/review off", task=chat.tasks.current)
    chat.handle("/sandbox on", task=chat.tasks.current)
    assert settings.all_vars() == {"TEST_SCOPE": "related", "REVIEW_LINES": "0", "SANDBOX": "on"}
    chat.handle("/tests sometimes", task=chat.tasks.current)
    assert "takes auto, related, full or default" in buf.getvalue()
    assert settings.var("TEST_SCOPE") == "related"
    chat.handle("/tests default", task=chat.tasks.current)
    assert settings.var("TEST_SCOPE") is None
    assert len(rebuilt) == 4


def test_set_changes_any_var_or_agent_setting_and_settings_lists_them():
    chat, buf, _ = _settings_chat()
    chat.handle("/set REVIEW_ROUNDS 2", task=chat.tasks.current)
    chat.handle("/set code.stall_timeout 600", task=chat.tasks.current)
    chat.handle("/effort high", task=chat.tasks.current)
    assert settings.var("REVIEW_ROUNDS") == "2"
    assert settings.agent_params("code")["stall_timeout"] == 600
    buf.truncate(0)
    chat.handle("/settings", task=chat.tasks.current)
    out = buf.getvalue()
    assert "/effort" in out and "high" in out and "REVIEW_ROUNDS=2" in out and "TEST_SCOPE=full" in out
    assert "/tests" in out and "/review" in out and "code.stall_timeout=600" in out
    assert "code 60k" in out      # what's in force until the next request is built


def test_tools_read_a_var_changed_for_the_session():
    from code_tools import state

    settings.set_var("REVIEW_LINES", "123")
    assert state.project_var("REVIEW_LINES") == "123"


def test_a_flow_without_setting_commands_has_only_the_built_in_ones():
    chat, buf, _ = _settings_chat()
    chat.deployment.config.nodes = {}
    chat.handle("/tests related", task=chat.tasks.current)
    assert settings.var("TEST_SCOPE") is None
    chat.handle("/help", task=chat.tasks.current)
    assert "/settings" in buf.getvalue() and "TEST_SCOPE" not in buf.getvalue()


def test_a_changed_setting_counts_at_the_next_lookup_and_a_broken_file_is_told(tmp_path, monkeypatch):
    from tomlkit.exceptions import KeyAlreadyPresent

    from modulus.core import settings

    monkeypatch.chdir(tmp_path)
    file = tmp_path / "modulus.toml"
    file.write_text('[vars]\nMARK = "a"\n[profile.fast]\nMARK = "p"\n')
    os.utime(file, (1, 1))
    try:
        assert project_var("MARK") == "a"
        file.write_text('[vars]\nMARK = "b"\n[profile.fast]\nMARK = "p"\n')
        os.utime(file, (1, 1))        # the same size and time: only its content tells
        assert project_var("MARK") == "b"
        settings.use_profile("fast")
        assert project_var("MARK") == "p"
        settings.set_var("MARK", "s")
        assert project_var("MARK") == "s"
        settings.clear()
        file.write_text('[vars]\nMARK = "b"\nMARK = "c"\n')
        with pytest.raises(KeyAlreadyPresent, match="MARK"):
            project_var("MARK")
        file.write_text('[vars\nMARK = "b"\n')
        assert project_var("MARK") is None
    finally:
        settings.clear()
