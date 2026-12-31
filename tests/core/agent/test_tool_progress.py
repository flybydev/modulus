# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A long tool that keeps producing output is making progress: the stall watchdog must not abort it,
whether or not anyone is watching the agent's events. A command that is silent is bounded by its
own timeout, not the watchdog (it may wait on another host); any other tool silent past the limit still stalls. (The code agent's run_tests over a full suite took longer than 2 x stall_timeout and was
aborted mid-run, twice, while pytest was printing all along.)
"""
import sys
import threading

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function
from modulus.core.resources.agent import Agent
from modulus.core.resources.agent.watchdog import StallError
from modulus.core.resources.tool import Function
from tests.support.fakes import ScriptedLLM, tool_call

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


def test_a_silent_tool_still_stalls():
    hung = threading.Event()
    agent = Agent("a", ScriptedLLM(tool_call("hang"), "done"),
                  tools={"hang": Function("hang", lambda: hung.wait(5) and "")}, stall_timeout=0.3)
    with pytest.raises(StallError):
        agent.message("go")
    hung.set()
