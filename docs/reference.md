# JARVIS reference

Full documentation. The short version is the [README](../README.md).

A small self-hosted AI platform: one authenticated REST API in front of local AI engines.
Applications (web, mobile, automations) only talk to the gateway; the engines behind it can be
replaced or moved to another machine without changing them.

```
 apps ──HTTP + X-API-Key──► jarvis-api (host :18000 → container :8000)
                              │ sync: chat ─────────────────────────► Ollama   (host :11434)
                              │ async: job row (Postgres) + Redis queue
                              ▼
                 Celery workers ─ llm   ───────────────────────────► Ollama
                                ─ comfy (1 at a time) ─────────────► ComfyUI  (host :8188)
                                ─ audio: faster-whisper + Piper / Kokoro in the worker (CPU)
                              │
                              ▼ outputs: ./data/outputs  or  R2-storage (Garage S3)
```

| Layer | Here |
|---|---|
| Gateway | FastAPI, API keys (hashed in the DB), OpenAPI docs at `/docs` |
| Engines | Ollama (LLM), ComfyUI (images, edits, AnimateDiff video), faster-whisper (STT), Piper / Kokoro (TTS) |
| Orchestration | Redis (broker) + Celery, one queue per engine family; or a [fleet](#fleet-several-ai-servers) of AI servers, one queue per model / workflow |
| Storage | jobs and keys in Postgres (bundled, or a shared one), files in a local folder or S3 (**R2-storage** / Garage) |
| Apps | anything that speaks HTTP |

Standalone: a clone of this repository plus Docker is all a machine needs. Postgres and Redis
run in containers next to the gateway; nothing outside this folder is required.

## Install

```bash
./install.sh                    # Linux: asks at each optional step
./install.sh --yes              # same, with the defaults and no questions
```
```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1          # Windows
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Yes
```

Needs Docker first: Docker Engine + compose plugin on Linux
(<https://docs.docker.com/engine/install/>, then `sudo usermod -aG docker $USER` and log in
again), Docker Desktop with the WSL2 backend on Windows. ComfyUI also needs `git` and Python
3.11-3.14 (`sudo apt install -y git python3 python3-venv curl jq openssl`;
`winget install Git.Git Python.Python.3.12`).

The installer, in order:

1. checks the machine (CPU, RAM, disk, GPUs) and Docker / Compose 2.20+
2. creates `.env` from `.env.example`
3. sets up the bundled Postgres with a generated password (container `jarvis-db`)
4. installs Ollama (native, or in Docker with `--ollama docker`) and pulls the default
   `qwen3:4b-instruct` model (choose another size with `--model-tier`)
5. installs ComfyUI with the PyTorch build for the detected GPU, and the SD 1.5 checkpoint
6. downloads a Piper voice (`en_US-kristin-medium`); Kokoro downloads its model on first use
7. builds and starts the containers, waits for the API, downloads the Whisper model, and
   starts ComfyUI as a service (systemd unit `jarvis-comfyui` on Linux, needs sudo; logon task
   "JARVIS ComfyUI" on Windows, no admin rights)
8. creates an `admin` API key (printed once) and runs the smoke test

Running it again is safe: it keeps `.env`, the database password, existing keys, engines and
models, and only adds what is missing. Options (`./install.sh --help`, or the top of
`install.ps1`):

| Linux | Windows | |
|---|---|---|
| `--yes` | `-Yes` | defaults, no questions |
| `--ollama native\|docker\|skip` | `-Ollama ...` | where Ollama runs (native uses the GPU; docker is CPU only, no sudo) |
| `--model NAME`, `--no-pull` | `-Model`, `-NoPull` | Ollama model |
| `--model-tier small\|balanced\|powerful` | `-ModelTier ...` | install a preset model tier instead of the default (cannot combine with `--model`) |
| `--comfyui`, `--no-comfyui` | `-ComfyUI`, `-NoComfyUI` | images and video |
| `--gpu cpu\|nvidia\|amd\|intel` | `-Gpu ...\|directml` | PyTorch build for ComfyUI (default: detected) |
| `--video`, `--no-models` | `-Video`, `-NoModels` | AnimateDiff; skip the model downloads |
| `--storyboard` | `-Storyboard` | Qwen-Image 2.1 Turbo for [storyboards](#storyboards) (17.3 GB; also turns on `--video`) |
| `--no-service` | `-NoService` | don't start ComfyUI at boot / logon |
| `--voice NAME` (repeatable), `--no-voice` | `-Voice a,b`, `-NoVoice` | Piper voices |
| `--shared-postgres DIR`, `--bundled-postgres` | `-SharedPostgres DIR`, `-BundledPostgres` | database (see "Integrating") |
| `--offline [DIR]` | `-Offline [-OfflineDir DIR]` | install from an offline bundle (see below) |
| `--upgrade` | `-Upgrade` | move engines to the pinned versions (use `scripts/upgrade`) |
| `--no-start`, `--no-test` | `-NoStart`, `-NoTest` | configure only; skip the smoke test |

Choose the Ollama model size at install time with `--model-tier` (Linux) or `-ModelTier`
(Windows):

| Tier | Model installed | Approx. download | Best for |
|---|---|---:|---|
| `small` | `qwen3:1.7b` | 1.4 GB | Less memory and quicker, simpler responses |
| `balanced` | `qwen3:4b-instruct` | 2.5 GB | Default balance of quality and resource use |
| `powerful` | `qwen3:14b` | 9.3 GB | Higher-quality responses; allow at least 12 GB of available system memory |
| `writer-small` | `gemma4:e4b` | 6.6 GB | Natural French and English writing on a small machine; 6.5 GiB of RAM in use |
| `writer` | `gemma4:26b` | 18 GB | The most natural French and English; mixture of experts, runs on a CPU (8-12 words/s on the laptop below); 18 GiB of RAM in use, allow 24 GB |

For example, `./install.sh --model-tier powerful` or
`.\install.ps1 -ModelTier powerful`. This sets the JARVIS default model and pulls it during
installation if model downloads are accepted. To use any other Ollama model, pass its tag with
`--model NAME` / `-Model NAME` instead. When neither option is supplied, the installer keeps the
model already configured in `.env` (or uses the balanced default on a fresh install).

Then open <http://localhost:18000/docs>, and create one key per application:
`scripts/create-key.sh my-app` (`.\scripts\create-key.ps1 my-app`).

### Local test UI

Open <http://localhost:18000/ui/> while the server is running. Enter an API key to check
engine status and try chat, image generation/editing, video, audio, profiles, jobs and
training feedback. The 1080p video workflow is an upscaled 1920x1080 output, not native
1080p detail. Select Whisper `large-v3` for better transcription accuracy at higher memory
use and slower CPU speed; the audio container defaults to a 4 GB memory limit, configurable
with `JARVIS_AUDIO_MEMORY` in `.env` (raise it only if the host has enough RAM). Kokoro voices
are available with the `kokoro:` prefix; Piper remains the default. The first Kokoro synthesis
downloads model files into `./models/kokoro`. Several voices can be picked at once (Ctrl+click in
the voice list): the text is spoken once per voice, to compare them. Tick "Dialogue" to give each
line its own voice, written `voice: text` (e.g. `af_bella: Hello!`): the lines are joined into one
WAV, at the same loudness. The Language list filters the voices (45 Kokoro voices: English US/UK,
French, Spanish, Italian, Portuguese (Brazil), Hindi; plus the installed Piper voices). With a
language and no voice, that language's default voice speaks; the search box narrows long lists.
Each speaker of a multi-speaker Piper model is a voice of its own, `<model>#<speaker>`
(e.g. `en_GB-vctk-medium#p225`, `fr_FR-mls-medium#1840`). Every English and French Piper voice is
pinned in `requirements/piper-voices.lock` (36 models, best quality of each). The weak ones (low,
x_low, and those of `requirements/piper-voices-weak.txt`, with the reason) are not proposed, but
install by name. Those whose licence forbids commercial use (`jarvis/piper-voices-not-offered.txt`,
Lessac and Ryan among them) are neither proposed nor listed by the API, and never a default: a hub
whose `JARVIS_PIPER_DEFAULT_VOICE` is one of them uses `en_US-kristin-medium`, or
a Kokoro voice while a speech server of the fleet lacks it. Files already on a
machine stay, and still speak when named. This downloads the 22 others, about 1.6 GB:
`scripts/download-piper-voices.sh en fr` (`.ps1` on Windows), or `install.sh --voice-languages en,fr`
(`install.ps1 -VoiceLanguages en,fr`). One voice: `scripts/download-piper-voice.sh fr_FR-tom-medium`.
Other languages: `scripts/pin-piper-voices.sh en fr nl` rewrites the lock first.
The key is kept only in the current browser tab's session storage; the UI is served by the API,
so no separate frontend server or CORS configuration is needed.

ComfyUI service: `scripts/comfyui-service.sh install|remove|status|logs`
(`.\scripts\comfyui-service.ps1 install|remove|status`). Without it, start ComfyUI by hand
after a reboot: `scripts/start-comfyui.sh` (`.\scripts\start-comfyui.ps1`).

### Pinned versions

Two installs of the same commit get the same software, byte for byte where it can be checked:

| What | Pinned in | Checked by |
|---|---|---|
| Container images (Python base, Redis, Postgres, Ollama) | `compose.yaml`, `Dockerfile` (tag + digest) | Docker (digest) |
| Python packages of the images | `requirements/api.lock`, `requirements/audio.lock` | pip `--require-hashes` |
| Ollama | `versions.env`: `OLLAMA_VERSION` | SHA-256 of the install script (Linux) / `OllamaSetup.exe` (Windows) |
| ComfyUI, AnimateDiff-Evolved, VideoHelperSuite | `versions.env`: git commits | git (commit id) |
| PyTorch | `versions.env`: `TORCH_VERSION`, ... (exact `+cpu` / `+cu130` / ... build) | pip (exact version) |
| ComfyUI's Python packages | `requirements/comfyui-constraints.txt` | pip (exact versions) |
| SD 1.5, AnimateDiff model, Qwen-Image 2.1, ACE-Step 1.5, Piper voices | `versions.env`: Hugging Face revisions + SHA-256; English and French Piper voices: `requirements/piper-voices.lock` | the scripts (SHA-256) |
| Whisper `small` | `versions.env` (revision), `.env`: `JARVIS_WHISPER_REVISION` | Hugging Face (revision) |
| Intel GPU driver for `--gpu intel` on Linux (Level Zero, OpenCL, IGC, loader) | `versions.env`: `INTEL_*`, `LEVEL_ZERO_*` (release versions + SHA-256 of each `.deb`) | the scripts (SHA-256) |

Not pinned: the Ollama model tag (`qwen3:4b-instruct` can be republished), Kokoro weights
(downloaded by the library on first use), Piper voices outside `requirements/piper-voices.lock`
(downloaded at the pinned revision, without checksum), and the operating
system packages (Docker, git, Python).

Maintainers: `scripts/update-pins.sh` moves everything to the latest release, recomputes
digests, checksums and locks, and rewrites those files (`--torch X Y Z` to change PyTorch).
Review `git diff`, run an install, commit.

### Upgrade and uninstall

```bash
scripts/upgrade.sh              # git pull, then the installer in upgrade mode (keeps your choices)
scripts/uninstall.sh            # removes containers and the ComfyUI service, keeps data
scripts/uninstall.sh --purge    # also deletes database, outputs, models, engines, .env
```
```powershell
.\scripts\upgrade.ps1
.\scripts\uninstall.ps1 [-Purge]
```

### Offline install

For a machine without internet (or to install many machines from one download): on a machine
with internet and Docker, build a bundle; copy the `.tar`; extract and install.

```bash
scripts/bundle.sh --target linux --gpu cpu                 # dist/jarvis-offline-linux-cpu.tar
scripts/bundle.sh --target windows --gpu nvidia --video    # a Windows bundle, built on Linux
# on the target machine:
tar -xf jarvis-offline-linux-cpu.tar && cd jarvis-offline-linux-cpu && ./install.sh --offline
```
```powershell
.\scripts\bundle.ps1 -Gpu directml                         # on Windows, for Windows
# on the target machine:
tar -xf jarvis-offline-windows-directml.tar; cd jarvis-offline-windows-directml
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Offline
```

A bundle holds this repository and `offline/`: the container images (`images.tar`), the
ComfyUI sources and Python wheels for one GPU build and Python version (`--python`, default
3.12), the models, voices, Whisper, the Ollama model (and `OllamaSetup.exe` for Windows). Size:
~1.5 GB without ComfyUI and model, 8-12 GB with everything (CUDA wheels are large). A
Windows bundle built on Linux resolves its Python packages with `uv` for the Windows platform
(pip would evaluate platform markers for Linux). The target
needs Docker, and Python of the bundle's version for ComfyUI. Offline, Ollama runs in Docker on
Linux (the native installer needs internet); on Windows the bundled app is installed and
pointed at the bundled models.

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

Docker Desktop on Linux (no `docker0`): the installer detects it and uses `127.0.0.1`. From WSL
on a Windows machine whose Docker is Docker Desktop: use `install.ps1`, or `install.sh` with
`OLLAMA_LISTEN=127.0.0.1 COMFYUI_LISTEN=127.0.0.1`.

### CPU ceiling

On Linux with systemd, everything JARVIS runs for its jobs shares one systemd slice, `jarvis.slice`,
whose CPU quota is `JARVIS_CPU_PERCENT` (default 90) % of all the cores together. Whatever runs at
once, the machine keeps the rest. The value is never above 90: a higher one is read as 90; a lower one
is kept. Inside it:

- ComfyUI and Ollama: their services, or the `jarvis-ollama` container;
- the hub's containers (`JARVIS_CGROUP_PARENT` in `.env`);
- a fleet node's agent, run as the system service `jarvis-node` instead of cron, with all its workers:
  chat, text to speech, speech to text, voice cloning, and the Docker-mode worker containers.

`install.sh` and `scripts/fleet-worker.sh install` set it up with sudo. On a machine set up before:
`scripts/fleet-worker.sh limit-cpu`, once, in a terminal. It creates the slice, restarts ComfyUI and
Ollama inside it, moves the agent from cron to its service (running jobs finish first) and adds a
polkit rule: the user may start, stop and restart `jarvis-node` and `jarvis-comfyui` without sudo (the
node window's Connect, a hung ComfyUI), nothing else. `scripts/fleet-worker.sh leave` stops the service
and keeps it from starting at boot; `start` starts it again.

The node window shows the ceiling on its Overview, with what runs outside it. Its own downloads (model
packs, voices) cannot join the slice (only root puts a process there): they run at most at 90 % of one
core, at the lowest CPU and disk priority; its other commands run in a user scope at 90 % of the machine. Another ceiling: `JARVIS_CPU_PERCENT=80`, then `limit-cpu`
(or `install.sh`) again. Check: `systemctl show jarvis.slice -p CPUQuotaPerSecUSec` and
`systemd-cgls -u jarvis.slice`.

A fleet node is never without a ceiling, on any system. Its agent applies one when it starts, before
any worker, the hardest way the system allows, and logs it ("CPU ceiling: ..."); the Overview and
`jarvis_node_cli.py status` show it:

- **Linux, in `jarvis.slice`**: the slice (hard).
- **Linux, outside it** (cron, no sudo): the agent re-runs itself in a systemd user scope at 90 % of the
  machine (`systemd-run --user --scope -p CPUQuota=`), same pid; its workers and tunnel are in it (hard).
  Ollama and ComfyUI run as their own services: inside the ceiling only after `limit-cpu`.
- **Windows**: a job object with a hard CPU cap (90 % of the machine) holding the agent, its workers,
  and each minute the Ollama and ComfyUI processes listening on their local ports (hard). Commands the
  node window runs (installs, downloads) join the same job.
- **Docker-mode workers without the slice**: each container gets `--cpus` = 90 % of the cores.
- **Everywhere, also as the fallback** (macOS, no user systemd): workers get `OMP_NUM_THREADS`,
  `MKL_NUM_THREADS` and `OPENBLAS_NUM_THREADS` at 90 % of the logical cores, and Ollama's generation
  threads are capped the same way (`JARVIS_OLLAMA_MAX_THREAD`; its default stays one per physical core,
  within the cap); the agent runs at a lower priority. A thread runs on at most one core, so the
  compute stays under 90 %; this is "soft" in the status, since other threads are not counted.

### GPUs

`scripts/check-system.(sh|ps1)` prints the CPU, RAM, disk and GPUs and the suggested `--gpu` /
`-Gpu` value, which the installer uses by default:

| GPU | ComfyUI (`install-comfyui`) | Ollama |
|---|---|---|
| NVIDIA (RTX 20 series and newer) | `nvidia` (CUDA 13), Linux and Windows | uses it automatically |
| AMD Radeon RX / PRO (recent) | `amd`: ROCm 7.2 on Linux (detected when ROCm is installed); on Windows 11 AMD's ROCm wheels (the script links the steps) | ROCm-supported cards automatically |
| Intel Arc, Core Ultra integrated Arc, recent Iris Xe | `intel` (XPU). On Linux without Intel's driver packages, the installer sets up a pinned user-space driver in `engines/intel-gpu-runtime` (no sudo) | CPU: see Performance |
| Integrated Radeon (e.g. Ryzen 7730U, Vega) | Windows: `directml`; Linux: `cpu` | CPU; try `OLLAMA_VULKAN=1` |
| none | `cpu` | CPU |

`directml` uses `torch-directml`, which locks an older PyTorch (2.4.1): it installs from its own
resolved set (`requirements/comfyui-constraints-directml.txt`, e.g. an older `kornia`). Recent
ComfyUI versions target newer PyTorch, so some nodes may fail on it; benchmark it against `cpu`.

Intel on Linux: the ComfyUI service gets the `render` group, so it reaches the GPU at boot
before anyone logs in. Run ComfyUI by hand only from a logged-in session, or add yourself to
the group (`sudo usermod -aG render $USER`). Switching an installed ComfyUI from `cpu` to
`intel`: `scripts/install-comfyui.sh --gpu intel --video`, then
`scripts/comfyui-service.sh install` (rewrites the service with the group) and restart it.

### Performance

Measured on an Intel Core Ultra 7 255H laptop (16 cores: 6 performance, 8 efficiency, 2 low
power; Arc 140T integrated GPU; 62 GB RAM), through the API:

| Task | CPU | Intel GPU (`--gpu intel`) |
|---|---|---|
| Image SD 1.5, 512x512, 12 steps | 173 s | 6 s (15 s for the first after a start: warm-up) |
| Image SD 1.5, 512x512, 20 steps (default) | 1-3 min | 8-10 s |
| Image edit, 512x512, 12 steps | 179 s | 7 s |
| Video AnimateDiff, 8 frames 256x256, 8 steps | 307 s | 15-19 s |
| Video AnimateDiff, 16 frames 512x512, 20 steps (default) | not run | 141 s |
| Image Qwen-Image 2.1 Turbo, 1024x768, 1 reference image, 8 steps | not run | 113-116 s (152 s for the first after a start) |
| Storyboard, 6 scenes 1024x768 + MP4 | not run | 734 s |
| Music ACE-Step 1.5, 30 s track, with planning (default) | 310 s (first run) | 30 s (first run, model loading included) |
| Music ACE-Step 1.5, 30 s track, `"audio_codes": false` | 118 s (first run) | - |
| Music ACE-Step 1.5, 60 s track, with planning / without | not run | 32 s / 8 s |
| Short video, 10 s 1080x1920 (5 Wan clips at 480x832, 20 steps, music, voice-over) | not run | 21.7-22.5 min (2 runs) |
| Video Wan 2.2 5B, 49 frames 832x480 (2 s), 20 steps, from an image | not run | 296 s (first run, model loading included; sampling 205 s, tiled decode about 45 s) |
| Chat `qwen3:4b-instruct`, short answer | 2-6 s; 1-3 s with 8 threads | - |
| Text `gemma4:e4b`, 70-160 words, 6 threads | 9-17 tok/s (load 7-13 s) | - |
| Text `gemma4:26b`, 80-180 words, 6 threads | 8-12 tok/s (load 22 s) | - |
| Text to speech, one sentence | 1 s | - |
| Speech to text, Whisper small, one sentence | 2 s | - |

LLM on this kind of machine:

- **Threads.** On hybrid CPUs Ollama's default thread count is slow. Generation speed of
  `qwen3:4b-instruct` (median of 4 interleaved runs): default 11.9 tok/s, 7 threads 17.0,
  8 threads 17.2 (+43%); 12 threads 5.8, 16 threads 3.2. Set `JARVIS_OLLAMA_NUM_THREAD` in
  `.env` (start from the number of performance cores and try a few values). A request
  or profile can still set `options.num_thread`. Gemma 4 depends on it much more: on this
  laptop `gemma4:26b` generated 12.0-12.7 tok/s with 6 threads and 5.4-6.8 with 8,
  `gemma4:e4b` 11.9-12.4 against 5.9-6.0, while `qwen3:4b-instruct` stayed at 16-20 either
  way (two interleaved rounds). Here: 6, the performance-core count.
- **Integrated GPU.** Ollama can run the model on the Arc iGPU (Vulkan), but generation is
  limited by the memory bandwidth both share: 11.4 tok/s on the iGPU against 12 on the CPU, with
  a slower load and more memory. Not worth it; a dedicated GPU is.
- **Keep-alive.** Ollama keeps the model loaded 30 min after the last request
  (`OLLAMA_KEEP_ALIVE` in `.env`; default of Ollama: 5 min). A cold start adds about 3 s.
- **Instruct models.** `qwen3:4b-instruct` needs ~2.5 GB of RAM and answers in seconds. Avoid
  thinking-only builds for chat on a CPU: `qwen3:4b` reasons before every answer, even with
  `"think": false` (on this machine 3-5 s for `qwen3:4b-instruct`, 54-343 s for `qwen3:4b`, same
  three short prompts). For such models the gateway asks for the reasoning apart and returns
  only the answer (the reasoning is in `thinking` unless the request said `"think": false`).

## Manual setup

What the installer does, step by step, if you prefer to run each part yourself. Commands:
**Linux** first, **Windows** second.

1. Machine: `scripts/check-system.sh` / `.\scripts\check-system.ps1`
2. Settings: `cp .env.example .env && chmod 600 .env` / `Copy-Item .env.example .env`. Set
   `JARVIS_DB_PASSWORD` to a random value and put the same value in `JARVIS_DATABASE_URL`
   (`openssl rand -hex 24`). Defaults: API on `127.0.0.1:18000` only, outputs in
   `./data/outputs`, engines on the host, bundled Postgres (`COMPOSE_PROFILES=db`).
3. Ollama: `scripts/install-ollama.sh` (official installer of the pinned release + systemd
   override to listen on `docker0`) / `.\scripts\install-ollama.ps1` (pinned `OllamaSetup.exe`,
   silent). On Linux, use the CLI with
   `export OLLAMA_HOST=172.17.0.1:11434` (the script prints the address).
4. Start: `docker compose up -d --build`, then `scripts/create-key.sh admin --admin`
   (`.\scripts\create-key.ps1 admin -Admin`). Check `GET /health`, then `GET /api/v1/engines`.
5. ComfyUI (in `./engines/ComfyUI` with its own venv; `JARVIS_ENGINES_DIR` to put it elsewhere):

   ```bash
   scripts/install-comfyui.sh --gpu cpu          # or nvidia | amd | intel; add --video for AnimateDiff
   scripts/download-comfy-models.sh sd15         # SD 1.5 fp16, ~2 GB (animatediff: ~1.8 GB)
   scripts/download-comfy-models.sh sdxl         # optional SDXL 1.0 base, ~6.5 GB
   scripts/comfyui-service.sh install            # at boot (or scripts/start-comfyui.sh by hand)
   ```
   ```powershell
   .\scripts\install-comfyui.ps1 -Gpu directml   # or cpu | nvidia | amd | intel; add -Video
   .\scripts\download-comfy-models.ps1 sd15
   .\scripts\download-comfy-models.ps1 sdxl       # optional SDXL 1.0 base, ~6.5 GB
   .\scripts\comfyui-service.ps1 install         # at logon (or .\scripts\start-comfyui.ps1)
   ```

   Windows alternative without Python: the `ComfyUI_windows_portable` release
   (<https://github.com/Comfy-Org/ComfyUI/releases>, not pinned), started on `127.0.0.1:8188`.
6. Speech: Whisper and Piper run inside `worker-audio`. Whisper's model (`small`, ~460 MB, into
   `./models/whisper`): `scripts/download-whisper-model.sh`, otherwise at the first
   transcription. Piper needs a voice:
   `scripts/download-piper-voice.sh en_US-kristin-medium` (~60 MB; French: `fr_FR-siwis-medium`).
7. Check: `scripts/smoke-test.sh jv_...` / `.\scripts\smoke-test.ps1 -Key jv_...` (chat,
   image, TTS, then STT on the TTS output; offline engines are skipped).

## Integrating with existing services

### A shared Postgres instead of the bundled one

For a machine that already runs the `postgres` container of `standalone-postgresql-container`
on the `vps_microservices` network:

```bash
./install.sh --shared-postgres ../standalone-postgresql-container
```
```powershell
.\install.ps1 -SharedPostgres ..\standalone-postgresql-container
```

This runs `scripts/register-postgres-db.(sh|ps1)`: it adds `DB_NAME_N=jarvis` / user /
generated password to that project's `init_db_creation/.env.db_secrets`, restarts its
`postgres` container (a few seconds of downtime for its other apps; its init script creates the
database) and writes `JARVIS_DATABASE_URL` in `.env`. The installer then adds
`compose.shared-postgres.yaml` to `COMPOSE_FILE` (joins `SHARED_NETWORK`) and removes the `db`
profile. Any other Postgres works too: set `JARVIS_DATABASE_URL` and remove `db` from
`COMPOSE_PROFILES`; the installer keeps such a URL. `--bundled-postgres` switches back.
JARVIS creates its tables (`jarvis_jobs`, `jarvis_api_keys`) at startup.

### R2-storage (Garage) for the outputs

Optional: files go to `./data/outputs` by default. Once R2-storage runs (its README; locally
`CADDY_TLS=internal`; its `r2s` script is bash: on Windows run it from WSL or Git Bash), from
its folder:

```bash
scripts/r2s key create jarvis
scripts/r2s bucket create jarvis-outputs --max-size 50GB
scripts/r2s grant jarvis-outputs jarvis
```

then in `.env`: `JARVIS_STORAGE_BACKEND=s3`, the key in `JARVIS_S3_ACCESS_KEY_ID` /
`JARVIS_S3_SECRET_ACCESS_KEY`, add `compose.garage.yaml` to `COMPOSE_FILE` (e.g.
`compose.yaml;compose.garage.yaml`), and `docker compose up -d`. JARVIS talks to
`r2s-garage:3900` over R2-storage's Docker network (`R2S_NETWORK`); clients still download
through `/api/v1/files/...`, so Garage stays private.

### Later (from the plan, not needed now)

Kdenlive and Blender are desktop apps: `sudo apt install kdenlive blender` /
`winget install KDE.Kdenlive BlenderFoundation.Blender` (`/api/v1/3d` is not built). InvokeAI:
optional creative UI, check its support for your GPU first. Prometheus/Grafana, Caddy,
Keycloak, LangGraph: when the platform is in use.

## API

Every `/api/v1` call needs `X-API-Key: <key>` (or `Authorization: Bearer <key>`).
Long work returns a **job** (`202`); poll `GET /api/v1/jobs/{id}` (add `?wait=30` to long-poll). A queued one says `behind_running: true` when a server is busy with another job and takes this one after it.
Every generation request takes an optional `profile` (see [Profiles and feedback](#profiles-and-feedback)).

| Endpoint | |
|---|---|
| `POST /api/v1/chat` | LLM conversation, synchronous. `{"prompt": "..."}` or `{"messages": [...]}`, `model`, `system`, `options`, `think`; `"async": true` returns a job. The answer carries a task uid, `id` |
| `GET /api/v1/llm/models` | Ollama models installed |
| `POST /api/v1/images/generate` | text to image → job. `prompt`, `negative_prompt`, `width`, `height`, `steps`, `cfg`, `seed`, `checkpoint`, `template`, `params` |
| `POST /api/v1/images/edit` | multipart: `image` + `prompt`, `denoise` (0-1)… → job |
| `POST /api/v1/storyboards` | `{"profile", "scenes": [...], "seed", "width", "height", "seconds_per_scene", "fps", "background"}` → job: `scene_NN.png` + `storyboard.mp4` (see [Storyboards](#storyboards)) |
| `POST /api/v1/profiles/{ref}/references` · `DELETE .../references/{name}` | multipart: `name` + `file` (or `from_file`: a job file key); voices also `language`, `consent=true` → the profile's references: images (image: up to 4; video: 1), a track (music), voices (tts: up to 8). See [Profiles with references](#profiles-with-references-same-look-sound-or-characters) |
| `POST /api/v1/videos/short` | a vertical short (1080x1920): 2 s Wan 2.2 clips chained from the profile's character, a voice-over of `script` (its own speech job), background music → one job. See [Short videos](#short-videos-tiktok-format) |
| `POST /api/v1/videos/generate` | text to video (AnimateDiff, or Wan 2.2 with `"template": "wan22_5b"`) → job. `frames`, `fps`, `width`, `height`, `template` (choose `animatediff_txt2vid_1080p` for an upscaled 1920x1080 file)… A video profile with a reference image: Wan 2.2 animates it |
| `POST /api/v1/music/generate` | music (ACE-Step 1.5) → job: MP3. `prompt` (style), `lyrics` (empty: instrumental), `language`, `duration` (5-600 s, default 60), `bpm`, `key` (`"A minor"`), `time_signature` (2, 3, 4, 6), `audio_codes`, `steps`, `seed` (see [Music](#music)) |
| `GET /api/v1/workflows` | ComfyUI templates and their parameters; `default`: used when a request names none |
| `POST /api/v1/audio/transcribe` | multipart: `file` (+ `language`, `task`=transcribe/translate, `model` such as `large-v3`, `word_timestamps`) → job: text, segments, `.txt`, `.srt` |
| `POST /api/v1/audio/synthesize` | `{"text", "voice", "length_scale"}` → job: WAV; select `kokoro:af_heart` for Kokoro, `qwen:fr-serena` for a studio voice (better, slower: see Fleet). `"voices": [...]` (up to 10): one WAV per voice. `"language": "fr"` without a voice: that language's default voice. `"lines": [{"voice", "text"}, ...]` (up to 200) + `pause_ms`: a dialogue in one WAV, with each line's start and end in seconds |
| `GET /api/v1/audio/voices` | Installed Piper voices and supported Kokoro voices, with language and gender; `?language=fr` filters; `languages` lists them all; cloned voices (`clone:<name>`) too |
| `POST /api/v1/audio/synthesize/clone` | multipart `file` (WAV, 3 to 30 s, one person) + `text`, `language`, `consent=true`, optional `exaggeration` (0.25-2), `cfg_weight` → job: the text in that voice (Chatterbox Multilingual, 23 languages) |
| `POST /api/v1/audio/clone-voices` | multipart `name`, `file` (WAV, 3 to 30 s), `language`, `consent=true`: a reference voice of this API key; then `"voice": "clone:<name>"` in `/audio/synthesize` (with `exaggeration`, `cfg_weight`). `GET` lists yours and those kept on the servers, `GET /{name}` the clip, `DELETE /{name}` |
| `GET /api/v1/jobs/{id}` · `GET /api/v1/jobs` · `DELETE /api/v1/jobs/{id}` | status / list / cancel |
| `GET /api/v1/files/{key}` | download an output (only the job's own key, or an admin) |
| `GET /api/v1/engines` | engines online, worker queues |
| `POST/GET /api/v1/profiles` · `GET/PATCH/DELETE /api/v1/profiles/{id or name}` | profiles: create, list (`?engine=`, `?model=`), read, change, delete |
| `POST/GET/DELETE /api/v1/feedback/{uid}` | ok/nok on a task of a training profile |
| `GET /api/v1/feedback` | training samples with their ok/nok (`?profile=`, `?ok=`, `?format=jsonl`) |
| `GET /health` | liveness, no key |

```powershell
$h = @{ "X-API-Key" = "jv_..." }
Invoke-RestMethod http://localhost:18000/api/v1/chat -Method Post -Headers $h `
  -ContentType application/json -Body '{"prompt":"Hello JARVIS"}'

$job = Invoke-RestMethod http://localhost:18000/api/v1/images/generate -Method Post -Headers $h `
  -ContentType application/json -Body '{"prompt":"a red fox in the snow"}'
Invoke-RestMethod "http://localhost:18000$($job.status_url)?wait=60" -Headers $h   # result.files[].url
```

```bash
curl -H "X-API-Key: jv_..." -F file=@memo.m4a -F language=fr http://localhost:18000/api/v1/audio/transcribe
```

A finished job:

```json
{"id": "…", "kind": "image_generate", "status": "succeeded",
 "result": {"files": [{"key": "jobs/…/00_img_00001_.png", "url": "http://localhost:18000/api/v1/files/jobs/…/00_img_00001_.png",
            "content_type": "image/png", "size": 412345}], "seed": 1234, "template": "txt2img_sd15"}}
```

### Profiles and feedback

A **profile** is a named preset for one engine and one model: the model plus settings. Several
profiles can use the same model ("brief", "french", "plc-expert"... all on `qwen3:4b-instruct`). A request names one
with `"profile": "<name or id>"` (a form field for the multipart endpoints). The profile fills in
what the request leaves empty; anything the request sets wins (for `options` and template `params`,
key by key).

| `engine` | used by | `model` is | `settings` |
|---|---|---|---|
| `llm` | `/chat` | Ollama model | `system`, `options`, `think` |
| `image` | `/images/generate`, `/images/edit` | ComfyUI checkpoint | `template`, `edit_template`, `prompt_template`, `params` |
| `video` | `/videos/generate` | ComfyUI checkpoint | `template`, `prompt_template`, `params` |
| `music` | `/music/generate` | (not used) | `template`, `prompt_template`, `params` |
| `tts` | `/audio/synthesize` | Piper voice | `language`, `length_scale`, `speaker_id` |
| `stt` | `/audio/transcribe` | Whisper size | `language`, `task`, `word_timestamps` |

Names are unique per engine. A profile belongs to the key that created it; admin keys see and
change all of them and can make one `"shared": true` (usable by every key).

```bash
H='X-API-Key: jv_...'
curl -H "$H" -H 'Content-Type: application/json' http://localhost:18000/api/v1/profiles -d '{
  "name": "brief", "engine": "llm", "model": "qwen3:4b-instruct", "training": true,
  "settings": {"system": "Answer in two sentences.", "options": {"temperature": 0.3}, "think": false}}'
curl -H "$H" -H 'Content-Type: application/json' http://localhost:18000/api/v1/chat \
  -d '{"prompt": "What is a PLC?", "profile": "brief"}'
# -> {"id": "<uid>", "profile": "brief", "feedback_url": "/api/v1/feedback/<uid>", "content": "...", ...}
```

**Feedback.** Every task has a uid: the `id` of the job, and of a synchronous chat answer too
(sync chats are now recorded as finished jobs, so `GET /api/v1/jobs/{uid}` shows them). When the
profile has `"training": true`, the task takes an ok/nok, right away or any time later, from the
key that ran it (or an admin):

```bash
curl -H "$H" -H 'Content-Type: application/json' http://localhost:18000/api/v1/feedback/<uid> -d '{"ok": false}'
```

Sending again replaces it; `DELETE` removes it. Only finished, successful tasks take feedback.
A task keeps the training state its profile had when it ran: switching training off later does
not close the feedback on earlier tasks. `GET /api/v1/profiles/{name}` shows the ok/nok counts.
`GET /api/v1/feedback?profile=brief&format=jsonl` exports the samples (input, output, ok) for
training, one JSON object per line; it still works with the id of a deleted profile.

### Profiles with references: same look, sound or characters

Files uploaded to a profile that every generation with it keeps. No training: the model gets them
with each request (reference conditioning), so the result follows them closely but not exactly.

| `engine` | References | Every request with the profile | Model |
|---|---|---|---|
| `image` | up to 4 images: characters, objects, style | keeps them (`qwen21` templates) | Qwen-Image 2.1 |
| `video` | 1 image: the character or scene | the video starts from it and animates it (`wan22_5b`, chosen by default) | Wan 2.2 TI2V 5B |
| `music` | 1 track (MP3, WAV, FLAC, OGG) | takes its sound: timbre, instruments (planning off by default, ComfyUI's advice) | ACE-Step 1.5 |
| `tts` | up to 8 voices (WAV, 3 to 30 s, one person; `language`, `consent=true`) | spoken by cloning: no voice named = the first; `clone:<name>` = another (a dialogue between characters with `lines`) | Chatterbox Multilingual |

```bash
# a speech profile with two characters, then a dialogue
curl -X POST .../api/v1/profiles -H "$H" -H 'Content-Type: application/json' -d '{"name": "fox-story", "engine": "tts"}'
curl -X POST .../api/v1/profiles/fox-story/references -H "$H" -F name=narrator -F file=@narrator.wav -F language=fr -F consent=true
curl -X POST .../api/v1/profiles/fox-story/references -H "$H" -F name=fox -F file=@fox.wav -F language=fr -F consent=true
curl -X POST .../api/v1/audio/synthesize -H "$H" -H 'Content-Type: application/json' -d '{"profile": "fox-story",
  "lines": [{"voice": "clone:narrator", "text": "Il était une fois un renard."}, {"voice": "clone:fox", "text": "Bonjour !"}]}'

# a video profile: the fox of an image job, animated
curl -X POST .../api/v1/profiles -H "$H" -H 'Content-Type: application/json' -d '{"name": "fox-video", "engine": "video",
  "settings": {"prompt_template": "{prompt}. Flat 2D cartoon animation"}}'
curl -X POST .../api/v1/profiles/fox-video/references -H "$H" -F name=fox -F from_file=jobs/<job id>/<file>.png
curl -X POST .../api/v1/videos/generate -H "$H" -H 'Content-Type: application/json' -d '{"profile": "fox-video", "prompt": "the fox waves"}'

# a music profile: the sound of your theme
curl -X POST .../api/v1/profiles -H "$H" -H 'Content-Type: application/json' -d '{"name": "brand-sound", "engine": "music"}'
curl -X POST .../api/v1/profiles/brand-sound/references -H "$H" -F name=theme -F file=@theme.mp3
curl -X POST .../api/v1/music/generate -H "$H" -H 'Content-Type: application/json' -d '{"profile": "brand-sound", "prompt": "calm intro"}'
```

- **Rights.** Clone only voices you have permission for (the API asks `consent=true`), and give
  as references only images, tracks and likenesses you may use.
- **Measured** with a 30 s ACE-Step track as reference (same seed, style "background music"): the
  output's average spectrum moved from 0.86 to 0.38 (root-mean-square distance of log band energies)
  from the reference's; a rough measure, not a listening test.
- **Video on the Arc 140T iGPU:** a 2 s clip at 832x480 takes about 5 min (measured once, model
  loading included). It needs about 20 GB of free RAM while the models load (9.5 GB model, 6.4 GB
  text encoder): the iGPU shares system memory. The template decodes in tiles: decoding the whole
  clip at once (832x480, 49 frames) hung for hours on this iGPU, while 480x288 worked. ComfyUI says
  the model fits 8 GB of GPU memory with offloading; not measured here on a dedicated GPU.
- **Training** (a LoRA per profile, a closer match) is not built: it needs an NVIDIA GPU with 16 GB
  or more (ACE-Step's LoRA tutorial) and about an hour per profile.
- `POST /api/v1/profiles/{ref}/references` (multipart `name` + `file` or `from_file`; voices also
  `language` and `consent`), `DELETE .../references/{name}`; `GET /api/v1/profiles/{ref}` lists them.
  Same name: replaced.

### Storyboards

Cartoon scenes with the same character from one image to the next, joined into an MP4 slideshow.
Install the model with `install.sh --storyboard` (or `scripts/download-comfy-models.sh qwen21`):
[Qwen-Image 2.1 Turbo](https://huggingface.co/Comfy-Org/Qwen-Image-2.1), int8, 17.3 GB on disk.
Its license (Qwen research) does not allow commercial use: fine for local tests, check it before
anything else. Templates: `qwen21` (generate) and `qwen21_edit` (edit), up to 4 reference images.

1. Make the character once: `POST /api/v1/images/generate` with `"template": "qwen21"` and a prompt
   ending in "Remove the background, and output a PNG image" (the PNG then has a transparent background).
2. Create an image profile that fixes the style, and add the character as its reference:

   ```bash
   curl -X POST .../api/v1/profiles -H "X-API-Key: $KEY" -H 'Content-Type: application/json' -d '{
     "name": "fox-story", "engine": "image",
     "settings": {"template": "qwen21", "edit_template": "qwen21_edit",
       "prompt_template": "{prompt}. The main character is the fox from image 1: same design, colours and proportions. Flat 2D vector cartoon, thick clean outlines, simple cel shading. Remove the background, and output a PNG image"}}'
   curl -X POST .../api/v1/profiles/fox-story/references -H "X-API-Key: $KEY" -F name=fox -F from_file=jobs/<job id>/<file>.png
   ```

3. `POST /api/v1/storyboards` with `{"profile": "fox-story", "seed": 7, "width": 1024, "height": 768,
   "scenes": ["The fox wakes up and stretches", {"prompt": "The fox rides a bicycle", "seconds": 3}]}`.
   Each scene becomes `scene_NN.png` (transparent); `storyboard.mp4` shows them on `background`
   (default white) for `seconds_per_scene` each. The same seed gives the same images again.

Measured on the Intel Arc 140T iGPU: about 2 min per 1024x768 scene, 6 scenes + MP4 in 12 min;
the character kept its design, colours and proportions in all 6 scenes of the test.

### Short videos (TikTok format)

`POST /api/v1/videos/short`: a vertical MP4 (1080x1920 by default) from a character, a script and
a length, in one job. Needs `--video-wan`; music needs `--music` too (without it, the video comes
without music and `result.music_skipped` says why).

```bash
curl -X POST .../api/v1/videos/short -H "X-API-Key: $KEY" -H 'Content-Type: application/json' -d '{
  "profile": "fox-video", "voice_profile": "fox-voice",
  "prompt": "the fox character talks to the camera, flat 2D cartoon",
  "scenes": ["the fox waves hello", "the fox yawns", "the fox laughs"],
  "script": "Hi! Here are three tips for a good night's sleep.", "seconds": 15,
  "music_prompt": "light ukulele background music, happy"}'
```

How it is made:

1. **Voice-over**: `script` becomes a speech job of its own (`result.voice_job`), with the voice of
   `voice`, or of the `voice_profile` (its first character), as `/audio/synthesize` would. The video
   waits for it: the voice's length can make the video longer than `seconds` (up to 300 s).
2. **Clips**: 2 s clips of Wan 2.2 (49 frames at 24 fps, generated at 480x832). The first starts from
   the video profile's character image (or from the text alone); each next one starts from the last
   frame of the one before, which keeps the character and the scene. `scenes` are spread over the
   clips in order; the profile's `prompt_template` is applied to each. Clip n uses `seed + n`.
   **Shots**: chained clips drift. In our test, colours were oversaturated and details distorted by the
   3rd and 4th chained clip. So every `shot_clips` clips (default 2, a cut every 4 s), and at each new
   scene, a new shot starts again from the character image (without one: from the first frame of the
   first clip). `shot_clips: 0` gives one continuous shot.
3. **Size**: each clip is scaled to `output_width` x `output_height` (Lanczos, cropped to fit). This is
   an upscale: softer than native 1080x1920.
4. **Music**: ACE-Step 1.5 on the same ComfyUI, as long as the video, `music_db` (default -14 dB)
   under the voice. `music_profile` gives its style and reference track.
5. **Assembly**: the clips are joined without being decoded again, with one soundtrack (music + voice
   starting after 0.5 s). Result: `result.video`, plus `seconds`, `clips`, `scenes` (prompt and seed
   of each clip).

Options: `steps` (default 20; fewer is faster, quality untested below 20), `width`/`height`
(generation size, multiples of 32), `template` (a video template that starts from an image:
`wan22_5b`). The test UI has a Short video tab.

Character image: it matters most for quality. Wan crops it to the generation size from its centre, so
use a vertical image with the character in the middle. Without a profile image, give `character` (a
description): the job draws it first with Qwen-Image 2.1 (`--storyboard` models; about 2 min on the
Arc iGPU), and the clips start from it. `style` ("simple flat 2D cartoon", "Roblox-style blocky 3D
avatar, plastic toy look") is added to the character and to every clip. In our tests, clips from an
SD 1.5 character, or from text alone, had distorted faces (eyes misplaced, extra eyes); clips from a
clean Qwen-Image character kept a clean face. Two 10 s videos made that way (a flat 2D cartoon fox, a blocky toy avatar) took 20.8 and 19.7 min, with "static camera, full body in frame" in the scenes to stop Wan zooming in.

Image bank: a video profile takes up to 8 images (the character in several poses or scenes, in the
look you want; Qwen-Image with the character as `reference_1` draws them consistently). Each new shot
starts from the next one, in turn: the first shot from the first image, and so on. A start frame close
to the scene's action leaves Wan less to invent, which is where faces and limbs go wrong. A bank of
videos is not used: Wan 2.2 takes no style video. Learning an aesthetic or a motion style from videos
means training a LoRA (an NVIDIA GPU with 24 GB or more; not built).

Larger model: `wan22_14b_i2v` (Wan 2.2 I2V A14B, two 14B experts in fp8, the lightx2v 4-step LoRAs;
`scripts/download-comfy-models.sh wan22_14b`, 31 GB) gives better motion and faces on a dedicated
GPU (not measured here). `"template": "wan22_14b_i2v"` in the request. On the Arc 140T iGPU it did
not work: the first step took 1.5 to 2.6 s, the second never finished while the RAM filled up (twice,
stopped after 35 min).

Size: keep the default 480x832 on an Intel iGPU. At Wan's native 704x1280, the Arc 140T hung before
sampling (over 20 min, one CPU thread at 100 %) and ComfyUI had to be restarted.

Measured on the Intel Arc 140T iGPU (20 steps, 480x832 → 1080x1920): a 10 s video (5 clips, music,
an 8.5 s voice-over) in 21.7 and 22.5 min (2 runs): about 4.3 min per clip (the first, model loading included: 4.9 min),
32 s of music, 2 s to join. So about 2.2 min per second of video.

Limits: motion restarts at each clip boundary (a 2 s rhythm); lips are not synced to the voice.

### Music

Background music and songs with [ACE-Step 1.5](https://huggingface.co/ACE-Step/Ace-Step1.5) Turbo,
through ComfyUI's own ACE-Step nodes (the pinned ComfyUI v0.47.5 has them). Install the
model with `install.sh --music` (or `scripts/download-comfy-models.sh ace15`): the files repackaged by
[Comfy-Org](https://huggingface.co/Comfy-Org/ace_step_1.5_ComfyUI_files), 10.0 GB on disk (diffusion
model 4.8 GB, two Qwen3 text encoders 1.2 and 3.7 GB, VAE 0.3 GB). Licence: MIT. Its authors state
that the generated music can be used commercially and that the training data was licensed,
royalty-free or synthetic (their statement, not checked here). Template: `ace15_music`.

```bash
curl -X POST .../api/v1/music/generate -H "X-API-Key: $KEY" -H 'Content-Type: application/json' -d '{
  "prompt": "uplifting corporate background music, acoustic guitar, light percussion, positive",
  "duration": 60, "bpm": 100, "key": "D major"}'
```

- **Style** (`prompt`, up to 512 characters): genre, mood, instruments, production, as tags or a
  sentence. **Lyrics**: empty gives an instrumental (`[Instrumental]`); otherwise sections in
  brackets (`[verse]`, `[chorus]`, `[bridge]`) and `language` (`fr`, `en`... 50 languages).
- **Planning** (`audio_codes`, default true): the 1.7B language model lays out the track before the
  diffusion; better structure. `false` is 3 to 4 times faster (measured: 60 s of music in 8 s
  instead of 32 s on the Arc iGPU).
- **Same track again**: the same `seed` and settings.
- **Ending**: the model writes an ending, and in our tests the music stopped 2 to 10 s before
  `duration`, followed by silence. Ask for a few seconds more, or cut the file.
- **Profiles**: `"engine": "music"`, with `prompt_template` (a fixed style around every prompt,
  `"{prompt}, instrumental, soft, no drums"`), `template` and `params` (`duration`, `bpm`, `key`...).
- **Memory**: 15.5 GiB of RAM on a CPU; with a GPU, the model files (10 GB) must fit in its memory
  or ComfyUI offloads them.

### Workflow templates

ComfyUI workflows in API format with `{{placeholders}}`: built-in in `jarvis/workflows`
(`txt2img_sd15`, `txt2img_sdxl`, `img2img_sd15`, `animatediff_txt2vid`, `qwen21`, `ace15_music`...); yours in `./workflows` (same name =
replaces the built-in). Build a workflow in the ComfyUI UI, "Export (API)", replace the values
the API should fill by `"{{prompt}}"`, `"{{seed}}"`…, add a `meta` block (see the built-in ones).
Applications then call it with `"template": "<file name>"` and `"params": {...}`.

For higher-quality local image generation, install the optional SDXL base checkpoint with
`scripts/download-comfy-models.sh sdxl` (`.\scripts\download-comfy-models.ps1 sdxl` on Windows),
then select `txt2img_sdxl` in the local UI's image workflow selector. It defaults to 1024x1024,
30 steps and CFG 6.5. The checkpoint uses about 6.5 GB of disk and needs more memory than SD 1.5;
`txt2img_sd15` remains the default for compatibility and lower-memory systems. The
[SDXL model card](https://huggingface.co/stabilityai/stable-diffusion-xl-base-1.0) describes its
OpenRAIL++-M license. After updating the workflow code, run
`docker compose up -d --build api worker-comfy` so both the API and ComfyUI worker load it.

## Storage

- **local** (default): `./data/outputs/jobs/<job id>/…`. Another disk: `JARVIS_OUTPUTS_DIR`.
- **S3** (R2-storage / Garage, or any S3 API): see "Integrating with existing services".

## Security and network

- The API is published on `127.0.0.1` only. For your LAN: `JARVIS_BIND=0.0.0.0` (and
  `JARVIS_PUBLIC_BASE_URL=http://<machine-ip>:18000`), then allow port 18000 from the LAN only:
  Linux `sudo ufw allow from 192.168.0.0/16 to any port 18000 proto tcp`; Windows firewall rule
  for the Private profile. Redis, Postgres (bundled: private network only), Ollama and ComfyUI stay unexposed.
- Not on the internet as is: put it behind a VPN (Tailscale/WireGuard) or an HTTPS reverse proxy.
- Keys: `docker compose exec api python -m jarvis.cli list-keys | revoke-key <name>`.
  Non-admin keys see only their own jobs and files, and can only use templates.

## Fleet: several AI servers

On the model of django-celery-batch-runner's workers fleet: this machine is the **hub** (API,
Redis, Postgres, storage) and each AI server runs a **jarvis-node agent** (`fleet/jarvis_node.py`,
Python standard library only). Applications keep calling the same API; each job goes to a server
that has its model.

```
                      hub (this machine)                              AI servers
  ┌───────────────────────────────────────────────┐    ┌─────────────────────────────────────┐
  │ jarvis-api (fleet mode), Redis, Postgres,     │    │ jarvis_node.py: SSH tunnel (Redis,  │
  │ storage; its own agent + workers (optional)   │◄───┤ Postgres, S3), engines here (Ollama,│
  │ queues: llm.<model>, comfy.<template>, tts,   │    │ ComfyUI), workers started on demand │
  │ stt, comfy.raw                                │    │ for the queues it offers            │
  └───────────────────────────────────────────────┘    └─────────────────────────────────────┘
```

- **One queue per model / workflow**: `llm.qwen3_14b`, `comfy.qwen21`, `comfy.txt2img_sd15`, `tts`,
  `stt` (`comfy.raw`: raw workflows, admin keys). A server offers what it really has: with
  `models = "auto"` the models its Ollama has, with `templates = "auto"` the templates whose nodes
  and model files its ComfyUI has. An engine down offers nothing.
- **Split**: a model on one server only (`qwen3:14b` on the GPU server) gets its jobs there.
  **Parallel**: servers offering the same queue share its jobs.
- **Images without a template named**: the usual default (`txt2img_sd15`, `img2img_sd15`) when a
  server offers it, else another one offered whose meta has `"commercial_use": true`, else one that has
  `false` (`qwen21`: its license forbids commercial use). **Before any commercial use**, set
  `JARVIS_DEFAULT_COMMERCIAL_ONLY=true` in the hub's `.env`: such a template then has to be asked for
  by name, and the `503` lists it. One which doesn't say is never picked by itself.
- **Nobody offers it**: `503 No server of the fleet offers model 'llama3_70b'` at once, rather
  than a job waiting forever. `GET /api/v1/fleet`: servers, what they offer, jobs waiting
  (admin keys; others see which queues are available). `GET /api/v1/llm/models`: the fleet's models.
- **Workers on demand**: an agent starts a capability's worker when its queues have jobs (after
  `start_delay_s`: a laptop with 45 s leaves single jobs to the servers), stops it after
  `idle_stop_s` idle, never during a job. Docker containers when Docker works (the repository's
  `Dockerfile`), else virtualenv processes (`requirements/*.lock`).
- **Same code everywhere**: the hub publishes its code version; a server runs workers only from a
  snapshot of that version (`auto_update`: `git pull` of its dedicated clone). An update of the
  hub replaces the servers' workers, running jobs finishing first.
- **No job runs twice**: each dispatch has a lease token. A worker claims the job with it, renews
  it every 20 s and writes only while it is its own. A job without heartbeat for 3 min (server
  asleep, cut off, crashed) is dispatched again with a new token (twice at most,
  `JARVIS_MAX_ATTEMPTS`); the former worker, if it comes back, writes nothing.
- **Trust**: a server's workers reach the hub's database as `jarvis_worker` (jobs only: not the API
  keys, profiles or feedback) and Redis as `worker` (no administration). Enrol trusted machines.

Measured on the laptop of the Performance section, with the hub's agent (Docker) and a second
agent (process mode) sharing `qwen3:4b-instruct`:

| What | Result |
|---|---|
| Synchronous chat through the fleet, worker started on demand | answered in 11 s |
| 6 asynchronous chats at once | done in 28 s: 5 on the hub's warm worker, 1 on the second server (its worker started when 2 jobs waited) |
| Hub worker killed mid-job | dispatched again 190 s later (lease 180 s + sweep), finished by the second server 20 s after |
| Hub updated (API rebuilt) | both agents switched to the new version within a minute, without an error |

### Scripted setup

`scripts/fleet-hub.sh` and `scripts/fleet-worker.sh` do the steps below (README, section 7):

- `fleet-hub.sh install --host HOST` writes the fleet settings and secrets in `.env`, starts
  Garage (`compose.fleet-storage.yaml`, volumes `garage_meta` / `garage_data`, published on
  127.0.0.1:3900 for the tunnels) with the bucket `jarvis-outputs`, runs `install.sh`, creates
  the workers' database role and the `tunnel` user, and starts the hub's own agent
  (`~/.jarvis-node-hub`, in cron).
- `fleet-hub.sh add-worker NAME` makes a key pair for that server, adds its public key to
  `/home/tunnel/.ssh/authorized_keys` (`restrict`, `command="/bin/false"`, forwarding to
  Redis, Postgres and S3 only) and prints a join code (`fleet/jarvis_node.py join-code`): the
  server's name, the hub's address and SSH host keys (pinned: no trust on first use), the
  private key and the workers' env. Anyone holding the code can join the fleet until
  `remove-worker NAME`.
- `fleet-worker.sh install --join CODE ...` installs only the engines and models chosen, writes
  `~/.jarvis-node` (key, known_hosts, worker.env, `jarvis_node.toml` with the capabilities
  chosen; `JARVIS_NODE_STATE` for another folder) with `fleet/jarvis_node.py join`, runs
  `check`, adds `ensure` to cron and starts the agent. A code of another hub moves the server.
- The fleet node app (`packaging/build_node_app.py`, PyInstaller; released by
  `.github/workflows/node-app.yml` on a `node-v*` tag) is `fleet/jarvis_node_gui.py` with
  `fleet/jarvis_node.py` bundled. With no `jarvis_node.toml` it opens "Set up this machine": the
  join code and what to offer, then git (winget or the Linux package manager) if missing, a clone
  of `JARVIS_REPOSITORY_URL` (default this repository) in `~/.jarvis-node/repository`, and that
  clone's `fleet-worker install --join-file ... --yes`. On Linux the commands run without a
  terminal and `SUDO_ASKPASS` points to `~/.jarvis-node/askpass.sh` (the app's `--askpass`
  window). The app stands in for Python when called as `-c CODE` or `FILE.py`; the agent runs with
  the node's Python (`process.python`, else `python3`) from its clone.
- `fleet-gui.sh` / `fleet-gui.ps1` open `fleet/jarvis_node_gui.py` (Tk, standard library): the
  server's state as published (`jarvis:fleet:node:<name>`), Connect / Disconnect (`fleet-worker`
  `start` / `leave`), a join code (`join` with the current capabilities, then those restored
  as they were), Ollama models (`/api/tags`, `/api/pull`, `/api/delete`; offered ones in
  `capabilities.llm.models`), `download-comfy-models` packs and `download-piper-voice`, and the
  capabilities. A save is checked by the agent's own `Config` before it replaces
  `jarvis_node.toml` (`.bak` kept); the agent restarts itself on the change. `JARVIS_NODE_STATE`
  or `--state-dir` for another folder.
- `jarvis_node.py drain` (`fleet-worker drain`, the window's "Finish jobs, then leave", the command
  line's `drain`) writes `state_dir/run/drain.json`. The running agent then publishes no queue (the
  hub sends it no new job; a job taken but not started goes back to its queue: `task_acks_late`,
  prefetch 1), stops its workers warmly and waits for their jobs with no time limit
  (`stop_timeout_s` does not apply), deletes its state on the hub and writes `state_dir/left`: cron's
  `ensure` and the service at boot leave it stopped until `start` / Connect (`ensure --rejoin`).
  Deleting the file while it waits (`drain --cancel`) takes jobs again. Its access to the hub stays:
  `scripts/fleet-hub.sh remove-worker NAME` on the hub revokes it.
- `capabilities.images`, `.video`, `.music`: the ComfyUI templates in three (by name:
  `jarvis_node.COMFY_KINDS`), each its own worker, `max`, `always_on` and `templates`; or `comfy`
  for all of them with one setting (older configs, `join --comfy-templates`), not both. The hub
  only sees the `comfy.<template>` queues either way. The window and the command line read a
  `comfy` setting as the three and write them apart once one of them changes; a save is also
  checked by the node's own agent (its clone), so an older agent is never given a setting it
  refuses.
- `fleet/jarvis_node_cli.py` (the app: `cli`) does what the window does from a terminal, with the
  window's own controller: the same settings rules (`Controller.capability_spec`, `set_capability`,
  `set_llm_models`, `set_templates`, `set_speakers`), the same scripts, run in the terminal so sudo
  asks there. Removing asks first (`-y` without a terminal); `--json` for scripts.

