# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import contextvars
import copy
import json
import shlex
import shutil
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from code_tools.checks.check_step import _evidence, _with_checks
from code_tools.checks.running_tests import _known
from code_tools.checks.verify_merged import _flaky_note, _verify_merged, _verify_rest
from code_tools.coordination.ownership import note_outside
from code_tools.git import last_change, rewind
from code_tools.git.change_report import (
    EARLIER_REQUEST,
    NOTHING_CHANGED,
    _keep_change,
    _not_merged,
    _proof,
    _tell_merge,
)
from code_tools.git.change_since import changed_files_since_baseline
from code_tools.git.commit_intent import _full_run_at_merge, _hold_branch, _stays_uncommitted
from code_tools.git.commit_step import _choose_message, _coauthor_trailer_args, _unfold_leftovers
from code_tools.git.held_back import _gate_new_files
from code_tools.git.stopped_work import held_back, no_work_left, on_hold
from code_tools.routing import APPROVALS
from code_tools.state import (  # noqa: F401  (others import some of these from here)
    _after_request,
    _baseline,
    _is_git,
    _json,
    _run,
    _tree_state,
    _var,
    git_names,
    workspace,
)
from code_tools.stopping import _merge_in_time, _stopping, _watch_step
from modulus.core.git.branches import already_on, is_ancestor, landed_by_hand, merge_trees, work_start
from modulus.core.git.run import git
from modulus.core.resources.human import ask_user
from modulus.core.text import clip_middle


def merge(text: str, ctx) -> str:
    """
    Flow step: merge the request's change (see _merge), and name in the answer the files it changed outside the
    workspace, with their backups: no branch, diff or merge has those. When the commit agent's message was rejected,
    "commit_message" in the JSON says why, so the run's history has it.
    """
    rejected: dict = {}
    files: list[str] = []
    with _merge_in_time(ctx):
        result = _merge(text, ctx, rejected, files)
    data = json.loads(result)
    if data.get("merge"):
        if data["verdict"] != "queued":      # that one is kept before its merge can end
            _keep_change(ctx, data["merge"])
        data["merge"].update(_proof(files))
        note_outside(files)
        result = json.dumps(data)
    _tell_merge(ctx, data.get("merge"))
    if rejected:
        data["commit_message"] = rejected
        result = json.dumps(data)
    note = rewind.outside_note()
    if not note:
        return result
    if data["verdict"] not in ("fix", "recheck"):    # those come back here
        data["answer"] = "\n\n".join(part for part in (data["answer"], note) if part)
    return json.dumps(data)


