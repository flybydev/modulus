#!/usr/bin/env bash
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Print passed=true when CI passed for a commit pushed to main, else passed=false, waiting for a run that hasn't
# ended. The release workflow asks this before it publishes (.github/workflows/publish.yml).

set -euo pipefail

SHA="$1"
POLL="${CI_POLL_SECONDS:-15}"

# Only pushes to main: a pull request's run tests its merge with main, which is another commit
result() {
    gh run list --workflow ci.yml --event push --branch main --commit "$SHA" --limit 1 \
        --json status,conclusion --jq '.[] | .status + " " + .conclusion'
}

# The tag and main are pushed together, and CI's run may show up a little after this one
for _ in 1 2 3 4 5 6 7 8; do
    RESULT=$(result)
    [ -z "$RESULT" ] || break
    sleep "$POLL"
done
while [ -n "$RESULT" ] && [ "${RESULT%% *}" != "completed" ]; do
    echo "CI is still running on $SHA" >&2
    sleep "$POLL"
    RESULT=$(result)
done

echo "CI on $SHA: ${RESULT:-no run found}" >&2
if [ "$RESULT" = "completed success" ]; then
    echo "passed=true"
else
    echo "passed=false"
fi
