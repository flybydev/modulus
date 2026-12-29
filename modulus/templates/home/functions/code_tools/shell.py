# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import itertools
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Annotated, Any

from code_tools import rewind
from code_tools.diagnostics import tells_errors
from code_tools.git_flow import _full_suite, _processes_of, _share, test_command
from code_tools.permissions import (  # noqa: F401  (others import some of these from here)
    _matches,
    _permission_workspace,
    _rules,
)
from code_tools.shell_approve import (  # noqa: F401  (others import some of these from here)
    SCRIPT_CHARS,
    _approve,
    _refuse_denied,
    _sandbox_or_approve,
    _scripts_outside,
    _secrets_allowed,
    _secrets_in,
    _unapproved,
    _unapproved_keys,
    command_action,
)
from code_tools.shell_calls import (  # noqa: F401  (others import some of these from here)
    reaches_beyond,
)
from code_tools.shell_danger import (  # noqa: F401  (others import some of these from here)
    _EDIT_TOOLS,
    _FORK_BOMB,
    _PIPE_TO_SHELL,
    _PYTHON_WRITES,
    _RAW_DEVICE_WRITE,
    SYSTEM_DIRS,
    _dangerous_delete_target,
    _segment_dangerous_reason,
    dangerous_reason,
    destructive_reason,
    trap_reason,
    workaround_reason,
)
from code_tools.shell_read import (  # noqa: F401  (others import some of these from here)
    _REDIRECT_OPS,
    _SUBSHELL_CMD,
    ASSIGNMENT,
    SAFE_ENV,
    SEPARATORS,
    SHELLS,
    _folders,
    _has_short_flag,
    _inner_commands,
    _segments,
    _split_for_danger,
)
from code_tools.shell_rules import (  # noqa: F401  (others import some of these from here)
    REMOTE_READS,
    SAFE_COMMANDS,
    _approval_key,
    _git_safe,
    _program,
    _python_safe,
    _remote_segments,
    _segment_safe,
    _stood_in_for,
    command_is_safe,
    denied_by,
    settings_changed,
)
from code_tools.state import (
    COMMAND_TIMEOUT,
    MAX_OUTPUT,
    SENSITIVE,
    TEST_TIMEOUT,
    StillRunning,
    _clip_middle,
    _processes,
    _read,
    _resolve,
    _stop_flag,
    output_file,
    project_env,
    run_process,
    sandbox_on,
    sandboxed,
    with_coauthor,
    workspace,
)
from modulus.core.machine_lock import FULL_TEST_RUN, MachineLock
from modulus.core.resources.tool import function
from modulus.core.worktree import in_read_only_checkout


def _only_reads(command: str) -> bool:
    """
    Whether a command changes nothing here whatever has been approved: every part of it is in REMOTE_READS, by its
    plain name (a path could be a script of the repository's), with no substitution and no redirect to a file. Git only
    in this checkout: the settings of another folder can name programs it runs.
    """
    segments = _remote_segments(command)
    folders = _folders(command, segments or [])
    for tokens in segments or []:
        program, args = _program(tokens)
        if program is None or not any(token == program for token in tokens[:len(tokens) - len(args)]):
            return False
        rule = REMOTE_READS.get(program, False)
        if rule is False or (rule is not None and not rule(args)):
            return False
        if _stood_in_for(program) or (program == "git" and folders is None):
            return False
        # grep -O runs a program on what it finds, `remote -v update` fetches, and `reflog expire` deletes entries
        if program == "git" and (any(a.startswith("-O") for a in args) or (args[0] == "remote" and len(args) > 2)
                                 or (args[0] == "reflog" and args[1:2] not in ([], ["show"]))):
            return False
    return bool(segments)


# The script a repository runs all its checks with, the whole test suite included
CHECK_SCRIPT = "check.sh"
# pytest options that keep it from running the whole suite: they pick tests, or run none
_PYTEST_PARTIAL = {"--lf", "--last-failed", "--sw", "--stepwise", "--co", "--collect-only", "--version", "-V", "--help",
                   "-h", "--fixtures", "--markers"}
# Those of them that run none
_PYTEST_NO_TESTS = _PYTEST_PARTIAL - {"--lf", "--last-failed", "--sw", "--stepwise"}
# pytest options whose value can be a path that isn't a test to run
_PYTEST_PATH_OPTIONS = {"--ignore", "--deselect", "--rootdir", "--confcutdir", "--junitxml", "--junit-xml", "-c",
                        "--basetemp"}


