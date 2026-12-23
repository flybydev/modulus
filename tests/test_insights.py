# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`modulus insights`: what agents did in past sessions, counted, to find what to tune."""
import json
import time
from pathlib import Path

from typer.testing import CliRunner

from modulus.cli.main import app
from modulus.core.insights import PATTERNS, Report, command_patterns, load_sessions


def _command(command: str, background: bool = False, result: str = "exit code 0", is_error: bool = False) -> dict:
    arguments = {"command": command}
    if background:
        arguments["background"] = True
    return {"name": "run_command", "arguments": arguments, "result": result, "is_error": is_error}


def _write_session(home: Path, name: str, turns: list[list[dict]], at: float | None = None,
                   memory: str = "session") -> Path:
    folder = home / ".modulus" / "memory" / "conversations" / "code" / memory
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / f"{name}-0123456789ab.json"
    stamp = time.time() if at is None else at
    file.write_text(json.dumps({"session_id": name, "turns": [
        {"user": "go", "reply": "done", "tools": tools, "at": stamp} for tools in turns]}))
    return file


def test_each_workaround_is_recognised():
    found = {
        "nohup python train.py > log 2>&1 &": {"nohup", "background with &"},
        "ssh worker1 'cd dev && nohup ./run.sh > out 2>&1 &'": {"ssh", "nohup", "background with &"},
        "sleep 240; tail -5 log": {"sleep", "tail of a file"},
        "pytest -q | tail -20": {"head/tail pipe"},
        "ls | head": {"head/tail pipe"},
        "cut -c1-200 out.txt": {"cut"},
        "make 2>&1 | cut -c1-300": {"cut"},
        "ssh worker1 'ls /data'": {"ssh"},
        "rsync -a src/ worker1:dev/": {"copy to a host"},
        "scp a.txt worker1:": {"copy to a host"},
        "cat > /tmp/e.py <<'E'\nprint(1)\nE\npython3 /tmp/e.py": {"script written by heredoc", "python -c or script"},
        "python3 -c 'print(1)'": {"python -c or script"},
        "git status": set(),
        "git commit -m 'fix && cleanup'": set(),
    }
    for command, names in found.items():
        assert set(command_patterns(command)) == names, command


def test_a_report_counts_tools_patterns_and_errors():
    report = Report()
    report.add_tools([_command("nohup x &"), _command("ls | head"), _command("make", background=True),
                      _command("rm -rf /", result="not run: denied", is_error=True),
                      {"name": "read_file", "arguments": {"path": "a.png"}, "result": "image"},
                      {"name": "delegate", "arguments": {"task": "x"}, "result": "ok"}])
    assert report.tools["run_command"] == 4 and report.tools["read_file"] == 1
    assert report.patterns["nohup"] == 1 and report.patterns["head/tail pipe"] == 1
    assert report.patterns["background=true"] == 1
    assert report.errors == 1 and report.denied == 1
    assert report.images_read == 1
    data = report.to_dict()
    assert data["commands"] == 4 and data["patterns"]["nohup"] == 1
    # Shares, for comparing sessions of different lengths
    assert data["per_100_commands"]["nohup"] == 25.0


def test_nested_helper_calls_are_counted():
    report = Report()
    report.add_tools([{"name": "delegate", "arguments": {}, "result": "ok",
                       "calls": [_command("sleep 30"), _command("nohup y &")]}])
    assert report.tools["run_command"] == 2 and report.patterns["sleep"] == 1


def test_sessions_are_found_and_filtered(tmp_path):
    old = time.time() - 30 * 86400
    _write_session(tmp_path, "aaaa1111", [[_command("nohup x &")]], at=old)
    _write_session(tmp_path, "bbbb2222", [[_command("ls | tail")], [_command("sleep 5")]])
    assert {s.session_id for s in load_sessions(tmp_path)} == {"aaaa1111", "bbbb2222"}
    assert [s.session_id for s in load_sessions(tmp_path, since_days=7)] == ["bbbb2222"]
    assert [s.session_id for s in load_sessions(tmp_path, session="aaaa")] == ["aaaa1111"]
    # A broken file is skipped, not fatal
    (tmp_path / ".modulus/memory/conversations/code/session/broken-x.json").write_text("{")
    assert len(load_sessions(tmp_path)) == 2


def test_the_command_prints_a_summary_and_json(tmp_path, monkeypatch):
    _write_session(tmp_path, "cccc3333", [[_command("nohup x &"), _command("pytest | tail -3")]])
    (tmp_path / "modulus.toml").write_text("[vars]\n")
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["insights", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["sessions"] == 1 and data["patterns"]["nohup"] == 1
    text = CliRunner().invoke(app, ["insights"])
    assert text.exit_code == 0 and "nohup" in text.output and "1 session" in text.output


def test_every_pattern_has_a_hint():
    for name, (_, hint) in PATTERNS.items():
        assert hint, name


def test_commands_helpers_ran_are_saved_with_the_turn_and_counted(tmp_path):
    from modulus.core.insights import Report
    from modulus.core.resources.memory.memory import Turn

    turn = Turn("rename it", "done", tools=[{"name": "delegate", "arguments": {"task": "rename"},
                                              "result": "renamed", "is_error": False}], at=1.0,
                helpers=[{"agent": "code_worker", "tool": "delegate",
                          "calls": [{"name": "run_command", "arguments": {"command": "sleep 30 && ls"},
                                     "result": "exit code 0", "is_error": False}]}])
    saved = turn.to_dict()
    assert saved["helpers"][0]["calls"][0]["arguments"]["command"] == "sleep 30 && ls"
    report = Report()
    report.add_turns([saved])
    assert report.commands == 1 and report.patterns["sleep"] == 1
    # A turn without helpers is saved as before
    assert "helpers" not in Turn("hi", "hello").to_dict()


def test_an_agent_saves_what_its_helpers_did(tmp_path):
    from modulus.core.resources.agent import Agent, AgentTool
    from modulus.core.resources.memory.conversation import LocalConversationMemory
    from modulus.core.resources.tool import Function
    from tests.fakes import ScriptedLLM, tool_call

    def run_command(command: str) -> str:
        return "exit code 0"

    worker = Agent("worker", ScriptedLLM(tool_call("run_command", command="nohup make &"), "built"),
                   tools={"run_command": Function("run_command", run_command)})
    helper = AgentTool("delegate", "worker")
    helper.agent = worker
    memory = LocalConversationMemory("chat")
    lead = Agent("lead", ScriptedLLM(tool_call("delegate", task="build it"), "done"), tools={"delegate": helper},
                 memories=[memory])
    lead.message("build", session_id="s")
    [turn] = memory.turns("s", "lead") if hasattr(memory, "turns") else memory.history("s", "lead")
    assert turn.helpers and turn.helpers[0]["agent"] == "worker"
    assert turn.helpers[0]["calls"][0]["arguments"]["command"] == "nohup make &"
    # The lead's own history holds only its own call
    assert [t["name"] for t in turn.tools] == ["delegate"]
