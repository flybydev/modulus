# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The commit the code flow makes of a change: which new files it leaves out, what its message is written from, and what happens
to one that can't be used.
"""
import json
from types import SimpleNamespace

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function
from modulus.core.resources.human import asking
from tests.support.coding_flow import APPROVED, BIG, RISKY_FILES, write_in_worktree
from tests.support.fakes import tool_call
from tests.support.git_repos import commit_on_origin, content_on_origin, flow_branches, git
from tests.support.tool_parts import git_and_checks

LONG_REQUEST = ("@task Next task, as 0.47.3: under the claude_code provider, the agent loop's compaction runs on every "
                "model call once a request passes compact_at")


def _merge_with_message(script, *messages, answer="Added twenty numbered functions.\n\nEach returns its number.",
                        request=LONG_REQUEST):
    return script(code=[tool_call("write_file", path="pkg/more.py", content=BIG), answer],
                  code_review=['{"verdict": "approved", "problems": [], "checked": "the diff and its tests"}'],
                  code_commit=messages).run(request, session_id="s").output


def _no_model():
    raise ValueError("no such model")


# The request's own first words; tests/code_agent/git/test_commit_message.py has the other reasons
REQUEST_START = "Next task, as 0.47.3: under the claude_code provider, the agent"


@pytest.mark.parametrize("messages, calls, why", [
    ([REQUEST_START, REQUEST_START, "Never asked a third time"], 2, "cut off"), ([_no_model], 1, "no such model")])
def test_without_a_usable_commit_message_one_is_made_from_the_diff_and_the_answer_says_why(gated, repo, messages, calls, why):
    script, agents = gated
    output = _merge_with_message(script, *messages)
    assert git(repo, "log", "-1", "--format=%s") == "Add f0, f1 and f2 to more.py"
    # The body is about the diff: nothing of what the lead said in the chat
    body = git(repo, "log", "-1", "--format=%b")
    assert "pkg/more.py: new; adds f0, f1" in body and "Each returns its number" not in body
    assert "Commit message: the commit agent's was rejected" in output and why in output
    assert len(agents["code_commit"].llm.messages) == calls


def test_a_long_subject_is_cut_at_a_clause_when_the_second_try_fails(gated, repo):
    script, _ = gated
    first = "Make a merge conflict with main go back to the lead as a conflict, not as PERSON_SIDE"
    _merge_with_message(script, first, _no_model)
    assert git(repo, "log", "-1", "--format=%s") == "Make a merge conflict with main go back to the lead as a conflict"


@pytest.mark.parametrize("route, merge_step", [("task", "merge"), ("quick", "merge_quick")])
def test_a_rejected_commit_message_goes_back_once_and_the_run_keeps_it_and_why(gated, repo, route, merge_step):
    script, agents = gated
    long = "Add " + "many " * 30 + "functions"
    lead = {"task": "code", "quick": "code_quick"}[route]
    result = script(**{lead: [tool_call("write_file", path="pkg/more.py", content="def g():\n    return 2\n"), "Added g"]},
                    code_commit=[long, "Add g, which returns 2"]).run(f"@{route} add g", session_id="s")
    merged = next(json.loads(s["output"]) for s in result.trace if s["step"] == merge_step)
    assert merged["commit_message"] == {
        "rejected": [{"message": long, "why": f"its subject has {len(long)} characters, more than 72"}],
        "used": "Add g, which returns 2", "written_by": "the commit agent"}
    assert git(repo, "log", "-1", "--format=%s") == "Add g, which returns 2"
    assert "Commit message:" not in result.output
    again = agents["code_commit"].llm.messages[1][-1].content
    # All it had the first time, with the message and its problem
    assert "characters, more than 72" in again and long in again and "pkg/more.py (new file" in again


def test_nothing_is_merged_during_a_review_and_the_commit_agent_gets_the_whole_change_after_it(gated, repo):
    script, agents = gated
    seen_by_reviewer = []

    def revise():
        seen_by_reviewer.append(content_on_origin(repo, "pkg/more.py"))
        return ('{"verdict": "revise", "problems": [{"where": "pkg/more.py:2", "problem": "f0 must return 100", '
                '"fix": "return 100"}], "checked": "the diff"}')
    result = script(
        code=[tool_call("write_file", path="pkg/more.py", content=BIG), "Added twenty functions for the menu",
              tool_call("edit_file", path="pkg/more.py", old="return 0\n", new="return 100\n"), "Fixed the finding"],
        code_review=[revise, APPROVED], code_commit=["Add twenty functions"]).run("@task add them", session_id="s")
    assert seen_by_reviewer == [None], "the change was on the origin branch before its review finished"
    assert result.output.startswith("Fixed the finding")
    assert "return 100" in (content_on_origin(repo, "pkg/more.py") or "")
    content = agents["code_commit"].llm.messages[0][-1].content
    sent, _ = json.JSONDecoder().raw_decode(content, content.index('{"needed"'))
    assert sent["summary"] == "Added twenty functions for the menu" and sent["last_round"] == "Fixed the finding"
    assert "+def f0" in sent["diff"] and "+def f19" in sent["diff"] and "return 100" in sent["diff"]


# The request of 231e575, whose approval and change of plan came as the answer to a question. Its message said "Not yet
# built", for the commit agent had the request and not that answer
DESIGN_FIRST = ("@task Now the second part: reuse of a complete, passed full test run for identical files. First the design "
                "only: investigate, change no file, and send it to me with ask_user before you build.")
DECIDED = ("Leave the reuse out: zero cases in 32 merges settles it. Do B now, with one change: run only the test files the "
           "revision itself added or changed since the first look.")
NOT_BUILT = ("Add reuse of passed test runs for identical files\n\nNot yet built: this change is the design of a full-run "
             "cache. Only the design is proposed for review; no code is changed in this commit.")


def test_questions_nobody_answered_are_no_decisions():
    flow = load_function(f"{HOME_TEMPLATE}/functions/code.prepare_commit").__globals__
    away = f"{flow['NOT_ANSWERED']}q1) is waiting for them"
    # The start of what ask_user says then
    assert flow["NOT_ANSWERED"] in (HOME_TEMPLATE / "functions/code_tools/session_tools.py").read_text()

    def asked(answer, step="lead", **more):
        return {"step": step, "tool_calls": [{"name": "ask_user", "arguments": {"question": "Q"}, "result": answer, **more}]}
    trace = [asked(away), asked("no one can answer", is_error=True), asked("a reviewer's", step="review"), {"step": "check"},
             *(asked(f"answer {n}") for n in range(7))]
    decisions = flow["_decisions"](SimpleNamespace(trace=trace))
    assert [one["answer"] for one in decisions] == [f"answer {n}" for n in range(2, 7)]


@pytest.mark.parametrize("second, subject", [
    ("Run only a revision's own tests", "Run only a revision's own tests"), (NOT_BUILT, "Add f0, f1 and f2 to more.py")])
def test_a_message_that_says_nothing_was_built_goes_back_once_and_then_comes_from_the_diff(gated, repo, second, subject):
    script, agents = gated
    ask = tool_call("ask_user", question="Design for the reuse. Which one shall I do?", choices=["A", "B", "Build it anyway"])
    flow = script(code=[ask, tool_call("write_file", path="pkg/more.py", content=BIG), "B is built. The reuse is left out."],
                  code_review=[APPROVED], code_commit=[NOT_BUILT, second, "Never asked a third time"])
    with asking(lambda question, choices: DECIDED):
        result = flow.run(DESIGN_FIRST, session_id="s")
    # It hears what was decided and built, before the request
    content = agents["code_commit"].llm.messages[0][-1].content
    sent, _ = json.JSONDecoder().raw_decode(content, content.index('{"needed"'))
    assert sent["last_round"] == "B is built. The reuse is left out."
    assert sent["decisions"] == [{"question": "Design for the reuse. Which one shall I do?", "answer": DECIDED}]
    told = list(sent)
    assert told.index("last_round") < told.index("decisions") < told.index("diff") < told.index("request") == len(told) - 1
    assert "change no file" in sent["request"] and "summary" not in sent
    assert git(repo, "log", "-1", "--format=%s") == subject
    assert "Not yet built" not in git(repo, "log", "-1", "--format=%b")
    assert len(agents["code_commit"].llm.messages) == 2
    again = agents["code_commit"].llm.messages[1][-1].content
    assert "but this commit changes code in more.py" in again and "Leave the reuse out" in again and NOT_BUILT[:40] in again
    assert ("Commit message: the commit agent's was rejected" in result.output) is (second == NOT_BUILT)


def test_the_commit_agent_hears_of_what_a_middle_round_changed(gated, repo):
    """Of a change too large to show whole, the diff has the declarations: what is new inside one, only the answer says."""
    script, agents = gated
    menu = "".join(f"def item_{n}():\n    return 'item {n}'\n\n\n" for n in range(800))

    def write(text, test, said):
        def step():
            write_in_worktree({"pkg/more.py": text, "tests/test_more.py": test})
            return said
        return step
    cached = menu.replace("return 'item 400'", "return CACHE.get(400)")
    passes = "def test_menu():\n    assert True\n"
    revise = ('{"verdict": "revise", "problems": [{"where": "pkg/more.py:2", "problem": "wrong", "fix": "x"}], '
              '"checked": "the diff"}')
    script(code=[write(menu, "def test_menu():\n    assert False\n", "Added the menu"),
                 write(cached, passes, "Fixed the test. Item 400 comes from the cache now"),
                 write(cached.replace("'item 0'", "'first'"), passes, "Fixed the first item")],
           code_review=[revise, APPROVED], code_commit=["Add a cached menu"]).run("@task add a menu", session_id="s")
    content = agents["code_commit"].llm.messages[0][-1].content
    sent, _ = json.JSONDecoder().raw_decode(content, content.index('{"needed"'))
    assert sent["summary"] == "Added the menu" and sent["last_round"] == "Fixed the first item"
    assert "CACHE" not in sent["diff"], "the diff shows it by itself: this proves nothing"
    assert sent["rounds_between"] == ["Fixed the test. Item 400 comes from the cache now"]


def test_many_rounds_between_stay_small_for_the_commit_agent():
    between = load_function(f"{HOME_TEMPLATE}/functions/code.prepare_commit").__globals__["_rounds_between"]
    said = between([f"{n} " + "x" * 5000 for n in range(40)])
    assert sum(map(len, said)) <= 3000 and said[0].startswith("1 ") and said[-1].startswith("38 ")
    assert between(["one"]) == between(["one", "two"]) == []


def test_a_type_prefix_and_a_long_subject_stay_where_the_repository_has_them(gated, repo):
    script, agents = gated
    for n in range(4):
        commit_on_origin(repo, f"n{n}.txt", "x", f"feat(api): add file number {n} " + "and say why it is here " * 3 + "in full")
    subject = "fix(profile): skip compaction for a model that keeps its own context, and stop repeating it"
    assert len(subject) > 72
    output = _merge_with_message(script, subject)
    assert git(repo, "log", "-1", "--format=%s") == subject
    assert "Commit message:" not in output
    assert '"type_prefixes": true' in agents["code_commit"].llm.messages[0][-1].content


def test_a_rule_in_a_long_guide_against_type_prefixes_wins_over_the_recent_commits(gated, repo):
    script, agents = gated
    for n in range(4):
        commit_on_origin(repo, f"n{n}.txt", "x", f"feat(api): add n{n}")
    filler = "".join(f"- **Rule {n}.** {'Keep things tidy. ' * 12}\n" for n in range(20))
    rule = "- **Commits.** One subject line in the imperative, then a\n  short body of what changed. Don't use `feat:` prefixes.\n"
    commit_on_origin(repo, "AGENTS.md", f"# Guide\n\n## Conventions\n\n{filler}{rule}{filler}", "docs: write the guide")
    output = _merge_with_message(script, "fix(profile): apply kept profile after a restart\n\nIt was lost.")
    assert git(repo, "log", "-1", "--format=%s") == "apply kept profile after a restart"
    assert "It was lost." in git(repo, "log", "-1", "--format=%b")
    assert '"fix(profile):" isn\'t used in this repository' in output
    # The commit agent got the rule out of the guide, and the recent subjects
    content = agents["code_commit"].llm.messages[0][-1].content
    sent, _ = json.JSONDecoder().raw_decode(content, content.index('{"needed"'))
    assert "One subject line in the imperative" in sent["commit_rules"] and "Rule 3" not in sent["commit_rules"]
    assert sent["recent_subjects"][0] == "docs: write the guide" and sent["type_prefixes"] is False
    assert not any("worktree snapshot" in s for s in sent["recent_subjects"])


PREFIXED, PLAIN = ["feat(api): add a", "fix: b"], ["Add a", "Fix b"]


@pytest.mark.parametrize("rules, recent, uses", [
    # Rules that ask for prefixes, with a negation about something else
    ("Commit types:\n- feat: A new feature\n- chore: Other changes that don't modify src or test files", PLAIN, True),
    ("Commits: use Conventional Commits (feat:, fix:), without a trailing period.", PLAIN, True),
    ("Commit subjects are no longer than 72 characters and start with feat: or fix:", PLAIN, True),
    # Rules against them
    ("Commits: don't use `feat:` prefixes.", PREFIXED, False),
    ("Write commit subjects with no type(scope): prefixes.", PREFIXED, False),
    ("Conventional Commits aren't used here.", PREFIXED, False),
    # Both, or neither: the recent commits decide
    ("Use Conventional Commits.\n\nNever use fix: for a refactor.", PREFIXED, True),
    ("Use Conventional Commits.\n\nNever use fix: for a refactor.", PLAIN, False),
    ("Commits: one imperative subject line.", PREFIXED, True),
    ("", PLAIN, False),
])
def test_whether_a_repository_uses_type_prefixes(rules, recent, uses):
    prepare = load_function(f"{HOME_TEMPLATE}/functions/code.prepare_commit")
    assert prepare.__globals__["_uses_prefixes"](rules, recent) is uses


def test_a_subject_whose_prefix_is_taken_off_starts_as_the_recent_ones_do():
    usable, message = git_and_checks.usable_commit_message, "fix(profile): apply kept profile"
    assert usable(message, "", PLAIN)[0] == "Apply kept profile"
    assert usable(message, "Don't use `feat:` prefixes.", PREFIXED)[0] == "apply kept profile"


# New files that may hold secrets or are very large are left out of the commit, unless the person wants them in.

def test_risky_new_files_are_left_out_of_the_commit_but_not_lost(gated, repo):
    script, agents = gated
    # A test of secret scrubbing holds a fake key: committing it is the point
    fixture = "FAILED test_upload with sk-ant-secret1234567890abcdef\n"
    files = {**RISKY_FILES, ".env": "TOKEN=hunter2\n", "with space é.py": "x = 1\n", "tests/fixtures/ci.log": fixture}
    result = script(code=[lambda: write_in_worktree(files)],
                    code_review=['{"verdict": "approved", "problems": [], "checked": "the diff and its tests"}'], code_commit=["Add g"]).run("@task add g", session_id="s")
    assert content_on_origin(repo, "pkg/more.py") == RISKY_FILES["pkg/more.py"], result.output
    for name in ("chart.png", ".env", "big.csv", "keys.txt", "pkg/__pycache__/more.cpython-312.pyc"):
        assert content_on_origin(repo, name) is None, name
    # Copied to the person's working tree, uncommitted, for them to decide; caches are just dropped
    for name in ("chart.png", ".env", "big.csv", "keys.txt"):
        assert (repo / name).is_file(), name
    assert not (repo / "pkg/__pycache__").exists()
    out = result.output
    assert "left out of the commit" in out
    assert "chart.png (binary)" in out and ".env (may hold secrets)" in out and "big.csv (1200 KB)" in out
    assert "keys.txt (looks like it holds a secret on line 1)" in out
    assert content_on_origin(repo, "tests/fixtures/ci.log") == fixture, out
    # Nor does the commit agent see them
    sent = str(agents["code_commit"].llm.messages[0])
    assert "pkg/more.py (new file" in sent and "with space" in sent
    assert "hunter2" not in sent and "OPENSSH" not in sent and "keys.txt" not in sent


@pytest.mark.parametrize("taken", ["file", "link", "folder"])
def test_a_file_left_out_of_the_commit_never_replaces_the_persons(gated, repo, taken):
    script, _ = gated
    name, place = ("conf/.env", repo / "conf") if taken == "folder" else (".env", repo / ".env")

    def work():
        # The person's comes while the request runs: one that was there before is in the worktree from the start
        place.symlink_to("not/there/yet") if taken == "link" else place.write_text("the person's\n")
        return write_in_worktree({"pkg/more.py": RISKY_FILES["pkg/more.py"], name: "TOKEN=new\n", ".env2": "T=1\n"})
    result = script(code=[work], code_review=[APPROVED], code_commit=["Add g"]).run("@task add g", session_id="s")
    assert place.is_symlink() if taken == "link" else place.read_text() == "the person's\n"
    assert f"Not copied, since something of yours is in that place: {name}." in result.output
    assert "Copied to your working tree, uncommitted: .env2." in result.output and "copied to your" not in result.output
    [branch] = flow_branches(repo)
    assert git(repo, "show", f"{branch}:{name}") == "TOKEN=new" and content_on_origin(repo, "pkg/more.py")


def test_a_made_up_key_is_told_from_a_random_one():
    secret_line = git_and_checks.secret_line
    assert secret_line('log = "FAILED with sk-ant-secret1234567890abcdef"\n') is None
    assert secret_line("KEY = 'ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'") is None
    assert secret_line("a\nb\nkey = sk-ant-api03-Qm9vK2pLr8sTzW4yN7hJcVbX1dF5gA\n") == 3
    assert secret_line("-----BEGIN RSA PRIVATE KEY-----\n") == 1


def test_the_person_can_have_risky_new_files_committed_too(gated, repo):
    script, _ = gated
    asked = []

    def answer(question, choices):
        asked.append(question)
        return "commit them too"
    with asking(answer):
        script(code=[lambda: write_in_worktree({"pkg/more.py": RISKY_FILES["pkg/more.py"], "chart.png": RISKY_FILES["chart.png"],
                                                 "pkg/__pycache__/x.pyc": b"\x00"})],
               code_review=['{"verdict": "approved", "problems": [], "checked": "the diff and its tests"}'], code_commit=["Add g"]).run("@task add g", session_id="s")
    assert len(asked) == 1 and "chart.png" in asked[0] and "pyc" not in asked[0]
    assert content_on_origin(repo, "chart.png") is not None
    assert content_on_origin(repo, "pkg/__pycache__/x.pyc") is None


@pytest.mark.parametrize("said", ["commit none of them", "Commit only\nchart.png", "commit", "leave them out"])
def test_only_the_offered_choice_commits_risky_new_files(gated, repo, said):
    script, _ = gated
    with asking(lambda _question, _choices: said):
        result = script(code=[lambda: write_in_worktree({name: RISKY_FILES[name] for name in ("pkg/more.py", "chart.png", ".env")})],
                        code_review=[APPROVED], code_commit=["Add g"]).run("@task add g", session_id="s")
    assert content_on_origin(repo, "pkg/more.py") is not None, result.output
    for name in ("chart.png", ".env"):
        assert content_on_origin(repo, name) is None and (repo / name).is_file(), name
    # The person sees that their words weren't followed to the letter
    assert "left out of the commit" in result.output
    quoted = f'The answer "{" ".join(said.split())}" is neither'
    assert (quoted in result.output) is (said != "leave them out"), result.output
