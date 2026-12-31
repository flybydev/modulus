# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The commands about what requests changed: /diff shows it, /review keeps or takes back each hunk, /undo and /rewind go
back to before a request, and /pr puts the work into a pull request. The files themselves are the business of the
functions the terminal node names (`diff`, `revert`, `undo`).
"""

import os
import re
import time
from pathlib import Path
from typing import Any

from rich.padding import Padding
from rich.text import Text

from modulus.terminal.host import ChatHost


class ChangesMixin(ChatHost):
    def _changes_hook(self) -> Any:
        """The terminal node's `diff` function (what a request changed), or None when the deployment has none."""
        return self._hook("diff")

    def review_hunks(self, task: Any = None) -> None:
        """
        /review: what the last request changed, one hunk at a time, keeping or taking back each. The ones taken
        back go to the terminal node's `revert` function, which puts them back in the files.
        """
        from modulus.core.git import hunks
        from modulus.terminal.screen.formatting import DONE, diff_lines

        target = self._active_task(task)
        out = self._task_console(target)
        requests = target.requests if target is not None else []
        diff_fn, revert_fn = self._changes_hook(), self._hook("revert")
        if not requests or diff_fn is None or revert_fn is None:
            out.print(Text("  Nothing to review yet" if not requests else "  This deployment can't review changes",
                           style="dim"))
            return
        sid = getattr(target, "session_id", None) or getattr(self, "session_id", None)
        tid = target.id if target is not None else 1
        with self._session_context(tid):
            files = hunks.parse(str(diff_fn(float(requests[-1]["started"]), sid) or ""))
        total = sum(len(f.hunks) for f in files)
        if not total:
            out.print(Text("  The last request changed no files that are still changed", style="dim"))
            return
        width = max(20, self.console.width - 4)
        choices = ["keep", "take back", "keep the rest", "take back the rest"]
        undo: list[hunks.FileDiff] = []
        rest: str | None = None
        n = 0
        try:
            for f in files:
                chosen = hunks.FileDiff(f.old_path, f.new_path)
                for hunk in f.hunks:
                    n += 1
                    if rest is None:
                        rows, added, removed = diff_lines(hunks.patch([hunks.FileDiff(f.old_path, f.new_path,
                                                                                      [hunk])]), width)
                        out.print(Text.assemble(("⏺ ", "bold"), (f.path, "bold"), f"  hunk {n} of {total}  ",
                                                (f"+{added}", f"bold {DONE}"), " ", (f"-{removed}", "bold red")))
                        for row in rows:
                            out.print(Padding(row, (0, 0, 0, 2)))
                        picked = self._pick(target, f"Hunk {n} of {total} in {f.path}:", choices)
                        if picked is None:
                            raise KeyboardInterrupt
                        if picked.endswith("the rest"):
                            rest = picked
                        take = picked.startswith("take back")
                    else:
                        take = rest.startswith("take back")
                    if take:
                        chosen.hunks.append(hunk)
                undo.append(chosen)
        except KeyboardInterrupt:
            out.print(Text("  Review stopped: nothing was taken back", style="dim"))
            return
        if not any(f.hunks for f in undo):
            out.print(Text(f"  Kept all {total} hunks", style="dim"))
            return
        with self._session_context(tid):
            said = str(revert_fn(hunks.patch(undo)) or "")
        out.print(Text("  " + said.replace("\n", "\n  "), style="dim"))

    def show_diff(self, task: Any = None) -> None:
        """/diff: what the focused task's last request changed, file by file, as the chat shows a tool's edits."""
        from modulus.terminal.screen.formatting import DONE, diff_lines

        target = self._active_task(task)
        out = self._task_console(target)
        requests = target.requests if target is not None else []
        if not requests:
            out.print(Text("  No request yet", style="dim"))
            return
        fn = self._changes_hook()
        if fn is None:
            out.print(Text("  This deployment can't show what a request changed", style="yellow"))
            return
        sid = getattr(target, "session_id", None) or getattr(self, "session_id", None)
        since = float(requests[-1]["started"])
        try:
            with self._session_context(target.id if target is not None else 1):
                shown = str(fn(since, sid) or "")
        except Exception as e:
            out.print(Text(f"  Couldn't show the changes: {e}", style="yellow"))
            return
        chunks = [c for c in re.split(r"(?m)^(?=--- )", shown) if c.strip()]
        if not any(c.startswith("--- ") for c in chunks):
            out.print(Text("  " + shown.strip(), style="dim"))
            return
        width = max(20, self.console.width - 4)
        for chunk in chunks:
            if not chunk.startswith("--- "):
                out.print(Text("  " + chunk.strip(), style="dim"))
                continue
            lines = chunk.splitlines()
            name = next((line[6:] for line in lines[:2] if line.startswith("+++ b/")), "") or \
                next((line[6:] for line in lines[:1] if line.startswith("--- a/")), "")
            rows, added, removed = diff_lines(chunk, width)
            header = Text.assemble(("⏺ ", "bold"), (name, "bold"), "  ", (f"+{added}", f"bold {DONE}"), " ",
                                   (f"-{removed}", "bold red"))
            out.print(header)
            for row in rows:
                out.print(Padding(row, (0, 0, 0, 2)))

    def open_pr(self, task: Any = None) -> None:
        """/pr: push the branch the focused task's work is on, and open its pull request or update the open one."""
        from modulus.core.git import github_pr

        target = self._active_task(task)
        out = self._task_console(target)
        if not self.interactive and getattr(self, "_textual_app", None) is None:
            out.print(Text("  /pr asks before it pushes, and there's no one to ask here", style="yellow"))
            return
        sid = getattr(target, "session_id", None) or getattr(self, "session_id", None)
        cwd = Path(os.environ.get("MODULUS_CWD") or os.getcwd())
        store = getattr(self.deployment, "run_store", None)
        run = github_pr.quiet_runner
        try:
            work = github_pr.chat_work(store.list() if store is not None else [], sid, cwd, runner=run)
            plan = github_pr.plan_pr(work, cwd, runner=run)
            uncommitted = len(github_pr.git_status_porcelain(cwd, runner=run).splitlines())
            out.print(Text(f"  {plan.branch} ({work.where})"))
            for line in plan.commits[:10]:
                out.print(Text(f"    {line}", style="dim"))
            if len(plan.commits) > 10:
                out.print(Text(f"    and {len(plan.commits) - 10} more commits", style="dim"))
            if uncommitted:
                out.print(Text(f"  {uncommitted} uncommitted file(s) in your working tree won't be in it", style="yellow"))
            if plan.open_pr is None:
                out.print(Text(f"  Title: {plan.title}"))
                shown, then = plan.body, f"open a pull request into {plan.base}"
            else:
                shown, then = plan.block, f"update pull request #{plan.open_pr['number']}"
            for line in shown.splitlines():
                if line.strip() and not line.startswith("<!--"):
                    out.print(Text(f"    {line}", style="dim"))
            where = plan.target.remote if plan.target.branch == plan.branch else \
                f"{plan.target.remote}/{plan.target.branch}"
            was = target.status if target is not None else None
            answer = self._pick(target, f"Push {plan.branch} to {where} and {then}?", ["yes", "no"])
            if target is not None and was not in ("running", "waiting"):
                # Asking marked the task as running, which would leave it so (see profile_command)
                with self._input_lock:
                    target.status = was
            if answer != "yes":
                out.print(Text("  Nothing was pushed", style="dim"))
                return
            out.print(Text("  Pushing...", style="dim"))
            out.print(Text("  " + github_pr.submit_pr(plan, cwd, confirmed=True, runner=run)))
        except github_pr.PRError as e:
            out.print(Text("  " + str(e).replace("\n", "\n  "), style="yellow"))

    def undo(self, task: Any = None) -> None:
        """Take back the last request: its turns leave the memories and its file changes are put back."""
        target = self._active_task(task)
        requests = target.requests if target is not None else []
        if not requests:
            last = target.last if target is not None else self.last
            if last is None and (target is None or target.id == 1):
                last = self.last
            if last is None:
                self._task_console(target).print(Text("  Nothing to undo yet", style="dim"))
                return
            requests.append({"started": last.started, "text": "", "at": last.started})
        self.rewind(target, len(requests) - 1, "both")

    def rewind(self, task: Any, request_index: int, mode: str = "both") -> None:
        """
        Go back to before the request at `request_index` of the task's list (and every later one).
        mode is "both", "conversation" (agents forget the requests) or "code" (the terminal node's
        `undo` function puts changed files back).
        """
        target = self._active_task(task)
        out = self._task_console(target)
        requests = target.requests if target is not None else []
        if not 0 <= request_index < len(requests):
            out.print(Text("  Nothing to rewind to", style="dim"))
            return
        sid = getattr(target, "session_id", None) or getattr(self, "session_id", None)
        deployment = self.deployment
        since = float(requests[request_index]["started"])
        if mode in ("both", "code"):
            node = deployment.config.nodes.get(self.node)
            hook = node.params.get("undo") if node is not None else None
            if hook:
                from modulus.core.functions import load_function
                try:
                    fn = load_function(str(hook))
                    import inspect
                    takes_session = len(inspect.signature(fn).parameters) >= 2
                    # The hook finds this task's snapshots by the session and task the request ran under
                    with self._session_context(target.id if target is not None else 1):
                        said = fn(since, sid) if takes_session else fn(since)
                    if said:
                        out.print(Text("  " + str(said).replace("\n", "\n  ")))
                except Exception as e:
                    out.print(Text(f"  Files weren't put back: {e}", style="yellow"))
            elif mode == "code":
                out.print(Text("  This deployment can't put files back", style="yellow"))
            if mode == "code":
                # The files are back but the requests stay listed; remember it so a later "both" isn't confusing
                for r in requests[request_index:]:
                    r["code_rewound"] = True
                self._save_session_tasks()
                return
        if mode in ("both", "conversation"):
            forgotten = 0
            seen = set()
            for memories in deployment.memories.values():
                for memory in memories.values():
                    if id(memory) not in seen and hasattr(memory, "forget_since"):
                        seen.add(id(memory))
                        forgotten += memory.forget_since(sid, since)
            n = len(requests) - request_index
            if mode == "conversation":
                pass
            elif all(r.get("code_rewound") for r in requests[request_index:]):
                out.print(Text("  The files of these requests were already put back", style="dim"))
            what = "the last request" if n == 1 else f"{n} requests"
            out.print(Text(f"  Forgot {what} ({forgotten} saved turn{'s' if forgotten != 1 else ''})", style="dim"))
            del requests[request_index:]
            if target is not None:
                target.last = None
                target.said = []    # what they took back asks for nothing any more
            if target is None or target.id == 1:
                self.last = None
            self._save_session_tasks()

    def rewind_picker(self, task: Any = None) -> None:
        """/rewind: choose an earlier request, then what to take back."""
        target = self._active_task(task)
        out = self._task_console(target)
        requests = target.requests if target is not None else []
        if not requests:
            out.print(Text("  Nothing to rewind yet", style="dim"))
            return
        labels = []
        for number, r in zip(range(len(requests), 0, -1), reversed(requests)):
            first = (r.get("text") or "").strip().splitlines()[0:1]
            when = time.strftime("%H:%M:%S", time.localtime(float(r["started"])))
            # The number keeps two requests with the same text apart
            labels.append(f"{number}. {when}  {(first[0] if first else '(request)')[:70]}")
        modes = {"both": "both", "conversation only": "conversation", "code only": "code"}
        picked = self._pick(target, "Rewind to before which request?", labels)
        mode = self._pick(target, "Rewind what?", list(modes)) if picked is not None else None
        if picked is None or mode not in modes:
            out.print(Text("  Rewind cancelled", style="dim"))
            return
        picked_index = labels.index(picked)
        self.rewind(target, len(requests) - 1 - picked_index, modes[mode])
