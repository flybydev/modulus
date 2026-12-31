# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The linters and type checkers a repository has set up: finding them, running them on the files that changed, and
reading what they found.
"""

import contextvars
import json
import os
import re
import shlex
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from code_tools.processes import run_process
from code_tools.state import _static_results, _tree_state, _var_raw, workspace
from code_tools.stopping import _progress, _stopping
from modulus.core.text import clip_middle

ESLINT_CONFIGS = (
    "eslint.config.js", "eslint.config.mjs", "eslint.config.cjs",
    ".eslintrc", ".eslintrc.js", ".eslintrc.cjs", ".eslintrc.json", ".eslintrc.yml", ".eslintrc.yaml",
)

# How long a static check may take (seconds), and how long when it's tried again: a busy machine can be the reason
CHECK_SECONDS = (120, 300)

# Static-check finding patterns: normalized as "path | rule code | message" (no line numbers)
_CHECK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # ruff: path/to/file.py:12:5: F401 [*] `os` imported but unused
    ("ruff", re.compile(r"^([^:\s][^:]*):(\d+):(\d+):\s+([A-Z]+\d+)\s+(.*)$")),
    # pyright output:   /path/file.py:12:5 - error: Message (reportGeneralTypeIssues)
    ("pyright", re.compile(r"^\s*([^:\s][^:]*):(\d+):(\d+)\s+-\s+(?:error|warning):\s+(.*?)(?:\s+\(([^)]+)\))?$")),
    # mypy: path/file.py:12: error: Message  [code]
    ("mypy", re.compile(r"^([^:\s][^:]*):(\d+)(?::\d+)?:\s+(?:error|warning):\s+(.*?)(?:\s+\[([^\]]+)\])?$")),
    # tsc: src/app.ts(12,5): error TS2322: Message
    ("tsc", re.compile(r"^([^(]+)\(\d+,\d+\):\s+(?:error|warning)\s+(TS\d+):\s+(.*)$")),
    # eslint: src/app.js:12:5: Message (rule-name)
    ("eslint", re.compile(r"^([^:\s][^:]*):(\d+):(\d+):\s+(.*?)\s+\(([^)]+)\)\s*$")),
)


def _find_tool(name: str) -> str | None:
    """Find an executable in the workspace's virtualenv (or origin worktree's), then on PATH."""
    from modulus.core.resources.agent import ORIGIN_WORKSPACE
    root = workspace()
    roots = [root]
    origin = ORIGIN_WORKSPACE.get()
    if origin:
        origin_path = Path(origin)
        if origin_path != root:
            roots.append(origin_path)
    for base in roots:
        for candidate in (base / ".venv/bin" / name, base / "venv/bin" / name):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return shlex.quote(str(candidate))
    return name if shutil.which(name) else None


def _venv_python(tool: str) -> str | None:
    """The Python next to a tool found in a virtualenv (.venv/bin/pyright -> .venv/bin/python), or None."""
    path = Path(shlex.split(tool)[0]) if tool else None
    if path is None or not path.is_absolute():
        return None
    python = path.parent / "python"
    return str(python) if python.is_file() and os.access(python, os.X_OK) else None


def _parse_configured_checks(raw) -> list[str] | None:
    """Parse CHECK_COMMANDS (list or string) into a list of commands, or None if unset."""
    if raw is None:
        return None
    if isinstance(raw, list):
        items = [str(c).strip() for c in raw if str(c).strip()]
        return items if items else None
    text = str(raw).strip()
    if not text:
        return None
    if text.lower() in ("off", "none"):
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(c).strip() for c in parsed if str(c).strip()]
        except ValueError:
            pass
    return [c.strip() for c in re.split(r"[;\n]+", text) if c.strip()]


def _command_available(command: str) -> tuple[bool, str]:
    """Check whether the executable for a configured static-check command is available."""
    try:
        parts = shlex.split(command)
    except ValueError:
        return False, command
    if not parts:
        return False, command
    exe = parts[0]
    root = workspace()
    if "/" in exe:
        p = Path(exe) if Path(exe).is_absolute() else (root / exe)
        return (p.is_file() and os.access(p, os.X_OK)), exe
    if _find_tool(exe) is not None:
        return True, exe
    return False, exe


def check_commands() -> tuple[list[str], list[str]]:
    """
    Static-check commands for the workspace and any notes about skipped missing tools.
    Uses CODE_CHECK_COMMANDS / CHECK_COMMANDS when set, else detects from project config files.
    """
    env_val = os.environ.get("CODE_CHECK_COMMANDS")
    configured = _parse_configured_checks(env_val if env_val is not None else _var_raw("CHECK_COMMANDS"))
    notes: list[str] = []
    if configured is not None:
        commands: list[str] = []
        for cmd in configured:
            ok, exe = _command_available(cmd)
            if ok:
                commands.append(cmd)
            else:
                notes.append(f"{exe} not installed (skipped)")
        return commands, notes

    root = workspace()
    pyproject = ""
    if (root / "pyproject.toml").is_file():
        try:
            pyproject = (root / "pyproject.toml").read_text(encoding="utf-8", errors="replace")
        except OSError:
            pyproject = ""

    commands = []
    if (root / "ruff.toml").is_file() or (root / ".ruff.toml").is_file() or "[tool.ruff]" in pyproject:
        tool = _find_tool("ruff")
        if tool:
            commands.append(f"{tool} check")
        else:
            notes.append("ruff not installed (skipped)")

    if (root / "pyrightconfig.json").is_file() or "[tool.pyright]" in pyproject:
        tool = _find_tool("pyright")
        if tool:
            # Told which Python to read packages from: run in a copy of the tree (the merge's re-check), it finds no
            # virtualenv of its own, and every third-party import reads as unresolved
            python = _venv_python(tool)
            commands.append(f"{tool} --pythonpath {shlex.quote(python)}" if python else tool)
        else:
            notes.append("pyright not installed (skipped)")

    if "[tool.mypy]" in pyproject or (root / "mypy.ini").is_file() or (root / ".mypy.ini").is_file():
        tool = _find_tool("mypy")
        if tool:
            commands.append(tool)
        else:
            notes.append("mypy not installed (skipped)")

    if (root / "tsconfig.json").is_file():
        if shutil.which("npx") and ((root / "node_modules/.bin/tsc").is_file() or shutil.which("tsc")):
            commands.append("npx tsc --noEmit")
        else:
            notes.append("tsc not installed (skipped)")

    if any((root / cfg).is_file() for cfg in ESLINT_CONFIGS):
        if shutil.which("npx") and ((root / "node_modules/.bin/eslint").is_file() or shutil.which("eslint")):
            commands.append("npx eslint")
        else:
            notes.append("eslint not installed (skipped)")

    return commands, notes


def _normalize_check_path(raw_path: str) -> str:
    root = workspace()
    p = raw_path.strip()
    if p.startswith("./"):
        p = p[2:]
    try:
        path_obj = Path(p)
        if path_obj.is_absolute():
            p = path_obj.resolve().relative_to(root).as_posix()
    except ValueError:
        pass
    return p


def _parse_check_findings(output: str) -> list[str]:
    """
    Extract static-check findings normalized as 'path | rule code | message' without line numbers, nor the workspace's
    own path in the message: the same finding reads the same in a copy of the tree.
    """
    findings: list[str] = []
    here = f"{workspace()}/"
    for line in output.splitlines():
        for kind, pat in _CHECK_PATTERNS:
            m = pat.match(line)
            if not m:
                continue
            if kind == "ruff":
                path, _, _, code, msg = m.groups()
            elif kind == "pyright":
                path, _, _, msg, code = m.groups()
                code = code or "pyright"
            elif kind == "mypy":
                path, _, msg, code = m.groups()
                code = code or "mypy"
            elif kind == "tsc":
                path, code, msg = m.groups()
            else:  # eslint
                path, _, _, msg, code = m.groups()
            findings.append(f"{_normalize_check_path(path)} | {code.strip()} | {msg.strip().replace(here, '')}")
            break
    return findings


def _check_tool_kind(command: str) -> str:
    """Identify a known tool from a command string, or 'custom'."""
    try:
        parts = shlex.split(command)
    except ValueError:
        return "custom"
    if not parts:
        return "custom"
    head = Path(parts[0]).name
    if head == "npx" and len(parts) >= 2:
        head = parts[1]
    if head in ("ruff", "pyright", "mypy", "tsc", "eslint"):
        return head
    return "custom"


def _command_for_files(command: str, changed_files: list[str] | None) -> str | None:
    """
    Append relevant changed file paths to a static-check command when it accepts them.
    Returns None if no changed files apply to this tool (so it can be skipped).
    """
    if changed_files is None:
        return command
    root = workspace()
    existing = [f for f in changed_files if (root / f).is_file()]
    if not existing:
        return None
    kind = _check_tool_kind(command)
    if kind == "tsc":
        ts_files = [f for f in existing if Path(f).suffix.lower() in {".ts", ".tsx", ".mts", ".cts"} or f == "tsconfig.json"]
        return command if ts_files else None
    if kind in ("ruff", "pyright", "mypy"):
        targets = [f for f in existing if Path(f).suffix.lower() in {".py", ".pyi"}]
    elif kind == "eslint":
        targets = [f for f in existing if Path(f).suffix.lower() in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}]
    else:
        targets = existing
    if not targets:
        return None
    return f"{command} {' '.join(shlex.quote(f) for f in targets)}"


def _run_check(command: str, folder: Path, stop) -> tuple[int, str]:
    """
    Run a static check: its exit code and output. Raises TimeoutError, with what to say after the check's name, when it
    doesn't finish the second time either: that tells nothing about the files.
    """
    for seconds in CHECK_SECONDS:
        try:
            return run_process(command, folder, seconds, stop)
        except TimeoutError:
            continue
    raise TimeoutError(f"didn't finish in {CHECK_SECONDS[0]}s, nor in {CHECK_SECONDS[-1]}s when tried again")


def _run_one_static_check(base_cmd: str, cmd: str, root: Path, stop, report) -> tuple[str, list[str], str, str]:
    """The command, its findings, its output, and why it came to no result ("" when it did)."""
    if report is not None:
        report(f"running static check: {cmd}")
    try:
        code, out = _run_check(cmd, root, stop)
    except TimeoutError as exc:
        return cmd, [], f"$ {cmd}\n{exc}", f"{base_cmd} {exc}"
    parsed = _parse_check_findings(out)
    if code != 0 and not parsed:
        parsed = [f"{base_cmd} | exit-{code} | failed (exit code {code})"]
    formatted = f"$ {cmd}\n{out.strip()}" if out.strip() else ""
    return cmd, parsed, formatted, ""


def _static_check_mutates(cmd: str) -> bool:
    tokens = shlex.split(cmd)
    return any(t in ("--fix", "--write", "-w", "format", "fmt") or t.startswith("--fix=") for t in tokens)


def _run_static_checks(changed_files: list[str] | None = None) -> dict:
    """
    Run configured or detected static checks in parallel (when read-only) and cache per tree state. A check that ran out
    of time is in `unfinished`, not among the findings: those are compared with the ones from before the change, where a
    second one that ran out of time would make it pass.
    """
    commands, notes = check_commands()
    if not commands:
        return {"commands": [], "findings": [], "unfinished": [], "output": "", "notes": notes}
    root = workspace()
    state = _tree_state()
    files_key = tuple(sorted(changed_files)) if changed_files is not None else None
    cache_key = (root, state, files_key)
    if state and cache_key in _static_results:
        return _static_results[cache_key]
    jobs: list[tuple[str, str]] = []
    for base_cmd in commands:
        cmd = _command_for_files(base_cmd, changed_files)
        if cmd is not None:
            jobs.append((base_cmd, cmd))
    report = _progress()
    stop = _stopping()
    if len(jobs) > 1 and not any(_static_check_mutates(cmd) for _, cmd in jobs):
        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            futures = [
                pool.submit(contextvars.copy_context().run, _run_one_static_check, base, cmd, root, stop, report)
                for base, cmd in jobs
            ]
            outcomes = [f.result() for f in futures]
    else:
        outcomes = [_run_one_static_check(base, cmd, root, stop, report) for base, cmd in jobs]
    ran = [cmd for cmd, _, _, _ in outcomes]
    findings = [f for _, parsed, _, _ in outcomes for f in parsed]
    outputs = [out for _, _, out, _ in outcomes if out]
    unfinished = [why for _, _, _, why in outcomes if why]
    result = {
        "commands": ran,
        "findings": findings,
        "unfinished": unfinished,
        "output": clip_middle("\n\n".join(outputs), 6000) if outputs else "",
        "notes": notes,
    }
    if state and not unfinished and _tree_state() == state:
        _static_results[cache_key] = result
    return result