def _merge(text: str, ctx, rejected: dict | None = None, files: list[str] | None = None) -> str:
    """
    Flow step: commit uncommitted work in the isolated worktree and merge the flow branch into the
    origin branch. Returns JSON with "verdict" ("merged", "nothing", "recheck", or "fix") and "answer".
    A merge that runs out of time (see _merge_in_time) is "nothing", with where the work is in the answer. For a session
    that reports to a coordinator it's "queued": the merge goes on after the request (see _queue_merge).
    When the request ends here, "merge" holds what became of its work: `merged`, and the `commit` and `branch` it's on,
    or `why_not_merged` and the `branch` or folder (`worktree`) that has it, if any.
    `rejected` is filled in when a message of the commit agent's was: each one with why, and the subject used instead.
    `files` gets the files of the change, once it's known that there is one (for _proof).
    """
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE

    files = files if files is not None else []

    _watch_step(ctx)
    quick = getattr(ctx, "step", "") == "merge_quick"
    if ctx is not None and quick:
        answer = ctx.outputs.get("quick") or ""
    elif ctx is not None:
        answer = ctx.outputs.get("lead") or ctx.outputs.get("quick") or ""
    else:
        answer = text or ""
    if _known():
        answer += "\n\nLeft failing as known issues, as you chose:\n" + "\n".join(f"- {name}" for name in sorted(_known()))

    orig_ws = ORIGIN_WORKSPACE.get()
    orig_br = ORIGIN_BRANCH.get()
    _baseline.get(workspace(), {}).pop("merge_run", None)
    if not orig_ws or not orig_br or not _is_git():
        files += changed_files_since_baseline() or []
        return json.dumps({"verdict": "nothing", "answer": _with_checks(answer), "merge": _not_merged(
            "it worked in the folder itself, with no branch to merge", worktree=str(workspace()))})

    root = workspace()
    # Started from a snapshot of the person's uncommitted files: the snapshot isn't the change
    base = ORIGIN_BASE.get()
    start = _baseline.get(root, {}).get("start")
    # Before the leftovers are taken apart: that's no change of this request
    untouched = bool(start and on_hold() and _tree_state() == start)
    _unfold_leftovers(base or orig_br)
    status = _run(["git", "status", "--porcelain"], 30)[1].strip()
    ahead_out = _run(["git", "rev-list", "--count", f"{base or orig_br}..HEAD"], 10)[1].strip()
    has_commits = ahead_out.isdigit() and int(ahead_out) > 0
    began = _baseline.get(root, {}).get("began") or _baseline.get(root, {}).get("snapshot")
    if not status and not has_commits and began and landed_by_hand(root, orig_br, began):
        note = f"This work is already on {orig_br}: there was nothing left to merge."
        answer = _with_checks(answer)
        return json.dumps({"verdict": "merged", "answer": f"{answer}\n\n{note}" if answer else note, "merge": {
            "merged": True, "branch": orig_br, "commit": _run(["git", "rev-parse", orig_br], 10)[1].strip()}})
    if not status and not has_commits:
        return json.dumps({"verdict": "nothing", "answer": answer, "merge": _not_merged(NOTHING_CHANGED)})
    request = str(getattr(ctx, "request", "") or "") if ctx is not None else ""
    asked = request.partition(EARLIER_REQUEST)[0]
    on_branch = _run(["git", "branch", "--show-current"], 10)[1].strip()
    stays = held_back(asked, on_branch, orig_br, untouched)
    # This request changed nothing: what's on the branch is an earlier request's unmerged work, which waits to be asked
    # for rather than going in with an answer to something else
    earlier = bool(has_commits and not status and start and _tree_state() == start)
    waits, why = "", ""
    if earlier and not stays:
        own = _own_files(orig_br, work_start(root, orig_br, base) if base else None)
        waits, why = _stays_uncommitted(request, own, earlier)
    if earlier and (stays or waits):
        note = f"Earlier unmerged work is still on {on_branch} (`git diff {orig_br}...{on_branch}` shows it): " + (
            f"{stays}." if stays else f"{why and why + '. To have it merged, '}say \"merge it\" to merge it into {orig_br}.")
        return json.dumps({"verdict": "nothing", "answer": f"{answer}\n\n{note}" if answer else note,
                           "merge": _not_merged(stays or f"{NOTHING_CHANGED}, and an earlier request's work still isn't "
                                                "merged", on_branch)})

    state = _tree_state()
    checked_state = _baseline.get(root, {}).get("checked_state")
    due = bool(_baseline.get(root, {}).get("full_run_due"))
    if state and checked_state != state or due and not _full_run_at_merge(ctx, changed_files_since_baseline() or []):
        # The files changed since the check, or a setting did and the merge won't run what the check left to it
        return json.dumps({"verdict": "recheck", "answer": answer})

    branch = _run(["git", "branch", "--show-current"], 10)[1].strip()
    held: dict[str, str] = {}
    caches: list[str] = []
    staged, unclear = False, ""
    if status:
        caches, held, unclear = _gate_new_files()
        _run(["git", "add", "-A"], 60)
        if caches or held:
            _run(["git", "reset", "-q", "--", *caches, *held], 60)
        staged = _run(["git", "diff", "--cached", "--quiet"], 30)[0] != 0
    left_out = ""
    if held:
        note = ", ".join(f"{f} ({why})" for f, why in held.items())
        left_out = (f"\n\nNew files left out of the commit, copied to your working tree uncommitted for you to "
                    f"decide: {note}{f'. {unclear}' if unclear else ''}")
        answer += left_out
    if status and not staged and not has_commits:
        _hand_over(held, caches, orig_ws)
        files += held
        return json.dumps({"verdict": "nothing", "answer": answer, "merge": _not_merged(
            "it only made new files that were left out of the commit, uncommitted in the checkout",
            worktree=orig_ws) if held else _not_merged(NOTHING_CHANGED)})
    if status and staged:
        identity: list[str] = []
        if _run(["git", "config", "user.name"], 10)[0] != 0:
            identity += ["-c", "user.name=modulus"]
        if _run(["git", "config", "user.email"], 10)[0] != 0:
            identity += ["-c", "user.email=modulus@localhost"]
        message, wrong = _choose_message(text, ctx, quick, request, rejected if rejected is not None else {})
        trailer_args = _coauthor_trailer_args(message)
        code, out = _run(["git", *identity, "commit", *trailer_args, "-m", message], 60)
        if code != 0:
            return json.dumps({
                "verdict": "fix",
                "answer": answer,
                "command": "git commit",
                "summary": f"Could not commit changes: {out.strip()}",
                "new_failures": [],
                "branch": branch,
                "reason": out.strip(),
            })
        if wrong:
            answer = f"{answer}\n\n{wrong}" if answer else wrong

    if not branch:
        sha = _run(["git", "rev-parse", "--short", "HEAD"], 10)[1].strip()
        branch = f"modulus/detached-{sha}"
        code, out = _run(["git", "checkout", "-b", branch], 30)
        if code != 0:
            return json.dumps({
                "verdict": "fix",
                "answer": answer,
                "command": "git checkout",
                "summary": f"Could not put detached HEAD on a branch: {out.strip()}",
                "new_failures": [],
                "branch": branch,
                "reason": out.strip(),
            })
    if branch == orig_br:
        files += changed_files_since_baseline() or []
        tip = _run(["git", "rev-parse", "HEAD"], 10)[1].strip()
        return json.dumps({"verdict": "nothing", "answer": _with_checks(answer),
                           "merge": {"merged": True, "commit": tip, "branch": branch}})

    since = work_start(root, orig_br, base)
    files += _own_files(orig_br, since if base else None)
    where, why = ("", "") if stays else _stays_uncommitted(request, files, earlier)
    if not stays:
        _hold_branch(branch, (why or "the request asked not to commit it") if where else "")
    if where == "branch":
        stays = f"{why}. To have it merged, send \"merge it\""
    if stays:
        _hand_over(held, caches, orig_ws)
        said = f"Left on branch {branch}, not merged into {orig_br}: {stays}."
        return json.dumps({"verdict": "nothing", "answer": "\n\n".join(part for part in (_with_checks(answer), said) if part),
                           "merge": _not_merged(stays, branch)})
    if where:
        said, facts = _leave_uncommitted(_with_checks(answer), branch, orig_ws, orig_br, base, why, held, caches)
        return json.dumps({"verdict": "nothing", "answer": said, "merge": facts})
    decided = _merge_decision(branch, orig_br, since)
    if decided is not None:
        verdict, said = decided
        if verdict == "fix":
            return json.dumps({"verdict": "fix", "answer": answer, "command": "merge approval",
                               "summary": f"The person didn't merge it yet, and said: {said}", "new_failures": [],
                               "branch": branch, "reason": said})
        _hand_over(held, caches, orig_ws)
        answer = _with_checks(answer)
        return json.dumps({"verdict": "nothing", "answer": f"{answer}\n\n{said}" if answer else said,
                           "merge": _not_merged('left on its branch for the person to merge (MERGE_APPROVAL = "ask")',
                                                branch)})
    since, tree = _run(["git", "rev-parse", f"{since}^{{commit}}", "HEAD^{tree}"], 10)[1].split()[-2:]
    # A full run at the check counts only for exactly the files being merged: not when some were left out of the commit,
    # or a commit hook changed them
    due = due or _baseline.get(root, {}).get("full_tree", tree) != tree
    change = _Change(answer, branch, orig_ws, orig_br, base, root, held, caches, left_out, since, due, tuple(files))
    return _queue_merge(change, ctx) or _land(change, ctx)


