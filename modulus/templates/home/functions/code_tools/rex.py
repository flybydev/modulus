# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from functools import cached_property
from typing import Annotated

from code_tools.broad_rules import rules_behind
from code_tools.classifier_facts import stays_inside
from code_tools.permissions import (
    ONLY_THIS,
    Action,
    _deny_rule,
    _matches,
    _named,
    _one_line,
    _rules,
    permit,
    secrets_action,
)
from code_tools.shell import (
    _refuse_denied,
    _secrets_allowed,
    _secrets_in,
    _unapproved,
    command_action,
    command_is_safe,
    dangerous_reason,
    denied_by,
    destructive_reason,
    reaches_beyond,
    settings_changed,
)
from code_tools.shell_approve import agent_says
from code_tools.shell_calls import CONNECT, CONNECTS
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
# The panes this session opened a worker in, oldest first, and one placement at a time: workers opened in the same
# turn each go below the one before
_worker_panes: list[str] = []
# What send_terminal typed in each pane since the last Enter, and whether a key or code in it may have changed that text
_typed: dict[str, tuple[str, bool]] = {}
# The labels open_terminal gave. _rex_panes has the IDs, which decide: a label can be another pane's by now, and one can
# read like an ID
_rex_labels: set[str] = set()
# Panes the agent didn't open that it was allowed to type in (IDs): their screens may be read first the next time
_allowed_in: set[str] = set()
# How much of the end of a pane's text counts as what it shows now
_SCREEN_LINES = 100
_placing = threading.Lock()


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
                 summary: str = "", other: bool = False, beyond: str | None = None, unsure: bool = False) -> Action:
    """
    Doing something with a pane, for `permit`, and running `command` in it. Not asking again covers `key` (what
    `covers` says) and each part of the command that needs approval. `other`: a pane the agent didn't open. `beyond`:
    why only the person decides, when the command alone doesn't show it. `unsure`: which pane it is can't be told.
    """
    danger = dangerous_reason(command) if command else None
    destroys = destructive_reason(command) if command else None
    # Only a pane that's opened starts in the workspace: in another one, a saved rule can't say where a delete lands
    safe = not command or command_is_safe(command) and rules_behind(command, typed=key != "rex:open") is not None
    needed = [] if safe or danger else (_unapproved(command) or [])
    secrets = _secrets_in(command)
    as_it_is = bool(needed and (destroys or secrets))
    parts = [ONLY_THIS + command] if as_it_is else [grant.key for grant in needed]
    settings = settings_changed(command) if command else None
    beyond = beyond or (reaches_beyond(command) if command else None)
    # A dangerous command, or one that can't be split into parts, is only ever approved this once
    once = settings is not None or beyond is not None or unsure or (not safe and not parts)
    if danger:
        question += f"\n\nWarning: {danger}. This command always requires one-time approval."
    elif destroys:
        question += f"\n\nDestructive: {destroys}."
    if settings:
        question += f"\n\nIt may change {settings}, {_named(settings)}, so it's asked about each time."
    if beyond:
        question += f"\n\n{beyond}. That's asked about each time."
    if unsure:
        question += "\n\nRex can't tell which pane that is, or what it's called, so it's asked about each time."
    if not once:
        named = ["only this exact command"] if as_it_is else [f"`{part}`" for part in parts]
        question += "\n\nNeeds your approval: " + ", ".join(named if key in _approved else [covers, *named])
    denied = denied_by(command) if command else None
    if once and not denied:     # without its key, a rule that denies the pane wouldn't be seen
        denied = _deny_rule(Action("terminal", question, keys=(key,)))
    return Action(
        "terminal", question, summary=summary, command=command, keys=() if once else (key, *parts), danger=danger,
        destructive=destroys, secrets=secrets, denied=denied,
        in_workspace=not other and (not command or stays_inside(command)),
        lasting=not other and not as_it_is and all(grant.lasting for grant in needed), doing=doing,
        person_decides=settings is not None or beyond is not None or unsure, person_only=beyond is not None and CONNECTS in beyond,
        needs=f"{needs} needs a person's approval, and no one can approve it here")


