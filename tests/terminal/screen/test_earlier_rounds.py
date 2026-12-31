# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tests for the answers of a request's earlier rounds in the person's own chat: each stays in the transcript, quiet, with what
sent it back, above what follows; a long one says where the rest is, and /trace has it whole.
"""

from __future__ import annotations

import io
import json
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console
from rich.text import Text

from modulus.core.nodes import load_node_types
from modulus.core.parser import TomlParser
from modulus.core.resources.agent.subagent import MAX_ANSWER
from modulus.core.resources.flow import Flow, FlowError
from modulus.core.runs import RunStore
from modulus.terminal.screen import formatting
from modulus.terminal.screen.activity import Activity
from modulus.terminal.sessions import rounds
from modulus.terminal.tasks.task import _TaskConsole
from tests.code_agent.git.test_merge_gate import APPROVED, _write_in_worktree
from tests.code_agent.git.test_merge_gate import _template_home as _template_home
from tests.code_agent.git.test_merge_gate import gated as gated
from tests.code_agent.git.test_merge_gate import healthy as healthy
from tests.core.flow.test_flow import agents
from tests.terminal.screen.test_agent_views import SIZE, _attached, _shown
from tests.terminal.screen.test_textual_ui import _make_demo_chat
from tests.terminal.sessions.test_rounds import REVISE, coding, hangs, raises, three_rounds

CHECKS = "Round 1, then the checks failed: 1 failed"
REVIEW = "Round 2, then the review asked for changes (1 problem):"
LONG = "\n".join(f"point {n} of the answer" for n in range(1, 41))


def chat_with(hook=None):
    chat: Any = _make_demo_chat(*SIZE)
    chat.console = SimpleNamespace(width=SIZE[0], height=SIZE[1], is_terminal=True, print=lambda *a, **k: None)
    chat._hook = lambda name: hook if name == "rounds" else None
    return chat


def activity_of(chat):
    return Activity(_TaskConsole(chat, chat.tasks.current))


def printed(chat):
    return "\n".join(Text.from_ansi(chat.render_ansi(getattr(item, "renderable", item), SIZE[0])).plain.rstrip()
                     for item in chat.tasks.current.transcript)


def ran(step, output, agent=None, after=(), **more):
    """The two events of a step of the coding flow, as the engine sends them."""
    where = {"flow": "coding", "step": step, "agent": agent, "type": "agent" if agent else "function", "depth": 1, **more}
    return [{"event": "step", **where, "from": list(after)},
            {"event": "step_done", **where, "elapsed": 1, "next": ["x"], "preview": output[:300], "answer": output}]


FIX = json.dumps({"verdict": "fix", "summary": "1 failed"})
DONE = json.dumps({"verdict": "done"})
BEGIN = ran("route", '{"route": "task"}')


def lead(answer, round_=1):
    return ran("lead", answer, "code", round=round_)


def follow(chat, events, activity=None):
    activity = activity or activity_of(chat)
    for event in events:
        activity.on_event(event)
    return printed(chat)


# ---------- the coding flow ----------

def test_three_rounds_leave_every_earlier_answer_above_what_follows(gated, healthy):
    script, _ = gated
    chat = chat_with(coding("rounds"))
    three_rounds(script).run("@task add twenty functions", session_id="s", on_event=activity_of(chat).on_event)
    text = printed(chat)
    places = [text.index(part) for part in (CHECKS, "Added twenty functions", "coder  round 2", REVIEW,
                                            "Fixed the test", "coder  round 3")]
    # The review started with the second answer's first line, as before: the whole one is under its label
    places[4] = text.index("Fixed the test", places[3])
    assert places == sorted(places)
    assert text.count("Round ") == 2 and text.count("Added twenty functions") == 1
    # The last one comes with the result
    assert "Round 3" not in text


def test_a_request_of_two_rounds_shows_one(gated, healthy):
    script, _ = gated

    def wrote(files, said):
        def step():
            _write_in_worktree(files)
            return said
        return step
    test = "from pkg.more import f\n\n\ndef test_f():\n    assert f() == {}\n"
    chat = chat_with(coding("rounds"))
    script(code=[wrote({"pkg/more.py": "def f():\n    return 0\n", "tests/test_more.py": test.format(7)}, "Added f"),
                 wrote({"tests/test_more.py": test.format(0)}, "Fixed the test")],
           code_review=[APPROVED], code_commit=["Add f"] * 2).run(
        "@task add f", session_id="s", on_event=activity_of(chat).on_event)
    text = printed(chat)
    assert text.count("Round ") == 1 and text.index(CHECKS) < text.index("Added f") < text.index("round 2")


def test_a_stopped_request_keeps_them_and_the_one_that_resumes_it_does_not_repeat_them(gated, healthy, tmp_path):
    script, _ = gated
    stop, chat = threading.Event(), chat_with(coding("rounds"))

    def stopped():
        stop.set()
        return "never heard"
    record = RunStore(tmp_path, "code").create("r1", "chat", "@task add twenty functions", "s")
    with pytest.raises(FlowError):
        three_rounds(script, stopped).run("@task add twenty functions", session_id="s", cancel=stop,
                                          checkpoint=record.checkpoint("coding"), on_event=activity_of(chat).on_event)
    before = printed(chat)
    assert CHECKS in before and REVIEW in before
    script(code=["Fixed f0"] * 3, code_review=[APPROVED], code_commit=["Add twenty functions"] * 2).run(
        "@task add twenty functions", session_id="s", checkpoint=record.checkpoint("coding"),
        on_event=activity_of(chat).on_event)
    after = printed(chat)[len(before):]
    assert "carrying on" in after
    assert "Added twenty functions" not in after and "Fixed the test" not in after


# ---------- which rounds, and when ----------

def test_a_request_of_one_round_looks_as_it_did():
    events = [*BEGIN, *lead("Fixed it"), *ran("check", '{"verdict": "review"}'), *ran("review", APPROVED, "code_review"),
              *ran("commit", "Fix it", "code_commit")]
    plain = follow(chat_with(), events)
    assert follow(chat_with(coding("rounds")), events) == plain and "Round" not in plain


def test_a_failed_request_keeps_the_answers_from_before():
    failed = {**lead("x", 2)[1], "error": "the model refused", "next": []}
    text = follow(chat_with(coding("rounds")), [*BEGIN, *lead("Built it"), *ran("check", FIX), lead("x", 2)[0], failed])
    assert text.index(CHECKS) < text.index("Built it") < text.index("the model refused")


def test_the_quick_agents_answer_shows_when_the_lead_takes_over():
    text = follow(chat_with(coding("rounds")),
                  [*BEGIN, *ran("quick", "Renamed it", "code_quick"), *ran("check_quick", FIX), *lead("Fixed it")])
    assert text.index(CHECKS) < text.index("Renamed it") < text.index("as lead")


def test_an_answer_the_person_accepted_with_its_failures_is_not_an_earlier_one():
    """Its reason to go back stands in the trace, but the work went on to its commit."""
    events = [*BEGIN, *lead("Built it"), *ran("check", FIX), *ran("give_up", '{"verdict": "known"}'), *ran("check", DONE),
              *ran("prepare_commit", '{"needed": true}'), *ran("commit", "Build it", "code_commit")]
    assert "Round" not in follow(chat_with(coding("rounds")), events)


def test_a_flow_without_the_function_looks_as_it_did():
    text = follow(chat_with(), [*BEGIN, *lead("Built it"), *ran("check", FIX), *lead("Fixed it", 2)])
    assert "Round" not in text


# ---------- when the reason can't be told ----------

@pytest.mark.parametrize("hook", [raises, hangs, lambda _trace: "three"])
def test_a_function_that_fails_costs_the_reason_only(monkeypatch, hook):
    monkeypatch.setattr(rounds, "ROUNDS_SECONDS", 0.2)
    review = [*ran("check", '{"verdict": "review"}'), *ran("review", REVISE, "code_review")]
    began = time.monotonic()
    text = follow(chat_with(hook), [*BEGIN, *lead("Built it"), *review, *lead("Fixed it", 2), *review, *lead("Again", 3)])
    # It's asked once, not at every step
    assert time.monotonic() - began < 5
    assert text.count("Round 1:") == text.count("Round 2:") == 1 and "verdict" not in text
    assert text.index("Round 1:") < text.index("Round 2:") < text.rindex("Fixed it")


@pytest.mark.parametrize("first", ["lead", "quick"])
def test_a_reason_that_was_cut_leaves_the_answer(first):
    """Longer than an event carries, so it isn't JSON any more."""
    cut = json.dumps({"output": "x" * MAX_ANSWER, "verdict": "fix", "summary": "1 failed"})[:MAX_ANSWER]
    check = "check" if first == "lead" else "check_quick"
    text = follow(chat_with(coding("rounds")),
                  [*BEGIN, *ran(first, "Built it", "code"), *ran(check, cut), *lead("Fixed it", 2 if first == "lead" else 1)])
    assert text.count("Round 1:") == 1 and text.index("Round 1:") < text.index("Built it", text.index("Round 1:"))


