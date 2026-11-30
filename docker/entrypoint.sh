#!/usr/bin/env bash
# Starts the example in $EXAMPLE: brings up Ollama if its config uses a local one,
# pulls the models it needs (`modulus apply`), then serves it (`modulus run`).
#
# PULL_ONLY=1 stops after pulling models (used at build time to bake them in).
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

# Does any provider point at an Ollama server on this machine (the container)?
uses_local_ollama=$(python - <<'EOF'
import tomllib
from urllib.parse import urlparse

with open("modulus.toml", "rb") as f:
    config = tomllib.load(f)

for provider in config.get("provider", {}).values():
    if provider.get("type") != "ollama":
        continue
    host = urlparse(provider.get("base_url", "http://localhost:11434")).hostname
    if host in ("localhost", "127.0.0.1", "0.0.0.0"):
        print("yes")
        break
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
    if ! echo "${devices}" | grep -q 'library=cuda'; then
        echo "==> WARNING: Ollama found no GPU and will run on the CPU (slow)." >&2
        echo "    On a Jetson: start the container with --runtime nvidia" >&2
        echo "    (and -e JETSON_JETPACK=<5|6> if the version above is wrong)" >&2
        if [ "${REQUIRE_GPU:-}" = "1" ]; then
            cat /tmp/ollama.log >&2
            exit 1
        fi
    fi

    echo "==> Pulling models (first run can take a while)"
    modulus apply
fi

if [ -n "${PULL_ONLY:-}" ]; then
    [ -n "${ollama_pid:-}" ] && kill "${ollama_pid}" && wait "${ollama_pid}" 2>/dev/null || true
    exit 0
fi

echo "==> Starting modulus"
exec modulus run
