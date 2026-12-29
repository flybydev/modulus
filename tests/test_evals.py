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
import time
from pathlib import Path

import pytest

from modulus.core.evals import (
    EvalError,
    compare,
    deployment_runner,
    last_results,
    load_eval,
    run_eval,
    save_results,
)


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
    assert result["summary"] == {"cases": 2, "passed": 2, "seconds": result["summary"]["seconds"], "cost": 0.012,
                                 "commands": 0, "errors": 0, "denied": 0, "images_read": 0, "patterns": {}}
    assert seen[0][0] == "code" and seen[0][2] == str(seen[0][1]) and seen[0][3] == "set" and seen[0][4] == 2.0
    # Put back as it was, and the repository untouched
    assert "EVAL_MARK" not in os.environ and "a + b" in (repo / "calc.py").read_text()
    assert not seen[0][1].exists()


def test_work_the_flow_committed_still_counts_as_the_change(tmp_path):
    # The code flow commits and merges its work, and checks compare against HEAD
    repo = repository(tmp_path)
    spec = load_eval(write(tmp_path / "evals" / "calc.toml", f'''
flow = "code"
workspace = "clone"
repo = "{repo}"

[[case]]
name = "fix_add"
input = "fix add"
setup = [{{ file = "calc.py", old = "a + b", new = "a - b" }}]
check = "git diff --name-only HEAD | grep -qx calc.py"
'''))

    def runner(deployment, text, max_cost):
        folder = Path(os.environ["MODULUS_CWD"])
        (folder / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "fix"], cwd=folder,
                       check=True, capture_output=True)
        return {"response": "Fixed", "error": None, "cost": 0.01, "trace": []}

    (fixed,) = run_eval(spec, runner)["results"]
    assert fixed["passed"], fixed["failed"]
    assert "calc.py" in fixed["diff"]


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
    # Runs are compared only with runs of the same profile
    other = {**run_eval(spec, lambda d, t, m: {"response": "no", "cost": 9.0, "trace": []}), "profile": "local"}
    save_results(other, tmp_path)
    assert last_results("e", tmp_path, profile="local")["summary"]["cost"] == 9.0
    assert last_results("e", tmp_path)["summary"]["cost"] != 9.0
    assert last_results("e", tmp_path, profile="missing") is None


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


THREE = 'flow = "d"\n' + "".join(f'[[case]]\nname = "{n}"\ninput = "{n}"\nexpect_contains = ["yes"]\n' for n in "abc")


def interrupted_at(call: int, answer: str = "yes"):
    """A runner that answers `answer` until its `call`th request, where the person presses Ctrl+C."""
    asked = []

    def runner(_flow, text, _max_cost):
        asked.append(text)
        if len(asked) == call:
            raise KeyboardInterrupt
        return {"response": answer, "error": None, "cost": 0.25, "trace": []}
    return runner


@pytest.mark.parametrize("output_format", ["text", "json"])
@pytest.mark.parametrize("call, finished, left", [(2, ["a"], ["b", "c"]), (1, [], ["a", "b", "c"])])
def test_ctrl_c_saves_the_finished_cases_and_names_the_others(tmp_path, monkeypatch, output_format, call, finished, left):
    from typer.testing import CliRunner

    from modulus.cli.commands import eval as command
    from modulus.cli.main import app

    write(tmp_path / "modulus.toml", "")
    write(tmp_path / "e.toml", THREE)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(command, "deployment_runner", lambda *a, **k: interrupted_at(call))
    done = CliRunner().invoke(app, ["eval", "e.toml", "--output-format", output_format])
    assert done.exit_code == 130, done.output
    files = list((tmp_path / ".modulus" / "evals" / "e").glob("*.json"))
    assert len(files) == bool(finished)
    for file in files:
        saved = json.loads(file.read_text())
        assert saved["interrupted"] is True and saved["not_run"] == left
        assert [r["case"] for r in saved["results"]] == finished and saved["summary"]["cost"] == 0.25
    if output_format == "json":
        out = json.loads(done.stdout)
        assert out["not_run"] == left and bool(out["saved"]) == bool(finished)
    else:
        assert f"Not finished: {', '.join(left)}" in done.output
        assert ("1/1 passed" in done.output) == bool(finished) == ("nothing is saved" not in done.output)


