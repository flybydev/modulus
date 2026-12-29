# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.text import Text

from modulus.core.resources.flow import ROUTE_LINE

# Directories skipped when walking the workspace for @file autocomplete
_COMPLETER_SKIP = {".git", ".venv", "venv", "node_modules", "__pycache__", ".modulus"}

# Colors, chosen to read on dark and light terminals alike: agents in the accent, steps without a model in
# blue, tools in green; added and removed lines with their own background (and foreground, so the text stays
# readable whatever the terminal's own colors are)
ACCENT = "#d97757"
# Inline code in answers, narration and questions: colored, not bold, so `name` reads as code rather than emphasis
CODE_STYLE = "#79b8ff"
NODE = "#5f9ed7"
TOOL = "#5faf5f"
DONE = "#5faf5f"
ADDED = "#e3f7e3 on #1e4d2b"
REMOVED = "#fbe3e3 on #5c2328"
# Lines of a change shown in the chat (the rest is summarized), and of a new file
DIFF_LINES = 40
NEW_FILE_LINES = 12


def _handle_live_resize(live: Any, console: Console, *, screen: bool = False) -> None:
    """Reset Rich Live cursor/screen state on terminal resize so reflowed lines don't leave ghosts."""
    live_render = getattr(live, "_live_render", None)
    shape = getattr(live_render, "_shape", None) if live_render is not None else None
    if screen:
        if getattr(console, "is_terminal", False):
            sys.stdout.write("\x1b[2J\x1b[H")
            sys.stdout.flush()
        if live_render is not None and hasattr(live_render, "_shape"):
            live_render._shape = None
    elif shape is not None and getattr(console, "is_terminal", False):
        old_w, old_h = shape
        new_w = max(getattr(console, "width", 0), 1)
        new_h = max(getattr(console, "height", 1), 1)
        wrap_factor = math.ceil(old_w / new_w) if old_w > new_w else 1
        est_h = old_h * wrap_factor
        rows_up = min(max(est_h - 1, 0), max(new_h - 1, 0))
        sys.stdout.write("\r\x1b[2K" + ("\x1b[1A\x1b[2K" * rows_up) + "\x1b[J")
        sys.stdout.flush()
        if live_render is not None and hasattr(live_render, "_shape"):
            live_render._shape = None
HELP = [
    ("/new", "start a new conversation for the focused task (only task 1 updates the folder's last session)"),
    ("/compact", "shorten older turns in the focused task's conversation memory now; /compact 2m sets when requests are shortened (compact_at)"),
    ("/effort", "how hard agents work: /effort low, medium or high sets model effort, compaction and the flow's own settings together"),
    ("/turns", "rounds of tool calls an agent may make per request (/turns 40, /turns default)"),
    ("/settings", "every setting these commands change, and what this chat changed"),
    ("/set", "change any [vars] value (/set REVIEW_ROUNDS 2) or agent setting (/set code.stall_timeout 600) for this chat"),
    ("/sessions", "list recent conversations in this folder, switch to one (/sessions <number or id>), or /sessions delete <number, id or all>"),
    ("/memory", "list persistent notes for this repository; /memory forget <name> deletes one"),
    ("/rename", "name the focused task (/rename <name>; also renames task 1's saved session), or another session (/sessions rename <number or id> <name>)"),
    ("!command", "run a shell command directly in this folder without a model turn (output goes to the focused task)"),
    ("/trace", "every step of the focused task's last reply: inputs, tool calls, outputs and routes"),
    ("/runs", "runs that were paused (Ctrl+C), failed, or cut off when modulus stopped (/runs delete <number, id or all> forgets them)"),
    ("/resume", "carry on with the latest of those runs in the focused task (/resume <id or number> for another)"),
    ("/task", "switch to a task (/task <n>) or create a new idle task (/task new [title]); Alt+Left/Right or Down+Enter also switch"),
    ("/parallel", "list all tasks (/parallel), start a new task (/parallel <prompt>), focus one (/parallel #id), /parallel stop #id, /parallel clear"),
    ("/watchers", "list notify watchers, scheduled wake-ups, agent-started tasks, and questions waiting for you (/watchers ask, /watchers stop <id|all>)"),
    ("/hooks", "list lifecycle hooks (hooks.toml and .modulus/hooks.toml), their source and whether they are approved"),
    ("/dashboard", "open the fullscreen TUI dashboard (machine stats, models/costs, and navigable tasks/agents)"),
    ("/btw", "ask a quick side question in the background without interrupting or adding to this conversation"),
    ("/thinking", "show the models' thinking in full, or just how long they thought"),
    ("/budget", "what a reply may cost: /budget 5 (per reply), /budget session 20 (this chat), /budget off, /budget default"),
    ("/cost", "what this chat has cost so far, by agent and by task"),
    ("/usage", "how much of your plan's limits is used and when they reset, and this chat's tokens and cost"),
    ("/profile", "list or switch [profile.<name>] from modulus.toml (/profile <name>, or /profile default; refused while a task is running)"),
    ("/rewind", "go back to an earlier request of the focused task: choose it, then take back the conversation, the files, or both"),
    ("/diff", "what the focused task's last request changed, file by file"),
    ("/pr", "push the branch the focused task's work is on and open its GitHub pull request, or update the open one (asks first, never merges)"),
    ("/context", "what fills each agent's context: system prompt, tool definitions, conversation (estimated)"),
    ("/undo", "take back the focused task's last request: agents forget it, and files it changed are put back (when the deployment can)"),
    ("/connect", "MCP servers you added for the agents: list them, or /connect add <name> <command or https://...>, test <name>, remove <name>"),
    ("/image", "attach the clipboard image or /image <path>; Ctrl+V pastes it"),
    ("/help", "this list"),
    ("/update", "update Modulus and start this chat again on the new version, keeping the conversation"),
    ("/restart", "start this chat again on the installed Modulus, keeping the conversation"),
    ("/quit", "leave (or Ctrl+D)"),
]
# Commands the running flow adds (its setting commands, see settings_commands.flow_commands), for completion
EXTRA_HELP: list[tuple[str, str]] = []
LIVE_LINES = 4      # lines of what the model is writing shown above the status line


