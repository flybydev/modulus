# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Lifecycle hooks: every event, blocking, the stop cap, timeouts, approval of workspace hooks."""
import json
import threading
import time

import pytest

from modulus.core.hooks import HookSet, HookStopped, parse_hooks
from modulus.core.resources.agent import Agent
from modulus.core.resources.human import asking, unattended
from modulus.core.resources.tool import Function
from tests.fakes import ScriptedLLM, tool_call


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("MODULUS_HOME", str(tmp_path / "home"))
    (tmp_path / "ws").mkdir()
    return tmp_path


def hooks_for(tmp_path, *tables, workspace_toml=None):
    ws = tmp_path / "ws"
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    if tables:
        (proj / "hooks.toml").write_text("".join(tables))
    if workspace_toml is not None:
        (ws / ".modulus").mkdir(exist_ok=True)
        (ws / ".modulus" / "hooks.toml").write_text(workspace_toml)
    return HookSet.for_project(proj, lambda: str(ws))


def table(event, command, match=None, timeout=None):
    out = f'[[hook]]\nevent = "{event}"\ncommand = {json.dumps(command)}\n'
    if match:
        out += f'match = "{match}"\n'
    if timeout:
        out += f"timeout = {timeout}\n"
    return out


def echo_tool():
    return Function("echo", lambda text: f"echoed {text}", "Echo")


def agent_with(hooks, *replies, tools=None):
    llm = ScriptedLLM(*replies)
    return Agent("a", llm, "p", tools=tools or {"echo": echo_tool()}, hooks=hooks), llm


def test_user_prompt_stdout_is_added_to_the_request(home):
    agent, llm = agent_with(hooks_for(home, table("user_prompt", "echo extra-context")), "done")
    agent.message("hi")
    assert "extra-context" in llm.messages[0][-1].content


def test_session_start_runs_once_and_gets_json_on_stdin(home):
    out = home / "seen.json"
    cmd = f"cat >> {out}; echo >> {out}"
    agent, _ = agent_with(hooks_for(home, table("session_start", cmd)), "a", "b")
    agent.message("one")
    agent.message("two")
    lines = out.read_text().strip().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["event"] == "session_start" and data["workspace"] == str(home / "ws")


def test_pre_tool_exit_2_blocks_and_reason_reaches_the_model(home):
    hooks = hooks_for(home, table("pre_tool", "echo nope >&2; exit 2", match="ec.*"))
    agent, llm = agent_with(hooks, tool_call("echo", text="x"), "done")
    agent.message("go")
    text = str(llm.messages[1][-1])
    assert "blocked by a hook" in text and "echoed x" not in text


def test_pre_tool_json_block_uses_the_reason(home):
    cmd = """echo '{"decision":"block","reason":"not today"}'"""
    agent, llm = agent_with(hooks_for(home, table("pre_tool", cmd)), tool_call("echo", text="x"), "done")
    agent.message("go")
    assert "not today" in str(llm.messages[1][-1])


def test_other_nonzero_exit_is_a_warning_not_a_block(home):
    agent, llm = agent_with(hooks_for(home, table("pre_tool", "exit 1")), tool_call("echo", text="x"), "done")
    events = []
    agent.on_event = events.append
    agent.message("go")
    assert "echoed x" in str(llm.messages[1][-1])
    assert any(e.get("event") == "hook" and e.get("warning") for e in events)


def test_match_is_a_regex_on_the_whole_tool_name(home):
    hooks = hooks_for(home, table("pre_tool", "exit 2", match="ech"))
    agent, llm = agent_with(hooks, tool_call("echo", text="x"), "done")
    agent.message("go")
    assert "echoed x" in str(llm.messages[1][-1])


def test_post_tool_stdout_is_appended_to_the_result(home):
    cmd = "python3 -c \"import json,sys; print('lint: ' + json.load(sys.stdin)['result'])\""
    agent, llm = agent_with(hooks_for(home, table("post_tool", cmd)), tool_call("echo", text="x"), "done")
    agent.message("go")
    assert "echoed x" in str(llm.messages[1][-1]) and "lint: echoed x" in str(llm.messages[1][-1])


def test_stop_hook_continues_at_most_three_times(home):
    cmd = """echo '{"decision":"continue","reason":"again"}'"""
    agent, llm = agent_with(hooks_for(home, table("stop", cmd)), "a", "b", "c", "d", "e")
    reply = agent.message("go")
    assert len(llm.messages) == 4 and reply == "d"


def test_timeout_kills_the_hook_and_warns(home):
    hooks = hooks_for(home, table("user_prompt", "sleep 30", timeout=0.3))
    start = time.monotonic()
    run = hooks.run("user_prompt", {})
    assert time.monotonic() - start < 5
    assert run.outcomes[0].timed_out and run.outcomes[0].warning


def test_cancel_stops_a_running_hook(home):
    hooks = hooks_for(home, table("user_prompt", "sleep 30"))
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    with pytest.raises(HookStopped):
        hooks.run("user_prompt", {}, cancel=cancel)


def test_output_is_clipped(home):
    hooks = hooks_for(home, table("user_prompt", "python3 -c \"print('x' * 100000)\""))
    assert len(hooks.run("user_prompt", {}).outcomes[0].stdout) < 20000


def test_hooks_see_no_secret_that_is_not_in_the_environment(home, monkeypatch):
    monkeypatch.delenv("SOME_SECRET_KEY", raising=False)
    hooks = hooks_for(home, table("user_prompt", "echo ${SOME_SECRET_KEY:-unset}"))
    assert hooks.run("user_prompt", {}).outcomes[0].stdout.strip() == "unset"


