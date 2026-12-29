# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Crash log recording and inspection.

Uncaught exceptions in the CLI or background threads are written as JSON files
under ``.modulus/crashes/`` (with secrets scrubbed) so later runs can inspect
and evaluate what went wrong.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import platform
import re
import sys
import threading
import traceback
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from modulus.core.project import PROJECT_FILE, home

CRASHES_SUBDIR = Path(".modulus") / "crashes"
MAX_CRASHES = 20

# Common API key / bearer token shapes to redact before writing to disk
_SECRET_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bAIza[A-Za-z0-9_\-]{20,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\btvly-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{16,}\b"),
    re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9_\-\.]{16,}"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret|password)\s*[=:]\s*['\"]?)([^\s'\",;]{8,})"),
]
_SECRET_ENV_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD")


# Keys this process uses whose shape says nothing (a connection's, see core/connections.py): value -> name
_registered: dict[str, str] = {}
# A shorter one is more likely a setting (`eu`, `true`), and taking it out would hit other words
SHORTEST_SECRET = 8


def register_secret(name: str, value: str) -> None:
    """Have scrub_secrets take out this value from now on, wherever it stands, unless it's short."""
    if len(value.strip()) >= SHORTEST_SECRET:
        _registered[value.strip()] = name


def scrub_secrets(text: str) -> str:
    """Redact API keys, tokens, and secret env values from crash text."""
    if not text:
        return text
    out = text
    for value, name in list(_registered.items()):
        out = out.replace(value, f"<redacted:{name}>")
    for name, value in os.environ.items():
        if len(value) >= SHORTEST_SECRET and any(m in name.upper() for m in _SECRET_ENV_MARKERS):
            if value in out:
                out = out.replace(value, f"<redacted:{name}>")
    for pattern in _SECRET_PATTERNS[:6]:
        out = pattern.sub("<redacted>", out)
    out = _SECRET_PATTERNS[6].sub(r"\1<redacted>", out)
    out = _SECRET_PATTERNS[7].sub(r"\1<redacted>", out)
    return out


def scrub_value(value: Any) -> Any:
    """Recursively scrub secrets from strings inside nested dicts, lists, and tuples."""
    if isinstance(value, str):
        return scrub_secrets(value)
    if isinstance(value, dict):
        return {k: scrub_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub_value(v) for v in value]
    if isinstance(value, tuple):
        return tuple(scrub_value(v) for v in value)
    return value


def crashes_dir(project_root: Path | None = None) -> Path:
    """Where crash logs are stored for this project (or the home project as fallback)."""
    if project_root is not None:
        return Path(project_root) / CRASHES_SUBDIR
    cwd = Path.cwd()
    if (cwd / PROJECT_FILE).is_file() or (cwd / ".modulus").is_dir():
        return cwd / CRASHES_SUBDIR
    return home() / CRASHES_SUBDIR


def modulus_version() -> str:
    """The installed version: the distribution is flyby-modulus on PyPI."""
    for name in ("flyby-modulus", "modulus"):
        try:
            return importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            continue
    return "unknown"


_modulus_version = modulus_version


def _prune(directory: Path) -> None:
    files = sorted(directory.glob("*.json"))
    for old in files[:-MAX_CRASHES]:
        try:
            old.unlink()
        except OSError:
            pass


def record_crash(
    exc_type: type[BaseException],
    exc_value: BaseException,
    exc_tb: Any,
    *,
    project_root: Path | None = None,
    thread_name: str | None = None,
    command: list[str] | None = None,
) -> Path | None:
    """Write a crash log JSON file and return its path, or None if writing fails."""
    try:
        directory = crashes_dir(project_root)
        directory.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
        now = datetime.now(UTC)
        # Crash logs are sorted by name, also those of one second
        crash_id = f"{now.strftime('%Y-%m-%dT%H-%M-%S.%fZ')}-{uuid.uuid4().hex[:8]}"
        tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        cmd = list(sys.argv) if command is None else list(command)
        entry = {
            "id": crash_id,
            "timestamp": now.isoformat(),
            "command": [scrub_secrets(arg) for arg in cmd],
            "cwd": os.environ.get("MODULUS_CWD") or str(Path.cwd()),
            "project": str(Path(project_root) if project_root is not None else Path.cwd()),
            "version": _modulus_version(),
            "python": platform.python_version(),
            "platform": platform.platform(),
            "thread": thread_name or threading.current_thread().name,
            "exception_type": exc_type.__name__,
            "exception_message": scrub_secrets(str(exc_value)),
            "traceback": scrub_secrets(tb_text),
        }
        path = directory / f"{crash_id}.json"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(entry, indent=2))
        _prune(directory)
        return path
    except Exception:
        return None


def list_crashes(
    project_root: Path | None = None,
    *,
    limit: int = 10,
    cwd: str | None = None,
) -> list[dict[str, Any]]:
    """Return recent crash logs, newest first. Optionally filter by workspace cwd."""
    directory = crashes_dir(project_root)
    if not directory.is_dir():
        return []
    results: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json"), reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if cwd and data.get("cwd") != cwd:
            continue
        data["path"] = str(path)
        results.append(data)
        if len(results) >= limit:
            break
    return results


def latest_crash(
    project_root: Path | None = None,
    *,
    cwd: str | None = None,
) -> dict[str, Any] | None:
    """Return the most recent crash log, or None if there are none."""
    items = list_crashes(project_root, limit=1, cwd=cwd)
    return items[0] if items else None


def read_crash(
    crash_id: str = "",
    project_root: Path | None = None,
    *,
    cwd: str | None = None,
) -> dict[str, Any] | None:
    """Read a crash log by id (or prefix), or the latest crash when crash_id is empty/'latest'."""
    if not crash_id or crash_id == "latest":
        return latest_crash(project_root, cwd=cwd)
    directory = crashes_dir(project_root)
    if not directory.is_dir():
        return None
    for path in sorted(directory.glob("*.json"), reverse=True):
        if path.stem == crash_id or path.stem.startswith(crash_id):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                data["path"] = str(path)
                return data
            except (OSError, json.JSONDecodeError):
                return None
    return None


_installed = False


def install_crash_handlers() -> None:
    """Record uncaught exceptions in background threads as crash logs."""
    global _installed
    if _installed:
        return
    _installed = True
    prev_thread_hook = threading.excepthook

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is not SystemExit and args.exc_type is not KeyboardInterrupt and args.exc_value is not None:
            thread_name = args.thread.name if args.thread else "unknown"
            path = record_crash(args.exc_type, args.exc_value, args.exc_traceback, thread_name=thread_name)
            if path is not None:
                print(f"[modulus] crash log saved to {path}", file=sys.stderr)
        prev_thread_hook(args)

    threading.excepthook = _thread_hook
