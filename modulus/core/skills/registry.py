# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Remote/local skill fetching, installation, listing, updating, and removal."""
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from modulus.core.skills.audit import SkillAudit, audit_skill
from modulus.core.skills.loader import (
    SKILL_FILE,
    Skill,
    SkillError,
    _cache,
    expand,
    read_skill,
    scan,
)

SOURCE_FILE = ".source"
SCRIPT_EXTENSIONS = {
    ".sh", ".bash", ".zsh", ".py", ".js", ".ts", ".mjs", ".cjs",
    ".rb", ".pl", ".ps1", ".bat", ".cmd",
}
_IGNORE_DIRS = {".git", "node_modules", "__pycache__", ".venv", ".mypy_cache", ".pytest_cache"}


@dataclass
class FetchedSkill:
    skill: Skill
    rel_path: str
    scripts: List[str] = field(default_factory=list)
    audit: SkillAudit = field(default_factory=SkillAudit)


@dataclass
class FetchResult:
    source: str
    url: str
    commit: Optional[str]
    is_local: bool
    skills: List[FetchedSkill] = field(default_factory=list)
    skipped_plugins: List[str] = field(default_factory=list)
    problems: Dict[Path, str] = field(default_factory=dict)
    _tmpdir: Optional[tempfile.TemporaryDirectory] = field(default=None, repr=False)

    def close(self) -> None:
        if self._tmpdir is not None:
            self._tmpdir.cleanup()
            self._tmpdir = None

    def __enter__(self) -> "FetchResult":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _is_script(path: Path) -> bool:
    if path.suffix.lower() in SCRIPT_EXTENSIONS:
        return True
    try:
        return bool(path.stat().st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))
    except OSError:
        return False


def _find_scripts(skill: Skill) -> List[str]:
    return [rel for rel in skill.files() if _is_script(skill.folder / rel)]


def parse_source(source: str) -> Tuple[str, Optional[str], bool]:
    """Parse a skill source into (url_or_path, subpath, is_local).

    Accepts a local path, a git URL (https://, ssh://, git@, file://), or GitHub
    shorthand (`owner/repo` or `owner/repo/path/to/skill`).
    """
    raw = source.strip()
    if not raw:
        raise ValueError("skill source can't be empty")

    if raw.startswith("file://"):
        local = Path(raw[len("file://"):]).expanduser().resolve()
        return str(local), None, True

    # Explicit local path or existing path on disk
    candidate = Path(raw).expanduser()
    if raw.startswith(("/", "./", "../", "~")) or candidate.exists():
        return str(candidate.resolve()), None, True

    # GitHub browser URL with /tree/<branch>/<subpath>
    gh_tree = re.match(r"^https?://github\.com/([^/]+)/([^/]+)/tree/[^/]+/(.+?)/?$", raw)
    if gh_tree:
        owner, repo, sub = gh_tree.groups()
        repo = repo[:-4] if repo.endswith(".git") else repo
        return f"https://github.com/{owner}/{repo}.git", sub, False

    # Full git URL
    if re.match(r"^(https?://|ssh://|git://|git@)", raw):
        return raw, None, False

    # GitHub shorthand: owner/repo[/sub/path]
    parts = [p for p in raw.strip("/").split("/") if p]
    if len(parts) >= 2 and all(re.match(r"^[A-Za-z0-9._-]+$", p) for p in parts[:2]):
        owner, repo = parts[0], parts[1]
        repo_clean = repo[:-4] if repo.endswith(".git") else repo
        subpath = "/".join(parts[2:]) if len(parts) > 2 else None
        return f"https://github.com/{owner}/{repo_clean}.git", subpath, False

    raise ValueError(
        f"can't understand skill source {source!r}: pass owner/repo[/path], a git URL, or a local folder"
    )


