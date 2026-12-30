# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`modulus insights`: what agents did in past sessions, counted, to find what to tune."""
import json
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from modulus.cli.main import app
from modulus.core.insights import (
    PATTERNS,
    Report,
    command_kind,
    command_patterns,
    error_cause,
    load_runs,
    load_sessions,
)
from modulus.core.project import home


def _command(command: str, background: bool = False, result: str = "exit code 0", is_error: bool = False) -> dict:
    arguments = {"command": command}
    if background:
        arguments["background"] = True
    return {"name": "run_command", "arguments": arguments, "result": result, "is_error": is_error}


def _write_session(home: Path, name: str, turns: list[list[dict]], at: float | None = None,
                   memory: str = "session") -> Path:
    folder = home / ".modulus" / "memory" / "conversations" / "code" / memory
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / f"{name}-0123456789ab.json"
    stamp = time.time() if at is None else at
    file.write_text(json.dumps({"session_id": name, "turns": [
        {"user": "go", "reply": "done", "tools": tools, "at": stamp} for tools in turns]}))
    return file


def test_each_workaround_is_recognised():
    found = {
        "nohup python train.py > log 2>&1 &": {"nohup", "background with &"},
        "ssh worker1 'cd dev && nohup ./run.sh > out 2>&1 &'": {"ssh", "nohup", "background with &"},
        "sleep 240; tail -5 log": {"sleep", "tail of a file"},
        "pytest -q | tail -20": {"head/tail pipe"},
        "ls | head": {"head/tail pipe"},
        "cut -c1-200 out.txt": {"cut"},
        "make 2>&1 | cut -c1-300": {"cut"},
        "ssh worker1 'ls /data'": {"ssh"},
        "rsync -a src/ worker1:dev/": {"copy to a host"},
        "scp a.txt worker1:": {"copy to a host"},
        "cat > /tmp/e.py <<'E'\nprint(1)\nE\npython3 /tmp/e.py": {"script written by heredoc", "python -c or script"},
        "python3 -c 'print(1)'": {"python -c or script"},
        "git status": set(),
        "git commit -m 'fix && cleanup'": set(),
    }
    for command, names in found.items():
        assert set(command_patterns(command)) == names, command


def test_a_report_counts_tools_patterns_and_errors():
    report = Report()
    report.add_tools([_command("nohup x &"), _command("ls | head"), _command("make", background=True),
                      _command("rm -rf /", result="not run: denied", is_error=True),
                      {"name": "read_file", "arguments": {"path": "a.png"}, "result": "image"},
                      {"name": "delegate", "arguments": {"task": "x"}, "result": "ok"}])
    assert report.tools["run_command"] == 4 and report.tools["read_file"] == 1
    assert report.patterns["nohup"] == 1 and report.patterns["head/tail pipe"] == 1
    assert report.patterns["background=true"] == 1
    assert report.errors == 1 and report.denied == 1
    assert report.images_read == 1
    data = report.to_dict()
    assert data["commands"] == 4 and data["patterns"]["nohup"] == 1
    # Shares, for comparing sessions of different lengths
    assert data["per_100_commands"]["nohup"] == 25.0


def test_failed_tool_calls_are_grouped_by_cause():
    report = Report()
    report.add_tools([
        _command("git log", result="Error: this command needs a person's approval, and no one can approve it here.",
                 is_error=True),
        {"name": "edit_file", "arguments": {}, "is_error": True,
         "result": "Error: read a.py with read_file before changing it (cat in run_command doesn't count)"},
        {"name": "run_tests", "arguments": {}, "is_error": True,
         "result": "Error: invalid arguments: arguments.paths: expected array or null, got str"},
        {"name": "web_fetch", "arguments": {}, "is_error": True, "result": "Error: something new"},
    ])
    assert report.errors == 4
    assert report.error_causes == {"needed approval, no one to give it": 1, "edit without reading the file first": 1,
                                   "arguments of the wrong shape": 1, "other": 1}
    assert report.error_examples["other"] == "web_fetch: Error: something new"
    assert error_cause("Error: tests/x.py changed since you read it") == "file changed since it was read"
    assert "Why tool calls failed:" in report.summary()


