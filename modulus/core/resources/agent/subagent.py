# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import contextvars
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any

from modulus.core.crash import scrub_secrets, scrub_value
from modulus.core.git.worktree import _WORKTREE_APPLY_LOCK, _snapshot_working_tree
from modulus.core.resources.agent.helpers import HelperHandle, next_helper_id, register_helper
from modulus.core.resources.agent.loop import CUT_SHORT, MAX_AGENT_DEPTH, WORKSPACE_OVERRIDE, Agent
from modulus.core.resources.human import asking_as, steering
from modulus.core.resources.inbox import current_inbox
from modulus.core.resources.tool import Tool, ToolSpec

# Folders tools fill on their own (caches, environments): not the helper's work, so not worth reporting
_NOISE = ("__pycache__/", ".pytest_cache/", ".ruff_cache/", ".mypy_cache/", "node_modules/", ".venv/", "venv/")


def _ignored_files(folder: str, timeout: float) -> list[str]:
    """Files git ignores in a worktree, caches and environments left out."""
    try:
        out = subprocess.run(["git", "-C", folder, "status", "--porcelain", "--ignored", "--untracked-files=all"],
                             capture_output=True, text=True, timeout=timeout).stdout
    except subprocess.TimeoutExpired:
        return []
    names = [line[3:] for line in out.splitlines() if line.startswith("!! ")]
    return [n for n in names if not any(part in f"/{n}" for part in (f"/{x}" for x in _NOISE))]


# `git apply` names the files it couldn't patch: "patch failed: a.py:3", "a.py: does not match index", ...
CONFLICT_FILE = re.compile(r"(?:patch failed: |error: )([^:\s]+):(?:\d+| does not| already| No such)")
RESULT_TAG = "[delegate result]"


def _diff_stat(numstat: str) -> str:
    """`git diff --numstat` as "2 files, +12 -3" (binary files count as files, without lines)."""
    files = added = removed = 0
    for row in numstat.splitlines():
        parts = row.split("\t")
        if len(parts) < 3:
            continue
        files += 1
        added += int(parts[0]) if parts[0].isdigit() else 0
        removed += int(parts[1]) if parts[1].isdigit() else 0
    return f"{files} file{'s' if files != 1 else ''}, +{added} -{removed}" if files else "no changes"


def _last_tests(agent: Agent) -> str | None:
    """What the helper's last test run said (a tool named for tests), so the caller knows if it ran any."""
    for call in reversed(agent.last_tool_calls):
        if "test" in call.name.lower():
            text = str(call.result or "")
            line = next((ln for ln in text.splitlines() if ln.startswith("Result:")), text.strip().splitlines()[0]
                        if text.strip() else "")
            return scrub_secrets(line.removeprefix("Result:").strip()[:200]) + (" (failed)" if call.is_error else "")
    return None


def _with_result(reply: str | None, result: dict[str, Any]) -> str:
    """
    The helper's answer, then one line the caller can rely on whatever the helper wrote: status (applied,
    no_changes, conflict, or patch when it isn't meant to be applied), files_changed, diff_stat, tests (its last
    test run, or null when it ran none), cut_short (why it had to stop before it was finished) when it was, and
    conflicts or files not applied when there are any.
    """
    return f"{reply or ''}\n\n{RESULT_TAG} {json.dumps(result)}"


def _cut(agent: Agent) -> dict[str, str]:
    return {"cut_short": agent.last_cut_short} if agent.last_cut_short else {}


def _with_cut(reply: str, agent: Agent) -> str:
    """The answer of a helper without a result line, saying so when it had to stop before it was finished."""
    if not agent.last_cut_short:
        return reply
    return f"{reply}\n\n[cut short: {CUT_SHORT[agent.last_cut_short]}, so this answer may be incomplete]"


# How much of an agent's answer its step_done carries, for whoever shows it (characters)
MAX_ANSWER = 20_000


