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
import threading
import time
from pathlib import Path

import pytest

from modulus.core.project import load_project
from modulus.core.resources.agent import Budget
from modulus.core.runs import RunStore
from modulus.core.verify import verify_project
from tests.support.channel import CHANNEL, outbox
from tests.support.deployments import deployment_of
from tests.support.fakes import PricedLLM
from tests.support.projects import write_files
from tests.support.waiting import wait_until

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


def _project(root: Path, budget: str) -> Path:
    write_files(root, {
        "modulus.toml": "[vars]\n" + budget,
        **CHANNEL,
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

    from modulus.core.serving.fastapi_runtime import build_app

    llm = PricedLLM(*[f"answer {i}" for i in range(replies)])
    deployment = deployment_of(root, helper=llm)
    return deployment, llm, TestClient(build_app(deployment))


def _run(client, root, text) -> str:
    run_id = client.post("/hooks/inbox/messages", json={"text": text}).json()["accepted"]
    wait_until(lambda: RunStore(root, "main").get(run_id).status in ("done", "waiting", "failed"))
    return run_id


def test_a_run_over_the_months_budget_waits_until_the_cap_is_raised(project):
    deployment, llm, client = _serve(project)
    first = _run(client, project, "one")      # $0 spent before it: runs, $1.55 after
    second = _run(client, project, "two")     # $1.55 < $2.00 before it: runs, $3.10 after
    # The first crossed warn_at, 0.5 * $2.00: said once
    warnings = [e for e in outbox(project, "notify") if "budget" in e["text"].lower()]
    assert len(warnings) == 1 and warnings[0]["reply_to"] == {"chat": "one"}
    third = _run(client, project, "three")    # $3.10 >= $2.00 before it: waits
    store = RunStore(project, "main")
    assert [store.get(r).status for r in (first, second, third)] == ["done", "done", "waiting"]
    assert len(llm.messages) == 2
    # The notice is written just after the run is saved as waiting
    told = wait_until(lambda: [e for e in outbox(project, "notify") if e["reply_to"] == {"chat": "three"}])
    assert len(told) == 1 and "budget" in told[0]["text"].lower()

    # It carries on at the next sweep once there's room again
    (project / "modulus.toml").write_text("[vars]\n\n[budget]\nmonthly = 10.0\nwarn_at = 0.5\n")
    deployment.sweeper.sweep()
    wait_until(lambda: store.get(third).status == "done")
    assert any(e["reply_to"] == {"chat": "three"} for e in outbox(project, "send"))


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


def test_runtime_warns_once_for_an_unpriced_model_and_only_with_a_budget(capsys):
    from modulus.core.resources.agent import Agent
    from modulus.core.resources.llm import prices
    from tests.support.fakes import ScriptedLLM

    prices._warned_unpriced.discard("scripted")
    Agent("a", ScriptedLLM(["ok"])).message("hi")
    assert "has no price" not in capsys.readouterr().out
    llm = ScriptedLLM(["ok", "ok"])
    agent = Agent("a", llm, max_cost=1.0)
    agent.message("first")
    agent.message("second")
    out = capsys.readouterr().out
    expected = "[modulus] warning: scripted has no price, so budgets count its calls as free: add it to [prices]"
    assert out.count(expected) == 1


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


def test_an_unpriced_model_warns_but_does_not_stop_a_flow(tmp_path, capsys):
    from modulus.cli.serve import verify_problems
    from modulus.core.project import load_project

    (tmp_path / "modulus.toml").write_text("[vars]\n\n[budget]\nmonthly = 50\n")
    (tmp_path / "agents").mkdir()
    (tmp_path / "flows").mkdir()
    (tmp_path / "agents" / "a.toml").write_text(
        '[agent]\nllm = "main"\n[provider.p]\ntype = "anthropic"\napi_key = "test-key"\n[llm.main]\nprovider = "p"\nmodel = "claude-imaginary-9"\n')
    (tmp_path / "flows" / "f.toml").write_text(
        '[node.chat]\ntype = "terminal.chat"\nnext = ["a"]\n\n[node.a]\nagent = "a"\nnext = ["answer"]\n\n'
        '[node.answer]\ntype = "terminal.reply"\n')
    project = load_project(tmp_path)
    assert verify_problems(project, project.flow_service("f")) == []
    assert "has no price" in capsys.readouterr().out


def test_budget_charge_is_thread_safe():
    class Slow(float):
        """Takes a moment to add to what was spent, so without a lock another thread's charge comes in between."""
        def __radd__(self, spent):
            time.sleep(0.001)
            return spent + float(self)

    parent = Budget(limit=100.0)
    child = Budget(limit=100.0, parent=parent)

    def worker():
        for _ in range(5):
            child.charge(Slow(1.0))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert round(child.spent, 4) == 40.0
    assert round(parent.spent, 4) == 40.0
    assert child.exceeded() is None


# A budget can only count what it has prices for: with a [budget], or a flow with max_cost, every model the project's agents
# use needs a price (built in, in [prices], or on the llm block), and verify says which ones don't have one.

HOSTED_AGENT = """
[agent]
llm = "m"

[provider.hosted]
type = "openai"
api_key = "test-key"

[llm.m]
provider = "hosted"
model = "{model}"
"""


MONTHLY = "[budget]\nmonthly = 20.0\n"
# what it is -> (modulus.toml, the flow's settings, the provider's type, the model, whether verify asks for a price)
PRICES_NEEDED = {
    "a budget and an unpriced model": (MONTHLY, "", "openai", "mystery-model", True),
    "a flow's max_cost and an unpriced model": ("", "max_cost = 5.0", "openai", "mystery-model", True),
    "a price in modulus.toml": (MONTHLY + '[prices]\n"mystery-model" = { input = 1.0, output = 2.0 }\n', "", "openai",
                                "mystery-model", False),
    "a built-in price": (MONTHLY, "", "openai", "claude-sonnet-5-5", False),
    "nothing to count for": ("", "", "openai", "mystery-model", False),
    "a local model": (MONTHLY, "", "ollama", "qwen3:14b", False),
}


def test_verify_asks_for_a_price_only_where_costs_are_counted_and_unknown(tmp_path):
    wrong = {}
    for number, (what, (settings, flow, provider, model, asked)) in enumerate(PRICES_NEEDED.items()):
        root = tmp_path / str(number)
        write_files(root, {
            "modulus.toml": settings,
            "agents/a.toml": HOSTED_AGENT.replace("{model}", model).replace('"openai"', f'"{provider}"'),
            "flows/f.toml": f'[flow]\nstart = "s"\n{flow}\n[node.s]\nagent = "a"\n',
        })
        problems = verify_project(load_project(root))
        if asked != any(model in p and "[prices]" in p for p in problems) or (problems and not asked):
            wrong[what] = problems
    assert not wrong
