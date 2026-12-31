# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The classifier's answer `avoid`: the agent looks for another way, and a second try of the same action asks the person."""

import json
import threading

import pytest
from code_tools.approvals import decision_log, permissions, rule_commands
from code_tools.shell.approval import command_action

from modulus.core.insights import Report, error_cause, load_decisions
from modulus.core.resources.agent import AgentTool
from modulus.core.resources.human import Waiting, asking, unattended, waiting
from modulus.core.resources.inbox import TaskInbox, with_inbox
from tests.support.approvals import Person, agent_with_shell, decisions, mode, says, write_rules
from tests.support.fakes import tool_call

AVOID = says("avoid", "use the project's own setting")
TOLD = "not done: the model that checks actions advises against this (use the project's own setting)"


def run(command):
    return tool_call("run_command", command=command)


def results(agent):
    """What the agent got for each of its tool calls, in order."""
    return [result.content for message in agent.llm.messages[-1] for result in message.tool_results]


@pytest.fixture
def nobody():
    return Person("no")


def made(repo):
    return sorted(p.name for p in repo.glob("made*"))


def test_the_second_try_of_the_same_command_asks_the_person_and_no_model(repo, classifier):
    model, person, agent = classifier(AVOID), Person("yes"), agent_with_shell(run("touch made.txt"), run("touch made.txt"), "done")
    with asking(person):
        agent.message("go")
    first, second = results(agent)
    assert TOLD in first and "try exactly the same again" in first and "exit code 0" in second
    assert len(model.asked) == 1 and len(person.asked) == 1 and made(repo) == ["made.txt"]
    told, answered = decisions()
    assert (told["classifier"]["answer"], told["person"], told["outcome"], "again" in told) == ("avoid", None, "avoided", False)
    assert (answered["classifier"]["answer"], answered["person"], answered["outcome"], answered["again"]) == (
        "avoid", "yes", "allowed", True)


def test_a_no_to_the_second_try_holds(repo, classifier):
    classifier(AVOID)
    agent = agent_with_shell(run("touch made.txt"), run("touch made.txt"), "done")
    with asking(Person("no")):
        agent.message("go")
    assert "declined" in results(agent)[1] and made(repo) == []


def test_a_changed_command_is_judged_anew(repo, classifier, nobody):
    model, agent = classifier(AVOID, says("allow")), agent_with_shell(run("touch made.txt"), run("touch made2.txt"), "done")
    with asking(nobody):
        agent.message("go")
    assert len(model.asked) == 2 and nobody.asked == [] and made(repo) == ["made2.txt"]


def test_a_long_reason_reaches_the_agent_as_one_short_line(repo, classifier, nobody):
    classifier(says("avoid", "use\nanother " + "way " * 200))
    agent = agent_with_shell(run("touch made.txt"), "done")
    with asking(nobody):
        agent.message("go")
    told, = results(agent)
    assert "use another way" in told and "\n" not in told and len(told) < 400


@pytest.mark.parametrize("ends_the_row", ["allow", "ask"])
def test_after_three_in_a_row_the_person_is_asked_straight_away(repo, classifier, ends_the_row):
    person = Person("no")
    classifier(*[AVOID] * 4, says(ends_the_row), AVOID)
    agent = agent_with_shell(*[run(f"touch made{n}.txt") for n in range(6)], "done", max_iter=9)
    with asking(person):
        agent.message("go")
    assert [TOLD in r for r in results(agent)] == [True, True, True, False, False, True]
    assert "made3.txt" in person.asked[0][0] and len(person.asked) == (1 if ends_the_row == "allow" else 2)


def test_the_persons_answer_to_a_second_try_doesnt_end_the_row(repo, classifier):
    """Only the model's allow or ask does: until then the agent and the model still don't agree."""
    classifier(AVOID)
    names, person = ["made0", "made0", "made1", "made2", "made3", "made4"], Person("yes", "no", "no")
    agent = agent_with_shell(*[run(f"touch {name}.txt") for name in names], "done", max_iter=9)
    with asking(person):
        agent.message("go")
    assert [TOLD in r for r in results(agent)] == [True, False, True, True, False, False]
    assert [name for name in names if any(name in q for q, _ in person.asked)] == ["made0", "made0", "made3", "made4"]


