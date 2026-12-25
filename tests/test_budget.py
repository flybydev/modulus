# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A monthly budget for a project: `[budget] monthly` (dollars) and `warn_at` (a fraction) in
modulus.toml. What runs spend goes into a ledger in the state store, by month. Before each flow step
the deployment checks the month's spend; over the cap, the run waits (status "waiting", kind "budget")
instead of spending more, and its sink is told once. A sweep resumes those runs when the cap allows
(a raised cap, or a new month). Acceptance tests with a priced scripted model ($1.55 a call).
"""
import json
import time
from pathlib import Path

import pytest

from modulus.core.build import build_flows
from modulus.core.project import load_project
from modulus.core.resources.deployment import Deployment
from modulus.core.runs import RunStore
from tests.test_cost import PricedLLM

SOURCE_TOML = """
[node]
name = "inbox"
kind = "trigger"
version = "0.1.0"
description = "Starts runs over HTTP"
"""

SOURCE_PY = """
def routes(config, ctx):
    def post(request):
        body = request.json()
        return {"accepted": ctx.start_run(body["text"], reply_to={"chat": body["text"]})}

    return [("POST", "/messages", post)]


import json
def _write(ctx, entry):
    with open(ctx.path("outbox.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\\n")

def notify(reply_to, text, config, ctx):
    _write(ctx, {"kind": "notify", "reply_to": reply_to, "text": text})
"""

SINK_TOML = """
[node]
name = "outbox"
kind = "reply"
version = "0.1.0"
description = "Writes what it gets to outbox.jsonl"
"""

SINK_PY = """
import json


def _write(ctx, entry):
    with open(ctx.path("outbox.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\\n")


def send(reply_to, message, config, ctx):
    _write(ctx, {"kind": "send", "reply_to": reply_to, "message": message})

"""

AGENT_TOML = """
[agent]
llm = "m"

[provider.local]
type = "ollama"

[llm.m]
provider = "local"
model = "scripted"
"""

FLOW_TOML = """
[flow]
start = "helper"

[node.helper]
agent = "helper"
"""

MAIN_FLOW_TOML = """
[node.inbox]
type = "inbox"
port = 8768
next = ["work"]

[node.work]
flow = "work"
next = ["outbox"]

[node.outbox]
type = "outbox"
"""


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.lstrip("\n"))


def _project(root: Path, budget: str) -> Path:
    _write(root, {
        "modulus.toml": "[vars]\n" + budget,
        "nodes/inbox/node.toml": SOURCE_TOML, "nodes/inbox/node.py": SOURCE_PY,
        "nodes/outbox/node.toml": SINK_TOML, "nodes/outbox/node.py": SINK_PY,
        "agents/helper.toml": AGENT_TOML,
        "flows/work.toml": FLOW_TOML,
        "flows/main.toml": MAIN_FLOW_TOML,
    })
    return root


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return _project(tmp_path, "\n[budget]\nmonthly = 2.0\nwarn_at = 0.5\n")


def _serve(root: Path, replies: int = 10):
    from fastapi.testclient import TestClient

    from modulus.core.resources.runtime import build_app
    project = load_project(root)
    config = project.flow_service("main")
    flows, agents, memories = build_flows(project, project.deployment_flows(config))
    agents["helper"].llm = PricedLLM(*[f"answer {i}" for i in range(replies)])
    deployment = Deployment(config, flows, memories, root=root, vars=project.vars.values)
    return deployment, agents["helper"].llm, TestClient(build_app(deployment))


def _outbox(root: Path) -> list[dict]:
    path = root / "outbox.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _wait_for(check, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out waiting")


def _run(client, root, text) -> str:
    run_id = client.post("/hooks/inbox/messages", json={"text": text}).json()["accepted"]
    _wait_for(lambda: RunStore(root, "main").get(run_id).status in ("done", "waiting", "failed"))
    return run_id


def test_runs_stop_starting_steps_once_the_month_is_over_budget(project):
    deployment, llm, client = _serve(project)
    first = _run(client, project, "one")      # $0 spent before it: runs, $1.55 after
    second = _run(client, project, "two")     # $1.55 < $2.00 before it: runs, $3.10 after
    third = _run(client, project, "three")    # $3.10 >= $2.00 before it: waits
    store = RunStore(project, "main")
    assert [store.get(r).status for r in (first, second, third)] == ["done", "done", "waiting"]
    assert len(llm.messages) == 2
    # The notice is written just after the run is saved as waiting
    told = _wait_for(lambda: [e for e in _outbox(project)
                              if e["kind"] == "notify" and e["reply_to"] == {"chat": "three"}])
    assert len(told) == 1 and "budget" in told[0]["text"].lower()


def test_crossing_warn_at_warns_once(project):
    deployment, llm, client = _serve(project)
    _run(client, project, "one")   # $1.55 crosses 0.5 * $2.00
    _run(client, project, "two")
    warnings = [e for e in _outbox(project) if e["kind"] == "notify" and "budget" in e["text"].lower()]
    assert len(warnings) == 1 and warnings[0]["reply_to"] == {"chat": "one"}


def test_a_raised_cap_lets_waiting_runs_carry_on_at_the_next_sweep(project):
    deployment, llm, client = _serve(project)
    _run(client, project, "one")
    _run(client, project, "two")
    third = _run(client, project, "three")
    assert RunStore(project, "main").get(third).status == "waiting"
    (project / "modulus.toml").write_text("[vars]\n\n[budget]\nmonthly = 10.0\nwarn_at = 0.5\n")
    deployment.sweep()
    _wait_for(lambda: RunStore(project, "main").get(third).status == "done")
    assert any(e["kind"] == "send" and e["reply_to"] == {"chat": "three"} for e in _outbox(project))


def test_the_ledger_is_shared_by_deployments_of_the_project(project):
    first, _, first_client = _serve(project)
    _run(first_client, project, "one")
    _run(first_client, project, "two")
    # Another process serving the same project sees what the first one spent
    second, second_llm, second_client = _serve(project)
    third = _run(second_client, project, "three")
    assert RunStore(project, "main").get(third).status == "waiting"
    assert second_llm.messages == []


def test_modulus_budget_shows_the_months_spend_and_cap(project):
    from typer.testing import CliRunner

    from modulus.cli.main import app
    deployment, llm, client = _serve(project)
    _run(client, project, "one")
    result = CliRunner().invoke(app, ["budget"])
    assert result.exit_code == 0, result.output
    assert "$1.55" in result.output and "$2.00" in result.output


def test_without_a_budget_nothing_waits(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = _project(tmp_path, "")
    deployment, llm, client = _serve(root)
    runs = [_run(client, root, f"r{i}") for i in range(3)]
    assert [RunStore(root, "main").get(r).status for r in runs] == ["done"] * 3


def test_a_bad_budget_is_reported_by_verify(tmp_path, monkeypatch):
    from modulus.core.verify import verify_project
    monkeypatch.chdir(tmp_path)
    root = _project(tmp_path, '\n[budget]\nmonthly = "lots"\n')
    problems = verify_project(load_project(root))
    assert any("[budget]" in p and "monthly" in p for p in problems), problems


def test_runtime_warns_once_for_unpriced_model_with_max_cost(capsys):
    from modulus.core.resources.agent import Agent
    from modulus.core.resources.llm import prices
    from tests.fakes import ScriptedLLM

    prices._warned_unpriced.discard("scripted")
    llm = ScriptedLLM(["ok", "ok"])
    agent = Agent("a", llm, max_cost=1.0)
    agent.message("first")
    agent.message("second")
    out = capsys.readouterr().out
    expected = "[modulus] warning: scripted has no price, so budgets count its calls as free: add it to [prices]"
    assert out.count(expected) == 1


def test_runtime_does_not_warn_without_budget_or_max_cost(capsys):
    from modulus.core.resources.agent import Agent
    from modulus.core.resources.llm import prices
    from tests.fakes import ScriptedLLM

    prices._warned_unpriced.discard("scripted")
    llm = ScriptedLLM(["ok"])
    Agent("a", llm).message("hi")
    assert "has no price" not in capsys.readouterr().out


def test_verify_skips_unresolved_var_and_accepts_llm_prices(tmp_path):
    from modulus.core.verify import verify_project

    (tmp_path / "modulus.toml").write_text("[vars]\n\n[budget]\nmonthly = 10.0\n")
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "a.toml").write_text(
        '[agent]\nllm = "m"\n\n[provider.local]\ntype = "ollama"\n\n'
        '[llm.m]\nprovider = "local"\nmodel = "@var:MISSING_MODEL"\n'
    )
    (tmp_path / "agents" / "b.toml").write_text(
        '[agent]\nllm = "m"\n\n[provider.local]\ntype = "ollama"\n\n'
        '[llm.m]\nprovider = "local"\nmodel = "custom-local"\nprice_input = 0.0\nprice_output = 0.0\n'
    )
    problems = verify_project(load_project(tmp_path))
    assert not any("has no price" in p for p in problems), problems


def test_pack_sections_produce_no_stdout_or_stderr_warning(tmp_path, capsys):
    (tmp_path / "modulus.toml").write_text('[vars]\n\n[packs]\nhelper = "^0.1"\n\n[pack_settings]\nregistry = "/x"\n')
    load_project(tmp_path)
    captured = capsys.readouterr()
    assert "unknown section" not in captured.out
    assert "unknown section" not in captured.err


def test_an_unpriced_model_is_one_warning_and_a_local_one_none(tmp_path):
    from modulus.core.project import load_project
    from modulus.core.verify import verify_project

    (tmp_path / "modulus.toml").write_text("[vars]\n\n[budget]\nmonthly = 50\n")
    (tmp_path / "agents").mkdir()
    for name in ("a", "b", "c", "d"):
        (tmp_path / "agents" / f"{name}.toml").write_text(
            '[agent]\nllm = "main"\nmax_cost = 1\n[provider.p]\ntype = "anthropic"\napi_key = "test-key"\n'
            '[llm.main]\nprovider = "p"\nmodel = "claude-imaginary-9"\n')
    (tmp_path / "agents" / "local.toml").write_text(
        '[agent]\nllm = "main"\nmax_cost = 1\n[provider.p]\ntype = "vllm"\n[llm.main]\nprovider = "p"\nmodel = "qwen4-35b-a3b"\n')
    problems = [p for p in verify_project(load_project(tmp_path)) if "has no price" in p]
    assert len(problems) == 1 and "claude-imaginary-9" in problems[0] and "and 1 more" in problems[0]


def test_an_unpriced_model_warns_but_does_not_stop_a_flow(tmp_path, capsys, monkeypatch):
    from modulus.cli.commands.run import _problems
    from modulus.core.project import load_project

    (tmp_path / "modulus.toml").write_text("[vars]\n\n[budget]\nmonthly = 50\n")
    (tmp_path / "agents").mkdir()
    (tmp_path / "flows").mkdir()
    (tmp_path / "agents" / "a.toml").write_text(
        '[agent]\nllm = "main"\n[provider.p]\ntype = "anthropic"\napi_key = "test-key"\n[llm.main]\nprovider = "p"\nmodel = "claude-imaginary-9"\n')
    (tmp_path / "flows" / "f.toml").write_text('[node.a]\nagent = "a"\n')
    monkeypatch.setattr("modulus.core.live.used_files", lambda project, config: ["agents/a.toml", "flows/f.toml"])
    project = load_project(tmp_path)
    assert _problems(project, None, ["f"]) == []
    assert "has no price" in capsys.readouterr().out
