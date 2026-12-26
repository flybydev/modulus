# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import json
import os
import re
import shlex
import shutil
import subprocess
import time
from collections.abc import Callable
from typing import Annotated

from code_tools.permissions import ONLY_THIS, Action, permit
from code_tools.shell import (
    _approve,
    _refuse_denied,
    _secrets_allowed,
    _secrets_in,
    _unapproved,
    command_is_safe,
    dangerous_reason,
    denied_by,
    destructive_reason,
)
from code_tools.state import (
    _approved,
    _clip_middle,
    _rex_panes,
    _run,
    _stop_flag,
    with_coauthor,
    workspace,
)
from modulus.core.resources.tool import function

REX_DIRECTIONS = ("right", "left", "above", "below")
_WATCH_POLL_INTERVAL = 0.5


def _pane_info(rex: str, block_id: str) -> tuple[str, str]:
    """Best-effort (program, cwd) for a Rex pane via `rex block call -b <id> process`."""
    code, output = _run([rex, "block", "call", "-b", block_id, "process"], timeout=10)
    if code != 0 or not output.strip():
        return "unknown", ""
    try:
        data = json.loads(output)
    except ValueError:
        return "unknown", ""
    if not isinstance(data, dict):
        return "unknown", ""
    program = ""
    cwd = ""
    for key in ("foreground", "child"):
        entry = data.get(key)
        if not isinstance(entry, dict):
            continue
        if not program:
            script = entry.get("script")
            if isinstance(script, str) and script.strip():
                program = os.path.basename(script.strip())
            else:
                name = entry.get("name") or entry.get("argv0")
                if name:
                    program = str(name)
        if not cwd:
            raw_cwd = entry.get("cwd")
            if isinstance(raw_cwd, str) and raw_cwd.strip():
                cwd = raw_cwd.strip()
    return program or "unknown", cwd


@function("List every pane in the current Rex terminal session with its block ID, label, window ID, "
          "foreground program, and working directory. Does not read screen contents, so no approval is needed.",
          read_only=True)
def list_terminals() -> str:
    rex = _rex_available()
    if not rex:
        raise ValueError("Rex terminal is not available in this session")
    code, output = _run([rex, "block", "list", "--json"], timeout=15)
    if code != 0:
        raise ValueError(f"rex block list failed (exit {code}): {output.strip() or 'no output'}")
    try:
        data = json.loads(output)
    except ValueError as e:
        raise ValueError(f"rex block list returned invalid JSON: {e}") from None
    blocks = data.get("blocks") if isinstance(data, dict) else (data if isinstance(data, list) else [])
    if not blocks:
        return "(no Rex panes found)"
    current = os.environ.get("REX_BLOCK", "").strip()
    lines = []
    for blk in blocks:
        if not isinstance(blk, dict):
            continue
        block_id = str(blk.get("block_id") or blk.get("id") or "")
        if not block_id:
            continue
        label = str(blk.get("label") or "")
        window_id = str(blk.get("window_id") or "")
        program, cwd = _pane_info(rex, block_id)
        cwd_part = f"  cwd={cwd}" if cwd else ""
        marker = " (this pane)" if current and block_id == current else ""
        lines.append(f"{block_id}  label={label!r}  window={window_id}  program={program}{cwd_part}{marker}")
    return "\n".join(lines) if lines else "(no Rex panes found)"

def _rex_available() -> str | None:
    """Path to the `rex` CLI when running inside a Rex terminal session, else None."""
    if not (os.environ.get("REX_BLOCK") or os.environ.get("REX_SERVER") or os.environ.get("TERM_PROGRAM") == "rex"):
        return None
    return shutil.which("rex")


