# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Landing a change committed on its branch: merged into the origin branch once the merged tree passes its checks, or put in
the person's checkout uncommitted. What the merge step (merge_step.py) and a queued merge do last.
"""

import json
import os
import shlex
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from code_tools.checks.evidence import change_evidence, with_checks
from code_tools.checks.verify_merged import flaky_note, verify_merged_tree, verify_rest
from code_tools.git.change_report import current_branch, not_merged
from code_tools.git.stopped_work import no_work_left, on_hold
from code_tools.state import is_git, run_program, workspace
from code_tools.stopping import stop_check

# How merge_flow_branch starts a refusal that comes from the person's checkout rather than from the change
PERSON_SIDE = ("Origin checkout (", "Could not stash", "Uncommitted changes in", "The change needs your uncommitted files")


@dataclass(frozen=True)
class CommittedChange:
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


def paragraphs(*parts: str) -> str:
    return "\n\n".join(part for part in parts if part)


def merge_ended(verdict: str, answer: str, merge: dict) -> str:
    """The merge step's JSON when the request ends here, with what became of its work."""
    return json.dumps({"verdict": verdict, "answer": answer, "merge": merge})


def sent_back_to_fix(answer: str, command: str, summary: str, branch: str, reason: str) -> str:
    """The merge step's JSON when the change goes back to the lead."""
    return json.dumps({"verdict": "fix", "answer": answer, "command": command, "summary": summary, "new_failures": [],
                       "branch": branch, "reason": reason})


def land_change(change: CommittedChange, ctx, on_landed: Callable[[str], None] | None = None) -> str:
    """Merge a committed change into the origin branch: the merge step's JSON (see _merge)."""
    from modulus.core.resources.agent import Stopped
    from modulus.core.resources.flow import merge_flow_branch

    answer, branch, orig_ws, orig_br = change.answer, change.branch, change.orig_ws, change.orig_br
    landed: list[str] = []

    def note_landed(commit: str) -> None:
        landed.append(commit)
        if on_landed is not None:
            on_landed(commit)
    try:
        ok, msg = merge_flow_branch(orig_ws, orig_br, branch, worktree=str(change.root), verify=verify_merged_tree,
                                    base=change.base, stopped=stop_check(), on_landed=note_landed,
                                    verify_rest=verify_rest if change.due else None)
    except Stopped as exc:
        if ctx is None or not getattr(ctx, "timeout", None) or ctx.stopped():
            raise       # the person stopped the request
        # Nothing is handed over to the person's checkout: what was left out of the commit stays with the work (the
        # worktree commits it to the branch when it closes), except the caches
        hand_over_files({}, change.caches, orig_ws)
        if change.left_out:
            answer = answer.replace(change.left_out, change.left_out.replace(
                "copied to your working tree uncommitted", "kept on the branch in a commit of their own"))
        return merge_ended("nothing", paragraphs(
            with_checks(answer), f"not merged: the check timed out; the work is on branch {branch}",
            str(exc) if str(exc) != str(Stopped()) else ""), not_merged("the check timed out", branch))
    answer = paragraphs(answer, flaky_note())
    if not ok and msg.startswith(PERSON_SIDE):
        # Refused by the state of the person's checkout (another branch, their own uncommitted files in the way):
        # nothing the lead can change fixes that, so the answer goes out now and says where the work is
        return merge_ended("nothing", paragraphs(with_checks(answer), f"Not merged yet: {msg}"), not_merged(msg, branch))
    if not ok:
        return sent_back_to_fix(answer, "merge", msg, branch, msg)
    # A queued merge has no brief here: the next request finds the branch without work (baseline)
    no_work_left()
    handed_over = hand_over_files(change.held, change.caches, orig_ws, answer)
    if change.left_out:      # a queued merge's report names the folder they're in itself
        answer = handed_over
    # After its first paragraph: what the repository's merge settings left out
    merged = msg if msg.startswith(("Applied", "Everything on")) else paragraphs(
        f"Merged {branch} into {orig_br}.", msg.partition("\n\n")[2])
    if msg.startswith("Applied"):
        facts = not_merged("applied uncommitted to the checkout, because it needs the uncommitted files there",
                            worktree=orig_ws)
    else:
        facts = {"merged": True, "branch": orig_br, **({"commit": landed[0]} if landed else {})}
    # Paragraphs of their own: the answer is shown as Markdown, which would run single lines together
    return merge_ended("merged", paragraphs(answer, merged, change_evidence(change.since)), facts)


