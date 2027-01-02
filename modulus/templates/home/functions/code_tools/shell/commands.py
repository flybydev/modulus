# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Running a shell command or a Python snippet for the agent, waited for or in the background, once it may run."""

import itertools
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Annotated, Any, TextIO

from code_tools.approvals.secret_files import secrets_allowed
from code_tools.approvals.typed_answers import refuse_as_the_person
from code_tools.checks.running_tests import TEST_TIMEOUT
from code_tools.editing.diagnostics import tells_errors
from code_tools.git import rewind
from code_tools.git.coauthor import with_coauthor
from code_tools.processes import StillRunning, command_env, run_process, sandbox_on, sandboxed
from code_tools.shell.approval import ask_if_named, refuse_denied, sandbox_or_approve
from code_tools.shell.dangers import EDIT_TOOLS, PYTHON_WRITES, trap_reason, workaround_reason
from code_tools.shell.named_files import PYTHON_BETWEEN, secrets_in, without_attributes
from code_tools.shell.parsing import SEPARATORS, folders_run_in
from code_tools.shell.rules import REMOTE_READS, command_is_safe, program_and_args, remote_segments, stood_in_for
from code_tools.shell.suite_turn import turn_for
from code_tools.shell.transcripts import transcripts_allowed
from code_tools.shell.watching import ExitWatch, PatternWatch
from code_tools.state import background_processes, files_read, output_file, resolve_in_workspace, with_origin, workspace
from code_tools.stopping import stop_flag
from modulus.core import machine
from modulus.core.git.flow_worktree import in_read_only_checkout
from modulus.core.hooks import MAX_OUTPUT
from modulus.core.resources.tool import function
from modulus.core.state.machine_lock import FULL_TEST_RUN, MachineLock
from modulus.core.text import clip_middle, one_line

COMMAND_TIMEOUT = 120


def _only_reads(command: str) -> bool:
    """
    Whether a command changes nothing here whatever has been approved: every part of it is in REMOTE_READS, by its
    plain name (a path could be a script of the repository's), with no substitution and no redirect to a file. Git only
    in this checkout: the settings of another folder can name programs it runs.
    """
    segments = remote_segments(command)
    folders = folders_run_in(command, segments or [])
    for tokens in segments or []:
        program, args = program_and_args(tokens)
        if program is None or not any(token == program for token in tokens[:len(tokens) - len(args)]):
            return False
        rule = REMOTE_READS.get(program, False)
        if rule is False or (rule is not None and not rule(args)):
            return False
        if stood_in_for(program) or (program == "git" and folders is None):
            return False
        # grep -O runs a program on what it finds, `remote -v update` fetches, and `reflog expire` deletes entries
        if program == "git" and (any(a.startswith("-O") for a in args) or (args[0] == "remote" and len(args) > 2)
                                 or (args[0] == "reflog" and args[1:2] not in ([], ["show"]))):
            return False
    return bool(segments)


@function("Run a shell command in the workspace (bash), e.g. `git diff`, `ruff check src`. For tests use run_tests if you "
          "have it (`paths`, `keyword` or `changed` for some of them): it runs many on several cores, which pytest typed "
          "here doesn't. Reading, searching, read-only git, tests and linters run straight away; anything else asks the "
          "person first. Keep a command that may need approval short and clear, so the person can check it: put several steps "
          "in separate calls, or in a script in the workspace. Output is cut in the middle when it's long.")