def _pane_action(question: str, key: str, covers: str, doing: str, needs: str, command: str = "",
                 summary: str = "", other: bool = False) -> Action:
    """
    Doing something with a pane, for `permit`, and running `command` in it. Not asking again covers `key` (what
    `covers` says) and each part of the command that needs approval. `other`: a pane the agent didn't open.
    """
    danger = dangerous_reason(command) if command else None
    destroys = destructive_reason(command) if command else None
    safe = not command or command_is_safe(command)
    needed = [] if safe or danger else (_unapproved(command) or [])
    secrets = _secrets_in(command)
    as_it_is = bool(needed and (destroys or secrets))
    parts = [ONLY_THIS + command] if as_it_is else [grant.key for grant in needed]
    # A dangerous command, or one that can't be split into parts, is only ever approved this once
    once = not safe and not parts
    if danger:
        question += f"\n\nWarning: {danger}. This command always requires one-time approval."
    elif destroys:
        question += f"\n\nDestructive: {destroys}."
    if not once:
        named = ["only this exact command"] if as_it_is else [f"`{part}`" for part in parts]
        question += "\n\nNeeds your approval: " + ", ".join(named if key in _approved else [covers, *named])
    return Action(
        "terminal", question, summary=summary, command=command, keys=() if once else (key, *parts), danger=danger,
        destructive=destroys, secrets=secrets, denied=denied_by(command) if command else None,
        in_workspace=not other, lasting=not other and not as_it_is and all(grant.lasting for grant in needed), doing=doing,
        needs=f"{needs} needs a person's approval, and no one can approve it here")


def _other_pane_action(verb: str, doing: str, needs: str, target: str, question: str, command: str = "") -> Action:
    summary = f"{doing}: {target}" + (f", with the text: {command}" if command else "")
    return _pane_action(question, f"rex:{verb} {target}", f"{needs} `{target}`", doing, needs,
                        command=command, summary=summary, other=True)


def _other_pane(verb: str, doing: str, needs: str, target: str, question: str, command: str = "") -> None:
    """Raise unless the agent may do something with a pane it didn't open."""
    refused = permit(_other_pane_action(verb, doing, needs, target, question, command))
    if refused:
        raise ValueError(refused)


def send_action(target: str, text: str) -> Action:
    """The action of typing `text` into a pane the agent didn't open, for `permit`."""
    return _other_pane_action("send", "send text to this Rex terminal pane", "sending to another Rex terminal pane",
                              target, f"Send text to Rex terminal pane `{target}`?\n\n  {text.strip() or text}",
                              command=text.strip())


def open_action(command: str, direction: str) -> Action:
    """The action of opening a Rex terminal pane (and running `command` in it, if given), for `permit`."""
    if command:
        body = f"Open a new Rex terminal pane ({direction}) in {workspace()} and run:\n\n  $ {command}"
    else:
        body = f"Open a new Rex terminal pane ({direction}) in {workspace()}?"
    return _pane_action(body, "rex:open", "opening Rex panes", "open a Rex terminal pane",
                        "opening a Rex terminal pane", command=command,
                        summary="open a terminal pane" + (f" and run: {command}" if command else ""))


def _approve_rex_open(command: str, direction: str) -> str | None:
    """None when a Rex terminal pane may be opened (and run `command`, if given), else why not."""
    return permit(open_action(command, direction))


_SHELL_WORD = r"""(?:[^\s\\'"`;&|()<>]|\\.|'[^']*'|"(?:[^"\\]|\\.)*")+"""
# One part of a command line: what no command is named by, a word (quotes and all), or what ends a command
_SHELL_PART = re.compile(rf"(?P<skip>(?:[ \t]|\\\n)+|\#[^\n]*|(?:\d+|&)?(?:>>?|<)[&|]?[ \t]*{_SHELL_WORD})"
                         rf"|(?P<word>{_SHELL_WORD})|(?P<end>[;&|()\n]+)", re.DOTALL)