def _nested(where: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    """
    A helper's event as its caller passes it on. One from an agent the helper itself handed work to keeps that
    agent's name and id, and says in `within` which helpers it runs in, outermost first.
    """
    nested = {**where, **event, "depth": event.get("depth", 0) + 1}
    if event.get("helper"):
        nested["within"] = [where["helper"], *event.get("within", [])]
    return nested


def _titled(agent: Any) -> dict[str, Any]:
    """The name people see for it, for the event that says it starts: the others would pass it on to nested agents."""
    return {"title": agent.title} if getattr(agent, "title", None) else {}


def _answer(reply: str | None) -> dict[str, Any]:
    return {"answer": reply[:MAX_ANSWER]} if reply else {}


class AgentTool(Tool):
    """
    Another agent as a tool (`[tool.x] type = "agent"`): the calling agent hands it a task, it works
    on it with its own model, prompt and tools, starting from nothing but the task, and its answer is
    the tool's result. A lead agent on a strong model can hand simple, well-described work to agents
    on cheaper ones, and keep its own context for the decisions.

    The agent is set by build_flows once every agent is built (`agent_name` names its file).
    """

    def __init__(self, name: str, agent_name: str, description: str | None = None,
                 read_only: bool = False, isolation: str | None = None,
                 background: bool = False, apply: bool = True):
        super().__init__(name)
        self.agent_name = agent_name
        self.description = description
        self.agent: Agent | None = None
        # The agent only looks (searches, reads): several tasks for it asked for in one turn run at the same time
        self.read_only = read_only
        # "worktree": each call runs in its own temporary git worktree (in parallel) and appends its diff
        self.isolation = isolation
        # False: with "worktree", its changes are only handed back as a patch, and the workspace is never touched
        self.apply = apply
        # Opt-in: when true, the model can pass background=true to run this helper on its own thread
        self.background = background

    def spec(self) -> ToolSpec:
        about = self.description or (
            f"Hand a task to the {self.agent_name} agent and get its answer back. It sees nothing of this "
            "conversation, only the task you write, so include what it needs: the goal, the files and facts "
            "involved, constraints, and what to report back.")
        props: dict[str, Any] = {
            "task": {"type": "string", "description": (
                "The complete task: what to do, the context it needs (files, names, decisions made), "
                "and what its answer should contain")},
        }
        if self.background:
            props["background"] = {
                "type": "boolean",
                "default": False,
                "description": (
                    "Run in the background and return a helper ID at once (e.g. h1); collect with "
                    "helper_result, steer with message_helper, or cancel with stop_helper"
                ),
            }
        return ToolSpec(name=self.name, description=about, parameters={
            "type": "object",
            "properties": props,
            "required": ["task"],
            "additionalProperties": False,
        })

    def run(self, arguments: dict[str, Any]) -> Any:
        raise RuntimeError(f"agent tool '{self.name}' runs through call(), from an agent")

    def call(self, arguments: dict[str, Any], caller: Agent | None = None) -> str:
        from modulus.core.resources.tool import validate_arguments

        args = validate_arguments(arguments, self.spec().parameters)
        task = args["task"]
        run_bg = bool(args.get("background", False))
        agent = self.agent
        if agent is None:
            raise RuntimeError(f"agent tool '{self.name}': agent '{self.agent_name}' wasn't built")
        depth = (caller.depth if caller is not None else 0) + 1
        if depth > MAX_AGENT_DEPTH:
            raise ValueError(f"agents can hand tasks on at most {MAX_AGENT_DEPTH} levels deep: do this one yourself")
        if caller is not None and agent.name in (*caller.chain, caller.name):
            raise ValueError(f"{agent.name} is already working on a task higher up the chain: do this one yourself")
        # A copy of its own: the same agent can take several tasks at once (several searches in one turn)
        agent = agent.fork()
        if run_bg:
            return self._start_background(agent, task, depth, caller)

        emit = caller.on_event if caller is not None else None
        caller_watchdog = getattr(caller, "_watchdog", None) if caller is not None else None
        # `helper` tells this call's events from those of another call of the same tool running at the same time
        where = {"step": self.name, "agent": agent.name, "type": "agent", "round": 1, "helper": next_helper_id()}
        if emit and caller is not None:
            emit({"event": "step", **where, **_titled(agent), "depth": 1, "from": [caller.name]})
        # Its events show nested under the caller; ones from agents it hands work to keep their own names.
        # Touch the caller's watchdog on sub-agent progress so an active sub-agent doesn't trip the parent.
        if emit or caller_watchdog is not None:
            def _on_subagent_event(event):
                if caller_watchdog is not None:
                    caller_watchdog.touch()
                if emit:
                    emit(_nested(where, event))
            agent.on_event = _on_subagent_event
        else:
            agent.on_event = None
        agent.cancel = (getattr(caller, "_effective_cancel", None) or caller.cancel) if caller is not None else None
        agent.depth = depth
        agent.caller = caller
        agent.chain = (*caller.chain, caller.name) if caller is not None else ()
        # It spends from the caller's budget, and the caller's sees what it spent
        agent.parent_budget = caller.budget if caller is not None else None
        deadline = getattr(caller, "_deadline", None)
        remaining = None if deadline is None else max(0.001, deadline - time.monotonic())
        started = time.monotonic()
        error = None
        reply: str | None = None
        try:
            with steering(None), self._working_as(agent, task, caller):
                if self.isolation == "worktree":
                    reply = self._run_in_worktree(agent, task, remaining)
                else:
                    reply = _with_cut(agent.message(task, save=False, timeout=remaining), agent)
                return reply
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            raise
        finally:
            elapsed = round(time.monotonic() - started, 3)
            if caller is not None:
                self._record_subagent_entry(caller, agent, task, reply, error, elapsed)
            if emit:
                emit({"event": "step_done", **where, "depth": 1, "elapsed": elapsed,
                      "route": None, "next": [], "cost": agent.last_cost or None, **_answer(reply), **_cut(agent),
                      **({"error": error} if error else {})})

    def _working_as(self, agent: Agent, task: str, caller: Agent | None):
        first = next((line.strip() for line in task.splitlines() if line.strip()), "")
        return asking_as(agent.name, self.name, helper_task=scrub_secrets(first[:160]),
                         caller=caller.name if caller is not None else None)

    def _record_subagent_entry(
        self,
        caller: "Agent",
        agent: "Agent",
        task: str,
        reply: str | None,
        error: str | None,
        elapsed: float,
    ) -> None:
        sub_entry: dict[str, Any] = {
            "tool": self.name,
            "agent": agent.name,
            "task": scrub_secrets(task),
            "output": scrub_secrets(reply) if reply is not None else "",
            "turns": scrub_value([dict(t) for t in agent.last_turns]),
            "tool_calls": scrub_value([r.to_trace() for r in agent.last_tool_calls]),
            "cost": round(agent.last_cost, 6) if agent.last_cost else 0.0,
            "elapsed": elapsed,
            **_cut(agent),
        }
        if agent.last_subagents:
            sub_entry["subagents"] = list(agent.last_subagents)
        if error:
            sub_entry["error"] = scrub_secrets(error)
        with caller._subagents_lock:
            caller.last_subagents.append(sub_entry)

    def _run_in_worktree(self, agent: "Agent", task: str, remaining: float | None) -> str:
        """
        Run the sub-agent in a detached temporary git worktree snapshotted from the current working
        tree (including uncommitted edits and untracked files), then apply its diff back automatically
        (or, with apply = false, only return it).
        """
        base = WORKSPACE_OVERRIDE.get() or os.environ.get("MODULUS_CWD") or os.getcwd()
        git_timeout = 60
        top = subprocess.run(["git", "-C", base, "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, timeout=git_timeout)
        if top.returncode != 0 or not top.stdout.strip():
            if not self.apply:
                raise ValueError(f"{self.name} needs a git repository: without one it would change the files here")
            return _with_cut(agent.message(task, save=False, timeout=remaining), agent)
        repo_root = top.stdout.strip()
        with _WORKTREE_APPLY_LOCK:
            snap_oid = _snapshot_working_tree(repo_root)
        wt_dir = tempfile.mkdtemp(prefix="modulus-worktree-")
        added = subprocess.run(["git", "-C", repo_root, "worktree", "add", "--detach", wt_dir, snap_oid],
                               capture_output=True, text=True, timeout=git_timeout)
        if added.returncode != 0:
            shutil.rmtree(wt_dir, ignore_errors=True)
            raise RuntimeError(f"couldn't create git worktree: {added.stderr.strip() or added.stdout.strip()}")
        token = WORKSPACE_OVERRIDE.set(wt_dir)
        diff_bytes = b""
        changed_files: list[str] = []
        ignored: list[str] = []
        numstat = ""
        try:
            reply = agent.message(task, save=False, timeout=remaining)
            subprocess.run(["git", "-C", wt_dir, "add", "-N", "."],
                           capture_output=True, text=True, timeout=git_timeout)
            diff_bytes = subprocess.run(["git", "-C", wt_dir, "diff", "--binary", snap_oid],
                                        capture_output=True, timeout=git_timeout).stdout
            names = subprocess.run(["git", "-C", wt_dir, "diff", "--name-only", snap_oid],
                                   capture_output=True, text=True, timeout=git_timeout).stdout.strip()
            if names:
                changed_files = [line for line in names.splitlines() if line.strip()]
            numstat = subprocess.run(["git", "-C", wt_dir, "diff", "--numstat", snap_oid],
                                     capture_output=True, text=True, timeout=git_timeout).stdout
            ignored = _ignored_files(wt_dir, git_timeout)
        finally:
            WORKSPACE_OVERRIDE.reset(token)
            try:
                subprocess.run(["git", "-C", repo_root, "worktree", "remove", "--force", wt_dir],
                               capture_output=True, text=True, timeout=git_timeout)
            except subprocess.TimeoutExpired:
                pass
            shutil.rmtree(wt_dir, ignore_errors=True)
        result: dict[str, Any] = {"files_changed": changed_files, "diff_stat": _diff_stat(numstat),
                                   "tests": _last_tests(agent), **_cut(agent)}
        if ignored:
            # The snapshot holds no ignored files, so these (build output, logs) were written by the helper
            result["not_applied"] = ignored[:20]
        if not diff_bytes.strip():
            # Said plainly, so the caller doesn't take the helper's "done" for changes in the workspace
            return _with_result(reply, {"status": "no_changes", **result})
        if not self.apply:
            patch = diff_bytes.decode("utf-8", errors="replace").strip()
            shown = (f"The helper's patch:\n```diff\n{patch}\n```" if len(patch) <= MAX_ANSWER else
                     f"The helper's patch isn't shown: it has {len(patch)} characters, and at most {MAX_ANSWER} are.")
            return _with_result(reply, {"status": "patch", **result}) + f"\nNothing was applied. {shown}"
        with _WORKTREE_APPLY_LOCK:
            applied = subprocess.run(["git", "-C", repo_root, "apply", "--binary"],
                                     input=diff_bytes, capture_output=True, timeout=git_timeout)
        if applied.returncode == 0:
            return _with_result(reply, {"status": "applied", **result})
        err = (applied.stderr or applied.stdout).decode("utf-8", errors="replace").strip()
        conflicts = sorted(set(CONFLICT_FILE.findall(err))) or changed_files
        diff_text = diff_bytes.decode("utf-8", errors="replace").strip()
        return (_with_result(reply, {"status": "conflict", **result, "conflicts": conflicts,
                                     "error": err.splitlines()[0] if err else ""})
                + f"\nNothing was applied. The helper's patch:\n```diff\n{diff_text}\n```")

    def _start_background(self, agent: Agent, task: str, depth: int, caller: Agent | None) -> str:
        """Start `agent` on its own thread with the caller's context copied, returning a helper ID."""
        hid = next_helper_id()
        inbox = current_inbox()
        handle = HelperHandle(
            id=hid,
            tool_name=self.name,
            agent_name=agent.name,
            task=task,
            isolation=self.isolation,
            inbox=inbox,
        )
        if inbox is not None:
            unreg, gen = inbox.register(
                handle.stop,
                kind="helper",
                label=f"{hid} ({self.name})",
            )
            handle.unregister_watcher = unreg
            handle.inbox_gen = gen
        register_helper(handle)
        if caller is not None:
            caller._background_helpers.append(handle)

        agent.depth = depth
        if caller is not None:
            agent.chain = (*caller.chain, caller.name)
            agent.parent_budget = caller.budget
        agent.cancel = handle.cancel

        timeout = None
        if caller is not None and caller._deadline is not None:
            remaining = caller._deadline - time.monotonic()
            if remaining <= 0:
                handle.stop()
                raise TimeoutError(f"out of time before starting {self.name}")
            timeout = remaining

        emit = caller.on_event if caller is not None else None
        if emit is not None and caller is not None:
            where = {"step": self.name, "agent": agent.name, "type": "agent", "round": 1, "helper": hid}
            began = time.monotonic()
            handle.emit = emit
            handle.emit_done = lambda how: emit({
                "event": "step_done", **where, "depth": 1, "background": True,
                "elapsed": round(time.monotonic() - began, 3), "route": None, "next": [], **how})
            emit({"event": "step", **where, **_titled(agent), "depth": 1, "background": True, "from": [caller.name]})
            # What it does in between isn't part of the caller's activity, so it's marked: only a view of this
            # helper itself shows it
            agent.on_event = lambda event: handle.report({**_nested(where, event), "in_background": True})

        def _run_bg() -> None:
            started = time.monotonic()
            reply: str | None = None
            error: str | None = None
            try:
                from modulus.core.resources.human import unattended

                with (steering(handle.drain_interjections, handle.steer_now), unattended(),
                      self._working_as(agent, task, caller)):
                    if self.isolation == "worktree":
                        reply = self._run_in_worktree(agent, task, timeout)
                    else:
                        reply = _with_cut(agent.message(task, save=False, timeout=timeout), agent)
                handle.result = reply
            except BaseException as exc:
                error = f"{type(exc).__name__}: {scrub_secrets(str(exc))}"
                handle.error = error
            finally:
                elapsed = round(time.monotonic() - started, 3)
                if caller is not None:
                    self._record_subagent_entry(caller, agent, task, reply, error, elapsed)
                handle.report_done(**_answer(reply), **_cut(agent), **({"error": error} if error else {}))
                handle.done.set()
                handle.deliver_if_needed()

        ctx = contextvars.copy_context()
        thread = threading.Thread(target=ctx.run, args=(_run_bg,), name=f"modulus-helper-{hid}", daemon=True)
        handle.thread = thread
        thread.start()
        return (
            f"started helper {hid} ({self.name}) in background; "
            f"use helper_result('{hid}') to collect its answer"
        )
