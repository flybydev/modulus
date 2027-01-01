# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Code snapshots for /undo and /rewind: the original contents of each file a request changes.

Snapshots live in the origin checkout (`ORIGIN_WORKSPACE` when the request runs in a temporary worktree), not
in the worktree, so they outlive it. Each request gets a folder `.modulus/rewind/<session>/<task>/<request time>/`
with a manifest and the original contents of every file it changed or created, named relative to the repository
root. Restoring "since T" puts back, in the origin, every file changed by a request of the same session and task
that started at or after T, one file at a time, and only files a request touched. Other tasks' requests are never
read. A file whose contents differ from what modulus last wrote is left alone unless the person agrees to
overwrite it. Git history is never rewritten.

A file changed outside the workspace is recorded under its absolute path, so it's put back the same way. Git can't
undo it and a merge doesn't carry it, so it also gets a backup in the home project's state (back_up), and the
request's list of such files (outside_changes) goes into the answer and the review.
"""

import base64
import contextlib
import errno
import hashlib
import json
import os
import shutil
import threading
import time
from collections.abc import Iterator
from pathlib import Path

from code_tools.approvals.secret_names import SENSITIVE
from code_tools.state import is_git, run_program, workspace
from modulus.core.git.run import git, git_bytes
from modulus.core.resources.human import NoOneToAsk
from modulus.core.resources.human import ask_user as ask_person

KEEP_REQUESTS = 50
MAX_FILE_BYTES = 5_000_000
MAX_TOTAL_BYTES = 200_000_000
# A task's newest request may still be running in another session while it was changed within this many seconds
MAY_RUN_SECONDS = 24 * 3600
# Beyond this many files a shell command isn't scanned for changes (too slow to compare)
MAX_SCANNED = 5000
NOTHING_CHANGED = "The request didn't change any files."
# Backups kept of each file changed outside the workspace
KEEP_BACKUPS = 10
OUTSIDE_DIFF_CHARS = 20_000

# The running request's folder, by the store it belongs to (one per session and task)
_current: dict[Path, Path] = {}
# The session whose request is running in each workspace
_sessions: dict[Path, str] = {}
# The agent's own checkpoints in the running request (see checkpoint), by name, and when the request started
_checkpoints: dict[Path, dict[str, float]] = {}
_started: dict[Path, float] = {}
# The session of the last request in each origin checkout: a helper's own worktree isn't in _sessions
_origin_sessions: dict[Path, str] = {}
_listing = threading.Lock()


def _origin() -> Path:
    """The checkout the person works in: where snapshots are kept and files are put back."""
    from modulus.core.resources.agent import ORIGIN_WORKSPACE
    return Path(ORIGIN_WORKSPACE.get() or workspace()).resolve()


def _safe(session: str | None) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in (session or "")) or "default"


def _store(session: str | None = None) -> Path:
    """The folder for one session and task. The chat's session and task win, since several tasks of one
    session run at once; `session` (or the one a request began with) is for callers outside a chat."""
    from modulus.core.sessions.bus import current_conversation, current_session_context
    ctx = current_session_context()
    if ctx:
        key = f"{_safe(current_conversation())}/{ctx.get('task_id') or 0}"
    else:
        key = f"{_safe(session or _sessions.get(workspace()))}/0"
    return _origin() / ".modulus" / "rewind" / key


def file_hash(file: Path) -> str | None:
    try:
        return hashlib.sha256(file.read_bytes()).hexdigest()
    except OSError:
        return None


def _manifest(folder: Path) -> dict:
    try:
        return json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"files": {}}


def _save(folder: Path, data: dict) -> None:
    (folder / "manifest.json").write_text(json.dumps(data), encoding="utf-8")


def _hide_from_git(root: Path) -> None:
    """Keep the snapshots out of `git status` (and so out of the checks), without touching the project's .gitignore."""
    if not is_git():
        return
    code, out = run_program(["git", "rev-parse", "--git-path", "info/exclude"], 10)
    if code != 0 or not out.strip():
        return
    path = root / out.strip()
    try:
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        if ".modulus/" not in text.splitlines():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text + ("" if text.endswith("\n") or not text else "\n") + ".modulus/\n", encoding="utf-8")
    except OSError:
        pass


