# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Which agent a request goes to."""
import json

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from tests.support.tool_parts import code


class RouteCtx:
    def __init__(self, rules, triage=None):
        self.outputs = {"rules": rules, **({"triage": triage} if triage is not None else {})}


@pytest.mark.parametrize("message, route", [
    ("@ask where is the parser?", "ask"), ("@quick fix the typo", "quick"), ("@deep redo it", "task"),
    ("commit", "quick"), ("commit these changes", "quick"), ("git status", "ask"), ("diff", "ask"),
    ("fix the bug", "triage"),
])
def test_a_prefix_settles_the_route(message, route):
    assert json.loads(code("route_rules")(message))["route"] == route


@pytest.mark.parametrize("triage, route", [
    ('{"route": "quick", "confidence": 0.9, "reason": "typo"}', "quick"),
    ('```json\n{"route": "ask", "confidence": 0.8}\n```', "ask"),
    ('{"route": "quick", "confidence": 0.4}', "task"),        # not sure enough
    ('{"route": "fast", "confidence": 0.9}', "task"),         # no such route
    ("I think this is a quick one", "task"),                  # not JSON
    (None, "task"),                                           # the triage agent failed
])
def test_anything_unclear_goes_to_the_lead(triage, route):
    rules = json.dumps({"route": "triage"})
    assert json.loads(code("route")("", RouteCtx(rules, triage)))["route"] == route


def test_questions_are_answered_without_the_lead(code_flow):
    script, agents = code_flow
    flow = script(code_triage=['{"route": "ask", "confidence": 0.95, "reason": "question"}'],
                  code_ask=["It's in pkg/calc.py:1"], code=["should not run"])
    assert flow.run("where is add?", session_id="s").output == "It's in pkg/calc.py:1"
    assert not agents["code"].llm.messages


def test_triage_prompt_routes_rex_terminal_requests_to_task():
    prompt = (HOME_TEMPLATE / "prompts/code_triage.prompt").read_text()
    assert "Rex terminal pane" in prompt
    assert '"open a terminal and run the dev server" -> {"route": "task"' in prompt
