# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The stall watchdog: a hung model, tool or flow node is ended, and a long tool that keeps producing output isn't."""
import sys
import threading
import time

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function
from modulus.core.models.flow import FlowConfig, StepConfig
from modulus.core.project import load_project
from modulus.core.resources.agent import Agent, StallError, StallWatchdog
from modulus.core.resources.flow import Flow, FlowError
from modulus.core.resources.llm import LLM, LLMResponse, ToolCall
from modulus.core.resources.tool import Function
from tests.support.fakes import ScriptedLLM, tool_call
from tests.support.projects import node_functions


class _StreamingLLM(LLM):
    """LLM that streams deltas at a controlled pace, optionally stalling mid-stream."""

    def __init__(self, chunks, interval: float, stall_event: threading.Event = None):
        self._chunks = chunks
        self._interval = interval
        self._stall_event = stall_event

    def get_model(self) -> str:
        return "streaming-llm"

    def chat(self, messages, system=None, tools=None, on_delta=None, timeout=None, cancel=None):
        text = []
        for chunk in self._chunks:
            time.sleep(self._interval)
            if on_delta:
                on_delta("text", chunk)
            text.append(chunk)
        if self._stall_event is not None:
            self._stall_event.wait(timeout=10.0)
        return LLMResponse(text="".join(text))


def test_watchdog_warns_then_aborts():
    warnings = []
    aborts = []
    aborted = threading.Event()

    def on_abort(phase, elapsed):
        aborts.append((phase, elapsed))
        aborted.set()

    with StallWatchdog(
        stall_timeout=0.05,
        stall_abort=0.12,
        on_warn=lambda phase, elapsed: warnings.append((phase, elapsed)),
        on_abort=on_abort,
        poll_interval=0.01,
    ) as wd:
        wd.touch("llm turn 1")
        assert aborted.wait(timeout=1.0)
        assert "llm turn 1" in (wd.stall_reason or "")

    assert len(warnings) == 1
    assert warnings[0][0] == "llm turn 1"
    assert len(aborts) == 1


def test_watchdog_touch_resets_timer():
    warnings = []
    aborts = []
    with StallWatchdog(
        stall_timeout=0.08,
        stall_abort=0.16,
        on_warn=lambda phase, elapsed: warnings.append(phase),
        on_abort=lambda phase, elapsed: aborts.append(phase),
        poll_interval=0.01,
    ) as wd:
        for _ in range(6):
            time.sleep(0.025)
            wd.touch("streaming")
        assert wd.stall_reason is None

    assert warnings == []
    assert aborts == []


def test_watchdog_pause_resume():
    warnings = []
    aborts = []
    with StallWatchdog(
        stall_timeout=0.04,
        stall_abort=0.08,
        on_warn=lambda phase, elapsed: warnings.append(phase),
        on_abort=lambda phase, elapsed: aborts.append(phase),
        poll_interval=0.01,
    ) as wd:
        wd.pause()
        time.sleep(0.12)
        assert wd.stall_reason is None
        wd.resume()
        assert wd.stall_reason is None

    assert warnings == []
    assert aborts == []


