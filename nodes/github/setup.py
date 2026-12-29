# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`modulus pack setup github`: whether gh is there and signed in, and as whom. It reads and stores no token."""
from __future__ import annotations

import importlib.util
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

_SPEC = importlib.util.spec_from_file_location("github_pack_gh", Path(__file__).resolve().parent / "_gh.py")
assert _SPEC is not None and _SPEC.loader is not None
_gh = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_gh)


def setup(project: Any, log: Callable[[str], Any] = print) -> None:
    log(f"Found {_gh.gh('--version').splitlines()[0]}.")
    try:
        name = _gh.login()
    except _gh.GitHubError as e:
        raise RuntimeError(f"gh isn't signed in to GitHub: run `gh auth login`, or set GH_TOKEN ({e})") from None
    # gh's own order: these win over its stored login
    source = next((variable for variable in ("GH_TOKEN", "GITHUB_TOKEN") if os.environ.get(variable)), None)
    log(f"gh is signed in as {name}, with {source or 'its own login'}. Comments appear under that name.")
    if source is None:
        log("That login can usually do far more than this pack needs. The pack's README says how to use a narrow token.")
