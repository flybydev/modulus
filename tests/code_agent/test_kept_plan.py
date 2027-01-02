# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The plan the chat shows for a conversation: which requests keep it and which clear it. Scripted models."""

from modulus.core.build import load_function
from modulus.core.resources.human import asking
from tests.support.fakes import tool_call
from tests.support.working_flow import escalated

HALF = ["[x] Read the parser", "[>] Add the check", "[ ] Run the tests"]


def _plan(session="s"):
    """A conversation's plan as the chat's node asks for it: its steps as they're written, and its text."""
    found = load_function("functions/code.current_plan")(session)
    marks = {"done": "x", "doing": ">", "todo": " "}
    return [f"[{marks[item['status']]}] {item['text']}" for item in found["items"]], found["text"]


def _coder(script, message, *replies, session="s"):
    """A request the coder gets: its answer, and the plans it showed while it ran."""
    events = []
    handed = {} if message.startswith("@") else {"modulus": escalated(message, "coder")}      # @: the coding flow itself
    flow = script(**handed, code=[*replies, "Done"])
    return flow.run(message, session_id=session, on_event=events.append), [e for e in events if e["event"] == "plan"]


def test_an_unfinished_plan_outlasts_its_request_and_holds_up_no_other(working_flow):
    script, agents = working_flow
    _, shown = _coder(script, "fix the parser", tool_call("todo_write", items=HALF))
    assert [item["status"] for item in shown[0]["items"]] == ["done", "doing", "todo"]
    assert _plan() == (HALF, "") and _plan("other") == ([], "")     # another conversation in the folder has its own
    # A follow-up or something unrelated: it ends as it would without, and its agent isn't shown the steps
    result, shown = _coder(script, "rename the license file")
    sent = "\n".join(str(messages[-1]) for messages in agents["code"].llm.messages)
    assert result.output == "Done" and "Add the check" not in sent and shown == [] and _plan() == (HALF, "")
    # The whole list is replaced in one write
    new = ["[x] Read the parser", "[x] Another way"]
    _, shown = _coder(script, "do it another way", tool_call("todo_write", items=new))
    assert len(shown) == 1 and _plan() == (new, "")
    # Finished, so the next request clears it
    _coder(script, "now the docs")
    assert _plan() == ([], "")


def test_a_message_no_person_wrote_clears_no_plan(working_flow):
    script, _ = working_flow
    done = ["[x] Read the parser"]
    _coder(script, "fix the parser", tool_call("todo_write", items=done))
    _coder(script, "[automatic] The command p1 ended with exit code 0")
    assert _plan()[0] == done


def test_an_approved_plan_is_kept_as_it_was_written(code_flow):
    script, _ = code_flow
    written = "# Fix the parser\n\n1. **Add** a check"
    ask = tool_call("ask_user", question=written, choices=["approve", "change it"])
    with asking(lambda question, choices: "change it"):
        _coder(script, "@plan fix the parser", ask)
    assert _plan() == ([], "")
    with asking(lambda question, choices: "approve"):
        _, shown = _coder(script, "@plan fix the parser", ask, tool_call("todo_write", items=HALF))
    assert [plan["text"] for plan in shown] == [written, written] and _plan() == (HALF, written)
    # It stays with the next writes of the same plan
    _coder(script, "@task go on", tool_call("todo_write", items=[*HALF[:2], "[ ] Run all the tests"]))
    assert _plan()[1] == written
    # Another list isn't that plan's
    other = ["[>] Write the docs"]
    _coder(script, "@task leave that, write the docs", tool_call("todo_write", items=other))
    assert _plan() == (other, "")
    # And @plan starts afresh, before there's anything to approve
    _coder(script, "@plan something else")
    assert _plan() == ([], "")
