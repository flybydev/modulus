# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What a command can do that has to be said: destroy files, trap the terminal, or work around the tools that are there
for it. Each gives the reason as text, or None.
"""

import os
import re
import shlex
from pathlib import Path

from code_tools.approvals.paths import decides_what_runs
from code_tools.approvals.saved_rules import _permission_workspace
from code_tools.shell.parsing import (
    _SHELL_KEYWORDS,
    _SHELL_READS_HEREDOC,
    _SUBSHELL_CMD,
    ASSIGNMENT,
    SHELLS,
    _has_short_flag,
    _inner_commands,
    _split_for_danger,
    _ssh_parts,
    _strip_heredocs,
    _unwrapped,
)
from code_tools.state import _resolve, workspace

SYSTEM_DIRS = {
    "/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/opt", "/proc", "/root",
    "/sbin", "/sys", "/usr", "/var", "/System", "/Library", "/Applications", "/Users", "/home",
}
_FORK_BOMB = re.compile(r":\s*\(\s*\)\s*\{.*:\s*\|\s*:.*\}\s*;")
_RAW_DEVICE_WRITE = re.compile(r">\s*/dev/(sd|hd|nvme|disk|vd|xvd|mmcblk)[a-z0-9]*")

_PIPE_TO_SHELL = re.compile(r"\b(curl|wget)\b[^|]*\|\s*(sudo\s+)?(ba|z|da|k|c)?sh\b")


def _dangerous_delete_target(target: str) -> str | None:
    """Why deleting `target` is dangerous, or None when it looks like an ordinary path."""
    raw = target.strip()
    if not raw:
        return None
    if raw in ("/", "/*"):
        return "deletes the filesystem root"
    if raw in ("~", "~/*", "$HOME", "${HOME}", "$HOME/*", "${HOME}/*") or raw.startswith(("~/", "$HOME/", "${HOME}/")) and raw.rstrip("/") in ("~", "$HOME", "${HOME}"):
        return "deletes the home directory"
    if raw in ("$PWD", "${PWD}", "$PWD/*", "${PWD}/*"):
        return "deletes the current workspace or parent directory"
    trimmed = raw.rstrip("/")
    if trimmed in SYSTEM_DIRS or (trimmed.endswith("/*") and trimmed[:-2] in SYSTEM_DIRS):
        return f"deletes system directory {raw}"
    parts = Path(trimmed).parts
    if ".git" in parts:
        return "deletes git history (.git)"
    if raw in (".", "./", "*", "./*", "..", "../", "../*"):
        return "deletes the current workspace or parent directory"
    candidate = trimmed[:-2] if trimmed.endswith("/*") else trimmed
    if candidate and not any(c in candidate for c in ("$", "*", "?", "`")):
        try:
            resolved = (workspace() / os.path.expanduser(candidate)).resolve()
            roots = {workspace(), _permission_workspace()}
            for root in roots:
                if resolved == root or resolved in root.parents:
                    return "deletes the current workspace or a parent directory"
        except OSError:
            pass
    return None


def _segment_dangerous_reason(tokens: list[str], _depth: int = 0) -> str | None:
    """Why a single command segment is dangerous, or None."""
    if _depth > 4:
        return None
    tokens = _unwrapped(tokens)
    if not tokens:
        return None
    program = os.path.basename(tokens[0])
    args = tokens[1:]

    if program == "eval" and args:
        return dangerous_reason(" ".join(args), _depth=_depth + 1)

    if program in SHELLS:
        for i, a in enumerate(args):
            if _has_short_flag(a, "c") and i + 1 < len(args):
                reason = dangerous_reason(args[i + 1], _depth=_depth + 1)
                if reason:
                    return reason
                break

    if program == "ssh":
        host, remote, _ = _ssh_parts(args)
        reason = dangerous_reason(remote, _depth=_depth + 1)
        return f"on {host or 'another host'}: {reason}" if reason else None

    if program in ("rm", "shred", "unlink", "rmdir"):
        targets: list[str] = []
        after_dd = False
        for a in args:
            if after_dd:
                targets.append(a)
            elif a == "--":
                after_dd = True
            elif not a.startswith("-"):
                targets.append(a)
        for target in targets:
            reason = _dangerous_delete_target(target)
            if reason:
                return reason

    if program == "find" and ("-delete" in args or any(
        args[i] in ("-exec", "-execdir") and i + 1 < len(args) and os.path.basename(args[i + 1]) == "rm"
        for i in range(len(args))
    )):
        paths = []
        for a in args:
            if a.startswith("-") or a in ("(", "!"):
                break
            paths.append(a)
        for p in (paths or ["."]):
            reason = _dangerous_delete_target(p)
            if reason:
                return f"recursively deletes files ({reason})"

    if program == "git":
        i = 0
        while i < len(args) and args[i].startswith("-"):
            if args[i] in ("-C", "-c", "--git-dir", "--work-tree") and i + 1 < len(args):
                i += 2
            else:
                i += 1
        if i < len(args):
            sub, rest = args[i], args[i + 1:]
            if sub == "push" and any(a in ("-f", "--force") for a in rest):
                return "force-pushes git history"
            if sub == "reset" and "--hard" in rest:
                return "discards uncommitted changes (git reset --hard)"
            if sub == "clean" and any(
                a == "--force" or (a.startswith("-") and not a.startswith("--") and "f" in a[1:])
                for a in rest
            ):
                return "deletes untracked files (git clean -f)"
            if sub in ("checkout", "restore") and "." in rest:
                return f"discards all uncommitted changes (git {sub} .)"

    if program in ("chmod", "chown"):
        recursive = any(a == "--recursive" or (a.startswith("-") and not a.startswith("--") and "R" in a[1:]) for a in args)
        if recursive:
            for a in args:
                if not a.startswith("-"):
                    trimmed = a.rstrip("/")
                    if a in ("/", "/*", "~", "$HOME", "${HOME}") or trimmed in SYSTEM_DIRS:
                        return f"recursively changes permissions or ownership on {a}"

    if program == "dd" and any(a.startswith("of=/dev/") for a in args):
        return "writes directly to a device (dd)"

    if program == "mkfs" or program.startswith("mkfs.") or program in ("fdisk", "parted", "wipefs"):
        return f"modifies disk partitions or filesystems ({program})"

    if program == "diskutil" and args and args[0] in ("eraseDisk", "eraseVolume", "zeroDisk", "randomDisk", "partitionDisk"):
        return f"erases or repartitions a disk (diskutil {args[0]})"

    if program in ("shutdown", "reboot", "halt", "poweroff"):
        return f"shuts down or reboots the machine ({program})"

    return None


def dangerous_reason(command: str, _depth: int = 0) -> str | None:
    """
    Why `command` is considered dangerous, or None. Dangerous commands always require explicit one-time
    approval even when their program is allowed in permissions.toml or for the session.
    """
    if _depth > 4:
        return None
    # A here-document's body is the program's input; when it can't be read, the whole text is checked
    # A shell reading its commands from the body runs it, so then the original text is scanned
    stripped = _strip_heredocs(command)
    if stripped and not _SHELL_READS_HEREDOC.search(command):
        command = stripped
    if _FORK_BOMB.search(command):
        return "looks like a fork bomb"
    if _RAW_DEVICE_WRITE.search(command):
        return "writes directly to a block device"
    if _PIPE_TO_SHELL.search(command):
        return "pipes a remote download directly into a shell"
    for match in _SUBSHELL_CMD.finditer(command):
        inner = match.group(1) or match.group(2)
        if inner:
            reason = dangerous_reason(inner, _depth=_depth + 1)
            if reason:
                return reason
    for segment in _split_for_danger(command):
        reason = _segment_dangerous_reason(segment, _depth=_depth)
        if reason:
            return reason
    return None


def destructive_reason(command: str) -> str | None:
    """
    What `command` deletes, stops or throws away, or None: its approval is marked destructive, so it stands out
    from the others. Wider than `dangerous_reason`: these may be allowed for good like any other command.
    """
    danger = dangerous_reason(command)
    if danger:
        return danger
    for (program, *args), host in _inner_commands(command):
        what = None
        words = [a for a in args if not a.startswith("-")]
        flags = "".join(a[1:] for a in args if a.startswith("-") and not a.startswith("--"))
        if program in ("rm", "rmdir", "unlink", "shred", "truncate"):
            what = f"deletes files ({program})"
        elif program == "find" and ("-delete" in args or {"rm", "unlink", "shred"} & {os.path.basename(a) for a in args}):
            what = "deletes files (find)"
        elif program in ("kill", "pkill", "killall") and not {"-l", "-0"} & set(args):
            what = f"stops running processes ({program})"
        elif program == "git" and words:
            sub = next((w for w in words if w in ("restore", "checkout", "reset", "clean", "stash", "branch", "push",
                                                  "worktree")), "")
            rest = words[words.index(sub) + 1:] if sub else []
            if sub == "restore" and not ("--staged" in args and "--worktree" not in args):
                what = "discards uncommitted changes (git restore)"
            elif sub == "checkout" and ("--" in args or "--force" in args or "f" in flags):
                what = "discards uncommitted changes (git checkout)"
            elif sub == "reset" and "--hard" in args:
                what = "discards uncommitted changes (git reset --hard)"
            elif sub == "clean" and ("--force" in args or "f" in flags):
                what = "deletes untracked files (git clean)"
            elif sub == "stash" and rest[:1] in (["drop"], ["clear"]):
                what = f"deletes stashed changes (git stash {rest[0]})"
            elif sub == "branch" and ("D" in flags or ("--delete" in args and "--force" in args)):
                what = "deletes a branch, merged or not (git branch -D)"
            elif sub == "worktree" and rest[:1] == ["remove"]:
                what = "deletes a worktree (git worktree remove)"
            elif sub == "push" and ("--delete" in args or any(a.startswith(("--force", "+", ":")) for a in args)):
                what = "deletes or overwrites pushed commits (git push)"
        if what:
            return f"on {host}: {what}" if host else what
    return None


def trap_reason(command: str) -> str | None:
    """
    Why a command would do something other than it looks like, with what to run instead, or None.
    `ssh host 'pkill -f "name"'`: the remote shell running it has "name" in its own command line, so it's
    stopped too and the connection drops (exit code 255) before the rest runs.
    """
    for (program, *args), host in _inner_commands(command):
        if program != "ssh":
            continue
        remote = _ssh_parts(args)[1]
        inner = [(p, a) for (p, *a), _ in _inner_commands(remote)]
        kills = any(p in ("kill", "pkill", "killall") for p, _ in inner)
        for name, rest in inner:
            if name not in ("pkill", "pgrep") or not kills or not any(
                    a == "--full" or _has_short_flag(a, "f") for a in rest):
                continue
            pattern = next((a for a in reversed(rest) if not a.startswith("-")), "")
            try:
                matches = bool(pattern) and re.search(pattern, remote) is not None
            except re.error:
                matches = False
            if matches:
                fixed = next((f"{pattern[:i]}[{c}]{pattern[i + 1:]}" for i, c in enumerate(pattern) if c.isalnum()), "")
                return (f"{name} -f {pattern!r} over ssh also matches the remote shell running this command (the "
                        f"pattern is in its command line), so it would end its own session"
                        + (f". Write the pattern so it doesn't match itself: {name} -f '{fixed}'" if fixed else ""))
    return None


# Programs that cut a command loose from the shell running it
_DETACHERS = {"nohup", "setsid", "disown"}
# A sleep this long or longer is waiting, not pacing a retry loop
LONG_SLEEP = 10
_LONE_AMPERSAND = re.compile(r"(?<![&>|])&(?![&>])")
_DURATION = re.compile(r"^(\d+(?:\.\d+)?)([smhd]?)$")


def _sleep_seconds(args: list[str]) -> float:
    """How long `sleep ARGS` waits, in seconds (GNU sleep adds up several durations); 0 when it can't tell."""
    total = 0.0
    for arg in args:
        m = _DURATION.match(arg)
        if not m:
            return 0.0
        total += float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
    return total


