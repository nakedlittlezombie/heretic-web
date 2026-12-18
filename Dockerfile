# syntax=docker/dockerfile:1

# =============================================================================
#  Heretic Web — dark-mode web UI that drives the Heretic CLI (GPU).
#
#  Base image is slim Python 3.12. CUDA 12.6 is provided by the PyTorch cu126
#  wheels (they pull the nvidia-*-cu12 runtime packages as dependencies), so NO
#  CUDA base image is required — the host only needs the NVIDIA *driver* plus
#  the NVIDIA Container Toolkit. GPU passthrough is wired up in
#  docker-compose.yml (deploy.resources.reservations.devices).
#
#  Build:  docker build -t nakedzombie/heretic-web .
#  Run:    docker compose -f docker-compose-dev.yml up --build   (build + start)
#          docker compose up -d                                 (pull published image)
# =============================================================================
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_CACHE_DIR=/root/.cache/uv \
    HF_HOME=/hf \
    HERETIC_WEB_HOST=0.0.0.0 \
    HERETIC_WEB_PORT=8285

# git: some source/editable builds shell out to it.  curl: container healthcheck.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# uv 0.13.15 — the same toolchain version used to build/lock this project on the host.
COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /usr/local/bin/uv

WORKDIR /app

# server.py locates the CLI at <project root>/.venv/bin/heretic, so build the
# venv there.  CUDA torch is installed first so this large layer is cached
# independently of the application code.
RUN uv venv /app/.venv --python 3.12
ENV PATH="/app/.venv/bin:${PATH}" \
    VIRTUAL_ENV="/app/.venv"

# PyTorch + torchvision, CUDA 12.6 build.  The cu126 index also carries every
# nvidia-*-cu12 runtime wheel, so a single --index-url resolves cleanly.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install \
      torch==2.14.1 \
      torchvision==0.29.1 \
      --index-url https://download.pytorch.org/whl/cu126

# Application + the Heretic source tree.  src/ is gitignored (third-party
# AGPL code): clone https://github.com/p-e-w/heretic into it before building.
# server.py reads its preset config.*.toml files from there at runtime.
# .dockerignore keeps out .venv, runs/, caches, and secrets.
COPY . .

# Heretic itself + the web-server dependencies.  torch/torchvision are already
# satisfied above, so the resolver keeps the cu126 builds instead of replacing
# them with CPU wheels.
#
# sentencepiece + tiktoken: Heretic does not declare these, but transformers
# needs whichever one a model's tokenizer is built on to convert a slow
# tokenizer to a fast one (Llama-2/Gemma/Mistral/T5 -> sentencepiece;
# GPT-2/Llama-3-style -> tiktoken).  Without them such models fail at load
# with "Couldn't instantiate the backend tokenizer ...".  (This does NOT make
# GGUF exports loadable — Heretic is transformers-only and needs an HF-format
# model folder: config.json + tokenizer files + safetensors.)
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install \
      "./src" \
      fastapi==0.168.3 \
      "uvicorn[standard]==0.58.0" \
      sentencepiece \
      tiktoken

RUN mkdir -p /app/runs /hf

EXPOSE 8285

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD curl -fsS "http://127.0.0.1:${HERETIC_WEB_PORT}/api/status" >/dev/null || exit 1

# /app/runs and /hf are meant to be volumes (mounted in docker-compose.yml) so
# run artifacts and downloaded models survive container recreation.
CMD ["python", "server.py"]