def test_a_command_run_again_with_only_its_trimming_pipe_changed_is_counted():
    report = Report()
    report.add_turns([{"tools": [_command("pytest -q | tail -3"), _command("pytest -q | tail -40"),
                                 _command("pytest -q -k x"), _command("ls")]},
                      {"tools": [_command("ls")]}])
    # Once: the second pytest; ls is run again only in another request
    assert report.reruns == 1


def test_commands_are_sorted_into_what_they_were_for():
    assert command_kind("cd repo && .venv/bin/python -m pytest -q tests/test_a.py") == "verification"
    assert command_kind("grep -rn foo src | head -5; ls tests") == "navigation"
    assert command_kind("git status --short") == "navigation"
    assert command_kind("git commit -qm x") == "git and merging"
    assert command_kind("python3 -c 'import x'") == "running commands"


def test_where_the_cost_went_is_split_over_the_tools_each_model_call_made(tmp_path):
    step = {"step": "lead", "tool_calls": [{"name": "search", "arguments": {"pattern": "def f"}},
                                           {"name": "edit_file", "arguments": "{}"},
                                           {"name": "run_command", "arguments": {"command": "pytest -q"}}],
            "turns": [{"turn": 1, "calls": [0, 1], "cost": 0.10}, {"turn": 2, "calls": [2], "cost": 0.05},
                      {"turn": 3, "calls": [], "cost": 0.02}]}
    run = {"id": "r1", "trace": [{"node": "chat@flow", "steps": [{"step": "coding", "flow": {"steps": [step]}}]}]}
    folder = tmp_path / ".modulus" / "runs" / "code"
    folder.mkdir(parents=True)
    (folder / "r1.json").write_text(json.dumps(run))
    (folder / "broken.json").write_text("{")
    report = Report()
    report.add_runs(load_runs(tmp_path))
    spend = {kind: [round(t, 2), round(c, 3)] for kind, (t, c) in report.spend.items()}
    assert spend == {"navigation": [0.5, 0.05], "edits": [0.5, 0.05], "verification": [1.0, 0.05],
                     "answers": [1.0, 0.02]}
    text = report.summary()
    assert "Where the model calls' cost went (1 runs, $0.17" in text and "navigation" in text


def _run_with(*turns: dict) -> dict:
    """A run whose first model call searches and edits, and whose others answer."""
    calls = [{"name": "search", "arguments": {}}, {"name": "edit_file", "arguments": {}}]
    return {"trace": [{"step": "lead", "tool_calls": calls,
                       "turns": [{"calls": [] if k else [0, 1], **turn} for k, turn in enumerate(turns)]}]}


def _used(prompt, cached, output, cost) -> dict:
    return {"input_tokens": prompt, "cached_input_tokens": cached, "output_tokens": output, "cost": cost}


# The second call's backend says nothing of a cache
PRICED = _run_with(_used(1000, 600, 100, 0.30), {**_used(2000, None, 50, 0.10), "at": 1.0})
# A subscription's calls cost 0.0, a model without a price None; a call's later turns through Claude Code have no usage
UNPRICED = _run_with(_used(10_000, 9000, 200, 0.0), _used(0, 0, 0, 0.0), _used(12_000, 9000, 300, None))


def _spend_of(*runs: dict) -> tuple[dict, dict, str]:
    report = Report()
    report.add_runs(list(runs))
    data = report.to_dict()
    kinds = ("new_input_tokens", "cached_input_tokens", "output_tokens")
    return {k: tuple(v[n] for n in kinds) for k, v in data["spend"].items()}, data["spend_calls"], report.summary()


def _row(text: str, kind: str) -> list[str]:
    by_tool_used = text.partition("Where the new input came from")[0]
    [line] = [line for line in by_tool_used.splitlines() if line.startswith(f"  {kind} ")]
    return line.split()[1:]