# What can come before the program in a command, besides NAME=value
_BEFORE_PROGRAM = {"exec", "env", "command", "time", "nohup", "{", "then", "else", "do"}
# `modulus` options with a value of their own, which isn't a subcommand
_MODULUS_VALUES = {"--project", "--resume", "-r", "--output-format", "--max-cost", "--profile", "--image",
                   "--message", "-m"}
# The ones that start no chat, and the link the caller wrote itself
_NO_LINK = {"--print", "--help", "--version", "-V", "--all", "--reports-to"}


def _link_goes(words: list[tuple[str, int]]) -> int | None:
    """Where --reports-to goes in a command (its words, each with where it ends), or None when it starts no chat of
    the code agent (`modulus run code`, `modulus`) or already says who it reports to."""
    rest = iter(words)
    for word, end in rest:
        if word not in _BEFORE_PROGRAM and not re.match(r"[A-Za-z_]\w*=", word):
            break
    else:
        return None
    if os.path.basename(word) != "modulus":
        return None
    at, named = end, []
    for word, end in rest:
        flag, value, _ = word.partition("=")
        if flag in _NO_LINK or flag.startswith("-p"):
            return None
        if flag in _MODULUS_VALUES:
            if not value:
                next(rest, None)
        elif not word.startswith("-"):
            named.append(word)
            if named == ["run"]:
                at = end
    return at if named in ([], ["run", "code"], ["run", "modulus"]) else None


def _reporting_to(command: str, session_id: str) -> str:
    """`command` with --reports-to this session in each Modulus chat it starts; as it is when it starts none, or has
    shell syntax this doesn't read (a here-document, backquotes)."""
    places: list[int | None] = []
    words: list[tuple[str, int]] = []
    at = 0
    while at < len(command):
        part = _SHELL_PART.match(command, at)
        if part is None:
            return command
        at = part.end()
        if part.lastgroup == "word":
            words.append(("".join(shlex.split(part.group())), at))
        elif part.lastgroup == "end":
            places.append(_link_goes(words))
            words = []
    places.append(_link_goes(words))
    for place in reversed([p for p in places if p is not None]):
        command = f"{command[:place]} --reports-to {session_id}{command[place:]}"
    return command


def _as_worker(command: str) -> str:
    """`command`, with the Modulus chats it starts reporting to this session, when others can reach this one."""
    from modulus.core.session_bus import current_session_context, list_live_sessions

    mine = str((current_session_context() or {}).get("session_id") or "")
    linked = _reporting_to(command, mine) if mine else command
    # A chat refuses to start with a coordinator that isn't live, as this one isn't with its session bus off
    if linked == command or not any(e.get("session_id") == mine for e in list_live_sessions()):
        return command
    return linked


def _remember_pane(block_id: str) -> None:
    """Note that this task opened the pane, so the questions of a worker in it come here rather than to the first task.
    Any pane: a worker can also be started by a script, or typed into the pane later."""
    from modulus.core.reports import remember_pane
    from modulus.core.session_bus import current_session_context

    context = current_session_context() or {}
    try:
        remember_pane(str(context.get("session_id") or ""), block_id, int(context.get("task_id") or 1))
    except (OSError, ValueError):
        pass    # the first task gets them


@function("Open a new Rex terminal pane beside the current session and optionally run a shell command in it. "
          "Needs the person's permission, like a command. A coding chat it starts (`modulus run code`) is your "
          "worker: it reports to this session by itself. Returns the new pane's block ID, which you can pass "
          "to send_terminal, wait_terminal, read_terminal, and close_terminal. Only works when running inside Rex terminal.")