def test_the_rounds_of_a_resumed_run_go_on_where_it_was():
    """Its first steps aren't told again, so the function can't find the flow in what the chat heard."""
    text = follow(chat_with(coding("rounds")), [*lead("Third", 3), *ran("check", FIX), *lead("Fourth", 4)])
    assert text.count("Round ") == 1 and text.index("Round 3:") < text.index("Third")


def test_the_flows_function_is_not_waited_for_with_the_screen_locked():
    """Drawing the screen takes the activity's lock, so a slow function would freeze it."""
    free = []

    def ask(trace):
        thread = threading.Thread(target=lambda: free.append(activity.lock.acquire(timeout=1) and not activity.lock.release()))
        thread.start()
        thread.join()
        return coding("rounds")(trace)
    chat = chat_with(ask)
    activity = activity_of(chat)
    follow(chat, [*BEGIN, *lead("Built it"), *ran("check", FIX), *lead("Fixed it", 2)], activity)
    assert free and all(free)


# ---------- a long answer ----------

def test_a_long_answer_is_cut_and_trace_has_it_whole():
    chat = chat_with(coding("rounds"))
    text = follow(chat, [*BEGIN, *lead(LONG), *ran("check", FIX), *lead("Fixed it", 2)])
    assert "point 12 of the answer" in text and "point 13 of" not in text
    assert "… 28 more lines: /trace shows all of it" in text

    out = io.StringIO()
    console = Console(file=out, width=SIZE[0])
    chat._trace_step({"step": "lead", "agent": "code", "elapsed": 1, "output": LONG}, 0, console=console)
    assert "point 40 of the answer" in out.getvalue()
    # What isn't an agent's answer is still cut
    out.truncate(0)
    chat._trace_step({"step": "check", "type": "function", "elapsed": 1, "output": LONG}, 0, console=console)
    assert "point 20 of" in out.getvalue() and "point 21 of" not in out.getvalue() and "+20 lines" in out.getvalue()