def _whole_pytest(args: list[str]) -> bool:
    """Whether pytest with these arguments runs the whole suite, rather than the tests a path, -k or -m names."""
    root = workspace().resolve()
    whole = {root, root / "tests", root / "test"}
    before = ""
    for arg in args:
        option, before = before, arg
        if option in _PYTEST_PATH_OPTIONS:
            continue
        if option == "-m":
            if not arg.startswith("not "):    # `-m "not slow"` is still most of it
                return False
        elif arg in _PYTEST_PARTIAL or arg.startswith("-k"):
            return False
        elif not arg.startswith("-"):
            path = (root / arg).resolve()
            if "::" in arg or arg.endswith(".py") or (path.exists() and path not in whole):
                return False
    return True


def _runs_full_suite(command: str) -> bool:
    """Whether a command runs a whole test suite on this machine: check.sh, pytest over everything, or the test command."""
    suite = test_command() or ""
    if command.strip() == suite:
        return True
    try:
        suite_words = [word for word in shlex.split(suite) if not word.startswith("-")]
    except ValueError:
        suite_words = []
    for (program, *args), host in _inner_commands(command):
        if host is not None:
            continue
        script = next((a for a in args if not a.startswith("-")), "") if program in SHELLS else program
        if os.path.basename(script) == CHECK_SCRIPT:
            return True
        given = _pytest_arguments(program, args)
        if given is not None:
            if _whole_pytest(given):
                return True
        elif suite_words and [program, *(a for a in args if not a.startswith("-"))] == suite_words:
            return True
    return False


def _pytest_arguments(program: str, args: list[str]) -> list[str] | None:
    """What pytest gets from a command that runs it (`pytest`, `python -m pytest`, `uv run pytest`; not `grep pytest`)."""
    if program == "pytest":
        return args
    at = next((i for i, a in enumerate(args, 1) if a == "pytest"), None)
    if at is None or not (args[0] == "run" or (program.startswith("python") and args[at - 2:at - 1] == ["-m"])):
        return None
    return args[at:]


def _processes_of_some_tests(command: str) -> int:
    """How many processes the pytest runs in a command use at most, 0 when it runs none here."""
    most = 0
    for (program, *args), host in _inner_commands(command):
        given = _pytest_arguments(program, args) if host is None else None
        if given is not None and not _PYTEST_NO_TESTS & set(given):
            most = max(most, _processes_of(shlex.join(["pytest", *given])))
    return most


def _turn(command: str) -> AbstractContextManager[MachineLock | None]:
    """What a command waits for before it runs: the full test run's turn, cores for a run of some tests, or nothing."""
    if _runs_full_suite(command):
        return _full_suite()
    processes = _processes_of_some_tests(command)
    return _share(processes, fixed=True) if processes else nullcontext()


@function("Run a shell command in the workspace (bash), e.g. `git diff`, `ruff check src`. For tests use run_tests if you "
          "have it (`paths`, `keyword` or `changed` for some of them): it runs many on several cores, which pytest typed "
          "here doesn't. Reading, searching, read-only git, tests and linters run straight away; anything else asks the "
          "person first. Output is cut in the middle when it's long.")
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
    _refuse_denied(command)
    secrets = _secrets_in(command)
    if secrets:
        # Even an otherwise safe command (cat) would send a secret file to the model's provider
        _secrets_allowed(secrets)
    trap = trap_reason(command)
    if trap:
        raise ValueError(f"not run: {trap}")
    workaround = workaround_reason(command, background)
    if workaround:
        raise ValueError(f"not run: {workaround}")
    read_only = in_read_only_checkout()
    if read_only:
        # No worktree keeps this from the person's files, so no approval, saved rule or sandbox makes it run
        if not _only_reads(command):
            raise ValueError("not run: this request works in the person's own checkout, where only commands that read "
                             "run (ls, grep, git log, ...: no tests, scripts, substitutions or redirects, and git only here). Answer "
                             "from reading, or if the answer takes running it, call hand_over: it asks the person, "
                             "and on their yes the quick agent runs it in a worktree")
    elif not command_is_safe(command):
        refused = _sandbox_or_approve(command)
        if refused:
            raise ValueError(refused)
    command = with_coauthor(command)
    # Tests take their turn or their cores on this machine first: the wait isn't part of the command's own time
    with nullcontext() if read_only else _turn(command) as suite:
        if background:
            return _start_background(command, notify=notify, notify_on=compiled_pattern, notify_cooldown=cooldown,
                                     suite=suite)
        return _run_to_the_end(command, max(1, min(int(timeout or COMMAND_TIMEOUT), TEST_TIMEOUT)), read_only, suite)