def open_terminal(command: Annotated[str, "Shell command to run in the new pane (empty for an interactive shell)"] = "",
                  direction: Annotated[str, "Where to place the pane: right, left, above, or below"] = "right",
                  label: Annotated[str, "Optional short label for the new pane"] = "",
                  keep_open: Annotated[bool, "Keep the pane open after the command finishes (default true)"] = True,
                  focus: Annotated[bool, "Move keyboard focus to the new pane (default false)"] = False) -> str:
    rex = _rex_available()
    if not rex:
        raise ValueError("Rex terminal is not available in this session (requires running inside Rex with `rex` on PATH)")
    if direction not in REX_DIRECTIONS:
        raise ValueError(f"direction must be one of {', '.join(REX_DIRECTIONS)}")
    command = command.strip()
    if command:
        _refuse_denied(command)
        secrets = _secrets_in(command)
        if secrets:
            _secrets_allowed(secrets)
    refused = _approve_rex_open(command, direction)
    if refused:
        raise ValueError(refused)
    if command:
        command = _as_worker(with_coauthor(command))

    args = [rex, "split", f"--split={direction}", "--cwd", str(workspace()), "--json"]
    anchor = os.environ.get("REX_BLOCK")
    if anchor:
        args.extend(["-b", anchor])
    if keep_open:
        args.append("--keep-open")
    if not focus:
        args.append("--focus=false")
    if label:
        args.extend(["--label", label])
    if command:
        args.extend(["--shell=none", "--", "bash", "-lc", command])

    code, output = _run(args, timeout=15)
    if code != 0:
        raise ValueError(f"rex split failed (exit {code}): {output.strip() or 'no output'}")
    block_id = ""
    try:
        data = json.loads(output)
        if isinstance(data, dict):
            ids = data.get("block_ids")
            if isinstance(ids, list) and ids:
                block_id = str(ids[0] or "")
            if not block_id:
                block_id = str(data.get("block_id") or data.get("id") or (data.get("block") or {}).get("id") or "")
    except ValueError:
        pass
    if block_id:
        _rex_panes.add(block_id)
        if label:
            _rex_panes.add(label)
        _remember_pane(block_id)
        return f"opened Rex pane {block_id} ({direction})" + (f" running: {command}" if command else "")
    return f"opened Rex pane ({direction}): {output.strip()}"


@function("Read the screen and scrollback of a Rex terminal pane. Panes opened in this session read straight away; "
          "reading any other pane asks first.", read_only=True)
def read_terminal(block: Annotated[str, "The block ID or label of the Rex pane"]) -> str:
    rex = _rex_available()
    if not rex:
        raise ValueError("Rex terminal is not available in this session")
    target = block.strip()
    if not target:
        raise ValueError("block is required")
    if target not in _rex_panes:
        _other_pane("read", "read this Rex terminal pane", "reading another Rex terminal pane", target,
                    f"Read Rex terminal pane `{target}`?")
    code, output = _run([rex, "capture", "-b", target, "--trim"], timeout=15)
    if code != 0:
        raise ValueError(f"rex capture failed (exit {code}): {output.strip() or 'no output'}")
    text = output.rstrip()
    return _clip_middle(text) if text else "(no output)"


@function("Close a Rex terminal pane. Panes opened in this session close straight away; closing any other pane asks first.")
def close_terminal(block: Annotated[str, "The block ID or label of the Rex pane to close"]) -> str:
    rex = _rex_available()
    if not rex:
        raise ValueError("Rex terminal is not available in this session")
    target = block.strip()
    if not target:
        raise ValueError("block is required")
    if target not in _rex_panes:
        _other_pane("close", "close this Rex terminal pane", "closing another Rex terminal pane", target,
                    f"Close Rex terminal pane `{target}`?")
    code, output = _run([rex, "block", "close", target], timeout=15)
    if code != 0:
        raise ValueError(f"rex block close failed (exit {code}): {output.strip() or 'no output'}")
    _rex_panes.discard(target)
    return f"closed Rex pane {target}"


