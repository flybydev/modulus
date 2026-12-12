# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
`modulus update`: bring the home project up to date. The home project is created the first time any
command needs it, so this is only for refreshing it after Modulus itself was upgraded.
"""
from pathlib import Path

from modulus.cli.commands.init import init_home


def sync_home_files(root: Path, ollama_url: str | None = None) -> None:
    """
    Bring the files in the home project up to date: today the ones that ship with this version of
    Modulus (code, Modulus Flow, new [vars] added without changing the user's values). This is the one
    place to extend when skills, flows and support files can also come from a remote source.
    """
    init_home(root, ollama_url=ollama_url, update=True)


def update(root: Path | None = None, ollama_url: str | None = None) -> bool:
    from modulus.core.project import home

    root = root or home()
    root.mkdir(parents=True, exist_ok=True)
    sync_home_files(root, ollama_url)
    return True
