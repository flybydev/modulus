# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The flow's merge step: whether the request's change is merged at all, its commit, and its merge (land.py), which goes on
after the request for a session that reports to a coordinator.
"""

import contextvars
import copy
import json
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from code_tools.checks.evidence import with_checks
from code_tools.checks.running_tests import known_failures
from code_tools.coordination.ownership import note_outside
from code_tools.git import last_change, rewind
from code_tools.git.change_report import (
    EARLIER_REQUEST,
    NOTHING_CHANGED,
    current_branch,
    keep_change,
    merge_proof,
    not_merged,
    tell_merge,
)
from code_tools.git.change_since import changed_files_since_baseline
from code_tools.git.coauthor import author_args, coauthor_trailer_args
from code_tools.git.commit_intent import full_run_at_merge, hold_branch, stays_uncommitted
from code_tools.git.commit_step import choose_message, unfold_leftovers
from code_tools.git.held_back import gate_new_files
from code_tools.git.land import (
    PERSON_SIDE,
    CommittedChange,
    branch_for_detached,
    hand_over_files,
    land_change,
    leave_uncommitted,
    merge_ended,
    paragraphs,
    sent_back_to_fix,
)
from code_tools.git.stopped_work import held_back, on_hold
from code_tools.routing import APPROVALS
from code_tools.state import baselines, git_names, is_git, project_var, run_program, tree_state, workspace
from code_tools.stopping import after_request, merge_in_time, watch_step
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
    with merge_in_time(ctx):
        result = _merge(text, ctx, rejected, files)
    data = json.loads(result)
    if data.get("merge"):
        if data["verdict"] != "queued":      # that one is kept before its merge can end
            keep_change(ctx, data["merge"])
        data["merge"].update(merge_proof(files))
        note_outside(files)
        result = json.dumps(data)
    tell_merge(ctx, data.get("merge"))
    if rejected:
        data["commit_message"] = rejected
        result = json.dumps(data)
    note = rewind.outside_note()
    if not note:
        return result
    if data["verdict"] not in ("fix", "recheck"):    # those come back here
        data["answer"] = paragraphs(data["answer"], note)
    return json.dumps(data)


def _merge(text: str, ctx, rejected: dict, files: list[str]) -> str:
    """
    Flow step: commit uncommitted work in the isolated worktree and merge the flow branch into the
    origin branch. Returns JSON with "verdict" ("merged", "nothing", "recheck", or "fix") and "answer".
    A merge that runs out of time (see merge_in_time) is "nothing", with where the work is in the answer. For a session
    that reports to a coordinator it's "queued": the merge goes on after the request (see _queue_merge).
    When the request ends here, "merge" holds what became of its work: `merged`, and the `commit` and `branch` it's on,
    or `why_not_merged` and the `branch` or folder (`worktree`) that has it, if any.
    `rejected` is filled in when a message of the commit agent's was: each one with why, and the subject used instead.
    `files` gets the files of the change, once it's known that there is one (for merge_proof).
    """
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE

    watch_step(ctx)
    quick = getattr(ctx, "step", "") == "merge_quick"
    answer = _said_so_far(text, ctx, quick)
    orig_ws = ORIGIN_WORKSPACE.get()
    orig_br = ORIGIN_BRANCH.get()
    before = baselines.get(workspace(), {})
    before.pop("merge_run", None)
    if not orig_ws or not orig_br or not is_git():
        files += changed_files_since_baseline() or []
        return merge_ended("nothing", with_checks(answer), not_merged(
            "it worked in the folder itself, with no branch to merge", worktree=str(workspace())))

    root = workspace()
    # Started from a snapshot of the person's uncommitted files: the snapshot isn't the change
    base = ORIGIN_BASE.get()
    start = before.get("start")
    # Before the leftovers are taken apart: that's no change of this request
    untouched = bool(start and on_hold() and tree_state() == start)
    unfold_leftovers(base or orig_br)
    status = run_program(["git", "status", "--porcelain"], 30)[1].strip()
    ahead_out = run_program(["git", "rev-list", "--count", f"{base or orig_br}..HEAD"], 10)[1].strip()
    has_commits = ahead_out.isdigit() and int(ahead_out) > 0
    if not status and not has_commits:
        began = before.get("began") or before.get("snapshot")
        if began and landed_by_hand(root, orig_br, began):
            return merge_ended("merged", paragraphs(with_checks(answer), f"This work is already on {orig_br}: there was nothing "
                                                                      "left to merge."),
                          {"merged": True, "branch": orig_br, "commit": run_program(["git", "rev-parse", orig_br], 10)[1].strip()})
        return merge_ended("nothing", answer, not_merged(NOTHING_CHANGED))
    request = str(getattr(ctx, "request", "") or "")
    branch = current_branch()
    stays = held_back(request.partition(EARLIER_REQUEST)[0], branch, orig_br, untouched)
    # This request changed nothing: what's on the branch is an earlier request's unmerged work, which waits to be asked
    # for rather than going in with an answer to something else
    earlier = bool(has_commits and not status and start and tree_state() == start)
    if earlier:
        waits, why = ("", "") if stays else stays_uncommitted(
            request, _own_files(orig_br, work_start(root, orig_br, base) if base else None), earlier)
        if stays or waits:
            note = f"Earlier unmerged work is still on {branch} (`git diff {orig_br}...{branch}` shows it): " + (
                f"{stays}." if stays else
                f"{why and why + '. To have it merged, '}say \"merge it\" to merge it into {orig_br}.")
            return merge_ended("nothing", paragraphs(answer, note), not_merged(
                stays or f"{NOTHING_CHANGED}, and an earlier request's work still isn't merged", branch))

    state = tree_state()
    due = bool(before.get("full_run_due"))
    if state and before.get("checked_state") != state \
            or due and not full_run_at_merge(ctx, changed_files_since_baseline() or []):
        # The files changed since the check, or a setting did and the merge won't run what the check left to it
        return json.dumps({"verdict": "recheck", "answer": answer})

    held: dict[str, str] = {}
    caches: list[str] = []
    left_out = ""
    if status:
        caches, held, unclear = gate_new_files()
        if held:
            note = ", ".join(f"{f} ({why})" for f, why in held.items())
            left_out = (f"\n\nNew files left out of the commit, copied to your working tree uncommitted for you to "
                        f"decide: {note}{f'. {unclear}' if unclear else ''}")
            answer += left_out
        if _stage(left_out=[*caches, *held]):
            code, said = _commit(text, ctx, quick, request, rejected)
            if code != 0:
                return sent_back_to_fix(answer, "git commit", f"Could not commit changes: {said}", branch, said)
            answer = paragraphs(answer, said)
        elif not has_commits:
            answer = paragraphs(answer, hand_over_files(held, caches, orig_ws))
            files += held
            return merge_ended("nothing", answer, not_merged(
                "it only made new files that were left out of the commit, uncommitted in the checkout",
                worktree=orig_ws) if held else not_merged(NOTHING_CHANGED))
    if not branch:
        branch, problem = branch_for_detached()
        if problem is not None:
            return sent_back_to_fix(answer, "git checkout", f"Could not put detached HEAD on a branch: {problem}", branch, problem)
    if branch == orig_br:
        files += changed_files_since_baseline() or []
        tip = run_program(["git", "rev-parse", "HEAD"], 10)[1].strip()
        return merge_ended("nothing", with_checks(answer), {"merged": True, "commit": tip, "branch": branch})

    since = work_start(root, orig_br, base)
    files += _own_files(orig_br, since if base else None)
    where, why = ("", "") if stays else stays_uncommitted(request, files, earlier)
    if not stays:
        hold_branch(branch, (why or "the request asked not to commit it") if where else "")
    if where == "branch":
        stays = f"{why}. To have it merged, send \"merge it\""
    if stays:
        answer = paragraphs(answer, hand_over_files(held, caches, orig_ws))
        return merge_ended("nothing", paragraphs(with_checks(answer),
                                             f"Left on branch {branch}, not merged into {orig_br}: {stays}."),
                      not_merged(stays, branch))
    if where:
        said, facts = leave_uncommitted(with_checks(answer), branch, orig_ws, orig_br, base, why, held, caches)
        return merge_ended("nothing", said, facts)
    decided = _merge_decision(branch, orig_br, since)
    if decided is not None:
        verdict, said = decided
        if verdict == "fix":
            return sent_back_to_fix(answer, "merge approval", f"The person didn't merge it yet, and said: {said}", branch, said)
        answer = paragraphs(answer, hand_over_files(held, caches, orig_ws))
        return merge_ended("nothing", paragraphs(with_checks(answer), said), not_merged(
            'left on its branch for the person to merge (MERGE_APPROVAL = "ask")', branch))
    since, tree = run_program(["git", "rev-parse", f"{since}^{{commit}}", "HEAD^{tree}"], 10)[1].split()[-2:]
    # A full run at the check counts only for exactly the files being merged: not when some were left out of the commit,
    # or a commit hook changed them
    due = due or before.get("full_tree", tree) != tree
    change = CommittedChange(answer, branch, orig_ws, orig_br, base, root, held, caches, left_out, since, due, tuple(files))
    return _queue_merge(change, ctx) or land_change(change, ctx)


def _said_so_far(text: str, ctx, quick: bool) -> str:
    """The answer the merge's own words are added to: what the agent said, and the failures the person chose to leave."""
    if ctx is None:
        answer = text or ""
    else:
        answer = ("" if quick else ctx.outputs.get("lead")) or ctx.outputs.get("quick") or ""
    if known_failures():
        answer += "\n\nLeft failing as known issues, as you chose:\n" + "\n".join(f"- {name}" for name in sorted(known_failures()))
    return answer