def duration(seconds: float) -> str:
    """0s, 59s, 1m 5s, 1h 2m: how long something took, to the second."""
    total = int(round(max(0.0, seconds)))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m {total % 60}s"
    return f"{total // 3600}h {total % 3600 // 60}m"


def clip(text: str, width: int) -> str:
    clean = " ".join(("" if text is None else str(text)).split())
    if width <= 1:
        return clean[:width]
    return clean if len(clean) <= width else clean[: width - 1] + "…"


def clip_cells(text: str, width: int) -> str:
    """Like clip, by the columns the text takes on screen (Chinese or Japanese characters take two)."""
    line = Text(" ".join(text.split()))
    line.truncate(max(width, 0), overflow="ellipsis")
    return line.plain


def first_rows(text: str, width: int, most: int) -> tuple[str, int]:
    """The start of `text` that takes at most `most` lines on a screen `width` columns wide, and how many more it has."""
    console = Console(width=width)
    shown: list[str] = []
    left, more = most, 0
    for line in text.expandtabs(4).splitlines():
        rows = Text(line).wrap(console, width)
        if left >= len(rows):
            shown.append(line)      # unbroken, so it wraps anew when the screen gets another width
        elif left:
            shown.append(" ".join(row.plain.rstrip() for row in rows[:left]))
        more += max(len(rows) - left, 0)
        left = max(left - len(rows), 0)
    return "\n".join(shown), more


_LIVE_INLINE_RE = re.compile(r"\*\*([^\n*]+?)\*\*|`([^\n`]+?)`")


def _format_live_line(line: str, base_style: str) -> Text:
    """Format inline **bold** (removing markers, without dim) and `code` spans in a live line."""
    out = Text()
    pos = 0
    for m in _LIVE_INLINE_RE.finditer(line):
        if m.start() > pos:
            out.append(line[pos:m.start()], style=base_style)
        if m.group(1) is not None:
            out.append(m.group(1), style="bold")
        else:
            out.append(m.group(2), style="bold cyan")
        pos = m.end()
    if pos < len(line):
        out.append(line[pos:], style=base_style)
    return out


def _match_slash_commands(prefix: str) -> list[tuple[str, str, int, int]]:
    """Return (cmd, desc, match_start, match_end) for HELP commands starting with '/'."""
    if not prefix.startswith("/") or " " in prefix:
        return []
    pref_matches: list[tuple[str, str, int, int]] = []
    sub_matches: list[tuple[str, str, int, int]] = []
    q = prefix.lower()
    for cmd, desc in [*HELP, *EXTRA_HELP]:
        if not cmd.startswith("/"):
            continue
        low = cmd.lower()
        if low.startswith(q):
            pref_matches.append((cmd, desc, 0, len(prefix)))
        elif len(q) > 1:
            idx = low.find(q[1:], 1)
            if idx != -1:
                sub_matches.append((cmd, desc, idx, idx + len(q) - 1))
    return pref_matches + sub_matches


