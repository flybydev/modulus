# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
File-based persistent notes memory.

Each note is stored as a Markdown file with frontmatter (name, description, type) alongside a
MEMORY.md index of one line per note. When `scope = "repo"` (the default), notes are stored in a
subfolder keyed by the repository's git common dir (or workspace path when outside git), so flow
worktrees and the origin checkout share one memory.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import re
import subprocess
import tempfile
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from modulus.core.crash import scrub_secrets
from modulus.core.resources.memory.memory import Memory

NOTE_TYPES = ("user", "feedback", "project", "reference")
INDEX_FILENAME = "MEMORY.md"
DEFAULT_MAX_INDEX_LINES = 200
DEFAULT_MAX_INDEX_CHARS = 8000

_LOCKS_GUARD = threading.Lock()
_FOLDER_LOCKS: dict[str, threading.Lock] = {}


@dataclass(frozen=True)
class Note:
    name: str
    description: str
    type: str
    content: str
    filename: str


def _folder_thread_lock(folder: Path) -> threading.Lock:
    key = str(folder.resolve())
    with _LOCKS_GUARD:
        lock = _FOLDER_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _FOLDER_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def _locked_folder(folder: Path) -> Iterator[None]:
    """Serialize writes across threads and processes sharing the same notes folder."""
    folder.mkdir(parents=True, exist_ok=True)
    tlock = _folder_thread_lock(folder)
    lock_path = folder / ".lock"
    with tlock:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".md", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", name.strip().lower()).strip("-_")
    if not slug:
        raise ValueError("Note name must contain at least one letter or digit")
    if slug == "memory":
        return "memory-note"
    return slug