class _Pane:
    """
    The pane that `name`, an ID or a label, leads to. It's looked up at most once, so what's checked, asked about and used
    is the same pane. Without `rex` it can't be looked up, and goes by its name.
    """
    def __init__(self, name: str, rex: str = ""):
        self.name = name
        self._rex = rex

    @cached_property
    def block(self) -> dict:
        """What Rex says of it: nothing when no pane has that name, or several do."""
        return _inspect(self._rex, self.name)[1] if self._rex else {}

    @cached_property
    def id(self) -> str:
        return _pane_id(self.name, lambda: self.block)

    def denied(self, verb: str) -> tuple[str | None, bool]:
        """
        The deny rule about doing `verb` with it, whichever of its names the rule has, and whether that can't be told. Rex
        finds a label in any case, so a rule for one counts in any case too.
        """
        doing = f"rex:{verb} ".casefold()
        rules = {rule: " ".join(rule.split()).casefold() for rule in _rules()[1]}
        starts = {rule: re.split(r"[*?\[]", plain)[0] for rule, plain in rules.items()}
        about = [rule for rule, start in starts.items() if doing.startswith(start) or start.startswith(doing)]

        def matching(*names: str) -> str | None:
            also = [_tail(name) for name in names if name.startswith("block:")]
            return next((rule for rule in about for name in (*names, *also)
                         if _matches(doing + name.casefold(), rules[rule])), None)
        if rule := matching(self.name, self.id):
            return rule, False
        # Looked up only for a rule that may have its other name
        if about and self.block:
            return matching(self.block["block_id"], str(self.block.get("label") or "")), False
        return None, bool(self._rex and (about or not self.id.startswith("block:")))


def _other_pane_action(verb: str, doing: str, needs: str, pane: _Pane, question: str, command: str = "",
                       beyond: str | None = None) -> Action:
    """Its key has the pane's ID, so a yes stays with that pane when its label moves to another."""
    summary = f"{doing}: {pane.name}" + (f", with the text: {command}" if command else "")
    labeled = pane.id != pane.name
    denied, unsure = pane.denied(verb)
    action = _pane_action(question, f"rex:{verb} {pane.id}", f"{needs} `{pane.name}`" + f" ({pane.id})" * labeled, doing,
                          needs, command=command, summary=summary, other=True, beyond=beyond, unsure=unsure)
    return replace(action, denied=action.denied or denied, written=f"rex:{verb} {pane.name}" if labeled else "",
                   pane=lambda: pane.id)


def _ours(target: str, pane: str) -> bool:
    """
    Whether `target` names a pane this session opened: the ID it got, or a label it gave that still leads to one (`pane`,
    from _pane_id). Another name of such a pane isn't enough, and neither is a label that no pane was found for.
    """
    return target in _rex_panes or (target in _rex_labels and pane != target and _opened(pane))


def _pane_id(target: str, look: Callable[[], dict]) -> str:
    """One name for a pane, whether it's called by its ID or its label: that text itself when `look` finds no pane."""
    found = "" if target.startswith("block:") else look().get("block_id")
    return f"block:{_tail(found)}" if found else target


def _usable_pane(rex: str, target: str, verb: str, asks: str, doing: str, needs: str) -> str:
    """
    What to call the pane `target` names from here on: its ID, as the label may be another pane's by the time a question is
    answered. Raises unless this session opened it, or the agent may do this with it.
    """
    if target in _rex_panes:
        return target
    pane = _Pane(target, rex)
    if not _ours(target, pane.id):
        which = "" if pane.id == target else f" ({pane.id}, {'' if _opened(pane.id) else 'not '}opened by this session)"
        action = _other_pane_action(verb, doing, needs, pane, f"{asks} Rex terminal pane `{target}`{which}?{agent_says()}")
        if refused := permit(action):
            raise ValueError(refused)
    return pane.id


def send_action(target: str | _Pane, text: str, beyond: str | None = None, name: str = "") -> Action:
    """The action of typing `text` into a pane the agent didn't open, or any pane when there's a `beyond`, for `permit`.
    `name`: what the question calls it."""
    pane = _Pane(target) if isinstance(target, str) else target
    action = _other_pane_action("send", "send text to this Rex terminal pane", "sending to another Rex terminal pane",
                                pane, _type_into(name or _pane_name(pane.name), text), command=text.strip(), beyond=beyond)
    return replace(action, typed=True)