def test_tokens_are_shown_beside_the_cost_of_calls_with_a_price():
    tokens, calls, text = _spend_of(PRICED)
    assert tokens == {"navigation": (200, 300, 50), "edits": (200, 300, 50), "answers": (2000, 0, 50)}
    assert calls == {"priced": 2, "unpriced": 0, "without_tokens": 0, "carried_on": 0}
    assert "cost went (1 runs, $0.40;" in text
    # The share is of the cost: by tokens, the answer would have the most
    assert _row(text, "edits") == ["37.5%", "$0.15", "200", "300", "50", "0"]


def test_without_prices_the_shares_go_by_new_tokens_and_no_dollars_are_shown():
    tokens, calls, text = _spend_of(UNPRICED)
    assert tokens == {"answers": (3000, 9000, 300), "navigation": (500, 4500, 100), "edits": (500, 4500, 100)}
    assert calls == {"priced": 0, "unpriced": 2, "without_tokens": 0, "carried_on": 1}
    assert "no call had a price" in text and "$" not in text
    assert _row(text, "answers") == ["73.3%", "3.0k", "9.0k", "300", "2"]
    assert "1 of the turns under calls only carry on a call" in text


def test_a_mix_shows_dollars_for_the_priced_calls_and_shares_by_tokens_for_all():
    # Runs from before usage was recorded, and calls that failed, are left out of the tokens and said to be
    old = _run_with({}, {"input_tokens": None, "output_tokens": None, "cost": None})
    tokens, calls, text = _spend_of(PRICED, UNPRICED, old)
    assert tokens == {"answers": (5000, 9000, 350), "navigation": (700, 4800, 150), "edits": (700, 4800, 150)}
    assert calls == {"priced": 2, "unpriced": 2, "without_tokens": 2, "carried_on": 1}
    assert "$0.40 for the 2 calls with a price, 2 calls had none" in text
    assert _row(text, "answers") == ["75.9%", "$0.10", "5.0k", "9.0k", "350", "4"]
    assert "2 calls have no token counts" in text
    assert "without prices or token counts" in _spend_of(old)[2]


def test_a_reply_whose_usage_was_repeated_on_each_turn_counts_its_tokens_once():
    # As runs through Claude Code from before 0.63 recorded it
    tokens, calls, _ = _spend_of(_run_with(_used(1000, 600, 100, 0.0), _used(1000, 600, 100, 0.0)))
    assert tokens == {"navigation": (200, 300, 50), "edits": (200, 300, 50), "answers": (0, 0, 0)}
    assert calls["unpriced"] == calls["carried_on"] == 1


def test_calls_from_before_042_without_cache_figures_are_left_out_of_the_tokens():
    # A cache figure of 0, and one of what was written, are figures: those misses happened
    known = _run_with(_used(1000, 0, 100, 0.0), {**_used(5000, None, 10, 0.0), "cache_write_tokens": 4000})
    old = _run_with(_used(70_000, None, 100, 0.0), _used(80_000, None, 100, 0.0))
    report = Report()
    report.add_runs([known, old])
    data, text = report.to_dict(), report.summary()
    assert data["calls_without_cache_data"] == 2 and "2 calls from before 0.42 aren't in the tokens" in text
    assert {kind: v["new_input_tokens"] for kind, v in data["spend"].items()} == {
        "navigation": 500, "edits": 500, "answers": 5000}
    assert sum(v["new_input_tokens"] for v in data["new_input_by_result"].values()) == 6000
    # A newer run's call without them is of a provider without a cache: its input is new
    report = Report()
    report.add_runs([_run_with({**_used(70_000, None, 100, 0.0), "at": 5.0})])
    assert report.no_cache_data == 0 and report.to_dict()["spend"]["edits"]["new_input_tokens"] == 35_000
    assert "before 0.42" not in report.summary()


