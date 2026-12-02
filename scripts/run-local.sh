#!/usr/bin/env bash
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Runs a Modulus example natively on a Mac (no Docker), the same way the container does:
# starts Ollama if the example needs it, pulls its models, then runs `modulus run`.
# Ollama runs natively here, so it uses the Apple GPU (Metal) and is much faster than Docker.
#
#   scripts/run-local.sh                      # runs examples/ieee
#   scripts/run-local.sh ollama-tools
#   scripts/run-local.sh --editor             # also opens the node editor (`modulus config`)
#   scripts/run-local.sh ollama-tools --editor
#
# `modulus run` serves the example's deployments/default.toml and opens its chat page in the
# browser. With --editor, the node editor runs beside it for editing the project; it doesn't run
# anything itself, so stop this script and run it again to serve what you saved.
# EDITOR_PORT sets the editor's port (default 4815).
#
# Needs: brew install ollama grpcurl uv   (grpcurl only for examples that call it, like ieee)
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

USE_EDITOR=0
EXAMPLE="${EXAMPLE:-ieee}"
for arg in "$@"; do
    case "${arg}" in
        --editor) USE_EDITOR=1 ;;
        -h|--help) awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "${BASH_SOURCE[0]}"; exit 0 ;;
        -*) echo "Unknown option: ${arg} (try --help)" >&2; exit 1 ;;
        *) EXAMPLE="${arg}" ;;
    esac
done

EXAMPLE_DIR="${REPO_ROOT}/examples/${EXAMPLE}"
OLLAMA_URL="http://localhost:11434"

if [ ! -f "${EXAMPLE_DIR}/modulus.toml" ]; then
    echo "No modulus.toml in examples/${EXAMPLE}. Available examples:" >&2
    for d in "${REPO_ROOT}"/examples/*/; do
        [ -f "${d}modulus.toml" ] && echo "  $(basename "$d")" >&2
    done
    exit 1
fi

# --- Python environment (repo's .venv, created/installed only when needed) ---
VENV="${REPO_ROOT}/.venv"
if [ ! -x "${VENV}/bin/python" ]; then
    echo "==> Creating ${VENV}"
    if command -v uv > /dev/null; then uv venv "${VENV}"; else python3 -m venv "${VENV}"; fi
fi
if ! "${VENV}/bin/python" -c "import modulus" 2> /dev/null; then
    echo "==> Installing modulus into ${VENV}"
    if command -v uv > /dev/null; then
        VIRTUAL_ENV="${VENV}" uv pip install -e "${REPO_ROOT}"
    else
        "${VENV}/bin/pip" install -e "${REPO_ROOT}"
    fi
fi
export PATH="${VENV}/bin:${PATH}"
export PYTHONUNBUFFERED=1

cd "${EXAMPLE_DIR}"
echo "==> Example: ${EXAMPLE}"

# --- What does this example need? (local Ollama? which port?) ---
read -r uses_local_ollama port < <(python - <<'EOF'
import glob
from pathlib import Path
from urllib.parse import urlparse
import tomlkit

local = "no"
for path in glob.glob("agents/*.toml"):
    config = tomlkit.parse(Path(path).read_text())
    for provider in config.get("provider", {}).values():
        if provider.get("type") == "ollama":
            host = urlparse(provider.get("base_url", "http://localhost:11434")).hostname
            if host in ("localhost", "127.0.0.1", "0.0.0.0"):
                local = "yes"

deployment = Path("deployments/default.toml")
config = tomlkit.parse(deployment.read_text()) if deployment.is_file() else {}
port = config.get("deployment", {}).get("port", 8080)
print(local, port)
EOF
)

if lsof -nP -iTCP:"${port}" -sTCP:LISTEN > /dev/null 2>&1; then
    echo "Port ${port} is already in use (a modulus Docker container, or another run?):" >&2
    lsof -nP -iTCP:"${port}" -sTCP:LISTEN >&2
    exit 1
fi

if grep -rqs grpcurl functions/ && ! command -v grpcurl > /dev/null; then
    echo "==> WARNING: this example's tools call grpcurl, which isn't installed (brew install grpcurl)" >&2
fi

# --- Ollama: reuse a running server, otherwise start one and stop it on exit ---
ollama_pid=""
cleanup() {
    if [ -n "${ollama_pid}" ] && kill -0 "${ollama_pid}" 2> /dev/null; then
        echo "==> Stopping the Ollama server this script started"
        kill "${ollama_pid}" 2> /dev/null || true
        wait "${ollama_pid}" 2> /dev/null || true
    fi
}
trap cleanup EXIT

if [ "${uses_local_ollama}" = "yes" ]; then
    if ! command -v ollama > /dev/null; then
        echo "Ollama isn't installed: brew install ollama" >&2
        exit 1
    fi

    if curl -fs "${OLLAMA_URL}/api/version" > /dev/null; then
        echo "==> Using the Ollama server already running at ${OLLAMA_URL}"
    else
        OLLAMA_LOG="${TMPDIR:-/tmp}/modulus-ollama.log"
        echo "==> Starting Ollama (log: ${OLLAMA_LOG})"
        ollama serve > "${OLLAMA_LOG}" 2>&1 &
        ollama_pid=$!
        for _ in $(seq 1 60); do
            curl -fs "${OLLAMA_URL}/api/version" > /dev/null && break
            kill -0 "${ollama_pid}" 2> /dev/null || { cat "${OLLAMA_LOG}" >&2; exit 1; }
            sleep 0.5
        done
        curl -fs "${OLLAMA_URL}/api/version" > /dev/null \
            || { echo "Ollama did not come up in 30s" >&2; cat "${OLLAMA_LOG}" >&2; exit 1; }
    fi

    echo "==> Pulling models (first run can take a while)"
    # Keep going if a pull fails: `modulus run` tries again and says why it can't start
    modulus apply || echo "==> WARNING: modulus apply failed (see above)" >&2
fi

if [ "${USE_EDITOR}" = "1" ]; then
    echo "==> Opening the editor on http://localhost:${EDITOR_PORT:-4815} (edits only: run this script again to serve changes)"
    modulus config --port "${EDITOR_PORT:-4815}" &
    editor_pid=$!
    stop_editor() { kill "${editor_pid}" 2> /dev/null || true; wait "${editor_pid}" 2> /dev/null || true; cleanup; }
    trap stop_editor EXIT
fi

echo "==> Starting modulus on http://localhost:${port} (Ctrl-C to stop)"
modulus run