def _run_cancellable(args: list[str], timeout: float = 60,
                     stopped: Callable[[], bool] | None = None) -> tuple[int, str, bool]:
    """Run a subprocess while polling `_stop_flag()`, returning (returncode, output, timed_out). Raises Stopped on cancel."""
    import signal
    import threading

    from modulus.core.resources.agent import Stopped

    stopped = stopped if stopped is not None else _stop_flag()
    try:
        proc = subprocess.Popen(args, cwd=workspace(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, text=True, errors="replace", start_new_session=True,
                                env={**os.environ, "GIT_PAGER": "cat", "PAGER": "cat"})
    except OSError as e:
        return 1, str(e), False

    output: list[str] = []

    def read() -> None:
        if proc.stdout is not None:
            for line in proc.stdout:
                output.append(line)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()

    def kill() -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        proc.wait()
        reader.join(1)

    deadline = time.monotonic() + timeout
    while proc.poll() is None:
        if stopped is not None and stopped():
            kill()
            raise Stopped()
        if time.monotonic() >= deadline:
            kill()
            return -1, "".join(output) or f"timed out after {int(timeout)}s", True
        time.sleep(0.1)
    reader.join(5)
    return proc.returncode or 0, "".join(output), False


@function("Send text or a special key to a Rex terminal pane (wraps `rex send` and `rex send-key`). "
          "Pass `text` to type into the pane (with `enter=True` by default), or `key` for a special key "
          "like `ctrl-c`, `enter`, `esc`, or `tab`. Commands and panes not opened in this session ask first.")
def send_terminal(block: Annotated[str, "The block ID or label of the Rex pane"],
                  text: Annotated[str, "Text or command to type into the pane (leave empty when using `key`)"] = "",
                  key: Annotated[str, "Special key to send via `rex send-key`, e.g. ctrl-c, enter, esc, tab"] = "",
                  enter: Annotated[bool, "Press Enter after sending `text` (default true)"] = True) -> str:
    rex = _rex_available()
    if not rex:
        raise ValueError("Rex terminal is not available in this session")
    target = block.strip()
    if not target:
        raise ValueError("block is required")
    key = key.strip()
    if not text and not key:
        raise ValueError("either text or key is required")
    if text and key:
        raise ValueError("pass either text or key, not both")

    if text:
        stripped = text.strip()
        if stripped:
            _refuse_denied(stripped)
            secrets = _secrets_in(stripped)
            if secrets:
                _secrets_allowed(secrets)
        if target not in _rex_panes:
            refused = permit(send_action(target, text))
            if refused:
                raise ValueError(refused)
        elif stripped and not command_is_safe(stripped):
            refused = _approve(stripped)
            if refused:
                raise ValueError(refused)
        code, output = _run([rex, "send", "-b", target, "--", text], timeout=15)
        if code != 0:
            raise ValueError(f"rex send failed (exit {code}): {output.strip() or 'no output'}")
        if enter:
            code, output = _run([rex, "send-key", "-b", target, "enter"], timeout=15)
            if code != 0:
                raise ValueError(f"rex send-key failed (exit {code}): {output.strip() or 'no output'}")
        return f"sent text to Rex pane {target}"

    if target not in _rex_panes:
        _other_pane(f"key {key}", f"send the key {key} to this Rex terminal pane",
                    f"sending `{key}` to another Rex terminal pane", target,
                    f"Send key `{key}` to Rex terminal pane `{target}`?")
    code, output = _run([rex, "send-key", "-b", target, key], timeout=15)
    if code != 0:
        raise ValueError(f"rex send-key failed (exit {code}): {output.strip() or 'no output'}")
    return f"sent key {key} to Rex pane {target}"


@function("Wait for a command in a Rex terminal pane to finish (wraps `rex wait`), polling for cancellation, "
          "and return its exit status along with the pane's screen output. Panes opened in this session wait "
          "straight away; waiting on any other pane asks first.")
def wait_terminal(block: Annotated[str, "The block ID or label of the Rex pane"],
                  timeout: Annotated[int, "Maximum seconds to wait (default 60, max 600)"] = 60) -> str:
    rex = _rex_available()
    if not rex:
        raise ValueError("Rex terminal is not available in this session")
    target = block.strip()
    if not target:
        raise ValueError("block is required")
    timeout = max(1, min(int(timeout), 600))
    if target not in _rex_panes:
        _other_pane("wait", "wait on this Rex terminal pane", "waiting on another Rex terminal pane", target,
                    f"Wait for Rex terminal pane `{target}`?")
    code, output, timed_out = _run_cancellable([rex, "wait", "-b", target, "--for", f"{timeout + 5}s"],
                                               timeout=timeout)
    cap_code, cap_out = _run([rex, "capture", "-b", target, "--trim"], timeout=15)
    screen = _clip_middle(cap_out.rstrip()) if (cap_code == 0 and cap_out.rstrip()) else "(no output)"
    if timed_out:
        return f"timed out after {timeout}s waiting for Rex pane {target}\n\n{screen}"
    detail = f": {output.strip()}" if output.strip() else ""
    return f"Rex pane {target} finished (exit {code}){detail}\n\n{screen}"


@function("Watch a Rex terminal pane until its screen matches a regex (`until_pattern`) or stops changing for "
          "`until_idle_seconds`, then return the screen tail. Panes opened in this session watch straight away; "
          "watching any other pane asks first. Polls for cancellation so Ctrl+C stops it.", read_only=True)
def watch_terminal(block: Annotated[str, "The block ID or label of the Rex pane"],
                   until_pattern: Annotated[str, "Regular expression to wait for on the pane's screen"] = "",
                   until_idle_seconds: Annotated[float, "Stop once the screen has not changed for this many seconds (0 to disable)"] = 0,
                   timeout: Annotated[int, "Maximum seconds to wait (default 60, max 600)"] = 60) -> str:
    from modulus.core.resources.agent import Stopped

    rex = _rex_available()
    if not rex:
        raise ValueError("Rex terminal is not available in this session")
    target = block.strip()
    if not target:
        raise ValueError("block is required")
    until_idle_seconds = max(0.0, float(until_idle_seconds))
    if not until_pattern and until_idle_seconds <= 0:
        raise ValueError("pass until_pattern or until_idle_seconds > 0")
    compiled = None
    if until_pattern:
        try:
            compiled = re.compile(until_pattern)
        except re.error as e:
            raise ValueError(f"invalid regex {until_pattern!r}: {e}") from None
    timeout = max(1, min(int(timeout), 600))
    if target not in _rex_panes:
        _other_pane("watch", "watch this Rex terminal pane", "watching another Rex terminal pane", target,
                    f"Watch Rex terminal pane `{target}`?")

    stopped = _stop_flag()
    deadline = time.monotonic() + timeout
    last_text: str | None = None
    last_change = time.monotonic()

    while True:
        if stopped is not None and stopped():
            raise Stopped()
        code, output = _run([rex, "capture", "-b", target, "--trim"], timeout=15)
        if code != 0:
            raise ValueError(f"rex capture failed (exit {code}): {output.strip() or 'no output'}")
        text = output.rstrip()
        tail = _clip_middle(text) if text else "(no output)"
        if compiled is not None and compiled.search(text):
            return f"Rex pane {target} matched /{until_pattern}/\n\n{tail}"
        now = time.monotonic()
        if last_text is None or text != last_text:
            last_text = text
            last_change = now
        elif until_idle_seconds > 0 and (now - last_change) >= until_idle_seconds:
            return f"Rex pane {target} idle for {until_idle_seconds:g}s\n\n{tail}"
        if now >= deadline:
            return f"timed out after {timeout}s watching Rex pane {target}\n\n{tail}"
        # Sleep in short slices so Ctrl+C cancels promptly
        wake = min(deadline, now + _WATCH_POLL_INTERVAL)
        while time.monotonic() < wake:
            if stopped is not None and stopped():
                raise Stopped()
            time.sleep(min(0.1, max(0.0, wake - time.monotonic())))
