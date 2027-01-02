# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What the person is always asked about: proposing a rule for it from the chat (`propose_ask_rule`), and what /permissions says
of their rules: the `ask` list, which `permit` enforces, and the `ask` sentences under `[auto]`, which only the classifier reads.
"""

import os
from typing import Annotated

from code_tools.approvals.actions import NO, OTHER_KEYS
from code_tools.approvals.auto_settings import person_setup
from code_tools.approvals.broad_rules import set_aside_rules
from code_tools.approvals.saved_rules import PERMISSIONS, ask_rules, permission_workspace, save_rule, unread_rules
from code_tools.shell.rules import named_by
from modulus.core.resources.human import PERSON, answerer, ask_user, only_the_person
from modulus.core.resources.tool import function

_HERE, _EVERYWHERE = "yes, in this workspace", "yes, in every project"


@function("Propose a rule that has the person asked each time before something (\"always ask me before X\"). They see it "
          "with what it catches and what it doesn't, and only their yes saves it. A rule is a pattern, enforced in every "
          "mode: a command with any arguments (`git push`, `scripts/deploy.sh`; `*` matches anything), `read: FOLDER`, "
          "`write: FOLDER` (the file tools), `web: SITE` or `message: session ID`. What no pattern can say (\"before "
          "anything risky\") isn't enforced by anything: tell the person it's guidance only, never that it's enforced")
def propose_ask_rule(pattern: Annotated[str, "The rule, as narrow as what they asked for"],
                     examples: Annotated[list[str] | None, "For a command: lines that do X, also in the other ways this "
                                         "project has (a script, a make target). Each is shown as caught or not"] = None) -> str:
    rule = " ".join(pattern.split())
    kind, _, rest = rule.partition(":")
    if kind in ("read", "write") and rest.strip():
        rule = f"{kind}: {permission_workspace() / os.path.expanduser(rest.strip())}"
        sees = "It's about the file tools. A command that reads or changes the folder isn't caught."
    elif rule.startswith(OTHER_KEYS):
        sees = "It's about the tools made for this. A command that does the same isn't caught."
    else:
        sees = ("It goes by the words of a command, alone or as a part of a longer one. The same action inside a script or "
                "program with another name isn't caught.")
        caught = [line for line in examples or [] if named_by(line, [rule])]
        if not caught:
            raise ValueError("the rule catches none of the examples, so nothing was proposed. Give lines it's meant for, and "
                             "a pattern with their words. If no pattern can say it, tell the person that it's guidance only")
        missed = [line for line in examples or [] if line not in caught]
        sees = "\n".join(["It asks about:", *(f"  {line}" for line in caught),
                          *(["It doesn't ask about:", *(f"  {line}" for line in missed)] if missed else []), sees])
    if rule in ask_rules():
        return f"There is such a rule already: ask = {rule!r}"
    with only_the_person():
        answer = ask_user(f"Always ask you before `{rule}`?\n\n{sees}", [_HERE, _EVERYWHERE, NO])
    if answer not in (_HERE, _EVERYWHERE) or answerer(answer) != PERSON:
        return f"Nothing was saved, so nothing is enforced. The answer: {answer}"
    file = save_rule(rule, everywhere=answer == _EVERYWHERE, which="ask")
    return f"Saved in {file}: ask = {rule!r}. Tell the person what it doesn't catch. {sees}"


def rules_note(_args: str = "") -> str:
    """What /permissions says about the rules, next to the mode, or ""."""
    said = []
    if unread := unread_rules():
        said.append(f"{unread}. Until then you're asked about everything that needs approval")
    if rules := ask_rules():
        said.append("\n  ".join([f"You're asked about these each time, whatever else allows them (ask in {PERMISSIONS}):", *rules]))
    if sentences := person_setup().get("person_setup", {}).get("ask"):
        said.append("\n  ".join(["Guidance only, which nothing enforces: the model that decides in auto mode reads these sentences "
                                 "(ask under [auto]). Only a pattern in the ask list above [auto] always asks:", *sentences]))
    return "\n".join([*said, *filter(None, [set_aside_rules()])])
