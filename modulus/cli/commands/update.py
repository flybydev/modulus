# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
`modulus update`: upgrade Modulus itself (pip, uv, pipx, or git pull for a checkout), then bring the home project's
files up to date with the new version, keeping the person's edits (refresh_home). `--reset-home` replaces them
instead, the old behaviour; `--home-only` skips the upgrade.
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


def update(root: Path | None = None, ollama_url: str | None = None, reset_home: bool = False,
           home_only: bool = False) -> bool:
    import subprocess
    import sys

    from modulus.cli.commands.init import refresh_home
    from modulus.core import updates
    from modulus.core.project import home

    root = root or home()
    root.mkdir(parents=True, exist_ok=True)
    if not home_only:
        ok, said = updates.upgrade()
        print(f"  {said}")
        if not ok:
            return False
        # The home files come from the new version's templates: let it update them
        command = [sys.executable, "-c", "import sys; from modulus.main import main; sys.argv = sys.argv[1:]; main()",
                   "modulus", "update", "--home-only", *(["--reset-home"] if reset_home else []),
                   *(["--ollama", ollama_url] if ollama_url else [])]
        return subprocess.run(command).returncode == 0
    if reset_home or not (root / "modulus.toml").is_file():
        sync_home_files(root, ollama_url)
        return True
    notes = refresh_home(root)
    for note in notes:
        print(f"  {note}")
    if not notes:
        print("  The home project's files are up to date")
    if ollama_url:
        init_home(root, ollama_url=ollama_url)
    return True
