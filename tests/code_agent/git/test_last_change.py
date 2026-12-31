# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tests for what a question about the last change is answered from: the ask agent's message has what the agent that made
the change said in each round, and where the work is, while its system prompt stays the same.
"""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from modulus.core.git import merge_queue
from modulus.core.resources.flow import FlowError
from tests.code_agent.git.test_merge_gate import (
    APPROVED,
    BIG,
    FAILING_ROUNDS,
    _flow_branches,
    _git,
    _on_origin,
    _write_in_worktree,
)
from tests.code_agent.git.test_merge_gate import _template_home as _template_home
from tests.code_agent.git.test_merge_gate import gated as gated
from tests.code_agent.git.test_merge_gate import healthy as healthy
from tests.core.git.test_merge_queue import Ahead, told, wait_for
from tests.core.git.test_merge_queue import quick as quick
from tests.core.git.test_merge_queue import worker as worker
from tests.core.sessions.test_bus import short_home as short_home
from tests.core.sessions.test_reports_to import live as live
from tests.terminal.sessions.test_rounds import TEST, three_rounds


def ask(gated, text="@ask why did you do it this way?", session="s"):
    """What the ask agent is sent for a question: (the last change in its message, the message, its system prompt)."""
    script, agents = gated
    script(code_ask=["Because."]).run(text, session_id=session)
    llm = agents["code_ask"].llm
    message = llm.messages[0][-1].content
    route, _ = json.JSONDecoder().raw_decode(message, message.index('{"route"'))
    return route.get("last_change"), llm.messages[0], llm.systems[0]


def test_a_question_comes_with_what_each_round_of_the_last_change_said_and_its_commit(gated, healthy):
    before, _, system = ask(gated)
    assert before is None
    three_rounds(gated[0]).run("@task add twenty functions", session_id="s")
    change, messages, after = ask(gated)
    assert change is not None and change["request"] == "@task add twenty functions"
    assert [one["answer"] for one in change["answers"]] == ["Added twenty functions", "Fixed the test", "Fixed f0"]
    assert change["answers"][0]["then"].startswith("the checks failed") and "review" in change["answers"][1]["then"]
    assert change["work"]["merged"] is True and _git(healthy, "rev-parse", "HEAD").startswith(change["work"]["commit"])
    # What a provider caches stays the same, and what's remembered of the question is the person's words alone
    assert after == system
    _, again, _ = ask(gated, "@ask and why there?")
    assert "\n".join(str(m.content) for m in again).count('"last_change"') == 1
    assert "\n".join(str(m.content) for m in messages).count('"last_change"') == 1
    # Another conversation has no part in it, and a plain `git status` needs none of it
    assert ask(gated, session="other")[0] is None and ask(gated, "git status")[0] is None
    # An answer that changed nothing doesn't take its place
    gated[0](code=["Nothing needs to change"]).run("@task is it right?", session_id="s")
    assert ask(gated)[0] == change


def test_a_question_after_a_stopped_or_given_up_change_says_where_the_work_is(gated, repo):
    script, _ = gated
    script(code=FAILING_ROUNDS).run("@task add a test", session_id="s")
    change, _, _ = ask(gated)
    assert change is not None and change["answers"][0]["answer"] == "Added a test"
    assert "the checks still fail" in change["work"]["why_not_merged"] and change["work"]["branch"] in _flow_branches(repo)

    stop = threading.Event()

    def stopped():
        stop.set()
        return "never heard"
    with pytest.raises(FlowError):
        script(code=[*FAILING_ROUNDS[:2], stopped]).run("@task add functions", session_id="t", cancel=stop)
    change, _, _ = ask(gated, session="t")
    assert change is not None and [one["answer"] for one in change["answers"]] == ["Added a test"]
    assert change["work"]["merged"] is False and "still being checked" in change["work"]["why_not_merged"]


def test_a_queued_merge_is_noted_when_it_ends(live, gated, healthy, worker):
    ahead = Ahead(healthy)

    def write():     # large enough to leave the whole suite to the merge, which is what queues it
        _write_in_worktree({"pkg/more.py": BIG, "tests/test_more.py": TEST.format(0)})
        return "Added twenty functions"
    flow = gated[0](code=[write], code_review=[APPROVED], code_commit=["Add twenty functions"] * 2)
    worker(flow, "r1", "@task add twenty functions")
    change, _, _ = ask(gated, session="wwww33334444")
    assert change is not None and change["work"]["queued"] is True and _on_origin(healthy, "pkg/more.py") is None
    ahead.go.set()
    told()
    wait_for(lambda: not merge_queue.going())
    change, _, _ = ask(gated, session="wwww33334444")
    assert change is not None and change["work"]["merged"] is True
    assert _git(healthy, "rev-parse", "HEAD").startswith(change["work"]["commit"])
    assert [one["answer"] for one in change["answers"]] == ["Added twenty functions"]


def test_what_is_kept_is_small_and_has_no_secrets_and_a_later_change_keeps_its_place(tmp_path, gated):
    from code_tools.git import last_change
    ctx = SimpleNamespace(session_id="../s", root=tmp_path, request="r" * 9000)
    key = "sk-ant-" + "a1B2" * 12
    many = [{"answer": f"{n} {key} " + "x" * 9000, "why": "the checks failed"} for n in range(30)]
    last_change.keep(ctx, many, {"merged": False, "branch": "modulus/two"})
    change = last_change.brief(ctx)
    assert change is not None and len(change["answers"]) == 30 and key not in json.dumps(change)
    assert len(json.dumps(change)) < 12_000 and "[cut: " in change["answers"][-1]["answer"]
    file = last_change.file_of(ctx)
    assert file is not None and file.parent == tmp_path / ".modulus" / "last-change"
    last_change.settled(file, "modulus/one", {"merged": True})
    assert last_change.brief(ctx) == change
    last_change.settled(file, "modulus/two", {"merged": True})
    assert (last_change.brief(ctx) or {})["work"] == {"merged": True}
    file.write_text("{half")
    assert last_change.brief(ctx) is None


def test_the_reason_a_change_did_not_merge_is_kept_short_and_without_secrets(tmp_path, gated):
    from code_tools.git import last_change
    ctx = SimpleNamespace(session_id="s", root=tmp_path, request="r")
    key = "sk-ant-" + "a1B2" * 12
    work = {"merged": False, "branch": "modulus/one", "why_not_merged": f"the checks still fail: {key} " + "x" * 9000}
    file = last_change.file_of(ctx)
    assert file is not None
    for store in (lambda: last_change.keep(ctx, [{"answer": "Done", "why": ""}], work),
                  lambda: last_change.settled(file, "modulus/one", work)):
        store()
        kept = json.loads(file.read_text())["work"]
        assert key not in json.dumps(kept) and len(kept["why_not_merged"]) < 600
        assert kept["why_not_merged"].startswith("the checks still fail") and kept["branch"] == "modulus/one"
        # So that the second one has to clean it too
        file.write_text(json.dumps({**json.loads(file.read_text()), "work": {"branch": "modulus/one"}}))


def test_a_merge_that_ends_while_the_next_change_is_kept_does_not_put_the_old_one_back(tmp_path, gated, monkeypatch):
    from code_tools.git import last_change
    ctx = SimpleNamespace(session_id="s", root=tmp_path, request="r")
    last_change.keep(ctx, [{"answer": "Old", "why": ""}], {"branch": "modulus/one"})
    read = last_change._read
    newer = threading.Thread(target=last_change.keep, daemon=True,
                             args=(ctx, [{"answer": "New", "why": ""}], {"branch": "modulus/two"}))

    def read_then_overtaken(file):
        found = read(file)
        newer.start()
        newer.join(0.5)     # done by now, unless it has to wait for the merge's note
        return found
    monkeypatch.setattr(last_change, "_read", read_then_overtaken)
    last_change.settled(last_change.file_of(ctx), "modulus/one", {"merged": True})
    newer.join(10)
    monkeypatch.setattr(last_change, "_read", read)
    change = last_change.brief(ctx)
    assert not newer.is_alive() and change is not None
    assert change["answers"][0]["answer"] == "New" and change["work"] == {"branch": "modulus/two"}
