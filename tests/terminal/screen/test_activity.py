# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for how a running request is drawn: the bar of its agents, its steps and tool results, and diffs."""
import io
import time
from types import SimpleNamespace

from rich.console import Console
from rich.text import Text

from modulus.terminal import DONE, Activity, Running, append_log
from modulus.terminal.screen.formatting import CODE_STYLE, diff_lines, inline_markdown
from tests.support.tui import _chat, _render_activity_to_text


def test_progress_bar_fills_green_proportionally():
    line = Text()
    append_log(line, "." * 72 + " [ 74%]", width=94)
    assert line.plain == "\n  " + "." * 72 + " [ 74%]"
    # 74% of 72 dots = 53 green, 19 dim, then " [ 74%]" dim
    green_spans = [s for s in line.spans if s.style == DONE]
    assert len(green_spans) == 1
    assert green_spans[0].end - green_spans[0].start == 53

    # 0% has no green span; 100% fills the whole bar
    zero = Text()
    append_log(zero, ".......... [  0%]", width=40)
    assert not [s for s in zero.spans if s.style == DONE]

    full = Text()
    append_log(full, ".......... [100%]", width=40)
    full_green = [s for s in full.spans if s.style == DONE]
    assert len(full_green) == 1 and full_green[0].end - full_green[0].start == 10

    # Ordinary log lines stay dim italic
    plain = Text()
    append_log(plain, "collecting 12 items", width=40)
    assert plain.plain == "\n  collecting 12 items"
    assert any(s.style == "dim italic" for s in plain.spans)


FLOW_STEP = {"flow": "code", "step": "coding", "agent": None, "type": "flow", "depth": 0}
LEAD = {"flow": "coding", "step": "lead", "agent": "code", "type": "agent", "depth": 1}


def _helper(name, id):
    return {"flow": "coding", "step": name, "agent": name, "type": "agent", "depth": 2, "helper": id}


def _lead_running():
    """A chat whose request runs the lead agent of a flow that a flow step runs."""
    chat, _ = _chat()
    activity = chat._active_activity = Activity(chat.console)
    activity.on_event({"event": "step", **FLOW_STEP, "subflow": "coding"})
    activity.on_event({"event": "step", **LEAD})
    return chat, activity


def _bar(activity):
    lines = [line.strip() for line in _render_activity_to_text(activity).splitlines()]
    return next((line for line in lines if line.startswith("agents (")), None)


def test_the_lead_alone_shows_no_agents_bar_and_down_switches_nothing():
    chat, activity = _lead_running()
    shown = _render_activity_to_text(activity)
    assert "switch" not in shown and "1:" not in shown and "2:" not in shown
    assert "code is waiting for its model" in shown
    assert activity.cycle_agent() is False
    chat._feed_key("\x1b[B")
    assert activity.view_index == 0


def test_a_flow_in_a_flow_and_its_agent_are_one_breadcrumb():
    _, activity = _lead_running()
    activity.on_event({"event": "step_done", **LEAD})
    activity.on_event({"event": "step", "flow": "coding", "step": "fixing", "subflow": "fix", "type": "flow", "depth": 1})
    activity.on_event({"event": "step", "flow": "fix", "step": "lead", "agent": "fixer", "type": "agent", "depth": 2})
    assert _bar(activity) is None
    activity.on_event({"event": "step", "flow": "fix", "step": "explore", "agent": "explore", "depth": 3, "helper": "h1"})
    assert _bar(activity) == "agents (↓ switch): [coding › fixing › fixer]  2: explore"


def test_flows_running_side_by_side_keep_their_own_agents():
    activity = Activity(_chat()[0].console)
    for flow in ("left", "right"):
        activity.on_event({"event": "step", "flow": "f", "step": flow, "subflow": flow, "type": "flow", "depth": 0})
    # The second flow's agent starts first
    for flow in ("right", "left"):
        activity.on_event({"event": "step", "flow": flow, "step": "work", "agent": f"{flow}_agent", "depth": 1})
    assert _bar(activity) == "agents (↓ switch): [left › left_agent]  2: right › right_agent"


def test_a_function_running_beside_the_lead_is_not_an_agent_to_switch_to():
    activity = Activity(_chat()[0].console)
    activity.on_event({"event": "step", "flow": "f", "step": "lint", "type": "function", "depth": 0})
    assert "lint is running" in _render_activity_to_text(activity)
    activity.on_event({"event": "step", "flow": "f", "step": "lead", "agent": "code", "depth": 0})
    assert _bar(activity) is None and activity.cycle_agent() is False
    assert "code is waiting for its model" in _render_activity_to_text(activity)


def test_the_leads_chain_is_one_entry_and_down_goes_round_it_and_the_agents_beside_it():
    chat, activity = _lead_running()
    activity.on_event({"event": "step", **_helper("explore", "h1")})
    activity.on_event({"event": "step", **_helper("worker", "h2")})
    assert _bar(activity) == "agents (↓ switch): [coding › code]  2: explore  3: worker"
    # The chain is the request: its lead is what the status line follows
    assert "code is waiting for its model" in _render_activity_to_text(activity)
    seen = []
    for _ in range(3):
        chat._feed_key("\x1b[B")
        seen.append(_bar(activity).removeprefix("agents (↓ switch): "))
    assert seen == ["coding › code  [2: explore]  3: worker", "coding › code  2: explore  [3: worker]",
                    "[coding › code]  2: explore  3: worker"]