PROGRESS_LINE = re.compile(r"^([.sFxEX·•█▓▒░=#-]+)\s+(\[\s*(\d{1,3})%\s*\]|(\d{1,3})%)$")


def append_log(line: Text, log: str, width: int) -> None:
    """Append a command's latest output line; fill progress bars in green proportionally."""
    text = " ".join(str(log).split())
    m = PROGRESS_LINE.match(text)
    if m:
        bar, label = m.group(1), m.group(2)
        pct = min(100, int(m.group(3) or m.group(4)))
        max_bar = max(1, width - len(label) - 1)
        if len(bar) > max_bar:
            bar = bar[:max_bar]
        filled = round(len(bar) * pct / 100)
        line.append("\n  ")
        if filled:
            line.append(bar[:filled], style=DONE)
        if filled < len(bar):
            line.append(bar[filled:], style="dim")
        line.append(f" {label}", style="dim")
        return
    line.append(f"\n  {clip(text, width)}", style="dim italic")


# Arguments that say what a call is about, shown alone like Claude Code's Write(path)
PRIMARY_ARGS = ("path", "file", "filename", "url", "command", "query", "name", "city")
JSON_STRING_FIELD = re.compile(r'"(\w+)"\s*:\s*"((?:[^"\\]|\\.)*)"')


def short_args(arguments: Any, width: int = 90) -> str:
    """A tool call's arguments in one line: its path (or the like) alone, a lone value, or key=value pairs."""
    try:
        value = json.loads(arguments) if isinstance(arguments, str) else arguments
    except ValueError:
        # Cut short on the way here (long file contents): find its fields in the text that arrived
        fields = dict(JSON_STRING_FIELD.findall(str(arguments)))
        value = fields or None
        if value is None:
            return clip(arguments, width)
    if isinstance(value, dict):
        primary = next((value[k] for k in PRIMARY_ARGS if isinstance(value.get(k), str)), None)
        if primary is not None:
            return clip(primary, width) + (", …" if len(value) > 1 else "")
        if len(value) == 1 and isinstance(next(iter(value.values())), (str, int, float)):
            return clip(next(iter(value.values())), width)
        return clip(", ".join(f"{k}={v if isinstance(v, str) else json.dumps(v)}" for k, v in value.items()), width)
    return clip(json.dumps(value), width)


def tokens(n: int | None) -> str:
    n = n or 0
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def shorten_home(path) -> str:
    text, home = str(path), str(Path.home())
    return "~" + text[len(home):] if text == home or text.startswith(home + "/") else text


def without_route(text: str) -> str:
    return ROUTE_LINE.sub("", text or "").strip()


HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


# A change's background under highlighted code (the foreground is the language's colors)
CHANGE_BACKGROUND = {"+": "on #1e4d2b", "-": "on #5c2328"}


def _diff_syntax(diff: str) -> Any:
    """A highlighter for the language of the file a diff changes (from its +++ line), or None when unknown."""
    from rich.syntax import Syntax

    match = re.search(r"^\+\+\+ (?:b/)?(\S+)", diff, re.MULTILINE) or re.search(r"^--- (?:a/)?(\S+)", diff, re.MULTILINE)
    if not match or match.group(1) == "/dev/null":
        return None
    lexer = Syntax.guess_lexer(match.group(1), code="")
    if lexer in ("default", "text"):
        return None
    return Syntax("", lexer, theme="ansi_dark", background_color="default")


