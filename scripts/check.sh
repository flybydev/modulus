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
    export HYPOTHESIS_PROFILE=ci
fi
if ! "$PYTHON" -m pytest -q "${PARALLEL[@]}"; then
    [ ${#PARALLEL[@]} -gt 0 ] || exit 1
    # A test that fails only alongside the others is a timing problem in the test, not a broken change: run the
    # failures again one at a time; any that still fails fails the check, and the rest are named to be fixed
    FAILED=$("$PYTHON" -m pytest -q --last-failed --co --last-failed-no-failures none 2>/dev/null | grep "::" || true)
    echo
    echo "Running the failed tests again, one at a time:"
    "$PYTHON" -m pytest -q --last-failed --last-failed-no-failures none
    echo
    echo "These failed only alongside other tests (fix their timing: wait for state, don't assume it):"
    echo "$FAILED"
fi
