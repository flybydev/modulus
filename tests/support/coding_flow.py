# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The home project's coding flow in a temporary repository, with scripted models: what its agents answer,
and what the flow ran and merged."""
import json
import shutil
from pathlib import Path

import pytest

from modulus.cli.commands.init import init_home
from modulus.core.build import build_flows
from modulus.core.project import load_project
from modulus.core.resources.agent import ORIGIN_BRANCH, ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
from tests.support.fakes import ScriptedLLM, tool_call
from tests.support.git_repos import commit_on_origin, git
from tests.support.tool_parts import code, git_and_checks


def merge_worktree(repo, wt):
    tokens = [(ORIGIN_WORKSPACE, ORIGIN_WORKSPACE.set(str(repo))),
              (ORIGIN_BRANCH, ORIGIN_BRANCH.set(git(repo, "branch", "--show-current"))),
              (WORKSPACE_OVERRIDE, WORKSPACE_OVERRIDE.set(str(wt)))]
    try:
        return code("merge_to_origin")()
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


@pytest.fixture(scope="session")
def home_template(tmp_path_factory):
    """Initialize the home project once per session and copy it per test."""
    home = tmp_path_factory.mktemp("coder_home_template") / "home"
    init_home(home)
    return home


@pytest.fixture
def code_flow(tmp_path, repo, monkeypatch, home_template):
    """The home project's code flow, with each agent's model replaced by a script."""
    home = tmp_path / "home"
    shutil.copytree(home_template, home)
    monkeypatch.chdir(home)
    flows, agents, _ = build_flows(load_project(home), ["coding"])

    def script(**replies):
        for name, responses in replies.items():
            agents[name].llm = agents[name].escalate_llm = ScriptedLLM(*responses)
        return flows["coding"]
    return script, agents


APPROVED = '{"verdict": "approved", "problems": [], "checked": "the diff and its tests"}'
BIG = "".join(f"def f{n}():\n    return {n}\n\n\n" for n in range(20))
FAILING_TEST = "def test_broken():\n    assert False\n"
FAILING_ROUNDS = [tool_call("write_file", path="tests/test_x.py", content=FAILING_TEST), "Added a test",
                  "Tried again", "Tried once more"]
# Breaks with LARGE, and imports none of it: only a run of the whole suite finds that
GUARD = ("from pathlib import Path\n\n\ndef test_no_m0():\n"
         "    assert not (Path(__file__).parent.parent / 'pkg' / 'm0.py').exists()\n")
# More than SMALL_CHANGE_LINES lines in more than SMALL_CHANGE_FILES files, each with a test
LARGE = {f"pkg/m{n}.py": BIG for n in range(4)} | {
    f"tests/test_m{n}.py": f"from pkg.m{n} import f1\n\n\ndef test_m{n}():\n    assert f1() == 1\n" for n in range(4)}


def change(script, files, then=None, rounds=None, **replies):
    """The flow for a change that writes `files`, with `then()` run before the lead reports. With `rounds`, the lead gets
    that many instead of the flow's own number: 2 where a test is about the first time the change comes back."""
    def write():
        write_in_worktree(files)
        if then is not None:
            then()
        return "Made the change"
    flow = script(**{"code": [write, "I can't fix that", "I can't fix that", "I can't fix that"],
                     "code_review": [APPROVED, APPROVED], "code_commit": ["Make the change"] * 4, **replies})
    if rounds is not None:
        flow.config.max_rounds = rounds
    return flow


def full_runs(runs) -> list[str]:
    """Where the whole suite ran, in order: "check" or "merge". Runs of some tests name their files."""
    return ["merge" if "merged result" in label else "check" for label, command in runs
            if " tests/" not in command.replace("--ignore=tests/", "")]


def merge_approval(monkeypatch, value):
    real = git_and_checks.project_var
    monkeypatch.setattr(git_and_checks, "project_var", lambda name, **kw: value if name == "MERGE_APPROVAL" else real(name, **kw))


def request_change(flow, store, run_id, text, session="s", **options):
    record = store.create(run_id, "chat", text, session)
    store.carry_worktree(record)
    result = flow.run(text, session_id=session, checkpoint=record.checkpoint("coding"), **options)
    record.finish(result.output, 0.0, [])
    return result


def noted_test_runs(monkeypatch) -> list[tuple[str, str]]:
    """The label and command of each test run from here on, as they're run."""
    runs: list[tuple[str, str]] = []
    real = git_and_checks.run_tests_in
    monkeypatch.setattr(git_and_checks, "run_tests_in", lambda folder, command, label=None, **limit:
                        runs.append((label or "", command)) or real(folder, command, label, **limit))
    return runs


