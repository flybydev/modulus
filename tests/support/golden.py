# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Golden files: what the UI shows, compared with what was saved."""
import os

from tests.support.paths import TESTS

GOLDEN_DIR = TESTS / "golden" / "ui"
UPDATE_GOLDENS = os.environ.get("MODULUS_UPDATE_GOLDENS") == "1"


def normalize_text(text: str) -> str:
    lines = [line.rstrip() for line in text.splitlines()]
    return "\n".join(lines).rstrip("\n") + "\n"


SIZES = [(80, 24), (120, 40)]


def assert_golden(filename: str, actual: str) -> None:
    normalized = normalize_text(actual)
    path = GOLDEN_DIR / filename
    if UPDATE_GOLDENS:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(normalized, encoding="utf-8")
        return
    assert path.exists(), (
        f"Missing golden file {path}. Run with MODULUS_UPDATE_GOLDENS=1 to create it."
    )
    expected = path.read_text(encoding="utf-8")
    assert normalized == expected, (
        f"UI contract golden mismatch for {filename}. "
        "If this change is deliberate, rerun with MODULUS_UPDATE_GOLDENS=1 "
        "and explain the golden change in your commit message."
    )
