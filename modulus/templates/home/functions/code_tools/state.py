# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path

from modulus.core.approvals.session_grants import granted
from modulus.core.hooks import MAX_OUTPUT as MAX_OUTPUT
from modulus.core.hooks import clip_middle as _clip_middle  # noqa: F401  (re-exported to the code_tools modules)
from modulus.core.resources.human import NoOneToAsk, QuestionWithdrawn
from modulus.core.resources.human import ask_user as ask_person

SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache", ".pytest_cache", ".ruff_cache",
             "dist", "build", ".next", "target", ".tox", ".idea", ".DS_Store"}
# Lines read_file returns unless asked for more: everything read is sent again with every later model
# call, so whole large files fill the context fast. Searching first and reading the part that matters is cheaper
MAX_READ_LINES = 400
MAX_LINE_CHARS = 2000
COMMAND_TIMEOUT = 120
TEST_TIMEOUT = 900
GUIDES = ("AGENTS.md", "CLAUDE.md")
GUIDE_CHARS = 16000

# Programs that run without asking: None for any arguments, else a check on the arguments
GIT_READ = {"status", "diff", "log", "show", "rev-parse", "ls-files", "blame", "grep", "describe", "shortlog",
            "reflog", "cat-file", "merge-base", "whatchanged"}
TEST_WORDS = {"test", "tests", "lint", "typecheck", "check", "build", "vet", "fmt", "clippy"}

# What the person said not to ask about again in this chat session (see approvals/permissions.py for the keys)
_approved = granted
# Commands running in the background: id -> {"process", "output", "read", "command", "started"}
_processes: dict[str, dict] = {}
# Files read in this session, with the modification time they had: editing needs a fresh read
_read: dict[Path, int] = {}
# Workspaces where files may change because git can undo it, and (False) ones where the person said no
_edits_allowed: dict[Path, bool] = {}
# The todo list, one per workspace
_todos: dict[Path, list[str]] = {}


