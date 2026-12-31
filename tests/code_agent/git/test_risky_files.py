# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""New files that may hold secrets or are very large are left out of the commit, unless the person wants them in."""
import pytest

from modulus.core.resources.human import asking
from tests.support.coding_flow import APPROVED, RISKY_FILES, write_in_worktree
from tests.support.git_repos import content_on_origin
from tests.support.tool_parts import git_and_checks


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


def test_a_made_up_key_is_told_from_a_random_one():
    _secret_line = git_and_checks._secret_line
    assert _secret_line('log = "FAILED with sk-ant-secret1234567890abcdef"\n') is None
    assert _secret_line("KEY = 'ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'") is None
    assert _secret_line("a\nb\nkey = sk-ant-api03-Qm9vK2pLr8sTzW4yN7hJcVbX1dF5gA\n") == 3
    assert _secret_line("-----BEGIN RSA PRIVATE KEY-----\n") == 1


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
