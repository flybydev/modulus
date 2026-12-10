#!/usr/bin/env bash
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Mutation testing report (V12).
# Runs mutmut over the four target areas one at a time, pointing each at its
# relevant test files, then prints the surviving mutants per module.
#
# Safety guard: run_area exports GIT_CEILING_DIRECTORIES="$PWD/mutants" when
# invoking mutmut so mutated code (for example flow-engine mutants that flip
# isolation == "worktree" or depth == 0 checks) cannot traverse out of
# mutants/<area> into the real repository and create real git worktrees or
# modulus/* branches. It also verifies git worktree list and modulus/* branches
# are unchanged after each area run.
#
# Usage:
#   scripts/mutation.sh                  # run all four areas
#   scripts/mutation.sh budget           # run one area: budget | runs | flow | git_flow
#   scripts/mutation.sh summary [area..] # print per-module tally from mutants/<area>/**/*.meta
#
# Last recorded run (2026-12-09), surviving mutants per module, for comparison with later runs:
#   agent/budget.py   55 mutants, 17 survived (30.9%), all inside invariant() diagnostics
#   runs.py           328 mutants, 45 survived (13.7%), invariant diagnostics, describe() strings,
#                     corrupt-file fallbacks
#   flow/graph.py     167 mutants, 40 survived (24.0%), condition error messages and edge-case
#                     comparisons
#   flow/routing.py   51 mutants, 9 survived (17.6%), route prompt wording
#   flow/engine.py    partial: 976 of 1273 tested, 392 survived (40.2%), invariant diagnostics,
#                     event and error strings, worktree paths, retry timing
#   git_flow.py       partial: 72 of 658 tested (check and baseline), 30 survived; slow because
#                     each mutant runs git subprocesses in tests/test_coder.py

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

if [ -n "${PYTHON:-}" ]; then
    :
elif [ -x "$(dirname "$MUTMUT")/python" ]; then
    PYTHON="$(dirname "$MUTMUT")/python"
else
    PYTHON="python3"
fi

summarize_area() {
    local area="$1"
    "$PYTHON" - "$area" <<'PY'
import json
import sys
from pathlib import Path

area = sys.argv[1]
root = Path("mutants") / area
if not root.exists():
    print(f"{area}: no mutants directory ({root})")
    sys.exit(0)

metas = sorted(root.rglob("*.meta"))
if not metas:
    print(f"{area}: no .meta files found under {root}")
    sys.exit(0)

area_total = area_killed = area_surv = 0
for meta in metas:
    data = json.loads(meta.read_text()).get("exit_code_by_key", {})
    tested = {k: v for k, v in data.items() if v is not None}
    if not tested:
        continue
    surv = [k for k, v in tested.items() if v == 0]
    killed = len(tested) - len(surv)
    total = len(tested)
    pct = (len(surv) / total * 100.0) if total else 0.0
    rel = meta.relative_to(root).with_suffix("")
    print(f"{rel}: {total} total, {killed} killed, {len(surv)} survived ({pct:.1f}%)")
    for s in surv:
        print(f"  {s}")
    area_total += total
    area_killed += killed
    area_surv += len(surv)

if len(metas) > 1 and area_total:
    pct = area_surv / area_total * 100.0
    print(f"TOTAL ({area}): {area_total} total, {area_killed} killed, {area_surv} survived ({pct:.1f}%)")
PY
}

if [ "${1:-}" = "summary" ]; then
    shift
    AREAS=("$@")
    if [ "${#AREAS[@]}" -eq 0 ]; then
        AREAS=(budget runs flow git_flow)
    fi
    for area in "${AREAS[@]}"; do
        summarize_area "$area"
    done
    exit 0
fi