def _key_action(pane: _Pane, key: str, beyond: str | None, name: str) -> Action:
    action = _other_pane_action(f"key {key}", f"send the key {key} to this Rex terminal pane",
                                f"sending `{key}` to another Rex terminal pane", pane,
                                f"Type the key `{key}` into {name}?{agent_says()}", beyond=beyond)
    return replace(action, typed=True)


def _typed_secrets_action(what: str, text: str, pane: str) -> Action:
    action = secrets_action(what)
    return replace(action, question=f"{_type_into(pane, text)}\n\n{action.question}")


def _type_into(pane: str, text: str) -> str:
    return f"Type into {pane}?{agent_says()}\n\n  $ {text.strip() or text}"


def _pane_name(target: str, block: dict | None = None) -> str:
    """What a question about typing calls a pane, from what `_inspect` gave for it (nothing: only `target` is known)."""
    def plain(text: object, limit: int) -> str:
        # A program in the pane may have set the label: it mustn't pass for another part of the question
        return _one_line("".join(c if c.isprintable() and c != "`" else " " for c in str(text or "")), limit)

    block = block or {}
    block_id = str(block.get("block_id") or (target if target.startswith("block:") else ""))
    label = plain(block.get("label") or ("" if block_id else target), 40)
    # A label can be another pane's by now: the ID decides, when it's known
    opened = _opened(block_id) if block_id else target in _rex_panes
    whose = f"{'' if opened else 'not '}opened by this session"
    block_id = plain(block_id, 80)
    if not label:
        return f"pane {block_id} ({whose})"
    return f"pane `{label}` ({f'{block_id}, ' if block_id else ''}{whose})"


def _line_after(pane: str, text: str, key: str) -> tuple[str, bool]:
    """What the tool will have typed in a pane since the last Enter, and whether it can't be sure of that text."""
    line, unsure = _typed.get(pane, ("", False))
    if text:
        return line + text, unsure or bool(re.search(r"[\x00-\x09\x0b-\x1f\x7f]", text))
    if len(key) == 1:
        return line + key, unsure
    if _is_enter(key):
        return line, unsure
    line += "/" * bool(re.search("slash|divide", key.lower()))
    # With nothing typed there's nothing to change: what a key brings back (Up) is on the screen
    return line, unsure or bool(line)


def _is_enter(key: str) -> bool:
    return re.search(r"enter|return|ctrl[+-]\[?(key)?[mj]\b", key.lower()) is not None


def _connects(line: str, unsure: bool) -> str | None:
    """Why only the person decides about what was typed: it has a /connect line, or can't be told not to have one."""
    if CONNECT.search(line):
        return f"{CONNECTS}. The whole line: {_one_line(line, 300)}"
    if unsure and "/" in line:
        return f"This may be a `/connect` line: keys changed the text, so the tool can't tell. {CONNECTS}"
    return None


def _shows_connect(rex: str, target: str) -> str | None:
    """The same for what the pane shows: a line brought back or completed there, or the questions that follow it."""
    code, output = _run([rex, "capture", "-b", target, "--trim"], timeout=15)
    if code == 0 and CONNECT.search("\n".join(output.splitlines()[-_SCREEN_LINES:])):
        return f"The pane shows a `/connect` line, which this could send or answer. {CONNECTS}"
    return None


def open_action(command: str, where: str) -> Action:
    """The action of opening a Rex terminal pane (and running `command` in it, if given), for `permit`. `where`: the
    direction, and what it's beside when that isn't the session's own pane."""
    if command:
        body = f"Open a new Rex terminal pane ({where}) in {workspace()} and run:{agent_says()}\n\n  $ {command}"
    else:
        body = f"Open a new Rex terminal pane ({where}) in {workspace()}?{agent_says()}"
    placed = "" if where in REX_DIRECTIONS else f" ({where})"
    return _pane_action(body, "rex:open", "opening Rex panes", "open a Rex terminal pane",
                        "opening a Rex terminal pane", command=command,
                        summary=f"open a terminal pane{placed}" + (f" and run: {command}" if command else ""))


