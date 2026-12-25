#!/usr/bin/env bash
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

set -euo pipefail

if [ -x ".venv/bin/python" ]; then
    PYTHON=".venv/bin/python"
else
    PYTHON="python"
fi

"$PYTHON" -m ruff check modulus tests scripts
"$PYTHON" -m pyright
# The tests on every core when pytest-xdist is installed (it is with .[dev]): about 2 minutes instead of 7
PARALLEL=()
if "$PYTHON" -c "import xdist" 2>/dev/null; then
    PARALLEL=(-n auto)
fi
if [ -n "${CI:-}" ]; then
    HYPOTHESIS_PROFILE=ci "$PYTHON" -m pytest -q "${PARALLEL[@]}"
else
    "$PYTHON" -m pytest -q "${PARALLEL[@]}"
fi