def _run_to_the_end(command: str, seconds: int, read_only: bool, suite: MachineLock | None) -> str:
    """Run a command and return its output, or leave it in the background when it goes quiet (with its `suite`: _turn)."""
    # Nothing it does needs undoing, and what the person saves meanwhile isn't this request's
    scanned = None if read_only else rewind.before_command()
    try:
        use_sandbox = sandbox_on()
        code, output = run_process(command, workspace(), seconds, _stop_flag(), sandbox=use_sandbox,
                                   quiet=_quiet_limit())
    except StillRunning as e:
        rewind.after_command(scanned)
        pid = _keep_in_background(command, e, suite)
        so_far = "".join(e.output).rstrip()
        return (f"Still running after {e.elapsed:.0f}s, the last {e.quiet:.0f}s without output or using the CPU here, "
                f"so it was moved to the background as {pid} (nothing was stopped).\n"
                f"{_clip_middle(so_far, 4000) if so_far else '(no output yet)'}\n"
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
    from modulus.core.resources.agent import ORIGIN_WORKSPACE

    candidates: list[Path] = [folder]
    origin = ORIGIN_WORKSPACE.get()
    if origin:
        origin_path = Path(origin)
        if origin_path != folder:
            candidates.append(origin_path)
    for base in candidates:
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
    existing = os.environ.get("PYTHONPATH", "")
    if existing:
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
    _refuse_denied(cmd)
    touched = [t for t in re.split(r"[\s'\"(),=]+", code) if t and SENSITIVE.search(os.path.expanduser(t))]
    if touched:
        _secrets_allowed(", ".join(touched[:3]))
    if _PYTHON_WRITES.search(code):
        raise ValueError(f"not run: Write files in the workspace with {_EDIT_TOOLS}")
    refused = _sandbox_or_approve(cmd)
    if refused:
        raise ValueError(refused)
    seconds = max(1, min(int(timeout or COMMAND_TIMEOUT), TEST_TIMEOUT))
    env = {"PYTHONPATH": _pythonpath_for(folder)}
    scanned = rewind.before_command()
    try:
        use_sandbox = sandbox_on()
        exit_code, output = run_process(cmd, folder, seconds, _stop_flag(), env=env, sandbox=use_sandbox,
                                        quiet=_quiet_limit())
    except StillRunning as e:
        rewind.after_command(scanned)
        pid = _keep_in_background(cmd, e)
        so_far = "".join(e.output).rstrip()
        return (f"Still running after {e.elapsed:.0f}s, the last {e.quiet:.0f}s without output or using the CPU here, "
                f"so it was moved to the background as {pid} (nothing was stopped).\n"
                f"{_clip_middle(so_far, 4000) if so_far else '(no output yet)'}\n"
                f"read_process(\"{pid}\", wait=60) waits for what it prints next; stop_process(\"{pid}\") stops it.")
    except TimeoutError as e:
        rewind.after_command(scanned)
        raise ValueError(f"stopped after {seconds}s without finishing. Output so far:\n"
                         f"{_clip_saved(str(e), 4000)}")
    rewind.after_command(scanned)
    output = output.rstrip()
    return f"exit code {exit_code}\n{_clip_saved(output) if output else '(no output)'}"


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
    return (f"{_clip_middle(text, limit)}\n[the whole output ({lines} lines) is in {log}: read_file it with offset "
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
            file = _resolve(token)
        except ValueError:
            continue
        if file.is_file():
            _read[file] = file.stat().st_mtime_ns


# ---------------------------------------------------------------------------
# Commands that keep running
# ---------------------------------------------------------------------------

# Output kept per background command; older output is dropped
BACKGROUND_OUTPUT = 200000


class _PatternWatcher:
    """Watches lines from a background process's existing reader thread and batches regex matches."""

    def __init__(
        self,
        pid: str,
        command: str,
        pattern: re.Pattern[str],
        cooldown: float,
        inbox: Any,
        generation: int,
        watch: Any,
    ) -> None:
        self._pid = pid
        self._command = command
        self._pattern = pattern
        self._cooldown = cooldown
        self._inbox = inbox
        self._generation = generation
        self._watch = watch
        self._lock = threading.Lock()
        self._pending: list[dict[str, Any]] = []
        self._last_delivered: float | None = None
        self._timer: threading.Timer | None = None
        self._cancelled = False
        self.match_count = 0

    def label(self) -> str:
        with self._lock:
            n = self.match_count
        noun = "match" if n == 1 else "matches"
        return f"{self._command} (/{self._pattern.pattern}/, {n} {noun})"

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            self._pending.clear()
            timer = self._timer
            self._timer = None
        if timer is not None:
            timer.cancel()
        self._watch.end("its command was stopped")

    def fail(self, error: Exception) -> None:
        with self._lock:
            self._cancelled = True
        self._watch.fail(error)

    def on_line(self, line: str, output: list[str]) -> None:
        text = line.rstrip("\r\n")
        to_deliver: list[dict[str, Any]] | None = None
        with self._lock:
            if self._cancelled:
                return
            for rec in self._pending:
                if len(rec["after"]) < 2:
                    rec["after"].append(text)
            if not self._pattern.search(text):
                return
            self.match_count += 1
            before = [line_item.rstrip("\r\n") for line_item in output[-3:-1]]
            rec = {"line": text, "before": before, "after": []}
            now = time.monotonic()
            if self._last_delivered is None or (now - self._last_delivered) >= self._cooldown:
                self._last_delivered = now
                to_deliver = self._pending + [rec]
                self._pending = []
                if self._timer is not None:
                    self._timer.cancel()
                    self._timer = None
            else:
                self._pending.append(rec)
                if self._timer is None:
                    delay = max(0.0, self._cooldown - (now - self._last_delivered))
                    timer = threading.Timer(delay, self._flush_timer)
                    timer.daemon = True
                    self._timer = timer
                    timer.start()
        if to_deliver is not None:
            self._deliver(to_deliver)

    def _flush_timer(self) -> None:
        try:
            self._flush()
        except Exception as exc:
            self.fail(exc)

    def _flush(self) -> None:
        to_deliver: list[dict[str, Any]] | None = None
        with self._lock:
            self._timer = None
            if self._cancelled or not self._pending:
                return
            self._last_delivered = time.monotonic()
            to_deliver = list(self._pending)
            self._pending.clear()
        if to_deliver is not None:
            self._deliver(to_deliver)

    def on_eof(self, reason: str) -> None:
        to_deliver: list[dict[str, Any]] | None = None
        with self._lock:
            timer = self._timer
            self._timer = None
            if not self._cancelled and self._pending:
                to_deliver = list(self._pending)
                self._pending.clear()
            self._cancelled = True
        if timer is not None:
            timer.cancel()
        if to_deliver is not None:
            self._deliver(to_deliver)
        self._watch.end(reason)

    def _deliver(self, batch: list[dict[str, Any]]) -> None:
        blocks: list[str] = []
        for rec in batch:
            lines: list[str] = []
            for ctx in rec["before"]:
                lines.append(f"  {ctx}")
            lines.append(f"> {rec['line']}")
            for ctx in rec["after"]:
                lines.append(f"  {ctx}")
            blocks.append("\n".join(lines))
        body = _clip_middle("\n---\n".join(blocks), 4000)
        noun = "match" if len(batch) == 1 else "matches"
        msg = (
            f"[automatic] background {self._pid} ({self._command}) matched "
            f"/{self._pattern.pattern}/ ({len(batch)} {noun}):\n{body}"
        )
        self._watch.event(f"matched: {batch[-1]['line']}")
        self._inbox.deliver(msg, generation=self._generation)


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
            _processes.pop(pid, None)

    inbox.add_shell(Shell(id=pid, command=entry["command"], since=entry["started"], poll=entry["process"].poll,
                          tail=lambda lines: "".join(entry["output"][-lines:]) if lines > 0 else "", stop=stop,
                          log=entry.get("log")))


def _keep_in_background(command: str, running: StillRunning, suite: MachineLock | None = None) -> str:
    """Carry on with a command run_process handed over, as one started in the background."""
    import atexit
    if suite is not None:
        suite.keep_until_exit(running.process)
    if not _processes:
        atexit.register(stop_all)
    pid = _next_process_id()
    _processes[pid] = {"process": running.process, "output": running.output, "read": len(running.output),
                       "size": 0, "dropped": 0, "command": command, "started": time.time() - running.elapsed,
                       "stop_watchers": None, "reader": running.reader,
                       "suite_in": workspace() if suite is not None and suite.name == FULL_TEST_RUN else None}
    _show_shell(pid, _processes[pid])
    return pid


def _start_background(
    command: str,
    notify: bool = False,
    notify_on: re.Pattern[str] | None = None,
    notify_cooldown: float = 30.0,
    suite: MachineLock | None = None,
) -> str:
    import atexit

    inbox = None
    exit_watch = None
    gen = None
    cancel_notify = threading.Event()
    pattern_watch = None
    pattern_gen = None
    pattern_watcher_ref: list[_PatternWatcher | None] = [None]

    if notify or notify_on is not None:
        from modulus.core.resources.inbox import require_inbox

        inbox = require_inbox()

    notify_meta: dict[str, object] | None = None
    pattern_meta: dict[str, object] | None = None

    if notify:
        assert inbox is not None
        notify_meta = {"pid": "", "command": command}
        exit_watch, gen = inbox.register(cancel_notify.set, kind="notify", label=command, meta=notify_meta)

    if notify_on is not None:
        assert inbox is not None

        def _cancel_pattern() -> None:
            pw = pattern_watcher_ref[0]
            if pw is not None:
                pw.cancel()

        def _pattern_label() -> str:
            pw = pattern_watcher_ref[0]
            if pw is not None:
                return pw.label()
            return f"{command} (/{notify_on.pattern}/, 0 matches)"

        pattern_meta = {
            "pid": "",
            "command": command,
            "pattern": notify_on.pattern,
            "cooldown": float(notify_cooldown),
        }
        try:
            pattern_watch, pattern_gen = inbox.register(
                _cancel_pattern,
                kind="notify_on",
                label=_pattern_label,
                meta=pattern_meta,
            )
        except Exception:
            if exit_watch is not None:
                exit_watch()
            raise

    from modulus.core.session_bus import session_env

    try:
        process = subprocess.Popen(sandboxed(command, workspace()), cwd=workspace(), stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True, errors="replace",
                                   start_new_session=True,
                                   env={**os.environ, "GIT_PAGER": "cat", "PAGER": "cat", "CI": "1",
                                        **session_env(), **project_env(workspace())})
    except Exception:
        if exit_watch is not None:
            exit_watch()
        if pattern_watch is not None:
            pattern_watch()
        raise
    if suite is not None:
        suite.keep_until_exit(process)
    if not _processes:
        atexit.register(stop_all)
    pid = _next_process_id()
    if notify_meta is not None:
        notify_meta["pid"] = pid
    if pattern_meta is not None:
        pattern_meta["pid"] = pid
    if inbox is not None and (notify_meta is not None or pattern_meta is not None):
        inbox._notify_change()

    pattern_watcher: _PatternWatcher | None = None
    if notify_on is not None:
        assert inbox is not None and pattern_watch is not None and pattern_gen is not None
        pattern_watcher = _PatternWatcher(
            pid=pid,
            command=command,
            pattern=notify_on,
            cooldown=notify_cooldown,
            inbox=inbox,
            generation=pattern_gen,
            watch=pattern_watch,
        )
        pattern_watcher_ref[0] = pattern_watcher

    def _stop_watchers() -> None:
        cancel_notify.set()
        if exit_watch is not None:
            exit_watch.end("its command was stopped")
        if pattern_watcher is not None:
            pattern_watcher.cancel()

    log_path = output_file(f"{pid}.log")
    log = log_path.open("w", encoding="utf-8")
    # Saved with the watchers, so after a restart the agent can read what the command printed before it was lost
    for meta in (notify_meta, pattern_meta):
        if meta is not None:
            meta["log"] = log_path.as_posix()
    entry = {"process": process, "output": [], "size": 0, "read": 0, "dropped": 0, "command": command,
             "started": time.time(), "stop_watchers": _stop_watchers, "log": log_path.as_posix(),
             "suite_in": workspace() if suite is not None and suite.name == FULL_TEST_RUN else None}

    def ended() -> str:
        """Why the output ended: the command exited, or it closed its output and goes on."""
        try:
            return f"its command exited with code {process.wait(1)}"
        except subprocess.TimeoutExpired:
            return "its command closed its output"

    def read() -> None:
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
                if pattern_watcher is not None:
                    try:
                        pattern_watcher.on_line(line, entry["output"])
                    except Exception as exc:
                        # The watch is over, but the command's output is still read and logged
                        pattern_watcher.fail(exc)
        finally:
            log.close()
            if pattern_watcher is not None:
                try:
                    pattern_watcher.on_eof(ended())
                except Exception as exc:
                    pattern_watcher.fail(exc)

    entry["reader"] = threading.Thread(target=read, daemon=True)
    entry["reader"].start()
    _processes[pid] = entry
    _show_shell(pid, entry)

    if notify and inbox is not None and exit_watch is not None:
        def _watch_exit() -> None:
            try:
                while process.poll() is None:
                    if cancel_notify.wait(0.1):
                        return
                entry["reader"].join(timeout=1.0)
                if cancel_notify.is_set():
                    return
                code = process.returncode
                tail = "".join(entry["output"][-30:]).rstrip()
                tail_text = _clip_middle(tail, 4000) if tail else "(no output)"
                msg = (f"[automatic] background {pid} ({command}) exited {code}; last 30 lines:\n{tail_text}\n"
                       f"[its whole output is in {entry['log']}]")
                exit_watch.event(f"exited with code {code}")
                inbox.deliver(msg, generation=gen)
                exit_watch.end(f"its command exited with code {code}")
            except Exception as exc:
                exit_watch.fail(exc)

        threading.Thread(target=_watch_exit, daemon=True).start()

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
            f"{_clip_middle(first, 4000) if first else '(no output yet)'}\n"
            f"Its output is logged to {entry['log']}; read_process(\"{pid}\") shows what it prints next; "
            f"stop_process(\"{pid}\") stops it.")


def _machine_note() -> str:
    """
    A warning when the machine is already busy as a background command starts: heavy jobs started side by side
    on a loaded machine slow each other down or run it out of memory, which the agent can't see from inside.
    """
    try:
        from modulus.core.resources.runtime.dashboard import telemetry
        cpus = os.cpu_count() or 1
        load = os.getloadavg()[0]
        used, total = telemetry._memory_stats()
    except (OSError, AttributeError, ImportError):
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
    running = [pid for pid, entry in _processes.items() if entry["process"].poll() is None]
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


@function("Open a new background task in this terminal chat running a prompt, without stealing focus, and "
          "return its task number. Use this for monitoring so the main task stays free for the person. "
          "Only available in an interactive terminal session; the new task's first message is visibly marked "
          "as agent-started and never counts as user approval.")
def start_task(
    prompt: Annotated[str, "The prompt for the new background task to run"],
    title: Annotated[str, "Optional short title for the task list"] = "",
) -> str:
    from modulus.core.resources.inbox import require_spawner

    spawner = require_spawner()
    tid = spawner(prompt, title)
    return f"Started task #{tid}"


def _new_output(entry: dict) -> str:
    lines = entry["output"][entry["read"]:]
    entry["read"] += len(lines)
    return "".join(lines)


def _process(pid: str) -> dict:
    if pid not in _processes:
        known = ", ".join(f"{k} ({v['command'][:40]})" for k, v in _processes.items()) or "none"
        raise ValueError(f"no background command {pid!r}. Started so far: {known}")
    return _processes[pid]


@function("Show what a command started with run_command(background=true) printed since you last looked, and "
          "whether it's still running. `wait` seconds waits for more output first (for a server to start).",
          read_only=True)
def read_process(id: Annotated[str, "The id run_command gave, like p1"],
                 wait: Annotated[int, "Seconds to wait for new output (at most 60)"] = 0) -> str:
    entry = _process(id)
    stopped = _stop_flag()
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
    if not _processes:
        return "No commands are running in the background."
    lines = []
    for pid, entry in _processes.items():
        code = entry["process"].poll()
        status = "running" if code is None else f"exited with code {code}"
        minutes, seconds = divmod(int(time.time() - entry["started"]), 60)
        log = f" (output: {entry['log']})" if entry.get("log") else ""
        command = " ".join(entry["command"].split())
        command = command if len(command) <= 120 else command[:117] + "..."
        lines.append(f"{pid} {status}, {minutes}m{seconds:02d}s: {command}{log}")
    return "\n".join(lines)


@function("Stop a command started with run_command(background=true), and everything it started.")
def stop_process(id: Annotated[str, "The id run_command gave, like p1"]) -> str:
    entry = _process(id)
    code = _stop(entry)
    output = _new_output(entry)
    _processes.pop(id, None)
    return f"Stopped {id} (exit code {code}): {entry['command']}\n{_clip_middle(output, 4000) if output else ''}".rstrip()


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
    for pid in list(_processes):
        _stop(_processes.pop(pid))
