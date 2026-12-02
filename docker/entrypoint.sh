#!/usr/bin/env bash
# Starts the example in $EXAMPLE: brings up Ollama if its config uses a local one,
# pulls the models it needs (`modulus apply`), then serves it (`modulus run`).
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
    # Keep going if a pull fails: the editor's Run applies again and shows why in its console
    modulus apply || echo "==> WARNING: modulus apply failed (see above); requests using a missing model will fail" >&2
fi

MODE="${MODULUS_MODE:-editor}"

if [ "${MODE}" = "serve" ]; then
    echo "==> Starting modulus"
    exec modulus run
fi

if [ "${MODE}" != "editor" ]; then
    echo "MODULUS_MODE must be 'editor' or 'serve', not '${MODE}'" >&2
    exit 1
fi

# Editor mode: the node editor (`modulus config`), which starts `modulus run` itself so its
# Chat can talk to it. EDITOR_HOST=0.0.0.0 (the default here) makes it reachable from other
# machines at http://<this machine's IP>:4815, so anyone on the network can edit and run the
# config; set EDITOR_HOST=127.0.0.1 to allow only local / SSH-tunnel access.
# EDITOR_ALLOW_HOSTS adds hostnames to accept besides IP addresses (space-separated).
EDITOR_PORT="${EDITOR_PORT:-4815}"
EDITOR_HOST="${EDITOR_HOST:-0.0.0.0}"
editor_args=(--no-open --port "${EDITOR_PORT}" --host "${EDITOR_HOST}")
for name in ${EDITOR_ALLOW_HOSTS:-}; do editor_args+=(--allow-host "${name}"); done
echo "==> Starting the editor on ${EDITOR_HOST}:${EDITOR_PORT}"
modulus config "${editor_args[@]}" &
editor_pid=$!
# tini sends SIGTERM here on `docker stop`: pass it on so the editor stops its deployment cleanly
trap 'kill -TERM "${editor_pid}" 2>/dev/null' TERM INT

python - "${EDITOR_PORT}" "${EDITOR_AUTORUN:-1}" <<'EOF'
# Wait for the editor, then press Run so the deployment is up without anyone opening the UI
import json, sys, time, urllib.error, urllib.request

port, autorun = sys.argv[1], sys.argv[2] == "1"
base = f"http://localhost:{port}"
for _ in range(60):
    try:
        urllib.request.urlopen(base + "/api/state", timeout=2)
        break
    except Exception:
        time.sleep(0.5)
else:
    sys.exit("The editor did not come up")

if autorun:
    request = urllib.request.Request(base + "/api/run", data=json.dumps({"action": "start"}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        state = json.load(urllib.request.urlopen(request, timeout=10))
        print(f"==> Deployment {state.get('state')} on port {state.get('port')}"
              " (its output is in the editor's console)", flush=True)
    except urllib.error.HTTPError as e:
        # The editor explains why it couldn't start the deployment in the response body
        try:
            reason = json.load(e).get("error") or e.reason
        except Exception:
            reason = e.reason
        print(f"==> Couldn't start the deployment: {reason}", flush=True)
        print("    Fix that, then press Run in the editor (or restart the container).", flush=True)
    except Exception as e:
        print(f"==> Couldn't start the deployment: {e}", flush=True)
EOF

# `wait` returns early when a trapped signal arrives; wait again for the editor to finish cleanup
wait "${editor_pid}" || true
wait "${editor_pid}" 2>/dev/null || true
