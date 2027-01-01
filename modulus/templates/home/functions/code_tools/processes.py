# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Running a program for the agent: inside the system's sandbox when that's on, with the repository's own environment, and
stopped with all it started when its request is.
"""

import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from code_tools.state import project_var
from code_tools.stopping import progress_reporter


def sandbox_on() -> bool:
    return (project_var("SANDBOX") or "off").lower() in ("on", "true", "yes")


def sandbox_network() -> bool:
    """Whether sandboxed commands may reach other machines (SANDBOX_NETWORK, on unless set to off)."""
    return (project_var("SANDBOX_NETWORK") or "on").lower() not in ("off", "false", "no")


def sandboxed(command: str, folder: Path, sandbox: bool | None = None, network: bool | None = None) -> list[str]:
    """
    How to run a shell command: plain bash, or with SANDBOX = "on", inside the system's sandbox, where it can
    read everything but write only in `folder` (the workspace, or a baseline's worktree) and temporary folders.
    With SANDBOX_NETWORK = "off" it can't reach other machines either (this one, localhost, still works).
    """
    enabled = sandbox if sandbox is not None else sandbox_on()
    if not enabled:
        return ["bash", "-c", command]
    offline = not (network if network is not None else sandbox_network())
    import tempfile
    writable = {str(Path(folder).resolve()), str(Path(tempfile.gettempdir()).resolve()), "/private/tmp", "/tmp"}
    if sys.platform == "darwin":
        if not shutil.which("sandbox-exec"):
            raise ValueError("SANDBOX is on, but sandbox-exec isn't available on this Mac")
        paths = " ".join(f'(subpath "{p}")' for p in sorted(writable) if Path(p).exists())
        profile = ("(version 1)(allow default)(deny file-write*)"
                   f"(allow file-write* {paths} (literal \"/dev/null\") (regex #\"^/dev/(tty|fd/|stdout|stderr)\"))")
        if offline:
            # The last matching rule wins: everything out is refused, then this machine is let back in
            profile += ("(deny network-outbound)(allow network-outbound (remote ip \"localhost:*\") "
                        "(remote unix-socket))")
        return ["sandbox-exec", "-p", profile, "bash", "-c", command]
    if not shutil.which("bwrap"):
        raise ValueError("SANDBOX is on, but bwrap (bubblewrap) isn't installed: install it, or set SANDBOX = \"off\"")
    binds = [arg for p in sorted(writable) if Path(p).exists() for arg in ("--bind", p, p)]
    return ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", *binds, "--die-with-parent",
            *(["--unshare-net"] if offline else []), "bash", "-c", command]


class StillRunning(Exception):
    """A command that went quiet and was left running, for the caller to keep in the background."""

    def __init__(self, process: subprocess.Popen, output: list[str], reader, elapsed: float, quiet: float):
        super().__init__("the command is still running")
        self.process, self.output, self.reader = process, output, reader
        self.elapsed, self.quiet = elapsed, quiet


def _cpu_time(pgid: int) -> str:
    """The CPU time each process of a group has used, as ps prints it: it changes while one of them works."""
    try:
        listed = subprocess.run(["ps", "-A", "-o", "pgid=,pid=,time="], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    return "\n".join(line for line in listed.stdout.splitlines() if line.split()[:1] == [str(pgid)])


def project_env(folder: Path) -> dict[str, str]:
    """
    The repository's own environment for its commands: its virtualenv (.venv or venv) and node_modules/.bin first
    on PATH, as if activated, so `python`, `pytest` or `eslint` in a command are the project's, not the system's.
    """
    found = []
    venv = next((folder / name for name in (".venv", "venv") if (folder / name / "bin" / "python").exists()), None)
    if venv is not None:
        found.append(str(venv / "bin"))
    if (folder / "node_modules" / ".bin").is_dir():
        found.append(str(folder / "node_modules" / ".bin"))
    if not found:
        return {}
    env = {"PATH": os.pathsep.join([*found, os.environ.get("PATH", "")])}
    if venv is not None:
        env["VIRTUAL_ENV"] = str(venv)
    return env


def command_env(folder: Path, env: dict[str, str] | None = None) -> dict[str, str]:
    """The environment of a command in `folder`: no pager to wait in, its session's and the repository's own, then `env`."""
    from modulus.core.sessions.bus import session_env
    return {**os.environ, "GIT_PAGER": "cat", "PAGER": "cat", "CI": "1",
            **session_env(), **project_env(folder), **(env or {})}


# Starts "$@" beside a process that waits for the end of its standard input, which only this process holds open, and then
# ends their process group. It's nobody's child, so a program that waits for all of its own doesn't wait for it,
# and a signal the run sends its whole group doesn't end it
_ENDS_WITH_US = '(exec 3<&0; (trap "" HUP INT QUIT TERM; read -r _ <&3; kill -9 0) >/dev/null 2>&1 &); exec "$@" </dev/null'


def run_process(command: str, folder: Path, timeout: float, stopped: Callable[[], bool] | None = None,
                env: dict[str, str] | None = None, progress: Callable[[str], None] | None = None,
                sandbox: bool | None = None, quiet: float | None = None,
                expired: Callable[[float], bool] | None = None, leaves_nothing: bool = False) -> tuple[int, str]:
    """
    Run a shell command in its own process group, so it and everything it starts can be stopped at once:
    when `stopped()` turns true (the request was stopped) or it runs past `timeout` seconds. Returns the
    exit code and output (stdout and stderr together). Raises Stopped, or TimeoutError with the output so far.
    `progress` gets the latest line of output now and then (at most twice a second), for the person watching.
    While it runs, the agent isn't stalled: `timeout` bounds it. With `quiet`, a command that neither prints
    nor uses the CPU for that many seconds raises StillRunning and is left alone (it may wait on another host).
    `expired` decides instead of `timeout` when it's given: asked again and again, with the seconds since the start.
    With `leaves_nothing`, what is left in its process group is killed however it ends, also when this process does.
    """
    import signal
    import threading

    from modulus.core.resources.agent import Stopped, report_progress, running_agent

    agent = running_agent()
    args = sandboxed(command, folder, sandbox=sandbox)
    stdin, held = os.pipe() if leaves_nothing else (subprocess.DEVNULL, None)
    try:
        process = subprocess.Popen(
            ["/bin/sh", "-c", _ENDS_WITH_US, "sh", *args] if leaves_nothing else args, cwd=folder, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, stdin=stdin, text=True, errors="replace", start_new_session=True,
            env=command_env(folder, env))
    except BaseException:
        if held is not None:
            os.close(held)
        raise
    finally:
        if held is not None:
            os.close(stdin)
    output: list[str] = []
    progress = progress if progress is not None else progress_reporter()

    # Popen was given stdout=PIPE
    stdout = process.stdout
    assert stdout is not None

    def read() -> None:
        shown = 0.0
        for line in stdout:
            output.append(line)
            stripped = line.strip()
            if not stripped:
                continue
            now = time.monotonic()
            if progress is not None and now - shown >= 0.5:
                shown = now
                try:
                    progress(stripped[:200])
                except Exception:
                    pass        # the screen is only watching: never fail the command for it
            elif agent is not None:
                report_progress("", agent=agent)
    reader = threading.Thread(target=read, daemon=True)
    reader.start()

    def kill() -> None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        process.wait()
        reader.join(1)

    began = active = beat = looked = time.monotonic()
    lines, cpu = 0, ""
    try:
        while process.poll() is None:
            if stopped is not None and stopped():
                kill()
                raise Stopped()
            now = time.monotonic()
            if expired(now - began) if expired is not None else now > began + timeout:
                kill()
                raise TimeoutError("".join(output))
            if agent is not None and now - beat >= 0.5:
                beat = now
                report_progress("", agent=agent)
            if quiet is not None:
                if len(output) != lines:
                    lines, active = len(output), now
                elif now - active >= quiet / 2 and now - looked >= min(5.0, quiet / 4):
                    looked, used = now, _cpu_time(process.pid)
                    if used != cpu:
                        cpu, active = used, now
                    elif now - active >= quiet:
                        raise StillRunning(process, output, reader, now - began, now - active)
            time.sleep(0.1)
    finally:
        if held is not None:
            os.close(held)      # the process beside it ends the group, and until then the group's number is no one else's
    reader.join(5)
    return process.returncode, "".join(output)
