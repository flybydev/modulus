# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Whether a newer Modulus is on PyPI, for the chat's "update available" line.

PyPI is asked at most once a day, in the background, and the answer is kept in the home project's
.modulus/update-check.json, so starting a chat never waits on the network. An install from a git checkout
(pip install -e) is told to pull instead of to pip install. MODULUS_UPDATE_CHECK=off (and CI) turns it off.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import threading
import time
import urllib.request
from collections.abc import Callable
from importlib import metadata
from pathlib import Path

PACKAGE = "flyby-modulus"
PYPI_URL = f"https://pypi.org/pypi/{PACKAGE}/json"
CHECK_EVERY = 24 * 3600
TIMEOUT = 3


def enabled() -> bool:
    return (os.environ.get("MODULUS_UPDATE_CHECK") or "on").lower() not in ("off", "0", "false") \
        and not os.environ.get("CI")


def _cache() -> Path:
    home = Path(os.environ.get("MODULUS_HOME") or (Path.home() / ".modulus"))
    return home / ".modulus" / "update-check.json"


def _key(version: str) -> tuple[int, ...]:
    """0.33.0 -> (0, 33, 0); a pre-release's suffix is dropped."""
    return tuple(int(n) for n in re.findall(r"\d+", version.split("+")[0])[:3])


def installed() -> tuple[str | None, Path | None]:
    """The running version, and the checkout it runs from when installed with pip install -e (else None)."""
    try:
        dist = metadata.distribution(PACKAGE)
    except metadata.PackageNotFoundError:
        return None, None
    checkout = None
    try:
        info = json.loads(dist.read_text("direct_url.json") or "{}")
        if (info.get("dir_info") or {}).get("editable") and str(info.get("url", "")).startswith("file://"):
            checkout = Path(info["url"][len("file://"):])
    except (OSError, ValueError):
        checkout = None
    if checkout is not None:
        # An editable install's metadata keeps the version it was installed at: the checkout's file is current
        try:
            import tomllib
            version = tomllib.loads((checkout / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
            return str(version), checkout
        except (OSError, ValueError, KeyError):
            pass
    return dist.version, checkout


def latest_known() -> str | None:
    try:
        return json.loads(_cache().read_text(encoding="utf-8")).get("latest")
    except (OSError, ValueError):
        return None


def _fetch() -> None:
    try:
        with urllib.request.urlopen(PYPI_URL, timeout=TIMEOUT) as response:   # noqa: S310 (a fixed https URL)
            latest = json.loads(response.read().decode("utf-8"))["info"]["version"]
    except Exception:
        latest = None      # offline or PyPI down: try again next time, quietly
    path = _cache()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"checked": time.time(), "latest": latest or latest_known()}), encoding="utf-8")
    except OSError:
        pass


def check_in_background(then: Callable[[], None] | None = None) -> None:
    """Ask PyPI for the newest version if the last answer is a day old, without waiting; `then` runs after."""
    if not enabled():
        return
    try:
        checked = json.loads(_cache().read_text(encoding="utf-8")).get("checked", 0)
    except (OSError, ValueError):
        checked = 0
    if time.time() - float(checked or 0) < CHECK_EVERY:
        return

    def work() -> None:
        _fetch()
        if then is not None:
            try:
                then()
            except Exception:
                pass

    threading.Thread(target=work, name="modulus-update-check", daemon=True).start()


_running: list[str | None] = []


def running() -> str | None:
    """The version this process started with: the first answer of installed(), which later reflects an update."""
    if not _running:
        _running.append(installed()[0])
    return _running[0]


def notice() -> str | None:
    """
    `Update available: 0.34.0 (you have 0.33.0): pip install -U flyby-modulus`, or, once a newer version was
    installed while this process ran, that /restart uses it; or None.
    """
    started = running()
    current, checkout = installed()
    if current and started and _key(current) > _key(started):
        return f"Modulus {current} is installed (this session runs {started}): /restart to use it, keeping the conversation"
    if not enabled():
        return None
    latest = latest_known()
    if not latest or not current or _key(latest) <= _key(current):
        return None
    if checkout is not None:
        return f"Update available: {latest} (this checkout has {current}): /update pulls it (git pull in {checkout})"
    return f"Update available: {latest} (you have {current}): /update installs it and restarts, keeping the conversation"


def upgrade_command() -> tuple[list[str] | None, str]:
    """
    How to upgrade the Modulus that's running, by how it was installed: (command, what it is). A checkout installed
    with pip install -e is pulled; uv and pipx tools are upgraded by them; anything else by pip in this Python.
    """
    _, checkout = installed()
    if checkout is not None:
        return ["git", "-C", str(checkout), "pull", "--ff-only"], f"a git checkout ({checkout})"
    prefix = sys.prefix.replace(os.sep, "/")
    # Each without its download cache: a cached copy of PyPI's index can miss a release minutes old
    if "/uv/tools/" in prefix and shutil.which("uv"):
        return ["uv", "tool", "upgrade", "--refresh", PACKAGE], "a uv tool"
    if "/pipx/venvs/" in prefix and shutil.which("pipx"):
        return ["pipx", "upgrade", "--pip-args=--no-cache-dir", PACKAGE], "a pipx install"
    command = [sys.executable, "-m", "pip", "install", "--upgrade", "--no-cache-dir", PACKAGE]
    # A system Python (Homebrew's) refuses pip installs unless told this one is meant (PEP 668)
    if Path(sysconfig.get_path("stdlib"), "EXTERNALLY-MANAGED").is_file():
        command.append("--break-system-packages")
    return command, f"pip in {sys.executable}"


def upgrade() -> tuple[bool, str]:
    """Upgrade Modulus itself. Returns whether it worked, and what to tell the person."""
    before, _ = installed()
    command, how = upgrade_command()
    if command is None:
        return False, "couldn't tell how Modulus was installed"
    done = subprocess.run(command, capture_output=True, text=True)
    if done.returncode != 0:
        tail = (done.stderr or done.stdout).strip().splitlines()[-3:]
        return False, f"upgrading {how} failed: `{' '.join(command)}`: " + " ".join(tail)
    after = subprocess.run([sys.executable, "-c", "from modulus.core.updates import installed; print(installed()[0])"],
                           capture_output=True, text=True).stdout.strip() or before
    if after == before:
        latest = latest_known()
        if latest and before and _key(latest) > _key(before):
            # PyPI's own answer named a newer one: its file servers can lag a few minutes behind a release
            return True, (f"Modulus {before} is still installed, though PyPI lists {latest}: it can take a few "
                          f"minutes to reach the download servers, so try `modulus update` again soon ({how})")
        return True, f"Modulus {before} is the newest ({how})"
    return True, f"Updated Modulus from {before} to {after} ({how})"
