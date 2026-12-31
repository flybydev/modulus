# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Packs: versioned bundles of node types, functions, prompts and skills installed into a project
under packs/<name>/ and pinned in modulus.lock.

A pack folder contains pack.toml ([pack], [dependencies], and optional [env] / [permissions]),
plus any of nodes/<type>/, functions/, prompts/, skills/ and README.md.

A registry is an index.toml with [[pack]] entries (name, version, source). Today only local
folder registries are implemented; the Registry interface is shaped so git or HTTPS registries
can be added without changing the index or lockfile format.
"""
from __future__ import annotations

import hashlib
import importlib.metadata
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

PACKS_DIR = "packs"
PACK_MANIFEST = "pack.toml"
LOCK_FILE = "modulus.lock"
INDEX_FILE = "index.toml"
REGISTRY_ENV = "MODULUS_REGISTRY"
# An index entry's source that names a pack built by the installed Modulus, not a folder (modulus:code)
BUILTIN_SOURCE = "modulus:"

_SEMVER_RE = re.compile(
    r"^(?P<major>0|[1-9]\d*)(?:\.(?P<minor>0|[1-9]\d*))?(?:\.(?P<patch>0|[1-9]\d*))?"
    r"(?:-(?P<pre>[0-9A-Za-z.-]+))?(?:\+(?P<build>[0-9A-Za-z.-]+))?$"
)
_COMPARATOR_RE = re.compile(r"^(?P<op>>=|<=|==|!=|>|<|=|\^|~)?\s*(?P<ver>.+)$")


class PackError(Exception):
    """A user-facing error while resolving, installing, removing or checking packs."""


@dataclass(frozen=True)
class Version:
    major: int
    minor: int = 0
    patch: int = 0
    pre: str = ""

    @classmethod
    def parse(cls, text: str) -> Version:
        m = _SEMVER_RE.match(text.strip())
        if not m:
            raise PackError(f"'{text}' is not a valid version")
        return cls(
            major=int(m.group("major")),
            minor=int(m.group("minor") or 0),
            patch=int(m.group("patch") or 0),
            pre=m.group("pre") or "",
        )

    def _key(self) -> tuple[int, int, int, int, str]:
        # A pre-release sorts before the release of the same major.minor.patch
        return (self.major, self.minor, self.patch, 0 if self.pre else 1, self.pre)

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Version):
            return NotImplemented
        return self._key() < other._key()

    def __le__(self, other: object) -> bool:
        if not isinstance(other, Version):
            return NotImplemented
        return self._key() <= other._key()

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, Version):
            return NotImplemented
        return self._key() > other._key()

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, Version):
            return NotImplemented
        return self._key() >= other._key()

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        return f"{base}-{self.pre}" if self.pre else base


def _parse_version_parts(text: str) -> tuple[Version, int]:
    """Parse a version and also return how many numeric components (1, 2 or 3) were given."""
    m = _SEMVER_RE.match(text.strip())
    if not m:
        raise PackError(f"'{text}' is not a valid version")
    parts = 1 + (1 if m.group("minor") is not None else 0) + (1 if m.group("patch") is not None else 0)
    ver = Version(
        major=int(m.group("major")),
        minor=int(m.group("minor") or 0),
        patch=int(m.group("patch") or 0),
        pre=m.group("pre") or "",
    )
    return ver, parts


def matches_range(version: Version | str, spec: str) -> bool:
    """Whether `version` satisfies a SemVer range like '>=0.22', '^0.2', '~1.2.3', '0.1.0', or '>=0.1, <1.0'."""
    ver = Version.parse(version) if isinstance(version, str) else version
    raw = spec.strip()
    if not raw or raw == "*":
        return True
    clauses = [c.strip() for c in re.split(r",", raw) if c.strip()]
    for clause in clauses:
        m = _COMPARATOR_RE.match(clause)
        if not m:
            raise PackError(f"Invalid version range '{spec}'")
        op = m.group("op") or "="
        target, parts = _parse_version_parts(m.group("ver"))
        if op in ("=", "=="):
            if parts == 1:
                if ver.major != target.major:
                    return False
            elif parts == 2:
                if (ver.major, ver.minor) != (target.major, target.minor):
                    return False
            elif ver != target:
                return False
        elif op == "!=":
            if ver == target:
                return False
        elif op == ">":
            if not (ver > target):
                return False
        elif op == ">=":
            if not (ver >= target):
                return False
        elif op == "<":
            if not (ver < target):
                return False
        elif op == "<=":
            if not (ver <= target):
                return False
        elif op == "^":
            if ver < target:
                return False
            if target.major > 0:
                upper = Version(target.major + 1, 0, 0)
            elif parts >= 2 and target.minor > 0:
                upper = Version(0, target.minor + 1, 0)
            elif parts == 1:
                upper = Version(1, 0, 0)
            elif parts == 2:
                upper = Version(0, 1, 0)
            else:
                upper = Version(0, 0, target.patch + 1)
            if not (ver < upper):
                return False
        elif op == "~":
            if ver < target:
                return False
            upper = Version(target.major + 1, 0, 0) if parts == 1 else Version(target.major, target.minor + 1, 0)
            if not (ver < upper):
                return False
        else:
            raise PackError(f"Unsupported operator '{op}' in version range '{spec}'")
    return True


def default_range(version: str) -> str:
    """The caret range recorded in [packs] when installing a pack without an explicit version."""
    v = Version.parse(version)
    if v.major == 0 and v.minor > 0:
        return f"^{v.major}.{v.minor}"
    return f"^{v}"


def modulus_version() -> str:
    """The running Modulus version (from package metadata, falling back to pyproject.toml)."""
    for dist in ("flyby-modulus", "modulus"):
        try:
            return importlib.metadata.version(dist)
        except importlib.metadata.PackageNotFoundError:
            continue
    pyproject = Path(__file__).resolve().parents[3] / "pyproject.toml"
    if pyproject.is_file():
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        version = data.get("project", {}).get("version")
        if isinstance(version, str):
            return version
    return "0.0.0"


@dataclass
class PackManifest:
    name: str
    version: str
    description: str = ""
    modulus: str = ""
    python: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    permissions: dict[str, Any] = field(default_factory=dict)
    vars: dict[str, Any] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)


def read_pack_manifest(folder: Path) -> PackManifest:
    """Read pack.toml from `folder`. Unknown keys are kept and ignored."""
    path = folder / PACK_MANIFEST
    if not path.is_file():
        raise PackError(f"Pack at {folder} has no {PACK_MANIFEST}")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise PackError(f"{path}: {e}") from e
    pack = data.get("pack")
    if not isinstance(pack, dict):
        raise PackError(f"{path}: missing [pack] table")
    name = pack.get("name")
    version = pack.get("version")
    if not isinstance(name, str) or not name.strip():
        raise PackError(f"{path}: [pack] needs a 'name'")
    if not isinstance(version, str) or not version.strip():
        raise PackError(f"{path}: [pack] needs a 'version'")
    Version.parse(version)
    raw_deps = data.get("dependencies")
    deps: dict[str, Any] = raw_deps if isinstance(raw_deps, dict) else {}
    raw_python = deps.get("python", [])
    if not isinstance(raw_python, list):
        raise PackError(f"{path}: [dependencies] python must be a list")
    raw_env = data.get("env")
    env: dict[str, Any] = raw_env if isinstance(raw_env, dict) else {}
    raw_permissions = data.get("permissions")
    permissions: dict[str, Any] = raw_permissions if isinstance(raw_permissions, dict) else {}
    raw_vars = data.get("vars")
    if raw_vars is not None and not isinstance(raw_vars, dict):
        raise PackError(f"{path}: [vars] must be a table")
    pack_vars: dict[str, Any] = {str(k): v for k, v in raw_vars.items()} if isinstance(raw_vars, dict) else {}
    known_top = {"pack", "dependencies", "env", "permissions", "vars"}
    extra = {k: v for k, v in data.items() if k not in known_top}
    return PackManifest(
        name=name.strip(),
        version=version.strip(),
        description=str(pack.get("description", "")),
        modulus=str(pack.get("modulus", "")),
        python=[str(r) for r in raw_python],
        env={str(k): str(v) for k, v in env.items()},
        permissions={str(k): v for k, v in permissions.items()},
        vars=pack_vars,
        extra=extra,
    )


def hash_pack(folder: Path) -> str:
    """Return 'sha256:<hex>' over a pack's files (sorted relative paths and contents; skips __pycache__ and .pyc)."""
    digest = hashlib.sha256()
    files: list[tuple[str, Path]] = []
    for path in folder.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(folder)
        if "__pycache__" in rel.parts or path.suffix == ".pyc":
            continue
        files.append((rel.as_posix(), path))
    for rel_posix, path in sorted(files, key=lambda item: item[0]):
        digest.update(rel_posix.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return f"sha256:{digest.hexdigest()}"


@dataclass(frozen=True)
class IndexEntry:
    name: str
    version: str
    source: str


@dataclass(frozen=True)
class LockEntry:
    name: str
    version: str
    source: str
    hash: str


class Registry(Protocol):
    def entries(self) -> list[IndexEntry]: ...
    def fetch(self, entry: IndexEntry, dest: Path) -> None: ...


class LocalRegistry:
    """A registry stored in a local folder with an index.toml and relative pack folders."""

    def __init__(self, root: Path):
        self.root = root.expanduser().resolve()
        index_path = self.root / INDEX_FILE
        if not index_path.is_file():
            raise PackError(f"Registry at {self.root} has no {INDEX_FILE}")
        try:
            data = tomllib.loads(index_path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as e:
            raise PackError(f"{index_path}: {e}") from e
        raw = data.get("pack", [])
        if not isinstance(raw, list):
            raise PackError(f"{index_path}: expected [[pack]] entries")
        self._entries: list[IndexEntry] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            version = item.get("version")
            source = item.get("source")
            if isinstance(name, str) and isinstance(version, str) and isinstance(source, str):
                self._entries.append(IndexEntry(name=name, version=version, source=source))

    def entries(self) -> list[IndexEntry]:
        return list(self._entries)

    def fetch(self, entry: IndexEntry, dest: Path) -> None:
        if entry.source.startswith(BUILTIN_SOURCE):
            # A pack built from the installed Modulus (the code agent, from the home template)
            from modulus.core.packs import code_pack
            if entry.source[len(BUILTIN_SOURCE):] != code_pack.NAME:
                raise PackError(f"Pack '{entry.name}': this Modulus has no built-in pack '{entry.source}'")
            code_pack.write_pack(dest)
            return
        src = (self.root / entry.source).resolve()
        if not src.is_dir():
            raise PackError(f"Pack '{entry.name}' {entry.version} source '{entry.source}' does not exist in {self.root}")
        shutil.copytree(
            src,
            dest,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )


def open_registry(location: str) -> Registry:
    """Open a registry from a local folder path (git/HTTPS registries can plug in here later)."""
    if location.startswith(("http://", "https://", "git://", "ssh://")):
        raise PackError(f"Remote registries ('{location}') are not supported yet; use a local registry folder")
    path = Path(location)
    if not path.is_dir():
        raise PackError(f"Registry folder '{location}' does not exist")
    return LocalRegistry(path)


def registry_location(project_root: Path) -> str:
    """Find the registry: MODULUS_REGISTRY env var, else [pack_settings].registry in modulus.toml."""
    env = os.environ.get(REGISTRY_ENV, "").strip()
    if env:
        return env
    modulus_toml = project_root / "modulus.toml"
    if modulus_toml.is_file():
        data = tomllib.loads(modulus_toml.read_text(encoding="utf-8"))
        settings = data.get("pack_settings")
        if isinstance(settings, dict) and isinstance(settings.get("registry"), str) and settings["registry"].strip():
            return settings["registry"].strip()
    raise PackError(
        f"No pack registry is configured: set {REGISTRY_ENV} in the environment, "
        f"or set `registry = \"<path>\"` under [pack_settings] in modulus.toml"
    )


def resolve_entry(registry: Registry, name: str, spec: str | None = None) -> IndexEntry:
    """Pick the newest version of `name` in `registry` matching `spec` (or newest overall when spec is None)."""
    candidates = [e for e in registry.entries() if e.name == name]
    if not candidates:
        raise PackError(f"Pack '{name}' was not found in the registry")
    if spec is not None:
        matched = [e for e in candidates if matches_range(e.version, spec)]
        if not matched:
            available = ", ".join(sorted((e.version for e in candidates), key=Version.parse))
            raise PackError(f"No version of pack '{name}' matches '{spec}' (available: {available})")
        candidates = matched
    return max(candidates, key=lambda e: Version.parse(e.version))


def parse_pack_spec(spec: str) -> tuple[str, str | None]:
    """Split 'name' or 'name@version' into (name, version_or_none)."""
    if "@" in spec:
        name, ver = spec.split("@", 1)
        name, ver = name.strip(), ver.strip()
        if not name or not ver:
            raise PackError(f"Invalid pack specification '{spec}': expected '<name>' or '<name>@<version>'")
        return name, ver
    return spec.strip(), None


def read_lock(project_root: Path) -> list[LockEntry]:
    """Read modulus.lock entries (empty list if modulus.lock doesn't exist)."""
    path = project_root / LOCK_FILE
    if not path.is_file():
        return []
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise PackError(f"{LOCK_FILE}: {e}") from e
    entries: list[LockEntry] = []
    for item in data.get("pack", []):
        if isinstance(item, dict) and all(isinstance(item.get(k), str) for k in ("name", "version", "source", "hash")):
            entries.append(LockEntry(
                name=item["name"],
                version=item["version"],
                source=item["source"],
                hash=item["hash"],
            ))
    return entries


def _toml_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def write_lock(project_root: Path, entries: list[LockEntry]) -> None:
    """Write modulus.lock with sorted [[pack]] entries."""
    ordered = sorted(entries, key=lambda e: e.name)
    blocks: list[str] = []
    for entry in ordered:
        blocks.append(
            f"[[pack]]\n"
            f"name = {_toml_str(entry.name)}\n"
            f"version = {_toml_str(entry.version)}\n"
            f"source = {_toml_str(entry.source)}\n"
            f"hash = {_toml_str(entry.hash)}\n"
        )
    text = "\n".join(blocks)
    (project_root / LOCK_FILE).write_text(text, encoding="utf-8")


def read_project_packs(project_root: Path) -> dict[str, str]:
    """Return the [packs] table from modulus.toml (empty dict if absent)."""
    path = project_root / "modulus.toml"
    if not path.is_file():
        return {}
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    raw = data.get("packs")
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items()}


_REQ_RE = re.compile(r"^\s*([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?\s*(.*)$")


def _requirement_satisfied(req: str) -> bool:
    match = _REQ_RE.match(req)
    if not match:
        return False
    name, constraint = match.group(1), match.group(2).strip()
    try:
        installed = importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return False
    if not constraint:
        return True
    try:
        return matches_range(installed, constraint)
    except ValueError:
        return False


def _install_python_deps(requirements: list[str]) -> None:
    missing = [req for req in requirements if not _requirement_satisfied(req)]
    if not missing:
        return
    proc = subprocess.run(
        [sys.executable, "-m", "pip", "install", *missing],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise PackError(f"Failed to install Python dependencies ({', '.join(missing)}): {detail}")


def _check_modulus_compat(manifest: PackManifest) -> None:
    if not manifest.modulus:
        return
    current = modulus_version()
    if not matches_range(current, manifest.modulus):
        raise PackError(
            f"Pack '{manifest.name}' {manifest.version} requires Modulus {manifest.modulus}, "
            f"but this is Modulus {current}"
        )


def install_pack(
    project_root: Path,
    spec: str,
    *,
    write_packs: Any,
    registry: Registry | None = None,
) -> LockEntry:
    """
    Install a single pack ('name' or 'name@version') into project_root/packs/<name>/,
    pip-install its Python dependencies, and update [packs] and modulus.lock.
    """
    name, version_spec = parse_pack_spec(spec)
    reg = registry or open_registry(registry_location(project_root))
    entry = resolve_entry(reg, name, version_spec)

    packs_dir = project_root / PACKS_DIR
    packs_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=f".{name}-", dir=packs_dir))
    staged = tmp_dir / name
    try:
        reg.fetch(entry, staged)
        manifest = read_pack_manifest(staged)
        _check_modulus_compat(manifest)
        pack_hash = hash_pack(staged)
        _install_python_deps(manifest.python)

        dest = packs_dir / name
        if dest.exists():
            shutil.rmtree(dest)
        staged.rename(dest)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    # Update [packs] in modulus.toml and modulus.lock
    current_packs = read_project_packs(project_root)
    current_packs[name] = version_spec if version_spec is not None else default_range(entry.version)
    write_packs(project_root, current_packs)

    locked = [e for e in read_lock(project_root) if e.name != name]
    new_lock = LockEntry(name=name, version=entry.version, source=entry.source, hash=pack_hash)
    locked.append(new_lock)
    write_lock(project_root, locked)
    return new_lock


