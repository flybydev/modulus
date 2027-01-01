# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What the flow does with a checked change: back to the agent, on to the lead, to the reviewer, or done."""
import json
import subprocess

from modulus.core.resources.human import asking
from tests.support.coding_flow import answer_of
from tests.support.fakes import tool_call
from tests.support.tool_parts import git_and_checks


def test_a_quick_change_that_breaks_the_tests_goes_to_the_lead(code_flow, repo):
    script, agents = code_flow
    flow = script(
        # A new failing test: a failure that wasn't there before the change
        code_quick=[tool_call("write_file", path="tests/test_mul.py",
                               content="from pkg.calc import add\n\n\ndef test_mul():\n    assert add(2, 2) == 5\n"),
                     "Changed it"],
        code=[tool_call("write_file", path="tests/test_mul.py", content="def test_mul():\n    assert 2 + 2 == 4\n"),
               "Fixed the new test in tests/test_mul.py"])
    result = flow.run("@quick make add add", session_id="s")
    assert answer_of(result) == "Fixed the new test in tests/test_mul.py"
    handed_over = agents["code"].llm.messages[0][-1].content
    assert "The quick agent's change" in handed_over and "tests/test_mul.py::test_mul" in handed_over


def test_the_lead_is_sent_back_while_its_change_breaks_tests(code_flow, repo):
    script, agents = code_flow
    flow = script(code=[tool_call("write_file", path="tests/test_x.py", content="def test_x():\n    assert False\n"),
                         "Added a test",
                         tool_call("write_file", path="tests/test_x.py", content="def test_x():\n    assert True\n"),
                         "Fixed the test"])
    assert answer_of(flow.run("@task add a test", session_id="s")) == "Fixed the test"
    assert "tests/test_x.py::test_x" in agents["code"].llm.messages[2][-1].content


def test_a_large_change_is_reviewed_and_sent_back_when_the_reviewer_finds_problems(code_flow, repo, monkeypatch):
    script, agents = code_flow
    big = "".join(f"def f{n}():\n    return {n}\n\n\n" for n in range(20))
    flow = script(
        code=[tool_call("write_file", path="pkg/more.py", content=big), "Added pkg/more.py",
               tool_call("read_file", path="pkg/more.py"),
               tool_call("edit_file", path="pkg/more.py", old="return 0\n", new="return 100\n"), "Fixed f0"],
        code_review=['{"verdict": "revise", "problems": [{"where": "pkg/more.py:2", "problem": "f0 must return 100, not 0", "fix": "return 100"}], "checked": "the diff"}',
                      '{"verdict": "approved", "problems": [], "checked": "the diff and its tests"}'])
    assert answer_of(flow.run("@task add twenty functions", session_id="s")) == "Fixed f0"
    first_review = agents["code_review"].llm.messages[0][-1].content
    # The reviewer gets the change itself, new file included, not just a command to see it
    assert "git diff" in first_review and "new file: pkg/more.py" in first_review and "def f11():" in first_review
    assert "f0 must return 100" in agents["code"].llm.messages[2][-1].content
    # Reviewed once per request: after the fix, the tests decide
    assert len(agents["code_review"].llm.messages) == 1


def test_test_files_dont_count_toward_the_review(code_flow, repo):
    script, agents = code_flow
    tests = "".join(f"def test_{n}():\n    assert {n} == {n}\n\n\n" for n in range(30))
    flow = script(code=[tool_call("write_file", path="tests/test_more.py", content=tests), "Added tests"], code_review=[])
    assert answer_of(flow.run("@task add tests", session_id="s")) == "Added tests"
    assert agents["code_review"].llm.messages == []


def test_deleting_an_assert_sends_change_to_review(code_flow, repo):
    script, agents = code_flow
    flow = script(
        code=[
            tool_call("read_file", path="tests/test_calc.py"),
            tool_call("edit_file", path="tests/test_calc.py", old="    assert add(2, 3) == 5\n", new="    pass\n"),
            "Removed assertion",
        ],
        code_review=['{"verdict": "approved", "problems": [], "checked": "the diff and its tests"}'],
    )
    assert answer_of(flow.run("@task fix calc", session_id="s")) == "Removed assertion"
    assert len(agents["code_review"].llm.messages) == 1
    review_prompt = agents["code_review"].llm.messages[0][-1].content
    assert "test_changes" in review_prompt and "tests/test_calc.py:5" in review_prompt