def _stage(left_out: list[str]) -> bool:
    """Stage all changes but these new files: whether that leaves anything to commit."""
    run_program(["git", "add", "-A"], 60)
    if left_out:
        run_program(["git", "reset", "-q", "--", *left_out], 60)
    return run_program(["git", "diff", "--cached", "--quiet"], 30)[0] != 0


def _commit(text: str, ctx, quick: bool, request: str, rejected: dict) -> tuple[int, str]:
    """Commit what's staged: git's exit code, and what it said when it failed, else what to say of the message."""
    message, wrong = choose_message(text, ctx, quick, request, rejected)
    code, out = run_program(["git", *author_args(), "commit", *coauthor_trailer_args(message), "-m", message], 60)
    return code, wrong if code == 0 else out.strip()


def _own_files(orig_br: str, base: str | None) -> list[str]:
    """The files the branch's own commits changed: neither the person's snapshot nor what it merged from the origin."""
    def names(since: str) -> set[str]:
        return set(git_names("diff", "--name-only", "-z", "--no-renames", since) or [])
    changed = names(f"{orig_br}...HEAD")
    return sorted(changed & names(f"{base}..HEAD") if base else changed)


def _asks_before_merging() -> bool:
    return (project_var("MERGE_APPROVAL") or "off").lower() == "ask"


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
    stat = run_program(["git", "diff", "--stat", f"{since}..HEAD"], 30)[1].strip()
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


