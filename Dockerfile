# Runs one Modulus example, plus a local Ollama server when the example needs one.
#
#   docker build --build-arg EXAMPLE=ieee -t modulus-ieee .
#   docker run --rm -p 8080:8080 -v modulus-ollama:/root/.ollama modulus-ieee
#
# EXAMPLE is a folder under examples/. It's baked in as the default, and can be
# switched at run time with -e EXAMPLE=<folder> since every example is copied in.
#
# NVIDIA Jetson (JetPack 5/6): this image already includes Ollama's JetPack CUDA builds.
# Run it with the NVIDIA runtime; the JetPack version is inferred from the SoC (Orin -> 6,
# Xavier -> 5), or set it explicitly with -e JETSON_JETPACK=5|6:
#
#   docker run --rm --runtime nvidia -e REQUIRE_GPU=1 \
#     -p 8080:8080 -v modulus-ollama:/root/.ollama modulus-ieee
#
# REQUIRE_GPU=1 makes the container exit instead of quietly running on the CPU.
#
# Build with --build-arg PULL_MODELS=true to bake the example's Ollama models into the
# image (several GB), so the container can start with no internet access.

# grpcurl is used by the ieee example's gimbal/camera tools
FROM fullstorydev/grpcurl:v1.9.3 AS grpcurl

# Ubuntu with the ollama binary at /usr/bin/ollama (and CUDA libs, for Linux GPU hosts)
FROM ollama/ollama:0.12.6

ARG EXAMPLE=ieee
ARG PULL_MODELS=false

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

RUN if [ "$PULL_MODELS" = "true" ]; then PULL_ONLY=1 modulus-entrypoint; fi

EXPOSE 8080
ENTRYPOINT ["tini", "--", "modulus-entrypoint"]