@dataclass(frozen=True)
class _Change:
    """A change committed on its branch, with all its merge needs to know."""

    # What the lead said, which the merge's own words are added to
    answer: str
    branch: str
    orig_ws: str
    orig_br: str
    # The snapshot of the person's uncommitted files the branch started from, if any
    base: str | None
    root: Path
    # New files left out of the commit, with why, and the caches among them; and what the answer says of the first
    held: dict[str, str]
    caches: list[str]
    left_out: str
    # The commit the change is compared with, for the evidence
    since: str
    # The whole suite hasn't passed on exactly these files
    due: bool
    # The files it changed
    files: tuple[str, ...] = ()


def _land(change: _Change, ctx, on_landed: Callable[[str], None] | None = None) -> str:
    """Merge a committed change into the origin branch: the merge step's JSON (see _merge)."""
    from modulus.core.resources.agent import Stopped
    from modulus.core.resources.flow import merge_flow_branch

    answer, branch, orig_ws, orig_br, base = change.answer, change.branch, change.orig_ws, change.orig_br, change.base
    root, held, caches, left_out, since = change.root, change.held, change.caches, change.left_out, change.since
    landed: list[str] = []

    def note_landed(commit: str) -> None:
        landed.append(commit)
        if on_landed is not None:
            on_landed(commit)
    try:
        ok, msg = merge_flow_branch(orig_ws, orig_br, branch, worktree=str(root), verify=_verify_merged, base=base,
                                    stopped=_stopping(), on_landed=note_landed,
                                    verify_rest=_verify_rest if change.due else None)
    except Stopped as exc:
        if ctx is None or not getattr(ctx, "timeout", None) or ctx.stopped():
            raise       # the person stopped the request
        # Nothing is handed over to the person's checkout: what was left out of the commit stays with the work (the
        # worktree commits it to the branch when it closes), except the caches
        _hand_over({}, caches, orig_ws)
        if left_out:
            answer = answer.replace(left_out, left_out.replace("copied to your working tree uncommitted",
                                                               "kept on the branch in a commit of their own"))
        notes = [_with_checks(answer), f"not merged: the check timed out; the work is on branch {branch}"]
        if str(exc) != str(Stopped()):
            notes.append(str(exc))
        return json.dumps({"verdict": "nothing", "answer": "\n\n".join(note for note in notes if note),
                           "merge": _not_merged("the check timed out", branch)})
    flaky = _flaky_note()
    if flaky:
        answer = f"{answer}\n\n{flaky}" if answer else flaky
    if not ok and msg.startswith(PERSON_SIDE):
        # Refused by the state of the person's checkout (another branch, their own uncommitted files in the way):
        # nothing the lead can change fixes that, so the answer goes out now and says where the work is
        note = f"Not merged yet: {msg}"
        answer = _with_checks(answer)
        return json.dumps({"verdict": "nothing", "answer": f"{answer}\n\n{note}" if answer else note,
                           "merge": _not_merged(msg, branch)})
    if not ok:
        return json.dumps({
            "verdict": "fix",
            "answer": answer,
            "command": "merge",
            "summary": msg,
            "new_failures": [],
            "branch": branch,
            "reason": msg,
        })
    # A queued merge has no brief here: the next request finds the branch without work (baseline)
    no_work_left()
    _hand_over(held, caches, orig_ws)
    merged_line = msg if msg.startswith(("Applied", "Everything on")) else f"Merged {branch} into {orig_br}."
    evidence = _evidence(since)
    if evidence:
        # Paragraphs of their own: the answer is shown as Markdown, which would run single lines together
        merged_line += "\n\n" + evidence
    merged_answer = f"{answer}\n\n{merged_line}" if answer else merged_line
    if msg.startswith("Applied"):
        facts = _not_merged("applied uncommitted to the checkout, because it needs the uncommitted files there",
                            worktree=orig_ws)
    else:
        facts = {"merged": True, "branch": orig_br, **({"commit": landed[0]} if landed else {})}
    return json.dumps({"verdict": "merged", "answer": merged_answer, "merge": facts})