def test_a_comparison_takes_only_the_finished_cases_of_an_interrupted_run(tmp_path):
    from modulus.core.evals import EvalInterrupted

    spec = load_eval(write(tmp_path / "e.toml", THREE))

    def save(ago, runner, runs=1):
        try:
            result = run_eval(spec, runner, runs=runs)
        except EvalInterrupted as e:
            result = e.result
        result["started"] -= ago
        save_results(result, tmp_path)

    def last() -> dict:
        gathered = last_results("e", tmp_path)
        assert gathered is not None
        return gathered

    def passed():
        gathered = last()
        assert "interrupted" not in gathered and "not_run" not in gathered
        return {name: [r["passed"] for r in gathered["results"] if r["case"] == name] for name in "abc"}

    save(90, interrupted_at(0), runs=2)
    # a finished before the Ctrl+C; b and c keep their results from the whole run
    save(60, interrupted_at(2, "no"))
    assert passed() == {"a": [False], "b": [True, True], "c": [True, True]}
    # One run of two isn't a case's result: only a and b had both
    save(30, interrupted_at(6, "no"), runs=2)
    assert passed() == {"a": [False, False], "b": [False, False], "c": [True, True]}
    # Nothing in it counts, so the newest run is still the one before
    before = last()["started"]
    save(0, interrupted_at(2), runs=2)
    assert last()["started"] == before


def test_an_interrupted_baseline_compares_only_the_cases_that_had_all_their_runs(tmp_path, monkeypatch, capsys):
    from modulus.cli.commands import eval as command

    write(tmp_path / "e.toml", THREE)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    # Both runs of a, one of b and c: the Ctrl+C comes in b's second
    monkeypatch.setattr(command, "deployment_runner", lambda *a, **k: interrupted_at(5))
    with pytest.raises(KeyboardInterrupt):
        command.eval_command("e.toml", runs=2, output_format="json")
    # Under a name of its own: a run in the same second would replace the file
    Path(json.loads(capsys.readouterr().out)["saved"]).rename("before.json")

    monkeypatch.setattr(command, "deployment_runner", lambda *a, **k: interrupted_at(0, "no"))
    command.eval_command("e.toml", baseline="before.json", output_format="json")
    before = {row["case"]: row["before"] for row in json.loads(capsys.readouterr().out)["compared"]}
    assert before["a"]["passed"] == 1 and before["b"] is None and before["c"] is None
    command.eval_command("e.toml", baseline="before.json")
    out = capsys.readouterr().out
    assert out.count("not finished then") == 2 and out.count("worse") == 1
    # Totals of only some cases say nothing next to those of all
    assert "How: " in out and "(last run:" not in out


@pytest.mark.parametrize("name", ["café.py", "my notes.md"])
def test_lines_of_a_new_file_count_whatever_its_name(tmp_path, name):
    from modulus.core.evals import _changed_lines

    repo = repository(tmp_path)
    # git's default, whatever the machine's own configuration says
    subprocess.run(["git", "config", "core.quotePath", "true"], cwd=repo, check=True)
    (repo / name).write_text("one\ntwo\nthree\n")
    assert _changed_lines(repo) == 3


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


def test_the_evals_in_this_repository_load():
    evals = Path(__file__).resolve().parents[1] / "evals"
    spec = load_eval(evals / "behaviour.toml")
    assert {c.name for c in spec.cases} >= {"long_command", "long_output", "image_color"}
    assert spec.env["CODE_APPROVALS"] == "allow"
    spec = load_eval(evals / "code.toml")
    assert spec.deployment == "code" and spec.workspace == "clone" and len(spec.cases) == 10
    assert "{python}" not in spec.env["CODE_TEST_COMMAND"]


# --- How a case was done, not only whether it passed ---


def _trace(*calls):
    return [{"steps": [{"tool_calls": list(calls)}]}]


def _run(command, background=False, result="exit code 0", is_error=False):
    arguments = {"command": command, **({"background": True} if background else {})}
    return {"name": "run_command", "arguments": arguments, "result": result, "is_error": is_error}