### The hub

1. In `.env`: `COMPOSE_FILE=compose.yaml;compose.fleet.yaml` and three secrets
   (`openssl rand -hex 24` each): `JARVIS_REDIS_PASSWORD`, `JARVIS_REDIS_WORKER_PASSWORD`,
   `JARVIS_DB_WORKER_PASSWORD`. The overlay publishes Redis (16379), Postgres (15432) and Ollama
   (11434) on 127.0.0.1 only, and stops the compose workers.
2. The workers' database role, once: `docker exec -i jarvis-db psql -U jarvis -d jarvis -v
   worker_password=<JARVIS_DB_WORKER_PASSWORD> < scripts/create-worker-db-role.sql`
3. Storage: other servers write the jobs' files, so the hub needs S3 storage
   (`JARVIS_STORAGE_BACKEND=s3`, [R2-storage](#r2-storage-garage-for-the-outputs)); local storage
   serves only workers on the hub machine. The other servers never get the S3 key: their
   workers run with `JARVIS_STORAGE_BACKEND=presigned`, and each dispatch of a job carries URLs
   the hub signed for that job only: read its inputs (the uploaded file, a profile's references),
   write under `jobs/<job id>/` (form upload, at most `JARVIS_S3_PRESIGN_MAX_BYTES`, 5 GiB).
   They stay valid `JARVIS_S3_PRESIGN_TTL_S` (7 days, S3's maximum): a job waiting longer in its
   queue fails, and a job dispatched again (its server lost) gets new ones. A server reaches the
   S3 through its tunnel and keeps the signed host in the `Host` header. Join codes of an older
   hub held the key: their workers no longer use it, but make new codes (`add-worker`) and
   change the S3 key (Garage: `garage key create`, then the `JARVIS_S3_*` of `.env`) to retire it.
4. `docker compose up -d`. `GET /api/v1/fleet` shows the hub's version and no server yet:
   every job answers 503 until an agent offers it.
5. The hub machine as an AI server too: `fleet/examples/hub.toml` (its own `.env`, Docker workers
   on the compose network), then `python3 fleet/jarvis_node.py ensure -c <config>` (in cron
   every 5 min: started again after a reboot).
6. A tunnel user for the other servers: user `tunnel` without a shell; one line per server in
   `/home/tunnel/.ssh/authorized_keys` (printed by `init`, limited to Redis, Postgres and S3).

### Add a server

```bash
git clone <this repository> ~/jarvis-node/repo && cd ~/jarvis-node/repo
./install.sh --no-service ...          # its engines and models (Ollama, ComfyUI, voices)
python3 fleet/jarvis_node.py init --name gpu-1 --hub-host <hub address> --example gpu-server
# on the hub: the line init printed, in /home/tunnel/.ssh/authorized_keys, then
python3 fleet/jarvis_node.py worker-env --hub-env .env > worker.env   # copy to ~/.jarvis-node/worker.env, chmod 600
```

Edit `~/.jarvis-node/jarvis_node.toml`, `[capabilities]` (examples in `fleet/examples/`):

```toml
[capabilities]
llm = { max = 2, models = ["qwen3:14b"] }   # or "auto": every model its Ollama has
comfy = { max = 1, templates = "auto" }     # one GPU: one job at a time; raw = true for raw workflows
tts = 1                                     # every installed Piper voice, every speaker
clone = { max = 1, memory = "10g" }         # voice cloning (Chatterbox): ~3 GB of models + PyTorch, slow on CPU
# tts = { max = 1, voices = { "fr_FR-mls-medium" = ["1840", "3698"] } }   # only those speakers of that voice
stt = { max = 1, memory = "4g" }
studio = { max = 1, memory = "14g", packs = "auto" }   # studio voices: those downloaded; or some: ["pocket", "qwen"]
```

Each server publishes the Piper voices it offers (one per speaker of a multi-speaker voice,
`<voice>#<speaker>`); in fleet mode `GET /api/v1/audio/voices` lists those, with the servers that
have each one, and a job asking for a voice no server offers is refused (503). The desktop window
(`scripts/fleet-gui.*`, Models tab) downloads voices, plays their samples and chooses the speakers.

