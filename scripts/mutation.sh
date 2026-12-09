#!/usr/bin/env bash
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Mutation testing report (V12).
# Runs mutmut over the four target areas one at a time, pointing each at its
# relevant test files, then prints the surviving mutants per module.
#
# Usage:
#   scripts/mutation.sh                  # run all four areas
#   scripts/mutation.sh budget           # run one area: budget | runs | flow | git_flow

set -euo pipefail

if [ -n "${MUTMUT:-}" ]; then
    :
elif [ -x ".venv/bin/mutmut" ]; then
    MUTMUT=".venv/bin/mutmut"
elif [ -x "$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")/.venv/bin/mutmut" ]; then
    MUTMUT="$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")/.venv/bin/mutmut"
else
    MUTMUT="mutmut"
fi

CREATED_SETUP_CFG=0
cleanup() {
    if [ "$CREATED_SETUP_CFG" -eq 1 ]; then
        rm -f setup.cfg
    fi
}
trap cleanup EXIT

if [ -f setup.cfg ]; then
    echo "error: setup.cfg already exists; move it aside before running scripts/mutation.sh" >&2
    exit 1
fi

run_area() {
    local name="$1"
    local only_mutate="$2"
    local test_files="$3"
    shift 3
    local filters=("$@")

    echo "================================================================"
    echo "Mutation testing: $name ($only_mutate)"
    echo "================================================================"

    CREATED_SETUP_CFG=1
    cat > setup.cfg <<EOF
[mutmut]
source_paths = modulus
mutants_dir = mutants/$name
only_mutate =
    $only_mutate
pytest_add_cli_args =
    -q
    -p
    no:cacheprovider
    -m
    not slow
pytest_add_cli_args_test_selection =
$test_files
EOF

    if [ "${#filters[@]}" -gt 0 ]; then
        "$MUTMUT" run "${filters[@]}"
    else
        "$MUTMUT" run
    fi

    echo "--- Surviving mutants ($name) ---"
    "$MUTMUT" results || true
    echo ""
}

TARGETS=("$@")
if [ "${#TARGETS[@]}" -eq 0 ]; then
    TARGETS=(budget runs flow git_flow)
fi

for target in "${TARGETS[@]}"; do
    case "$target" in
        budget)
            run_area "budget" \
                "modulus/core/resources/agent/budget.py" \
                "    tests/test_cost.py
    tests/test_invariants.py"
            ;;
        runs)
            run_area "runs" \
                "modulus/core/runs.py" \
                "    tests/test_runs.py
    tests/test_resume_properties.py
    tests/test_invariants.py"
            ;;
        flow)
            run_area "flow" \
                "modulus/core/resources/flow/*" \
                "    tests/test_flow.py
    tests/test_flow_properties.py
    tests/test_subflows.py
    tests/test_faults.py
    tests/test_invariants.py"
            ;;
        git_flow)
            run_area "git_flow" \
                "modulus/templates/home/functions/code_tools/git_flow.py" \
                "    tests/test_coder.py" \
                '*check*' '*baseline*'
            ;;
        *)
            echo "Unknown target: $target (expected: budget, runs, flow, git_flow)" >&2
            exit 2
            ;;
    esac
done
