# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The project's secret store: named values kept out of every file you might share or commit.

A secret is one file, `.modulus/secrets/<NAME>`, readable by its owner only. The folder holds a
`.gitignore` of its own that ignores everything in it, so a secret can't be committed even where the
project's own ignore file doesn't cover `.modulus/`. Anywhere a setting takes `@env:NAME`, it takes `@secret:NAME`
too, so an API key is written once and referenced from any agent, provider or node:

    [provider.main]
    type = "openai"
    api_key = "@secret:OPENAI_API_KEY"

The node editor sets them from a masked field (it saves the value here and keeps only the reference
in the project file), and never reads one back: a value goes in, and only the names come out.
"""
import contextlib
import os
import re
import tempfile
from pathlib import Path

SECRETS_DIR = Path(".modulus") / "secrets"
PREFIX = "@secret:"
# A name becomes a file name, so it can't hold a path
NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")


def check_name(name: str) -> str:
    if not isinstance(name, str) or not NAME.match(name):
        raise ValueError("A secret's name starts with a letter and uses only letters, digits and underscores (up to 64), "
                         "like OPENAI_API_KEY")
    return name


def _path(name: str, root: Path | None) -> Path:
    return (root or Path.cwd()) / SECRETS_DIR / check_name(name)


def get_secret(name: str, root: Path | None = None) -> str | None:
    """The value, or None when there is no such secret (or its name is not a valid one)."""
    try:
        text = _path(name, root).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    return text.strip("\r\n") or None


def set_secret(name: str, value: str, root: Path | None = None) -> None:
    """Keep `value` as `name`, replacing an earlier one. Never leaves a half-written file, or one others can read."""
    if not value or "\n" in value.strip("\r\n"):
        raise ValueError("A secret is a single non-empty line")
    path = _path(name, root)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    ignore = path.parent / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8")
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(value.strip("\r\n") + "\n")
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def delete_secret(name: str, root: Path | None = None) -> bool:
    try:
        _path(name, root).unlink()
        return True
    except (OSError, ValueError):
        return False


def list_secrets(root: Path | None = None) -> list[str]:
    """The names only, sorted."""
    try:
        return sorted(p.name for p in ((root or Path.cwd()) / SECRETS_DIR).iterdir() if p.is_file() and NAME.match(p.name))
    except OSError:
        return []


def secret_values(root: Path | None = None) -> list[str]:
    """Every stored value, for scrubbing them out of logs."""
    return [v for v in (get_secret(n, root) for n in list_secrets(root)) if v]


def resolve(reference: str, root: Path | None = None) -> str | None:
    """The value a `@secret:NAME` reference points at (None when unset or not a reference)."""
    return get_secret(reference[len(PREFIX):], root) if isinstance(reference, str) and reference.startswith(PREFIX) else None