def _approve_rex_open(command: str, where: str) -> str | None:
    """None when a Rex terminal pane may be opened (and run `command`, if given), else why not."""
    return permit(open_action(command, where))


_SHELL_WORD = r"""(?:[^\s\\'"`;&|()<>]|\\.|'[^']*'|"(?:[^"\\]|\\.)*")+"""
# One part of a command line: what no command is named by, a word (quotes and all), or what ends a command
_SHELL_PART = re.compile(rf"(?P<skip>(?:[ \t]|\\\n)+|\#[^\n]*|(?:\d+|&)?(?:>>?|<)[&|]?[ \t]*{_SHELL_WORD})"
                         rf"|(?P<word>{_SHELL_WORD})|(?P<end>[;&|()\n]+)", re.DOTALL)
# What can come before the program in a command, besides NAME=value
_BEFORE_PROGRAM = {"exec", "env", "command", "time", "nohup", "{", "then", "else", "do"}
# `modulus` options with a value of their own, which isn't a subcommand
_MODULUS_VALUES = {"--project", "--resume", "-r", "--output-format", "--max-cost", "--profile", "--image",
                   "--message", "-m", "--approvals"}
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
    _refuse_circle(command, mine)
    return linked


def _refuse_circle(command: str, mine: str) -> None:
    """Refuse a command that resumes a session this one reports to, itself or through others, as its worker."""
    from modulus.core.reports import chain_above, circle

    above = [mine, *chain_above(mine)]
    for resumed in re.findall(r"\s(?:--resume|-r)(?:=|\s+)([\w-]+)", command):
        found = next((one for one in above if one.startswith(resumed)), None) if len(resumed) >= 4 else None
        if found is not None:
            raise ValueError(f"this would make it a worker of this session: {circle(found, mine)}")


def _starts_worker(command: str) -> bool:
    """Whether `command` starts a Modulus chat that reports to this session, by the option it has for that."""
    from modulus.core.session_bus import current_session_context

    mine = str((current_session_context() or {}).get("session_id") or "")
    if not mine:
        return False
    unlinked = re.sub(r"\s--reports-to(?:=|\s+)([\w-]+)",
                      lambda link: "" if mine.startswith(link[1]) else link[0], command)
    return unlinked != command and _reporting_to(unlinked, mine) != unlinked


def _tail(block_id: str) -> str:
    """A pane's ID without its "block:" prefix, which `rex` prints and takes both with and without."""
    return block_id.rsplit(":", 1)[-1]


def _opened(block_id: str) -> bool:
    return any(_tail(str(pane)) == _tail(block_id) for pane in _rex_panes)


def _workers() -> list[str]:
    """The panes this session opened its workers in, oldest first. Some may be closed by now."""
    from modulus.core.reports import Report, opened_by
    from modulus.core.session_bus import current_session_context, list_live_sessions

    known = [pane for pane in _worker_panes if _opened(pane)]
    seen = {_tail(pane) for pane in known}
    mine = str((current_session_context() or {}).get("session_id") or "")
    earlier = []
    # The ones from before this session restarted. A worker the person started in a pane of their own isn't one
    for entry in list_live_sessions() if mine else []:
        pane = str(entry.get("rex_block") or "")
        if pane and entry.get("reports_to") == mine and _tail(pane) not in seen:
            try:
                ours = opened_by(Report("", "", mine, "", "", pane=pane)) is not None
            except OSError:
                ours = False
            if ours:
                earlier.append(pane)
    return earlier + known


def _gone(output: str) -> bool:
    """Whether `rex` failed because the pane it was given isn't there."""
    return re.search(r"block target .* not found", output) is not None


def _no_pane(anchor: str) -> ValueError:
    return ValueError(f"no Rex pane `{anchor}` to place the new one beside: it was closed, or never existed "
                      "(list_terminals shows the open ones)")


