# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Runs one Modulus example, plus a local Ollama server when the example needs one.
#
#   docker build --build-arg EXAMPLE=ieee -t modulus-ieee .
#   docker run --rm -p 8090:8090 -v modulus-ollama:/root/.ollama modulus-ieee
#
# EXAMPLE is a folder under examples/. It's baked in as the default, and can be
# switched at run time with -e EXAMPLE=<folder> since every example is copied in.
#
# NVIDIA Jetson (JetPack 5/6): this image already includes Ollama's JetPack CUDA builds.
# Run it with the NVIDIA runtime; the JetPack version is inferred from the SoC (Orin -> 6,
# Xavier -> 5), or set it explicitly with -e JETSON_JETPACK=5|6:
#
#   docker run -d --name modulus --runtime nvidia --network host -e REQUIRE_GPU=1 \
#     --restart unless-stopped modulus-ieee
#
# REQUIRE_GPU=1 makes the container exit instead of quietly running on the CPU.
#
# Vector memories save to .modulus/memory next to the example's modulus.toml. Mount a volume
# there to keep them across container restarts: -v modulus-memory:/app/examples/ieee/.modulus
#
# By default the container runs `modulus run`, which serves every deployment in the example's
# deployments/ folder: their API endpoints, and the chat page at http://<host>:<port>/ (port 8090
# for ieee; set under [deployment] in each file). MODULUS_MODE=editor also starts the node editor (`modulus config`,
# port 4815) for editing the project; the editor doesn't run or chat with anything, so restart the
# container to run what was saved. With --network host the editor is at http://<host IP>:4815,
# open to anyone on that network; EDITOR_HOST=127.0.0.1 limits it to the host itself (reach it
# over an SSH tunnel).
#
# Build with --build-arg MODELS="qwen3:8b" (space-separated) to bake Ollama models into the image,
# so the container can start with no internet access. They're pulled in their own stage that
# doesn't depend on any project file, so code/config changes don't re-download them or create a
# new multi-GB layer to push. Any model the config uses that isn't baked in is pulled at startup.

# grpcurl is used by the ieee example's gimbal/camera tools
FROM fullstorydev/grpcurl:v1.9.3 AS grpcurl

# Ollama models to bake in. Only rebuilt when MODELS (or the Ollama version) changes.
FROM ollama/ollama:0.12.6 AS models
ARG MODELS=""
RUN set -e; mkdir -p /root/.ollama/models; \
    if [ -n "$MODELS" ]; then \
        ollama serve > /tmp/ollama.log 2>&1 & pid=$!; \
        for i in $(seq 1 60); do ollama list > /dev/null 2>&1 && break; sleep 0.5; done; \
        for model in $MODELS; do ollama pull "$model"; done; \
        kill "$pid"; \
    fi

# Ubuntu with the ollama binary at /usr/bin/ollama (and CUDA libs, for Linux GPU hosts)
FROM ollama/ollama:0.12.6

ARG EXAMPLE=ieee

LABEL org.opencontainers.image.title="modulus" \
      org.opencontainers.image.licenses="MPL-2.0"

# Models first: an unchanged model layer keeps the same digest, so pushes skip it
COPY --from=models /root/.ollama/models /root/.ollama/models

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv tini \
 && rm -rf /var/lib/apt/lists/*

COPY --from=grpcurl /bin/grpcurl /usr/local/bin/grpcurl

ENV VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    EXAMPLE=${EXAMPLE}

RUN python3 -m venv $VIRTUAL_ENV

# Install dependencies first so code edits don't reinstall them
WORKDIR /app
COPY pyproject.toml README.md ./
COPY modulus/__init__.py modulus/__init__.py
RUN pip install --no-cache-dir .

COPY modulus modulus
RUN pip install --no-cache-dir --no-deps .

COPY examples examples
COPY docker/entrypoint.sh /usr/local/bin/modulus-entrypoint
RUN chmod +x /usr/local/bin/modulus-entrypoint \
 && test -f "examples/${EXAMPLE}/modulus.toml" \
    || (echo "examples/${EXAMPLE}/modulus.toml not found" >&2 && exit 1)

EXPOSE 8090 4815
ENTRYPOINT ["tini", "--", "modulus-entrypoint"]