def test_the_selection_stays_on_its_agent_also_once_it_has_ended_until_down_goes_back_to_the_chain():
    chat, activity = _lead_running()
    explore, worker = _helper("explore", "h1"), _helper("worker", "h2")
    activity.on_event({"event": "step", **explore})
    activity.on_event({"event": "step", **worker})
    chat._feed_key("\x1b[B")
    chat._feed_key("\x1b[B")
    # Another agent ending doesn't move it
    activity.on_event({"event": "step_done", **explore})
    assert _bar(activity) == "agents (↓ switch): coding › code  [2: worker]"
    activity.on_event({"event": "step_done", **worker})
    assert _bar(activity) == "agents (↓ switch): coding › code  [worker · finished]"
    assert "worker finished" in _render_activity_to_text(activity)
    chat._feed_key("\x1b[B")
    assert _bar(activity) is None and activity.view_index == 0
    # The next agent beside the lead isn't selected by itself
    activity.on_event({"event": "step", **_helper("review", "h3")})
    assert _bar(activity) == "agents (↓ switch): [coding › code]  2: review"


def test_two_helpers_with_the_same_name_are_two_entries_with_their_own_text():
    chat, activity = _lead_running()
    first, second = _helper("explore", "h1"), _helper("explore", "h2")
    activity.on_event({"event": "step", **first})
    activity.on_event({"event": "step", **second})
    activity.on_event({"event": "delta", **first, "kind": "text", "text": "looking in docs"})
    activity.on_event({"event": "delta", **second, "kind": "text", "text": "looking in tests"})
    chat._feed_key("\x1b[B")
    chat._feed_key("\x1b[B")
    assert _bar(activity) == "agents (↓ switch): coding › code  2: explore  [3: explore]"
    assert "looking in tests" in _render_activity_to_text(activity)
    # The one that ends is the one that goes
    activity.on_event({"event": "step_done", **first})
    assert _bar(activity) == "agents (↓ switch): coding › code  [2: explore]"
    assert "looking in tests" in _render_activity_to_text(activity)


def test_a_background_helper_is_in_the_bar_while_the_tab_status_follows_the_lead():
    said = []
    activity = Activity(_chat()[0].console, reports=SimpleNamespace(status=lambda state, msg="": said.append(msg)))
    activity.on_event({"event": "step", **FLOW_STEP, "subflow": "coding"})
    activity.on_event({"event": "step", **LEAD})
    activity.on_event({"event": "step", **_helper("explore", "h1"), "background": True})
    activity.on_event({"event": "tool", **LEAD, "name": "run_tests", "arguments": "{}"})
    assert _bar(activity) == "agents (↓ switch): [coding › code]  2: explore"
    assert said[-1] == "code is calling run_tests"


def test_a_background_helper_left_running_is_not_said_to_have_answered():
    chat, buf = _chat()
    activity = Activity(chat.console)
    explore = {**_helper("explore", "h1"), "background": True}
    activity.on_event({"event": "step", **LEAD})
    activity.on_event({"event": "step", **explore})
    activity.on_event({"event": "step_done", **explore, "elapsed": 3, "still_running": True})
    said = buf.getvalue()
    assert "explore  in the background" in said and "left running" in said and "answered" not in said


def test_activity_render_narrow_console_does_not_raise():
    narrow_buf = io.StringIO()
    narrow_console = Console(file=narrow_buf, force_terminal=False, color_system=None, width=18)
    activity = Activity(narrow_console)
    activity.running = [Running("1", "s1", "coder", True, 0, time.monotonic())]
    rendered = activity._render()
    narrow_console.print(rendered)
    assert narrow_buf.getvalue()


def test_hook_runs_show_in_the_activity():
    chat, buf = _chat()
    activity = Activity(chat.console)
    activity.on_event({"event": "hook", "hook": "post_tool", "command": "ruff check --quiet .", "text": "ok", "warning": False})
    activity.on_event({"event": "hook", "hook": "pre_tool", "command": "gate", "text": "timed out", "warning": True})
    out = buf.getvalue()
    assert "hook post_tool: ruff check --quiet . (ok)" in out and "hook pre_tool: gate (timed out)" in out


def test_inline_markdown_draws_code_and_bold_without_the_marks():
    text = inline_markdown("The bug is in `pkg/calc.py:2`: **add** subtracts.")
    assert text.plain == "The bug is in pkg/calc.py:2: add subtracts."
    styles = {text.plain[s.start:s.end]: str(s.style) for s in text.spans}
    assert styles["pkg/calc.py:2"] == CODE_STYLE and styles["add"] == "bold"
    assert inline_markdown("a ` b").plain == "a ` b"