def _todo_file(root: Path) -> Path | None:
    """Where a workspace's todo list is kept on disk: in its git folder, which lasts exactly as long as the
    workspace (a flow's worktree included) and is never committed. None outside a git repository."""
    try:
        out = subprocess.run(["git", "rev-parse", "--absolute-git-dir"], cwd=root, capture_output=True, text=True,
                             timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    folder = out.stdout.strip()
    return Path(folder) / "modulus-todos.json" if out.returncode == 0 and folder else None


def save_todos(root: Path, items: list[str]) -> None:
    """Keep a workspace's todo list in memory and on disk, so a resumed or restarted request still has it."""
    import json
    _todos[root] = items
    file = _todo_file(root)
    if file is None:
        return
    try:
        if items:
            file.write_text(json.dumps(items), encoding="utf-8")
        else:
            file.unlink(missing_ok=True)
    except OSError:
        pass


def load_todos(root: Path) -> list[str]:
    """A workspace's todo list: from memory, or from disk after a restart."""
    import json
    if root in _todos:
        return _todos[root]
    file = _todo_file(root)
    try:
        items = json.loads(file.read_text(encoding="utf-8")) if file is not None and file.is_file() else []
    except (OSError, ValueError):
        items = []
    items = [str(i) for i in items] if isinstance(items, list) else []
    _todos[root] = items
    return items
# A @plan request's plan: "pending" until the person approves it (files can't change before), then "approved"
_plans: dict[Path, str] = {}
# Test results before the current change: workspace -> {"state", "failing", "summary", ...}
_baseline: dict[Path, dict] = {}
# The last test results, by the state of the files they ran on: a baseline that's already known
_results: dict[tuple[Path, str | None], dict] = {}
_static_results: dict[tuple[Path, str, tuple[str, ...] | None], dict] = {}
_targeted_results: dict[tuple[Path, str, str], dict] = {}
_passed_related: dict[tuple[Path, str], tuple[list[str], int | None, dict[str, int] | None]] = {}


def workspace() -> Path:
    from modulus.core.resources.agent import WORKSPACE_OVERRIDE
    root = Path(WORKSPACE_OVERRIDE.get() or os.environ.get("CODE_WORKSPACE")
                or os.environ.get("MODULUS_CWD") or os.getcwd()).resolve()
    if root == Path.home().resolve() or root == Path(root.anchor):
        raise ValueError(f"the workspace is {root}, which is too broad to work in: start `modulus run code` "
                         f"from inside a project folder, or set CODE_WORKSPACE")
    return root


def _resolve(path: str) -> Path:
    """A path inside the workspace (relative to it, or absolute). Raises for one outside it."""
    root = workspace()
    full = (root / os.path.expanduser(path)).resolve()
    if full != root and root not in full.parents:
        raise ValueError(f"{path} is outside the workspace ({root}); paths are relative to it")
    return full


def output_root() -> Path:
    """Where the whole output of commands is kept for every modulus process of this user (a temporary folder)."""
    import tempfile
    uid = getattr(os, "getuid", lambda: 0)()
    return Path(tempfile.gettempdir()).resolve() / f"modulus-output-{uid}"


def output_file(name: str) -> Path:
    """A new file for a command's whole output, in this process's folder: long output is cut in the middle for the
    model, and an agent that needs the cut part reads or searches this file instead of running the command again."""
    folder = output_root() / str(os.getpid())
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    return folder / name


def session_folder(create: bool = False) -> Path | None:
    """
    A folder of this chat session's own, outside every worktree, kept across its requests (a worktree is made again
    for each one): for briefs, logs and notes the agent keeps for itself. None outside a terminal chat session.
    """
    from modulus.core.sessions.bus import current_conversation

    session = current_conversation()
    if not session or not re.fullmatch(r"[\w.-]+", session):
        return None
    home = Path(os.environ.get("MODULUS_HOME") or Path.home() / ".modulus").expanduser()
    folder = (home / ".modulus" / "session-files" / session).resolve()
    if create:
        folder.mkdir(parents=True, exist_ok=True)
    return folder


def in_session_folder(full: Path) -> bool:
    folder = session_folder()
    return folder is not None and (full == folder or folder in full.parents)


def readable_outside(full: Path) -> bool:
    """
    Whether a path outside the workspace is read like one inside it: saved output, or, for a worktree, what git ignores
    in the checkout it was made from. That's the same workspace, of which the worktree has only the other files.
    """
    return output_root() in full.parents or _ignored_in_origin(full)


def _ignored_in_origin(full: Path) -> bool:
    from modulus.core.resources.agent import ORIGIN_WORKSPACE
    if not ORIGIN_WORKSPACE.get():
        return False
    origin = Path(ORIGIN_WORKSPACE.get() or "").resolve()
    # One that may hold secrets goes through permit(), which asks the person
    return origin in full.parents and not SENSITIVE.search(full.as_posix()) and git_ignores(full, origin)


def _checkout(folder: Path) -> tuple[Path, Path] | None:
    """The top folder of the checkout a folder is in, and the git folder it shares with the repository's worktrees."""
    for top in (folder, *folder.parents):
        git = top / ".git"
        try:
            if git.is_file():
                own = top / git.read_text(encoding="utf-8").partition("gitdir:")[2].strip()
                common = own / "commondir"
                return top, (own / common.read_text(encoding="utf-8").strip() if common.is_file() else own).resolve()
            if git.is_dir():
                return top, git.resolve()
        except (OSError, ValueError):
            return None
    return None


def git_ignores(full: Path, root: Path) -> bool:
    """Whether git ignores a path in the checkout at `root`, or, for a folder, all that's in it."""
    rel = full.relative_to(root)
    if ".git" in (part.lower() for part in rel.parts):
        return False

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=10)
    try:
        ignored = git("check-ignore", "-q", "--", rel.as_posix()).returncode
        if ignored == 0:
            return True
        # Above 1 git can't say (a path in a submodule)
        if ignored != 1 or not full.is_dir() or not any(full.iterdir()):
            return False
        # `design/*` ignores what's in the folder, and git doesn't say that of the folder itself. In any case: where
        # SRC is the folder src, git would list nothing in SRC
        others = git("ls-files", "--cached", "--others", "--exclude-standard", "--", f":(icase,literal){rel.as_posix()}")
        return others.returncode == 0 and not others.stdout
    except (OSError, subprocess.SubprocessError):
        return False


