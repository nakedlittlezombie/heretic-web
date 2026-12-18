# heretic-web

A dark-mode web UI for the [Heretic](https://github.com/p-e-w/heretic) CLI —
run, monitor, and control **training-free language model modification**
(abliteration / censorship removal, anti-slop, anti-sycophancy) from the
browser, on your own GPU.

> **Heretic is a separate project** (AGPL-3.0-or-later by Philipp Emanuel
> Weidmann; upstream is archived). This repo contains only the web UI — the
> Heretic source is a gitignored build dependency that lives in `src/`.

## Features

- **Run lifecycle** — create runs (name, model, preset, mode), start/resume,
  stop, delete. Modes: `modify` (search the abliteration direction),
  `evaluate`, `reproduce`, `collect`.
- **Live console** — a real VT100 terminal streaming the Heretic CLI over a
  PTY, with an input bar and a Ctrl-C / arrow-key d-pad.
- **Phase tracking** — `configured → optimizing → ready → action`, with a live
  status badge.
- **Trials** — the Optuna study in a table: objective per trial, hyperparams,
  best-trial highlighting.
- **Actions** — save the modified weights, upload to the Hugging Face Hub, or
  run benchmarks (PIQA, …) against the result.
- **Presets** — ships with Heretic's `config.*.toml` presets (default,
  classifier, emotions, nohumor, noslop, nosyco, piqa, terse).
- **In-app file browser** — pick model folders starting at the mounted models
  directory (`/models`), navigate anywhere in the container, broken symlinks
  are flagged instead of crashing the listing.
- **Config editor** — edit a run's `config.toml` directly from the UI.
- **GPU + token status** in the sidebar; HF token status so gated downloads
  just work.
- **Durable state** — run state is reconstructed from an event-sourced journal
  in each run directory, so container restarts/recreates lose nothing.

## Architecture

```mermaid
flowchart LR
  UI[Browser SPA\nstatic/app.js] -->|REST /api/*| SRV[server.py\nFastAPI]
  SRV -->|spawn + PTY| CLI[heretic CLI\n/app/.venv/bin/heretic]
  CLI -->|journal, checkpoints| RUN[(run dir\n/app/runs)]
  SRV -->|replay events| RUN
  CLI -->|weights| MODELS[(HF cache /hf\nlocal models /models)]
```

`server.py` spawns the Heretic CLI as a subprocess attached to a PTY and
streams terminal output to the browser. Execution is two-stage: the
**optimizing** phase (abliteration search via Optuna) hands off to the
**action** phase (save / upload / benchmark). Everything a run produces lands
in its directory on the `runs` volume.

## Requirements