# The first line of a here-document that cat or tee writes to a file, and the file
_HEREDOC_WRITE = re.compile(r"^[^\n]*\b(?:cat|tee)\b[^\n]*<<[^\n]*$", re.MULTILINE)
_WRITE_TARGET = re.compile(r"(?:(?<![0-9&])>>?|\btee\s+(?:-a\s+)?)\s*(['\"]?)([^\s'\"<>;|&]+)\1")
# A Python program given on stdin that writes files
_REMOTE_COMMAND = re.compile(r"\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*(?:ssh|scp|rsync)\b")
_PYTHON_HEREDOC = re.compile(r"\bpython[0-9.]*\s+-\s*<<")
_PYTHON_WRITES = re.compile(r"\.write_(?:text|bytes)\(|\bopen\([^)\n]*,\s*['\"][wa]")
_EDIT_TOOLS = ("write_file (a new file, or all of one) or edit_file and multi_edit (part of one): they need no "
               "approval, show the change, and /undo can take it back, while a shell script that writes files "
               "asks each time and its edits can't be reviewed")


def _writes_workspace_files(command: str) -> bool:
    """Whether a command writes a workspace file with a here-document or a Python program on stdin."""
    if _REMOTE_COMMAND.match(command):
        return False    # the file is on the other machine
    for line in _HEREDOC_WRITE.findall(command):
        for _, target in _WRITE_TARGET.findall(line.split("<<", 1)[0] + " " + line.split("<<", 1)[1]):
            if target in ("/dev/null", "-") or target.startswith("&"):
                continue
            try:
                file = _resolve(target)
            except ValueError:
                continue
            if decides_what_runs(file):
                continue    # the file tools don't change it
            return True
    return bool(_PYTHON_HEREDOC.search(command) and _PYTHON_WRITES.search(command))


