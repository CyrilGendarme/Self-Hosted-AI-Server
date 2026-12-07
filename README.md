# SelfHostedIAServer — JARVIS

A small self-hosted AI platform: one authenticated REST API in front of local AI engines.
Applications (web, mobile, automations) only talk to the gateway; the engines behind it can be
replaced or moved to another machine without changing them.

```
 apps ──HTTP + X-API-Key──► jarvis-api (FastAPI, :8000)
                              │ sync: chat ─────────────────────────► Ollama   (host :11434)
                              │ async: job row (Postgres) + Redis queue
                              ▼
                 Celery workers ─ llm   ───────────────────────────► Ollama
                                ─ comfy (1 at a time) ─────────────► ComfyUI  (host :8188)
                                ─ audio: faster-whisper + Piper in the worker (CPU)
                              │
                              ▼ outputs: ./data/outputs  or  R2-storage (Garage S3)
```

| Layer | Here |
|---|---|
| Gateway | FastAPI, API keys (hashed in the DB), OpenAPI docs at `/docs` |
| Engines | Ollama (LLM), ComfyUI (images, edits, AnimateDiff video), faster-whisper (STT), Piper (TTS) |
| Orchestration | Redis (broker) + Celery, one queue per engine family |
| Storage | jobs and keys in the **shared Postgres** (`standalone-postgresql-container`), files in a local folder or **R2-storage** (Garage) |
| Apps | anything that speaks HTTP |

## What is reused from your other projects

- **Postgres**: the `postgres` container of `standalone-postgresql-container`, on its
  `vps_microservices` network. JARVIS gets its own database and user, created the same way as
  your other ones (a `DB_NAME_N` entry, see setup step 3). No SQLite, no second Postgres.
- **Object storage**: `R2-storage` (Garage, S3 API) replaces the MinIO of the original plan.
  Optional: by default files go to `./data/outputs`, since R2-storage is not set up on this
  laptop yet (no `.env` there). Switch later with `compose.garage.yaml` (see "Storage").
- Redis is new (nothing existing provided one); it stays on JARVIS's private network.

## Linux and Windows

Everything installs and runs on both. Each script exists twice with the same name and options:
`scripts/<name>.sh` (bash, Linux) and `scripts\<name>.ps1` (PowerShell, Windows). The
containers, `.env` and the API are the same on both.

| | Linux | Windows |
|---|---|---|
| Docker | Docker Engine + compose plugin | Docker Desktop (WSL2 backend) |
| Ollama, ComfyUI | native, listening on the `docker0` address (e.g. `172.17.0.1`): reachable by the containers, not by the LAN | native, on `127.0.0.1`: Docker Desktop forwards `host.docker.internal` to it |
| Containers reach them at | `host.docker.internal` (mapped to the host by `extra_hosts: host-gateway`) | `host.docker.internal` |
| ComfyUI web UI | `http://172.17.0.1:8188` | `http://127.0.0.1:8188` |

Running the setup from WSL on a Windows machine whose Docker is Docker Desktop: use the
Windows (PowerShell) steps, or the Linux ones with `OLLAMA_LISTEN=127.0.0.1` / `COMFYUI_LISTEN=127.0.0.1`.

### GPUs

`scripts/check-system.(sh|ps1)` prints the CPU, RAM, disk and GPUs and suggests the `--gpu` /
`-Gpu` option for ComfyUI:

| GPU | ComfyUI (`install-comfyui`) | Ollama |
|---|---|---|
| NVIDIA (RTX 20 series and newer) | `nvidia` (CUDA 13), Linux and Windows | uses it automatically |
| AMD Radeon RX / PRO (recent) | `amd`: ROCm 7.2 on Linux; on Windows 11 AMD's ROCm wheels (the script links the steps) | ROCm-supported cards automatically |
| Intel Arc / recent Iris Xe | `intel` (XPU) | CPU (or Intel's IPEX-LLM build) |
| Integrated Radeon (e.g. Ryzen 7730U, Vega) | Windows: `directml`; Linux: `cpu` | CPU; try `OLLAMA_VULKAN=1` |
| none | `cpu` | CPU |

This laptop (LAPTOP-QMGE2VSP): Windows 11, Ryzen 7 7730U with integrated Radeon, 15 GB RAM,
~108 GB free. ComfyUI: `directml` or `cpu` (benchmark both), Ollama on CPU with `qwen3:4b`
(~2.5 GB; `qwen3:8b` ~5 GB if RAM allows). Expect an SD 1.5 512×512 image in about 1-3 min on
CPU; video is a "start it and come back" job. The original plan said `~/Desktop/ProjectITS`;
that folder doesn't exist, the project is in `~/Desktop/ProjetsIT/SelfHostedIAServer`.

## Setup order

Do it in this order; each step can be checked before the next. Commands: **Linux** first,
**Windows** second. Scripts that download big things ask first or need the model named.

### 0. What the machine has

```bash
scripts/check-system.sh
```
```powershell
.\scripts\check-system.ps1
```

Linux packages the scripts use: `sudo apt install -y git curl jq python3 python3-venv openssl`
(Fedora: `dnf install`). Windows: `winget install Git.Git Python.Python.3.12`.

### 1. Docker, shared network, Postgres

Linux: Docker Engine (<https://docs.docker.com/engine/install/>), then
`sudo usermod -aG docker $USER` and log in again. Windows: Docker Desktop, started.

```bash
docker network create vps_microservices      # once, if it doesn't exist
(cd ../standalone-postgresql-container && docker compose up -d)
```
```powershell
docker network create vps_microservices
cd ..\standalone-postgresql-container; docker compose up -d; cd ..\SelfHostedIAServer
```

### 2. Settings

```bash
cp .env.example .env && chmod 600 .env
```
```powershell
Copy-Item .env.example .env
```

Defaults: API on `127.0.0.1:8000` only, outputs in `./data/outputs`, engines on the host. The
same `.env` works on both systems.

### 3. Database in the shared Postgres

```bash
scripts/register-postgres-db.sh
```
```powershell
.\scripts\register-postgres-db.ps1
```

Adds `DB_NAME_N=jarvis` / user / generated password to
`standalone-postgresql-container/init_db_creation/.env.db_secrets`, restarts the `postgres`
container (its init script creates the database), and writes `JARVIS_DATABASE_URL` in `.env`.
JARVIS creates its tables (`jarvis_jobs`, `jarvis_api_keys`) at startup.

### 4. Ollama (LLM)

```bash
scripts/install-ollama.sh            # official installer + systemd override to listen on docker0
```
```powershell
.\scripts\install-ollama.ps1         # winget
```

Both offer to pull `qwen3:4b`. On Linux, use the CLI with `export OLLAMA_HOST=172.17.0.1:11434`
(the script prints the address). Test: `ollama run qwen3:4b "Hello JARVIS"`.

### 5. Start JARVIS

```bash
docker compose up -d --build
scripts/create-key.sh my-first-app           # prints the key once
scripts/create-key.sh admin --admin          # admin: raw workflows, sees every job
```
```powershell
docker compose up -d --build
.\scripts\create-key.ps1 my-first-app
.\scripts\create-key.ps1 admin -Admin
```

Open <http://localhost:8000/docs>. Check `GET /health`, then `GET /api/v1/engines` with the key.

### 6. ComfyUI (images, edits, video)

```bash
scripts/install-comfyui.sh --gpu cpu          # or nvidia | amd | intel; add --video for AnimateDiff
scripts/download-comfy-models.sh sd15         # SD 1.5 fp16, ~2 GB
scripts/start-comfyui.sh                      # keep it running (or a systemd unit / tmux)
```
```powershell
.\scripts\install-comfyui.ps1 -Gpu directml   # or cpu | nvidia | amd | intel; add -Video
.\scripts\download-comfy-models.ps1 sd15
.\scripts\start-comfyui.ps1
```

ComfyUI goes in `./engines/ComfyUI` with its own venv (`JARVIS_ENGINES_DIR` to put it
elsewhere). Windows alternative without Python: the `ComfyUI_windows_portable` release
(<https://github.com/Comfy-Org/ComfyUI/releases>), started on `127.0.0.1:8188`.

Video (optional, last): install with `--video` / `-Video` (AnimateDiff-Evolved and
VideoHelperSuite custom nodes), then `download-comfy-models animatediff` (~1.8 GB).

### 7. Speech: Whisper and Piper

Nothing to install: they run inside `worker-audio` on both systems. Whisper downloads its model
on the first transcription (`small`, ~460 MB, into `./models/whisper`). Piper needs a voice:

```bash
scripts/download-piper-voice.sh en_US-lessac-medium      # ~60 MB
scripts/download-piper-voice.sh fr_FR-siwis-medium       # French
```
```powershell
.\scripts\download-piper-voice.ps1 en_US-lessac-medium
```

### 8. Check everything

```bash
scripts/smoke-test.sh jv_...
```
```powershell
.\scripts\smoke-test.ps1 -Key jv_...
```

Chat, image, TTS, then STT on the TTS output; offline engines are skipped.

### Later (from the plan, not needed now)

Kdenlive and Blender are desktop apps: `sudo apt install kdenlive blender` /
`winget install KDE.Kdenlive BlenderFoundation.Blender` (`/api/v1/3d` is not built). InvokeAI:
optional creative UI, check its support for your GPU first. Prometheus/Grafana, Caddy,
Keycloak, LangGraph: when the platform is in use.

## API

Every `/api/v1` call needs `X-API-Key: <key>` (or `Authorization: Bearer <key>`).
Long work returns a **job** (`202`); poll `GET /api/v1/jobs/{id}` (add `?wait=30` to long-poll).

| Endpoint | |
|---|---|
| `POST /api/v1/chat` | LLM conversation, synchronous. `{"prompt": "..."}` or `{"messages": [...]}`, `model`, `system`, `options`, `think`; `"async": true` returns a job |
| `GET /api/v1/llm/models` | Ollama models installed |
| `POST /api/v1/images/generate` | text to image → job. `prompt`, `negative_prompt`, `width`, `height`, `steps`, `cfg`, `seed`, `checkpoint`, `template`, `params` |
| `POST /api/v1/images/edit` | multipart: `image` + `prompt`, `denoise` (0-1)… → job |
| `POST /api/v1/videos/generate` | text to video (AnimateDiff) → job. `frames`, `fps`… |
| `GET /api/v1/workflows` | ComfyUI templates and their parameters |
| `POST /api/v1/audio/transcribe` | multipart: `file` (+ `language`, `task`=transcribe/translate, `word_timestamps`) → job: text, segments, `.txt`, `.srt` |
| `POST /api/v1/audio/synthesize` | `{"text", "voice", "length_scale"}` → job: WAV |
| `GET /api/v1/audio/voices` | Piper voices installed |
| `GET /api/v1/jobs/{id}` · `GET /api/v1/jobs` · `DELETE /api/v1/jobs/{id}` | status / list / cancel |
| `GET /api/v1/files/{key}` | download an output (only the job's own key, or an admin) |
| `GET /api/v1/engines` | engines online, worker queues |
| `GET /health` | liveness, no key |

```powershell
$h = @{ "X-API-Key" = "jv_..." }
Invoke-RestMethod http://localhost:8000/api/v1/chat -Method Post -Headers $h `
  -ContentType application/json -Body '{"prompt":"Hello JARVIS"}'

$job = Invoke-RestMethod http://localhost:8000/api/v1/images/generate -Method Post -Headers $h `
  -ContentType application/json -Body '{"prompt":"a red fox in the snow"}'
Invoke-RestMethod "http://localhost:8000$($job.status_url)?wait=60" -Headers $h   # result.files[].url
```

```bash
curl -H "X-API-Key: jv_..." -F file=@memo.m4a -F language=fr http://localhost:8000/api/v1/audio/transcribe
```

A finished job:

```json
{"id": "…", "kind": "image_generate", "status": "succeeded",
 "result": {"files": [{"key": "jobs/…/00_img_00001_.png", "url": "http://localhost:8000/api/v1/files/jobs/…/00_img_00001_.png",
            "content_type": "image/png", "size": 412345}], "seed": 1234, "template": "txt2img_sd15"}}
```

### Workflow templates

ComfyUI workflows in API format with `{{placeholders}}`: built-in in `jarvis/workflows`
(`txt2img_sd15`, `img2img_sd15`, `animatediff_txt2vid`); yours in `./workflows` (same name =
replaces the built-in). Build a workflow in the ComfyUI UI, "Export (API)", replace the values
the API should fill by `"{{prompt}}"`, `"{{seed}}"`…, add a `meta` block (see the built-in ones).
Applications then call it with `"template": "<file name>"` and `"params": {...}`.

## Storage

- **local** (default): `./data/outputs/jobs/<job id>/…`. Another disk: `JARVIS_OUTPUTS_DIR`.
- **R2-storage** (Garage): once it runs (its README; locally `CADDY_TLS=internal`; its `r2s`
  script is bash: on Windows run it from WSL or Git Bash), from its folder:

  ```bash
  scripts/r2s key create jarvis
  scripts/r2s bucket create jarvis-outputs --max-size 50GB
  scripts/r2s grant jarvis-outputs jarvis
  ```

  then in `.env`: `JARVIS_STORAGE_BACKEND=s3`, the key in `JARVIS_S3_ACCESS_KEY_ID` /
  `JARVIS_S3_SECRET_ACCESS_KEY`, `COMPOSE_FILE=compose.yaml;compose.garage.yaml`, and
  `docker compose up -d`. JARVIS talks to `r2s-garage:3900` over R2-storage's Docker network;
  clients still download through `/api/v1/files/...`, so Garage stays private.

## Security and network

- The API is published on `127.0.0.1` only. For your LAN: `JARVIS_BIND=0.0.0.0` (and
  `JARVIS_PUBLIC_BASE_URL=http://<machine-ip>:8000`), then allow port 8000 from the LAN only:
  Linux `sudo ufw allow from 192.168.0.0/16 to any port 8000 proto tcp`; Windows firewall rule
  for the Private profile. Redis, Postgres, Ollama and ComfyUI stay unexposed.
- Not on the internet as is: put it behind a VPN (Tailscale/WireGuard) or an HTTPS reverse proxy.
- Keys: `docker compose exec api python -m jarvis.cli list-keys | revoke-key <name>`.
  Non-admin keys see only their own jobs and files, and can only use templates.

## Adding another machine (plan "B")

Engines are URLs: a GPU workstation later runs ComfyUI/Ollama and you point
`JARVIS_COMFYUI_URL` / `JARVIS_OLLAMA_URL` at it, or runs a Celery worker for the `comfy`
queue against this Redis. Applications don't change.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]" && .venv/bin/pytest
```
```powershell
python -m venv .venv; .\.venv\Scripts\pip install -e ".[dev]"; .\.venv\Scripts\python -m pytest
```

Tests use SQLite, in-process (eager) Celery and mocked engines.

| Path | |
|---|---|
| `jarvis/main.py`, `jarvis/api/` | gateway and endpoints |
| `jarvis/worker.py` | Celery app, job runner, queues |
| `jarvis/engines/` | Ollama, ComfyUI (+ templates), Whisper, Piper adapters |
| `jarvis/db.py`, `jarvis/auth.py`, `jarvis/storage.py` | jobs/keys tables, API keys, local/S3 storage |
| `compose.yaml`, `compose.garage.yaml`, `Dockerfile` | containers |
| `scripts/` | each as `.sh` and `.ps1`: system check, Ollama / ComfyUI install, models, Postgres registration, keys, Piper voices, smoke test |