def test_after_twenty_in_a_request_the_person_is_asked_straight_away(repo, classifier):
    # Never more than two in a row
    person, replies = Person("no"), [AVOID, AVOID, says("allow")] * 11
    classifier(*replies)
    agent = agent_with_shell(*[run(f"touch made{n}.txt") for n in range(32)], "done", max_iter=50)
    with asking(person):
        agent.message("go")
    assert sum(TOLD in r for r in results(agent)) == 20 and len(person.asked) == 2


def test_a_new_request_starts_from_zero(repo, classifier, nobody):
    model = classifier(AVOID)
    agent = agent_with_shell(run("touch made.txt"), "done", run("touch made.txt"), "done")
    with asking(nobody):
        agent.message("go")
        agent.message("go on")
    assert len(model.asked) == 2 and nobody.asked == []


def test_a_helpers_tries_arent_its_callers(repo, classifier, nobody):
    model = classifier(AVOID)
    delegate = AgentTool("delegate", "helper", "Hand on")
    delegate.agent = agent_with_shell(run("touch made.txt"), "done", name="helper")
    lead = agent_with_shell(run("touch made.txt"), tool_call("delegate", task="make it"), run("touch made.txt"), "done",
                  tools={**agent_with_shell().tools, "delegate": delegate})
    with asking(nobody):
        lead.message("go")
    # The helper's first try was judged, and the lead's second one was its own
    assert len(model.asked) == 2 and len(nobody.asked) == 1 and "declined" in results(lead)[-1]


def test_two_tasks_at_once_have_counts_of_their_own(repo, classifier):
    model, person = classifier(AVOID), Person("no")
    agents = [agent_with_shell(*[run(f"touch made{n}.txt") for n in range(3)], "done", name="code") for _ in range(2)]
    both = threading.Barrier(2)

    def work(agent):
        with asking(person):
            both.wait(10)
            agent.message("go")
    threads = [threading.Thread(target=work, args=(agent,)) for agent in agents]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert [[TOLD in r for r in results(agent)] for agent in agents] == [[True] * 3] * 2
    assert len(model.asked) == 6 and person.asked == []


def test_an_automatic_turn_keeps_the_second_try_for_the_person(repo, classifier):
    model, inbox = classifier(AVOID), TaskInbox(lambda text: None)
    agent = agent_with_shell(run("touch made.txt"), run("touch made.txt"), "done")
    with with_inbox(inbox), unattended():
        agent.message("[automatic] go")
    first, second = results(agent)
    assert TOLD in first and "The question is waiting for them" in second and len(model.asked) == 1
    question, = inbox.kept_questions()
    assert "touch made.txt" in question.question and made(repo) == []
    assert [(line["outcome"], line.get("again", False)) for line in decisions()] == [("avoided", False), ("pending", True)]


def test_with_no_one_to_ask_it_is_declined_at_once(repo, classifier):
    model, agent = classifier(AVOID), agent_with_shell(run("touch made.txt"), "done")
    agent.message("go")
    told, = results(agent)
    assert "needs a person's approval, and no one can" in told and "use the project's own setting" in told
    assert TOLD not in told and len(model.asked) == 1 and made(repo) == [] and decisions()[0]["outcome"] == "declined"


def test_where_an_answer_comes_later_it_is_a_question_at_once(repo, classifier):
    classifier(AVOID)
    # In an agent's run, where it would be remembered
    with waiting(lambda question, choices: "key"), pytest.raises(Waiting):
        agent_with_shell(run("touch made.txt"), "done").message("go")
    assert [line["outcome"] for line in decisions()] == ["waiting"]


@pytest.mark.parametrize("value", ["auto", "allow", "ask"])
def test_what_is_decided_before_the_model_never_becomes_an_avoid(repo, monkeypatch, classifier, value):
    mode(monkeypatch, value)
    write_rules('deny = ["touch *"]\n')
    (repo / ".env").write_text("TOKEN=abc\n")
    commands = ["touch made.txt", "git reset --hard", "cat .env", *(["mkdir made"] if value == "ask" else [])]
    model, person, agent = classifier(AVOID), Person("no"), agent_with_shell(*map(run, commands), "done")
    with asking(person):
        agent.message("go")
    denied, *asked = results(agent)
    assert "forbids this command" in denied and not any(TOLD in r for r in asked)
    assert model.asked == [] and len(person.asked) == len(commands) - 1


