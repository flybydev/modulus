#!/usr/bin/env bash
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Starts the example in $EXAMPLE: brings up Ollama if any of its agents uses a local one,
# pulls the models it needs (`modulus apply`), then serves deployments/default.toml (`modulus run`).
# MODULUS_MODE=editor also starts the node editor (`modulus config`) beside it.
set -euo pipefail

EXAMPLE="${EXAMPLE:-ieee}"
EXAMPLE_DIR="/app/examples/${EXAMPLE}"

if [ ! -f "${EXAMPLE_DIR}/modulus.toml" ]; then
    echo "No modulus.toml in examples/${EXAMPLE}. Available examples:" >&2
    for d in /app/examples/*/; do
        [ -f "${d}modulus.toml" ] && echo "  $(basename "$d")" >&2
    done
    exit 1
fi

cd "${EXAMPLE_DIR}"
echo "==> Example: ${EXAMPLE}"

# Does any agent's provider point at an Ollama server on this machine (the container)?
uses_local_ollama=$(python - <<'EOF'
import glob
import tomllib
from urllib.parse import urlparse

local = False
for path in glob.glob("agents/*.toml"):
    with open(path, "rb") as f:
        config = tomllib.load(f)
    for provider in config.get("provider", {}).values():
        if provider.get("type") != "ollama":
            continue
        host = urlparse(provider.get("base_url", "http://localhost:11434")).hostname
        local = local or host in ("localhost", "127.0.0.1", "0.0.0.0")
print("yes" if local else "no")
EOF
)

if [ "${uses_local_ollama}" = "yes" ]; then
    # On a Jetson, Ollama has to be told the JetPack version to load the right CUDA build.
    # It can read /etc/nv_tegra_release, but that isn't in the container, so infer it from
    # the SoC: Orin (tegra234) -> JetPack 6, Xavier (tegra194) -> JetPack 5.
    if [ -z "${JETSON_JETPACK:-}" ] && [ ! -f /etc/nv_tegra_release ] && [ -r /proc/device-tree/compatible ]; then
        soc=$(tr '\0' ' ' < /proc/device-tree/compatible)
        case "${soc}" in
            *tegra234*) export JETSON_JETPACK=6 ;;
            *tegra194*) export JETSON_JETPACK=5 ;;
        esac
        [ -n "${JETSON_JETPACK:-}" ] && echo "==> Jetson detected, using JetPack ${JETSON_JETPACK} CUDA libraries"
    fi

    echo "==> Starting Ollama"
    ollama serve > /tmp/ollama.log 2>&1 &
    ollama_pid=$!

    for _ in $(seq 1 60); do
        ollama list > /dev/null 2>&1 && break
        if ! kill -0 "${ollama_pid}" 2>/dev/null; then
            echo "Ollama exited on startup:" >&2
            cat /tmp/ollama.log >&2
            exit 1
        fi
        sleep 0.5
    done
    ollama list > /dev/null 2>&1 || { echo "Ollama did not come up in 30s" >&2; cat /tmp/ollama.log >&2; exit 1; }

    # Ollama logs one "inference compute" line per device it will use
    devices=$(grep 'msg="inference compute"' /tmp/ollama.log || true)
    echo "${devices}" | sed -n 's/.*library=\([^ ]*\).*name=\("[^"]*"\|[^ ]*\).*total=\("[^"]*"\).*/==> Ollama device: \1 \2 (\3)/p'
    # Any device that isn't the CPU is a GPU (Ollama writes CUDA, cuda, ROCm, ... depending on version)
    if ! echo "${devices}" | grep -qiv 'library=cpu'; then
        echo "==> WARNING: Ollama found no GPU and will run on the CPU (slow)." >&2
        echo "    On a Jetson: start the container with --runtime nvidia" >&2
        echo "    (and -e JETSON_JETPACK=<5|6> if the version above is wrong)" >&2
        if [ "${REQUIRE_GPU:-}" = "1" ]; then
            cat /tmp/ollama.log >&2
            exit 1
        fi
    fi

    echo "==> Pulling models (first run can take a while)"
    # Keep going if a pull fails: `modulus run` tries again and says why it can't start
    modulus apply || echo "==> WARNING: modulus apply failed (see above)" >&2
fi

MODE="${MODULUS_MODE:-serve}"

if [ "${MODE}" = "serve" ]; then
    echo "==> Starting modulus"
    exec modulus run --no-open
fi

if [ "${MODE}" != "editor" ]; then
    echo "MODULUS_MODE must be 'serve' or 'editor', not '${MODE}'" >&2
    exit 1
fi

# Editor mode: the deployment (`modulus run`) plus the node editor (`modulus config`). The editor
# only edits the project; restart the container to run what was saved. EDITOR_HOST=0.0.0.0 (the
# default here) makes the editor reachable from other machines at http://<this machine's IP>:4815,
# so anyone on the network can edit the project; set EDITOR_HOST=127.0.0.1 to allow only local /
# SSH-tunnel access. EDITOR_ALLOW_HOSTS adds hostnames to accept besides IP addresses (space-separated).
EDITOR_PORT="${EDITOR_PORT:-4815}"
EDITOR_HOST="${EDITOR_HOST:-0.0.0.0}"
editor_args=(--no-open --port "${EDITOR_PORT}" --host "${EDITOR_HOST}")
for name in ${EDITOR_ALLOW_HOSTS:-}; do editor_args+=(--allow-host "${name}"); done

echo "==> Starting modulus"
modulus run --no-open &
run_pid=$!
echo "==> Starting the editor on ${EDITOR_HOST}:${EDITOR_PORT}"
modulus config "${editor_args[@]}" &
editor_pid=$!

# tini sends SIGTERM here on `docker stop`: pass it on to both
stop_all() { kill -TERM "${run_pid}" "${editor_pid}" 2>/dev/null || true; }
trap stop_all TERM INT

# Keep the editor up if the deployment fails to start (so the config can be fixed), but stop
# when the editor exits. `wait` returns early when a trapped signal arrives.
wait "${editor_pid}" || true
stop_all
wait "${run_pid}" 2>/dev/null || true
wait "${editor_pid}" 2>/dev/null || true