# Folders of dependencies, builds and caches: notes git ignores there aren't the project's
_NOT_NOTES = (".venv", "venv", "env", "node_modules", "site-packages", ".git", "dist", "build", ".modulus",
              "__pycache__", ".tox", ".pytest_cache", ".mypy_cache", ".ruff_cache", "target", "vendor")
PLANNING_NOTES_SHOWN = 12


def planning_notes() -> list[Path]:
    """
    Markdown notes in the person's checkout that git ignores (a roadmap, design notes kept out of the repository),
    outside dependency and build folders, at most PLANNING_NOTES_SHOWN. search and list_files skip ignored files,
    and a worktree doesn't have them, so without this an agent asked where to go next can't find the plan.
    """
    from modulus.core.resources.agent import ORIGIN_WORKSPACE
    try:
        root = Path(ORIGIN_WORKSPACE.get() or workspace()).resolve()
    except ValueError:
        return []
    excluded = [f":(exclude,glob)**/{name}/**" for name in _NOT_NOTES]
    try:
        out = subprocess.run(["git", "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--",
                              "*.md", *excluded], cwd=root, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    if out.returncode != 0:
        return []
    names = sorted(n for n in out.stdout.split("\0") if n and not set(Path(n).parts) & set(_NOT_NOTES))
    return [root / n for n in names[:PLANNING_NOTES_SHOWN]]


def planning_notes_brief() -> str:
    """The line naming planning_notes() for an agent's environment, or "" when there are none."""
    notes = planning_notes()
    if not notes:
        return ""
    root = workspace()
    shown = [str(p.relative_to(root)) if root in p.parents else str(p) for p in notes]
    return ("Notes git ignores (search and list_files skip them; read them with read_file at these paths), such as "
            "plans and design notes: " + ", ".join(shown))


def _shown(path: Path) -> str:
    """A path as tools show it: relative inside the workspace, absolute outside it (saved output)."""
    root = workspace()
    return _rel(path) if path == root or root in path.parents else path.as_posix()


# Files that hold secrets: reading one sends it to the model's provider, so the person is asked first. A name that only
# mentions secrets counts when its ending is one data is kept in: tokenizer.py, test_secrets.py and docs/secrets.md
# are code and text, and the bare words are in too many commands (`grep -rn secret src`). "token" has to end the name,
# in the singular: tokens.json and tokenizer_config.json are design tokens and a model's vocabulary.
_DATA_ENDINGS = ("json", "yaml", "yml", "toml", "ini", "cfg", "conf", "txt", "csv", "env", "properties", "xml", "plist")
_SECRET_DOTFILES = ("env", "netrc", "pgpass", "npmrc", "pypirc", "git-credentials", "htpasswd", "vault-token",
                    "s3cfg")
_KEY_ENDINGS = ("pem", "key", "p12", "pfx", "p8", "ppk", "jks", "keystore", "kdbx")
_KEY_COPIES = ("old", "bak", "backup", "orig")
SENSITIVE = re.compile(r"(^|/)(\.secrets|\.ssh|\.aws|\.gnupg|\.azure|\.kube|\.docker|\.config/gcloud|\.config/anthropic)(/|$)"
                       rf"|(^|/)\.({'|'.join(_SECRET_DOTFILES)})(\.[^/]*)?$|application_default_credentials"
                       rf"|\.({'|'.join(_KEY_ENDINGS)})$"
                       rf"|(^|/)id_(rsa|ed25519|ecdsa|dsa)([_-][^/.]*)?(\.({'|'.join(_KEY_COPIES)}))?$"
                       rf"|((secret|credential)[^/]*|token)\.({'|'.join(_DATA_ENDINGS)})$"
                       r"|(password|passwd)[^/]*\.(txt|csv)$|(service[-_]?account|firebase-adminsdk)[^/]*\.json$",
                       re.IGNORECASE)    # .ENV opens .env on macOS


# The same files as globs, for the programs that search (and id_rsa_work.pub or id_rsa_test.py: a glob can't tell them
# from id_rsa_work)
SENSITIVE_GLOBS = (
    *(f"**/{folder}{inside}" for folder in (".secrets", ".ssh", ".aws", ".gnupg", ".azure", ".kube", ".docker",
                                            ".config/gcloud", ".config/anthropic") for inside in ("", "/**")),
    *(f"**/.{name}{more}" for name in _SECRET_DOTFILES for more in ("", ".*")),
    "**/*application_default_credentials*", "**/*application_default_credentials*/**",
    *(f"**/*.{ending}" for ending in _KEY_ENDINGS),
    *(f"**/id_{kind}{more}" for kind in ("rsa", "ed25519", "ecdsa", "dsa")
      for more in ("", "[_-]*", *(f".{copy}" for copy in _KEY_COPIES))),
    *(f"**/*{word}.{ending}" for word in ("secret*", "credential*", "token") for ending in _DATA_ENDINGS),
    *(f"**/*{word}*.{ending}" for word in ("password", "passwd") for ending in ("txt", "csv")),
    *(f"**/*{word}*.json" for word in ("serviceaccount", "service[-_]account", "firebase-adminsdk")),
)


def _secrets_allowed(what: str) -> None:
    """Ask before something that would read secrets; raise when the person says no or no one can answer."""
    try:
        answer = ask_person(f"The code agent wants to read {what}, which may hold secrets (keys, passwords). Its "
                            f"contents would be sent to the model's provider. Allow it?", ["yes", "no"])
    except QuestionWithdrawn as e:
        raise ValueError(f"{what} wasn't read: {e}. If it's needed after all, try again: the person is asked anew")
    except NoOneToAsk:
        answer = "no"
    if answer != "yes":
        raise ValueError(f"{what} may hold secrets, and reading it wasn't allowed. Work without it; ask the "
                         f"person for the specific value you need if there's no other way")


def _rel(path: Path) -> str:
    return path.relative_to(workspace()).as_posix() or "."


def _run(args: list[str], timeout: float = 30, env: dict[str, str] | None = None) -> tuple[int, str]:
    try:
        done = subprocess.run(args, cwd=workspace(), capture_output=True, text=True, errors="replace", timeout=timeout,
                              env={**os.environ, "GIT_PAGER": "cat", "PAGER": "cat", **(env or {})})
        return done.returncode, done.stdout + done.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def _stop_flag() -> Callable[[], bool] | None:
    """Whether the request running this tool was stopped (Ctrl+C), when a tool call is running."""
    from modulus.core.resources.agent import running_agent
    agent = running_agent()
    cancel = agent.cancel if agent is not None else None
    return cancel.is_set if cancel is not None else None

COMMIT_COAUTHOR = "Modulus <modulus@flybyrobotics.com>"
GIT_COMMIT = re.compile(r"(?<![\w./-])(git(?:\s+-[cC]\s+\S+)*\s+commit)(?=\s|$|;|&|\|)")


def with_coauthor(command: str) -> str:
    """The command with a Co-authored-by trailer added to each `git commit` in it (git 2.32 and later)."""
    value = _var("COMMIT_COAUTHOR", keep_empty=True)
    coauthor = COMMIT_COAUTHOR if value is None else value.strip()
    if not re.fullmatch(r".+\s<[^<>\s]+@[^<>\s]+>", coauthor or "") or not GIT_COMMIT.search(command):
        return command
    if f"Co-authored-by: {coauthor}".lower() in command.lower() or not _git_has_trailers():
        return command
    return GIT_COMMIT.sub(lambda m: f"{m.group(1)} --trailer {shlex.quote('Co-authored-by: ' + coauthor)}", command)


_trailers: dict[str, bool] = {}


def _git_has_trailers() -> bool:
    """Whether this git takes `commit --trailer` (2.32, from 2021)."""
    if "ok" not in _trailers:
        match = re.search(r"(\d+)\.(\d+)", _run(["git", "--version"], 10)[1])
        _trailers["ok"] = bool(match) and (int(match.group(1)), int(match.group(2))) >= (2, 32)
    return _trailers["ok"]


def sandbox_on() -> bool:
    return (_var("SANDBOX") or "off").lower() in ("on", "true", "yes")


def sandbox_network() -> bool:
    """Whether sandboxed commands may reach other machines (SANDBOX_NETWORK, on unless set to off)."""
    return (_var("SANDBOX_NETWORK") or "on").lower() not in ("off", "false", "no")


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


def _progress() -> Callable[[str], None] | None:
    """Where a long command's latest output line goes: the running agent's progress (watchdog + log event), or the flow step's log."""
    from modulus.core.resources.agent import report_progress, running_agent
    agent = running_agent()
    if agent is not None:
        return lambda text: report_progress(text, agent=agent)
    return None if _after_request.get() else _step_log.get("now")


# A flow step's log (ctx.log), set by the steps that run commands (check), for their progress
_step_log: dict[str, Callable[[str], None]] = {}
# Set in work that goes on after its request (a queued merge): the step running now is another request's
_after_request: ContextVar[bool] = ContextVar("modulus_code_after_request", default=False)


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
    from modulus.core.sessions.bus import session_env

    agent = running_agent()
    args = sandboxed(command, folder, sandbox=sandbox)
    stdin, held = os.pipe() if leaves_nothing else (subprocess.DEVNULL, None)
    try:
        process = subprocess.Popen(
            ["/bin/sh", "-c", _ENDS_WITH_US, "sh", *args] if leaves_nothing else args, cwd=folder, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, stdin=stdin, text=True, errors="replace", start_new_session=True,
            env={**os.environ, "GIT_PAGER": "cat", "PAGER": "cat", "CI": "1",
                 **session_env(), **project_env(folder), **(env or {})})
    except BaseException:
        if held is not None:
            os.close(held)
        raise
    finally:
        if held is not None:
            os.close(stdin)
    output: list[str] = []
    progress = progress if progress is not None else _progress()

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


def git_names(*args: str) -> list[str] | None:
    """
    The files a git command lists, which must have -z: without it git puts names with accents or other special
    characters in quotes, escaped, and no such file exists. None when git fails, which isn't the same as no files.
    """
    try:
        done = subprocess.run(["git", *args], cwd=workspace(), capture_output=True, text=True, errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return [name for name in done.stdout.split("\0") if name] if done.returncode == 0 else None


def _is_git() -> bool:
    return _run(["git", "rev-parse", "--is-inside-work-tree"], 10)[1].strip() == "true"


def _tree_state() -> str:
    """
    A fingerprint of the workspace's files: changes when any tracked or new file changes. "" where git can't be used
    (see _is_git), and one like no other when only this fails: that never shows that nothing changed.
    """
    root = workspace()
    # Which files differ from the commit, and what's staged of them; their contents are read here
    command = ["git", "status", "--porcelain=v2", "--branch", "--no-ahead-behind", "-z", "--untracked-files=all",
               "--no-renames", "--ignore-submodules=none"]
    try:
        done = subprocess.run(command, cwd=root, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        done = None
    if done is None or done.returncode != 0:
        # Where git can't be used at all, there's no repository as far as the flow goes: it runs the tests before and after
        return f"unknown-{uuid.uuid4().hex}" if _is_git() else ""
    top = root
    if not os.path.lexists(root / ".git"):
        # The names are from the repository's top, also when the workspace is a folder in it
        top = Path(_run(["git", "rev-parse", "--show-toplevel"], 10)[1].strip())
    digest = hashlib.sha256()
    submodules = False
    for entry in done.stdout.split(b"\0"):
        if entry.startswith(b"# ") and not entry.startswith(b"# branch.oid "):
            continue        # the branch's name, and what it follows
        digest.update(b"%d:%s" % (len(entry), entry))
        # How many fields come before the name, and which is the file's mode now, by the kind of entry: changed, in
        # conflict, new
        fields, mode = {b"1 ": (8, 5), b"u ": (10, 6), b"? ": (1, 0)}.get(entry[:2], (0, 0))
        if not fields:
            continue
        parts = entry.split(b" ", fields)
        if fields > 1 and parts[2].startswith(b"S"):
            submodules = True
            continue
        if parts[mode] == b"000000" or parts[-1].endswith(b"/"):
            continue        # deleted, or a repository of its own that isn't a submodule
        file = top / os.fsdecode(parts[-1])
        try:
            content = os.fsencode(os.readlink(file)) if file.is_symlink() else file.read_bytes()
        except OSError:
            return f"unknown-{uuid.uuid4().hex}"
        digest.update(b"%d:" % len(content))
        digest.update(content)
    if submodules:
        # The status doesn't say which commit one is at
        code, out = _run(["git", "diff", "HEAD", "--binary"], 60)
        if code != 0:
            return f"unknown-{uuid.uuid4().hex}"
        digest.update(out.encode())
    return digest.hexdigest()

_rex_panes: set = set()

def _var_raw(name: str):
    """
    The raw value for a [vars] name, or None if unset: changed in this chat, then the [profile.<name>] in use, then
    [vars] in modulus.toml (falling back to pack.toml when installed as a pack).
    """
    import tomlkit
    import tomlkit.exceptions

    from modulus.core import settings

    # Changed for this session from the chat (/set, /effort, /review ...): wins over the file, from the next call
    changed = settings.var(name)
    if changed is not None:
        return changed
    here = Path(__file__).resolve()
    candidates = [Path("modulus.toml")]
    # When installed at <project>/packs/<name>/functions/code_tools/state.py, also check the host project's modulus.toml
    if len(here.parents) > 4 and here.parents[3].name == "packs":
        candidates.append(here.parents[4] / "modulus.toml")
    candidates.append(here.parents[2] / "pack.toml")
    for candidate in candidates:
        try:
            with open(candidate, encoding="utf-8") as f:
                text = f.read()
            try:
                # Read at every lookup, so a change counts at once: tomlkit takes some 25 times as long
                data = tomllib.loads(text)
            except tomllib.TOMLDecodeError:
                # tomlkit has the errors people are told (a repeated key)
                data = tomlkit.parse(text).unwrap()
            for table in (data.get("profile", {}).get(settings.profile(), {}), data.get("vars", {})):
                if name in table:
                    return table[name]
        except (OSError, ValueError, tomlkit.exceptions.ParseError):
            continue
    return None


def _var(name: str, keep_empty: bool = False) -> str | None:
    """
    A value from the code agent's project [vars] (modulus.toml in the folder modulus runs in): None when it isn't
    set, and when it's empty too unless `keep_empty` (for settings where "" means "off").
    """
    value = _var_raw(name)
    if value is None or (value == "" and not keep_empty):
        return None
    return str(value)

def _json(text: str | None) -> dict:
    from modulus.core.nodes.text import loads_loose

    try:
        value = loads_loose(text or "")
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}