def test_the_agents_notes_between_tool_calls_are_drawn_as_markdown():
    out = io.StringIO()
    console = Console(file=out, width=80, color_system=None)
    act = Activity(console, show_thinking=True, reports=None)
    printed = []
    act._emit = lambda *r: printed.extend(r)
    act.on_event({"event": "step", "flow": "code", "step": "coder", "agent": "coder", "depth": 0})
    act.on_event({"event": "turn_done", "flow": "code", "step": "coder",
                  "text": "The bug is in `pkg/calc.py:2`: **add** subtracts.", "input_tokens": 1, "output_tokens": 1})
    for r in printed:
        console.print(r)
    text = out.getvalue()
    assert "• The bug is in pkg/calc.py:2: add subtracts." in text and "`" not in text and "**" not in text


def _transcript_of(events, monkeypatch, show_steps=False):
    if show_steps:
        monkeypatch.setenv("MODULUS_SHOW_STEPS", "1")
    out = io.StringIO()
    console = Console(file=out, width=100, color_system=None)
    act = Activity(console, show_thinking=True, reports=None)
    printed = []
    act._emit = lambda *r: printed.extend(r)
    for e in events:
        act.on_event(e)
    for r in printed:
        console.print(r)
    return out.getvalue()


CODING_RUN = [
    {"event": "step", "flow": "coding", "step": "lead", "agent": "code", "depth": 0},
    {"event": "delta", "flow": "coding", "step": "lead", "kind": "text", "text": "Fixed the `add` bug."},
    {"event": "step_done", "flow": "coding", "step": "lead", "depth": 0, "next": ["check"], "elapsed": 3},
    {"event": "step", "flow": "coding", "step": "check", "type": "function", "depth": 0},
    {"event": "step_done", "flow": "coding", "step": "check", "depth": 0, "next": ["merge"], "elapsed": 1,
     "preview": '{"passed": true, "command": "pytest -q", "summary": "2 passed in 0.01s"}'},
    {"event": "step", "flow": "coding", "step": "merge", "type": "function", "depth": 0},
    {"event": "step_done", "flow": "coding", "step": "merge", "depth": 0, "next": ["answer"], "elapsed": 0,
     "preview": '{"verdict": "merged", "answer": "Fixed the add bug."}'},
    {"event": "step", "flow": "coding", "step": "answer", "type": "terminal.reply", "depth": 0},
    {"event": "step_done", "flow": "coding", "step": "answer", "depth": 0, "exit": True, "elapsed": 0,
     "preview": "Fixed the add bug."},
]


def test_flow_plumbing_is_left_out_of_the_chat_but_check_results_are_shown(monkeypatch):
    text = _transcript_of(CODING_RUN, monkeypatch)
    assert "code" in text
    assert "merge" not in text and "terminal.reply" not in text and "verdict" not in text and "{" not in text
    assert "✓ checks: 2 passed in 0.01s" in text
    # The lead's answer went on to plumbing only, so it isn't previewed: the final answer shows it once
    assert text.count("Fixed the") == 0


def test_a_failing_plumbing_step_is_still_shown(monkeypatch):
    events = CODING_RUN[:3] + [
        {"event": "step", "flow": "coding", "step": "merge", "type": "function", "depth": 0},
        {"event": "step_done", "flow": "coding", "step": "merge", "depth": 0, "error": "merge conflict in a.py",
         "elapsed": 0},
    ]
    assert "merge conflict in a.py" in _transcript_of(events, monkeypatch)


def test_every_step_can_be_shown(monkeypatch):
    text = _transcript_of(CODING_RUN, monkeypatch, show_steps=True)
    assert "merge" in text and "terminal.reply" in text


def test_a_tool_result_shows_its_last_line_where_test_runners_put_the_verdict(monkeypatch):
    run = [{"event": "step", "flow": "coding", "step": "lead", "agent": "code", "depth": 0},
           {"event": "tool", "flow": "coding", "step": "lead", "name": "run_tests", "arguments": {}},
           {"event": "tool_done", "flow": "coding", "step": "lead",
            "result": "$ pytest -q\n..F\nFAILED tests/test_calc.py::test_add\n\n1 failed, 2 passed in 0.03s\n"}]
    text = _transcript_of(run, monkeypatch)
    assert "$ pytest -q" in text and "1 failed, 2 passed in 0.03s" in text and "+2 lines" in text


def test_a_diff_of_code_is_highlighted_and_keeps_its_change_colors():
    diff = "--- a/pkg/calc.py\n+++ b/pkg/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"
    rows, added, removed = diff_lines(diff, 80)
    assert (added, removed) == (1, 1)
    assert [r.plain.strip() for r in rows] == ["1   def add(a, b):", "2 -     return a - b", "2 +     return a + b"]
    plus = rows[2]
    colors = {str(span.style) for span in plus.spans}
    assert len(colors) > 2                                        # keywords and names colored, not one style
    assert any("on #1e4d2b" in c for c in colors)                 # the added line's background is kept
    plain = diff_lines(diff.replace("calc.py", "notes.unknownext"), 80)[0]
    assert len({str(s.style) for s in plain[2].spans}) <= 2       # no lexer: as before