def test_new_input_is_counted_by_the_tool_whose_result_the_call_carried():
    calls = [{"name": "read_file"}, {"name": "edit_file"}, {"name": "run_tests"}, {"name": "todo_write"}]
    turns = [{**_used(1000, 0, 10, 0.0), "calls": [0]},             # the request
             {**_used(9000, 1000, 10, 0.0), "calls": [1]},          # the file it read
             {**_used(0, 0, 0, 0.0), "calls": [2]},                 # carries on the call before (through Claude Code)
             {"input_tokens": None, "calls": []},                   # failed: the next one carries the results
             {**_used(9600, 9000, 10, 0.0), "calls": []},           # the edit's result and the tests'
             {**_used(9650, 9600, 10, 0.0), "calls": [3]}]          # a message, after an answer
    report = Report()
    report.add_runs([{"trace": [{"tool_calls": calls, "turns": turns}]}])
    data, text = report.to_dict(), report.summary()
    assert data["new_input_by_result"] == {
        "navigation": {"calls": 1, "new_input_tokens": 8000}, "first call of a step": {"calls": 1, "new_input_tokens": 1000},
        "edits": {"calls": 0.5, "new_input_tokens": 300}, "verification": {"calls": 0.5, "new_input_tokens": 300},
        "no tool result": {"calls": 1, "new_input_tokens": 50}}
    # The view by the tool the call used is as it was
    assert data["spend"]["edits"]["new_input_tokens"] == 8000
    assert "  navigation                  82.9%       8.0k       1" in text.split("Where the new input came from")[1]


def test_a_run_that_holds_over_a_quarter_of_the_new_tokens_is_named():
    def run(name, tokens):
        return {"id": name, "started": time.mktime((2026, 12, 22, 18, 13, 0, 0, 0, -1)), **_run_with(_used(tokens, 0, 0, 0.0))}

    report = Report()
    report.add_runs([run("a", 100), run("big", 300), run("b", 100), run("c", 100)])
    assert report.to_dict()["dominant_run"] == {"id": "big", "share": 0.5, "date": "2026-12-22"}
    assert "One run holds 50% of the new input and output: big (2026-12-22)" in report.summary()
    report = Report()
    report.add_runs([run(name, 100) for name in "abcd"])       # a quarter each
    assert report.to_dict()["dominant_run"] is None and "One run holds" not in report.summary()


def test_cache_misses_are_explained_by_a_gap_a_changed_prompt_a_fallback_or_compaction():
    def turn(prompt, cached, at, key="k1", **more):
        return {"input_tokens": prompt, "cached_input_tokens": cached, "at": at, "elapsed": 5, "prompt": key, **more}

    step = {"model": "claude-x", "tool_calls": [], "turns": [
        turn(10_000, 0, 0), turn(12_000, 10_000, 10),
        turn(13_000, 0, 10 + 5 + 400),                          # a test run of almost 7 minutes before it
        turn(14_000, 13_000, 430), turn(15_000, 0, 440, key="k2"),   # a tool was loaded
        turn(16_000, 15_000, 450), turn(17_000, 0, 460, served_by="claude-y"),
        turn(18_000, 17_000, 470), turn(6_000, 0, 480),         # compaction
        turn(7_000, 6_000, 490), turn(8_000, 0, 500),           # nothing explains it
        {"input_tokens": 9_000, "cached_input_tokens": 0},       # an older run's turn
    ]}
    report = Report()
    report.add_runs([{"trace": [step]}])
    assert report.cache["claude-x"][0] == sum(t["input_tokens"] for t in step["turns"])
    assert {cause: n for cause, (n, _) in report.cache_misses.items()} == {
        "the cache expired (a gap over 5 minutes)": 1, "the tools or system prompt changed": 1,
        "another model answered (a fallback)": 1, "the history was rewritten (compaction)": 1, "unexplained": 1,
        "unknown (a run from before 0.42)": 1}
    assert "Prompt cache" in report.summary()
    # A model that never reads its cache (a local server) is left out
    report = Report()
    report.add_runs([{"trace": [{"model": "local", "turns": [turn(1000, 0, 0), turn(2000, 0, 10)]}]}])
    assert report.cache == {} and report.cache_misses == {}