@tells_errors
def run_command(command: Annotated[str, "The command line"],
                timeout: Annotated[int, f"Seconds before it's stopped (default {COMMAND_TIMEOUT}, at most {TEST_TIMEOUT})"]
                = COMMAND_TIMEOUT,
                background: Annotated[bool, "Start it and return at once, for something that keeps running (a dev "
                                            "server, a watcher): read its output with read_process, stop it with "
                                            "stop_process"] = False,
                notify: Annotated[bool, "When background=true, automatically wake this task with the exit code and "
                                        "last 30 lines when the process exits (interactive terminal only)"] = False,
                notify_on: Annotated[str, "When background=true, regex pattern: each matching new output line "
                                          "triggers an automatic wake-up while the process keeps running "
                                          "(interactive terminal only)"] = "",
                notify_cooldown: Annotated[float, "Minimum seconds between notify_on wake-ups; matches within the "
                                                  "cooldown are batched into one delivery (default 30)"] = 30.0) -> str:
    if not command.strip():
        raise ValueError("the command is empty")
    if notify and not background:
        raise ValueError("notify=true requires background=true")
    if notify_on and not background:
        raise ValueError("notify_on requires background=true")
    compiled_pattern: re.Pattern[str] | None = None
    if notify_on:
        try:
            compiled_pattern = re.compile(notify_on)
        except re.error as exc:
            raise ValueError(f"invalid notify_on regex {notify_on!r}: {exc}") from exc
    cooldown = float(notify_cooldown)
    if cooldown < 0:
        raise ValueError("notify_cooldown must be >= 0")
    refuse_denied(command)
    refuse_as_the_person(command)
    transcripts_allowed(command)
    if secrets := secrets_in(command):
        # Even an otherwise safe command (cat) would send a secret file to the model's provider
        secrets_allowed(secrets)
    if trap := trap_reason(command):
        raise ValueError(f"not run: {trap}")
    if workaround := workaround_reason(command, background):
        raise ValueError(f"not run: {workaround}")
    if read_only := in_read_only_checkout():
        # No worktree keeps this from the person's files, so no approval, saved rule or sandbox makes it run
        if not _only_reads(command):
            raise ValueError("not run: this request works in the person's own checkout, where only commands that read "
                             "run (ls, grep, git log, ...: no tests, scripts, substitutions or redirects, and git only here). Answer "
                             "from reading, or if the answer takes running it, call hand_over: it asks the person, "
                             "and on their yes the quick agent runs it in a worktree")
        ask_if_named(command)
    elif not command_is_safe(command, saved=False):    # what a saved rule covers goes through permit, which logs it
        if refused := sandbox_or_approve(command):
            raise ValueError(refused)
    command = with_coauthor(command)
    # Tests take their turn or their cores on this machine first: the wait isn't part of the command's own time
    with nullcontext() if read_only else turn_for(command) as suite:
        if background:
            return _start_background(command, notify=notify, notify_on=compiled_pattern, notify_cooldown=cooldown, suite=suite)
        return _run_to_the_end(command, timeout, read_only, suite)


def _run_to_the_end(command: str, timeout: int, read_only: bool = False, suite: MachineLock | None = None,
                    env: dict[str, str] | None = None) -> str:
    """Run a command and return its output, or leave it in the background when it goes quiet (with its `suite`: turn_for)."""
    seconds = max(1, min(int(timeout or COMMAND_TIMEOUT), TEST_TIMEOUT))
    # Nothing it does needs undoing, and what the person saves meanwhile isn't this request's
    scanned = None if read_only else rewind.before_command()
    try:
        use_sandbox = sandbox_on()
        code, output = run_process(command, workspace(), seconds, stop_flag(), env=env, sandbox=use_sandbox, quiet=_quiet_limit())
    except StillRunning as e:
        rewind.after_command(scanned)
        pid = _keep_in_background(command, e, suite)
        so_far = "".join(e.output).rstrip()
        return (f"Still running after {e.elapsed:.0f}s, the last {e.quiet:.0f}s without output or using the CPU here, "
                f"so it was moved to the background as {pid} (nothing was stopped).\n"
                f"{clip_middle(so_far, 4000) if so_far else '(no output yet)'}\n"
                f"read_process(\"{pid}\", wait=60) waits for what it prints next; stop_process(\"{pid}\") stops it.")
    except TimeoutError as e:
        rewind.after_command(scanned)
        raise ValueError(f"stopped after {seconds}s without finishing. Output so far:\n"
                         f"{_clip_saved(str(e), 4000)}")
    rewind.after_command(scanned)
    output = output.rstrip()
    if code == 0:
        _note_reads(command)
    return f"exit code {code}\n{_clip_saved(output) if output else '(no output)'}"