def test_in_allow_only_what_is_left_to_the_model_can_be_avoided(places, monkeypatch, classifier, nobody):
    mode(monkeypatch, "allow")
    model, outside = classifier(AVOID), places.me / "x.txt"
    agent = agent_with_shell(run("touch made.txt"), run(f"touch {outside}"), "done")
    with asking(nobody):
        agent.message("go")
    inside, out = results(agent)
    assert "exit code 0" in inside and TOLD in out and len(model.asked) == 1 and not outside.exists()


def test_an_avoid_is_no_decision_of_the_persons(repo, classifier):
    """It neither adds to what the person allowed nor counts as a no, for a suggested rule or the hint in a question."""
    from modulus.core.sessions.bus import with_session_context

    def allow_makes(session, n):
        classifier(says("ask"))
        with with_session_context(session, 1, str(repo)), asking(Person("yes")):
            for _ in range(n):
                assert permissions.permit(_touch()) is None
    allow_makes("a", 1)
    allow_makes("b", 1)
    classifier(AVOID)
    with asking(Person("no")):
        agent_with_shell(*[run(f"touch made{n}.txt") for n in range(3)], "done").message("go")
    assert [line["outcome"] for line in decisions()] == ["allowed"] * 2 + ["avoided"] * 3
    assert rule_commands.suggested() == [] and rule_commands.hint(_touch()) == ""
    allow_makes("b", 1)
    assert [(s.pattern, s.count) for s in rule_commands.suggested()] == [("touch", 3)]
    assert "allowed this 3 times" in rule_commands.hint(_touch())


def _touch():
    return command_action("touch made.txt")


def test_insights_counts_avoids_second_tries_and_shows_what_was_done_instead(repo, classifier):
    classifier(AVOID, AVOID, says("allow"))
    agent = agent_with_shell(run("touch made1.txt"), run("touch made1.txt"), run("touch made2.txt"), run("ls"),
                   run("cp /dev/null made2.txt"), "done")
    with asking(Person("no")):
        agent.message("go")
    calls = [{"name": "run_command", "arguments": {"command": command, "purpose": "x"}, "result": result} for command, result
             in zip(["touch made1.txt", "touch made1.txt", "touch made2.txt", "ls", "cp /dev/null made2.txt"], results(agent),
                    strict=True)]
    report = Report()
    report.add_turns([{"tools": calls}])
    report.add_decisions(load_decisions(decision_log.decisions_file()))
    found = report.to_dict()
    # The first was tried again, so nothing took its place; a look around isn't what the agent went on with
    assert found["went_another_way"] == 1
    assert found["workarounds"] == [{"avoided": "touch made2.txt", "then": "cp /dev/null made2.txt"}]
    counts = found["approvals"]
    assert (counts["avoided"], counts["avoided_again"], counts["both_answered"], counts["asked_person"]) == (2, 1, 0, 1)
    text = report.summary()
    assert ("2 times the classifier said to avoid an action: 2 times the agent was told to find another way, and 1 times it "
            "tried the same again") in text
    assert "touch made2.txt\n    -> cp /dev/null made2.txt" in text
    assert error_cause(results(agent)[0]) == "the classifier said to avoid it"


def test_insights_counts_an_avoid_that_became_a_question_or_was_declined(repo, classifier):
    classifier(AVOID)
    agent_with_shell(run("touch made.txt"), "done").message("go")    # nobody to ask: declined at once

    def counts():
        report = Report()
        report.add_decisions(load_decisions(decision_log.decisions_file()))
        assert "times the classifier said to avoid an action" in report.summary()
        found = report.to_dict()["approvals"]
        return found["avoided"], found["sent_another_way"], found["avoided_again"]
    assert counts() == (1, 0, 0)
    with asking(Person("no")):
        agent_with_shell(*[run(f"touch made{n}.txt") for n in range(4)], "done", max_iter=9).message("go")    # the 4th is asked
    assert counts() == (5, 3, 0)


@pytest.mark.parametrize("again, name", [(True, "avoided_again"), (False, "avoided")])
def test_insights_counts_a_question_that_waited_once(again, name):
    report = Report()
    line = {"at": 1.0, "classifier": {"answer": "avoid"}, "question": "q1", **({"again": True} if again else {})}
    report.add_decisions([{**line, "outcome": "pending", "person": None}, {**line, "outcome": "allowed", "person": "yes"}])
    counts = json.loads(json.dumps(report.to_dict()))["approvals"]
    assert counts[name] == 1 and counts["avoided"] + counts["avoided_again"] == 1
