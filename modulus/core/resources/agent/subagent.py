# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import os
import shutil
import subprocess
import tempfile
import time
from typing import Any

from modulus.core.crash import scrub_secrets, scrub_value
from modulus.core.resources.agent.loop import MAX_AGENT_DEPTH, WORKSPACE_OVERRIDE, Agent
from modulus.core.resources.human import steering
from modulus.core.resources.tool import Tool, ToolSpec
from modulus.core.worktree import _WORKTREE_APPLY_LOCK, _snapshot_working_tree


class AgentTool(Tool):
    """
    Another agent as a tool (`[tool.x] type = "agent"`): the calling agent hands it a task, it works
    on it with its own model, prompt and tools, starting from nothing but the task, and its answer is
    the tool's result. A lead agent on a strong model can hand simple, well-described work to agents
    on cheaper ones, and keep its own context for the decisions.

    The agent is set by build_flows once every agent is built (`agent_name` names its file).
    """

    def __init__(self, name: str, agent_name: str, description: str | None = None,
                 read_only: bool = False, isolation: str | None = None):
        super().__init__(name)
        self.agent_name = agent_name
        self.description = description
        self.agent: Agent | None = None
        # The agent only looks (searches, reads): several tasks for it asked for in one turn run at the same time
        self.read_only = read_only
        # "worktree": each call runs in its own temporary git worktree (in parallel) and appends its diff
        self.isolation = isolation

    def spec(self) -> ToolSpec:
        about = self.description or (
            f"Hand a task to the {self.agent_name} agent and get its answer back. It sees nothing of this "
            "conversation, only the task you write, so include what it needs: the goal, the files and facts "
            "involved, constraints, and what to report back.")
        return ToolSpec(name=self.name, description=about, parameters={
            "type": "object",
            "properties": {"task": {"type": "string", "description": (
                "The complete task: what to do, the context it needs (files, names, decisions made), "
                "and what its answer should contain")}},
            "required": ["task"],
            "additionalProperties": False,
        })

    def run(self, arguments: dict[str, Any]) -> Any:
        raise RuntimeError(f"agent tool '{self.name}' runs through call(), from an agent")

    def call(self, arguments: dict[str, Any], caller: Agent | None = None) -> str:
        from modulus.core.resources.tool import validate_arguments

        task = validate_arguments(arguments, self.spec().parameters)["task"]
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

        emit = caller.on_event if caller is not None else None
        caller_watchdog = getattr(caller, "_watchdog", None) if caller is not None else None
        where = {"step": self.name, "agent": agent.name, "type": "agent", "round": 1}
        if emit and caller is not None:
            emit({"event": "step", **where, "depth": 1, "from": [caller.name]})
        # Its events show nested under the caller; ones from agents it hands work to keep their own names.
        # Touch the caller's watchdog on sub-agent progress so an active sub-agent doesn't trip the parent.
        if emit or caller_watchdog is not None:
            def _on_subagent_event(event):
                if caller_watchdog is not None:
                    caller_watchdog.touch()
                if emit:
                    emit({**where, **event, "depth": event.get("depth", 0) + 1})
            agent.on_event = _on_subagent_event
        else:
            agent.on_event = None
        agent.cancel = (getattr(caller, "_effective_cancel", None) or caller.cancel) if caller is not None else None
        agent.depth = depth
        agent.chain = (*caller.chain, caller.name) if caller is not None else ()
        # It spends from the caller's budget, and the caller's sees what it spent
        agent.parent_budget = caller.budget if caller is not None else None
        deadline = getattr(caller, "_deadline", None)
        remaining = None if deadline is None else max(0.001, deadline - time.monotonic())
        started = time.monotonic()
        error = None
        reply: str | None = None
        try:
            with steering(None):
                if self.isolation == "worktree":
                    reply = self._run_in_worktree(agent, task, remaining)
                else:
                    reply = agent.message(task, save=False, timeout=remaining)
                return reply
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            raise
        finally:
            elapsed = round(time.monotonic() - started, 3)
            if caller is not None:
                sub_entry: dict[str, Any] = {
                    "tool": self.name,
                    "agent": agent.name,
                    "task": scrub_secrets(task),
                    "output": scrub_secrets(reply) if reply is not None else "",
                    "turns": scrub_value([dict(t) for t in agent.last_turns]),
                    "tool_calls": scrub_value([
                        {"name": r.name, "arguments": r.arguments, "result": r.result, "is_error": r.is_error}
                        for r in agent.last_tool_calls
                    ]),
                    "cost": round(agent.last_cost, 6) if agent.last_cost else 0.0,
                    "elapsed": elapsed,
                }
                if agent.last_subagents:
                    sub_entry["subagents"] = list(agent.last_subagents)
                if error:
                    sub_entry["error"] = scrub_secrets(error)
                with caller._subagents_lock:
                    caller.last_subagents.append(sub_entry)
            if emit:
                emit({"event": "step_done", **where, "depth": 1, "elapsed": elapsed,
                      "route": None, "next": [], "cost": agent.last_cost or None, **({"error": error} if error else {})})

    def _run_in_worktree(self, agent: "Agent", task: str, remaining: float | None) -> str:
        """
        Run the sub-agent in a detached temporary git worktree snapshotted from the current working
        tree (including uncommitted edits and untracked files), then apply its diff back automatically.
        """
        base = WORKSPACE_OVERRIDE.get() or os.environ.get("MODULUS_CWD") or os.getcwd()
        git_timeout = 60
        top = subprocess.run(["git", "-C", base, "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, timeout=git_timeout)
        if top.returncode != 0 or not top.stdout.strip():
            return agent.message(task, save=False, timeout=remaining)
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
        finally:
            WORKSPACE_OVERRIDE.reset(token)
            try:
                subprocess.run(["git", "-C", repo_root, "worktree", "remove", "--force", wt_dir],
                               capture_output=True, text=True, timeout=git_timeout)
            except subprocess.TimeoutExpired:
                pass
            shutil.rmtree(wt_dir, ignore_errors=True)
        if not diff_bytes.strip():
            return reply
        with _WORKTREE_APPLY_LOCK:
            applied = subprocess.run(["git", "-C", repo_root, "apply", "--binary"],
                                     input=diff_bytes, capture_output=True, timeout=git_timeout)
        if applied.returncode == 0:
            files_note = ", ".join(changed_files) if changed_files else "workspace"
            return f"{reply}\n\n[worktree changes applied: {files_note}]"
        err = (applied.stderr or applied.stdout).decode("utf-8", errors="replace").strip()
        diff_text = diff_bytes.decode("utf-8", errors="replace").strip()
        return f"{reply}\n\n[worktree patch failed to apply: {err}]\n```diff\n{diff_text}\n```"
