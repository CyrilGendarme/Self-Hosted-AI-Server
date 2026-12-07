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

## This machine

The original plan assumed an Ubuntu laptop with an Intel GPU. This one is **Windows 11**,
AMD Ryzen 7 7730U with integrated **Radeon (Vega)** graphics, 15 GB RAM, ~108 GB free on C:.
So:

- Docker Desktop (WSL2) runs the infrastructure; Ollama and ComfyUI run **natively on Windows**
  and the containers reach them at `host.docker.internal`.
- No CUDA, no Intel XPU. Ollama runs on CPU (try `OLLAMA_VULKAN=1` for its experimental
  Vulkan backend on the iGPU). ComfyUI runs on CPU, or on the iGPU through DirectML.
  Expect an SD 1.5 512×512 image in ~1-3 min on CPU; video is a "start it and come back" job.
- Models that fit: `qwen3:4b` (~2.5 GB) as default, `qwen3:8b` (~5 GB) if RAM allows.
- Note: the request said `~/Desktop/ProjectITS`; that folder doesn't exist, the project is in
  `~/Desktop/ProjetsIT/SelfHostedIAServer` next to the other services.

## Setup order

Do it in this order; each step works and can be checked before the next.

### 1. Docker infrastructure prerequisites

Docker Desktop running, then the shared network and Postgres (once):

```powershell
docker network create vps_microservices      # if it doesn't exist yet
cd ..\standalone-postgresql-container; docker compose up -d; cd ..\SelfHostedIAServer
```

### 2. Settings

```powershell
Copy-Item .env.example .env
```

Defaults: API on `127.0.0.1:8000` only, outputs in `./data/outputs`, engines on the host.

### 3. Database in the shared Postgres

```powershell
.\scripts\register-postgres-db.ps1
```

Adds `DB_NAME_N=jarvis` / user / generated password to
`standalone-postgresql-container/init_db_creation/.env.db_secrets`, restarts the `postgres`
container (its init script creates the database), and writes `JARVIS_DATABASE_URL` in `.env`.
JARVIS creates its tables (`jarvis_jobs`, `jarvis_api_keys`) at startup.

### 4. Ollama (LLM)

Install the Windows app from <https://ollama.com/download>, then:

```powershell
ollama pull qwen3:4b
ollama run qwen3:4b "Hello JARVIS, introduce yourself."
```

It listens on `127.0.0.1:11434`; Docker Desktop forwards `host.docker.internal` to it. Keep it
off the LAN: the gateway is the only way in.

### 5. Start JARVIS

```powershell
docker compose up -d --build
.\scripts\create-key.ps1 my-first-app            # prints the key once
.\scripts\create-key.ps1 admin -Admin            # admin: raw workflows, sees every job
```

Open <http://localhost:8000/docs>. Check: `GET /health`, then `GET /api/v1/engines` with the key.

### 6. ComfyUI (images, edits, video)

The Windows portable build is the simplest (<https://github.com/comfyanonymous/ComfyUI/releases>,
`ComfyUI_windows_portable`); run `run_cpu.bat`, or set it up for the AMD iGPU with DirectML
(`pip install torch-directml`, then `python main.py --directml`). Benchmark both and keep the faster.

It must listen on `127.0.0.1:8188` (default). One model to start, SD 1.5 (~4 GB), into
`ComfyUI/models/checkpoints/`: `v1-5-pruned-emaonly.safetensors`
(<https://huggingface.co/Comfy-Org/stable-diffusion-v1-5-archive>). Another checkpoint: set
`JARVIS_COMFYUI_DEFAULT_CHECKPOINT` or send `"checkpoint"` per request.

Video (AnimateDiff) needs the custom nodes **ComfyUI-AnimateDiff-Evolved** and
**ComfyUI-VideoHelperSuite** (ComfyUI Manager) and a motion module (`mm_sd_v15_v2.ckpt`,
~1.8 GB) in `models/animatediff_models`. Optional, last.

### 7. Speech: Whisper and Piper

Nothing to install: they run inside `worker-audio`. Whisper downloads its model on the first
transcription (`small`, ~460 MB, into `./models/whisper`). Piper needs a voice:

```powershell
.\scripts\download-piper-voice.ps1 en_US-lessac-medium     # ~60 MB
.\scripts\download-piper-voice.ps1 fr_FR-siwis-medium      # French
```

### 8. Check everything

```powershell
.\scripts\smoke-test.ps1 -Key jv_...
```

Chat, image, TTS, then STT on the TTS output; offline engines are skipped.

### Later (from the plan, not needed now)

Kdenlive and Blender are desktop apps (install them normally on Windows; `/api/v1/3d` is not
built). InvokeAI: optional creative UI, check its AMD/Windows support first. Prometheus/Grafana,
Caddy, Keycloak, LangGraph: when the platform is in use.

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
- **R2-storage** (Garage): once it runs (its README; locally `CADDY_TLS=internal`), from its folder:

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
  `JARVIS_PUBLIC_BASE_URL=http://<laptop-ip>:8000`), and allow port 8000 on the Windows
  firewall for the private profile only. Redis, Postgres, Ollama and ComfyUI stay unexposed.
- Not on the internet as is: put it behind a VPN (Tailscale/WireGuard) or an HTTPS reverse proxy.
- Keys: `docker compose exec api python -m jarvis.cli list-keys | revoke-key <name>`.
  Non-admin keys see only their own jobs and files, and can only use templates.

## Adding another machine (plan "B")

Engines are URLs: a GPU workstation later runs ComfyUI/Ollama and you point
`JARVIS_COMFYUI_URL` / `JARVIS_OLLAMA_URL` at it, or runs a Celery worker for the `comfy`
queue against this Redis. Applications don't change.

## Development

```powershell
python -m venv .venv; .\.venv\Scripts\pip install -e ".[dev]"
.\.venv\Scripts\python -m pytest
```

Tests use SQLite, in-process (eager) Celery and mocked engines.

| Path | |
|---|---|
| `jarvis/main.py`, `jarvis/api/` | gateway and endpoints |
| `jarvis/worker.py` | Celery app, job runner, queues |
| `jarvis/engines/` | Ollama, ComfyUI (+ templates), Whisper, Piper adapters |
| `jarvis/db.py`, `jarvis/auth.py`, `jarvis/storage.py` | jobs/keys tables, API keys, local/S3 storage |
| `compose.yaml`, `compose.garage.yaml`, `Dockerfile` | containers |
| `scripts/` | Postgres registration, keys, Piper voices, smoke test |