def test_a_reply_recorded_as_several_turns_counts_once_in_the_prompt_cache():
    def turn(prompt, cached, output, at):
        return {"input_tokens": prompt, "cached_input_tokens": cached, "cache_write_tokens": 0, "output_tokens": output,
                "at": at, "elapsed": 1, "prompt": "k"}
    # Before 0.63 each tool call of a Claude Code reply repeated the reply's usage; since, the later ones have none of it
    old = [turn(10_000, 0, 8, 0), turn(10_000, 0, 8, 5), turn(12_000, 10_000, 8, 10), turn(12_000, 10_000, 8, 15)]
    new = [turn(10_000, 0, 8, 0), turn(0, 0, 0, 5), turn(12_000, 10_000, 8, 10), turn(0, 0, 4, 15)]
    for turns in (old, new):
        report = Report()
        report.add_runs([{"trace": [{"model": "claude-x", "turns": turns}]}])
        assert report.cache == {"claude-x": [22_000, 10_000]} and report.cache_misses == {}


def test_where_the_time_went_counts_model_calls_tool_kinds_and_waiting_for_the_person():
    step = {"turns": [{"elapsed": 4.0}, {"elapsed": 6.0}], "tool_calls": [
        {"name": "run_command", "arguments": {"command": "pytest -q"}, "elapsed": 300.0, "waited": 60.0},
        {"name": "read_file", "arguments": {"path": "a.py"}, "elapsed": 0.5, "waited": 0.0}]}
    report = Report()
    report.add_runs([{"trace": [step]}])
    assert report.seconds == {"model calls": 10.0, "waiting for the person": 60.0, "verification": 240.0,
                              "navigation": 0.5}
    assert "Where the time went" in report.summary()
    # Runs from before tool calls were timed add nothing
    report = Report()
    report.add_runs([{"trace": [{"turns": [{"elapsed": 4.0}], "tool_calls": [{"name": "read_file"}]}]}])
    assert report.seconds == {}


def test_how_long_requests_took_to_start_is_shown_by_route():
    def run(route, first, own, worktree, **more):
        steps = [{"step": "rules", "output": "{}"}, {"step": "triage", "turns": [{"at": 1000 + first}]},
                 {"step": "route", "output": json.dumps({"route": route})},
                 {"step": route, "turns": [{"at": 1000 + own}, {"at": 1000 + own + 30}]}]
        return {"started": 1000.0, "worktree_seconds": {"total": worktree, "tidy": 0.1, "snapshot": 0.05},
                "trace": [{"node": "chat@flow", "steps": [{"step": "coding", "trace": steps}]}], **more}

    report = Report()
    report.add_runs([run("ask", 0.5, 2.0, 0.4), run("ask", 0.7, 3.0, 0.6), run("ask", 9.0, 20.0, 0.5),
                     run("quick", 1.0, 4.0, 0.25),
                     run("ask", 5.0, 5.0, 5.0, worktree_seconds=None),   # from before the worktree was timed
                     {"started": 1000.0, "worktree_seconds": {"total": 1.0}, "trace": [{"step": "x", "turns": []}]}])
    startup = report.to_dict()["startup"]
    assert startup["ask"] == {"runs": 3, "first_model_call": 0.7, "route_agent": 3.0, "worktree": 0.5, "tidy": 0.1,
                              "snapshot": 0.05}
    assert startup["quick"]["runs"] == 1 and startup["quick"]["route_agent"] == 4.0
    assert "How long requests took to start, by route" in report.summary()

    # Runs that tidied in the background didn't time it: they don't count as 0 s of it
    untimed = {"worktree_seconds": {"total": 0.2, "snapshot": 0.05}}
    report.add_runs([run("ask", 0.7, 3.0, 0.2, **untimed) for _ in range(5)] + [run("task", 1.0, 2.0, 0.2, **untimed)])
    startup = report.to_dict()["startup"]
    assert startup["ask"]["runs"] == 8 and startup["ask"]["tidy"] == 0.1 and startup["ask"]["worktree"] == 0.2
    assert "tidy" not in startup["task"]
    [task] = [line.split() for line in report.summary().splitlines() if line.startswith("  task ")]
    assert task == ["task", "1", "1.00", "2.00", "0.20", "-", "0.05"]