def _git_head(folder: Path) -> Optional[str]:
    try:
        res = subprocess.run(
            ["git", "-C", str(folder), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10,
        )
        if res.returncode == 0:
            return res.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _inspect_marketplace(root: Path) -> Tuple[List[Path], List[str]]:
    """Read Claude Code's .claude-plugin/marketplace.json if present.

    Returns (extra_skill_roots, skipped_notes). Only skills are imported; other
    plugin components (hooks, MCP servers, agents, commands) are noted as skipped.
    """
    manifest = root / ".claude-plugin" / "marketplace.json"
    if not manifest.is_file():
        return [], []
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return [], []

    extra_roots: List[Path] = []
    skipped: List[str] = []
    plugins = data.get("plugins") if isinstance(data, dict) else None
    if not isinstance(plugins, list):
        return [], []

    for entry in plugins:
        if not isinstance(entry, dict):
            continue
        pname = entry.get("name") or "plugin"
        src = entry.get("source")
        plugin_dir = (root / src).resolve() if isinstance(src, str) and not src.startswith(("http://", "https://")) else None
        if plugin_dir is not None and plugin_dir.is_dir() and root.resolve() in (plugin_dir, *plugin_dir.parents):
            extra_roots.append(plugin_dir)
            # Check plugin.json or entry for non-skill features
            plugin_meta = dict(entry)
            pjson = plugin_dir / ".claude-plugin" / "plugin.json"
            if pjson.is_file():
                try:
                    loaded = json.loads(pjson.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        plugin_meta.update(loaded)
                except (OSError, json.JSONDecodeError):
                    pass
            ignored = []
            for key, label in (("hooks", "hooks"), ("mcpServers", "MCP servers"),
                               ("agents", "agents"), ("commands", "slash commands")):
                if plugin_meta.get(key):
                    ignored.append(label)
            if (plugin_dir / "hooks").is_dir() and "hooks" not in ignored:
                ignored.append("hooks")
            if (plugin_dir / ".mcp.json").is_file() and "MCP servers" not in ignored:
                ignored.append("MCP servers")
            if ignored:
                skipped.append(f"plugin '{pname}': skipped {', '.join(ignored)} (only skills are imported)")
    return extra_roots, skipped


def _discover_skills(root: Path, search_root: Path) -> Tuple[List[FetchedSkill], Dict[Path, str], List[str]]:
    """Find and validate all SKILL.md folders under search_root (and any marketplace.json plugins)."""
    found: List[FetchedSkill] = []
    seen: set = set()
    problems: Dict[Path, str] = {}
    skipped: List[str] = []

    roots_to_scan = [search_root]
    if search_root.resolve() == root.resolve():
        extra_roots, skipped = _inspect_marketplace(root)
        for er in extra_roots:
            if er not in roots_to_scan:
                roots_to_scan.append(er)

    for base in roots_to_scan:
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in _IGNORE_DIRS and not d.startswith("."))
            if SKILL_FILE not in filenames:
                continue
            folder = Path(dirpath)
            resolved = folder.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            # Allow a single-skill repo with SKILL.md at its root where the temp/repo folder name differs
            is_root = resolved == root.resolve()
            try:
                sk = read_skill(folder, check_folder_name=not is_root)
            except SkillError as e:
                problems[folder / SKILL_FILE] = str(e)
                continue
            try:
                rel = resolved.relative_to(root.resolve()).as_posix()
            except ValueError:
                rel = "."
            found.append(FetchedSkill(skill=sk, rel_path=rel, scripts=_find_scripts(sk), audit=audit_skill(sk)))
            # Don't descend into a skill folder looking for nested skills
            dirnames[:] = []

    found.sort(key=lambda f: (f.skill.name, f.rel_path))
    return found, problems, skipped


def fetch_skills(source: str, subpath: Optional[str] = None) -> FetchResult:
    """Fetch skills from a GitHub shorthand, git URL, or local path into a temporary workspace.

    Use as a context manager (`with fetch_skills(...) as res:`) so temporary clones are cleaned up.
    """
    url, parsed_subpath, is_local = parse_source(source)
    effective_sub = subpath or parsed_subpath
    tmpdir: Optional[tempfile.TemporaryDirectory] = None

    if is_local:
        root = Path(url)
        if not root.exists():
            raise FileNotFoundError(f"path not found: {root}")
        commit = _git_head(root)
    else:
        tmpdir = tempfile.TemporaryDirectory(prefix="modulus-skill-")
        root = Path(tmpdir.name) / "repo"
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        try:
            res = subprocess.run(
                ["git", "clone", "--depth", "1", url, str(root)],
                capture_output=True, text=True, timeout=60, env=env,
            )
        except FileNotFoundError:
            tmpdir.cleanup()
            raise RuntimeError("git is not installed or not on PATH") from None
        except subprocess.TimeoutExpired:
            tmpdir.cleanup()
            raise RuntimeError(f"timed out cloning {url}") from None
        if res.returncode != 0:
            tmpdir.cleanup()
            err = (res.stderr or res.stdout or "").strip().splitlines()
            detail = err[-1] if err else f"exit code {res.returncode}"
            raise RuntimeError(f"git clone failed for {url}: {detail}")
        commit = _git_head(root)

    search_root = (root / effective_sub) if effective_sub else root
    if not search_root.is_dir():
        if tmpdir is not None:
            tmpdir.cleanup()
        raise FileNotFoundError(f"path '{effective_sub}' not found in {source}")

    skills, problems, skipped = _discover_skills(root, search_root)
    return FetchResult(
        source=source,
        url=url,
        commit=commit,
        is_local=is_local,
        skills=skills,
        skipped_plugins=skipped,
        problems=problems,
        _tmpdir=tmpdir,
    )


def read_source(folder: Path) -> Optional[Dict[str, Any]]:
    """Read the .source metadata file from an installed skill folder, if present."""
    src_file = folder / SOURCE_FILE
    if not src_file.is_file():
        return None
    try:
        data = json.loads(src_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def install_skill(
    fetched: FetchedSkill,
    dest_dir: Path,
    source_info: Dict[str, Any],
    *,
    overwrite: bool = False,
) -> Path:
    """Copy a validated FetchedSkill into dest_dir/<name>/ and write its .source metadata."""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / fetched.skill.name
    if target.exists():
        if not overwrite:
            raise FileExistsError(f"skill '{fetched.skill.name}' already exists at {target}")
        shutil.rmtree(target)

    def _ignore(_dir: str, names: List[str]) -> List[str]:
        return [n for n in names if n in (".git", SOURCE_FILE)]

    shutil.copytree(fetched.skill.folder, target, ignore=_ignore, symlinks=True)
    meta = {
        "source": source_info.get("source"),
        "url": source_info.get("url"),
        "path": fetched.rel_path if fetched.rel_path != "." else None,
        "commit": source_info.get("commit"),
        "is_local": bool(source_info.get("is_local")),
    }
    (target / SOURCE_FILE).write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    # Re-validate at the installed location (also refreshes cache)
    read_skill(target)
    return target


def remove_skill(name: str, dest_dir: Path) -> Path:
    """Remove an installed skill folder by name from dest_dir."""
    clean = name.strip()
    if not clean or "/" in clean or "\\" in clean or clean in (".", ".."):
        raise ValueError(f"invalid skill name {name!r}")
    target = Path(dest_dir) / clean
    if not target.is_dir():
        raise FileNotFoundError(f"skill '{clean}' not found in {dest_dir}")
    shutil.rmtree(target)
    _cache.pop(target / SKILL_FILE, None)
    return target


def list_installed_skills(project: Optional[Path] = None, extra: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """List installed skills across home, project, and any extra dirs, with their .source metadata."""
    from modulus.core.project import home
    home_skills = (home() / "skills").resolve()
    entries: List[Tuple[str, Path]] = [("home", home_skills)]
    if project is not None:
        proj_skills = (Path(project) / "skills").resolve()
        if proj_skills != home_skills:
            entries.append(("project", proj_skills))
    for item in extra or []:
        p = expand(item).resolve()
        if all(p != existing for _, existing in entries):
            entries.append((item, p))

    results: List[Dict[str, Any]] = []
    for scope, folder in entries:
        skills, _ = scan(folder)
        for name in sorted(skills):
            sk = skills[name]
            results.append({
                "name": sk.name,
                "description": sk.description,
                "folder": sk.folder,
                "scope": scope,
                "source": read_source(sk.folder),
            })
    return results


def update_skill(name: str, dest_dir: Path, *, allow_risky: bool = False) -> Tuple[bool, str]:
    """Re-fetch and update an installed skill using its .source metadata.

    Returns (updated, message). Refuses to overwrite if the updated skill has high-severity
    security findings unless `allow_risky=True`.
    """
    target = Path(dest_dir) / name.strip()
    if not target.is_dir():
        raise FileNotFoundError(f"skill '{name}' not found in {dest_dir}")
    meta = read_source(target)
    if not meta or not meta.get("url"):
        return False, "no .source metadata (not installed with `modulus skill add`)"

    url = meta["url"]
    subpath = meta.get("path")
    with fetch_skills(url, subpath=subpath) as res:
        if not res.is_local and meta.get("commit") and res.commit == meta.get("commit"):
            return False, f"already up to date ({res.commit[:8]})"
        match = next((f for f in res.skills if f.skill.name == name), None)
        if match is None:
            raise FileNotFoundError(f"skill '{name}' is no longer present in {meta.get('source') or url}")
        if match.audit.has_high and not allow_risky:
            return False, f"blocked by security check ({match.audit.summary()}; pass --allow-risky to override)\n{match.audit.format_report(indent='    ')}"
        install_skill(
            match,
            dest_dir,
            {"source": meta.get("source") or url, "url": res.url, "commit": res.commit, "is_local": res.is_local},
            overwrite=True,
        )
        short = f" ({res.commit[:8]})" if res.commit else ""
        return True, f"updated{short}"