def _inspect(rex: str, pane: str) -> tuple[str, dict, str]:
    """The Rex session and the block of a pane, by its ID or label, or why it can't be told."""
    code, output = _run([rex, "block", "inspect", "--json", "--", pane], timeout=15)
    if code != 0:
        return "", {}, output.strip() or f"exit {code}"
    try:
        data = json.loads(output)
        block = data["block"]
        return str(data["session_id"]), {**block, "block_id": str(block["block_id"])}, ""
    except (ValueError, KeyError, TypeError):
        return "", {}, "rex block inspect gave no pane"


def _find_anchor(rex: str, anchor: str) -> tuple[str, str]:
    """The ID of the pane `anchor` names, and what to call it in a question."""
    _, block, problem = _inspect(rex, anchor)
    if problem:
        raise _no_pane(anchor) if _gone(problem) else ValueError(f"can't place a pane beside `{anchor}`: {problem}")
    block_id = block["block_id"]
    if _tail(block_id) == _tail(os.environ.get("REX_BLOCK", "")):
        return block_id, ""
    if _opened(block_id):
        return block_id, f"pane {block_id}"
    label = " ".join(str(block.get("label") or "").split())[:60]
    return block_id, f"pane {block_id}" + (f" labeled '{label}'" if label else "") + ", which this session didn't open"


def _even_out(rex: str, pane: str, workers: list[str]) -> None:
    """Make the panes of the column `pane` is in even in height, as far as the column holds only workers: no border of
    another pane moves. Best effort: the pane is open either way."""
    ours = {_tail(worker) for worker in workers} | {_tail(pane)}

    def leaves(node: dict) -> list[str]:
        split = node.get("split")
        return leaves(split["before"]) + leaves(split["after"]) if split else [str(node["block_id"])]

    def even(node: dict) -> int:
        """Set the borders in a column, and return how many panes high it is."""
        split = node.get("split")
        if not split or split["direction"] != "vertical":
            return 1
        above, below = even(split["before"]), even(split["after"])
        _run([rex, "api", "call", "session.resize_pane", json.dumps({
            "session_id": session, "direction": "vertical", "before_block_id": leaves(split["before"])[-1],
            "after_block_id": leaves(split["after"])[0], "ratio": round(above / (above + below), 4)})], timeout=15)
        return above + below

    session, _, problem = _inspect(rex, pane)
    if problem:
        return
    code, output = _run([rex, "api", "call", "session.view", json.dumps({"session_id": session})], timeout=15)
    if code != 0:
        return
    try:
        layouts = [layer["layout"] for window in json.loads(output)["windows"] for layer in window["layers"] or []]
        node = next((layout for layout in layouts if layout and pane in leaves(layout)), None)
        # Down to the largest column around the pane that is all workers
        while node and node.get("split"):
            split = node["split"]
            if split["direction"] == "vertical" and all(_tail(leaf) in ours for leaf in leaves(node)):
                even(node)
                return
            node = split["before"] if pane in leaves(split["before"]) else split["after"]
    except (ValueError, KeyError, TypeError):
        return


def _remember_pane(block_id: str, worker: bool) -> None:
    """Note that this task opened the pane, so the questions of a worker in it come here rather than to the first task.
    Any pane: a worker can also be started by a script, or typed into the pane later. `worker`: this command starts one."""
    from modulus.core.reports import remember_pane
    from modulus.core.session_bus import current_session_context

    context = current_session_context() or {}
    try:
        remember_pane(str(context.get("session_id") or ""), block_id, int(context.get("task_id") or 1),
                      worker=worker)
    except (OSError, ValueError):
        pass    # the first task gets them


@function("Open a new Rex terminal pane and optionally run a shell command in it. "
          "Needs the person's permission, like a command. A coding chat it starts (`modulus run code`) is your "
          "worker: it reports to this session by itself. Leave out anchor and direction unless the person wants the "
          "pane somewhere in particular: a worker then goes to the right of this session's pane, and each next one "
          "below the last that is still open, in one column of even heights; any other pane goes to the right of "
          "this session's. Returns the new pane's block ID, which you can pass "
          "to send_terminal, wait_terminal, read_terminal, and close_terminal. Only works when running inside Rex terminal.")
