# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from typing import Annotated

from code_tools.shell import (
    _approve,
    _unapproved_keys,
    command_is_safe,
    dangerous_reason,
    denied_by,
    save_rule,
)
from code_tools.state import (
    SENSITIVE,
    _approved,
    _clip_middle,
    _rex_panes,
    _run,
    _secrets_allowed,
    _stop_flag,
    with_coauthor,
    workspace,
)
from modulus.core.resources.human import NoOneToAsk
from modulus.core.resources.human import ask_user as ask_person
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


def _approve_rex_open(command: str, direction: str) -> str | None:
    """Ask the person to approve opening a Rex terminal pane (and running `command` in it, if given)."""
    danger = dangerous_reason(command) if command else None
    safe = not command or command_is_safe(command)
    if "rex:open" in _approved:
        return None if safe else _approve(command)
    keys = [] if (safe or danger) else _unapproved_keys(command)
    if command:
        body = f"Open a new Rex terminal pane ({direction}) in {workspace()} and run:\n\n  $ {command}"
    else:
        body = f"Open a new Rex terminal pane ({direction}) in {workspace()}?"
    if danger:
        body += f"\n\nWarning: {danger}. This command always requires one-time approval."
        choices = ["yes", "no"]
    elif safe:
        choices = ["yes", "yes, and don't ask again for opening Rex panes", "no"]
    elif keys:
        named = ", ".join(f"`{k}`" for k in keys)
        body += f"\n\nNeeds your approval: {named}"
        choices = [
            "yes",
            f"yes, and don't ask again for opening Rex panes with {named}",
            f"yes, and always allow {named} in this workspace",
            "no",
        ]
    else:
        choices = ["yes", "no"]
    try:
        answer = ask_person(body, choices)
    except NoOneToAsk:
        return "opening a Rex terminal pane needs a person's approval, and no one can approve it here"
    if answer == "yes":
        return None
    if answer.startswith("yes, and always"):
        _approved.add("rex:open")
        for key in (keys or []):
            _approved.add(key)
            save_rule(key)
        return None
    if answer.startswith("yes, and"):
        _approved.add("rex:open")
        if keys:
            _approved.update(keys)
        return None
    if answer == "no":
        return "the person declined to open a Rex terminal pane. Ask them what to do instead, or do without it"
    return f"the person didn't open the pane, and said: {answer}"


@function("Open a new Rex terminal pane beside the current session and optionally run a shell command in it. "
          "Always asks the person for permission first. Returns the new pane's block ID, which you can pass "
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
        rule = denied_by(command)
        if rule:
            raise ValueError(f"the permission rule deny = {rule!r} forbids this command. Don't try to get around it: "
                             f"do without it, or ask the person")
        touched = [t for t in command.replace("=", " ").split() if SENSITIVE.search(os.path.expanduser(t.strip("'\"")))]
        if touched:
            _secrets_allowed(", ".join(touched[:3]))
    refused = _approve_rex_open(command, direction)
    if refused:
        raise ValueError(refused)
    if command:
        command = with_coauthor(command)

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
        try:
            answer = ask_person(f"Read Rex terminal pane `{target}`?", ["yes", "no"])
        except NoOneToAsk:
            raise ValueError("reading another Rex terminal pane needs a person's approval")
        if answer != "yes":
            raise ValueError("the person declined to read this Rex terminal pane")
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
        try:
            answer = ask_person(f"Close Rex terminal pane `{target}`?", ["yes", "no"])
        except NoOneToAsk:
            raise ValueError("closing another Rex terminal pane needs a person's approval")
        if answer != "yes":
            raise ValueError("the person declined to close this Rex terminal pane")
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
            rule = denied_by(stripped)
            if rule:
                raise ValueError(f"the permission rule deny = {rule!r} forbids this command. Don't try to get around it: "
                                 f"do without it, or ask the person")
            touched = [t for t in stripped.replace("=", " ").split() if SENSITIVE.search(os.path.expanduser(t.strip("'\"")))]
            if touched:
                _secrets_allowed(", ".join(touched[:3]))
        if target not in _rex_panes:
            try:
                answer = ask_person(f"Send text to Rex terminal pane `{target}`?\n\n  {stripped or text}", ["yes", "no"])
            except NoOneToAsk:
                raise ValueError("sending to another Rex terminal pane needs a person's approval")
            if answer != "yes":
                raise ValueError("the person declined to send text to this Rex terminal pane")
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
        try:
            answer = ask_person(f"Send key `{key}` to Rex terminal pane `{target}`?", ["yes", "no"])
        except NoOneToAsk:
            raise ValueError("sending keys to another Rex terminal pane needs a person's approval")
        if answer != "yes":
            raise ValueError("the person declined to send a key to this Rex terminal pane")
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
        try:
            answer = ask_person(f"Wait for Rex terminal pane `{target}`?", ["yes", "no"])
        except NoOneToAsk:
            raise ValueError("waiting on another Rex terminal pane needs a person's approval")
        if answer != "yes":
            raise ValueError("the person declined to wait on this Rex terminal pane")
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
        try:
            answer = ask_person(f"Watch Rex terminal pane `{target}`?", ["yes", "no"])
        except NoOneToAsk:
            raise ValueError("watching another Rex terminal pane needs a person's approval")
        if answer != "yes":
            raise ValueError("the person declined to watch this Rex terminal pane")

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