`clone` (voice cloning) runs in a virtualenv (or Docker image) of its own, `requirements/clone.lock`:
Chatterbox pins a PyTorch the audio worker's Kokoro cannot share. Its first job downloads the
packages (~1 GB) and the model (~3.2 GB, `models/chatterbox`, at the revision of `chatterbox_revision` in `jarvis/config.py`). Reference
voices kept on a server, `models/chatterbox-voices/<name>.wav` (+ `<name>.json`: `{"language": "fr"}`),
are offered as `clone:<name>` (queue `tts.clone.<name>`: jobs go to the servers that have them);
clips sent with a request, or registered through the API, go to any server offering `clone`
(queue `tts.clone`). Only clone voices whose speaker agreed to it.

`studio` (studio voices): four packs of higher quality voices for jobs that may take long, on the CPU, in a
virtualenv (or Docker image) of its own, `requirements/studio.lock` (~2 GB installed). Each pack has its queue
(`tts.studio.<pack>`). Models are downloaded at a pinned revision into `models/studio/<pack>`, from the window
(Studio voices page) or with `python3 fleet/jarvis_node_cli.py studio install qwen pocket:fr`; `packs = "auto"`
offers those, while a pack listed by name downloads its model with its first job. One is in memory at a time. Voices are named `<pack>:<language>-<name>` and are the same on every server
(`jarvis/engines/studio.py`), so `GET /api/v1/audio/voices` lists those of the packs some server offers.