# How long a queued merge may work (seconds), its waits for its turn, the locks and the test slot not counted, nor its
# pytest runs, which have limits of their own (suite_watch): with another test command, two runs of the whole suite of up
# to TEST_TIMEOUT each, as the merge step's own limit in flows/coding.toml
QUEUED_MERGE_SECONDS = 2100


def _conflicting_files(change: CommittedChange) -> list[str]:
    """
    The files in which a committed change conflicts with the origin branch as it is now, for the lead to settle. None
    when that can't be told, or when it isn't the lead's to settle: then the merge finds out, and says so.
    """
    from modulus.core.git.merging import flatten_merges, replay_after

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
            start, target, problem = flatten_merges(folder, change.orig_br, head, branch, base)
            if not problem:
                files = replay_after(folder, head, target, start or base, None)[2]
        return [] if not files or already_on(folder, head, branch, base) else files
    except Exception as exc:
        print(f"[modulus] warning: couldn't tell whether {branch} conflicts with {change.orig_br}, so its merge will: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return []


def _conflicts_ahead(queued, change: CommittedChange) -> str:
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


def _queue_merge(change: CommittedChange, ctx) -> str | None:
    """
    For a session that reports to a coordinator: queue the merge of a committed change (modulus/core/git/merge_queue.py),
    which goes on after the request and takes over its worktree. How it ends is told to the coordinator, not to the
    lead: a failure's fix is a request of its own. A change that conflicts with the origin branch already isn't queued:
    it goes back to the lead. The merge step's JSON, or None when the merge belongs in the request: no coordinator, no
    worktree of its own to leave it, MERGE_APPROVAL = "ask", or a queue that can't be written.
    """
    from modulus.core.git import merge_queue
    from modulus.core.git.flow_worktree import current_flow_worktree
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
        return sent_back_to_fix(change.answer, "merge", why, change.branch, why)
    # The merge's own copy: it reads whether the full run is due, and notes that run and its flaky tests
    info = copy.deepcopy(baselines.get(change.root, {}))
    teller = _Teller(change, coordinator.session_id, session, last_change.file_of(ctx))

    def work(stopped: Callable[[], bool]) -> tuple[dict, str]:
        after_request.set(True)
        with tree.entered(), with_session_context(**session):
            baselines[change.root] = info
            try:
                facts, said = _land_queued(change, stopped, teller.landed)
                return {**facts, **merge_proof(change.files)}, said
            finally:
                baselines.pop(change.root, None)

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
    facts = {**not_merged("it's queued to merge", change.branch, str(change.root)), "queued": True}
    keep_change(ctx, facts)
    tree.hand_over()
    queued.start(tree.released)
    after = f", after {queued.ahead} other merge{'' if queued.ahead == 1 else 's'}" if queued.ahead else ""
    note = (f"Queued to merge: branch {change.branch} merges into {change.orig_br}{after}. How it went comes in a "
            f"report of its own.{_conflicts_ahead(queued, change)}")
    answer = change.answer
    if change.left_out:
        copied = "copied to your working tree uncommitted"
        answer = answer.replace(change.left_out, change.left_out.replace(copied, f"{copied} once it merges"))
    return merge_ended("queued", paragraphs(with_checks(answer), note), facts)


def _land_queued(change: CommittedChange, stopped: Callable[[], bool], on_landed: Callable[[str], None]) -> tuple[dict, str]:
    """Land a queued change when its turn comes: what became of it (see not_merged), and the rest of what to say."""
    from modulus.core.git.worktree import remove_worktree, uncommitted_files

    where = (change.branch, str(change.root))
    if _asks_before_merging():
        return not_merged('MERGE_APPROVAL was set to "ask" while it was queued, so the person decides', *where), ""
    ctx = SimpleNamespace(timeout=QUEUED_MERGE_SECONDS, stopped=stopped)
    with merge_in_time(ctx):
        # The request's answer has the lead's words already
        done = json.loads(land_change(replace(change, answer="", left_out=""), ctx, on_landed))
    if done["verdict"] == "fix":
        # Its first line says what failed; the tests or the conflict follow it
        why = done["summary"].splitlines()[0]
        facts, said = not_merged(why, *where), "" if why == done["summary"] else done["summary"]
        said = paragraphs(said, done["answer"])
    else:
        facts, said = done["merge"], done["answer"]
    if done["verdict"] != "merged":
        # The folder stays with the work in it, and nothing that would keep it from being tidied away one day
        hand_over_files({}, change.caches, change.orig_ws)
        facts = {**facts, "worktree": str(change.root)}
    elif not uncommitted_files(str(change.root)):       # a held-back file the checkout has one of its own for stays here
        remove_worktree({"path": str(change.root), "repo_root": change.orig_ws})
    return facts, said


class _Teller:
    """What a queued merge tells the coordinator, through the mailbox its requests' outcomes go to."""

    def __init__(self, change: CommittedChange, coordinator: str, session: dict, kept: Path | None = None):
        self._change, self._coordinator = change, coordinator
        # Where the change is kept for questions about it (last_change.py)
        self._kept = kept
        self._who = {"session_id": str(session["session_id"]), "task_id": int(session["task_id"])}
        self._lock: Path | None = None
        self._commit = ""
        self._proved: dict[str, Any] = {}

    def _push(self, facts: dict, said: str, if_gone: Path | None = None) -> str | None:
        from modulus.core.sessions.outcomes import push_merge

        said = paragraphs(said.strip(), *self._notes(facts))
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
            not_merged("the worker's session ended without closing, before its merge did", self._change.branch,
                        str(self._change.root)),
            f"It may have been cut off while it landed: `git log {self._change.orig_br}` shows whether it did, and "
            f"`git stash list` whether uncommitted work in {self._change.orig_ws} was put aside for it.", if_gone=lock)
        if problem:
            raise OSError(problem)

    def landed(self, commit: str) -> None:
        self._commit, self._proved = commit, merge_proof(self._change.files)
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
