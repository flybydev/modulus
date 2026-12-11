# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Lifecycle hooks: shell commands a project (or a repository the agent works in) runs at fixed points of
a request, like Claude Code's hooks.

A hook is a `[[hook]]` table with an `event`, an optional `match` (a regex that must match a tool's whole
name, for the tool events), a `command` and a `timeout` in seconds (default 30). Hooks come from two files:

- `hooks.toml` next to `modulus.toml`: the project's own, trusted like the rest of the project.
- `.modulus/hooks.toml` in the workspace: it came with a repository that may have been cloned from
  anywhere, so its hooks run only once the person approves that exact file content. Changing the file asks
  again. Approvals live in `$MODULUS_HOME/hook-approvals.json`, never in the repository. An automatic turn
  (nobody to ask) skips unapproved hooks and says so.

A hook gets one JSON object on stdin (event, tool_name, arguments, result, workspace, session_id, task_id)
and runs in the workspace, in its own process group, until it exits, times out, or the request is stopped.
It sees the environment Modulus runs in and nothing more.
"""

import hashlib
import json
import os
import re
import signal
import subprocess
import threading
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

EVENTS = ("session_start", "user_prompt", "pre_tool", "post_tool", "stop")
TOOL_EVENTS = ("pre_tool", "post_tool")
DEFAULT_TIMEOUT = 30.0
MAX_OUTPUT = 10000
# A stop hook may ask for another turn this many times in one request
MAX_STOP_CONTINUES = 3
PROJECT_FILE = "hooks.toml"
WORKSPACE_FILE = Path(".modulus") / "hooks.toml"
BLOCK_EXIT_CODE = 2


class HookStopped(Exception):
    """The request was stopped while a hook ran."""


@dataclass
class Hook:
    event: str
    command: str
    match: str | None = None
    timeout: float = DEFAULT_TIMEOUT
    source: str = "project"       # "project" or "workspace"
    file: str = ""

    def matches(self, tool_name: str | None) -> bool:
        if self.event not in TOOL_EVENTS or not self.match:
            return True
        return bool(tool_name) and re.fullmatch(self.match, tool_name) is not None


@dataclass
class Outcome:
    hook: Hook
    code: int | None = None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    error: str | None = None

    def _json(self) -> dict[str, Any]:
        text = self.stdout.strip()
        if text.startswith("{"):
            try:
                data = json.loads(text)
            except ValueError:
                return {}
            return data if isinstance(data, dict) else {}
        return {}

    @property
    def decision(self) -> str | None:
        """"block" or "continue" when the hook asked for it (a pre_tool hook: exit 2 or JSON; stop: JSON)."""
        if self.code == BLOCK_EXIT_CODE and self.hook.event == "pre_tool":
            return "block"
        if self.code not in (0, BLOCK_EXIT_CODE):
            return None
        decision = self._json().get("decision")
        return decision if decision in ("block", "continue") else None

    @property
    def reason(self) -> str:
        reason = self._json().get("reason")
        if isinstance(reason, str) and reason.strip():
            return reason.strip()
        text = (self.stderr.strip() or self.stdout.strip()) if self.code == BLOCK_EXIT_CODE else ""
        return text or "no reason given"

    @property
    def warning(self) -> str | None:
        if self.error:
            return self.error
        if self.timed_out:
            return f"timed out after {self.hook.timeout:g}s"
        if self.code not in (0, None) and self.decision is None:
            detail = self.stderr.strip().splitlines()[-1:] or [""]
            return f"exited with status {self.code}" + (f": {detail[0]}" if detail[0] else "")
        return None


@dataclass
class HookRun:
    outcomes: list[Outcome] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def clip_middle(text: str, limit: int = MAX_OUTPUT) -> str:
    """Long output with its middle cut: commands put what matters at the start and the end."""
    if len(text) <= limit:
        return text
    head = limit // 4
    tail = limit - head
    return f"{text[:head]}\n[... {len(text) - limit} characters cut ...]\n{text[-tail:]}"


def parse_hooks(text: str, source: str, file: str) -> tuple[list[Hook], list[str]]:
    """The hooks in a hooks file's text, and a sentence for each problem found."""
    hooks: list[Hook] = []
    errors: list[str] = []
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        return [], [f"{file}: not valid TOML: {e}"]
    for key in data:
        if key != "hook":
            errors.append(f"{file}: unknown section '{key}' (only [[hook]] tables are read)")
    entries = data.get("hook", [])
    if not isinstance(entries, list):
        return [], errors + [f"{file}: 'hook' must be written as [[hook]] tables"]
    for n, entry in enumerate(entries, 1):
        where = f"{file}: hook #{n}"
        if not isinstance(entry, dict):
            errors.append(f"{where} must be a table")
            continue
        event, command = entry.get("event"), entry.get("command")
        if event not in EVENTS:
            errors.append(f"{where} has event {event!r}: use one of {', '.join(EVENTS)}")
            continue
        if not isinstance(command, str) or not command.strip():
            errors.append(f"{where} needs a 'command' (a shell command)")
            continue
        match = entry.get("match")
        if match is not None:
            if not isinstance(match, str):
                errors.append(f"{where}: 'match' must be a regular expression string")
                continue
            try:
                re.compile(match)
            except re.error as e:
                errors.append(f"{where}: 'match' is not a valid regular expression: {e}")
                continue
        timeout = entry.get("timeout", DEFAULT_TIMEOUT)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            errors.append(f"{where}: 'timeout' must be a number of seconds above 0")
            continue
        hooks.append(Hook(event, command.strip(), match, float(timeout), source, file))
    return hooks, errors


