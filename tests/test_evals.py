# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Evals (modulus.core.evals, `modulus eval`): cases run through a flow, in fresh clones when they
change files, checked, saved and compared with the last run.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest

from modulus.core.evals import EvalError, compare, deployment_runner, last_results, load_eval, run_eval, save_results


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def repository(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    write(repo / "calc.py", "def add(a, b):\n    return a + b\n")
    for args in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "start"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    return repo


def test_eval_files_with_problems_are_refused_with_the_fix(tmp_path):
    def problem(text):
        with pytest.raises(EvalError) as e:
            load_eval(write(tmp_path / "e.toml", text))
        return str(e.value)

    assert "name the flow" in problem('[[case]]\ninput = "hi"\nexpect_contains = ["x"]\n')
    assert 'write flow = "d"' in problem('deployment = "d"\n[[case]]\ninput = "hi"\nexpect_contains = ["x"]\n')
    assert "has no cases" in problem('flow = "d"\n')
    assert "checks nothing" in problem('flow = "d"\n[[case]]\ninput = "hi"\n')
    assert "has no input" in problem('flow = "d"\n[[case]]\nexpect_contains = ["x"]\n')
    assert "needs a git repository" in problem('flow = "d"\nworkspace = "clone"\nrepo = "nowhere"\n'
                                               '[[case]]\ninput = "hi"\ncheck = "true"\n')
    assert 'needs workspace = "clone"' in problem('flow = "d"\n[[case]]\ninput = "hi"\ncheck = "true"\n'
                                                  'setup = [{ file = "a", old = "b", new = "c" }]\n')
    assert "repeat" in problem('flow = "d"\n[[case]]\nname = "a"\ninput = "x"\ncheck = "true"\n'
                               '[[case]]\nname = "a"\ninput = "y"\ncheck = "true"\n')


def test_a_case_runs_in_a_fresh_clone_with_its_setup_and_its_check(tmp_path, monkeypatch):
    repo = repository(tmp_path)
    spec = load_eval(write(tmp_path / "evals" / "calc.toml", f'''
flow = "code"
workspace = "clone"
repo = "{repo}"

[env]
EVAL_MARK = "set"

[[case]]
name = "fix_add"
input = "add() subtracts: fix it"
setup = [{{ file = "calc.py", old = "a + b", new = "a - b" }}]
check = "{{python}} -c 'import calc; assert calc.add(2, 3) == 5'"

[[case]]
name = "answer"
input = "what does add do?"
expect_contains = ["adds", ["numbers", "values"]]
'''))
    monkeypatch.delenv("EVAL_MARK", raising=False)
    seen = []

    def runner(deployment, text, max_cost):
        # The agent works on the case's own copy, never the repository itself
        folder = Path(os.environ["MODULUS_CWD"])
        seen.append((deployment, folder, os.environ["MODULUS_CWD"], os.environ["EVAL_MARK"], max_cost))
        assert folder != repo
        if "fix" in text:
            assert "a - b" in (folder / "calc.py").read_text()
            (folder / "calc.py").write_text("def add(a, b):\n    return a + b\n")
            return {"response": "Fixed", "error": None, "cost": 0.01, "trace": [{"steps": [{"turns": [{}, {}]}]}]}
        return {"response": "It adds two numbers.", "error": None, "cost": 0.002, "trace": []}

    result = run_eval(spec, runner)
    fixed, answer = result["results"]
    assert fixed["passed"] and fixed["turns"] == 2 and "calc.py" in fixed["diff"]
    assert answer["passed"] and answer["diff"] == ""
    assert result["summary"] == {"cases": 2, "passed": 2, "seconds": result["summary"]["seconds"], "cost": 0.012}
    assert seen[0][0] == "code" and seen[0][2] == str(seen[0][1]) and seen[0][3] == "set" and seen[0][4] == 2.0
    # Put back as it was, and the repository untouched
    assert "EVAL_MARK" not in os.environ and "a + b" in (repo / "calc.py").read_text()
    assert not seen[0][1].exists()


def test_failed_checks_and_errors_say_what_went_wrong(tmp_path):
    repo = repository(tmp_path)
    spec = load_eval(write(tmp_path / "e.toml", f'''
flow = "d"
workspace = "clone"
repo = "{repo}"

[[case]]
name = "unfixed"
input = "fix it"
setup = [{{ file = "calc.py", old = "a + b", new = "a - b" }}]
check = "{{python}} -c 'import calc; assert calc.add(2, 3) == 5'"

[[case]]
name = "wrong"
input = "say hi"
expect_contains = ["hello"]
expect_regex = "^hi"

[[case]]
name = "broke"
input = "anything"
expect_contains = ["x"]
'''))

    def runner(deployment, text, max_cost):
        if text == "anything":
            raise RuntimeError("model unreachable")
        return {"response": "Hey there", "error": None, "cost": 0.0, "trace": []}

    unfixed, wrong, broke = run_eval(spec, runner)["results"]
    assert not unfixed["passed"] and "check failed" in unfixed["failed"][0]
    assert not wrong["passed"] and wrong["failed"] == ["answer lacks 'hello'", "answer doesn't match '^hi'"]
    assert not broke["passed"] and broke["error"] == "RuntimeError: model unreachable"


def test_results_are_saved_and_compared_with_the_last_run(tmp_path):
    spec = load_eval(write(tmp_path / "e.toml", 'flow = "d"\n[[case]]\nname = "a"\ninput = "x"\n'
                                                'expect_contains = ["yes"]\n'))
    first = run_eval(spec, lambda d, t, m: {"response": "no", "cost": 0.5, "trace": []})
    first["started"] -= 60
    save_results(first, tmp_path)
    second = run_eval(spec, lambda d, t, m: {"response": "yes", "cost": 0.25, "trace": []}, runs=2)
    assert [r["run"] for r in second["results"]] == [1, 2]
    previous = last_results("e", tmp_path)
    assert previous["summary"]["passed"] == 0
    row = compare(second, previous)[0]
    assert row["before"]["passed"] == 0 and row["now"]["passed"] == 1 and row["now"]["cost"] == 0.25
    # A run of one case leaves the other cases' last results as they were
    two = load_eval(write(tmp_path / "e.toml", 'flow = "d"\n[[case]]\nname = "a"\ninput = "x"\n'
                                               'expect_contains = ["yes"]\n[[case]]\nname = "b"\ninput = "y"\n'
                                               'expect_contains = ["yes"]\n'))
    second["started"] -= 30
    save_results(second, tmp_path)
    only_b = run_eval(two, lambda d, t, m: {"response": "yes", "cost": 0.1, "trace": []}, cases=["b"])
    save_results(only_b, tmp_path)
    gathered = last_results("e", tmp_path)
    assert sorted({r["case"] for r in gathered["results"]}) == ["a", "b"]
    assert compare(run_eval(two, lambda d, t, m: {"response": "yes", "cost": 0.1, "trace": []}), gathered)[0]["before"]
    with pytest.raises(EvalError, match="no case named b"):
        run_eval(spec, lambda d, t, m: {}, cases=["b"])


PROJECT = {
    "modulus.toml": "",
    "flows/echo.toml": '[node.say]\ntype = "template"\ntemplate = "You said: {input}"\n',
    "flows/app.toml": '[node.chat]\ntype = "terminal.chat"\nnext = ["f"]\n\n[node.f]\nflow = "echo"\nnext = ["answer"]\n\n'
                      '[node.answer]\ntype = "terminal.reply"\n',
}


def test_cases_run_through_a_real_deployment(tmp_path, monkeypatch):
    for path, text in PROJECT.items():
        write(tmp_path / path, text)
    monkeypatch.chdir(tmp_path)
    spec = load_eval(write(tmp_path / "echo.toml", 'flow = "app"\n[[case]]\nname = "repeat"\n'
                                                   'input = "hello"\nexpect_contains = ["You said: hello"]\n'))
    result = run_eval(spec, deployment_runner(tmp_path))["results"][0]
    assert result["passed"] and result["answer"] == "You said: hello" and result["run_id"]


def test_the_eval_command_prints_json_and_saves_results(tmp_path, monkeypatch, capsys):
    from modulus.cli.commands.eval import eval_command

    for path, text in PROJECT.items():
        write(tmp_path / path, text)
    write(tmp_path / "work" / "echo.toml", 'flow = "app"\n[[case]]\nname = "repeat"\ninput = "hi"\n'
                                           'expect_contains = ["You said: hi"]\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path / "work"))
    assert eval_command("echo.toml", output_format="json")
    out = json.loads(capsys.readouterr().out)
    assert out["summary"]["passed"] == 1 and Path(out["saved"]).is_file() and out["compared"] is None
    assert eval_command("echo.toml", output_format="json")
    assert json.loads(capsys.readouterr().out)["compared"][0]["before"]["passed"] == 1
    assert not eval_command("missing.toml")


def test_max_changed_lines_expect_tool_and_answers(tmp_path):
    from modulus.core.resources.human import ask_user

    repo = repository(tmp_path)
    # Validation
    with pytest.raises(EvalError, match="non-negative integer"):
        load_eval(write(tmp_path / "bad1.toml", f'flow = "d"\nworkspace = "clone"\nrepo = "{repo}"\n'
                                                '[[case]]\ninput = "x"\nmax_changed_lines = -1\n'))
    with pytest.raises(EvalError, match='needs workspace = "clone"'):
        load_eval(write(tmp_path / "bad2.toml", 'flow = "d"\n[[case]]\ninput = "x"\nmax_changed_lines = 2\n'))

    spec = load_eval(write(tmp_path / "e.toml", f'''
flow = "d"
workspace = "clone"
repo = "{repo}"

[[case]]
name = "small_diff"
input = "one line"
max_changed_lines = 2

[[case]]
name = "big_diff"
input = "too many"
max_changed_lines = 2

[[case]]
name = "asks"
input = "ambiguous"
expect_tool = ["ask_user"]
answers = ["option A", "yes"]

[[case]]
name = "did_not_ask"
input = "ambiguous"
expect_tool = "ask_user"
'''))
    heard = []

    def runner(deployment, text, max_cost):
        folder = Path(os.environ["MODULUS_CWD"])
        if text == "one line":
            (folder / "calc.py").write_text("def add(a, b):\n    return a + b + 0\n")
            return {"response": "ok", "error": None, "cost": 0.0, "trace": []}
        if text == "too many":
            (folder / "calc.py").write_text("def add(a, b):\n    x = a\n    y = b\n    return x + y\n")
            return {"response": "ok", "error": None, "cost": 0.0, "trace": []}
        if text == "ambiguous":
            try:
                heard.append(ask_user("Which one?"))
                heard.append(ask_user("Sure?"))
                heard.append(ask_user("Really?"))
                trace = [{"steps": [{"tool_calls": [{"name": "ask_user", "arguments": {}}]}]}]
            except Exception:
                trace = []
            return {"response": "done", "error": None, "cost": 0.0, "trace": trace}
        return {"response": "ok", "error": None, "cost": 0.0, "trace": []}

    small, big, asks, did_not_ask = run_eval(spec, runner)["results"]
    assert small["passed"], small
    assert not big["passed"] and "limit is 2" in big["failed"][0]
    assert asks["passed"], asks
    assert heard == ["option A", "yes", "yes"]
    assert not did_not_ask["passed"] and "tool 'ask_user' was not called" in did_not_ask["failed"][0]

    # Tools invoked inside nested sub-agents (AgentTool) are also found
    from modulus.core.evals import Case, grade
    sub_case = Case("sub", "x", expect_tool=["ask_user"])
    sub_trace = [{"steps": [{"subagents": [{"tool_calls": [{"name": "ask_user"}]}]}]}]
    assert grade(sub_case, "ok", None, sub_trace)["passed"]


def test_the_code_eval_in_this_repository_loads():
    spec = load_eval(Path(__file__).resolve().parents[1] / "evals" / "code.toml")
    assert spec.deployment == "code" and spec.workspace == "clone" and len(spec.cases) == 10
    assert "{python}" not in spec.env["CODE_TEST_COMMAND"]