def diff_lines(diff: str, width: int, limit: int = DIFF_LINES) -> tuple[list[Text], int, int]:
    """
    A unified diff as lines to print: each with its line number (the old file's for a removed line, the
    new file's otherwise), a + or -, and a background for changes. Returns the lines (cut at `limit`, with a
    note of the rest), and how many lines were added and removed.
    """
    rows: list[Text] = []
    added = removed = 0
    old = new = 0
    syntax = _diff_syntax(diff)
    body = [line for line in diff.splitlines() if not line.startswith(("--- ", "+++ "))]
    changes = [line for line in body if not HUNK.match(line)]
    # A new file is all additions: its first lines are enough to see what it is
    created = bool(changes) and all(line.startswith("+") for line in changes)
    cap = NEW_FILE_LINES if created else limit
    shown = 0
    for line in body:
        match = HUNK.match(line)
        if match:
            old, new = int(match.group(1)), int(match.group(2))
            if rows and shown < cap:
                rows.append(Text("     ⋮", style="dim"))
            continue
        sign, rest = line[:1], line[1:]
        if sign == "+":
            added += 1
            number, style, new = new, ADDED, new + 1
        elif sign == "-":
            removed += 1
            number, style, old = old, REMOVED, old + 1
        else:
            number, style, old, new = new, "dim", old + 1, new + 1
        if shown >= cap:
            continue
        shown += 1
        room = max(10, width - 6)
        # The number dimmed as a span of its own: a Text's own style would dim everything appended to it
        row = Text()
        row.append(f"{number:>4} ", style="dim")
        if syntax is not None:
            # The code in its language's colors, on the change's background
            code = Text(f"{sign if sign in '+-' else ' '} ")
            highlighted = syntax.highlight(rest.expandtabs(4))
            highlighted.rstrip()
            code.append_text(highlighted)
            code.truncate(room, overflow="ellipsis")
            if style != "dim":
                code.pad_right(room - len(code))
                code.stylize(CHANGE_BACKGROUND[sign], 0, len(code))
            else:
                code.stylize("dim", 0, len(code))
            row.append_text(code)
            rows.append(row)
            continue
        # Cut, not squeezed: a diff's indentation is part of what it shows
        content = f"{sign if sign in '+-' else ' '} {rest}".expandtabs(4)
        content = content if len(content) <= room else content[:room - 1] + "…"
        # Changed lines get their background across the width, so a change stands out at a glance
        row.append(content.ljust(room) if style != "dim" else content, style=style)
        rows.append(row)
    if shown < len(changes):
        rows.append(Text(f"     … {len(changes) - shown} more lines", style="dim"))
    return rows, added, removed



def _segments_to_text(line) -> Text:
    """Rebuild a Rich Text line from rendered Segments, preserving styles."""
    t = Text()
    for seg in line:
        if not seg.control:
            t.append(seg.text, style=seg.style or "")
    return t


def _workspace_files(root: str) -> list[str]:
    """List workspace files for @file completion, preferring git ls-files (respects .gitignore)."""
    import subprocess
    try:
        res = subprocess.run(
            ["git", "-C", root, "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True, text=True, timeout=2.0,
        )
        if res.returncode == 0:
            return [line.replace(os.sep, "/") for line in res.stdout.split("\0") if line]
    except Exception:
        pass
    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _COMPLETER_SKIP and not d.startswith("."))
        for name in sorted(filenames):
            files.append(os.path.relpath(os.path.join(dirpath, name), root).replace(os.sep, "/"))
    return files


def _safe_profile_value(key: str, value: str) -> str:
    """Mask raw secret-like values in /profile output while leaving @env:/@file: references readable."""
    upper = key.upper()
    if value and not value.startswith(("@env:", "@file:", "@var:")) and upper.endswith(
            ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD")):
        return "***"
    return value


_INLINE = re.compile(r"`([^`\n]+)`|\*\*([^*\n]+)\*\*")


def inline_markdown(text: str, style: str = "") -> Text:
    """
    A line of text with its inline markdown drawn: `code` in the code color and **bold** in bold, without the
    marks. For the short texts the chat prints outside a full Markdown block (the agent's notes between tool
    calls, questions, choices), where backticks would otherwise show as they were typed.
    """
    out = Text(style=style)
    last = 0
    for m in _INLINE.finditer(text):
        out.append(text[last:m.start()])
        if m.group(1) is not None:
            out.append(m.group(1), style=CODE_STYLE)
        else:
            out.append(m.group(2), style="bold")
        last = m.end()
    out.append(text[last:])
    return out


def chat_theme():
    """
    Styles the chat's Markdown uses: inline code in the code color rather than Rich's bold, which reads as
    emphasis, and headings without Rich's centering, which looks odd in a narrow column.
    """
    from rich.theme import Theme
    return Theme({"markdown.code": CODE_STYLE, "markdown.h1": "bold", "markdown.h2": "bold underline",
                  "markdown.h3": "bold", "markdown.link": CODE_STYLE, "markdown.link_url": "dim underline"})
