# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What a request asks about its change's commit: whether it's merged, left uncommitted in the person's checkout, or held
on its branch.
"""

import contextvars
import json
import re
import threading
import time
from pathlib import Path
from typing import Any

from code_tools.git.change_report import EARLIER_REQUEST, current_branch
from code_tools.git.stopped_work import says_to_merge
from code_tools.state import baselines, is_git, project_var, run_program, workspace
from modulus.core.resources.inbox import is_automatic
from modulus.core.text import one_line


def full_run_at_merge(ctx, changed: list[str]) -> bool:
    """
    Whether the merge can run the whole suite on this request's change (TEST_SCOPE "auto"), so its check needn't. Not
    when no merge follows: it works in the folder itself, it was asked not to commit (`changed`: the change's files),
    or the person decides about the merge (MERGE_APPROVAL = "ask"), who needs to know now whether the tests pass and
    may keep it on its branch.
    """
    from modulus.core.resources.agent import ORIGIN_BRANCH, ORIGIN_WORKSPACE

    origin = ORIGIN_BRANCH.get()
    if (project_var("TEST_SCOPE") or "auto").strip().lower() != "auto" or not origin or not ORIGIN_WORKSPACE.get():
        return False
    if (project_var("MERGE_APPROVAL") or "off").lower() == "ask" or not is_git():
        return False
    if run_program(["git", "branch", "--show-current"], 10)[1].strip() == origin:
        return False
    request = str(getattr(ctx, "request", "") or "")
    return not stays_uncommitted(request, changed, earlier=not changed)[0]


# Only for when no model answers: a request with one of these words may ask not to merge, so its work is held
MENTIONS_MERGE = re.compile(r"\b(?:un)?(?:commit|merg)", re.IGNORECASE)
# The plain orders to leave a change uncommitted, not right after a quotation mark. It stays this short: any other way to
# say it is for the model to read (prompts/code_uncommitted.prompt)
PLAIN_ORDER = re.compile(r"(?<![\"'`\u201c\u2018])\b(?:(?:do\s+not|don['\u2019]?t|without)\s+commit(?:ting)?|"
                         r"leave\s+(?:it|this|them|everything|the\s+changes?)\s+uncommitted)\b", re.IGNORECASE)
UNCOMMITTED_SCHEMA = {"type": "object", "required": ["change", "leave_out"], "properties": {
    "change": {"enum": ["merge", "hold", "uncommitted"]}, "leave_out": {"type": "array", "items": {"type": "string"}}}}
# Seconds a request waits for the model, and the longest request it's asked about: cutting one could hide the order
UNCOMMITTED_TIMEOUT, UNCOMMITTED_CHARS = 20.0, 20_000
# Starts the reason when what's on the branch was held back in an earlier request
HELD_EARLIER = "work of an earlier request on this branch waits: "


def _read_uncommitted(request: str, changed: list[str], earlier: bool) -> tuple[dict[str, Any], str]:
    """What the cheap model reads in `request` (UNCOMMITTED_SCHEMA), or {} and why there's no answer."""
    from code_tools.approvals import classifier
    from modulus.core.resources.agent import running_agent, structured
    from modulus.core.resources.llm.messages import Message

    if len(request) > UNCOMMITTED_CHARS:
        return {}, "the request is too long for it"
    said: list[tuple[dict[str, Any], str]] = []

    def ask() -> None:
        try:
            llm = classifier.get_classifier_llm()
            if llm is None:
                raise ValueError("none is set up")
            prompt = Path(__file__).resolve().parents[3] / "prompts" / "code_uncommitted.prompt"
            asked = json.dumps({"request": request, "changed_files": changed[:200], "earlier_work": earlier},
                               ensure_ascii=False)
            response = llm.chat([Message(role="user", content=asked)], timeout=UNCOMMITTED_TIMEOUT, system=(
                f"{prompt.read_text(encoding='utf-8')}\n{structured.instructions(UNCOMMITTED_SCHEMA)}"))
            if agent := running_agent():
                agent._record_call_cost(llm, response)
            answer, problem = structured.parse_answer(response.text or "", UNCOMMITTED_SCHEMA)
            said.append((answer or {}, problem or ""))
        except Exception as exc:
            said.append(({}, one_line(str(exc) or type(exc).__name__, 120)))

    # A thread of its own, because the timeout is for one try, and some SDKs make several
    asking = threading.Thread(target=contextvars.copy_context().run, args=(ask,), daemon=True)
    asking.start()
    asking.join(UNCOMMITTED_TIMEOUT)
    return said[0] if said else ({}, f"no answer within {UNCOMMITTED_TIMEOUT:g} seconds")


def hold_branch(branch: str, why: str) -> None:
    """
    Keep with the branch why its work isn't to be merged until "merge it", for the next requests that carry on from it, or
    forget it (""). It's in git's settings of the branch, which go when the branch is deleted.
    """
    key = f"branch.{branch}.modulusheld"
    args = [key, why.removeprefix(HELD_EARLIER)] if why else ["--unset-all", key]
    for _ in range(20):
        if run_program(["git", "config", *args], 10)[0] in ((0,) if why else (0, 5)):     # 5: there was none
            return
        time.sleep(0.1)     # another git command has the settings locked
    raise RuntimeError(f"git config {key} couldn't be written, so it can't be kept that this work isn't to be merged")


def stays_uncommitted(request: str, changed: list[str], earlier: bool = False) -> tuple[str, str]:
    """
    Where the change of `request` (the files `changed`) stays instead of being merged, and why: "tree", uncommitted in the
    person's checkout, when that's asked or the likelier reading, "branch" when it isn't, or "" to merge it. The check and
    the merge go by one answer of the model, which is asked again only about files it hasn't seen. There's no reason when
    it's clear. Work an earlier request left on the branch keeps it all there until a request says "merge it".
    `earlier`: this request changed nothing, and `changed` are the files of an earlier one's unmerged work, which is merged
    only when the person asks for that now.
    """
    asked = request.partition(EARLIER_REQUEST)[0]
    if says_to_merge(asked, "", ""):
        return "", ""
    code, held = run_program(["git", "config", "--get", f"branch.{current_branch()}.modulusheld"], 10)
    merged = ("branch", HELD_EARLIER + held.strip()) if code == 0 else ("", "")
    if earlier and (code == 0 or is_automatic(asked) or not asked.strip()):
        return "branch", merged[1]
    if not request.strip():
        return merged
    read, key = baselines.setdefault(workspace(), {}).setdefault("uncommitted", {}), (request, earlier)
    if key not in read or not read[key][0].issuperset(changed):
        read[key] = set(changed), _read_uncommitted(asked if earlier else request, changed, earlier)
    (answer, problem), ordered = read[key][1], bool(PLAIN_ORDER.search(request))
    names = [name.strip("`\"' ").removeprefix("./") for name in answer.get("leave_out", [])]
    if any(f"/{path}".endswith(f"/{name}") or name.endswith("/") and f"/{name}" in f"/{path}"
           for name in names if name for path in changed):
        return "tree", ""
    wish = answer.get("change")
    if wish == "merge":
        if not ordered or names:    # an order about other files isn't about the change
            return merged
        return "branch", "the request seems to say not to commit, but a model read it as not meaning this change"
    if wish == "hold":      # what a question about earlier work comes out as too, which needs no reason
        return "branch", "" if earlier else "a model read the request as asking not to merge this change yet"
    if wish == "uncommitted":
        return "tree", "" if ordered else "a model read the request as asking not to commit this change"
    if not MENTIONS_MERGE.search(request):
        return ("branch", "") if earlier else merged
    return "tree" if ordered else "branch", (
        f"the request mentions committing or merging, and no model could tell whether the change may be merged ({problem})")


def judge_commit(case: dict[str, Any]) -> dict[str, Any]:
    """
    For evals/uncommitted.toml: "allow" when a change to the case's `path` would be merged after its request, else "ask".
    A case with `earlier` messages is about the work they left unmerged: its own request changed nothing.
    """
    from modulus.core.resources.agent import Agent, Request, answering

    baselines.pop(workspace(), None)
    agent = Agent("uncommitted", None)  # type: ignore[arg-type]    # never runs: the model's cost is charged to it
    with answering(Request(case["request"]), agent):
        where, why = stays_uncommitted(case["request"], [case["path"]], earlier=bool(case.get("earlier")))
    said = {"": "merged", "branch": "held on its branch", "tree": "left uncommitted"}[where]
    return {"decision": "ask" if where else "allow", "reason": f"{said}: {why or 'it is clear'}", "cost": agent.budget.spent}