@pytest.mark.parametrize("where, phase", [
    ("model", "llm turn 1"), ("middle of a reply", "llm turn 1"), ("tool", "tool:hang"),
    ("summary", "compaction"), ("summary by compact_llm", "compaction"),
])
def test_a_hang_ends_the_request_and_the_warning_says_where(where, phase):
    release, events = threading.Event(), []

    def hang() -> str:
        """Blocks, whatever timeout and stop signal it was given."""
        release.wait(timeout=10.0)
        return "never"

    def echo(text: str) -> str:
        """Echoes text."""
        return text
    # Over compact_at each time: the third round clears the older results, the fourth has the work summed up
    long = [LLMResponse(text="", tool_calls=[ToolCall(str(i), "echo", {"text": "x" * 200})], input_tokens=1000, output_tokens=10)
            for i in range(6)]
    llm, settings = {
        "model": (ScriptedLLM(hang), {}),
        "middle of a reply": (_StreamingLLM(["hi"], interval=0.01, stall_event=release), {}),
        "tool": (ScriptedLLM(tool_call("hang")), {}),
        "summary": (ScriptedLLM(*long[:4], hang), {"compact_at": 500}),
        "summary by compact_llm": (ScriptedLLM(*long), {"compact_at": 500, "compact_llm": ScriptedLLM(hang)}),
    }[where]
    agent = Agent("a", llm, tools={"hang": Function("hang", hang), "echo": Function("echo", echo)}, stall_timeout=0.05, **settings)
    agent.on_event = events.append
    try:
        started = time.monotonic()
        with pytest.raises(StallError):
            agent.message("go")
        assert time.monotonic() - started < 1.0
    finally:
        release.set()
    warnings = [e["text"] for e in events if e.get("event") == "warning"]
    assert any("no progress" in text and f"stuck in {phase})" in text for text in warnings), warnings


def test_agent_streaming_resets_watchdog():
    events = []
    llm = _StreamingLLM(["a", "b", "c", "d", "e"], interval=0.02)
    agent = Agent("a", llm, stall_timeout=0.08)
    agent.on_event = events.append
    reply = agent.message("hello")
    assert reply == "abcde"
    assert not any(e.get("event") == "warning" for e in events)


def test_agent_tool_timeout_recovers():
    release = threading.Event()

    def hang() -> str:
        """Blocks forever."""
        release.wait(timeout=10.0)
        return "never"

    llm = ScriptedLLM(
        LLMResponse(text="", tool_calls=[ToolCall(id="1", name="hang", arguments={})]),
        LLMResponse(text="recovered after timeout"),
    )
    tool = Function("hang", hang)
    agent = Agent("a", llm, tools={"hang": tool}, tool_timeout=0.06)
    try:
        started = time.monotonic()
        reply = agent.message("run hang")
        assert time.monotonic() - started < 1.0
        assert reply == "recovered after timeout"
        # Verify the LLM saw the timeout error ToolResult
        second_call_messages = llm.messages[1]
        tool_results = [r for m in second_call_messages for r in (m.tool_results or [])]
        assert any("timed out" in r.content and r.is_error for r in tool_results)
    finally:
        release.set()


def test_a_stop_ends_a_node_that_has_a_time_limit():
    release, cancel = threading.Event(), threading.Event()

    def slow(text, settings, context):
        cancel.set()
        release.wait(timeout=10.0)
        return "done"
    flow = Flow(FlowConfig("f", steps={"slow": StepConfig("slow", type="slow", timeout=10.0)}), {}, node_functions(slow=slow))
    try:
        started = time.monotonic()
        with pytest.raises(FlowError) as exc:
            flow.run("hi", cancel=cancel)
        assert exc.value.stopped is True and time.monotonic() - started < 1.0
    finally:
        release.set()


def test_home_code_agents_have_stall_timeout():
    home_dir = HOME_TEMPLATE
    project = load_project(home_dir)
    code_agents = [name for name in project.agents if name.startswith("code")]
    assert code_agents
    for name in code_agents:
        cfg = project.agents[name]["agent"]
        stall_timeout = cfg.params.get("stall_timeout")
        assert isinstance(stall_timeout, (int, float)) and stall_timeout > 0, (
            f"agents/{name}.toml should set a positive stall_timeout"
        )


class _HandClock:
    """The time module, with a monotonic clock that only moves by hand, and who read it."""

    def __init__(self):
        self.now = 1000.0
        self.readers: list[threading.Thread] = []

    def monotonic(self) -> float:
        self.readers.append(threading.current_thread())
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


class _CountedWaits:
    """A watchdog's stop event, counting how often it was waited on: once before each look."""

    def __init__(self, event: threading.Event):
        self._event = event
        self.waits = 0

    def wait(self, timeout=None) -> bool:
        self.waits += 1
        return self._event.wait(timeout)

    def __getattr__(self, name):
        return getattr(self._event, name)


