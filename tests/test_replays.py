# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Offline replay tests driven by scrubbed run records in tests/replays/."""

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from modulus.cli.commands.runs import runs as cli_runs
from modulus.core.parser import TomlParser
from modulus.core.resources.agent import Agent
from modulus.core.resources.agent.subagent import AgentTool
from modulus.core.resources.flow import Flow
from modulus.core.resources.llm import LLMResponse, ToolCall
from modulus.core.resources.tool import Function
from modulus.core.runs import RunRecord, RunStore
from tests.fakes import ScriptedLLM
from tests.faults import assert_returns_within
from tests.replay import load_run_record, scripted_from_run

REPLAYS_DIR = Path(__file__).parent / "replays"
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


@pytest.mark.parametrize("record_path", REPLAY_CASES, ids=lambda p: p.stem)
def test_saved_replay_case(record_path: Path, tmp_path: Path):
    record = load_run_record(record_path)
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

    assertion_mod = _load_assertion_module(record_path.with_suffix(".py"))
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

    flow = Flow(TomlParser().parse_flow_text("sub", '[step.lead]\nagent = "lead"\n'), {"lead": lead_agent})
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