def _project_python(folder: Path) -> str:
    """Return the project's virtualenv Python (checking ORIGIN_WORKSPACE for worktrees), or sys.executable."""
    for base in with_origin(folder):
        for name in (".venv", "venv"):
            py = base / name / "bin" / "python"
            if py.exists():
                return str(py)
    return sys.executable


def _pythonpath_for(folder: Path) -> str:
    """Build PYTHONPATH with the workspace root (and src/ if present) ahead of any existing PYTHONPATH."""
    parts = [str(folder)]
    src = folder / "src"
    if src.is_dir():
        parts.append(str(src))
    if existing := os.environ.get("PYTHONPATH", ""):
        parts.append(existing)
    return os.pathsep.join(parts)


@function("Run a Python snippet in the project's interpreter (.venv/venv, falling back to the current Python) with "
          "PYTHONPATH set to the workspace root (and src/ if present). Prefer this over `run_command` with "
          "`python -c`. Output is cut in the middle when it's long.")
@tells_errors
def run_python(
    code: Annotated[str, "Python source code to execute"],
    timeout: Annotated[int, f"Seconds before it's stopped (default {COMMAND_TIMEOUT}, at most {TEST_TIMEOUT})"]
    = COMMAND_TIMEOUT,
) -> str:
    if not code.strip():
        raise ValueError("the Python snippet is empty")
    folder = workspace()
    python_bin = _project_python(folder)
    cmd = f"{shlex.quote(python_bin)} -c {shlex.quote(code)}"
    refuse_denied(cmd)
    transcripts_allowed(cmd)
    if touched := secrets_in(without_attributes(code), PYTHON_BETWEEN):
        secrets_allowed(touched)
    if PYTHON_WRITES.search(code):
        raise ValueError(f"not run: Write files in the workspace with {EDIT_TOOLS}")
    if refused := sandbox_or_approve(cmd):
        raise ValueError(refused)
    return _run_to_the_end(cmd, timeout, env={"PYTHONPATH": _pythonpath_for(folder)})


_saved = itertools.count(1)


def _clip_saved(text: str, limit: int = MAX_OUTPUT, log: str | None = None) -> str:
    """
    Output cut in the middle for the model, with where its whole text is: a background command's log, or a file
    written now. Without it, an agent that needs the cut part runs the command again through head, tail or grep.
    """
    if len(text) <= limit:
        return text
    if log is None:
        file = output_file(f"c{next(_saved)}.log")
        file.write_text(text + "\n", encoding="utf-8")
        log = file.as_posix()
    lines = text.count("\n") + 1
    return (f"{clip_middle(text, limit)}\n[the whole output ({lines} lines) is in {log}: read_file it with offset "
            f"and limit, or search it, rather than running the command again]")


READING = {"cat", "head", "tail", "nl", "sed"}