def _make_folder(folder: Path) -> None:
    """Create a request's folder, also when another session's pruning removes its still empty parent meanwhile."""
    for _ in range(10):
        with contextlib.suppress(FileNotFoundError, FileExistsError):
            folder.mkdir(parents=True, exist_ok=True)
            return
    folder.mkdir(parents=True, exist_ok=True)


def begin_request(at: float, session: str | None = None) -> None:
    """A new request of `session` starts: later changes are recorded under it, and its old requests are pruned."""
    root = workspace()
    _hide_from_git(root)
    _sessions[root] = _origin_sessions[_origin()] = _safe(session)
    folder = _store() / f"{at:020.6f}"
    _make_folder(folder)
    _save(folder, {"at": at, "files": {}})
    _current[_store()] = folder
    _checkpoints[_store()] = {}
    _started[_store()] = at
    (_store() / OUTSIDE).unlink(missing_ok=True)
    prune()


def _open(at: float, label: str = "") -> None:
    """Record later changes in a new folder starting at `at` (a checkpoint inside the running request)."""
    folder = _store() / f"{at:020.6f}"
    _make_folder(folder)
    _save(folder, {"at": at, "files": {}, **({"checkpoint": label} if label else {})})
    _current[_store()] = folder


def checkpoint(label: str) -> float:
    """
    Mark a point in the running request that the agent can go back to: changes after it are recorded in their
    own folder, so undo_to restores just those, and the person's /undo of the whole request still covers them all.
    """
    store = _store()
    newest = max((_manifest(f).get("at", 0) for f in _folders()), default=0.0)
    at = max(time.time(), newest + 0.000001)
    _open(at, label)
    _checkpoints.setdefault(store, {})[label] = at
    return at


def undo_to(label: str = "") -> str:
    """
    Put back, in the agent's own workspace, every file changed since checkpoint `label` (or since the request
    started), then keep recording from that point. Returns what was done, or why nothing was.
    """
    store = _store()
    if label:
        since = _checkpoints.get(store, {}).get(label)
        if since is None:
            known = ", ".join(sorted(_checkpoints.get(store, {}))) or "none yet"
            return f"no checkpoint named {label!r} (checkpoints in this request: {known})"
    else:
        since = _started.get(store)
        if since is None:
            return "No request is running, so there's nothing to undo."
    done = restore(since, into=workspace())
    _open(since, label)
    # Later checkpoints are gone with the changes after them
    _checkpoints[store] = {name: at for name, at in _checkpoints.get(store, {}).items() if at <= since}
    if label:
        _checkpoints[store][label] = since
    return done if done and done != NOTHING_CHANGED else "No files changed since then."


def _folders(session: str | None = None) -> list[Path]:
    store = _store(session)
    return sorted(p for p in store.iterdir() if p.is_dir()) if store.is_dir() else []


@contextlib.contextmanager
def _unless_gone(path: Path) -> Iterator[None]:
    """Pass over `path` when another session removed it since it was listed. The running request's must be there."""
    try:
        yield
    except FileNotFoundError:
        running = _current.get(_store())
        if running is not None and (path == running or running in path.parents or path in running.parents):
            raise


def _folders_in(folder: Path) -> list[Path]:
    with _unless_gone(folder):
        return [p for p in folder.iterdir() if p.is_dir()]
    return []


def _size(folder: Path) -> int:
    size = 0
    with _unless_gone(folder):
        for file in folder.iterdir():
            with _unless_gone(file):
                size += file.stat().st_size if file.is_file() else 0
    return size


def _changed_at(folder: Path) -> float:
    """When something in a request's folder was last written: its manifest is at each write, its copies as they're made."""
    latest = 0.0
    with _unless_gone(folder):
        latest = folder.stat().st_mtime
        for file in folder.iterdir():
            with _unless_gone(file):
                latest = max(latest, file.stat().st_mtime)
    return latest