def test_adding_a_skip_marker_sends_change_to_review(code_flow, repo):
    script, agents = code_flow
    flow = script(
        code=[
            tool_call("read_file", path="tests/test_calc.py"),
            tool_call(
                "edit_file",
                path="tests/test_calc.py",
                old="from pkg.calc import add\n\n\ndef test_add():\n",
                new="import pytest\nfrom pkg.calc import add\n\n\n@pytest.mark.skip(reason='later')\ndef test_add():\n",
            ),
            "Skipped test",
        ],
        code_review=['{"verdict": "approved", "problems": [], "checked": "the diff and its tests"}'],
    )
    # Its only test is skipped now, and the answer doesn't call that passed
    output = flow.run("@task fix calc", session_id="s").output
    assert output.startswith("Skipped test\n\nChecked: ") and "1 skipped" in output and "passed" not in output
    assert len(agents["code_review"].llm.messages) == 1
    review_prompt = agents["code_review"].llm.messages[0][-1].content
    assert "test_changes" in review_prompt and "pytest.mark.skip" in review_prompt


def test_renaming_test_file_sends_change_to_review(code_flow, repo):
    (repo / "tests" / "test_extra.py").write_text("def test_extra():\n    assert True\n")
    subprocess.run(["git", "add", "tests/test_extra.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add extra test"], cwd=repo, check=True)
    script, agents = code_flow
    flow = script(
        code=[
            tool_call("run_command", command="git mv tests/test_extra.py tests/helpers_extra.py"),
            "Renamed test file",
        ],
        code_review=['{"verdict": "approved", "problems": [], "checked": "the diff and its tests"}'],
    )
    with asking(lambda q, c: "yes"):
        assert answer_of(flow.run("@task clean up tests", session_id="s")) == "Renamed test file"
    assert len(agents["code_review"].llm.messages) == 1
    review_prompt = agents["code_review"].llm.messages[0][-1].content
    assert "test_changes" in review_prompt and "renamed test file" in review_prompt


def test_shrinking_parametrize_sends_change_to_review(code_flow, repo):
    (repo / "tests" / "test_param.py").write_text(
        "import pytest\n\n\n@pytest.mark.parametrize('x', [1, 2, 3])\ndef test_positive(x):\n    assert x > 0\n"
    )
    subprocess.run(["git", "add", "tests/test_param.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add parametrized test"], cwd=repo, check=True)
    script, agents = code_flow
    flow = script(
        code=[
            tool_call("read_file", path="tests/test_param.py"),
            tool_call("edit_file", path="tests/test_param.py", old="[1, 2, 3]", new="[1]"),
            "Shrunk parametrize",
        ],
        code_review=['{"verdict": "approved", "problems": [], "checked": "the diff and its tests"}'],
    )
    assert answer_of(flow.run("@task adjust param test", session_id="s")) == "Shrunk parametrize"
    assert len(agents["code_review"].llm.messages) == 1
    review_prompt = agents["code_review"].llm.messages[0][-1].content
    assert "test_changes" in review_prompt and "shrunk @pytest.mark.parametrize" in review_prompt


APPROVES = '{"verdict": "approved", "problems": [], "checked": "the diff"}'


def test_a_quick_change_that_fails_goes_back_to_its_agent_once_and_then_to_the_lead(code_flow, repo):
    script, agents = code_flow
    worse = tool_call("edit_file", path="pkg/calc.py", old="return a - b", new="return a * b * 1")
    still = tool_call("edit_file", path="pkg/calc.py", old="return a * b * 1", new="return a / b")
    # Each edit changes the file's size: Python takes a file as unchanged when that and the second it was saved are the same
    right = tool_call("edit_file", path="pkg/calc.py", old="return a / b", new="return (a + b)")
    # Its own slip, put right by itself: the lead's model is never asked
    flow = script(code_quick=[worse, "Fixed", tool_call("edit_file", path="pkg/calc.py", old="return a * b * 1", new="return a + b"),
                              "add adds now"], code=[])
    # The bug the fixture starts with fails already: a second one is what the change broke
    (repo / "tests/test_calc.py").write_text("from pkg.calc import add\n\n\ndef test_add():\n    assert add(2, 3) in (-1, 5)\n")
    result = flow.run("@quick make add add", session_id="s")
    assert [s["step"] for s in result.trace if s["step"] in ("quick", "check_quick", "lead")] == ["quick", "check_quick"] * 2
    assert answer_of(result) == "add adds now"
    told = agents["code_quick"].llm.messages[2][-1].content
    assert "This is your change" in told and "test_calc.py::test_add" in told
    # A second failure is the lead's, with what's wrong
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a - b  # once more\n")
    flow = script(code_quick=[tool_call("read_file", path="pkg/calc.py"), worse, "Fixed", still, "Now it is"], code=[right, "Fixed add"])
    assert answer_of(flow.run("@quick make add add", session_id="t")) == "Fixed add"
    assert "Take over" in agents["code"].llm.messages[0][-1].content