survivors_area() {
    local area="$1"
    "$PYTHON" - "$area" <<'PY'
import ast, difflib, json, sys
from pathlib import Path

area = sys.argv[1]
root = Path("mutants") / area
if not root.exists():
    print(f"{area}: no mutants directory ({root})")
    sys.exit(0)

metas = sorted(root.rglob("*.meta"))
for meta in metas:
    data = json.loads(meta.read_text()).get("exit_code_by_key", {})
    surv = [k for k, v in data.items() if v == 0]
    if not surv:
        continue
    src_path = meta.with_suffix("")
    src = src_path.read_text()
    tree = ast.parse(src)
    funcs = {n.name: ast.get_source_segment(src, n) for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    rel = meta.relative_to(root).with_suffix("")
    print(f"=== {rel} ({len(surv)} survived) ===")
    for k in surv:
        short = k.split(".")[-1]
        base = short.split("__mutmut_")[0]
        orig = funcs.get(base + "__mutmut_orig", "")
        mut = funcs.get(short, "")
        diff = [
            l.strip()
            for l in difflib.unified_diff(orig.splitlines(), mut.splitlines(), lineterm="")
            if l.startswith(("+", "-")) and not l.startswith(("+++", "---", "-def ", "+def "))
        ]
        print(f"{short} => {' | '.join(diff[:4])}")
PY
}

if [ "${1:-}" = "survivors" ]; then
    shift
    AREAS=("$@")
    if [ "${#AREAS[@]}" -eq 0 ]; then
        AREAS=(budget runs flow git_flow)
    fi
    for area in "${AREAS[@]}"; do
        survivors_area "$area"
    done
    exit 0
fi

CREATED_SETUP_CFG=""
CREATED_SYMLINK=""
cleanup() {
    if [ -n "$CREATED_SETUP_CFG" ]; then
        rm -f "$CREATED_SETUP_CFG"
    fi
    if [ -n "$CREATED_SYMLINK" ]; then
        rm -f "$CREATED_SYMLINK"
    fi
}
trap cleanup EXIT

run_area() {
    local name="$1"
    local source_paths="$2"
    local only_mutate="$3"
    local test_files="$4"
    shift 4
    local filters=("$@")

    echo "================================================================"
    echo "Mutation testing: $name ($only_mutate)"
    echo "================================================================"

    local cfg_path="setup.cfg"
    if [ -f "$cfg_path" ]; then
        echo "error: $cfg_path already exists; move it aside before running scripts/mutation.sh" >&2
        exit 1
    fi

    local extra_copy=""
    if [ "$source_paths" != "modulus" ]; then
        extra_copy=$'also_copy =\n    modulus'
    fi

    CREATED_SETUP_CFG="$cfg_path"
    cat > "$cfg_path" <<EOF
[mutmut]
source_paths =
    $source_paths
mutants_dir = mutants/$name
$extra_copy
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

    local before_worktrees before_branches after_worktrees after_branches
    before_worktrees="$(git worktree list)"
    before_branches="$(git branch --list 'modulus/*')"

    if [ "${#filters[@]}" -gt 0 ]; then
        env -u MODULUS_CWD GIT_CEILING_DIRECTORIES="$PWD/mutants:$(pwd -P)/mutants" "$MUTMUT" run "${filters[@]}"
    else
        env -u MODULUS_CWD GIT_CEILING_DIRECTORIES="$PWD/mutants:$(pwd -P)/mutants" "$MUTMUT" run
    fi

    after_worktrees="$(git worktree list)"
    after_branches="$(git branch --list 'modulus/*')"
    if [ "$before_worktrees" != "$after_worktrees" ] || [ "$before_branches" != "$after_branches" ]; then
        echo "ERROR: mutation run '$name' modified git worktrees or modulus/* branches!" >&2
        if [ "$before_worktrees" != "$after_worktrees" ]; then
            echo "--- git worktree list before ---" >&2
            echo "$before_worktrees" >&2
            echo "--- git worktree list after ---" >&2
            echo "$after_worktrees" >&2
        fi
        if [ "$before_branches" != "$after_branches" ]; then
            echo "--- git branch --list 'modulus/*' before ---" >&2
            echo "$before_branches" >&2
            echo "--- git branch --list 'modulus/*' after ---" >&2
            echo "$after_branches" >&2
        fi
        exit 1
    fi

    echo "--- Surviving mutants ($name) ---"
    summarize_area "$name"
    rm -f "$cfg_path"
    CREATED_SETUP_CFG=""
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
                "modulus" \
                "modulus/core/resources/agent/budget.py" \
                "    tests/test_cost.py
    tests/test_invariants.py
    tests/test_context.py
    tests/test_agent_tools.py"
            ;;
        runs)
            run_area "runs" \
                "modulus" \
                "modulus/core/runs.py" \
                "    tests/test_runs.py
    tests/test_resume_properties.py
    tests/test_invariants.py
    tests/test_live.py
    tests/test_flow.py
    tests/test_replays.py
    tests/test_subflows.py"
            ;;
        flow)
            run_area "flow" \
                "modulus" \
                "modulus/core/resources/flow/*" \
                "    tests/test_flow.py
    tests/test_flow_properties.py
    tests/test_subflows.py
    tests/test_faults.py
    tests/test_invariants.py
    tests/test_live.py
    tests/test_replays.py
    tests/test_runs.py
    tests/test_agent_tools.py
    tests/test_human.py"
            ;;
        git_flow)
            if [ -e "code_tools" ]; then
                echo "error: code_tools already exists in repo root" >&2
                exit 1
            fi
            ln -s "modulus/templates/home/functions/code_tools" "code_tools"
            CREATED_SYMLINK="code_tools"
            run_area "git_flow" \
                "code_tools" \
                "code_tools/git_flow.py" \
                "    -p
    code_tools.git_flow
    -k
    check or baseline
    tests/test_coder.py" \
                '*x_check__mutmut*' '*x_baseline__mutmut*'
            rm -f "code_tools"
            CREATED_SYMLINK=""
            ;;
        *)
            echo "Unknown target: $target (expected: budget, runs, flow, git_flow)" >&2
            exit 2
            ;;
    esac
done