| Pack | Languages | Download | Memory | Time per minute of audio | License |
|---|---|---|---|---|---|
| `pocket` Pocket TTS (Kyutai) | en (19 voices); fr, de, es, it, pt, nl (one each) | ~0.7 GB per language (en: 0.35) | 3 GB | 1 to 2 min | code MIT, weights CC BY 4.0 |
| `qwen` Qwen3-TTS 1.7B | en, fr, de, es, it, pt, ru, zh, ja, ko (the same 9 voices) | ~4.5 GB | 6 GB | ~2 min | Apache 2.0 |
| `voxcpm` VoxCPM2 | en, fr, nl, de, es, it, pt, pl, zh, ja, ko, hi (4 each) | ~5 GB | 12 GB | 4 to 7 min | Apache 2.0 |
| `ming` Ming-3.0-tts 0.5b | en (6 voices), fr, de, es, zh, ja, ko (4 each) | ~3 GB | 10 GB | ~2 min | MIT |

Times on six fast cores of a laptop processor (Core Ultra 7 255H). The voices of `voxcpm` and `ming`
(`jarvis/engines/studio_voices/*.ogg`) were made with VoxCPM2 from a description, nobody's voice was copied. A
server offers only the packs its memory (or its `memory_gb` limit) can hold. Long texts are spoken a few
sentences at a time: the job's `progress` moves with each, a part whose length cannot be that text's is spoken
again (3 times at most, then sentence by sentence), and a cancelled job stops at the next one. One request uses voices of one pack, without
`speaker_id` nor `length_scale`. Credit Kyutai where you publish audio made with `pocket` voices (CC BY); it cannot read digits: numbers are
spelled out for it.