def install_from_lock(project_root: Path, *, registry: Registry | None = None) -> list[LockEntry]:
    """Install every pack pinned in modulus.lock, refusing any whose registry copy doesn't match the locked hash."""
    locked = read_lock(project_root)
    if not locked:
        return []
    reg = registry or open_registry(registry_location(project_root))
    installed: list[LockEntry] = []
    packs_dir = project_root / PACKS_DIR
    packs_dir.mkdir(parents=True, exist_ok=True)

    for item in locked:
        entry = resolve_entry(reg, item.name, item.version)
        tmp_dir = Path(tempfile.mkdtemp(prefix=f".{item.name}-", dir=packs_dir))
        staged = tmp_dir / item.name
        try:
            reg.fetch(entry, staged)
            actual_hash = hash_pack(staged)
            if actual_hash != item.hash:
                raise PackError(
                    f"Pack '{item.name}' {item.version} from the registry has hash {actual_hash}, "
                    f"which does not match modulus.lock ({item.hash})"
                )
            manifest = read_pack_manifest(staged)
            _check_modulus_compat(manifest)
            _install_python_deps(manifest.python)

            dest = packs_dir / item.name
            if dest.exists():
                shutil.rmtree(dest)
            staged.rename(dest)
            installed.append(item)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    return installed