def test_workspace_hooks_ask_once_per_content_and_again_after_a_change(home):
    toml = table("user_prompt", "echo ws-hook")
    hooks = hooks_for(home, workspace_toml=toml)
    questions = []

    def asker(question, choices=None):
        questions.append(question)
        return "yes"

    with asking(asker):
        assert hooks.run("user_prompt", {}).outcomes[0].stdout.strip() == "ws-hook"
        assert hooks.run("user_prompt", {}).outcomes[0].stdout.strip() == "ws-hook"
        assert len(questions) == 1
        (home / "ws" / ".modulus" / "hooks.toml").write_text(table("user_prompt", "echo changed"))
        assert hooks.run("user_prompt", {}).outcomes[0].stdout.strip() == "changed"
        assert len(questions) == 2
    # The approval is stored on disk, so a fresh process sees it
    assert hooks.listing()[0]["approved"] is True


def test_session_start_runs_once_per_session_across_forks(home):
    from modulus.core.session_bus import with_session_context
    out = home / "starts.txt"
    base, _ = agent_with(hooks_for(home, table("session_start", f"echo s >> {out}")), "a", "b", "c")
    with with_session_context("sess1", 1, str(home)):
        base.fork().message("one")
        base.fork().message("two")
    assert len(out.read_text().splitlines()) == 1
    with with_session_context("sess2", 1, str(home)):
        base.fork().message("three")
    assert len(out.read_text().splitlines()) == 2


def test_hooks_run_in_the_workspace_override_and_read_its_hooks_file(home):
    from modulus.core.resources.agent import WORKSPACE_OVERRIDE
    other = home / "wt"
    (other / ".modulus").mkdir(parents=True)
    (other / ".modulus" / "hooks.toml").write_text(table("user_prompt", "pwd"))
    hooks = HookSet.for_project(home / "proj")
    token = WORKSPACE_OVERRIDE.set(str(other))
    try:
        with asking(lambda q, c=None: "yes"):
            run = hooks.run("user_prompt", {})
    finally:
        WORKSPACE_OVERRIDE.reset(token)
    assert run.outcomes[0].stdout.strip() == str(other.resolve())


def test_approval_is_keyed_by_origin_so_two_worktrees_ask_once(home):
    from modulus.core.resources.agent import ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
    toml = table("user_prompt", "echo ws-hook")
    trees = []
    for name in ("wt1", "wt2"):
        (home / name / ".modulus").mkdir(parents=True)
        (home / name / ".modulus" / "hooks.toml").write_text(toml)
        trees.append(home / name)
    hooks = HookSet.for_project(home / "proj")
    questions = []

    def asker(question, choices=None):
        questions.append(question)
        return "yes"

    with asking(asker):
        for tree in trees:
            t1 = WORKSPACE_OVERRIDE.set(str(tree))
            t2 = ORIGIN_WORKSPACE.set(str(home / "ws"))
            try:
                assert hooks.run("user_prompt", {}).outcomes[0].stdout.strip() == "ws-hook"
            finally:
                ORIGIN_WORKSPACE.reset(t2)
                WORKSPACE_OVERRIDE.reset(t1)
    assert len(questions) == 1


def test_declined_workspace_hooks_do_not_run(home):
    hooks = hooks_for(home, workspace_toml=table("user_prompt", "echo ws-hook"))
    with asking(lambda q, c=None: "no"):
        run = hooks.run("user_prompt", {})
    assert not run.outcomes and any("declined" in n for n in run.notes)
    assert hooks.listing()[0]["approved"] is False


def test_unattended_turns_skip_unapproved_workspace_hooks_and_say_so(home):
    hooks = hooks_for(home, workspace_toml=table("user_prompt", "echo ws-hook"))
    reports = []
    with unattended(reports.append):
        run = hooks.run("user_prompt", {})
    assert not run.outcomes and any("not approved" in n for n in run.notes)


def test_listing_shows_source_and_approval(home):
    hooks = hooks_for(home, table("stop", "true"), workspace_toml=table("stop", "true"))
    rows = hooks.listing()
    assert [(r["source"], r["approved"]) for r in rows] == [("project", True), ("workspace", False)]


def test_bad_hook_tables_are_reported():
    hooks, errors = parse_hooks('[[hook]]\nevent = "nope"\ncommand = "x"\n', "project", "hooks.toml")
    assert not hooks and errors


def test_the_coders_run_command_and_edit_tools_go_through_the_hooks(home):
    pytest.importorskip("modulus")
    ran = []

    def run_command(command: str) -> str:
        ran.append(command)
        return "ran"

    def edit_file(path: str) -> str:
        return "edited"

    tools = {"run_command": Function("run_command", run_command, "run"),
             "edit_file": Function("edit_file", edit_file, "edit")}
    hooks = hooks_for(
        home,
        table("pre_tool", "exit 2", match="run_command"),
        table("post_tool", "echo formatted", match="edit_file|write_file|multi_edit"))
    agent, llm = agent_with(hooks, tool_call("run_command", command="rm -rf x"), tool_call("edit_file", path="a"),
                            "done", tools=tools)
    agent.message("go")
    assert ran == []
    assert "blocked by a hook" in str(llm.messages[1][-1])
    assert "formatted" in str(llm.messages[2][-1])
