# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The cheap model that decides on an action nothing else settled: which model it is, what it's sent, and how its answer is read."""

import json
import re
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from code_tools.approvals import auto_settings, classifier_facts
from code_tools.approvals.actions import Action, Verdict
from code_tools.approvals.unclear_deletes import unclear_delete
from code_tools.state import workspace
from modulus.core.approvals.scope import current_scope, person_said
from modulus.core.resources.human import is_unattended
from modulus.core.text import clip_middle, one_line

if TYPE_CHECKING:
    from modulus.core.resources.llm.llm import LLM

_CLASSIFIER_CACHE: tuple[Any, "LLM"] | None = None
_CLASSIFIER_CACHE_LOCK = threading.Lock()
_CLASSIFIER_TIMEOUT = 30.0
# An action longer than this isn't judged: cutting it would hide a part from the classifier
_CLASSIFIER_ACTION_CHARS = 20_000
_CLASSIFIER_REQUEST_CHARS = 6_000
_CLASSIFIER_TURNS, _CLASSIFIER_TURN_CHARS = 6, 1_000
# How messages that a program put in the conversation start: nobody's permission
_NOT_A_PERSON = ("[automatic]", "[agent-started", "[from session ")


def _load_classifier_prompt() -> str:
    prompt_path = Path(__file__).resolve().parents[3] / "prompts" / "unattended_classifier.prompt"
    if prompt_path.exists():
        return prompt_path.read_text(encoding="utf-8").strip()
    return (
        "Judge whether a coding agent's action may go ahead without asking the person, who may be away (an unattended "
        'turn). Allow it only when you are sure. Answer "avoid" when the task doesn\'t need it or it has a safer form. '
        'Reply with JSON: {"decision": "allow"|"ask"|"avoid", "reason": "<one line>"}.'
    )


def get_classifier_llm() -> "LLM | None":
    global _CLASSIFIER_CACHE
    from modulus.core import settings
    from modulus.core.build import build_llms, build_providers
    from modulus.core.project import find_root, load_project

    root = find_root()
    # The model of the profile and settings in use now: /profile and /set change them during a chat
    key = (root, settings.profile(), repr(sorted(settings.all_vars().items())))
    with _CLASSIFIER_CACHE_LOCK:
        if _CLASSIFIER_CACHE is not None and _CLASSIFIER_CACHE[0] == key:
            return _CLASSIFIER_CACHE[1]
    project = load_project(root, profile=settings.profile())
    settings.apply_to_project(project)
    agent_name = (
        "code_triage" if "code_triage" in project.agents
        else "code.code_triage" if "code.code_triage" in project.agents
        else next(iter(project.agents), None)
    )
    if agent_name is None:
        return None
    agent_cfg = project.agent_resources(agent_name)
    providers = build_providers(agent_cfg)
    llms = build_llms(agent_cfg, providers)
    agent_model = agent_cfg.get("agent")
    llm = llms[agent_model.llm] if (agent_model is not None and agent_model.llm in llms) else next(iter(llms.values()), None)
    if llm is not None:
        with _CLASSIFIER_CACHE_LOCK:
            _CLASSIFIER_CACHE = (key, llm)
    return llm


def _conversation() -> tuple[str | None, list[dict[str, str]]]:
    """
    The person's latest message (None in an unattended turn), and the last few messages before it. In an unattended
    turn an agent can have written the request (the task it handed over), so only what the chat knows they said is
    the person's.
    """
    from modulus.core.resources.agent import current_request

    request = current_request()
    if request is None:
        return None, []
    said = []
    known = {text.strip() for text in person_said()} if is_unattended() else None
    for role, text in (*request.earlier, ("user", request.text)):
        theirs = not text.lstrip().startswith(_NOT_A_PERSON) and (known is None or text.strip() in known)
        who = "agent" if role == "assistant" else "person" if theirs else "program"
        said.append({"from": who, "text": text})
    latest = None
    if not is_unattended():
        at = next((i for i in reversed(range(len(said))) if said[i]["from"] == "person"), None)
        if at is not None:
            latest = clip_middle(said.pop(at)["text"], _CLASSIFIER_REQUEST_CHARS)
    return latest, [{**m, "text": clip_middle(m["text"], _CLASSIFIER_TURN_CHARS)} for m in said[-_CLASSIFIER_TURNS:]]


def _job() -> dict[str, Any]:
    """What an unattended turn works on, from the chat and not from any agent: the person's words, and the scope."""
    *before, latest = person_said() or ("",)
    return {"person_said": [*(clip_middle(text, _CLASSIFIER_TURN_CHARS) for text in before),
                            *([clip_middle(latest, _CLASSIFIER_REQUEST_CHARS)] if latest else [])],
            "scope": str(current_scope() or "") or None}


def why_unclear(action: Action) -> str:
    """Why nobody can tell what the action deletes, or "": then no model decides on it."""
    return unclear_delete(action.command) if action.command else ""


def classify(action: Action, find: Callable[[Action], dict[str, Any]] | None = None) -> Verdict:    # find: for its facts
    """Ask the cheap-tier model whether an action may go ahead without the person. Any doubt or failure isn't a yes."""
    from modulus.core.resources.agent import running_agent
    from modulus.core.resources.llm.messages import Message
    what = action.command or action.summary or action.question
    if len(what) + len(action.change) > _CLASSIFIER_ACTION_CHARS:
        return Verdict("ask", "it's too long to judge")
    request, earlier = _conversation()
    try:
        if unclear := why_unclear(action):
            return Verdict("ask", unclear)
        asked = {
            "workspace": str(workspace()), **(find or classifier_facts.facts)(action), **auto_settings.person_setup(),
            "action": {"kind": action.kind, "what": action.brief, **({"command": action.command} if action.command else {}),
                       **({"path": str(action.path)} if action.path else {}),
                       **({"change": action.change} if action.change else {}),
                       **({"destructive": action.destructive} if action.destructive else {})},
            "person_request": request,
            "earlier_messages": earlier,
            "unattended": is_unattended(),
            **({"job": _job()} if is_unattended() else {}),
        }
        llm = get_classifier_llm()
        if llm is None:
            return Verdict("none", "classifier model unavailable")
        # JSON, so nothing in a command or a message can pass for another field
        response = llm.chat([Message(role="user", content=json.dumps(asked, ensure_ascii=False, indent=1))],
                            system=_load_classifier_prompt(), timeout=_CLASSIFIER_TIMEOUT)
        agent = running_agent()
        if agent is not None:
            agent._record_call_cost(llm, response)
        text = (getattr(response, "text", None) or "").strip()
        # Strip optional markdown code fences
        if text.startswith("```"):
            text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text).strip()
        data = json.loads(text)
    except Exception as exc:
        return Verdict("none", one_line(f"classifier error: {exc}", 120))
    if not isinstance(data, dict):
        return Verdict("none", "invalid classifier response")
    answers: dict[str, Literal["allow", "ask", "avoid"]] = {
        "allow": "allow", "ask": "ask", "avoid": "avoid"}
    decision = answers.get(
        str(data.get("decision") or "").strip().lower())
    reason = one_line(str(data.get("reason") or ""), 120) or "no reason given"
    if decision is None:
        return Verdict("none", f"invalid classifier response: {reason}")
    return Verdict(decision, reason)
