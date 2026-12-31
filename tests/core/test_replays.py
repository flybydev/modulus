# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Offline replay tests driven by scrubbed run records in tests/replays/."""

import importlib.util
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from modulus.cli.commands.runs import runs as cli_runs
from modulus.core.parser import TomlParser
from modulus.core.resources.agent import WORKSPACE_OVERRIDE, Agent
from modulus.core.resources.agent.subagent import AgentTool
from modulus.core.resources.flow import Flow
from modulus.core.resources.llm import LLMResponse, ToolCall
from modulus.core.resources.tool import Function
from modulus.core.runs import RunRecord, RunStore
from tests.support.fakes import ScriptedLLM
from tests.support.faults import assert_returns_within
from tests.support.paths import TESTS
from tests.support.replay import hydrate_placeholders, load_run_record, scripted_from_run

REPLAYS_DIR = TESTS / "replays"
REPLAY_CASES = sorted(REPLAYS_DIR.glob("*.json"))


def _workspace_tools(workspace: Path) -> dict[str, Any]:
    def write_note(filename: str, content: str) -> str:
        """Write a file in the temporary workspace."""
        (workspace / filename).write_text(content, encoding="utf-8")
        return f"wrote {filename}"

    def read_note(filename: str) -> str:
        """Read a file from the temporary workspace."""
        return (workspace / filename).read_text(encoding="utf-8")

    return {
        "write_note": Function("write_note", write_note),
        "read_note": Function("read_note", read_note),
    }


