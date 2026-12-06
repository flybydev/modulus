# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The coder that `modulus init` installs: its tools (functions/code.py), its routing, and its flow, with
scripted models in place of real ones.
"""
import json
import subprocess
import sys

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE, init_home
from modulus.core.build import build_flows, load_function
from modulus.core.project import load_project
from modulus.core.resources.human import asking

from tests.test_memory import ScriptedLLM, tool_call


def code(name):
    return load_function(f"{HOME_TEMPLATE}/functions/code.{name}")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A git repository with a bug its test catches, as the coder's workspace."""
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "pkg/__init__.py").write_text("")
    (root / "pkg/calc.py").write_text("def add(a, b):\n    return a - b\n")
    (root / "tests/test_calc.py").write_text("from pkg.calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    (root / "pyproject.toml").write_text('[tool.pytest.ini_options]\npythonpath = ["."]\n')
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"]):
        subprocess.run(["git", *args], cwd=root, check=True)
    monkeypatch.setenv("CODER_WORKSPACE", str(root))
    # What the coder remembers for a session (approvals, reads, baselines) starts empty for each test
    for state in ("_approved", "_read", "_baseline", "_results", "_todos", "_edits_allowed"):
        code(state).clear()
    monkeypatch.setenv("CODER_TEST_COMMAND", f"{sys.executable} -m pytest -q -p no:cacheprovider")
    return root


# ----------------------------
# Tools
# ----------------------------

def test_edits_need_a_fresh_read(repo):
    with pytest.raises(ValueError, match="with read_file before changing it"):
        code("edit_file")("pkg/calc.py", "a - b", "a + b")
    assert "return a - b" in code("read_file")("pkg/calc.py")
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a - b  # changed\n")
    with pytest.raises(ValueError, match="changed since you read it"):
        code("edit_file")("pkg/calc.py", "a - b", "a + b")
    code("read_file")("pkg/calc.py")
    result = code("edit_file")("pkg/calc.py", "a - b", "a + b")
    assert result.startswith("Edited pkg/calc.py") and "return a + b" in result


def test_edits_say_what_went_wrong(repo):
    (repo / "pkg/calc.py").write_text("x = 1\nx = 1\ny  = 2\n")
    code("read_file")("pkg/calc.py")
    with pytest.raises(ValueError, match="appears 2 times"):
        code("edit_file")("pkg/calc.py", "x = 1", "x = 3")
    with pytest.raises(ValueError, match="different whitespace"):
        code("edit_file")("pkg/calc.py", " y  = 2 \n", "y = 3")
    assert "Replaced 2 occurrences" in code("edit_file")("pkg/calc.py", "x = 1", "x = 3", replace_all=True)


def test_paths_stay_inside_the_workspace(repo):
    with pytest.raises(ValueError, match="outside the workspace"):
        code("read_file")("../outside.txt")


def test_finding_files_and_text(repo):
    assert code("list_files")("**/*.py").splitlines() == ["pkg/__init__.py", "pkg/calc.py", "tests/test_calc.py"]
    assert code("list_files")("test_*.py") == "tests/test_calc.py"
    assert "pkg/calc.py:1:" in code("search")("def add")


@pytest.mark.parametrize("command, safe", [
    ("git diff --stat", True), ("ls -la | head -3", True), ("python -m pytest -q", True),
    ("PYTHONPATH=. pytest -q", True), ("uv run pytest -q", True), ("git log --oneline -5 && git status", True),
    ("rm -rf pkg", False), ("echo hi > f", False), ("python script.py", False), ("git commit -m x", False),
    ("git push", False), ("find . -delete", False), ("cat $(ls)", False), ("sed -i '' s/a/b/ f", False),
    ("LD_PRELOAD=x ls", False), ("npm install", False), ("npm test", True),
])
def test_which_commands_run_without_asking(command, safe):
    assert code("command_is_safe")(command) is safe


def test_other_commands_ask_and_can_be_allowed_for_the_session(repo):
    asked = []

    def person(question, choices):
        asked.append(question)
        return choices[1]   # "yes, and don't ask again for touch"
    with asking(person):
        assert code("run_command")("touch a.txt").startswith("exit code 0")
        assert code("run_command")("touch b.txt").startswith("exit code 0")
    assert len(asked) == 1 and "$ touch a.txt" in asked[0]
    with pytest.raises(ValueError, match="no one can approve it here"):
        code("run_command")("mkdir new")
    with asking(lambda q, c: "no, use git mv"), pytest.raises(ValueError, match="said: no, use git mv"):
        code("run_command")("mkdir new")


def test_the_check_counts_only_new_failures(repo):
    class Ctx:
        step = "check"
        outputs = {"route": json.dumps({"route": "task"})}
    before = json.loads(code("baseline")("", Ctx()))
    # Nothing is run before the change: the snapshot is enough
    assert before["route"] == "task" and "run after the change" in before["tests_before_the_change"]
    assert json.loads(code("check")("", Ctx())) == {"passed": True, "summary": "no files changed", "changed": [],
                                                    "verdict": "done"}

    # test_add failed before too (found by running the snapshot in a worktree): only test_new is new
    (repo / "tests/test_more.py").write_text("def test_new():\n    assert False\n")
    verdict = json.loads(code("check")("", Ctx()))
    assert verdict["passed"] is False and verdict["new_failures"] == ["tests/test_more.py::test_new"]
    assert not list(repo.parent.glob("modulus-baseline-*"))
    assert "modulus-baseline" not in subprocess.run(["git", "worktree", "list"], cwd=repo, capture_output=True,
                                                    text=True).stdout

    # A change that leaves the old failure as it was passes
    (repo / "tests/test_more.py").write_text("def test_new():\n    assert True\n")
    assert json.loads(code("check")("", Ctx()))["passed"] is True

    (repo / "tests/test_more.py").unlink()
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a + b\n")
    assert json.loads(code("check")("", Ctx()))["passed"] is True


# ----------------------------
# Routing
# ----------------------------

class RouteCtx:
    def __init__(self, rules, triage=None):
        self.outputs = {"rules": rules, **({"triage": triage} if triage is not None else {})}


@pytest.mark.parametrize("message, route", [
    ("@ask where is the parser?", "ask"), ("@quick fix the typo", "quick"), ("@deep redo it", "task"),
    ("fix the bug", "triage"),
])
def test_a_prefix_settles_the_route(message, route):
    assert json.loads(code("route_rules")(message))["route"] == route


@pytest.mark.parametrize("triage, route", [
    ('{"route": "quick", "confidence": 0.9, "reason": "typo"}', "quick"),
    ('```json\n{"route": "ask", "confidence": 0.8}\n```', "ask"),
    ('{"route": "quick", "confidence": 0.4}', "task"),        # not sure enough
    ('{"route": "fast", "confidence": 0.9}', "task"),         # no such route
    ("I think this is a quick one", "task"),                  # not JSON
    (None, "task"),                                           # the triage agent failed
])
def test_anything_unclear_goes_to_the_lead(triage, route):
    rules = json.dumps({"route": "triage"})
    assert json.loads(code("route")("", RouteCtx(rules, triage)))["route"] == route


# ----------------------------
# The flow
# ----------------------------

@pytest.fixture
def coder(tmp_path, repo, monkeypatch):
    """The home project's code flow, with each agent's model replaced by a script."""
    home = tmp_path / "home"
    init_home(home)
    monkeypatch.chdir(home)
    flows, agents, _ = build_flows(load_project(home), ["code"])

    def script(**replies):
        for name, responses in replies.items():
            agents[name].llm = ScriptedLLM(*responses)
        return flows["code"]
    return script, agents


def test_questions_are_answered_without_the_lead(coder):
    script, agents = coder
    flow = script(coder_triage=['{"route": "ask", "confidence": 0.95, "reason": "question"}'],
                  coder_ask=["It's in pkg/calc.py:1"], coder=["should not run"])
    assert flow.run("where is add?", session_id="s").output == "It's in pkg/calc.py:1"
    assert not agents["coder"].llm.messages


def test_a_quick_change_that_breaks_the_tests_goes_to_the_lead(coder, repo):
    script, agents = coder
    flow = script(
        # A new failing test: a failure that wasn't there before the change
        coder_quick=[tool_call("write_file", path="tests/test_mul.py",
                               content="from pkg.calc import add\n\n\ndef test_mul():\n    assert add(2, 2) == 5\n"),
                     "Changed it"],
        coder=[tool_call("write_file", path="tests/test_mul.py", content="def test_mul():\n    assert 2 + 2 == 4\n"),
               "Fixed the new test in tests/test_mul.py"])
    result = flow.run("@quick make add add", session_id="s")
    assert result.output == "Fixed the new test in tests/test_mul.py"
    handed_over = agents["coder"].llm.messages[0][-1].content
    assert "The quick agent's change" in handed_over and "tests/test_mul.py::test_mul" in handed_over


def test_the_lead_is_sent_back_while_its_change_breaks_tests(coder, repo):
    script, agents = coder
    flow = script(coder=[tool_call("write_file", path="tests/test_x.py", content="def test_x():\n    assert False\n"),
                         "Added a test",
                         tool_call("write_file", path="tests/test_x.py", content="def test_x():\n    assert True\n"),
                         "Fixed the test"])
    assert flow.run("@task add a test", session_id="s").output == "Fixed the test"
    assert "tests/test_x.py::test_x" in agents["coder"].llm.messages[2][-1].content


def test_a_large_change_is_reviewed_and_sent_back_when_the_reviewer_finds_problems(coder, repo, monkeypatch):
    script, agents = coder
    big = "".join(f"def f{n}():\n    return {n}\n\n\n" for n in range(20))
    flow = script(
        coder=[tool_call("write_file", path="pkg/more.py", content=big), "Added pkg/more.py",
               tool_call("read_file", path="pkg/more.py"),
               tool_call("edit_file", path="pkg/more.py", old="return 0\n", new="return 100\n"), "Fixed f0"],
        coder_review=["f0 must return 100, not 0 (pkg/more.py:2)\n\nROUTE: revise",
                      "No problems found\n\nROUTE: approved"])
    assert flow.run("@task add twenty functions", session_id="s").output == "Fixed f0"
    first_review = agents["coder_review"].llm.messages[0][-1].content
    # The reviewer gets the change itself, new file included, not just a command to see it
    assert "git diff" in first_review and "new file: pkg/more.py" in first_review and "def f11():" in first_review
    assert "f0 must return 100" in agents["coder"].llm.messages[2][-1].content


def test_files_that_hold_secrets_need_the_persons_ok(repo):
    (repo / ".env").write_text("TOKEN=abc\n")
    with pytest.raises(ValueError, match="may hold secrets"):
        code("read_file")(".env")
    with pytest.raises(ValueError, match="may hold secrets"):
        code("run_command")("cat .env")
    with asking(lambda q, c: "yes"):
        assert "TOKEN=abc" in code("read_file")(".env")
    asked = []
    with asking(lambda q, c: asked.append(q) or "yes"):
        code("run_command")("rm .env")
    # Both: reading a secret, and a command that isn't safe on its own
    assert len(asked) == 2 and "may hold secrets" in asked[0] and "$ rm .env" in asked[1]


def test_outline_and_search_modes_find_things_without_reading_whole_files(repo):
    (repo / "pkg/shapes.py").write_text("import math\n\n\nclass Circle:\n    def area(self):\n        return 1\n\n\n"
                                        "def helper():\n    pass\n")
    (repo / "web.js").write_text("export function draw(x) {\n}\nconst go = async (y) => y;\nclass View {}\n")
    shapes = code("outline")("pkg/shapes.py")
    assert "4  class Circle:" in shapes and "5      def area(self):" in shapes and "9  def helper():" in shapes
    web = code("outline")("web.js")
    assert "export function draw" in web and "const go" in web and "class View" in web
    assert set(code("search")("def ", output_mode="files").splitlines()) == {"pkg/calc.py", "pkg/shapes.py",
                                                                              "tests/test_calc.py"}
    assert "pkg/shapes.py:2" in code("search")("def ", output_mode="count")


def test_times_read_as_minutes_and_seconds():
    from modulus.core.resources.runtime.terminal import duration
    assert [duration(s) for s in (0, 59, 65, 3725)] == ["0s", "59s", "1m 5s", "1h 2m"]


def test_dont_ask_again_covers_the_subcommand_not_the_whole_program(repo):
    offered = []

    def person(question, choices):
        offered.append(choices[1])
        return choices[1]              # "yes, and don't ask again for ..."
    with asking(person):
        code("run_command")("git config --get user.name || true")
        code("run_command")("git config --get user.email || true")    # same program and subcommand: no question
        code("run_command")("git tag v1")                              # another subcommand: asked again
        code("run_command")("touch a.txt")
        code("run_command")("touch b.txt")                             # a file isn't a subcommand: no question
    assert offered == ["yes, and don't ask again for `git config`", "yes, and don't ask again for `git tag`",
                       "yes, and don't ask again for `touch`"]


def test_stopping_the_request_kills_a_running_command(repo):
    import threading
    import time
    from modulus.core.resources.agent import Agent, Stopped, _running

    agent = Agent("a", None)
    agent.cancel = threading.Event()
    token = _running.set(agent)           # as while one of its tool calls runs
    threading.Timer(0.3, agent.cancel.set).start()
    started = time.monotonic()
    try:
        with asking(lambda q, c: "yes"), pytest.raises(Stopped):
            code("run_command")("sleep 30", timeout=60)
    finally:
        _running.reset(token)
    assert time.monotonic() - started < 3


def test_multi_edit_applies_every_change_or_none(repo):
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a - b\n\n\ndef sub(a, b):\n    return a + b\n")
    code("read_file")("pkg/calc.py")
    with pytest.raises(ValueError, match="edit 2 of 2 didn't apply, so the file wasn't changed"):
        code("multi_edit")("pkg/calc.py", [{"old": "return a - b", "new": "return a + b"}, {"old": "nope", "new": "x"}])
    assert "return a - b" in (repo / "pkg/calc.py").read_text()
    # Each edit applies to the text as the one before left it, so the second needs context to be unique
    assert code("multi_edit")("pkg/calc.py", [{"old": "return a - b", "new": "return a + b"},
                                              {"old": "def sub(a, b):\n    return a + b", "new": "def sub(a, b):\n    return a - b"}]) \
        .startswith("Made 2 edits")
    assert (repo / "pkg/calc.py").read_text() == "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n"


def test_edits_keep_windows_line_endings(repo):
    (repo / "pkg/win.py").write_bytes(b"x = 1\r\ny = 2\r\n")
    code("read_file")("pkg/win.py")
    code("edit_file")("pkg/win.py", "x = 1\ny = 2", "x = 10\ny = 20")
    assert (repo / "pkg/win.py").read_bytes() == b"x = 10\r\ny = 20\r\n"