def open_terminal(command: Annotated[str, "Shell command to run in the new pane (empty for an interactive shell)"] = "",
                  direction: Annotated[str, "Side of the anchor to place the pane on: right, left, above, or below "
                                            "(empty: right, or automatic for a worker)"] = "",
                  label: Annotated[str, "Optional short label for the new pane"] = "",
                  keep_open: Annotated[bool, "Keep the pane open after the command finishes (default true)"] = True,
                  focus: Annotated[bool, "Move keyboard focus to the new pane (default false)"] = False,
                  anchor: Annotated[str, "Block ID or label of the pane to place it beside (empty: this session's "
                                         "pane, or automatic for a worker)"] = "") -> str:
    rex = _rex_available()
    if not rex:
        raise ValueError("Rex terminal is not available in this session (requires running inside Rex with `rex` on PATH)")
    direction, anchor, command = direction.strip(), anchor.strip(), command.strip()
    if direction and direction not in REX_DIRECTIONS:
        raise ValueError(f"direction must be one of {', '.join(REX_DIRECTIONS)}")
    if command:
        _refuse_denied(command)
        secrets = _secrets_in(command)
        if secrets:
            _secrets_allowed(secrets)
    asked_for = command
    if command:
        command = _as_worker(with_coauthor(command))
    worker = bool(command) and _starts_worker(command)
    stacks = worker and not anchor and not direction
    where = direction = direction or "right"
    beside = os.environ.get("REX_BLOCK", "")
    if anchor:
        beside, name = _find_anchor(rex, anchor)
        if name:
            where = f"{direction} of {name}" if direction in ("right", "left") else f"{direction} {name}"
    elif stacks and _workers():
        where = "in the column of this session's workers"
    refused = _approve_rex_open(asked_for, where)
    if refused:
        raise ValueError(refused)

    options = []
    if keep_open:
        options.append("--keep-open")
    if not focus:
        options.append("--focus=false")
    if label:
        options.extend(["--label", label])
    if command:
        options.extend(["--shell=none", "--", "bash", "-lc", command])

    if not stacks:
        code, output = _split(rex, direction, beside, options)
        if code != 0 and anchor and _gone(output):     # closed while the person was asked
            raise _no_pane(anchor)
        return _opened_pane(code, output, where, label, command, worker)
    with _placing:
        workers = _workers()
        for last in reversed(workers):
            code, output = _split(rex, "below", last, options)
            if code == 0 or not _gone(output):
                opened = _opened_pane(code, output, f"below {last}", label, command, worker)
                new = [pane for pane in _worker_panes if pane not in workers]
                if new:
                    _even_out(rex, new[-1], workers)
                return opened
        code, output = _split(rex, direction, beside, options)
        return _opened_pane(code, output, direction, label, command, worker)


def _split(rex: str, direction: str, beside: str, options: list[str]) -> tuple[int, str]:
    anchor = ["-b", beside] if beside else []
    return _run([rex, "split", f"--split={direction}", "--cwd", str(workspace()), "--json", *anchor, *options], timeout=15)


def _opened_pane(code: int, output: str, where: str, label: str, command: str, worker: bool) -> str:
    """Remember the pane `rex split` opened, and say which it is."""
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
            _rex_labels.add(label)
        if worker:
            _worker_panes.append(block_id)
        _remember_pane(block_id, worker)
        return f"opened Rex pane {block_id} ({where})" + (f" running: {command}" if command else "")
    return f"opened Rex pane ({where}): {output.strip()}"


@function("Read the screen and scrollback of a Rex terminal pane. Panes opened in this session read straight away; "
          "reading any other pane asks first.", read_only=True)