def leave_uncommitted(answer: str, branch: str, orig_ws: str, orig_br: str, base: str | None, why: str,
                       held: dict[str, str], caches: list[str]) -> tuple[str, dict]:
    """
    Apply the branch's change to the person's working tree, uncommitted, as the request asked (or may have: `why`): the
    answer, and what became of the work (see not_merged).
    """
    from modulus.core.git.merging import apply_flow_branch

    files, error, dropped, kept = apply_flow_branch(orig_ws, orig_br, branch, base)
    if error:
        return (f"{answer}\n\nYou asked not to commit, and putting the change in your working tree failed: {error}. "
                f"It's kept on branch {branch}."), not_merged(
                    f"the request said not to commit, and applying it to the checkout failed: {error}", branch)
    answer = hand_over_files(held, caches, orig_ws, answer)
    run_program(["git", "checkout", "-q", "--detach"], 30)
    if not kept:
        run_program(["git", "-C", orig_ws, "branch", "-D", branch], 30)
    names = ", ".join(files[:8]) + (f" and {len(files) - 8} more" if len(files) > 8 else "")
    note = f"Left in your working tree, uncommitted, as you asked: {names or 'no files'}."
    if why:
        git_there = f"git -C {shlex.quote(orig_ws)}"
        note += (f" That's the likelier reading, but not certain: {why}. To commit it, run "
                 f"`{git_there} add -- {shlex.join(files)} && {git_there} commit`.")
    return paragraphs(answer, note, dropped), not_merged(
        "applied uncommitted to the checkout, as the request asked" + (f" (not certain: {why})" if why else ""),
        worktree=orig_ws)


def hand_over_files(files: dict[str, str], caches: list[str], origin: str, answer: str = "") -> str:
    """
    Move files left out of the commit into the person's working tree (never over a file or link of theirs), and delete
    the caches: the worktree is then clean, so it isn't kept for unfinished work. Returns `answer`, which says they were
    copied, corrected for those that couldn't be: the flow commits them to the request's branch when its worktree closes.
    """
    root, kept, copied = workspace(), [], []
    for rel in files:
        target = Path(origin) / rel
        if not (root / rel).is_file():
            continue
        taken = os.path.lexists(target) or any(os.path.lexists(p) and not p.is_dir() for p in target.parents)
        (kept if taken else copied).append(rel)
        if not taken:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(root / rel), target)
    for rel in caches:
        (root / rel).unlink(missing_ok=True)
    if not kept:
        return answer
    return paragraphs(
        answer.replace("commit, copied to your working tree uncommitted for you to decide", "commit, for you to decide"),
        f"Not copied, since something of yours is in that place: {', '.join(kept)}. Yours is as it was, and the new one is "
        f"kept on the request's branch, in a commit of its own."
        + (f" Copied to your working tree, uncommitted: {', '.join(copied)}." if copied else ""))


def branch_for_detached() -> tuple[str, str | None]:
    """
    Put a detached HEAD on a branch of its own: after merging main in, or a review round, it holds commits no branch
    points at, which would be lost. The branch, and what git said when that failed.
    """
    sha = run_program(["git", "rev-parse", "--short", "HEAD"], 10)[1].strip()
    branch = f"modulus/detached-{sha}"
    code, out = run_program(["git", "checkout", "-b", branch], 30)
    return branch, out.strip() if code != 0 else None


def merge_to_origin() -> str:
    """
    Merge the current isolated flow branch into the user's origin branch and delete the flow branch (see
    merge_flow_branch). Commit your tested changes on the flow branch first.
    """
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE
    from modulus.core.resources.flow import merge_flow_branch

    orig_ws, orig_br = ORIGIN_WORKSPACE.get(), ORIGIN_BRANCH.get()
    if not orig_ws or not orig_br:
        return "Not running in an isolated flow worktree; nothing to merge."
    if not is_git():
        return "Workspace is not a git repository."
    if why := on_hold():
        return f"Not merged: {why}. It stays on its branch."
    branch = current_branch()
    if branch == orig_br:
        return f"Current branch ({branch}) is not a separate flow branch."
    if run_program(["git", "status", "--porcelain"], 30)[1].strip():
        return "Uncommitted changes remain in the flow worktree; commit them before calling merge_to_origin."
    if not branch:
        branch, problem = branch_for_detached()
        if problem is not None:
            return f"Could not put the detached HEAD on a branch: {problem}"
    ok, msg = merge_flow_branch(orig_ws, orig_br, branch, worktree=str(workspace()), verify=verify_merged_tree,
                                base=ORIGIN_BASE.get())
    flaky = flaky_note()
    return (msg if ok else f"Merge failed: {msg}") + (f"\n\n{flaky}" if flaky else "")
