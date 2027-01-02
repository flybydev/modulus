# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The flow's first steps: which agent a request goes to, and the baseline, the files and findings as they were before it.
"""

import json
import re
import shutil
import time
from pathlib import Path
from typing import Any

from code_tools import kept_plan
from code_tools.checks.running_tests import suite_result
from code_tools.checks.static_checks import check_commands, run_static_checks
from code_tools.git import last_change, rewind
from code_tools.git.change_since import take_snapshot, untracked_files
from code_tools.git.stopped_work import no_work_left, on_hold
from code_tools.state import (
    baselines,
    is_git,
    loads_dict,
    plans,
    project_var,
    run_program,
    suite_results,
    tree_state,
    workspace,
)
from code_tools.stopping import watch_step
from code_tools.todos import save_todos
from modulus.core.approvals.scope import persons_words
from modulus.core.git.branches import work_start

PREFIXES = {"@ask": "ask", "@quick": "quick", "@task": "task", "@deep": "task", "@plan": "plan"}
# Answers that approve a @plan request's plan
APPROVALS = {"approve", "approved", "yes", "y", "ok", "go", "go ahead", "lgtm", "do it"}
# Short read-only git inspection requests handled directly by code_ask without a triage call or baseline
_ASK_RE = re.compile(r"^(?:git\s+)?(?:status|diff|log)[\s.!?]*$", re.IGNORECASE)
# Short commit requests handled directly by code_quick without a triage call or the lead agent
_QUICK_RE = re.compile(
    r"^(?:please\s+)?commit(?:\s+(?:this|these(?:\s+changes)?|all(?:\s+changes)?|the\s+changes|everything|and\s+push))?[\s.!?]*$",
    re.IGNORECASE,
)


def route_rules(text: str) -> str:
    """
    The route a request's own words settle: a leading @ask, @quick or @task (@deep) picks it,
    short read-only git checks go straight to ask, and short commit requests go straight to quick;
    anything else goes to the triage agent. JSON: {"route": "ask" | "quick" | "task" | "triage", "how": ...}.
    """
    stripped = persons_words(text).strip()
    if (
        stripped.startswith("[automatic]")
        or stripped.startswith("[from session ")
    ):
        return json.dumps({"route": "task", "how": "automatic or inter-session message"})
    first = stripped.split(maxsplit=1)[0].lower() if stripped else ""
    if first in PREFIXES:
        return json.dumps({"route": PREFIXES[first], "how": f"the request starts with {first}"})
    if _ASK_RE.match(stripped):
        return json.dumps({"route": "ask", "how": "short read-only git request"})
    if _QUICK_RE.match(stripped):
        return json.dumps({"route": "quick", "how": "short commit request"})
    return json.dumps({"route": "triage", "how": "no prefix: the triage agent decides"})


ROUTES = ("ask", "quick", "task", "plan")
# The triage agent must be at least this sure to send a request to a smaller route than "task"
MIN_CONFIDENCE = 0.5

def route(text: str, ctx) -> str:
    """
    The route to take, from the rules (a prefix) or the triage agent. Anything that can't be read, an
    unknown route, a triage agent that failed, or one that isn't sure enough goes to the lead agent.
    JSON: {"route": "ask" | "quick" | "task", "how": why}, and for a question "last_change", the conversation's last
    change as whoever made it described it (git/last_change.py): the ask agent reads this in its message.
    """
    picked = _pick_route(ctx)
    if picked["route"] == "ask" and not _ASK_RE.match(str(getattr(ctx, "request", "") or "").strip()):
        change = last_change.brief(ctx)
        if change:
            picked["last_change"] = change
    return json.dumps(picked)


def _pick_route(ctx) -> dict[str, Any]:
    rules = loads_dict(ctx.outputs.get("rules"))
    if rules.get("route") in ROUTES:
        return {"route": rules["route"], "how": rules.get("how", "rules")}
    triage_routes = ("ask", "quick", "task")
    answer = ctx.outputs.get("triage")
    if not answer:
        return {"route": "task", "how": "the triage agent failed, so the lead agent takes it"}
    triage = loads_dict(answer)
    picked = str(triage.get("route", "")).lower()
    if picked not in triage_routes:
        return {"route": "task", "how": f"couldn't read the triage agent's answer: {answer[:200]!r}"}
    try:
        confidence = float(triage.get("confidence", 0))
    except (TypeError, ValueError):
        confidence = 0.0
    if picked != "task" and confidence < MIN_CONFIDENCE:
        return {"route": "task", "how": f"triage said {picked} but only {confidence:.2f} sure"}
    return {"route": picked, "how": f"triage: {triage.get('reason', '')}".strip(), "confidence": confidence}


def _route_from(ctx) -> str:
    """The route the route step settled on (task when it can't be read)."""
    picked = loads_dict(ctx.outputs.get("route")).get("route")
    return picked if picked in ROUTES else "task"


def _handed_over(ctx) -> dict[str, str] | None:
    """What the person agreed the quick agent does for a question, and what the ask agent found before that."""
    agreed = [call for call in ctx.tool_calls.get("ask", []) if call["name"] == "hand_over" and not call["is_error"]]
    if not agreed:
        return None
    # From the call's result ("ask hands over to quick: <what>"), which has it as the person was shown it
    return {"the_person_agreed_to": agreed[-1]["result"].partition(": ")[2],
            "ask_found": (ctx.outputs.get("ask") or "")[:3000]}


def _carried_base() -> str | None:
    """The commit this flow branch left the origin branch at, when it already has commits of an earlier request."""
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE

    origin = ORIGIN_BRANCH.get()
    if not origin or not ORIGIN_WORKSPACE.get() or not is_git():
        return None
    # A worktree started from a snapshot of the person's uncommitted files is one commit ahead of their branch:
    # that commit is their work, not an earlier request's, so commits are counted from it
    start = ORIGIN_BASE.get() or origin
    code, ahead = run_program(["git", "rev-list", "--count", f"{start}..HEAD"], 10)
    if code != 0 or ahead.strip() == "0":
        return None
    # Without what the origin branch brought in, when it was merged into this one since
    return work_start(workspace(), origin, ORIGIN_BASE.get())


def _nothing_of_before() -> bool:
    """Whether the branch is sure to have no work of an earlier request."""
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE

    origin = ORIGIN_BRANCH.get()
    if not origin or not ORIGIN_WORKSPACE.get() or not is_git():
        return False
    ahead = run_program(["git", "rev-list", "--count", f"{ORIGIN_BASE.get() or origin}..HEAD"], 10)
    status = run_program(["git", "status", "--porcelain"], 30)
    return (ahead[0], ahead[1].strip()) == (0, "0") and (status[0], status[1].strip()) == (0, "")


def _static_checks_at(commit: str) -> dict | None:
    """The static checks' findings on the files as they were at `commit`, in a temporary git worktree (None: no worktree)."""
    import tempfile

    from modulus.core.resources.agent import WORKSPACE_OVERRIDE

    nothing = {"commands": [], "findings": [], "unfinished": [], "output": "", "notes": []}
    if not check_commands()[0]:
        return nothing
    folder = Path(tempfile.mkdtemp(prefix="modulus-baseline-"))
    try:
        if run_program(["git", "worktree", "add", "--detach", "--quiet", str(folder), commit], 120)[0] != 0:
            return None
        token = WORKSPACE_OVERRIDE.set(str(folder))
        try:
            return run_static_checks()
        finally:
            WORKSPACE_OVERRIDE.reset(token)
    finally:
        run_program(["git", "worktree", "remove", "--force", str(folder)], 60)
        shutil.rmtree(folder, ignore_errors=True)


def _snapshot_has_everything(before: dict) -> bool:
    """
    Whether the static checks can run on the baseline's snapshot later, with the findings they'd have now. Only in a
    flow's own worktree: in the person's folder they may need files git ignores (node_modules, generated code), which a
    checkout of the snapshot lacks. Files git doesn't track yet aren't in the snapshot either.
    """
    from modulus.core.resources.agent import ORIGIN_WORKSPACE

    origin = ORIGIN_WORKSPACE.get()
    return bool(origin and Path(origin).resolve() != workspace() and before["snapshot"] and not before["untracked"])


def findings_before(before: dict) -> tuple[list[str], str]:
    """
    The static checks' findings before the change, worked out when first needed, and why they aren't all of them ("" when
    they are). Then they aren't kept, so the next check looks again.
    """
    if "check_findings" not in before and before.get("snapshot"):
        static = _static_checks_at(before["snapshot"])
        if static is None:
            return [], "git couldn't check out the files from before it"
        if static["unfinished"]:
            return static["findings"], f"on the files from before it, {'; '.join(static['unfinished'])}"
        before["check_findings"] = static["findings"]
    unfinished = before.get("check_unfinished")
    return before.get("check_findings", []), f"on the files from before it, {'; '.join(unfinished)}" if unfinished else ""


def baseline(text: str, ctx) -> str:
    """
    Before a change: note the state of the files (a git snapshot, made without touching anything), so
    only failures the change causes count. Neither the tests nor the static checks are run now: after the change they
    run once, and only if something fails are they run on this snapshot too (see results_before and findings_before). Outside
    a git repository, or before its first commit, there's no snapshot, so they run now, and so do the static checks where
    the snapshot isn't enough for them (see _snapshot_has_everything). JSON with the route to take, and for a question
    the ask agent handed over (hand_over in session_tools.py), what the person said yes to and what ask found.
    """
    route = _route_from(ctx)
    handed_over = _handed_over(ctx) if route == "ask" else None
    if handed_over:
        route = "quick"
    root = workspace()
    watch_step(ctx)
    # A new task: the last one's todo list and plan don't apply to it
    save_todos(root, [])
    plans.pop(root, None)
    kept_plan.new_request(ctx, fresh=route == "plan")
    if route == "plan":
        plans[root] = "pending"
    stopped = ctx.stopped if ctx is not None and hasattr(ctx, "stopped") else (lambda: False)
    if stopped():
        return json.dumps({"route": route, "tests_before_the_change": "cancelled"})
    state = tree_state()
    if stopped():
        return json.dumps({"route": route, "tests_before_the_change": "cancelled"})
    baselines[root] = {"state": state, "snapshot": take_snapshot(), "untracked": untracked_files(), "at": time.time(),
                       "start": state}
    rewind.begin_request(baselines[root]["at"], getattr(ctx, "session_id", None))
    if on_hold() and _nothing_of_before():
        no_work_left()
    base = _carried_base()
    if base:
        # An earlier request's unmerged work is on this branch: none of it was checked, so it counts as this change
        baselines[root].update(state=f"commit:{base}", snapshot=base, untracked=[])
        state = None
    if not base and not stopped() and not _snapshot_has_everything(baselines[root]):
        static = run_static_checks()
        baselines[root].update(check_findings=static["findings"], check_unfinished=static["unfinished"])
    known = suite_results.get((root, state)) if state else None
    if known is not None:
        baselines[root].update(command=known["command"], failing=known["failing"], ok=known["ok"],
                               summary=known["summary"], test_count=known.get("test_count"))
    elif not baselines[root]["snapshot"] and not stopped() and (project_var("TEST_BASELINE") or "true").lower() != "false":
        result = suite_result()
        baselines[root].update(command=result["command"], failing=result["failing"], ok=result["ok"],
                               summary=result["summary"], test_count=result.get("test_count"))
    tests = baselines[root].get("summary") or "run after the change (and before it only if something fails)"
    if baselines[root].get("failing"):
        tests += f"; failing already: {', '.join(baselines[root]['failing'][:20])}"
    report: dict[str, object] = {"route": route, "tests_before_the_change": tests}
    if handed_over:
        report["handed_over"] = handed_over
    if route == "plan":
        report["plan_first"] = ("The person asked for a plan first. Explore without changing anything, then write the "
                                "plan (what changes where, and how you'll check it) and ask them to approve it with "
                                "ask_user: the whole plan as the question, in Markdown, since that is what the chat keeps "
                                "and shows them as the plan, and choices \"approve\" and \"change it\". Files can't change "
                                "until they approve. "
                                "If they want changes, revise the plan and ask again; once approved, carry it out.")
    return json.dumps(report)