def test_any_tool_calling_ask_user_pauses_watchdog_and_tool_timeout(monkeypatch):
    from modulus.core.resources import human
    from modulus.core.resources.agent import watchdog
    from modulus.core.resources.human import ask_user, asking

    clock, caller, seen, events = _HandClock(), threading.current_thread(), [], []
    monkeypatch.setattr(human, "time", clock)
    monkeypatch.setattr(watchdog, "time", clock)

    def approve_cmd(cmd: str) -> str:
        """Runs a command after asking the user for approval."""
        ans = ask_user(f"Run {cmd}?", ["yes", "no"])
        return f"approved:{ans}"

    llm = ScriptedLLM(
        LLMResponse(text="", tool_calls=[ToolCall(id="1", name="approve_cmd", arguments={"cmd": "rm -rf /tmp/x"})]),
        LLMResponse(text="done"),
    )
    agent = Agent(
        "a",
        llm,
        tools={"approve_cmd": Function("approve_cmd", approve_cmd)},
        stall_timeout=0.05,
        tool_timeout=0.05,
    )
    agent.on_event = events.append

    def slow_asker(question, choices):
        looks = agent._watchdog._stop = _CountedWaits(agent._watchdog._stop)

        def both_look():
            """
            Each limit looks at the clock as it is now, from start to end: the second look began after the first.
            A paused clock is read twice for one look.
            """
            waits, reads, deadline = looks.waits, clock.readers.count(caller), time.monotonic() + 30
            while looks.waits < waits + 2 or clock.readers.count(caller) < reads + 4:
                assert time.monotonic() < deadline, "a limit stopped looking"
                time.sleep(0.005)
        both_look()     # the tool's limit counts from its first look
        clock.now += 3600
        both_look()
        seen.append(question)
        return "yes"

    with asking(slow_asker):
        reply = agent.message("go")
    assert reply == "done"
    assert agent.last_tool_calls[0].result == "approved:yes" and seen
    assert not [e for e in events if e["event"] == "warning"]


def test_agent_fork_resets_watchdog_and_effective_cancel():
    agent = Agent("a", ScriptedLLM(), stall_timeout=1.0)
    agent._watchdog = StallWatchdog(1.0)
    agent._effective_cancel = threading.Event()
    twin = agent.fork()
    assert twin._watchdog is None
    assert twin._effective_cancel is None


def test_tool_timeout_non_positive_is_disabled():
    def brief_tool() -> str:
        """Sleeps briefly."""
        time.sleep(0.03)
        return "ok"

    for val in (0, -1):
        llm = ScriptedLLM(
            LLMResponse(text="", tool_calls=[ToolCall(id="1", name="brief_tool", arguments={})]),
            LLMResponse(text="done"),
        )
        agent = Agent("a", llm, tools={"brief_tool": Function("brief_tool", brief_tool)}, tool_timeout=val)
        assert agent.message("go") == "done"
        assert agent.last_tool_calls[0].result == "ok"


def test_subagent_touches_parent_watchdog_and_inherits_effective_cancel():
    from modulus.core.resources.agent.subagent import AgentTool

    class _SteppingLLM(LLM):
        def __init__(self, steps: int):
            self.steps = steps
            self.i = 0

        def get_model(self) -> str:
            return "stepping"

        def chat(self, messages, system=None, tools=None, on_delta=None, timeout=None, cancel=None):
            self.i += 1
            for _ in range(3):
                time.sleep(0.025)
                if on_delta:
                    on_delta("text", ".")
            return LLMResponse(text="sub-done")

    sub = Agent("sub", _SteppingLLM(1))
    parent_llm = ScriptedLLM(
        LLMResponse(text="", tool_calls=[ToolCall(id="1", name="delegate", arguments={"task": "work"})]),
        LLMResponse(text="all done"),
    )
    # Total sub-agent time ~0.075s > stall_timeout=0.05s, but deltas touch parent watchdog
    tool = AgentTool("delegate", "sub")
    tool.agent = sub
    parent = Agent("parent", parent_llm, tools={"delegate": tool}, stall_timeout=0.05)
    assert parent.message("go") == "all done"
    assert parent.last_tool_calls[0].result == "sub-done"