- Docker Engine + Compose v2
- NVIDIA driver + [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
  for GPU runs (CPU-only works too — delete the `deploy` block in the compose
  file)
- Linux x86_64 (the image uses CUDA 12.6 PyTorch wheels)

Sanity check:

```bash
nvidia-ctk --version
docker info 2>/dev/null | grep -i runtimes   # should list `nvidia`
```

## Quick start (prebuilt image)

```bash
git clone https://github.com/nakedlittlezombie/heretic-web.git
cd heretic-web
cp .env.example .env        # set MODELS_DIR (required); HF_TOKEN optional
docker compose up -d        # pulls nakedzombie/heretic-web from Docker Hub
```

Open `http://localhost:8285` (or your `HERETIC_WEB_PORT`).

## Building from source (dev)

Heretic itself is a gitignored build dependency:

```bash
git clone https://github.com/p-e-w/heretic src
docker compose -f docker-compose-dev.yml up --build -d
```

The dev compose builds and tags the image as `nakedzombie/heretic-web:latest`
— the same name the production compose pulls. Publish it with:

```bash
docker push nakedzombie/heretic-web
```

## Configuration (`.env`)

Compose reads `.env` automatically; every value is optional except
`MODELS_DIR`. Defaults below are the ones baked into the compose files.

| Variable | Default | Purpose |
| --- | --- | --- |
| `HERETIC_WEB_PORT` | `8285` | Port the UI listens on (host and container) |
| `RUNS_DIR` | `/home/naked/ai/heretic/runs` | Run artifacts: `config.toml`, Optuna journals, checkpoints, outputs |
| `HF_CACHE_DIR` | `/home/naked/ai/LLModels` | Hugging Face cache, mounted at `/hf` (`HF_HOME`) — model downloads persist |
| `MODELS_DIR` | *(required)* | Host folder with local HF-format models → mounted at `/models`, starting point of the in-app file browser |
| `STRATA_MODELS_DIR` | `/home/naked/StrataModels` | Compat mount: target of the `LLModels/StrataModels` symlink (see [model paths](#picking-models)) |
| `HF_TOKEN` | *(empty)* | Token for gated / private Hugging Face models |

## Mounts

| Host (env var) | Container | Contents |
| --- | --- | --- |
| `RUNS_DIR` | `/app/runs` | One directory per run |
| `HF_CACHE_DIR` | `/hf` | HF hub cache (`HF_HOME`) |
| `MODELS_DIR` | `/models` | Local models + file-browser root |
| `STRATA_MODELS_DIR` | same absolute path | Symlink-target compat (see below) |

## Picking models

- **HF format only**: the folder needs a `config.json` with a `model_type`
  key, tokenizer files, and safetensors shards. Heretic is
  transformers-based — **GGUF / llama.cpp exports will not load**.
- **File browser**: *New run → 📁 Browse* opens the browser at `/models`.
  `↑ up` walks toward `/` (the whole container filesystem is browsable),
  `⌂ models` jumps back to the root. Click a folder to enter it,
  double-click (or **Use this folder**) to select it.
- **HF repo ids** (`meta-llama/Llama-3.2-1B`) can be typed directly — the
  model downloads into the cache on first run.
- **Symlink gotcha**: bind mounts do *not* follow symlinks that leave the
  mounted tree. If `/hf/SomeModels` is a symlink to a host directory outside
  the mounts, the path dangles inside the container and transformers falls
  back to repo-id validation (`OSError: Repo id must be in the form
  'repo_name'…`). Mount the symlink target at its same absolute path — that's
  what `STRATA_MODELS_DIR` does here.

## API

| Endpoint | Purpose |
| --- | --- |
| `GET /api/status` | GPU, Heretic availability, HF token status, dirs, presets |
| `GET /api/fs?path=` | Directory listing for the file browser (defaults to `MODELS_DIR`) |
| `GET / POST /api/runs` | List / create runs |
| `GET /api/runs/{id}` | Run metadata + phase |
| `PATCH /api/runs/{id}/config` | Edit `config.toml` |
| `POST /api/runs/{id}/options` | Update quick options |
| `POST /api/runs/{id}/start` · `/stop` · `/input` | Control the CLI process |
| `DELETE /api/runs/{id}` | Delete a run directory |
| `GET /api/runs/{id}/trials` · `/log` · `/files` | Trials, console log, output files |
| `POST /api/runs/{id}/action` | Save / upload / benchmark |
| `GET /api/presets`, `/api/presets/{name}`, `/api/benchmarks` | Preset + benchmark catalogs |
| `PUT /api/settings` | Server settings |

## Troubleshooting

- **`OSError: Repo id must be in the form 'repo_name' or 'namespace/repo_name'`**
  — the model path isn't visible inside the container (typo, unmounted dir, or
  a symlink leaving the mounted tree). Check with
  `docker compose exec heretic-web ls <path>`.
- **`ValueError: Unrecognized model … Should have a model_type key`** — the
  folder isn't HF format (e.g. a GGUF export). Point at an HF-format dir.
- **No GPU in the sidebar** — check `docker info | grep -i runtimes` lists
  `nvidia`; install the NVIDIA Container Toolkit if not.
- **Health** — `docker compose ps` shows a healthcheck that polls
  `/api/status` every 30 s.

## Repository layout

```
server.py                 FastAPI backend: PTY driver, journal replay, REST API
static/                   SPA (index.html, app.js, style.css)
Dockerfile                python:3.12-slim + CUDA 12.6 torch + Heretic from src/
docker-compose.yml        production — pulls nakedzombie/heretic-web
docker-compose-dev.yml    dev — builds the image locally
.env.example              template for .env (ports, dirs, token)
src/                      Heretic source — gitignored; clone p-e-w/heretic
```

## Credits

- [Heretic](https://github.com/p-e-w/heretic) — Philipp Emanuel Weidmann,
  AGPL-3.0-or-later. Upstream repository is archived (see issue #601); the
  vendored copy under `src/` keeps its license.
- Web UI — [nakedlittlezombie](https://github.com/nakedlittlezombie).