def test_a_tool_calls_time_and_its_wait_for_the_person_are_recorded():
    from modulus.core.resources.agent import Agent
    from modulus.core.resources.human import ask_user, asking
    from modulus.core.resources.tool import Function
    from tests.fakes import ScriptedLLM, tool_call

    def approve() -> str:
        """Ask."""
        return ask_user("Go?", ["yes", "no"])

    def slow_yes(question, choices):
        time.sleep(0.2)
        return "yes"
    agent = Agent("a", ScriptedLLM(tool_call("approve"), "done"), tools={"approve": Function("approve", approve)})
    with asking(slow_yes):
        assert agent.message("go") == "done"
    [record] = agent.last_tool_calls
    assert record.waited is not None and record.waited >= 0.2 and record.elapsed >= record.waited


def test_a_flows_trace_has_the_time_of_each_tool_call_and_the_conversation_doesnt():
    from modulus.core.models import FlowConfig, StepConfig
    from modulus.core.resources.agent import Agent
    from modulus.core.resources.flow import Flow
    from modulus.core.resources.human import ask_user, asking
    from modulus.core.resources.tool import Function
    from tests.fakes import ScriptedLLM, tool_call

    def read_file() -> str:
        """Read, once the person agrees."""
        time.sleep(0.05)
        return ask_user("Go?", ["yes", "no"])

    def slow_yes(question, choices):
        time.sleep(0.2)
        return "yes"
    agent = Agent("a", ScriptedLLM(tool_call("read_file"), "done"), tools={"read_file": Function("read_file", read_file)})
    with asking(slow_yes):
        result = Flow(FlowConfig("f", steps={"a": StepConfig("a", "a")}), {"a": agent}).run("go")
    report = Report()
    report.add_runs([json.loads(json.dumps({"trace": [{"node": "chat@f", "steps": result.trace}]}))])
    assert report.seconds["waiting for the person"] >= 0.2 and report.seconds["navigation"] >= 0.04
    assert "Where the time went" in report.summary()
    # What conversation memory keeps, which models are sent, is as it was
    assert set(agent.last_tool_calls[0].to_dict()) == {"name", "arguments", "result", "is_error"}


def test_nested_helper_calls_are_counted():
    report = Report()
    report.add_tools([{"name": "delegate", "arguments": {}, "result": "ok",
                       "calls": [_command("sleep 30"), _command("nohup y &")]}])
    assert report.tools["run_command"] == 2 and report.patterns["sleep"] == 1


def test_sessions_are_found_and_filtered(tmp_path):
    old = time.time() - 30 * 86400
    _write_session(tmp_path, "aaaa1111", [[_command("nohup x &")]], at=old)
    _write_session(tmp_path, "bbbb2222", [[_command("ls | tail")], [_command("sleep 5")]])
    assert {s.session_id for s in load_sessions(tmp_path)} == {"aaaa1111", "bbbb2222"}
    assert [s.session_id for s in load_sessions(tmp_path, since_days=7)] == ["bbbb2222"]
    assert [s.session_id for s in load_sessions(tmp_path, session="aaaa")] == ["aaaa1111"]
    # A broken file is skipped, not fatal
    (tmp_path / ".modulus/memory/conversations/code/session/broken-x.json").write_text("{")
    assert len(load_sessions(tmp_path)) == 2