def write_in_worktree(files: dict) -> str:
    """Write files where the agent works (its worktree), as a command it ran would."""
    root = Path(WORKSPACE_OVERRIDE.get() or "")
    for name, content in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(content if isinstance(content, bytes) else content.encode())
    return "Added g and rendered the chart"


@pytest.fixture
def gated(tmp_path, repo, monkeypatch, home_template):
    """The home project's code flow, isolated in a worktree of `repo`, with scripted models."""
    home = tmp_path / "home"
    shutil.copytree(home_template, home)
    monkeypatch.chdir(home)
    # The flow's worktree is made from the folder modulus was started in
    monkeypatch.setenv("MODULUS_CWD", str(repo))
    flows, agents, _ = build_flows(load_project(home), ["coding"])

    def script(**replies):
        for name, responses in replies.items():
            # Its stronger model (escalate_llm) is the same script: a stuck round must not reach a real provider
            agents[name].llm = agents[name].escalate_llm = ScriptedLLM(*responses)
        return flows["coding"]
    return script, agents


@pytest.fixture
def healthy(repo):
    """The sample repository with its failing test fixed, and caches ignored as a project does."""
    commit_on_origin(repo, ".gitignore", "__pycache__/\n", "Ignore caches")
    commit_on_origin(repo, "pkg/calc.py", "def add(a, b):\n    return a + b\n", "Fix add")
    return repo


REVISE = json.dumps({"verdict": "revise", "checked": "the diff",
                     "problems": [{"where": "pkg/more.py:2", "problem": "f0 must return 100", "fix": "return 100"}]})
TEST_OF_MORE = "from pkg.more import f0\n\n\ndef test_f0():\n    assert f0() == {}\n"


def three_rounds(script, last=None):
    """A lead whose tests fail after its first round, and whose second one the review sends back."""
    def write(files, said):
        def step():
            write_in_worktree(files)
            return said
        return step
    fixed = BIG.replace("return 0\n", "return 100\n", 1)
    return script(code=[write({"pkg/more.py": BIG, "tests/test_more.py": TEST_OF_MORE.format(7)}, "Added twenty functions"),
                        write({"tests/test_more.py": TEST_OF_MORE.format(0)}, "Fixed the test"),
                        last or write({"pkg/more.py": fixed, "tests/test_more.py": TEST_OF_MORE.format(100)}, "Fixed f0")],
                  code_review=[REVISE, APPROVED], code_commit=["Add twenty functions"] * 2)


def proof_of(flow, request="@task add modules"):
    """A request's result, and the tests and files its `merge` event has, None for one it doesn't have."""
    events = []
    result = flow.run(request, session_id="s", on_event=events.append)
    [event] = [e for e in events if e["event"] == "merge"]
    return result, event.get("tests"), event.get("files")


# What the `merge` event says of a whole run on `healthy` with LARGE, and of its files
FIVE_PASSED = {"scope": "full", "status": "passed", "passed": 5, "failed": 0, "skipped": 0}
LARGE_FILES = {"count": 8, "paths": sorted(LARGE)}


def the_check_ran_it_all(result) -> None:
    """Fails unless the answer says that the whole suite passed at the check, with nothing left to the merge."""
    checked = result.output.split("Checked: ", 1)[1].splitlines()[0]
    assert "passed" in checked and "left to the merge" not in checked and "wasn't run" not in checked
    assert "hasn't passed" not in result.output


# One file a commit can take, and five it leaves out
RISKY_FILES = {"pkg/more.py": "def g():\n    return 2\n",
               "chart.png": b"\x89PNG\r\n\x1a\n" + bytes(200),
               ".env": "TOKEN=abc\n",
               "big.csv": "x\n" * 600_000,
               "keys.txt": "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n",
               "pkg/__pycache__/more.cpython-312.pyc": b"\x00\x01"}


def facts_in(events):
    """What the one `merge` event says of where the change went."""
    facts = [{k: v for k, v in e.items() if k in ("merged", "commit", "branch", "worktree", "why_not_merged")}
             for e in events if e["event"] == "merge"]
    assert len(facts) == 1, facts
    return facts[0]


# A small change that the sample repository's own test covers
SWAPPED = {"pkg/calc.py": "def add(a, b):\n    return b + a\n"}


def answer_of(result) -> str:
    """The answer of a request that worked in the folder itself, which must say after it which tests ran."""
    answer, _, checked = result.output.partition("\n\nChecked: ")
    assert "pytest" in checked and ("passed" in checked or "failed" in checked), result.output
    return answer
