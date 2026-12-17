# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The first-party code pack (nodes/code): Modulus's coding agent flow, installable into any project and
run as a subflow on a repository the step names (`workspace = ...`), with an approvals setting for
runs nobody watches. The pack is generated from the home template (scripts/sync_code_pack.py), so the
two can't drift. Scripted models; a temporary git repository stands in for the product.
"""
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.cli.main import app
from modulus.core.build import build_flows
from modulus.core.project import load_project
from tests.fakes import ScriptedLLM, tool_call

REPO_ROOT = Path(__file__).resolve().parent.parent
PACK = REPO_ROOT / "nodes" / "code"
# A command that isn't on the code tools' safe list, so it needs approval
MAKE_FILE = f"{sys.executable} -c \"open('made.txt', 'w').write('made')\""


def _git(cwd, *args) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def app_project(tmp_path, monkeypatch, repo):
    """An application project that installs the code pack and builds on `repo` (the product)."""
    root = tmp_path / "app"
    root.mkdir()
    (root / "modulus.toml").write_text(
        f'[vars]\nPRODUCT_DIR = "{repo}"\nCODE_APPROVALS = "allow"\n\n'
        '[prices]\n"gemini-4-hydrogen" = { input = 1.0, output = 2.0 }\n'
        '"gemini-4-carbon" = { input = 2.0, output = 4.0 }\n'
    )
    (root / "flows").mkdir()
    (root / "flows/own.toml").write_text(
        '[flow]\nstart = "build"\n\n[step.build]\nflow = "code.code"\nworkspace = "@var:PRODUCT_DIR"\n')
    monkeypatch.chdir(root)
    monkeypatch.setenv("MODULUS_REGISTRY", str(REPO_ROOT / "nodes"))
    # The product, not the app, is what the code flow works on
    monkeypatch.delenv("CODE_WORKSPACE", raising=False)
    result = CliRunner().invoke(app, ["install", "code"])
    assert result.exit_code == 0, result.output
    return root


def _script(agents, **replies):
    for name, responses in replies.items():
        agents[name].llm = ScriptedLLM(*responses)


def test_the_pack_matches_the_home_templates_code_agent():
    # scripts/sync_code_pack.py writes nodes/code from modulus/templates/home; running it changes nothing
    result = subprocess.run([sys.executable, "scripts/sync_code_pack.py", "--check"], cwd=REPO_ROOT,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    template = Path(HOME_TEMPLATE)
    for name in ("flows/code.toml", "agents/code.toml", "functions/code.py", "prompts/code.prompt"):
        assert (PACK / name).read_text() == (template / name).read_text(), name


def test_an_application_runs_the_code_flow_on_its_product(app_project, repo):
    loaded = load_project(app_project)
    from modulus.core.verify import verify_project
    assert verify_project(loaded) == []
    flows, agents, _ = build_flows(loaded, ["own"])
    _script(agents, **{"code.code": [tool_call("write_file", path="pkg/more.py", content="def g():\n    return 1\n"),
                                     "Added pkg/more.py"]})
    result = flows["own"].run("@task add g")
    assert result.output.startswith("Added pkg/more.py")
    # The change was made in a worktree of the product and merged into the product's branch
    assert _git(repo, "show", "HEAD:pkg/more.py") == "def g():\n    return 1"
    # Nothing was written into the application's own folder
    assert not (app_project / "pkg").exists()


def test_with_approvals_allowed_commands_run_without_anyone_to_ask(app_project, repo):
    flows, agents, _ = build_flows(load_project(app_project), ["own"])
    _script(agents, **{"code.code": [tool_call("run_command", command=MAKE_FILE), "Ran it"]})
    flows["own"].run("@task make a file")
    assert _git(repo, "show", "HEAD:made.txt") == "made"


def test_without_approvals_allowed_an_unknown_command_is_refused_when_no_one_can_answer(app_project, repo):
    (app_project / "modulus.toml").write_text(f'[vars]\nPRODUCT_DIR = "{repo}"\n')
    flows, agents, _ = build_flows(load_project(app_project), ["own"])
    _script(agents, **{"code.code": [tool_call("run_command", command=MAKE_FILE), "Could not run it"]})
    flows["own"].run("@task make a file")
    assert subprocess.run(["git", "show", "HEAD:made.txt"], cwd=repo, capture_output=True).returncode != 0


def test_a_workspace_that_isnt_a_folder_is_reported(app_project):
    (app_project / "modulus.toml").write_text('[vars]\nPRODUCT_DIR = "/nowhere/at/all"\n')
    from modulus.core.verify import verify_project
    problems = verify_project(load_project(app_project))
    assert any("workspace" in p and "/nowhere/at/all" in p for p in problems), problems