def test_the_command_prints_a_summary_and_json(tmp_path, monkeypatch):
    _write_session(tmp_path, "cccc3333", [[_command("nohup x &"), _command("pytest | tail -3")]])
    (tmp_path / "modulus.toml").write_text("[vars]\n")
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["insights", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["sessions"] == 1 and data["patterns"]["nohup"] == 1
    text = CliRunner().invoke(app, ["insights"])
    assert text.exit_code == 0 and "nohup" in text.output and "1 session" in text.output


def test_navigation_is_compared_over_two_ranges_of_days(project):
    def calls(**counts):
        return [{"name": name, "arguments": {}, "result": "ok"} for name, n in counts.items() for _ in range(n)]

    day = 86400
    # Enough other tools that the rarely used ones aren't among the most called
    others = {f"tool{i}": 5 for i in range(12)}
    for name, days, counts in [("before", 10, {"read_file": 4, "definition": 1}), ("after", 2, {"definition": 3})]:
        _write_session(project, name, [calls(**counts, **others)], at=time.time() - days * day)
        folder = project / ".modulus" / "runs" / "code"
        folder.mkdir(parents=True, exist_ok=True)
        step = {"tool_calls": [{"name": "read_file", "arguments": {}}],
                "turns": [{"calls": [0], "cost": float(days)}]}
        (folder / f"{name}.json").write_text(json.dumps({"updated": time.time() - days * day, "trace": [step]}))
    before, after = _insights("--since", "14", "--until", "7"), _insights("--since", "7")
    assert "Navigation: read_file 4, definition 1, list_files 0, outline 0, references 0" in before
    assert "Navigation: definition 3, list_files 0" in after
    assert "(1 runs, $10.00" in before and "(1 runs, $2.00" in after
    assert json.loads(_insights("--json", "--until", "7"))["tools"]["read_file"] == 4


def _decision(classifier=None, person=None, outcome="allowed", session="s1", at=None, **more) -> str:
    return json.dumps({"at": time.time() if at is None else at, "session": session, "workspace": "project",
                       "kind": "command", "action": "make\u2028x", "keys": ["make"], "mode": "auto", "hard_limit": False,
                       "classifier": {"answer": classifier, "reason": "r"} if classifier else None,
                       "person": person, "outcome": outcome, **more}, ensure_ascii=False)


def _log_decisions(*lines: str) -> None:
    file = home() / ".modulus" / "approvals.jsonl"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")


def _insights(*args: str):
    result = CliRunner().invoke(app, ["insights", *args])
    assert result.exit_code == 0, result.output
    return result.output


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "modulus.toml").write_text("[vars]\n")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_approvals_are_counted_with_how_often_the_classifier_and_the_person_agreed(project):
    _write_session(project, "s1", [[_command("ls")]])
    _log_decisions(
        _decision("allow"), _decision("allow"), _decision("allow", session="s2"),
        _decision("ask", "no", "declined"), _decision("ask", "other", "declined"),              # agreed
        _decision("ask", "yes"), _decision("ask", "yes, for this session"), _decision("ask", "yes, always"),
        _decision("none", "yes"),                                                                # no usable answer
        _decision(None, "yes", hard_limit=True, session="s2"), _decision(None, "no", "declined", session=None),
        _decision("ask", None, "declined", session="s3"),                                        # no one to ask
        _decision("ask", None, "waiting"),                                                       # logged again later
        "{broken", "[]", '{"at": "yesterday", "outcome": "allowed"}', "")
    approvals = json.loads(_insights("--json"))["approvals"]
    assert approvals == {"decisions": 12, "classifier_allowed": 3, "classifier_allowed_unattended": 0,
                         "classifier_no_answer": 1, "asked_person": 8,
                         "hard_limits": 1, "person_other": 1, "both_answered": 5, "agreed": 2, "waiting": 1,
                         "pending": 0, "pending_unanswered": 0, "scope_allowed": 0,
                         "rule_allowed": 0, "mode_allowed": 0, "avoided": 0, "sent_another_way": 0,
                         "avoided_again": 0, "agreement": 0.4, "sessions": 3, "questions_per_session": 2.33, "suggested_rules": []}
    text = _insights()
    assert "12 decisions: the classifier allowed 3 without asking, 8 reached the person (1 of them hard limits)" in text
    assert "they agreed on 2 of 5 (40%" in text and "2.33 questions per session, over 3 sessions" in text
    assert "1 session, 1 requests" in text


def test_approvals_follow_the_since_and_session_filters(project):
    old = time.time() - 30 * 86400
    _log_decisions(_decision("allow", at=old), _decision("ask", "no", "declined", session="abc123"), _decision("allow"))
    def count(*args):
        return json.loads(_insights("--json", *args))["approvals"]["decisions"]
    assert (count(), count("--since", "7"), count("--session", "abc"), count("--session", "zzz")) == (3, 2, 1, 0)
    # The log is the person's, so it's shown in a project without saved sessions too
    assert "No saved sessions here" in _insights() and "3 decisions" in _insights()