| Command (`python3 fleet/jarvis_node.py ...`) | |
|---|---|
| `check -c <config>` | configuration, tunnel, Redis, hub version, what each capability would offer |
| `run -c <config>` | the agent in the foreground (Ctrl-C leaves the fleet, running jobs finish first) |
| `ensure -c <config>` | starts it in the background if it isn't running (cron) |
| `stop -c <config>` / `status -c <config>` | leave the fleet / its state as published |
| `init --name N --hub-host H` | a new server: state folder, tunnel key, configuration |
| `worker-env --hub-env .env` | (on the hub) the workers' env: restricted users, no owner secrets |

Logs: `~/.jarvis-node/logs/` (agent, tunnel, process workers); Docker workers:
`docker logs jarvis-node-<server>-<capability>-<tag>`. Linux and macOS servers; on Windows, the
agent runs in WSL. Back to one machine: stop the agents, remove `compose.fleet.yaml` from
`COMPOSE_FILE`, `docker compose up -d`.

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
| `install.sh`, `install.ps1` | one-command install (Linux, Windows) |
| `versions.env`, `requirements/` | pinned versions, checksums, Python locks (`scripts/update-pins.sh`) |
| `.github/workflows/ci.yml` | CI: unit tests, lint, a fresh install on Ubuntu, ComfyUI CPU install |
| `compose.yaml`, `compose.shared-postgres.yaml`, `compose.garage.yaml`, `Dockerfile` | containers; overlays for a shared Postgres and R2-storage |
| `scripts/` | each as `.sh` and `.ps1`: system check, Ollama / ComfyUI install, ComfyUI service, models, Whisper, voices, shared-Postgres registration, keys, smoke test, upgrade, uninstall, offline bundle |