def test_a_long_paragraph_counts_as_the_lines_it_takes_on_the_screen():
    text, more = formatting.first_rows("word " * 200, 50, 12)
    assert len(text) <= 12 * 50 and more == 8
    assert formatting.first_rows("one\n\ntwo", 50, 12) == ("one\n\ntwo", 0)


# ---------- the attached viewer ----------

def test_an_attached_viewer_sees_them_also_when_it_comes_later(monkeypatch):
    def start(chat):
        chat._hook = lambda name: coding("rounds")
        chat.tasks.current.status = "running"
        chat.tasks.current.activity = activity = activity_of(chat)
        follow(chat, [*BEGIN, *lead("Built it"), *ran("check", FIX), *lead("Fixed the test", 2)], activity)
        return activity

    async def check(chat, activity, app, pilot):
        assert CHECKS in _shown(app) and "Built it" in _shown(app)      # from the snapshot
        follow(chat, [*ran("check", '{"verdict": "review"}'), *ran("review", REVISE, "code_review"), *lead("Third", 3)],
               activity)
        for _ in range(100):
            if REVIEW in _shown(app):
                break
            await pilot.pause(0.02)
        assert _shown(app).count(CHECKS) == _shown(app).count(REVIEW) == 1
    _attached(monkeypatch, check, read_only=True, start=start)


# ---------- the event ----------

def test_step_done_has_the_answers_and_what_agents_are_sent_but_not_every_output(tmp_path):
    config = TomlParser().parse_flow_text("f", '''
[node.write]
agent = "writer"
next = ["plain"]
[node.plain]
type = "template"
template = "plain {input}"
next = ["sent"]
[node.sent]
type = "template"
template = "sent {input}"
next = ["last"]
[node.last]
agent = "last"
''')
    long = "a" * (MAX_ANSWER + 5)
    done = {}
    Flow(config, agents(writer=[long], last=["the end"]), load_node_types(tmp_path), root=tmp_path).run(
        "go", on_event=lambda e: done.update({e["step"]: e}) if e["event"] == "step_done" else None)
    assert done["write"]["answer"] == long[:MAX_ANSWER] and done["last"]["answer"] == "the end"
    assert "answer" not in done["plain"] and done["sent"]["answer"].startswith("sent plain aaa")