def test_what_a_rule_or_the_mode_let_through_is_counted_from_all_the_logs(project):
    old = time.time() - 30 * 86400
    # Before it had files of its own, it was among the decisions
    _log_decisions(_decision("allow"), _decision(by="rule"))
    folder = home() / ".modulus"
    (folder / "allowed.1.jsonl").write_text(f"{_decision(by='rule', at=old)}\n{_decision(by='mode', at=old)}\n")
    (folder / "allowed.jsonl").write_text(f"{_decision(by='mode')}\n{_decision(by='mode', session='abc')}\n")

    def count(*args):
        found = json.loads(_insights("--json", *args))["approvals"]
        return found["decisions"], found["rule_allowed"], found["mode_allowed"]
    assert [count(), count("--since", "7"), count("--until", "7"), count("--session", "abc")] == [
        (1, 2, 3), (1, 1, 2), (0, 1, 1), (0, 0, 1)]


def test_no_decisions_say_nothing_about_approvals(project):
    _write_session(project, "s1", [[_command("ls")]])
    assert "Approvals" not in _insights()                       # no log
    _log_decisions()
    assert "Approvals" not in _insights()
    empty = json.loads(_insights("--json"))["approvals"]
    assert empty["decisions"] == 0 and empty["agreement"] is None and empty["questions_per_session"] is None


def test_insights_reads_the_log_the_code_agent_writes(project):
    from modulus.cli.commands.init import HOME_TEMPLATE
    from modulus.core.build import load_function
    from modulus.core.resources.human import asking

    load_function(f"{HOME_TEMPLATE}/functions/code.permit")
    from code_tools import permissions
    with asking(lambda question, choices: "no"):
        assert permissions.permit(permissions.Action("command", "Run it?", command="git reset --hard", danger="x"))
    approvals = json.loads(_insights("--json"))["approvals"]
    assert approvals["asked_person"] == approvals["hard_limits"] == 1


def test_every_pattern_has_a_hint():
    for name, (_, hint) in PATTERNS.items():
        assert hint, name


def test_commands_helpers_ran_are_saved_with_the_turn_and_counted(tmp_path):
    from modulus.core.insights import Report
    from modulus.core.resources.memory.memory import Turn

    turn = Turn("rename it", "done", tools=[{"name": "delegate", "arguments": {"task": "rename"},
                                              "result": "renamed", "is_error": False}], at=1.0,
                helpers=[{"agent": "code_worker", "tool": "delegate",
                          "calls": [{"name": "run_command", "arguments": {"command": "sleep 30 && ls"},
                                     "result": "exit code 0", "is_error": False}]}])
    saved = turn.to_dict()
    assert saved["helpers"][0]["calls"][0]["arguments"]["command"] == "sleep 30 && ls"
    report = Report()
    report.add_turns([saved])
    assert report.commands == 1 and report.patterns["sleep"] == 1
    # A turn without helpers is saved as before
    assert "helpers" not in Turn("hi", "hello").to_dict()


def test_an_agent_saves_what_its_helpers_did(tmp_path):
    from modulus.core.resources.agent import Agent, AgentTool
    from modulus.core.resources.memory.conversation import LocalConversationMemory
    from modulus.core.resources.tool import Function
    from tests.fakes import ScriptedLLM, tool_call

    def run_command(command: str) -> str:
        return "exit code 0"

    worker = Agent("worker", ScriptedLLM(tool_call("run_command", command="nohup make &"), "built"),
                   tools={"run_command": Function("run_command", run_command)})
    helper = AgentTool("delegate", "worker")
    helper.agent = worker
    memory = LocalConversationMemory("chat")
    lead = Agent("lead", ScriptedLLM(tool_call("delegate", task="build it"), "done"), tools={"delegate": helper},
                 memories=[memory])
    lead.message("build", session_id="s")
    [turn] = memory.turns("s", "lead") if hasattr(memory, "turns") else memory.history("s", "lead")
    assert turn.helpers and turn.helpers[0]["agent"] == "worker"
    assert turn.helpers[0]["calls"][0]["arguments"]["command"] == "nohup make &"
    # The lead's own history holds only its own call
    assert [t["name"] for t in turn.tools] == ["delegate"]
