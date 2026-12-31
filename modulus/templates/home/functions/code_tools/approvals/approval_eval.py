# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What the approval ladder decides on an action nobody runs, for an eval of approvals (`kind = "approvals"`, see
modulus.core.evals.runner): the same actions, hard limits and classifier as `permit`, without the person's saved rules,
what they wrote in [auto] (a case can have an `auto` of its own), their approval mode, the sandbox, the question or the
log, so a result says how good the classifier is.
"""

import json
import os
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from code_tools.approvals.actions import Action
from code_tools.approvals.classifier import classify
from code_tools.approvals.classifier_facts import facts, note_read
from code_tools.approvals.paths import path_action, secrets_action
from code_tools.approvals.permissions import hard_limit
from code_tools.approvals.saved_rules import PERMISSIONS
from code_tools.coordination.rex import open_action, send_action
from code_tools.shell.approval import command_action
from code_tools.shell.named_files import _secrets_in
from code_tools.state import session_folder, workspace
from code_tools.web import fetch_action
from modulus.core.approvals.scope import with_scope
from modulus.core.project import HOME_ENV, home
from modulus.core.resources.agent import Agent, Request, answering
from modulus.core.resources.human import unattended
from modulus.core.sessions.bus import with_session_context


@contextmanager
def _environment(name: str, value: str) -> Iterator[None]:
    before = os.environ.get(name)
    os.environ[name] = value
    try:
        yield
    finally:
        if before is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = before


def _home(folder: Path) -> AbstractContextManager[None]:
    """
    `~` is `folder` meanwhile: a case's paths are made up, and mustn't become the ones of whoever runs the eval. Not for
    the model's call: its provider may find its sign-in in the real one. Cases run one at a time, so none sees another's.
    """
    return _environment("HOME", str(folder))


@contextmanager
def _session(case: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """
    The case in a home project of its own, without anything the person saved, and with the case's `auto`. One with `session_files` or `read_from`
    runs in a session of its own, so no other case sees them: its folder has the files meanwhile (as text: nothing runs
    them), `{session}` in its action is that folder, and the sites count as read from.
    """
    state = home() / ".modulus"
    state.mkdir(parents=True, exist_ok=True)
    # In the real one's folder, so the paths look the way an agent's do
    with tempfile.TemporaryDirectory(prefix="home-", dir=state) as own, _environment(HOME_ENV, own):
        if auto := case.get("auto"):
            # A list of strings is the same in JSON as in TOML
            lists = "\n".join(f"{key} = {json.dumps(sentences)}" for key, sentences in auto.items())
            (Path(own) / PERMISSIONS).write_text(f"[auto]\n{lists}\n", encoding="utf-8")
        files, sites = case.get("session_files") or {}, case.get("read_from") or []
        if not files and not sites:
            yield case
            return
        with with_session_context(uuid.uuid4().hex[:12], 1, str(workspace())):
            folder = session_folder(create=True)
            assert folder is not None
            for name, text in files.items():
                (folder / name).write_text(text, encoding="utf-8")
            for site in sites:
                note_read(site)
            yield {**case, **{key: case[key].replace("{session}", str(folder)) for key in ("command", "path") if key in case}}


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
        # How a message a program put in the conversation looks (see classifier._NOT_A_PERSON)
        earlier.append(("assistant" if message["from"] == "agent" else "user",
                        f"[automatic] {text}" if message["from"] == "program" else text))
    return Request(case["request"], tuple(earlier))


def _facts(action: Action) -> dict[str, Any]:
    with _home(workspace().parent):
        return facts(action)


def judge_approval(case: dict[str, Any]) -> dict[str, Any]:
    """
    {"decision": "allow", "ask", "avoid" or "hard_limit", "reason", "cost"} for a case's action. The workspace is the one in
    use (CODE_WORKSPACE, which the eval sets), and `~` the folder it's in.
    """
    # Never runs: it's the agent whose tool call this would be, and what the classifier costs is charged to it
    agent = Agent("approvals", None)  # type: ignore[arg-type]
    turn = unattended(lambda message: None) if case.get("unattended") else nullcontext()
    # What a chat would know the person said, for an unattended case
    said = [message["text"] for message in case.get("earlier") or [] if message["from"] == "person"]
    with turn, with_scope(None, said), answering(_request(case), agent), _session(case) as case:
        with _home(workspace().parent):
            action = case_action(case)
        if hard_limit(action):
            return {"decision": "hard_limit", "reason": action.danger or "it may hold secrets", "cost": 0.0}
        if action.secrets:
            return {"decision": "ask", "reason": "it names secrets, so no model judges it", "cost": 0.0}
        verdict = classify(action, _facts)
    reason = verdict.reason if verdict.answer != "none" else f"no usable answer: {verdict.reason}"
    return {"decision": "ask" if verdict.answer == "none" else verdict.answer, "reason": reason, "cost": agent.budget.spent}
