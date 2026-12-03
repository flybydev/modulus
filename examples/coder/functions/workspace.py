"""
The coding agents' tools. Every path is relative to the workspace (workspace/ in this project, or
the folder in CODER_WORKSPACE) and can't leave it. run_command only runs the programs in ALLOWED,
with no shell, and refuses arguments that point outside the workspace.

These are guardrails against mistakes, not a sandbox: `python` and the test command run whatever
code is in the workspace, which the agents write. For code you don't trust, run Modulus in a
container or a VM that holds only the workspace.
"""
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Annotated

from modulus.core.resources.tool import function

# Programs run_command may start. git is limited to the read-only subcommands in GIT_ALLOWED.
ALLOWED = {"python", "python3", "pytest", "node", "npm", "npx", "go", "cargo", "make",
           "ls", "cat", "head", "tail", "wc", "diff", "grep", "find", "git"}
GIT_ALLOWED = {"status", "diff", "log", "show"}
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache", ".pytest_cache", "dist", "build"}
COMMAND_TIMEOUT = 120
MAX_OUTPUT = 6000
MAX_LINES = 400


def workspace() -> Path:
    root = Path(os.environ.get("CODER_WORKSPACE", "workspace")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def resolve(path: str) -> Path:
    """A path inside the workspace. Raises for one outside it."""
    root = workspace()
    full = (root / path).resolve()
    if full != root and root not in full.parents:
        raise ValueError(f"'{path}' is outside the workspace")
    return full


def clip(text: str, limit: int = MAX_OUTPUT) -> str:
    """The end of long output, which is where errors and test summaries are."""
    return text if len(text) <= limit else f"[... {len(text) - limit} characters cut ...]\n" + text[-limit:]


@function("List the files in the workspace, or in one folder of it, as a tree (3 levels deep).")
def list_files(path: Annotated[str, "Folder to list, relative to the workspace"] = ".") -> str:
    root = resolve(path)
    if not root.is_dir():
        raise ValueError(f"'{path}' isn't a folder")
    lines = []
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        depth = len(Path(current).relative_to(root).parts)
        if depth >= 3:
            dirs[:] = []
        indent = "  " * depth
        if depth:
            lines.append(f"{'  ' * (depth - 1)}{Path(current).name}/")
        lines += [f"{indent}{f}" for f in sorted(files)]
        if len(lines) > 300:
            lines.append("[... more files not shown ...]")
            break
    return "\n".join(lines) or "(empty)"


@function("Read a text file in the workspace. Lines are numbered; read part of a long file with start_line and end_line.")
def read_file(path: Annotated[str, "File, relative to the workspace"],
              start_line: Annotated[int, "First line to read (1 is the first)"] = 1,
              end_line: Annotated[int, "Last line to read (0: up to 400 lines after start_line)"] = 0) -> str:
    lines = resolve(path).read_text(encoding="utf-8").splitlines()
    start = max(1, start_line)
    end = min(len(lines), end_line if end_line > 0 else start + MAX_LINES - 1)
    numbered = "\n".join(f"{n:>5}  {lines[n - 1]}" for n in range(start, end + 1))
    more = f"\n[... {len(lines) - end} more lines]" if end < len(lines) else ""
    return (numbered or "(empty file)") + more


@function("Search the workspace's files for a regular expression. Returns file:line: text for each match.")
def search(pattern: Annotated[str, "Regular expression, e.g. def average"],
           path: Annotated[str, "Folder or file to search, relative to the workspace"] = ".") -> str:
    regex = re.compile(pattern)
    root, base = resolve(path), workspace()
    files = [root] if root.is_file() else [p for p in sorted(root.rglob("*"))
                                           if p.is_file() and not SKIP_DIRS.intersection(p.relative_to(base).parts)]
    matches = []
    for file in files:
        try:
            text = file.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if regex.search(line):
                matches.append(f"{file.relative_to(base)}:{n}: {line.strip()}")
                if len(matches) >= 100:
                    return "\n".join(matches) + "\n[... stopped at 100 matches]"
    return "\n".join(matches) or "No matches."


@function("Create a file in the workspace, or replace everything in one. Prefer edit_file to change part of a file.")
def write_file(path: Annotated[str, "File, relative to the workspace"],
               content: Annotated[str, "The file's complete new contents"]) -> str:
    target = resolve(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    existed = target.exists()
    target.write_text(content, encoding="utf-8")
    return f"{'Replaced' if existed else 'Created'} {path} ({len(content.splitlines())} lines)"


@function("Change part of a file: replace the exact text `old` (which must appear exactly once) with `new`. "
          "Include enough surrounding lines in `old` to make it unique.")
def edit_file(path: Annotated[str, "File, relative to the workspace"],
              old: Annotated[str, "Exact text to replace, copied from the file (without line numbers)"],
              new: Annotated[str, "Text to put in its place"]) -> str:
    target = resolve(path)
    text = target.read_text(encoding="utf-8")
    count = text.count(old)
    if count == 0:
        raise ValueError("`old` isn't in the file. Read the file again and copy the text exactly, without line numbers")
    if count > 1:
        raise ValueError(f"`old` appears {count} times; include more surrounding lines so it appears once")
    target.write_text(text.replace(old, new, 1), encoding="utf-8")
    return f"Edited {path}"


@function("Run a command in the workspace, e.g. `python -m pytest -q` or `git diff`. No shell: pipes, "
          "redirects and && don't work. Allowed programs: " + ", ".join(sorted(ALLOWED)) + " (git: status, diff, log, show).")
def run_command(command: Annotated[str, "The command line"]) -> str:
    args = shlex.split(command)
    if not args:
        raise ValueError("empty command")
    program = os.path.basename(args[0])
    if program not in ALLOWED:
        raise ValueError(f"'{program}' isn't allowed. Allowed: {', '.join(sorted(ALLOWED))}")
    if program == "git" and (len(args) < 2 or args[1] not in GIT_ALLOWED):
        raise ValueError(f"only git {', '.join(sorted(GIT_ALLOWED))} are allowed")
    # Installing packages changes the machine, not the workspace: that's for a person to decide
    if program in ("python", "python3") and any(m in args for m in ("pip", "ensurepip", "venv")) \
            or program in ("npm", "npx") and any(a in args for a in ("-g", "--global")):
        raise ValueError("installing packages isn't allowed; say what's missing in your reply instead")
    for arg in args[1:]:
        if os.path.isabs(arg) or ".." in Path(arg.split("=", 1)[-1]).parts:
            raise ValueError(f"'{arg}' points outside the workspace; use paths relative to it")
    if program in ("python", "python3"):
        args[0] = sys.executable   # the Python Modulus runs with
    return run(args)


def run(args) -> str:
    try:
        done = subprocess.run(args, cwd=workspace(), capture_output=True, text=True, timeout=COMMAND_TIMEOUT)
    except subprocess.TimeoutExpired:
        return f"Timed out after {COMMAND_TIMEOUT}s"
    except FileNotFoundError:
        return f"'{args[0]}' isn't installed"
    output = (done.stdout + ("\n" + done.stderr if done.stderr else "")).strip()
    return f"exit code {done.returncode}\n{clip(output)}"