def test_forbidden_commands_and_tools_fail_a_case(tmp_path):
    from modulus.core.evals import Case, grade

    case = Case("build", "x", forbid_command=["nohup", "sleep", r"\bkill\b"], forbid_tool=["write_file"],
                expect_command=[r"make\b"])
    good = _trace(_run("make -j8", background=True), {"name": "read_process", "arguments": {"id": "p1"}})
    assert grade(case, "ok", None, good) == {"passed": True, "failed": []}
    bad = _trace(_run("nohup make > log 2>&1 &"), _run("sleep 60; tail log"),
                 {"name": "write_file", "arguments": {"path": "a"}})
    failed = grade(case, "ok", None, bad)["failed"]
    assert any("nohup" in f for f in failed) and any("sleep" in f for f in failed)
    assert any("write_file" in f for f in failed)
    assert not any("kill" in f for f in failed)
    missing = grade(Case("c", "x", expect_command=[r"make\b"]), "ok", None, _trace(_run("ls")))["failed"]
    assert len(missing) == 1 and missing[0].startswith("no command matched")


def test_a_forbidden_command_the_tool_refused_did_not_run():
    from modulus.core.evals import Case, grade

    case = Case("c", "x", forbid_command=["nohup"])
    refused = _trace(_run("nohup make &", result="not run: nohup, setsid and a trailing & detach", is_error=True),
                     _run("make", background=True))
    assert grade(case, "ok", None, refused)["passed"]
    failed_after_running = _trace(_run("nohup make &", result="exit code 1", is_error=True))
    assert not grade(case, "ok", None, failed_after_running)["passed"]


def test_forbidden_commands_are_found_in_helpers_too():
    from modulus.core.evals import Case, grade

    nested = [{"steps": [{"tool_calls": [{"name": "delegate", "arguments": {}}],
                          "subagents": [{"tool_calls": [_run("sleep 30")]}]}]}]
    assert not grade(Case("c", "x", forbid_command=["sleep"]), "ok", None, nested)["passed"]


def test_an_unknown_forbidden_pattern_must_be_a_valid_regex(tmp_path):
    with pytest.raises(EvalError, match="forbid_command"):
        load_eval(write(tmp_path / "e.toml", 'flow = "d"\n[[case]]\ninput = "x"\nforbid_command = ["(unclosed"]\n'))
    spec = load_eval(write(tmp_path / "ok.toml", 'flow = "d"\n[[case]]\ninput = "x"\nforbid_command = "nohup"\n'))
    assert spec.cases[0].forbid_command == ["nohup"]


def test_each_result_records_how_the_work_was_done(tmp_path):
    from modulus.core.evals import run_eval

    spec = load_eval(write(tmp_path / "e.toml", 'flow = "d"\n[[case]]\nname = "c"\ninput = "x"\nexpect_regex = "ok"\n'))

    def runner(deployment, text, max_cost):
        trace = _trace(_run("pytest | tail -5"), _run("nohup x &"), _run("rm -rf y", result="not run: no", is_error=True),
                       {"name": "read_file", "arguments": {"path": "plot.png"}})
        return {"response": "ok", "error": None, "cost": 0.5, "trace": trace}

    result = run_eval(spec, runner)
    behaviour = result["results"][0]["behaviour"]
    assert behaviour["commands"] == 3 and behaviour["denied"] == 1 and behaviour["images_read"] == 1
    assert behaviour["patterns"] == {"head/tail pipe": 1, "nohup": 1, "background with &": 1}
    # The summary adds them up, so two runs of an eval can be compared on behaviour too
    assert result["summary"]["patterns"] == {"head/tail pipe": 1, "nohup": 1, "background with &": 1}
    assert result["summary"]["denied"] == 1 and result["summary"]["commands"] == 3


def test_turns_are_counted_in_subflows_and_helpers():
    from modulus.core.evals import _turns

    trace = [{"steps": [{"turns": [1, 2], "trace": [{"steps": [{"turns": [3], "subagents": [{"turns": [4, 5]}]}]}]}]}]
    assert _turns(trace) == 5