def remove_empty(folder: Path) -> None:
    with _unless_gone(folder):
        if any(folder.iterdir()):
            return
        try:
            folder.rmdir()
        except OSError as e:
            # Another session has just created its request in it
            if e.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise


def prune() -> None:
    """Keep the last KEEP_REQUESTS requests, and drop the oldest while over the size cap."""
    folders = _folders()
    current = _current.get(_store())
    while len(folders) > KEEP_REQUESTS:
        shutil.rmtree(folders.pop(0), ignore_errors=True)
    if current is not None and current not in folders:
        _current.pop(_store(), None)
    _prune_tree()


def _newest_request(folders: list[Path]) -> list[Path]:
    """The folders of a task's newest request, its checkpoints' included. One whose manifest can't be read (another
    session may be writing it) may be a checkpoint's, so the request's first folder is looked for before it."""
    for i in range(len(folders) - 1, -1, -1):
        manifest = _manifest(folders[i])
        if "at" in manifest and "checkpoint" not in manifest:
            return folders[i:]
    return folders


def _prune_tree() -> None:
    """Hold the whole store to the size cap, oldest request first across every session and task, and drop
    folders of the older layouts (a request folder directly under the store or under a session). A task's newest
    request stays, also over the cap, while it may still be running: in this process whatever its age, in another
    session when something in it was changed within MAY_RUN_SECONDS."""
    base = _origin() / ".modulus" / "rewind"
    if not base.is_dir():
        return
    spared = set(_current.values())
    requests: list[Path] = []
    for first in _folders_in(base):
        if (first / "manifest.json").exists():
            shutil.rmtree(first, ignore_errors=True)
            continue
        for second in _folders_in(first):
            if (second / "manifest.json").exists():
                shutil.rmtree(second, ignore_errors=True)
                continue
            folders = sorted(_folders_in(second))
            newest = _newest_request(folders)
            if second in _current or any(time.time() - _changed_at(f) < MAY_RUN_SECONDS for f in newest):
                spared.update(newest)
            requests.extend(folders)
    requests.sort(key=lambda p: p.name)
    total = sum(_size(f) for f in requests)
    while len(requests) > 1 and total > MAX_TOTAL_BYTES:
        oldest = requests.pop(0)
        if oldest in spared:
            continue
        total -= _size(oldest)
        shutil.rmtree(oldest, ignore_errors=True)
    for first in _folders_in(base):
        for second in _folders_in(first):
            remove_empty(second)
        remove_empty(first)


def _name(file: Path) -> str:
    """How the manifest names a file: relative to the workspace, or its whole path outside it."""
    root = workspace()
    return file.relative_to(root).as_posix() if root in file.parents else file.as_posix()


# The files the running request changed outside the workspace, in its session and task's folder:
# path -> {"backup": path or null for a file it created, "later": backups of what someone else wrote since, "wrote": hash}
OUTSIDE = "outside.json"


def _outside_file() -> Path:
    from modulus.core.sessions.bus import current_session_context
    if current_session_context() or workspace() in _sessions:
        return _store() / OUTSIDE
    return _store(_origin_sessions.get(_origin())) / OUTSIDE