def test_a_quick_change_gets_back_what_an_earlier_check_hid_but_not_the_same_twice(repo):
    from types import SimpleNamespace

    step = SimpleNamespace(step="check_quick")

    def verdicts(*failures):
        git_and_checks.baselines[git_and_checks.workspace()] = {}
        backs = [json.dumps({"verdict": "fix", "note": "Take over", "new_failures": f}) for f in failures]
        return [json.loads(git_and_checks._back_to_quick(back, step))["verdict"] for back in backs]
    assert verdicts(["lint: unused"], ["test_header"], ["test_more"]) == ["again", "again", "fix"]
    assert verdicts(["test_header"], ["test_header", "test_more"]) == ["again", "fix"]


def test_a_quick_change_that_passes_but_changes_tests_is_reviewed_and_not_done_again(code_flow, repo):
    script, agents = code_flow
    weaker = tool_call("edit_file", path="tests/test_calc.py", old="    assert add(2, 3) == 5\n", new="    pass\n")
    flow = script(code_quick=[weaker, "Removed assertion", "The request asks for it"], code=[], code_review=[APPROVES])
    assert answer_of(flow.run("@quick take the assertion out", session_id="s")) == "The request asks for it"
    asked = agents["code_quick"].llm.messages[2][-1].content
    assert "weakened tests" in asked and "tests/test_calc.py:5" in asked
    seen = agents["code_review"].llm.messages[0][-1].content
    assert "removed assertion" in seen and "-    assert add(2, 3) == 5" in seen and "The request asks for it" in seen


def test_a_large_quick_change_is_reviewed_like_a_large_one_of_the_leads(code_flow, repo):
    script, agents = code_flow
    body = "".join(f"def f{n}():\n    return {n}\n\n\n" for n in range(40))
    flow = script(code_quick=[tool_call("write_file", path="pkg/many.py", content=body), "Added them", "Added them"], code=[], code_review=[APPROVES])
    assert answer_of(flow.run("@quick add f0 to f39", session_id="s")) == "Added them"
    assert len(agents["code_review"].llm.messages) == 1


def test_a_quick_change_without_a_test_goes_back_for_one_and_one_in_many_files_is_reviewed(code_flow, repo):
    script, agents = code_flow
    body = "def g(a):\n    if a:\n        return 1\n    return 2\n\n"
    adds = [tool_call("write_file", path=f"pkg/part{n}.py", content=body) for n in range(4)]
    test = tool_call("write_file", path="tests/test_parts.py", content="from pkg.part0 import g\n\n\ndef test_g():\n    assert g(1) == 1\n")
    flow = script(code_quick=[adds[0], "Added g", test, "Added g, with a test"], code=[], code_review=[APPROVES])
    assert answer_of(flow.run("@quick add g", session_id="s")) == "Added g, with a test"
    assert "none came with it" in agents["code_quick"].llm.messages[2][-1].content and not agents["code_review"].llm.messages
    # Few lines, but in more places than a small change has: where one of them is wrong, no test need say so
    (repo / "tests/test_parts.py").unlink()
    flow = script(code_quick=[*adds[1:], tool_call("write_file", path="pkg/part4.py", content=body), test, "Added four"], code=[],
                  code_review=[APPROVES])
    assert answer_of(flow.run("@quick add four more", session_id="t")) == "Added four"
    assert len(agents["code_review"].llm.messages) == 1


def test_adding_a_test_and_changing_code_goes_to_done(code_flow, repo):
    script, agents = code_flow
    flow = script(
        code=[
            tool_call("read_file", path="pkg/calc.py"),
            tool_call("edit_file", path="pkg/calc.py", old="return a - b", new="return a + b"),
            tool_call("read_file", path="tests/test_calc.py"),
            tool_call(
                "edit_file",
                path="tests/test_calc.py",
                old="    assert add(2, 3) == 5\n",
                new="    assert add(2, 3) == 5\n\n\ndef test_add_zero():\n    assert add(0, 0) == 0\n",
            ),
            "Fixed add and added a test",
        ],
        code_review=[],
    )
    assert answer_of(flow.run("@task fix add", session_id="s")) == "Fixed add and added a test"
    assert agents["code_review"].llm.messages == []


def test_a_change_to_documentation_only_skips_the_tests_and_the_review(code_flow, repo):
    script, agents = code_flow
    long_doc = "".join(f"- step {n}\n" for n in range(80))
    flow = script(code=[tool_call("write_file", path="RELEASE.md", content=long_doc), "Wrote RELEASE.md"],
                  code_review=[])
    result = flow.run("@task write a release checklist to RELEASE.md", session_id="s")
    assert result.output == "Wrote RELEASE.md"
    check = next(s for s in result.trace if s["step"] == "check")
    assert "only documentation changed (RELEASE.md)" in check["output"]
    assert agents["code_review"].llm.messages == []
