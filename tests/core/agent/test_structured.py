# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`output_schema`: a JSON Schema an agent's final answer must match (modulus.core.resources.agent.structured)."""

import json

import pytest

from modulus.core.models import FlowConfig, StepConfig
from modulus.core.resources.agent import Agent
from modulus.core.resources.agent.structured import StructuredOutputError, load_schema, parse_answer
from modulus.core.resources.flow import Flow
from tests.support.fakes import ScriptedLLM, tool_call

REVIEW = {"type": "object", "required": ["verdict", "problems"], "additionalProperties": False,
          "properties": {"verdict": {"type": "string", "enum": ["ok", "fix"]},
                         "problems": {"type": "array", "items": {"type": "string"}}}}


def test_a_matching_answer_becomes_its_json_text_wherever_it_was_in_the_reply():
    llm = ScriptedLLM('Here it is:\n```json\n{"verdict": "fix", "problems": ["a.py:3 divides by zero"]}\n```\nDone.')
    agent = Agent("review", llm, prompt="Review the change.", output_schema=REVIEW)
    answer = agent.message("review this")
    assert json.loads(answer) == {"verdict": "fix", "problems": ["a.py:3 divides by zero"]}
    # The schema is in the system prompt, after the agent's own
    assert llm.systems[0].startswith("Review the change.") and '"enum": [' in llm.systems[0]


def test_an_answer_that_doesnt_match_is_sent_back_with_what_is_wrong():
    llm = ScriptedLLM('{"verdict": "maybe", "problems": []}', '{"verdict": "ok", "problems": []}')
    agent = Agent("review", llm, output_schema=REVIEW)
    assert json.loads(agent.message("review")) == {"verdict": "ok", "problems": []}
    sent_back = llm.messages[1][-1].content
    assert "doesn't match the required output schema" in sent_back and "'maybe' is not one of" in sent_back
    assert any("doesn't match its output schema" in w for w in agent.last_warnings)


def test_an_answer_that_never_matches_fails_after_two_corrections():
    llm = ScriptedLLM("not json", '{"verdict": "ok"}', '["wrong"]')
    with pytest.raises(StructuredOutputError, match="after 2 corrections"):
        Agent("review", llm, output_schema=REVIEW).message("review")
    assert len(llm.messages) == 3


def test_tools_still_run_before_the_structured_answer():
    from modulus.core.resources.tool import Function

    llm = ScriptedLLM(tool_call("look"), '{"verdict": "ok", "problems": []}')
    agent = Agent("review", llm, tools={"look": Function("look", lambda: "fine")}, output_schema=REVIEW)
    assert json.loads(agent.message("review"))["verdict"] == "ok"
    assert agent.last_tool_calls[0].result == "fine"


def test_a_flow_node_sets_its_own_schema_and_the_next_step_reads_a_field(tmp_path):
    (tmp_path / "schemas").mkdir()
    (tmp_path / "schemas/review.json").write_text(json.dumps(REVIEW))
    review = Agent("review", ScriptedLLM('{"verdict": "fix", "problems": ["x"]}'))
    fixer = Agent("fixer", ScriptedLLM("fixed it"))
    flow = Flow(FlowConfig("f", steps={
        "review": StepConfig("review", "review", next=["fixer"],
                             params={"output_schema": "@file:schemas/review.json"}),
        "fixer": StepConfig("fixer", "fixer", params={"input": "Fix these: {from.review.problems}"}),
    }), {"review": review, "fixer": fixer}, root=tmp_path)
    result = flow.run("go")
    assert result.output == "fixed it"
    assert json.loads(result.trace[0]["output"]) == {"verdict": "fix", "problems": ["x"]}
    # The node's schema went to its copy of the agent, not the agent every node shares
    assert review.output_schema is None


def test_schemas_are_checked_when_loaded(tmp_path):
    assert load_schema(None) is None and load_schema(REVIEW) is REVIEW
    with pytest.raises(ValueError, match="should be a JSON Schema"):
        load_schema({"verdict": "string"})
    with pytest.raises(ValueError, match="can't read"):
        load_schema("@file:missing.json", tmp_path)
    (tmp_path / "bad.json").write_text("{nope")
    with pytest.raises(ValueError, match="isn't valid JSON"):
        load_schema("@file:bad.json", tmp_path)
    assert parse_answer("[1, 2]", {"type": "array", "items": {"type": "integer"}}) == ([1, 2], None)
    assert parse_answer("plain words", REVIEW)[1] == "the answer isn't JSON"