def _outside() -> dict[str, dict]:
    try:
        return json.loads(_outside_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def back_up(file: Path) -> Path | None:
    """
    Before a write outside the workspace: keep the file as it is now in the home project's state, and return where
    (None: there's no file yet). A request that writes a file again keeps its first backup, the file as it was
    before the request, unless someone else changed it in between.
    """
    from modulus.core.project import home
    if not file.is_file():
        return None
    listed = _outside().get(file.as_posix())
    if listed and listed.get("wrote") == file_hash(file):
        latest = [listed["backup"], *listed["later"]][-1]
        if latest is None:
            return None
        if Path(latest).is_file():
            return Path(latest)
    kept = home() / ".modulus" / "backups"
    if SENSITIVE.search(file.as_posix()):
        kept /= ".secrets"    # so the copy still counts as a secret file, away from the folder that says it is
    folder = kept / f"{hashlib.sha256(file.as_posix().encode()).hexdigest()[:12]}-{file.name}"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    now = time.time_ns()
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now // 10**9))
    backup = folder / f"{stamp}-{now % 10**9:09d}-{file.name}"
    with os.fdopen(os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(file.read_bytes())
    for old in sorted(folder.iterdir())[:-KEEP_BACKUPS]:
        old.unlink(missing_ok=True)
    return backup


def note_outside(file: Path, backup: Path | None) -> None:
    """After a write outside the workspace: list it for the request's answer and review."""
    at = _outside_file()
    if not at.parent.is_dir():    # no request is running
        return
    with _listing:
        listed = _outside()
        kept = str(backup) if backup else None
        entry = listed.setdefault(file.as_posix(), {"backup": kept, "later": []})
        if kept and kept not in (entry["backup"], *entry["later"]):
            entry["later"].append(kept)
        entry["wrote"] = file_hash(file)
        at.write_text(json.dumps(listed), encoding="utf-8")


def outside_changes() -> list[tuple[Path, Path | None]]:
    """The files this request changed outside the workspace and hasn't put back, each with its backup (None: new)."""
    found = []
    for name, entry in sorted(_outside().items()):
        file, backup = Path(name), Path(entry["backup"]) if entry["backup"] else None
        if file_hash(file) != (file_hash(backup) if backup else None):
            found.append((file, backup))
    return found


def outside_note() -> str:
    """What an answer says about them, or "" when there are none."""
    changed = outside_changes()
    if not changed:
        return ""
    listed = _outside()
    lines = []
    for file, backup in changed:
        later = listed[file.as_posix()]["later"]
        since = f"; as someone else left it since: {', '.join(later)}" if later else ""
        lines.append(f"- {file} ({f'as it was: {backup}' if backup else 'new file'}{since})")
    return "Changed outside the workspace, at once (not part of the branch, its diff or its merge):\n" + "\n".join(lines)


def outside_diff() -> str:
    """The changes outside the workspace for the reviewer, whose git diff doesn't have them. Secret files are only named."""
    import difflib
    parts = []
    for file, backup in outside_changes():
        if SENSITIVE.search(file.as_posix()):
            parts.append(f"(changed: {file}, which may hold secrets, so it isn't shown)")
            continue
        old, new = ([] if f is None or not f.is_file() else f.read_text(encoding="utf-8", errors="replace").splitlines()
                    for f in (backup, file))
        parts.append("\n".join(difflib.unified_diff(old, new, f"{file} (before)", f"{file} (now)", lineterm="")))
    text = "\n".join(parts)
    return text if len(text) <= OUTSIDE_DIFF_CHARS else text[:OUTSIDE_DIFF_CHARS] + "\n[... cut]"


def _blob(folder: Path, rel: str) -> Path:
    return folder / hashlib.sha256(rel.encode()).hexdigest()


def record(file: Path, original: bytes | None = None, known: bool = False) -> None:
    """Before a write: keep the file's current contents (or its absence) under the running request."""
    folder = _current.get(_store())
    if folder is None or not folder.is_dir():
        return
    rel = _name(file)
    data = _manifest(folder)
    if rel in data["files"]:
        return
    if not known:
        try:
            original = file.read_bytes() if file.is_file() else None
        except OSError:
            original = None
    entry: dict = {"existed": original is not None}
    if original is not None:
        if len(original) > MAX_FILE_BYTES:
            entry["skipped"] = True
        else:
            _blob(folder, rel).write_bytes(original)
    data["files"][rel] = entry
    _save(folder, data)


def wrote(file: Path) -> None:
    """After a write: remember what modulus left in the file, to notice later changes made elsewhere."""
    folder = _current.get(_store())
    if folder is None or not folder.is_dir():
        return
    rel = _name(file)
    data = _manifest(folder)
    if rel in data["files"]:
        data["files"][rel]["wrote"] = file_hash(file)
        _save(folder, data)


def _kept(update: str) -> Path:
    return _origin() / ".modulus" / "rewind" / f"update-{update}.json"


def keep(update: str, names: list[str]) -> None:
    """
    Before the branch update `update`: save what is recorded now, with the contents of the files `names`, for give_back.
    On disk, since a later process may be the one to put the update back.
    """
    folders = {str(folder): {f.name: base64.b64encode(f.read_bytes()).decode() for f in
                             (folder / "manifest.json", *(_blob(folder, n) for n in names)) if f.is_file()}
               for folder in _folders()}
    file = _kept(update)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps({"at": time.time(), "folders": folders}), encoding="utf-8")


def give_back(update: str) -> None:
    """Forget what was recorded since keep(update): the files are as they were then again."""
    try:
        saved = json.loads(_kept(update).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    for folder in _folders():
        if str(folder) not in saved["folders"] and _manifest(folder).get("at", 0) >= saved["at"]:
            _save(folder, {**_manifest(folder), "files": {}})
    for path, files in saved["folders"].items():
        folder = Path(path)
        if not folder.is_dir():     # pruned since
            continue
        if "manifest.json" not in files:
            _save(folder, {**_manifest(folder), "files": {}})
        for name, content in files.items():
            (folder / name).write_bytes(base64.b64decode(content))


def forget_kept(update: str) -> None:
    _kept(update).unlink(missing_ok=True)


def on_new_base(names: list[str], old: str, new: str, was: dict[str, str | None]) -> None:
    """
    The workspace's branch was brought from commit `old` of its origin branch to `new`, which changed the files
    `names`: bring the recorded contents along, so putting a file back takes back the agent's changes to it and not
    the origin branch's. `was` has the files' hashes from before.
    """
    root = workspace()

    def at(commit: str, rel: str) -> bytes | None:
        shown = git_bytes(root, "show", f"{commit}:{rel}")
        return shown.stdout if shown.returncode == 0 else None

    for folder in _folders():
        data = _manifest(folder)
        for rel in sorted(set(names) & set(data["files"])):
            entry = data["files"][rel]
            if "wrote" in entry and entry["wrote"] == was.get(rel):
                entry["wrote"] = file_hash(root / rel)
            if entry.get("skipped"):
                continue
            original = _blob(folder, rel).read_bytes() if entry["existed"] else None
            moved = _brought_along(original, at(old, rel), at(new, rel))
            entry["existed"] = moved is not None
            if moved is not None:
                _blob(folder, rel).write_bytes(moved)
        _save(folder, data)


def _brought_along(original: bytes | None, old: bytes | None, new: bytes | None) -> bytes | None:
    """`original` with what changed from `old` to `new`; where both changed the same lines, `original`'s stay."""
    import tempfile
    if original == old:
        return new
    if original is None or old is None or new is None or original == new:
        return original
    with tempfile.TemporaryDirectory(prefix="modulus-rewind-") as scratch:
        files = [Path(scratch) / name for name in ("original", "old", "new")]
        for file, content in zip(files, (original, old, new), strict=True):
            file.write_bytes(content)
        merged = git_bytes(scratch, "merge-file", "-p", "--ours", *map(str, files))
    return merged.stdout if merged.returncode == 0 else original


def _tree() -> dict[str, tuple[int, int]] | None:
    """(mtime, size) of tracked and untracked files, or None outside git or in a very large tree."""
    if not is_git():
        return None
    names = run_program(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], 30)[1].split("\0")
    names = [n for n in names if n and not n.startswith(".modulus/")]
    if len(names) > MAX_SCANNED:
        return None
    root = workspace()
    out = {}
    for n in names:
        try:
            st = (root / n).stat()
        except OSError:
            continue
        out[n] = (st.st_mtime_ns, st.st_size)
    return out


def _dirty() -> set[str]:
    """Paths git reports as changed. -z gives raw names (no quoting); a rename or copy is followed by its source."""
    parts = run_program(["git", "status", "--porcelain", "-z"], 30)[1].split("\0")
    out: set[str] = set()
    i = 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        out.add(entry[3:])
        if entry[0] in "RC" or entry[1] in "RC":
            if i < len(parts):
                out.add(parts[i])
            i += 1
    return out


def before_command() -> tuple[dict, set[str]] | None:
    # Nothing is recorded outside a request, so don't pay for the scan
    if _current.get(_store()) is None:
        return None
    tree = _tree()
    return None if tree is None else (tree, _dirty())


def after_command(before: tuple[dict, set[str]] | None) -> None:
    """Record files a shell command changed: new ones, and changed ones that git still has the old text of."""
    if before is None or _current.get(_store()) is None:
        return
    tree, dirty = before
    after = _tree()
    if after is None:
        return
    root = workspace()
    for name in sorted(set(tree) | set(after)):
        if tree.get(name) == after.get(name):
            continue
        file = root / name
        if name not in tree:
            record(file, None, known=True)
        elif name not in dirty:
            shown = git_bytes(root, "show", f"HEAD:{name}")
            if shown.returncode == 0:
                record(file, shown.stdout, known=True)
            else:
                continue
        else:
            continue
        wrote(file)


def _origin_dirty(root: Path) -> set[str] | None:
    """Paths git reports as changed in the origin, or None when it isn't a git checkout."""
    done = git(root, "status", "--porcelain")
    if done.returncode != 0:
        return None
    return {line[3:].split(" -> ")[-1] for line in done.stdout.splitlines()}


def others_since(at: float) -> bool:
    """Whether another session or task has a request recorded at or after `at`."""
    mine = _store()
    base = _origin() / ".modulus" / "rewind"
    if not base.is_dir():
        return False
    return any(_manifest(f).get("at", 0) >= at for session in _folders_in(base) for store in _folders_in(session)
               if store != mine for f in _folders_in(store))


def covered(since: float, session: str | None = None) -> set[str]:
    """The files the recorded requests since `since` changed."""
    out: set[str] = set()
    for f in _folders(session):
        if _manifest(f).get("at", 0) >= since:
            out |= set(_manifest(f)["files"])
    return out


def _settings_refused(root: Path, plan: dict[str, tuple[Path, dict]]) -> dict[str, str]:
    """
    The settings of the project in use that the agent's own undo may not put back, and why: that's a change to them like
    any other, so it's asked about, before any file is written.
    """
    from code_tools.approvals.paths import project_settings, settings_action
    from code_tools.approvals.permissions import permit

    def text(file: Path) -> str | None:
        return file.read_bytes().decode("utf-8", errors="replace") if file.is_file() else None
    refused = {}
    for rel, (folder, entry) in plan.items():
        file = (root / rel).resolve()
        if entry.get("skipped") or not project_settings(file):
            continue
        before, after = text(file), text(_blob(folder, rel)) if entry["existed"] else None
        if before != after and (why := permit(settings_action(file, before, after))):
            refused[rel] = why
    return refused


def restore(since: float, session: str | None = None, into: Path | None = None) -> str:
    """
    Put back the files changed by `session`'s requests that started at or after `since`, in the origin checkout
    (or in `into`: the agent's own workspace, for its undo). Returns what was done.
    """
    folders = [f for f in _folders(session) if _manifest(f).get("at", 0) >= since]
    if not folders:
        return ""
    root = into if into is not None else _origin()
    dirty_now = _origin_dirty(root) if into is None else None
    committed: list[str] = []
    # Newest first, so the oldest request's original contents are the last written
    plan: dict[str, tuple[Path, dict]] = {}
    newest_wrote: dict[str, str | None] = {}
    for folder in reversed(folders):
        for rel, entry in _manifest(folder)["files"].items():
            newest_wrote.setdefault(rel, entry.get("wrote"))
            plan[rel] = (folder, entry)
    refused = _settings_refused(root, plan) if into is not None else {}
    restored, deleted, skipped = [], [], []
    for rel in sorted(plan):
        folder, entry = plan[rel]
        file = root / rel
        if entry.get("skipped") or rel in refused:
            skipped.append(rel)
            continue
        wrote_hash = newest_wrote.get(rel)
        current = file_hash(file) if file.exists() else None
        if wrote_hash is not None and current != wrote_hash:
            try:
                answer = ask_person(f"{rel} changed since modulus last wrote it. Overwrite it with the earlier version?",
                                    ["overwrite", "skip"])
            except NoOneToAsk:
                answer = "skip"
            if answer != "overwrite":
                skipped.append(rel)
                continue
        if entry["existed"]:
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(_blob(folder, rel).read_bytes())
            restored.append(rel)
        elif file.exists():
            file.unlink()
            deleted.append(rel)
        else:
            continue
        if dirty_now is not None and rel not in dirty_now and not Path(rel).is_absolute():
            committed.append(rel)
    for folder in folders:
        shutil.rmtree(folder, ignore_errors=True)
    if _current.get(_store(session)) in folders:
        _current.pop(_store(session), None)
    lines = []
    if committed:
        lines.append("The change was merged as a commit. The files are back in your working tree as uncommitted "
                     "changes; git history is untouched, so commit them or discard them as you like.")
    if restored:
        lines.append(f"Put back {len(restored)} file(s): {', '.join(restored[:10])}")
    if deleted:
        lines.append(f"Deleted {len(deleted)} new file(s): {', '.join(deleted[:10])}")
    if skipped:
        lines.append(f"Left {len(skipped)} file(s) alone: {', '.join(skipped[:10])}")
    lines += [f"{rel}: {why}" for rel, why in refused.items()]
    return "\n".join(lines) or NOTHING_CHANGED



def changes(since: float, session: str | None = None) -> str:
    """
    What `session`'s requests since `since` changed, as one unified diff against the files as they are now (in the
    origin checkout): their original contents from the snapshots, so it shows the change merged or not. Read-only.
    """
    import difflib

    folders = [f for f in _folders(session) if _manifest(f).get("at", 0) >= since]
    root = _origin()
    first: dict[str, tuple[Path, dict]] = {}
    for folder in reversed(folders):
        for rel, entry in _manifest(folder)["files"].items():
            first[rel] = (folder, entry)    # newest first, so the oldest request's original wins
    parts: list[str] = []
    for rel in sorted(first):
        folder, entry = first[rel]
        if entry.get("skipped"):
            parts.append(f"(diff of {rel} left out: too large)")
            continue
        before = _blob(folder, rel).read_bytes() if entry["existed"] else None
        file = root / rel
        after = file.read_bytes() if file.is_file() else None
        if before == after:
            continue
        try:
            old = before.decode("utf-8").splitlines(keepends=True) if before is not None else []
            new = after.decode("utf-8").splitlines(keepends=True) if after is not None else []
        except UnicodeDecodeError:
            parts.append(f"Binary file {rel} changed")
            continue
        parts.append("".join(difflib.unified_diff(old, new, f"a/{rel}" if before is not None else "/dev/null",
                                                  f"b/{rel}" if after is not None else "/dev/null")))
    return "\n".join(p.rstrip("\n") for p in parts if p)


def revert(patch: str) -> str:
    """
    Take back the hunks of `patch` (a unified diff from changes(), before to now) in the origin checkout, where
    the files still hold what those hunks wrote. A created file left empty is deleted, and a deleted one comes
    back. Files are written in place, uncommitted: a merged change keeps its commit, and git shows the rest.
    """
    from modulus.core.git import hunks

    root = _origin()
    taken, missed = [], []
    for diff in hunks.parse(patch):
        file = root / diff.path
        if diff.path.startswith("/") or ".." in Path(diff.path).parts:
            missed.append(diff.path)
            continue
        try:
            current = file.read_text(encoding="utf-8") if file.is_file() else ""
        except (OSError, UnicodeDecodeError):
            missed.append(diff.path)
            continue
        text, failed = hunks.take_back(current, diff.hunks)
        if failed:
            missed.append(f"{diff.path} ({len(failed)} of {len(diff.hunks)} hunks changed since)")
        if len(failed) == len(diff.hunks):
            continue
        if diff.old_path is None and not text.strip():
            file.unlink(missing_ok=True)
        else:
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text, encoding="utf-8")
        taken.append(diff.path)
    lines = []
    if taken:
        lines.append(f"Took back hunks in {len(taken)} file(s): {', '.join(taken[:10])}. They're uncommitted changes "
                     f"in your working tree now.")
    if missed:
        lines.append(f"Left alone, because the file changed since: {', '.join(missed[:10])}")
    return "\n".join(lines) or "Nothing to take back."