def _load_assertion_module(py_path: Path):
    spec = importlib.util.spec_from_file_location(py_path.stem, py_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
    (repo / "README.md").write_text("# repo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


def _run_code_worktree_replay(record_path: Path, record: dict[str, Any], tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    llms = scripted_from_run(record_path, workspace=repo, repo=repo, home=tmp_path)
    assert "code" in llms

    def write_file(path: str, content: str) -> str:
        """Write a file in the active worktree."""
        base = WORKSPACE_OVERRIDE.get() or os.environ.get("MODULUS_CWD", ".")
        target = Path(base) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"wrote {path}"

    flow_toml = """
[flow]
isolation = "worktree"
start = "lead"
max_rounds = 3
on_max_rounds = "give_up"

[node.lead]
agent = "code"
next = ["check"]

[node.check]
agent = "check"
routes = [
  { label = "fail", to = "lead", else = true },
]

[node.give_up]
agent = "give_up"
"""
    steps_data = record["trace"][0]["steps"]
    check_outputs = [s.get("output") or "FAIL" for s in steps_data if s.get("step") == "check"]
    give_up_output = next((s.get("output") or "" for s in steps_data if s.get("step") == "give_up"), "")
    agents = {
        "code": Agent("code", llms["code"], tools={"write_file": Function("write_file", write_file)}),
        "check": Agent("check", ScriptedLLM(*(LLMResponse(text=f"FAIL\n{o}") for o in check_outputs))),
        "give_up": Agent("give_up", ScriptedLLM(LLMResponse(text=give_up_output))),
    }
    flow = Flow(TomlParser().parse_flow_text("code", flow_toml), agents)
    monkeypatch.setenv("MODULUS_CWD", str(repo))
    result = assert_returns_within(lambda: flow.run(record["text"]), 15.0)
    return result, repo


@pytest.mark.parametrize("record_path", REPLAY_CASES, ids=lambda p: p.stem)
def test_saved_replay_case(record_path: Path, tmp_path: Path, monkeypatch):
    record = load_run_record(record_path)
    assertion_mod = _load_assertion_module(record_path.with_suffix(".py"))

    if record.get("kind") == "code_worktree":
        result, workspace = _run_code_worktree_replay(record_path, record, tmp_path, monkeypatch)
        assertion_mod.assert_replay(result, record, workspace)
        return

    llms = scripted_from_run(record_path)
    assert llms, f"No scripted LLMs extracted from {record_path}"

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    base_tools = _workspace_tools(workspace)

    helper_agent = Agent("helper", llms["helper"], tools=dict(base_tools))
    helper_tool = AgentTool("helper", "helper", description="Verify files in workspace.")
    helper_tool.agent = helper_agent
    lead_tools = dict(base_tools)
    lead_tools["helper"] = helper_tool
    agents = {
        "lead": Agent("lead", llms["lead"], tools=lead_tools),
        "verifier": Agent("verifier", llms["verifier"], tools=dict(base_tools)),
    }

    flow = Flow(TomlParser().parse_flow_text("replay", record["flow_toml"]), agents)
    result = assert_returns_within(lambda: flow.run(record["text"]), 5.0)

    assertion_mod.assert_replay(result, record, workspace)


def test_subagent_traces_are_recorded_and_secrets_scrubbed():
    """Sub-agent turns/tool args are recorded on the parent step and scrubbed with scrub_secrets."""
    secret = "sk-ant-api03-SECRETTOKENVALUE1234567890"

    def echo(text: str) -> str:
        """Echo input."""
        return f"echo:{text}"

    echo_tool = Function("echo", echo)
    sub_llm = ScriptedLLM(
        LLMResponse(text="", tool_calls=[ToolCall("s1", "echo", {"text": f"key={secret}"})]),
        LLMResponse(text=f"sub done {secret}"),
    )
    sub_agent = Agent("sub", sub_llm, tools={"echo": echo_tool})

    lead_llm = ScriptedLLM(
        LLMResponse(text="", tool_calls=[ToolCall("l1", "delegate_sub", {"task": f"check {secret}"})]),
        LLMResponse(text="all done"),
    )
    delegate_tool = AgentTool("delegate_sub", "sub", description="Run sub-agent.")
    delegate_tool.agent = sub_agent
    lead_agent = Agent(
        "lead",
        lead_llm,
        tools={"delegate_sub": delegate_tool},
    )

    flow = Flow(TomlParser().parse_flow_text("sub", '[node.lead]\nagent = "lead"\n'), {"lead": lead_agent})
    result = flow.run("go")

    entry = result.trace[0]
    assert len(entry["subagents"]) == 1
    sub_entry = entry["subagents"][0]
    assert sub_entry["agent"] == "sub"
    assert sub_entry["tool"] == "delegate_sub"
    assert len(sub_entry["turns"]) == 2
    assert len(sub_entry["tool_calls"]) == 1
    serialized = json.dumps(entry)
    assert secret not in serialized
    assert "<redacted>" in serialized


def test_cli_runs_export_test_writes_scrubbed_record_and_stub(tmp_path: Path, monkeypatch):
    """`modulus runs <deployment> <id> --export-test <dir>` writes scrubbed JSON + assertion stub."""
    project = tmp_path / "proj"
    (project / "deployments").mkdir(parents=True)
    (project / "modulus.toml").write_text("", encoding="utf-8")
    (project / "deployments" / "demo.toml").write_text("", encoding="utf-8")

    secret = "sk-proj-SUPERSECRETKEY1234567890ABCDEF"
    record_dir = RunStore(project, "demo").folder
    record_dir.mkdir(parents=True, exist_ok=True)
    record = RunRecord(
        record_dir / "run123456789abc.json",
        {
            "id": "run123456789abc",
            "text": f"use {secret}",
            "status": "done",
            "trace": [
                {
                    "node": "main",
                    "steps": [
                        {
                            "step": "lead",
                            "agent": "lead",
                            "turns": [{"turn": 1, "text": "", "calls": []}],
                            "tool_calls": [],
                            "output": f"token was {secret}",
                        }
                    ],
                }
            ],
        },
    )
    record.save()

    out_dir = tmp_path / "exported"
    monkeypatch.chdir(project)
    ok = cli_runs("demo", "run123456789", export_test=out_dir)
    assert ok is True

    json_file = out_dir / "demo_run123456789.json"
    py_file = out_dir / "demo_run123456789.py"
    assert json_file.exists()
    assert py_file.exists()

    raw = json_file.read_text(encoding="utf-8")
    assert secret not in raw
    assert "<redacted>" in raw

    # The exported JSON can be fed straight into scripted_from_run().
    llms = scripted_from_run(json_file)
    assert "lead" in llms
    assert llms["lead"].chat([]).text == "token was <redacted>"


def test_cli_runs_export_test_scrubs_paths_and_hydrates(tmp_path: Path, monkeypatch):
    """`--export-test` replaces home, repo, worktree, and `~/` prefix without touching literal `~`."""
    project = tmp_path / "proj"
    (project / "deployments").mkdir(parents=True)
    (project / "modulus.toml").write_text("", encoding="utf-8")
    (project / "deployments" / "demo.toml").write_text("", encoding="utf-8")

    home = Path.home()
    username = home.name
    worktree_path = "/tmp/modulus-flow-code-deadbeef"
    record_dir = RunStore(project, "demo").folder
    record_dir.mkdir(parents=True, exist_ok=True)
    record = RunRecord(
        record_dir / "pathscrub0001.json",
        {
            "id": "pathscrub0001",
            "text": f"Check {home}/docs, ~/.modulus/config, {project}/app.py, {worktree_path}/x.py, and ~2s",
            "status": "done",
            "flows": {"code": {"worktree_path": worktree_path, "origin_path": str(project)}},
            "trace": [
                {
                    "node": "main",
                    "steps": [
                        {
                            "step": "lead",
                            "agent": "lead",
                            "turns": [{"turn": 1, "text": "", "calls": []}],
                            "tool_calls": [],
                            "output": f"home={home} tilde=~/x repo={project} wt={worktree_path} approx=~2s",
                        }
                    ],
                }
            ],
        },
    )
    record.save()

    out_dir = tmp_path / "exported_paths"
    monkeypatch.chdir(project)
    assert cli_runs("demo", "pathscrub0001", export_test=out_dir) is True

    json_file = out_dir / "demo_pathscrub000.json"
    raw = json_file.read_text(encoding="utf-8")
    assert str(home) not in raw
    assert f"/{username}/" not in raw
    assert str(project) not in raw
    assert worktree_path not in raw
    assert "<home>/docs" in raw
    assert "<home>/.modulus/config" in raw
    assert "<repo>/app.py" in raw
    assert "<worktree>/x.py" in raw
    assert "~2s" in raw

    hydrated = hydrate_placeholders(
        json.loads(raw),
        workspace=tmp_path / "ws",
        repo=tmp_path / "rp",
        home=tmp_path / "hm",
    )
    out_text = hydrated["trace"][0]["steps"][0]["output"]
    assert f"home={tmp_path / 'hm'}" in out_text
    assert f"repo={tmp_path / 'rp'}" in out_text
    assert f"wt={tmp_path / 'ws'}" in out_text
    assert "approx=~2s" in out_text