def read_terminal(block: Annotated[str, "The block ID or label of the Rex pane"]) -> str:
    rex = _rex_available()
    if not rex:
        raise ValueError("Rex terminal is not available in this session")
    target = block.strip()
    if not target:
        raise ValueError("block is required")
    pane = _usable_pane(rex, target, "read", "Read", "read this Rex terminal pane", "reading another Rex terminal pane")
    code, output = _run([rex, "capture", "-b", pane, "--trim"], timeout=15)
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
    pane = _usable_pane(rex, target, "close", "Close", "close this Rex terminal pane", "closing another Rex terminal pane")
    from modulus.core import merge_queue
    merges = [str(e["branch"]) for e in merge_queue.queued() if e.get("pane") and _tail(e["pane"]) == _tail(pane)]
    code, output = _run([rex, "block", "close", pane], timeout=15)
    if code != 0:
        raise ValueError(f"rex block close failed (exit {code}): {output.strip() or 'no output'}")
    _rex_panes.difference_update([known for known in _rex_panes if _tail(str(known)) == _tail(pane)])
    return f"closed Rex pane {target}" + (
        f". Its session still had work queued to merge ({', '.join(merges)}), which stops with it: a report says whether "
        f"it landed, and where the work is" if merges else "")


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

    stripped = text.strip()
    if stripped:
        _refuse_denied(stripped)    # whatever pane it is

    # Nothing runs before the approval, but for finding the pane of a label, and the label of a pane for a rule or the
    # question. From here on the pane goes by its ID: a label may be another pane's by the time a question is answered
    found = _Pane(target, rex)
    pane = found.id
    typed = _line_after(pane, text, key)
    # A key that edits the line sends nothing by itself: the Enter or the text after it is asked about
    sends = bool(text) or len(key) == 1 or _is_enter(key)
    connects = _connects(*typed) if sends else None

    def approve(action: Callable[[str], Action]) -> None:
        # The label is looked up only for a question that is asked, and without it the question has the ID
        if refused := permit(replace(action(_pane_name(target)), pane=lambda: pane,
                                     asked=lambda: action(_pane_name(target, found.block)))):
            raise ValueError(refused)

    def allowed(why: str | None) -> None:
        approve(lambda name: send_action(found, text, why, name) if text else _key_action(found, key, why, name))

    if secrets := _secrets_in(stripped):
        approve(lambda name: _typed_secrets_action(secrets, stripped, name))

    opened = _ours(target, pane)
    look = sends and not connects
    # Before the question, so there's one. Not for a pane that may not be used yet, whose screen isn't the agent's to
    # read, nor for a command that's asked about each time anyway: there the screen can lead to a second question
    if look and (opened or pane in _allowed_in) and not (stripped and reaches_beyond(stripped)):
        connects, look = _shows_connect(rex, pane), False
    if connects or not opened:
        allowed(connects)
        if not opened and pane.startswith("block:"):
            _allowed_in.add(pane)
    elif stripped and not command_is_safe(stripped, saved=False):
        approve(lambda name: command_action(stripped, pane=name))
    if look and (shown := _shows_connect(rex, pane)):
        allowed(shown)
    _typed[pane] = typed

    if text:
        code, output = _run([rex, "send", "-b", pane, "--", text], timeout=15)
        if code != 0:
            raise ValueError(f"rex send failed (exit {code}): {output.strip() or 'no output'}")
        if enter:
            code, output = _run([rex, "send-key", "-b", pane, "enter"], timeout=15)
            if code != 0:
                raise ValueError(f"rex send-key failed (exit {code}): {output.strip() or 'no output'}")
            _typed.pop(pane, None)
        return f"sent text to Rex pane {target}"

    code, output = _run([rex, "send-key", "-b", pane, key], timeout=15)
    if code != 0:
        raise ValueError(f"rex send-key failed (exit {code}): {output.strip() or 'no output'}")
    if _is_enter(key):
        _typed.pop(pane, None)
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
    pane = _usable_pane(rex, target, "wait", "Wait for", "wait on this Rex terminal pane",
                        "waiting on another Rex terminal pane")
    code, output, timed_out = _run_cancellable([rex, "wait", "-b", pane, "--for", f"{timeout + 5}s"],
                                               timeout=timeout)
    cap_code, cap_out = _run([rex, "capture", "-b", pane, "--trim"], timeout=15)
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
    pane = _usable_pane(rex, target, "watch", "Watch", "watch this Rex terminal pane", "watching another Rex terminal pane")

    stopped = _stop_flag()
    deadline = time.monotonic() + timeout
    last_text: str | None = None
    last_change = time.monotonic()

    while True:
        if stopped is not None and stopped():
            raise Stopped()
        code, output = _run([rex, "capture", "-b", pane, "--trim"], timeout=15)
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