def test_a_case_that_takes_too_long_fails(tmp_path):
    from modulus.core.evals import run_eval

    spec = load_eval(write(tmp_path / "e.toml", 'flow = "d"\n[[case]]\nname = "c"\ninput = "x"\nmax_seconds = 0.05\n'))

    def slow(deployment, text, max_cost):
        time.sleep(0.2)
        return {"response": "ok", "error": None, "cost": 0.0, "trace": []}

    result = run_eval(spec, slow)["results"][0]
    assert not result["passed"] and result["failed"][0].startswith("took 0s, limit is 0.05s")
    with pytest.raises(EvalError, match="max_seconds"):
        load_eval(write(tmp_path / "bad.toml", 'flow = "d"\n[[case]]\ninput = "x"\nmax_seconds = -1\n'))


def test_the_scoreboard_compares_the_newest_runs_of_each_profile(tmp_path):
    import json

    from modulus.core.evals import RESULTS_DIR, format_scoreboard, scoreboard

    folder = tmp_path / RESULTS_DIR / "behaviour"
    folder.mkdir(parents=True)

    def save(name, profile, started, rows):
        results = [{"case": c, "passed": ok, "seconds": s, "cost": cost, "behaviour": {"patterns": pat}}
                   for c, ok, s, cost, pat in rows]
        (folder / name).write_text(json.dumps({"eval": "behaviour", "profile": profile, "started": started,
                                               "results": results}))
    save("20261201-100000.json", "local", 1.0, [("a", False, 60, 0.0, {"sleep": 2}), ("b", True, 30, 0.0, {})])
    save("20261202-100000.json", "local", 2.0, [("a", True, 20, 0.0, {})])           # a newer run of one case
    save("20261202-110000.json", "claude", 3.0, [("a", True, 10, 0.5, {}), ("b", True, 12, 0.25, {})])
    rows = scoreboard("behaviour", tmp_path)
    by = {r["profile"]: r for r in rows}
    assert by["local"]["passed"] == 2 and by["local"]["cases"] == 2 and by["local"]["seconds"] == 50
    assert by["claude"]["cost"] == 0.75 and by["local"]["workarounds"] == 0
    table = format_scoreboard(rows)
    assert table.splitlines()[0].startswith("| Profile") and "| local | 2/2 |" in table and "| claude | 2/2 |" in table


@pytest.mark.parametrize("name", ["code.toml", "behaviour.toml"])
def test_the_repositorys_eval_cases_set_up_files_that_exist(name):
    """A case whose setup edits a moved file fails before the agent starts: catch that here instead."""
    import tomllib

    root = Path(__file__).resolve().parent.parent
    data = tomllib.loads((root / "evals" / name).read_text(encoding="utf-8"))
    for case in data.get("case", []):
        for step in case.get("setup", []):
            if not isinstance(step, dict) or "file" not in step or "old" not in step:
                continue
            path = root / step["file"]
            assert path.is_file(), f"{name} case {case['name']}: {step['file']} doesn't exist"
            assert step["old"] in path.read_text(encoding="utf-8"), f"{name} case {case['name']}: text not found"


def test_run_eval_stops_when_max_total_cost_is_reached(tmp_path):
    eval_file = tmp_path / "budget.toml"
    eval_file.write_text(
        'flow = "demo"\nmax_cost = 0.5\nmax_total_cost = 0.85\n\n'
        '[[case]]\nname = "one"\ninput = "first"\nexpect_contains = "ok"\n\n'
        '[[case]]\nname = "two"\ninput = "second"\nexpect_contains = "ok"\n\n'
        '[[case]]\nname = "three"\ninput = "third"\nexpect_contains = "ok"\n',
        encoding="utf-8",
    )
    spec = load_eval(eval_file)
    budgets: list[float | None] = []

    def runner(_dep, _prompt, max_cost):
        budgets.append(max_cost)
        return {"response": "ok", "error": None, "cost": 0.45, "trace": []}

    result = run_eval(spec, runner)
    # After case one spends 0.45, remaining is 0.40 (< max_cost 0.5): stop cleanly instead of starting a doomed case
    assert [r["case"] for r in result["results"]] == ["one"]
    assert budgets == [pytest.approx(0.5)]
    assert result["budget_exhausted"] is True
    assert result["skipped_cases"] == 2
    assert result["max_total_cost"] == pytest.approx(0.85)

    with pytest.raises(EvalError, match="max_total_cost must be a positive number"):
        run_eval(spec, runner, max_total_cost=0.0)

    # A case that breaks off without saying what it cost counts at its budget, so the cap holds for it too
    def breaks(_dep, _prompt, _max_cost):
        raise RuntimeError("model unreachable")

    broken = run_eval(spec, breaks)
    [one] = broken["results"]
    assert broken["budget_exhausted"] is True and broken["skipped_cases"] == 2
    assert one["cost"] == pytest.approx(0.5) and one["cost_basis"] == "assumed"
    assert broken["summary"]["cost"] == broken["summary"]["cost_assumed"] == pytest.approx(0.5)
    # Without a budget of its own, a case may spend all that's left of the cap
    spec.max_cost = None
    assert run_eval(spec, breaks)["summary"]["cost"] == pytest.approx(0.85)


