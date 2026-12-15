# Build on a machine with internet: dependencies are baked into the image.
# The resulting image runs without pulling anything at runtime (air-gapped lab).

FROM python:3.12-slim-bookworm

LABEL org.opencontainers.image.source=https://github.com/Stackvolve/restore-engine \
      org.opencontainers.image.licenses=MIT

# Empty: the app reads VERSION. Release builds pass the tag as a build arg.
ARG RESTORE_ENGINE_VERSION=
ARG RESTORE_ENGINE_GIT_REVISION=unknown

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    RESTORE_ENGINE_CONFIG=/app/config.docker.yaml \
    RESTORE_ENGINE_DATA_DIR=/app/data \
    RESTORE_ENGINE_VERSION=${RESTORE_ENGINE_VERSION} \
    RESTORE_ENGINE_GIT_REVISION=${RESTORE_ENGINE_GIT_REVISION}

WORKDIR /app

# Patch OS packages at build time; rebuild periodically so this layer picks up new fixes.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/
# Entrypoints: uvicorn main:app and python worker.py
COPY main.py worker.py VERSION ./
COPY static/ ./static/
COPY scripts/hash-password.py ./scripts/
COPY config.docker.example.yaml /app/config.docker.yaml
# SQLite database (default store); Compose mounts a volume here.
RUN mkdir -p /app/data

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=5)"
