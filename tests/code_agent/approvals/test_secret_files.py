# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Files that may hold secrets: who may let the file tools read one (code_tools/approvals/secret_files.py)."""
import pytest
from code_tools import state
from code_tools.approvals import saved_rules

from modulus.core.resources.human import QuestionWithdrawn, asking, question_info, unattended
from tests.support.approvals import SESSION, decisions, never_asked, write_rules
from tests.support.tool_parts import code

NAME = ".secrets/keys.py"
READS = {
    "read_file": lambda: code("read_file")(NAME),
    "search": lambda: code("search")("supersecret", path=NAME),
    "definition": lambda: code("definition")("api_key"),
    "definition of a use": lambda: code("definition")("api_key", path=NAME, line=1),
}


@pytest.fixture
def secret(repo):
    file = repo / NAME
    file.parent.mkdir()
    file.write_text("def api_key():\n    return 'supersecret'\n")
    return file


def test_only_the_person_may_let_a_file_tool_read_secrets(secret):
    """Not an agent that coordinates the session: answer_session refuses its yes to a question marked person_only."""
    asked = {}
    for name, read in READS.items():
        def person(question, choices, name=name):
            asked[name] = (NAME in question, choices, question_info().get("person_only"))
            return "no"
        with asking(person), pytest.raises(ValueError, match="may hold secrets, and reading it wasn't allowed"):
            read()
    assert asked == dict.fromkeys(READS, (True, ["yes", "no"], True))
    logged = [(line["outcome"], line["person"], line["hard_limit"]) for line in decisions()]
    assert logged == [("declined", "no", True)] * 4


def test_a_longer_yes_allows_one_read_of_secrets_and_no_other(secret):
    """The question offers only yes and no, but a person can type the words that other questions offer."""
    for said in (SESSION, "yes, always", "yes, always in this workspace", "yes, always in every project"):
        for read in ("read_file", "search", "definition"):
            asked = []

            def person(question, choices, said=said, asked=asked):
                asked.append(question_info().get("person_only"))
                return said if len(asked) == 1 else "no"
            with asking(person):
                assert "supersecret" in READS[read](), (said, read)
                with pytest.raises(ValueError, match="wasn't allowed"):
                    READS[read]()
            assert asked == [True, True], (said, read)
            assert not state.approved_keys and not saved_rules.user_rules_file().exists(), (said, read)


def test_a_deny_rule_for_a_folder_refuses_its_secrets_without_a_question(secret):
    write_rules(f'deny = ["read: {secret.parent}"]\n')
    for read in READS.values():
        with asking(never_asked), pytest.raises(ValueError, match="the permission rule deny = .* forbids this action"):
            read()


def test_secrets_stay_unread_when_nobody_answers(secret):
    """No rule or mode stands in for the person, nor does a question that waits for them."""
    write_rules(f'allow = ["read: {secret.parent}"]\n')

    def withdrawn(question, choices):
        raise QuestionWithdrawn("not needed")
    for read in READS.values():
        with pytest.raises(ValueError, match="wasn't allowed"):
            read()
        with unattended(), pytest.raises(ValueError, match="wasn't allowed"):
            read()
        with asking(withdrawn), pytest.raises(ValueError, match="withdrawn"):
            read()