def _approvals_path() -> Path:
    from modulus.core.project import home
    return Path(home()) / "hook-approvals.json"


def _read_approvals() -> dict[str, str]:
    try:
        data = json.loads(_approvals_path().read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(data, dict) else {}


def _write_approval(path: str, digest: str) -> None:
    approvals = _read_approvals()
    approvals[path] = digest
    target = _approvals_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    temp.write_text(json.dumps(approvals, indent=2))
    os.replace(temp, target)


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (OSError, ProcessLookupError):
        pass


def run_hook(hook: Hook, payload: dict[str, Any], workspace: str, cancel: Any = None) -> Outcome:
    """Run one hook command. Raises HookStopped if `cancel` is set while it runs."""
    env = dict(os.environ)
    env.update({"MODULUS_HOOK_EVENT": hook.event, "MODULUS_WORKSPACE": workspace})
    try:
        proc = subprocess.Popen(
            hook.command, shell=True, cwd=workspace or None, env=env, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=os.name == "posix")
    except OSError as e:
        return Outcome(hook, error=f"could not start: {e}")
    data = json.dumps(payload, default=str)
    started = time.monotonic()
    first = True
    try:
        while True:
            if cancel is not None and cancel.is_set():
                _kill_group(proc)
                proc.communicate()
                raise HookStopped()
            try:
                out, err = proc.communicate(input=data if first else None, timeout=0.05)
                break
            except subprocess.TimeoutExpired:
                first = False
                if time.monotonic() - started >= hook.timeout:
                    _kill_group(proc)
                    out, err = proc.communicate()
                    return Outcome(hook, None, clip_middle(out or ""), clip_middle(err or ""), timed_out=True)
    except BaseException:
        _kill_group(proc)
        raise
    # Anything the command left running in its group goes with it
    _kill_group(proc)
    return Outcome(hook, proc.returncode, clip_middle(out or ""), clip_middle(err or ""))


def _default_workspace() -> str:
    # The code flow edits in a temporary worktree, which is where hooks must run
    from modulus.core.resources.agent import WORKSPACE_OVERRIDE
    return WORKSPACE_OVERRIDE.get() or os.environ.get("MODULUS_CWD") or os.getcwd()


def _approval_key(workspace: str) -> str:
    """Approvals belong to the origin repository, since each request's worktree has a new path."""
    from modulus.core.resources.agent import ORIGIN_WORKSPACE
    origin = ORIGIN_WORKSPACE.get() or workspace
    return str(Path(origin).resolve() / WORKSPACE_FILE)


class HookSet:
    """The hooks in force for one agent: the project's, plus whatever the workspace brings, once approved."""

    def __init__(self, project: list[Hook] | None = None, workspace: Any = None,
                 errors: list[str] | None = None):
        self.project = list(project or [])
        # A function returning the workspace folder now (it differs per request and per worktree)
        self._workspace = workspace or _default_workspace
        self.errors = list(errors or [])
        self._started: set[str | None] = set()
        self._lock = threading.Lock()
        self._denied: set[tuple[str, str]] = set()
        self._noted: set[tuple[str, str]] = set()

    @classmethod
    def for_project(cls, root: str | Path = ".", workspace: Any = None) -> "HookSet":
        file = Path(root) / PROJECT_FILE
        hooks: list[Hook] = []
        errors: list[str] = []
        if file.is_file():
            try:
                hooks, errors = parse_hooks(file.read_text(), "project", str(file))
            except OSError as e:
                errors = [f"{file}: {e}"]
        return cls(hooks, workspace, errors)

    def first_start(self, session_id: str | None) -> bool:
        """True once per chat session (once per HookSet without a session id), whichever fork asks."""
        with self._lock:
            if session_id in self._started:
                return False
            self._started.add(session_id)
            return True

    def workspace(self) -> str:
        return str(self._workspace())

    def _workspace_file(self) -> Path:
        return Path(self.workspace()).resolve() / WORKSPACE_FILE

    def _load_workspace(self) -> tuple[list[Hook], list[str], str | None]:
        """The workspace file's hooks, its problems, and its content hash (None when there is no file)."""
        file = self._workspace_file()
        try:
            raw = file.read_bytes()
        except OSError:
            return [], [], None
        hooks, errors = parse_hooks(raw.decode("utf-8", "replace"), "workspace", str(file))
        return hooks, errors, hashlib.sha256(raw).hexdigest()

    def listing(self) -> list[dict[str, Any]]:
        """Every loaded hook with its source and approval, for /hooks. Never asks."""
        rows = [{"event": h.event, "match": h.match, "command": h.command, "source": "project",
                 "file": h.file, "approved": True} for h in self.project]
        hooks, _, digest = self._load_workspace()
        approved = digest is not None and _read_approvals().get(_approval_key(self.workspace())) == digest
        rows += [{"event": h.event, "match": h.match, "command": h.command, "source": "workspace",
                  "file": h.file, "approved": approved} for h in hooks]
        return rows

    def problems(self) -> list[str]:
        return self.errors + self._load_workspace()[1]

    def _approved_workspace(self, notes: list[str]) -> list[Hook]:
        hooks, _, digest = self._load_workspace()
        if not hooks or digest is None:
            return []
        path = _approval_key(self.workspace())
        with self._lock:
            if _read_approvals().get(path) == digest:
                return hooks
            key = (path, digest)
            if key in self._denied:
                return []
            from modulus.core.resources.human import NoOneToAsk, ask_user, is_unattended, report_unattended
            listed = "\n".join(f"  [{h.event}{' ' + h.match if h.match else ''}] {h.command}" for h in hooks)
            question = (f"This workspace's {WORKSPACE_FILE} runs shell commands on your machine during "
                        f"requests:\n\n{listed}\n\nRun them? (You're asked again if the file changes.)")
            if is_unattended():
                if key not in self._noted:
                    self._noted.add(key)
                    notes.append(f"workspace hooks in {path} are not approved, so they did not run")
                    report_unattended(f"automatic turn skipped workspace hooks in {path}: they need approval")
                return []
            try:
                answer = ask_user(question, ["yes", "no"])
            except NoOneToAsk:
                if key not in self._noted:
                    self._noted.add(key)
                    notes.append(f"workspace hooks in {path} are not approved, so they did not run")
                return []
            if str(answer).strip().lower() in ("y", "yes"):
                _write_approval(path, digest)
                return hooks
            self._denied.add(key)
            notes.append(f"workspace hooks in {path} were declined, so they did not run")
            return []

    def select(self, event: str, tool_name: str | None, notes: list[str]) -> list[Hook]:
        chosen = [h for h in self.project if h.event == event and h.matches(tool_name)]
        if self._workspace_file().is_file():
            hooks, _, _ = self._load_workspace()
            if any(h.event == event and h.matches(tool_name) for h in hooks):
                chosen += [h for h in self._approved_workspace(notes) if h.event == event and h.matches(tool_name)]
        return chosen

    def run(self, event: str, payload: dict[str, Any], tool_name: str | None = None,
            cancel: Any = None) -> HookRun:
        """Run every hook for `event` (and `tool_name`), in order, and say what happened."""
        result = HookRun()
        hooks = self.select(event, tool_name, result.notes)
        if not hooks:
            return result
        workspace = self.workspace()
        full = {"event": event, "workspace": workspace, **payload}
        for hook in hooks:
            result.outcomes.append(run_hook(hook, full, workspace, cancel))
        return result
