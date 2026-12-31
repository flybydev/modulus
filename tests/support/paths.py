# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Where things are in this checkout, for tests: they don't count folders up from their own file, which can move."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests"
# The folder of `code_tools`
FUNCTIONS = ROOT / "modulus" / "templates" / "home" / "functions"