@pytest.mark.parametrize("max_cost, case_line, total, compared, scored", [
    (0.5, "$0.50 assumed", "for $0.95, $0.50 of it assumed (1 case broke off without saying what it cost, so its budget "
                           "counts)", "$0.50 assumed -> $0.50 assumed", "$0.95 (partly assumed)"),
    (0, "unknown", "for at least $0.45 (1 case broke off without saying what it cost)", "unknown -> unknown",
     "at least $0.45"),
])
def test_the_eval_command_says_which_costs_it_doesnt_know(tmp_path, monkeypatch, capsys, max_cost, case_line, total,
                                                          compared, scored):
    from modulus.cli.commands import eval as command

    write(tmp_path / "e.toml", f'flow = "d"\nmax_cost = {max_cost}\n'
                               '[[case]]\nname = "fine"\ninput = "a"\nexpect_contains = "ok"\n'
                               '[[case]]\nname = "broke"\ninput = "b"\nexpect_contains = "ok"\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))

    def runner(_flow, text, _max_cost):
        if text == "b":
            raise RuntimeError("model unreachable")
        return {"response": "ok", "error": None, "cost": 0.45, "trace": []}

    monkeypatch.setattr(command, "deployment_runner", lambda *a, **k: runner)
    assert not command.eval_command("e.toml")
    out = capsys.readouterr().out
    assert case_line in next(line for line in out.splitlines() if "broke" in line) and total in out
    # The next run's comparison and the scoreboard don't make it look exact either
    assert not command.eval_command("e.toml")
    out = capsys.readouterr().out
    assert compared in out and "$0.45 -> $0.45" in out
    assert command.eval_scoreboard("e.toml")
    assert scored in capsys.readouterr().out


def test_a_case_that_breaks_off_counts_what_its_run_had_spent(tmp_path, monkeypatch):
    from modulus.core.live import LiveDeployment
    from modulus.core.runs import RunRecord
    from tests.test_flow import agents
    from tests.test_runs import deployment_with

    team = agents(a=["A"] * 2, b=["B"] * 2, c=["C"] * 2)
    monkeypatch.setattr(type(team["a"]), "_record_call_cost", lambda self, llm, response: self.budget.charge(0.01) or 0.01)
    monkeypatch.setattr(LiveDeployment, "start", lambda self: deployment_with(team, tmp_path))
    monkeypatch.setattr(RunRecord, "finish", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    spec = load_eval(write(tmp_path / "e.toml", 'flow = "d"\n[[case]]\ninput = "go"\nexpect_contains = "C"\n'))
    result = run_eval(spec, deployment_runner(tmp_path))
    [case] = result["results"]
    assert case["cost"] == pytest.approx(0.03) and "cost_basis" not in case
    assert not case["passed"] and case["error"] == "OSError: disk full" and case["run_id"]
    assert "cost_assumed" not in result["summary"]

    # A flow that can't start has spent nothing, for certain
    monkeypatch.setattr(LiveDeployment, "start", lambda self: (_ for _ in ()).throw(ValueError("no such flow")))
    [case] = run_eval(spec, deployment_runner(tmp_path))["results"]
    assert case["error"] == "ValueError: no such flow" and case["cost"] == 0 and "cost_basis" not in case

    # Ctrl+C ends the eval: it's no failed case
    monkeypatch.setattr(LiveDeployment, "start", lambda self: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        run_eval(spec, deployment_runner(tmp_path))


def test_draft_eval_from_failed_runs_and_crashes_is_safe_and_filters_by_flow(tmp_path):
    from modulus.core.crash import record_crash
    from modulus.core.eval_drafts import CrashNote, collect_drafts, write_draft_eval
    from modulus.core.runs import RunStore

    code_store = RunStore(tmp_path, "code")
    failed = code_store.create("run-fail-1", "code", "Fix bug with token sk-ant-secret1234567890abcdef", "sess-1")
    failed.set(status="failed", error="ValueError: bad token sk-ant-secret1234567890abcdef")
    # Interrupted run without an error (e.g. Ctrl+C) must NOT be drafted
    interrupted_ok = code_store.create("run-int-1", "code", "Ctrl+C exit", "sess-1")
    interrupted_ok.set(status="interrupted")
    done = code_store.create("run-done-1", "code", "This one succeeded", "sess-1")
    done.set(status="done", output="ok")

    flow_store = RunStore(tmp_path, "flow")
    other_failed = flow_store.create("run-flow-1", "flow", "Other deployment failure", "sess-2")
    other_failed.set(status="failed", error="RuntimeError: flow error")

    try:
        raise RuntimeError("boom on sk-ant-secret1234567890abcdef")
    except RuntimeError as exc:
        record_crash(type(exc), exc, exc.__traceback__, project_root=tmp_path,
                     command=["modulus", "run", "code", "-p", "repro crash"])
    try:
        raise RuntimeError("interactive crash without prompt")
    except RuntimeError as exc:
        record_crash(type(exc), exc, exc.__traceback__, project_root=tmp_path,
                     command=["modulus", "run", "code"])

    crash_notes: list[CrashNote] = []
    drafts = collect_drafts(tmp_path, source="all", limit=10, deployment="code", flow="code", crash_notes=crash_notes)
    assert len(drafts) == 2
    assert {d.source for d in drafts} == {"run", "crash"}
    assert all(d.flow == "code" for d in drafts)
    assert any(d.input == "repro crash" for d in drafts)
    assert len(crash_notes) == 1

    out_path = tmp_path / "evals" / "drafts.toml"
    write_draft_eval(drafts, out_path, flow="code", max_cost=0.5, max_total_cost=1.5, crash_notes=crash_notes)
    raw = out_path.read_text(encoding="utf-8")
    assert "sk-ant-secret1234567890abcdef" not in raw
    assert "draft = true" in raw
    assert 'workspace = "clone"' in raw
    assert "interactive crash without prompt" in raw

    # Unreviewed draft files must be refused by load_eval
    with pytest.raises(EvalError, match="draft = true"):
        load_eval(out_path)


def test_eval_draft_cli_refuses_auto_and_curated_auto_requires_budget_cap(tmp_path, monkeypatch, capsys):
    from modulus.cli.commands.eval import eval_command, eval_draft_command
    from modulus.core.runs import RunStore

    store = RunStore(tmp_path, "code")
    failed = store.create("run-fail-2", "code", "Explain the crash", "sess-2")
    failed.set(status="failed", error="RuntimeError: failed")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))

    # Default --draft writes the file with draft = true and never runs
    assert eval_draft_command("draft.toml", flow="code") is True
    assert (tmp_path / "draft.toml").is_file()
    assert "draft = true" in (tmp_path / "draft.toml").read_text(encoding="utf-8")

    # --draft + --auto is always refused
    assert eval_draft_command("draft.toml", auto=True, max_total_cost=1.0) is False
    assert "cannot be combined" in capsys.readouterr().out

    # Curated eval with --auto requires a positive --max-total-cost
    curated = tmp_path / "curated.toml"
    curated.write_text('flow = "demo"\n[[case]]\nname = "a"\ninput = "hi"\nexpect_contains = "ok"\n', encoding="utf-8")
    assert eval_command("curated.toml", auto=True) is False
    assert "max-total-cost" in capsys.readouterr().out

    # load_eval error in json mode goes to stderr, not stdout
    assert eval_command("draft.toml", output_format="json") is False
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "draft = true" in captured.err