# How long a queued merge may work (seconds), its waits for its turn, the locks and the test slot not counted, nor its
# pytest runs, which have limits of their own (suite_watch): with another test command, two runs of the whole suite of up
# to TEST_TIMEOUT each, as the merge step's own limit in flows/coding.toml
QUEUED_MERGE_SECONDS = 2100


def _conflicting_files(change: _Change) -> list[str]:
    """
    The files in which a committed change conflicts with the origin branch as it is now, for the lead to settle. None
    when that can't be told, or when it isn't the lead's to settle: then the merge finds out, and says so.
    """
    from modulus.core.git.worktree import _flatten_merges, _replay_after

    folder, branch, base = change.orig_ws, change.branch, change.base
    try:
        found = git(folder, "rev-parse", "--verify", "-q", f"refs/heads/{change.orig_br}^{{commit}}")
        head = found.stdout.strip()
        if found.returncode != 0 or is_ancestor(folder, head, branch):
            return []
        merged = merge_trees(folder, head, branch)
        files = merged.conflicts if merged is not None else []
        if base:
            persons = merge_trees(folder, head, base)
            if persons is None or persons.conflicts:
                return []       # update_branch refuses: only the person can settle their own uncommitted files
            # What lands is the work without those files, so it's replayed as the merge does it
            start, target, problem = _flatten_merges(folder, change.orig_br, head, branch, base)
            if not problem:
                files = _replay_after(folder, head, target, start or base, None)[2]
        return [] if not files or already_on(folder, head, branch, base) else files
    except Exception as exc:
        print(f"[modulus] warning: couldn't tell whether {branch} conflicts with {change.orig_br}, so its merge will: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return []


def _conflicts_ahead(queued, change: _Change) -> str:
    """A sentence on the merges ahead of a queued one that it conflicts with, "" when there are none or it can't be told."""
    try:
        found = queued.conflicts_ahead(change.orig_ws)
    except Exception as exc:
        print(f"[modulus] warning: couldn't tell whether {change.branch} conflicts with the merges ahead of it: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return ""
    named = [f"{branch} ({', '.join(files[:5])}{f', {len(files) - 5} more' if len(files) > 5 else ''})"
             for branch, files in found.items()]
    return (f" It conflicts with work ahead of it, and will probably be refused if that lands first: {', '.join(named)}."
            if named else "")


def _queue_merge(change: _Change, ctx) -> str | None:
    """
    For a session that reports to a coordinator: queue the merge of a committed change (modulus/core/git/merge_queue.py),
    which goes on after the request and takes over its worktree. How it ends is told to the coordinator, not to the
    lead: a failure's fix is a request of its own. A change that conflicts with the origin branch already isn't queued:
    it goes back to the lead. The merge step's JSON, or None when the merge belongs in the request: no coordinator, no
    worktree of its own to leave it, MERGE_APPROVAL = "ask", or a queue that can't be written.
    """
    from modulus.core.git import merge_queue
    from modulus.core.git.worktree import current_flow_worktree
    from modulus.core.sessions.bus import coordinator_of, current_session_context, with_session_context

    session, tree = current_session_context(), current_flow_worktree()
    coordinator = coordinator_of() if ctx is not None and session and tree is not None else None
    if coordinator is None or session is None or tree is None or _asks_before_merging():
        return None
    conflicts = _conflicting_files(change)
    if conflicts:
        why = (f"Merge conflict merging {change.branch} into {change.orig_br}: commits made to {change.orig_br} since "
               f"conflict with the change in {', '.join(conflicts)}. It wasn't queued to merge: bring {change.orig_br} "
               f"into the branch with update_branch, settle the conflict, and report again.")
        return json.dumps({"verdict": "fix", "answer": change.answer, "command": "merge", "summary": why,
                           "new_failures": [], "branch": change.branch, "reason": why})
    # The merge's own copy: it reads whether the full run is due, and notes that run and its flaky tests
    info = copy.deepcopy(_baseline.get(change.root, {}))
    teller = _Teller(change, coordinator.session_id, session, last_change.file_of(ctx))

    def work(stopped: Callable[[], bool]) -> tuple[dict, str]:
        _after_request.set(True)
        with tree.entered(), with_session_context(**session):
            _baseline[change.root] = info
            try:
                facts, said = _land_queued(change, stopped, teller.landed)
                return {**facts, **_proof(change.files)}, said
            finally:
                _baseline.pop(change.root, None)

    try:
        # On a context of its own, with nothing of the request's: its stop flag, its clocks, its agent
        queued = merge_queue.QueuedMerge(change.orig_ws, change.branch, str(change.root),
                                         lambda stopped: contextvars.Context().run(work, stopped), teller.ended,
                                         change.orig_br, change.base)
    except OSError:
        return None
    try:
        teller.queued(queued.lock)
    except OSError:
        queued.withdraw()
        return None
    facts = {**_not_merged("it's queued to merge", change.branch, str(change.root)), "queued": True}
    _keep_change(ctx, facts)
    tree.hand_over()
    queued.start(tree.released)
    after = f", after {queued.ahead} other merge{'' if queued.ahead == 1 else 's'}" if queued.ahead else ""
    note = (f"Queued to merge: branch {change.branch} merges into {change.orig_br}{after}. How it went comes in a "
            f"report of its own.{_conflicts_ahead(queued, change)}")
    answer = change.answer
    if change.left_out:
        copied = "copied to your working tree uncommitted"
        answer = answer.replace(change.left_out, change.left_out.replace(copied, f"{copied} once it merges"))
    return json.dumps({"verdict": "queued", "answer": "\n\n".join(p for p in (_with_checks(answer), note) if p),
                       "merge": facts})


def _land_queued(change: _Change, stopped: Callable[[], bool], on_landed: Callable[[str], None]) -> tuple[dict, str]:
    """Land a queued change when its turn comes: what became of it (see _not_merged), and the rest of what to say."""
    from modulus.core.git.worktree import remove_worktree, uncommitted_files

    where = (change.branch, str(change.root))
    if _asks_before_merging():
        return _not_merged('MERGE_APPROVAL was set to "ask" while it was queued, so the person decides', *where), ""
    ctx = SimpleNamespace(timeout=QUEUED_MERGE_SECONDS, stopped=stopped)
    with _merge_in_time(ctx):
        # The request's answer has the lead's words already
        done = json.loads(_land(replace(change, answer="", left_out=""), ctx, on_landed))
    if done["verdict"] == "fix":
        # Its first line says what failed; the tests or the conflict follow it
        why = done["summary"].splitlines()[0]
        facts, said = _not_merged(why, *where), "" if why == done["summary"] else done["summary"]
        said = "\n\n".join(part for part in (said, done["answer"]) if part)
    else:
        facts, said = done["merge"], done["answer"]
    if done["verdict"] != "merged":
        # The folder stays with the work in it, and nothing that would keep it from being tidied away one day
        _hand_over({}, change.caches, change.orig_ws)
        facts = {**facts, "worktree": str(change.root)}
    elif not uncommitted_files(str(change.root)):       # a held-back file the checkout has one of its own for stays here
        remove_worktree({"path": str(change.root), "repo_root": change.orig_ws})
    return facts, said


class _Teller:
    """What a queued merge tells the coordinator, through the mailbox its requests' outcomes go to."""

    def __init__(self, change: _Change, coordinator: str, session: dict, kept: Path | None = None):
        self._change, self._coordinator = change, coordinator
        # Where the change is kept for questions about it (last_change.py)
        self._kept = kept
        self._who = {"session_id": str(session["session_id"]), "task_id": int(session["task_id"])}
        self._lock: Path | None = None
        self._commit = ""
        self._proved: dict[str, Any] = {}

    def _push(self, facts: dict, said: str, if_gone: Path | None = None) -> str | None:
        from modulus.terminal.sessions.outcomes import push_merge

        said = "\n\n".join(part for part in (said.strip(), *self._notes(facts)) if part)
        return push_merge(self._coordinator, self._change.branch, facts, said, if_gone=if_gone, **self._who)

    def _notes(self, facts: dict) -> Iterator[str]:
        """How to go on with work that is still on its branch, and where the files left out of the commit are."""
        change = self._change
        if not facts["merged"] and facts.get("branch"):
            bring = f"git merge --squash {change.branch}"
            if change.base:
                # Without the person's uncommitted files it started from. Once the origin branch was merged into it, its
                # commits after them aren't only its own, and one is a merge: then what it changed since both
                own = f"{change.base[:12]}..{change.branch}"
                updated = git(change.orig_ws, "rev-list", "--merges", "-n1", own).stdout.strip()
                bring = (f"git diff --binary {change.since[:12]} {change.branch} | git apply --3way" if updated
                         else f"git cherry-pick --no-commit {own}")
            fine = ("Nothing is wrong with the change: the checkout is in its way. Once that's settled, go on"
                    if str(facts.get("why_not_merged", "")).startswith(PERSON_SIDE) else "To go on")
            yield (f"{fine} with a new request to a worker: it starts from {change.orig_br}, and `{bring}` brings this "
                   f"change in.")
        if change.held:
            listed = ", ".join(f"{name} ({why})" for name, why in change.held.items())
            here = [name for name in change.held if (change.root / name).is_file()]
            yield (f"New files left out of the commit: {listed}. "
                   + (f"In {change.root}, uncommitted: {', '.join(here)}." if here else
                      f"They were copied to {change.orig_ws}, uncommitted, for the person to decide."))

    def queued(self, lock: Path) -> None:
        """It joined the queue: leave what is to be told if this process dies before the merge has ended."""
        self._lock = lock
        problem = self._push(
            _not_merged("the worker's session ended without closing, before its merge did", self._change.branch,
                        str(self._change.root)),
            f"It may have been cut off while it landed: `git log {self._change.orig_br}` shows whether it did, and "
            f"`git stash list` whether uncommitted work in {self._change.orig_ws} was put aside for it.", if_gone=lock)
        if problem:
            raise OSError(problem)

    def landed(self, commit: str) -> None:
        self._commit, self._proved = commit, _proof(self._change.files)
        self._push(self._merged(), "The worker's session ended right after that.", if_gone=self._lock)

    def _merged(self) -> dict:
        return {"merged": True, "branch": self._change.orig_br, "commit": self._commit, **self._proved}

    def ended(self, outcome: tuple[dict, str]) -> None:
        facts, said = outcome
        if self._commit and not facts.get("merged"):
            # Something broke after it landed
            facts, said = self._merged(), f"Then: {facts.get('why_not_merged')}. {said}"
        last_change.settled(self._kept, self._change.branch,
                            {key: value for key, value in facts.items() if key not in ("tests", "files")})
        problem = self._push(facts, said)
        if problem:
            raise OSError(problem)


def _own_files(orig_br: str, base: str | None) -> list[str]:
    """The files the branch's own commits changed: neither the person's snapshot nor what it merged from the origin."""
    def names(since: str) -> set[str]:
        return set(git_names("diff", "--name-only", "-z", "--no-renames", since) or [])
    changed = names(f"{orig_br}...HEAD")
    return sorted(changed & names(f"{base}..HEAD") if base else changed)


def _leave_uncommitted(answer: str, branch: str, orig_ws: str, orig_br: str, base: str | None, why: str,
                       held: dict[str, str], caches: list[str]) -> tuple[str, dict]:
    """
    Apply the branch's change to the person's working tree, uncommitted, as the request asked (or may have: `why`): the
    answer, and what became of the work (see _not_merged).
    """
    from modulus.core.git.worktree import apply_flow_branch

    files, error = apply_flow_branch(orig_ws, orig_br, branch, base)
    if error:
        return (f"{answer}\n\nYou asked not to commit, and putting the change in your working tree failed: {error}. "
                f"It's kept on branch {branch}."), _not_merged(
                    f"the request said not to commit, and applying it to the checkout failed: {error}", branch)
    _hand_over(held, caches, orig_ws)
    _run(["git", "checkout", "-q", "--detach"], 30)
    _run(["git", "-C", orig_ws, "branch", "-D", branch], 30)
    names = ", ".join(files[:8]) + (f" and {len(files) - 8} more" if len(files) > 8 else "")
    note = f"Left in your working tree, uncommitted, as you asked: {names or 'no files'}."
    if why:
        git_there = f"git -C {shlex.quote(orig_ws)}"
        note += (f" That's the likelier reading, but not certain: {why}. To commit it, run "
                 f"`{git_there} add -- {shlex.join(files)} && {git_there} commit`.")
    return (f"{answer}\n\n{note}" if answer else note,
            _not_merged("applied uncommitted to the checkout, as the request asked" + (f" (not certain: {why})" if why else ""),
                        worktree=orig_ws))


# How merge_flow_branch starts a refusal that comes from the person's checkout rather than from the change
PERSON_SIDE = ("Origin checkout (", "Could not stash", "Uncommitted changes in", "The change needs your uncommitted files")


def _hand_over(files: dict[str, str], caches: list[str], origin: str) -> list[str]:
    """
    Move files left out of the commit into the person's working tree (never over a file of theirs), and delete
    the caches: the worktree is then clean, so it isn't kept for unfinished work.
    """
    root, moved = workspace(), []
    for rel in files:
        target = Path(origin) / rel
        if target.exists() or not (root / rel).is_file():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(root / rel), target)
        moved.append(rel)
    for rel in caches:
        (root / rel).unlink(missing_ok=True)
    return moved


def _asks_before_merging() -> bool:
    return (_var("MERGE_APPROVAL") or "off").lower() == "ask"


def _merge_decision(branch: str, origin_branch: str, since: str) -> tuple[str, str] | None:
    """
    With MERGE_APPROVAL = "ask", the person decides before a change merges into their branch: None to merge,
    ("kept", why) to leave it on its branch, or ("fix", their words) for the lead to act on. Only a choice as it's
    offered, or a plain yes (APPROVALS), decides: "keep going, fix the name first" is an instruction. With no one to
    ask, it stays on its branch rather than merging unseen.
    """
    from modulus.core.resources.human import NoOneToAsk

    if not _asks_before_merging():
        return None
    stat = _run(["git", "diff", "--stat", f"{since}..HEAD"], 30)[1].strip()
    keep = (f"Left on branch {branch}, not merged into {origin_branch}. Look at it with `git diff "
            f"{origin_branch}...{branch}`, and merge it with `git merge {branch}`.")
    yes, no = "merge", "keep it on its branch"
    try:
        choice = ask_user(f"Merge these changes into {origin_branch}?\n\n{clip_middle(stat, 3000)}", [yes, no])
    except NoOneToAsk:
        return ("kept", keep)
    picked = choice.strip().lower()
    if picked in (yes, "merge it") or picked in APPROVALS:
        return None
    if picked == no:
        return ("kept", keep)
    return ("fix", choice.strip())


def give_up(text: str, ctx) -> str:
    """
    Flow step when the rounds of fixing run out. A person watching decides: keep going, leave the failures
    as known issues, or stop; their own words go to the lead agent with another set of rounds. With nobody
    to ask it stops. JSON with "verdict" ("continue", "known" or "stopped"), and for "stopped" the "answer":
    why, and the branch keeping the work.
    """
    from modulus.core.resources.human import can_ask_now

    lead = (ctx.outputs.get("lead") or "") if ctx is not None else ""
    branch = _run(["git", "branch", "--show-current"], 10)[1].strip() if _is_git() else ""
    try:
        data = json.loads(text) if text else {}
    except ValueError:
        data = {}
    failures: list[str] = []
    if isinstance(data, dict) and (data.get("summary") or data.get("command")):
        details = (f"The checks still fail after every round of fixing (`{data.get('command') or 'check'}`): "
                   f"{data.get('summary') or ''}")
        failures = [str(f) for f in data.get("new_failures") or []]
        if failures:
            details += "\n\nNew failures:\n" + "\n".join(f"- {f}" for f in failures[:20])
            if len(failures) > 20:
                details += f"\n- and {len(failures) - 20} more"
        # The summary says why; they can be left as known issues like the new ones
        failures += [str(f) for f in data.get("not_compared") or []]
    else:
        data = {}
        details = "The flow reached its round limit before the changes could be checked and merged."
    if ctx is not None and can_ask_now():
        more, known, stop = "keep fixing", "leave them as known issues and carry on", "stop here"
        said = ask_user(f"{details}\n\nKeep going?", [more, known, stop] if failures else [more, stop]).strip()
        if failures and said == known:
            _baseline.setdefault(workspace(), {})["known"] = sorted(_known() | set(failures))
            ctx.more_rounds()
            return json.dumps({"verdict": "known", "known_issues": failures})
        if said.lower().rstrip(".!") not in ("", "no", "stop", stop):
            ctx.more_rounds()
            note = "The person was asked and wants you to keep going."
            if said != more:
                note = f"The person was asked how to go on, and said: {said}"
            return json.dumps({**data, "verdict": "continue", "note": note})
    failing = " ".join(str(data.get("summary") or "").split())[:500]
    facts = _not_merged(("the checks still fail" + (f": {failing}" if failing else "")) if data else
                        "the rounds of fixing ran out before it could be checked and merged", branch)
    changed = changed_files_since_baseline() or []
    note_outside(changed)
    _tell_merge(ctx, {**facts, **_proof(changed)})
    _keep_change(ctx, facts)
    where = f"on branch `{branch}`" if branch else "in the workspace"
    parts = [lead, "---", details, f"The changes were kept {where} (`git diff` shows them), and your next message "
                                   f"here carries on from them. Tell me how to proceed.",
             rewind.outside_note()]
    return json.dumps({"verdict": "stopped", "answer": "\n\n".join(p for p in parts if p)})


def merge_to_origin() -> str:
    """
    Merge the current isolated flow branch into the user's origin branch and delete the flow branch.
    Serializes merges across concurrent sessions and /parallel tasks, and safely stashes/restores
    uncommitted changes in the origin checkout. Commit your tested changes on the flow branch first.
    """
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE
    from modulus.core.resources.flow import merge_flow_branch

    orig_ws = ORIGIN_WORKSPACE.get()
    orig_br = ORIGIN_BRANCH.get()
    if not orig_ws or not orig_br:
        return "Not running in an isolated flow worktree; nothing to merge."
    if not _is_git():
        return "Workspace is not a git repository."
    if why := on_hold():
        return f"Not merged: {why}. It stays on its branch."
    branch = _run(["git", "branch", "--show-current"], 10)[1].strip()
    if branch == orig_br:
        return f"Current branch ({branch}) is not a separate flow branch."
    status = _run(["git", "status", "--porcelain"], 30)[1].strip()
    if status:
        return "Uncommitted changes remain in the flow worktree; commit them before calling merge_to_origin."
    if not branch:
        # A detached HEAD (after merging main in, or a review round) holds commits no branch points at:
        # give them a branch so they're merged and never lost.
        sha = _run(["git", "rev-parse", "--short", "HEAD"], 10)[1].strip()
        branch = f"modulus/detached-{sha}"
        code, out = _run(["git", "checkout", "-b", branch], 30)
        if code != 0:
            return f"Could not put the detached HEAD on a branch: {out.strip()}"
    ok, msg = merge_flow_branch(orig_ws, orig_br, branch, worktree=str(workspace()), verify=_verify_merged,
                                base=ORIGIN_BASE.get())
    flaky = _flaky_note()
    return (msg if ok else f"Merge failed: {msg}") + (f"\n\n{flaky}" if flaky else "")