def workaround_reason(command: str, background: bool = False) -> str | None:
    """
    Why a command works around a tool made for the job, with the tool to use instead, or None.
    `nohup x &` (or `x &`, setsid) loses the output and the exit code and tells no one when it ends;
    `sleep 60` holds the turn while nothing happens. Both are what models reach for from shell habits, and
    run_command(background=true, notify=true) does each job better. `a & b & wait` runs jobs side by side
    and waits for them, so it's left alone, as is anything inside an ssh command (a remote job).
    """
    if _writes_workspace_files(command):
        return f"Write files in the workspace with {_EDIT_TOOLS}"
    text = _strip_heredocs(command) or command
    try:
        lexer = shlex.shlex(text, posix=True, punctuation_chars="();<>|&\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return None
    segments: list[list[str]] = [[]]
    detached = False
    for token in tokens:
        if token and all(c in ";|&\n()" for c in token):
            if _LONE_AMPERSAND.search(token):
                detached = True
            segments.append([])
        else:
            segments[-1].append(token)
    programs = []
    for segment in segments:
        words = [w for w in segment if not ASSIGNMENT.match(w) and w not in _SHELL_KEYWORDS]
        if words:
            programs.append((os.path.basename(words[0]), _unwrapped(segment)))
    if any(name == "wait" for name, _ in programs):
        detached = False
    if detached or any(name in _DETACHERS for name, _ in programs):
        how = ("with background=true, drop the nohup and the trailing &: the command itself should be what runs"
               if background else
               "run the command itself (without nohup or the trailing &) with run_command(background=true, "
               "notify=true)")
        return (f"nohup, setsid and a trailing & detach a command, so its output and exit code are lost and nothing "
                f"tells you when it ends. Instead, {how}: you get an id for read_process and stop_process, its "
                f"whole output is logged to a file, and this task is woken when it exits. To run several commands "
                f"at once and wait for all of them, end with `wait`")
    if not background:
        for _, words in programs:
            if words and os.path.basename(words[0]) == "sleep" and _sleep_seconds(words[1:]) >= LONG_SLEEP:
                return (f"`{' '.join(words)}` holds this turn while nothing happens. To wait for a command, start it "
                        f"with run_command(background=true, notify=true) and end your reply (you're woken when it "
                        f"exits), or call read_process(id, wait=60); to wake on a line of output, add "
                        f"notify_on=\"<regex>\"; to check on something later, schedule_wakeup(seconds, note). A "
                        f"sleep under {LONG_SLEEP}s (pacing a retry) is fine")
    return None