def remove_pack(project_root: Path, name: str, *, write_packs: Any) -> bool:
    """Remove packs/<name>/, its [packs] entry, and its modulus.lock entry. Returns False if not present."""
    dest = project_root / PACKS_DIR / name
    current_packs = read_project_packs(project_root)
    locked = read_lock(project_root)
    existed = dest.exists() or name in current_packs or any(e.name == name for e in locked)
    if not existed:
        return False

    if dest.exists():
        shutil.rmtree(dest)
    if name in current_packs:
        del current_packs[name]
        write_packs(project_root, current_packs)
    if any(e.name == name for e in locked):
        write_lock(project_root, [e for e in locked if e.name != name])
    return True


def verify_packs(project_root: Path) -> list[str]:
    """Check installed packs against modulus.toml [packs], modulus.lock hashes, and Modulus version."""
    problems: list[str] = []
    declared = read_project_packs(project_root)
    try:
        locked = {e.name: e for e in read_lock(project_root)}
    except PackError as e:
        return [str(e)]

    current_modulus = modulus_version()
    for name in sorted(declared):
        folder = project_root / PACKS_DIR / name
        if not folder.is_dir():
            problems.append(f"modulus.toml: pack '{name}' is listed in [packs] but not installed; run modulus install")
            continue
        try:
            manifest = read_pack_manifest(folder)
        except PackError as e:
            problems.append(f"packs/{name}/{PACK_MANIFEST}: {e}")
            continue
        if manifest.modulus and not matches_range(current_modulus, manifest.modulus):
            problems.append(
                f"packs/{name}/{PACK_MANIFEST}: pack '{name}' requires Modulus {manifest.modulus}, "
                f"but this is Modulus {current_modulus}; upgrade Modulus or install a compatible version"
            )
        lock_entry = locked.get(name)
        if lock_entry is not None:
            actual = hash_pack(folder)
            if actual != lock_entry.hash:
                problems.append(
                    f"modulus.lock: pack '{name}' files do not match the hash in modulus.lock; "
                    f"reinstall it with `modulus install`"
                )
    return problems
