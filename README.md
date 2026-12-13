# JARVIS

A self-hosted AI server: one REST API with API keys in front of local engines for chat (Ollama),
images and video (ComfyUI), speech to text (faster-whisper) and text to speech (Piper, Kokoro).
Runs on Linux and Windows with Docker.

Full documentation: [docs/reference.md](docs/reference.md).

## 1. Prerequisites

- Linux: Docker Engine with the compose plugin, then `sudo usermod -aG docker $USER` and log in
  again; `sudo apt install -y git python3 python3-venv curl jq openssl`
- Windows: Docker Desktop (WSL2 backend), then `winget install Git.Git Python.Python.3.12`

## 2. Install

```bash
git clone <this repository> jarvis && cd jarvis
./install.sh            # asks at each optional step
./install.sh --yes      # defaults, no questions
```
```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 [-Yes]
```

The installer checks the machine, sets up Postgres, Ollama, ComfyUI and voices, starts
everything, then prints an `admin` API key once: keep it. Running it again is safe.

Common options (Windows: `-ModelTier`, `-Gpu`, ...; full list: `./install.sh --help`):

| Option | |
|---|---|
| `--model-tier small\|balanced\|powerful` | LLM size: `qwen3:1.7b`, `qwen3:4b-instruct` (default), `qwen3:14b` |
| `--gpu cpu\|nvidia\|amd\|intel` | GPU for ComfyUI (default: detected) |
| `--video` | video generation (AnimateDiff) |
| `--storyboard` | storyboards (Qwen-Image, 17.3 GB download) |
| `--voice-languages en,fr` | every English and French Piper voice (about 2.6 GB) |
| `--no-comfyui` | no images or video |

## 3. Use

- API docs: <http://localhost:18000/docs>
- Test UI: <http://localhost:18000/ui/>
- One key per application: `scripts/create-key.sh my-app` (`.\scripts\create-key.ps1 my-app`)

```bash
curl -H "X-API-Key: jv_..." -H "Content-Type: application/json" \
  http://localhost:18000/api/v1/chat -d '{"prompt": "Hello JARVIS"}'
```

Images, video and audio return a job: poll `GET /api/v1/jobs/{id}?wait=30`.
Outputs are saved in `data/outputs/jobs/<job id>/`.

The API listens on 127.0.0.1 only. To open it to the LAN, see
[Security and network](docs/reference.md#security-and-network).

## 4. Upgrade and uninstall

```bash
scripts/upgrade.sh              # git pull + upgrade, keeps your choices
scripts/uninstall.sh            # removes containers, keeps data
scripts/uninstall.sh --purge    # also deletes data, models and .env
```

Windows: the same scripts as `.ps1` (`.\scripts\uninstall.ps1 -Purge`).

## 5. Offline install

On a machine with internet and Docker, build a bundle, copy it, install:

```bash
scripts/bundle.sh --target linux --gpu cpu     # dist/jarvis-offline-linux-cpu.tar
# on the target machine:
tar -xf jarvis-offline-linux-cpu.tar && cd jarvis-offline-linux-cpu && ./install.sh --offline
```

Windows bundles: [Offline install](docs/reference.md#offline-install).

## 6. Deploy on several servers (fleet)

One machine is the hub (API, database, queues). Other AI servers join it through an SSH tunnel
and take the jobs for the models and workflows they have. Servers can join or leave at any time.

**On the hub**

1. In `.env`, set `COMPOSE_FILE=compose.yaml;compose.fleet.yaml` and three secrets
   (`openssl rand -hex 24` each): `JARVIS_REDIS_PASSWORD`, `JARVIS_REDIS_WORKER_PASSWORD`,
   `JARVIS_DB_WORKER_PASSWORD`.
2. Create the workers' database role, once:
   ```bash
   docker exec -i jarvis-db psql -U jarvis -d jarvis \
     -v worker_password=<JARVIS_DB_WORKER_PASSWORD> < scripts/create-worker-db-role.sql
   ```
3. With other servers, store outputs in S3
   ([R2-storage](docs/reference.md#r2-storage-garage-for-the-outputs)).
4. `docker compose up -d`
5. To run AI work on the hub too: copy `fleet/examples/hub.toml`, adjust its paths, then
   `python3 fleet/jarvis_node.py ensure -c <config>` (in cron every 5 minutes).
6. Create a `tunnel` user without a shell, for the other servers' SSH tunnels.

**On each AI server**

```bash
git clone <this repository> ~/jarvis-node/repo && cd ~/jarvis-node/repo
./install.sh --no-service       # its engines and models
python3 fleet/jarvis_node.py init --name gpu-1 --hub-host <hub address> --example gpu-server
```

- Add the line `init` prints to `/home/tunnel/.ssh/authorized_keys` on the hub.
- On the hub, run `python3 fleet/jarvis_node.py worker-env --hub-env .env > worker.env`; copy it
  to `~/.jarvis-node/worker.env` on the server and `chmod 600` it.
- In `~/.jarvis-node/jarvis_node.toml`, choose what the server offers:
  ```toml
  [capabilities]
  llm = { max = 2, models = ["qwen3:14b"] }   # or "auto"
  comfy = { max = 1, templates = "auto" }
  tts = 1
  stt = 1
  ```
- Check, then start (put `ensure` in cron every 5 minutes):
  ```bash
  python3 fleet/jarvis_node.py check -c ~/.jarvis-node/jarvis_node.toml
  python3 fleet/jarvis_node.py ensure -c ~/.jarvis-node/jarvis_node.toml
  ```

`GET /api/v1/fleet` lists the servers and what they offer. Details:
[Fleet](docs/reference.md#fleet-several-ai-servers).

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]" && .venv/bin/pytest
```