def resolve_repo_key(workspace: str | Path | None = None) -> str:
    """
    Stable folder key for the active repository.

    Uses `git rev-parse --git-common-dir` so an origin checkout and any temporary flow worktree
    resolve to the same key. Falls back to the resolved workspace path outside git.
    """
    if workspace is not None:
        base = str(workspace)
    else:
        from modulus.core.resources.agent import ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE

        base = (
            ORIGIN_WORKSPACE.get()
            or WORKSPACE_OVERRIDE.get()
            or os.environ.get("MODULUS_CWD")
            or os.getcwd()
        )
    base_path = Path(base).resolve()
    canonical = base_path
    label = base_path.name
    try:
        proc = subprocess.run(
            ["git", "-C", str(base_path), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            common = Path(proc.stdout.strip())
            if not common.is_absolute():
                common = base_path / common
            canonical = common.resolve()
            label = canonical.parent.name if canonical.name == ".git" else canonical.name
    except (OSError, subprocess.SubprocessError):
        pass

    digest = hashlib.sha256(str(canonical).encode("utf-8")).hexdigest()[:12]
    safe_label = re.sub(r"[^a-z0-9_-]+", "-", (label or "project").lower()).strip("-_") or "project"
    return f"{safe_label}-{digest}"


def _format_note(note: Note) -> str:
    return (
        "---\n"
        f"name: {note.name}\n"
        f"description: {note.description}\n"
        f"type: {note.type}\n"
        "---\n\n"
        f"{note.content.rstrip()}\n"
    )


def _parse_note(path: Path) -> Note | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    if not raw.startswith("---\n"):
        return None
    end = raw.find("\n---\n", 4)
    if end == -1:
        return None
    header = raw[4:end]
    body = raw[end + 5:].lstrip("\n").rstrip()
    meta: dict[str, str] = {}
    for line in header.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        meta[key.strip().lower()] = value.strip()
    name = meta.get("name") or path.stem
    description = meta.get("description") or ""
    note_type = meta.get("type") or "project"
    return Note(name=name, description=description, type=note_type, content=body, filename=path.name)


def _index_line(note: Note) -> str:
    desc = f" — {note.description}" if note.description else ""
    return f"- [{note.name}]({note.filename}) ({note.type}){desc}"


class NotesMemory(Memory):
    """Persistent Markdown notes with frontmatter and a MEMORY.md index."""

    def __init__(
        self,
        name: str,
        path: str | Path,
        *,
        scope: str = "repo",
        max_index_lines: int = DEFAULT_MAX_INDEX_LINES,
        max_index_chars: int = DEFAULT_MAX_INDEX_CHARS,
        read_only: bool = False,
    ):
        super().__init__(name)
        self.base_path = Path(path)
        self.scope = scope
        self.max_index_lines = max_index_lines
        self.max_index_chars = max_index_chars
        self.read_only = read_only

    def folder(self, workspace: str | Path | None = None) -> Path:
        if self.scope == "repo":
            return self.base_path / resolve_repo_key(workspace)
        return self.base_path

    def _scan_notes(self, folder: Path) -> list[Note]:
        if not folder.is_dir():
            return []
        notes: list[Note] = []
        for entry in sorted(folder.glob("*.md")):
            if entry.name == INDEX_FILENAME or entry.name.startswith(".tmp-"):
                continue
            parsed = _parse_note(entry)
            if parsed is not None:
                notes.append(parsed)
        notes.sort(key=lambda n: (n.name.lower(), n.filename))
        return notes

    def _rebuild_index(self, folder: Path) -> None:
        notes = self._scan_notes(folder)
        if not notes:
            index_path = folder / INDEX_FILENAME
            if index_path.exists():
                _write_atomic(index_path, "# Memory\n")
            return
        lines = ["# Memory", ""] + [_index_line(n) for n in notes]
        _write_atomic(folder / INDEX_FILENAME, "\n".join(lines) + "\n")

    def save(
        self,
        name: str,
        description: str,
        note_type: str,
        content: str,
        *,
        workspace: str | Path | None = None,
    ) -> Note:
        if self.read_only:
            raise ValueError(f"Memory '{self.name}' is read-only")
        clean_name = scrub_secrets(" ".join(name.split()))
        clean_desc = scrub_secrets(" ".join(description.split()))
        clean_type = note_type.strip().lower()
        clean_content = scrub_secrets(content.strip())
        if not clean_name:
            raise ValueError("Note name is required")
        if not clean_desc:
            raise ValueError("Note description is required")
        if clean_type not in NOTE_TYPES:
            raise ValueError(f"Note type must be one of {', '.join(NOTE_TYPES)} (got {note_type!r})")
        if not clean_content:
            raise ValueError("Note content is required")

        slug = _slugify(clean_name)
        filename = f"{slug}.md"
        note = Note(
            name=clean_name,
            description=clean_desc,
            type=clean_type,
            content=clean_content,
            filename=filename,
        )
        folder = self.folder(workspace)
        with _locked_folder(folder):
            _write_atomic(folder / filename, _format_note(note))
            self._rebuild_index(folder)
        return note

    def read(self, name: str, *, workspace: str | Path | None = None) -> Note | None:
        folder = self.folder(workspace)
        if not folder.is_dir():
            return None
        try:
            slug = _slugify(name)
        except ValueError:
            return None
        direct = folder / f"{slug}.md"
        if direct.is_file():
            return _parse_note(direct)
        target = name.strip().lower()
        for note in self._scan_notes(folder):
            if note.name.lower() == target:
                return note
        return None

    def delete(self, name: str, *, workspace: str | Path | None = None) -> bool:
        if self.read_only:
            raise ValueError(f"Memory '{self.name}' is read-only")
        folder = self.folder(workspace)
        if not folder.is_dir():
            return False
        with _locked_folder(folder):
            target_path: Path | None = None
            try:
                slug = _slugify(name)
                candidate = folder / f"{slug}.md"
                if candidate.is_file():
                    target_path = candidate
            except ValueError:
                pass
            if target_path is None:
                lower = name.strip().lower()
                for note in self._scan_notes(folder):
                    if note.name.lower() == lower:
                        target_path = folder / note.filename
                        break
            if target_path is None or not target_path.is_file():
                return False
            target_path.unlink()
            self._rebuild_index(folder)
            return True

    def list_notes(self, *, workspace: str | Path | None = None) -> list[Note]:
        return self._scan_notes(self.folder(workspace))

    def render_index(self, *, workspace: str | Path | None = None) -> tuple[str, int, bool]:
        """Return (index_text, total_notes, truncated) capped by max_index_lines and max_index_chars."""
        notes = self.list_notes(workspace=workspace)
        total = len(notes)
        if total == 0:
            return "", 0, False
        kept: list[str] = []
        used_chars = 0
        truncated = False
        for note in notes:
            line = _index_line(note)
            if len(kept) >= self.max_index_lines or (kept and used_chars + len(line) + 1 > self.max_index_chars):
                truncated = True
                break
            if not kept and len(line) > self.max_index_chars:
                kept.append(line[:self.max_index_chars])
                truncated = True
                break
            kept.append(line)
            used_chars += len(line) + 1
        if truncated:
            omitted = total - len(kept)
            kept.append(f"... ({omitted} more note{'s' if omitted != 1 else ''} truncated; use read_note to inspect)")
        return "\n".join(kept), total, truncated

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": "notes",
            "scope": self.scope,
            "path": str(self.folder()),
            "count": len(self.list_notes()),
        }