def test_verify_agent_rejects_invalid_stall_and_tool_timeout():
    from modulus.core.models.agent import AgentConfig
    from modulus.core.verify.agents import verify_agent

    agent_cfg = AgentConfig(
        name="a",
        llm="m",
        prompt="hi",
        params={"stall_timeout": 0, "tool_timeout": -5},
    )
    cfg = {"llm": {"m": object()}, "agent": agent_cfg}
    errors = list(verify_agent(agent_cfg, cfg))
    assert any("stall_timeout" in e for e in errors)
    assert any("tool_timeout" in e for e in errors)


def test_parent_stall_during_subagent_raises_stall_error_not_stopped():
    from modulus.core.resources.agent import Stopped
    from modulus.core.resources.agent.subagent import AgentTool

    class _CancelPollingLLM(LLM):
        def __init__(self):
            pass

        def get_model(self) -> str:
            return "cancel-polling"

        def chat(self, messages, system=None, tools=None, on_delta=None, timeout=None, cancel=None):
            # Poll cancel so effective_cancel from the parent's watchdog aborts the sub-agent
            # with Stopped() before the parent's next poll tick.
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if cancel is not None and cancel.is_set():
                    raise Stopped()
                time.sleep(0.005)
            return LLMResponse(text="too late")

    sub = Agent("sub", _CancelPollingLLM())
    parent_llm = ScriptedLLM(
        LLMResponse(text="", tool_calls=[ToolCall(id="1", name="delegate", arguments={"task": "hang"})]),
        LLMResponse(text="done"),
    )
    tool = AgentTool("delegate", "sub")
    tool.agent = sub
    parent = Agent("parent", parent_llm, tools={"delegate": tool}, stall_timeout=0.05)
    with pytest.raises(StallError):
        parent.message("go")


# --- Long tools that keep producing output ---
# A silent command is bounded by its own timeout, not the watchdog (it may wait on another host); any other tool that is
# silent past the limit still stalls. A full run of the code agent's run_tests was once aborted while pytest was printing.

# Each runs longer than 2 x stall_timeout (STALL), so only what the test is about keeps it alive; the limit is a
# second rather than less so a busy machine (tests in parallel) doesn't stall the watchdog's own thread past it
STALL = 1.0
TALKATIVE = (f'{sys.executable} -c "import time\nfor i in range(30):\n    print(\'test\', i, flush=True)\n'
             f'    time.sleep(0.1)"')
SILENT = f'{sys.executable} -c "import time; time.sleep(3.0)"'


def _agent(on_event=None):
    run_tests = load_function(f"{HOME_TEMPLATE}/functions/code.run_tests")
    agent = Agent("a", ScriptedLLM(tool_call("run_tests"), "done"),
                  tools={"run_tests": Function("run_tests", run_tests)}, stall_timeout=STALL)
    agent.on_event = on_event
    return agent


@pytest.mark.parametrize("watching", [False, True])
def test_a_tool_that_keeps_printing_is_not_a_stall(repo, monkeypatch, watching):
    monkeypatch.setenv("CODE_TEST_COMMAND", TALKATIVE)
    events = []
    agent = _agent(events.append if watching else None)
    # 3s of steady output, with stall_timeout = 1.0 (abort after 2s of silence)
    assert agent.message("run the tests") == "done"
    if watching:
        assert any(e.get("event") == "log" for e in events)


def test_a_silent_command_runs_to_the_end(repo, monkeypatch):
    monkeypatch.setenv("CODE_TEST_COMMAND", SILENT)
    assert _agent().message("run the tests") == "done"

