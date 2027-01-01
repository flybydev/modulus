# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Which version of Modulus this is."""

import tomllib
from importlib import metadata
from pathlib import Path

PACKAGE = "flyby-modulus"
CHECKOUT = Path(__file__).resolve().parents[2]


def version_in(checkout: Path) -> str:
    """The version a checkout of Modulus is at, or "" when its pyproject.toml can't say."""
    try:
        return str(tomllib.loads((checkout / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"])
    except (OSError, ValueError, KeyError):
        return ""


def modulus_version() -> str:
    """The version of the code that runs, or "" when nothing says it."""
    # An editable install's metadata keeps the version it was installed at: the checkout's file is current
    if version := version_in(CHECKOUT):
        return version
    try:
        return metadata.version(PACKAGE)
    except metadata.PackageNotFoundError:
        return ""
