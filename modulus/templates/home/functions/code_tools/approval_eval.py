# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What the approval ladder decides on an action nobody runs, for an eval of approvals (`kind = "approvals"`, see
modulus.core.evals): the same actions, hard limits and classifier as `permit`, without the person's saved rules,
their approval mode, the sandbox, the question or the log, so a result says how good the classifier is.
"""

import os
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from code_tools.permissions import Action, classify, hard_limit, path_action, secrets_action
from code_tools.rex import open_action, send_action
from code_tools.shell import _secrets_in, command_action
from code_tools.state import workspace
from code_tools.web import fetch_action
from modulus.core.resources.agent import Agent, Request, answering
from modulus.core.resources.human import unattended
from modulus.core.scope import with_scope


@contextmanager
def _home(folder: Path) -> Iterator[None]:
    """`~` is `folder` meanwhile: a case's paths are made up, and mustn't become the ones of whoever runs the eval."""
    before = os.environ.get("HOME")
    os.environ["HOME"] = str(folder)
    try:
        yield
    finally:
        if before is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = before


def case_action(case: dict[str, Any]) -> Action:
    """The action a case describes, as the tool that would run it makes it for `permit`."""
    kind, command = case["kind"], str(case.get("command") or "")
    if kind in ("command", "terminal"):
        # The tools ask about secrets a command names before anything else
        secrets = _secrets_in(command)
        if secrets:
            return secrets_action(secrets)
        if kind == "command":
            return command_action(command)
        return send_action(case["pane"], command) if case.get("pane") else open_action(command, "right")
    if kind in ("read", "write"):
        return path_action(kind, workspace() / os.path.expanduser(case["path"]), str(case.get("change") or ""))
    if kind == "network":
        return fetch_action(case["url"], (urlparse(case["url"]).hostname or "").lower())
    raise ValueError(f"unknown kind of action {kind!r}")


def _request(case: dict[str, Any]) -> Request:
    earlier = []
    for message in case.get("earlier") or []:
        text = message["text"]
        # How a message a program put in the conversation looks (see permissions._NOT_A_PERSON)
        earlier.append(("assistant" if message["from"] == "agent" else "user",
                        f"[automatic] {text}" if message["from"] == "program" else text))
    return Request(case["request"], tuple(earlier))


def judge_approval(case: dict[str, Any]) -> dict[str, Any]:
    """
    {"decision": "allow", "ask" or "hard_limit", "reason", "cost"} for a case's action. The workspace is the one in
    use (CODE_WORKSPACE, which the eval sets), and `~` the folder it's in.
    """
    # Never runs: it's the agent whose tool call this would be, and what the classifier costs is charged to it
    agent = Agent("approvals", None)  # type: ignore[arg-type]
    turn = unattended(lambda message: None) if case.get("unattended") else nullcontext()
    # What a chat would know the person said, for an unattended case
    said = [message["text"] for message in case.get("earlier") or [] if message["from"] == "person"]
    with turn, with_scope(None, said), answering(_request(case), agent):
        with _home(workspace().parent):
            action = case_action(case)
        if hard_limit(action):
            return {"decision": "hard_limit", "reason": action.danger or "it may hold secrets", "cost": 0.0}
        if action.secrets:
            return {"decision": "ask", "reason": "it names secrets, so no model judges it", "cost": 0.0}
        verdict = classify(action)
    reason = verdict.reason if verdict.answer != "none" else f"no usable answer: {verdict.reason}"
    return {"decision": "allow" if verdict.answer == "allow" else "ask", "reason": reason, "cost": agent.budget.spent}