def _note_reads(command: str) -> None:
    """Files a command printed (cat, head, tail, sed -n) count as read, so editing them doesn't need read_file first."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return
    if not tokens or os.path.basename(tokens[0]) not in READING or any(t in SEPARATORS for t in tokens):
        return
    for token in tokens[1:]:
        if token.startswith("-"):
            continue
        try:
            file = resolve_in_workspace(token)
            if file.is_file():
                files_read[file] = file.stat().st_mtime_ns
        except (OSError, ValueError):
            continue        # outside, or too long for a name: the command has run, and its output counts


# ---------------------------------------------------------------------------
# Commands that keep running
# ---------------------------------------------------------------------------

# Output kept per background command; older output is dropped
BACKGROUND_OUTPUT = 200000


_process_seq = 0
_process_seq_lock = threading.Lock()


def _next_process_id() -> str:
    global _process_seq
    with _process_seq_lock:
        _process_seq += 1
        return f"p{_process_seq}"


def _quiet_limit() -> float | None:
    """
    How long a command may be silent and idle before it's moved to the background: the agent's stall_timeout, for
    an agent that has read_process to follow it with. None: it runs until its own timeout.
    """
    from modulus.core.resources.agent import running_agent
    agent = running_agent()
    if agent is None or "read_process" not in agent.tools:
        return None
    return agent.stall_timeout or None


def _show_shell(pid: str, entry: dict) -> None:
    """Tell the task the command runs for (its inbox, when it has one), so the chat counts and lists it."""
    from modulus.core.resources.background import Shell
    from modulus.core.resources.inbox import current_inbox

    inbox = current_inbox()
    if inbox is None:
        return

    def stop() -> None:
        # One that survived stays listed, for another try and for stop_all
        if _stop(entry) is not None:
            background_processes.pop(pid, None)

    inbox.add_shell(Shell(id=pid, command=entry["command"], since=entry["started"], poll=entry["process"].poll,
                          tail=lambda lines: "".join(entry["output"][-lines:]) if lines > 0 else "", stop=stop,
                          log=entry.get("log")))


def _new_id(process: subprocess.Popen, suite: MachineLock | None) -> str:
    """The id of a command that goes on in the background, which modulus stops when it exits. It keeps its `suite` (turn_for)."""
    import atexit
    if suite is not None:
        suite.keep_until_exit(process)
    if not background_processes:
        atexit.register(stop_all)
    return _next_process_id()


def _entry(command: str, process: subprocess.Popen, output: list[str], suite: MachineLock | None, **more: Any) -> dict:
    """What `background_processes` keeps of a command in the background, whose `output` so far the agent was shown."""
    return {"process": process, "output": output, "read": len(output), "size": 0, "dropped": 0, "command": command,
            "started": time.time(), "stop_watchers": None,
            "suite_in": workspace() if suite is not None and suite.name == FULL_TEST_RUN else None, **more}


def _keep_in_background(command: str, running: StillRunning, suite: MachineLock | None = None) -> str:
    """Carry on with a command run_process handed over, as one started in the background."""
    pid = _new_id(running.process, suite)
    background_processes[pid] = _entry(command, running.process, running.output, suite, started=time.time() - running.elapsed,
                             reader=running.reader)
    _show_shell(pid, background_processes[pid])
    return pid


def _why_ended(process: subprocess.Popen) -> str:
    """Why the output ended: the command exited, or it closed its output and goes on."""
    try:
        return f"its command exited with code {process.wait(1)}"
    except subprocess.TimeoutExpired:
        return "its command closed its output"


def _read_output(entry: dict, log: TextIO, lines: PatternWatch | None) -> None:
    """Keep and log what a command prints until it ends, and show each line to the watch for a pattern."""
    process = entry["process"]
    try:
        assert process.stdout is not None
        for line in process.stdout:
            log.write(line)
            log.flush()
            entry["output"].append(line)
            entry["size"] += len(line)
            while entry["size"] > BACKGROUND_OUTPUT and len(entry["output"]) > 1:
                gone = entry["output"].pop(0)
                entry["size"] -= len(gone)
                entry["dropped"] += 1
                entry["read"] = max(0, entry["read"] - 1)
            if lines is not None:
                try:
                    lines.on_line(line, entry["output"])
                except Exception as exc:
                    # The watch is over, but the command's output is still read and logged
                    lines.fail(exc)
    finally:
        log.close()
        if lines is not None:
            try:
                lines.on_eof(_why_ended(process))
            except Exception as exc:
                lines.fail(exc)


def _start_background(
    command: str,
    notify: bool = False,
    notify_on: re.Pattern[str] | None = None,
    notify_cooldown: float = 30.0,
    suite: MachineLock | None = None,
) -> str:
    inbox = exits = lines = None
    watches: list[ExitWatch | PatternWatch] = []
    try:
        if notify or notify_on is not None:
            from modulus.core.resources.inbox import require_inbox
            inbox = require_inbox()
        if notify:
            watches.append(exits := ExitWatch(command, inbox))
        if notify_on is not None:
            watches.append(lines := PatternWatch(command, notify_on, notify_cooldown, inbox))
        process = subprocess.Popen(sandboxed(command, workspace()), cwd=workspace(), stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True, errors="replace",
                                   start_new_session=True, env=command_env(workspace()))
    except Exception:
        for watch in watches:
            watch.forget()
        raise
    pid = _new_id(process, suite)
    log_path = output_file(f"{pid}.log")
    for watch in watches:
        # Saved with the watch, so after a restart the agent can read what the command printed before it was lost
        watch.meta.update(pid=pid, log=log_path.as_posix())
    if inbox is not None:
        inbox._notify_change()

    def stop_watchers() -> None:
        for watch in watches:
            watch.cancel()

    entry = _entry(command, process, [], suite, stop_watchers=stop_watchers, log=log_path.as_posix())
    entry["reader"] = threading.Thread(target=_read_output, args=(entry, log_path.open("w", encoding="utf-8"), lines),
                                       daemon=True)
    entry["reader"].start()
    background_processes[pid] = entry
    _show_shell(pid, entry)
    if exits is not None:
        exits.follow(entry)

    time.sleep(0.5)
    first = _new_output(entry)
    status = "running" if process.poll() is None else f"exited with code {process.returncode}"
    notes: list[str] = []
    if notify:
        notes.append("Will notify this task automatically when it exits.")
    if notify_on is not None:
        notes.append(f"Will notify on /{notify_on.pattern}/ (cooldown {notify_cooldown:g}s).")
    notify_note = (" " + " ".join(notes)) if notes else ""
    busy = _machine_note()
    if busy:
        notify_note += f"\n{busy}"
    return (f"Started {pid} in the background ({status}): {command}{notify_note}\n"
            f"{clip_middle(first, 4000) if first else '(no output yet)'}\n"
            f"Its output is logged to {entry['log']}; read_process(\"{pid}\") shows what it prints next; "
            f"stop_process(\"{pid}\") stops it.")


def _machine_note() -> str:
    """
    A warning when the machine is already busy as a background command starts: heavy jobs started side by side
    on a loaded machine slow each other down or run it out of memory, which the agent can't see from inside.
    """
    try:
        cpus = os.cpu_count() or 1
        load = os.getloadavg()[0]
        used, total = machine.memory_stats()
    except (OSError, AttributeError):
        return ""
    busy = []
    if load >= cpus * 0.9:
        busy.append(f"load {load:.1f} on {cpus} cores")
    if used is not None and total:
        free = total - used
        if free < max(1_500_000_000, total * 0.1):
            busy.append(f"{free / 1e9:.1f} GB of {total / 1e9:.0f} GB memory free")
    if not busy:
        return ""
    running = [pid for pid, entry in background_processes.items() if entry["process"].poll() is None]
    mine = f"; {len(running)} of your background commands are running ({', '.join(running)})" if len(running) > 1 else ""
    return (f"Note: this machine is busy ({', '.join(busy)}{mine}). More heavy jobs at once may slow them all or "
            f"run it out of memory: consider waiting for one to finish (list_processes).")


@function("Schedule an automatic wake-up for this task after a delay, so you can end your reply now and be woken "
          "later to check on something that can't wake you itself (a build on another machine, a server; not a "
          "session that reports to this one, which wakes you). Set `every` (> 0) to repeat on an interval "
          "until stopped with /watchers stop <id> or /new. Only available in an interactive terminal session; "
          "persists across --continue/--resume.")
def schedule_wakeup(
    seconds: Annotated[float, "Delay in seconds before delivering the wake-up (must be > 0, at most 86400)"],
    note: Annotated[str, "Short note reminding yourself what to check or do when woken up"],
    every: Annotated[float, "Optional repeat interval in seconds (0 for one-shot; at most 86400)"] = 0,
) -> str:
    from modulus.core.resources.inbox import require_inbox

    delay = float(seconds)
    interval = float(every or 0)
    cleaned = note.strip()
    inbox = require_inbox()
    inbox.schedule_wakeup(delay, cleaned, every=interval)
    if interval > 0:
        return f"Scheduled recurring wake-up in {delay:g}s (every {interval:g}s): {cleaned}"
    return f"Scheduled wake-up in {delay:g}s: {cleaned}"


def _new_output(entry: dict) -> str:
    lines = entry["output"][entry["read"]:]
    entry["read"] += len(lines)
    return "".join(lines)


def _process(pid: str) -> dict:
    if pid not in background_processes:
        known = ", ".join(f"{k} ({v['command'][:40]})" for k, v in background_processes.items()) or "none"
        raise ValueError(f"no background command {pid!r}. Started so far: {known}")
    return background_processes[pid]


@function("Show what a command started with run_command(background=true) printed since you last looked, and "
          "whether it's still running. `wait` seconds waits for more output first (for a server to start).",
          read_only=True)
def read_process(id: Annotated[str, "The id run_command gave, like p1"],
                 wait: Annotated[int, "Seconds to wait for new output (at most 60)"] = 0) -> str:
    entry = _process(id)
    stopped = stop_flag()
    deadline = time.monotonic() + max(0, min(int(wait or 0), 60))
    while time.monotonic() < deadline and entry["process"].poll() is None and len(entry["output"]) <= entry["read"]:
        if stopped is not None and stopped():
            break
        time.sleep(0.2)
    process = entry["process"]
    status = "running" if process.poll() is None else f"exited with code {process.returncode}"
    if process.poll() is not None:
        entry["reader"].join(1)
    output = _new_output(entry)
    shown = _clip_saved(output, log=entry.get("log")) if output else "(no new output)"
    return f"{id} ({status}): {entry['command']}\n{shown}"


@function("List the commands running in the background (started with run_command(background=true), or moved there "
          "when they went quiet): id, status, how long they've run, the command, and the file their output is "
          "logged to.", read_only=True)
def list_processes() -> str:
    if not background_processes:
        return "No commands are running in the background."
    lines = []
    for pid, entry in background_processes.items():
        code = entry["process"].poll()
        status = "running" if code is None else f"exited with code {code}"
        # Not the terminal's duration(): the agent gets minutes and two digits of seconds, however long it runs
        minutes, seconds = divmod(int(time.time() - entry["started"]), 60)
        log = f" (output: {entry['log']})" if entry.get("log") else ""
        command = one_line(entry["command"], 120)
        lines.append(f"{pid} {status}, {minutes}m{seconds:02d}s: {command}{log}")
    return "\n".join(lines)


@function("Stop a command started with run_command(background=true), and everything it started.")
def stop_process(id: Annotated[str, "The id run_command gave, like p1"]) -> str:
    entry = _process(id)
    code = _stop(entry)
    output = _new_output(entry)
    background_processes.pop(id, None)
    return f"Stopped {id} (exit code {code}): {entry['command']}\n{clip_middle(output, 4000)}".rstrip()


def _stop(entry: dict) -> int | None:
    import signal
    stop_watchers = entry.get("stop_watchers")
    if callable(stop_watchers):
        stop_watchers()
    process = entry["process"]
    if process.poll() is None:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(process.pid, sig)
            except (ProcessLookupError, PermissionError):
                break
            try:
                process.wait(3)
                break
            except subprocess.TimeoutExpired:
                continue
    entry["reader"].join(1)
    return process.returncode


def stop_all() -> None:
    """Stop every background command (when modulus exits)."""
    for pid in list(background_processes):
        _stop(background_processes.pop(pid))
