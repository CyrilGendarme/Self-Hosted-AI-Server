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
| `--model-tier writer-small\|writer` | natural French and English writing: `gemma4:e4b`, `gemma4:26b` (see below) |
| `--gpu cpu\|nvidia\|amd\|intel` | GPU for ComfyUI (default: detected) |
| `--video` | video generation (AnimateDiff) |
| `--storyboard` | storyboards (Qwen-Image, 17.3 GB download) |
| `--music` | music: background tracks and songs (ACE-Step 1.5, 10.0 GB download) |
| `--video-wan` | video from text, or a profile's character animated (Wan 2.2 5B, 18.1 GB download; a 2 s clip takes about 5 min on an Intel Arc 140T iGPU, with 20 GB of free RAM) |
| `--voice-languages en,fr` | the good English and French Piper voices (27, about 2.0 GB) |
| `--no-comfyui` | no images, video or music |

## 3. Requirements per model

How demanding each engine and model is. Classes are estimates from the model sizes and the
timings measured on an Intel Core Ultra 7 laptop ([Performance](docs/reference.md#performance)).
Disk sizes are measured on that laptop, except `qwen3:1.7b` and `qwen3:14b` (Ollama's published
sizes) and Whisper `large-v3` (estimate).

| Capability | Model | Installed by | CPU | RAM | GPU | Disk |
|---|---|---|---|---|---|---|
| Chat (Ollama) | `qwen3:1.7b` | `--model-tier small` | low | low | low | 1.4 GB |
| Chat (Ollama) | `qwen3:4b-instruct` | default | medium | medium | low | 2.5 GB |
| Chat (Ollama) | `qwen3:14b` | `--model-tier powerful` | high | high | medium | 9.3 GB |
| Writing (Ollama) | `gemma4:e4b` | `--model-tier writer-small` | medium | high | low | 6.6 GB |
| Writing (Ollama) | `gemma4:26b` | `--model-tier writer` | medium | very high | low | 18 GB |
| Images (ComfyUI) | SD 1.5: `txt2img_sd15`, `img2img_sd15` | default | high | medium | medium | 2.0 GB |
| Images (ComfyUI) | SDXL: `txt2img_sdxl` | `scripts/download-comfy-models.sh sdxl` | very high | high | high | 6.5 GB |
| Video (ComfyUI) | AnimateDiff: `animatediff_txt2vid`, `animatediff_txt2vid_1080p` | `--video` | very high | high | high | 3.7 GB (SD 1.5 + 1.7 GB) |
| Images, storyboards (ComfyUI) | Qwen-Image 2.1 Turbo: `qwen21`, `qwen21_edit` | `--storyboard` | very high | very high | very high | 17.3 GB |
| Music (ComfyUI) | ACE-Step 1.5 Turbo: `ace15_music` | `--music` | high | high | medium | 10.0 GB |
| Video, character video (ComfyUI) | Wan 2.2 TI2V 5B: `wan22_5b` | `--video-wan` | very high | very high | very high | 18.1 GB |
| Character video (ComfyUI) | Wan 2.2 I2V A14B: `wan22_14b_i2v` | `scripts/download-comfy-models.sh wan22_14b` | very high | very high | very high (NVIDIA, 24 GB+) | about 31 GB (estimate) |
| Speech to text | Whisper `small` | default | low | low | low | 0.5 GB |
| Speech to text | Whisper `large-v3` | first use, or `scripts/download-whisper-model.sh large-v3` | high | medium | low | about 3 GB (estimate) |
| Text to speech | Piper, one voice | default (`en_US-kristin-medium`) | low | low | low | about 60 MB |
| Text to speech | Piper, the good English and French voices | `--voice-languages en,fr` | low | low | low | 1.6 GB |
| Text to speech | Kokoro (45 voices) | on first use | low | low | low | 0.3 GB |

**Writing in French and English.** The Gemma 4 tiers write noticeably more natural French than
the Qwen models (idiomatic spoken French, fewer repetitions). `gemma4:26b` is a mixture of
experts: it holds 26B parameters in RAM but uses about 4B per word, so it runs on a CPU without a
GPU. Measured on the laptop of the [Performance](docs/reference.md#performance) section, 6 threads:

| Model | Speed (tokens/s) | RAM used | French |
|---|---|---|---|
| `qwen3:4b-instruct` (default) | 16-20 | 3.0 GiB | correct, repetitive |
| `gemma4:e4b` | 9-17 | 6.5 GiB | natural, rare grammar slips |
| `gemma4:26b` | 8-12 | 18.1 GiB | the most natural; best for texts others will read |

On hybrid CPUs, set `JARVIS_OLLAMA_NUM_THREAD` to the number of performance cores: with 8
threads instead of 6, both Gemma models ran half as fast on that laptop. Gemma tends to
introduce its answer ("Here is a proposal..."): a profile with a system prompt such as
"Answer with the requested text only" removes it.

**Music.** ACE-Step 1.5 (MIT licence; its authors state the generated music can be used
commercially, and that it was trained on licensed, royalty-free and synthetic music) writes
instrumental background music by default, or a song when lyrics are given (50 languages,
French and English included). Measured on the same laptop:

| Track | Intel Arc iGPU | CPU only (16 threads) |
|---|---|---|
| 30 s, with planning (default) | 30 s (first run, model loading included) | 5 min 10 s |
| 30 s, `"audio_codes": false` | | 2 min (first run) |
| 60 s, with planning | 32 s | |
| 60 s, `"audio_codes": false` | 8 s | |

It used 15.5 GiB of RAM on the CPU. Planning (a language model that lays out the track first)
gives a better structure; without it, generation is 3 to 4 times faster. The model writes an
ending: in our tests the music stopped 2 to 10 s before the requested duration, followed by
silence.

- **CPU:** low = seconds on any recent CPU; medium = seconds to tens of seconds, 4+ cores;
  high = minutes per result, 8+ cores; very high = too slow on a CPU alone.
- **RAM**, while the model is loaded: low = under 2 GB; medium = 2 to 6 GB; high = 6 to 16 GB;
  very high = over 16 GB. Keep 2 to 4 GB free on top.
- **GPU:** low = not needed (speech runs on the CPU only); medium = recommended, about 10 to 30
  times faster; high = needed in practice; very high = needed, with 16 GB or more of GPU memory
  (dedicated, or an integrated GPU sharing enough RAM).
- **Engines:** ComfyUI and its Python environment add about 3 GB (CPU build) to 9 GB (GPU build).

## 4. Use

- API docs: <http://localhost:18000/docs>
- Test UI: <http://localhost:18000/ui/>
- One key per application: `scripts/create-key.sh my-app` (`.\scripts\create-key.ps1 my-app`)

```bash
curl -H "X-API-Key: jv_..." -H "Content-Type: application/json" \
  http://localhost:18000/api/v1/chat -d '{"prompt": "Hello JARVIS"}'
```

Images, video, music and audio return a job: poll `GET /api/v1/jobs/{id}?wait=30`.

```bash
curl -H "X-API-Key: jv_..." -H "Content-Type: application/json" \
  http://localhost:18000/api/v1/music/generate \
  -d '{"prompt": "calm lo-fi hip hop, soft piano, warm", "duration": 60, "bpm": 80}'
```
Outputs are saved in `data/outputs/jobs/<job id>/`.

**Short videos (TikTok format).** `POST /api/v1/videos/short` turns a character (a video profile), a
script and a length into a 1080x1920 MP4 with a voice-over and background music. See
[Short videos](docs/reference.md#short-videos-tiktok-format).

**Profiles that keep a look, a sound or characters.** Upload references to a profile, then name
the profile in requests: images keep its characters and style (image), videos animate its
character (video, Wan 2.2), music takes the sound of its track (music), speech speaks in its
characters' voices (tts, with their consent). No training: the files go with each request.
See [Profiles with references](docs/reference.md#profiles-with-references-same-look-sound-or-characters);
the test UI's Profiles tab uploads them.

The API listens on 127.0.0.1 only. To open it to the LAN, see
[Security and network](docs/reference.md#security-and-network).

## 5. Upgrade and uninstall

```bash
scripts/upgrade.sh              # git pull + upgrade, keeps your choices
scripts/uninstall.sh            # removes containers, keeps data
scripts/uninstall.sh --purge    # also deletes data, models and .env
```

Windows: the same scripts as `.ps1` (`.\scripts\uninstall.ps1 -Purge`).

## 6. Offline install

On a machine with internet and Docker, build a bundle, copy it, install:

```bash
scripts/bundle.sh --target linux --gpu cpu     # dist/jarvis-offline-linux-cpu.tar
# on the target machine:
tar -xf jarvis-offline-linux-cpu.tar && cd jarvis-offline-linux-cpu && ./install.sh --offline
```

Windows bundles: [Offline install](docs/reference.md#offline-install).

## 7. Deploy on several servers (fleet)

One server is the fleet manager (hub): API, database, queues and file storage. AI servers join
it through an SSH tunnel and run the jobs of the models they installed. Servers can join or
leave at any time; several servers with the same model share its jobs.

**Fleet manager** (Linux, Docker, an SSH server, sudo), with its IP address or domain name:

```bash
git clone <this repository> jarvis && cd jarvis
scripts/fleet-hub.sh install --host hub.example.com                  # also runs AI work itself
scripts/fleet-hub.sh install --host hub.example.com --manager-only   # no AI engine here
```

It installs JARVIS in fleet mode, an S3 storage (Garage) for the jobs' files, restricted
database and Redis users for the workers, and a `tunnel` SSH user that can only forward to them.
Options: `--ssh-port`, `--expose-api` (API on the network, plain HTTP), `--storage keep`
(your own S3), `-- <install.sh options>`.

**Each AI server.** On the manager, make its join code (one line, secret: it holds the server's
key and the workers' passwords):

```bash
scripts/fleet-hub.sh add-worker gpu-1
```

On the AI server, choose what it installs and offers:

```bash
git clone <this repository> jarvis && cd jarvis
scripts/fleet-worker.sh install --join <code> --llm qwen3:14b,qwen3:4b-instruct --images sd15 --tts --stt
```

| Option | Installs and offers |
|---|---|
| `--llm MODELS` | Ollama models, comma-separated (`default`: the hub's default model); `--llm-max N` at once |
| `--images sd15,sdxl` | ComfyUI with these image models (generate, edit) |
| `--video`, `--storyboard`, `--music`, `--video-wan` | AnimateDiff video; Qwen-Image 2.1 storyboards; ACE-Step 1.5 music; Wan 2.2 video |
| `--tts`, `--voice NAME`, `--voice-languages en,fr` | text to speech (the hub's default voice, plus these) |
| `--stt` | speech to text |
| `--gpu cpu\|nvidia\|amd\|intel` | PyTorch build for ComfyUI (default: detected) |

Run it again with other options to change what the server offers, or with a code of another
manager to move it there. The server's name comes with the code.

| Command | |
|---|---|
| `scripts/fleet-hub.sh workers` | servers allowed, servers online and what they offer |
| `scripts/fleet-hub.sh remove-worker gpu-1` | revoke a server |
| `scripts/fleet-worker.sh status`, `check` | the server's state; tunnel, hub version, engines |
| `scripts/fleet-worker.sh stop`, `start`, `leave` | leave the fleet for now, join again, leave for good |
| `scripts/fleet-worker.sh drain` | take no new job, leave once the running ones are done (no time limit); `drain --cancel` while it waits; `start` joins again |

**Fleet node app** (Windows and Linux, no Python needed): download it from the
[releases](https://github.com/CyrilGendarme/Self-Hosted-AI-Server/releases) (`node-v*`), open it,
paste the server's join code and tick what it offers. Its first run installs git, the code, Python
and the engines (the same `fleet-worker` install as below, asking for your password in a window
when a step needs it), then it is the desktop window below.

| System | Download |
|---|---|
| Windows 10/11 x64 | `JARVIS-Fleet-Node-Setup-X.Y.Z.exe` (your user only; not code-signed, so SmartScreen may warn) |
| Ubuntu, Debian 22.04+ | `jarvis-fleet-node_X.Y.Z_amd64.deb` (`sudo apt install ./jarvis-fleet-node_*.deb`) |
| Other Linux x64 | `JARVIS-Fleet-Node-X.Y.Z-linux-x86_64` (`chmod +x`, then run it) |

A new release: `git tag node-v0.2.0 && git push origin node-v0.2.0` (`.github/workflows/node-app.yml`
builds and publishes it; it deploys nothing). Locally: `pip install pyinstaller==6.22.3`, then
`python packaging/build_node_app.py --version 0.2.0 --deb`.

**Desktop window** (Linux and Windows), from the code instead of the app. On a machine not set up
yet it starts with the first-run setup (join code, what to offer); after that it manages the server.

Linux (Ubuntu, Debian):

```bash
sudo apt install -y git python3 python3-tk
git clone https://github.com/CyrilGendarme/Self-Hosted-AI-Server.git ~/Self-Hosted-AI-Server
cd ~/Self-Hosted-AI-Server && scripts/fleet-gui.sh            # --shortcut: add it to the applications menu
```

Windows (PowerShell):

```powershell
winget install -e --id Git.Git; winget install -e --id Python.Python.3.12   # then open a new PowerShell
git clone https://github.com/CyrilGendarme/Self-Hosted-AI-Server.git $HOME\Self-Hosted-AI-Server
cd $HOME\Self-Hosted-AI-Server
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\fleet-gui.ps1   # -Shortcut: desktop and Start menu
```

Already cloned: `scripts/fleet-gui.sh` (Linux) or `.\scripts\fleet-gui.ps1` (Windows) from the clone;
`git pull` first for the latest version. Closing the window does not stop the agent.

It shows whether the server is connected and what it does, with **Connect** / **Disconnect**
(the same as `start` / `leave`) and a join code field to move it to another hub; lists, pulls
and deletes Ollama models and chooses which ones are offered; downloads ComfyUI model packs and
Piper voices; and turns capabilities on or off (jobs at once, always on, ComfyUI templates).
Images, Video and Music have a page each, each offered by itself (its own jobs at once and
templates); a pack another page also uses says so. **Fleet** lists the servers connected to
the same hub, this one included: state, what each offers, its jobs, code version, last seen.
**Start with this computer** (Overview, on by default): unticked, the agent is not started after a
restart (cron, the scheduled task or the service at boot leave it stopped) until Connect; while the
computer stays on, a crashed agent is still restarted. Kept as `~/.jarvis-node/no-autostart`.
Saving writes `~/.jarvis-node/jarvis_node.toml` (previous one kept as `.bak`); the running agent
reloads it by itself. Linux needs Tk: `sudo apt install python3-tk` (the script offers it).

**Command line** (a server without a screen, over SSH): the same things as the window.

```bash
python3 fleet/jarvis_node_cli.py status          # the app: jarvis-fleet-node cli status
python3 fleet/jarvis_node_cli.py jobs --watch
python3 fleet/jarvis_node_cli.py chat install qwen3:4b && python3 fleet/jarvis_node_cli.py chat offer qwen3:4b
python3 fleet/jarvis_node_cli.py packs list --page video
python3 fleet/jarvis_node_cli.py offer video --max 1
```

| Command | |
|---|---|
| `status`, `jobs [--watch]`, `fleet`, `log` | connected or not, versions, what each capability offers; jobs here and waiting; the servers on the same hub |
| `setup CODE`, `join CODE`, `connect`, `disconnect`, `drain [--cancel] [--wait]` | first run, move to a hub, start, leave; leave once the running jobs are done |
| `autostart [on\|off]` | start with this computer, or stay stopped after a restart until `connect` |
| `offer CAP [--max N]`, `stop CAP` | chat, images, video, music (each by itself; `comfy`: the three), tts, stt, clone, studio |
| `chat list\|install\|remove\|offer\|unoffer\|offer-all` | Ollama models |
| `packs list [--page images\|video\|music]\|install\|remove`, `templates list\|auto\|only\|add\|drop\|raw` | ComfyUI |
| `voices list\|install\|remove\|speakers`, `whisper list\|install\|remove` | speech models |
| `clone list\|add FILE NAME --consent\|remove` | reference voices (with the person's permission) |
| `studio list\|install\|remove NAME..`, `studio offer\|unoffer PACK..`, `studio auto` | studio voices (higher quality, for long jobs): `qwen`, `voxcpm`, `ming`, `pocket:fr`...; download or delete their models, choose the packs offered (`auto`: those downloaded) |

Removing asks first (`-y` skips the question, and is needed without a terminal); `--json` gives
machine-readable output. `--help` after any command explains it.

AI servers need the same version of the code as the manager: they `git pull` when the manager is
ahead. Linux servers; on Windows, run them in WSL. Details:
[Fleet](docs/reference.md#fleet-several-ai-servers).

## 8. Deploy the fleet manager on every push

Each push on `main` deploys the manager to one server, once the tests pass
(`.github/workflows/deploy.yml`). GitHub connects with an SSH key that can only run
`scripts/deploy-hub.sh` there, which updates the server's clone to the pushed commit, rebuilds
and restarts the hub, and starts any AI worker agent set up on that server. `.env`, the
database, the storage and the volumes are never touched.

**Once, on the server** (Linux, Docker, an SSH server; a user in the `docker` group):

1. Give that user read access to this repository if it is private: a GitHub deploy key
   (repository > Settings > Deploy keys, read only).
2. Clone on `main` and install the manager (this prints the `admin` API key, once):
   ```bash
   git clone -b main <this repository> ~/jarvis && cd ~/jarvis
   scripts/fleet-hub.sh install --host hub.example.com --manager-only
   ```
3. Make GitHub's key and get the settings to enter in GitHub:
   ```bash
   scripts/deploy-hub.sh setup
   ```
   It prints the variables `DEPLOY_HOST`, `DEPLOY_PORT`, `DEPLOY_USER`, `DEPLOY_KNOWN_HOSTS`
   and the secret `DEPLOY_SSH_KEY`: set them in the repository > Settings > Secrets and
   variables > Actions (or with the `gh` commands it prints).

Then GitHub > Actions > Deploy shows each deployment; "Run workflow" deploys now. By hand on the
server: `scripts/deploy-hub.sh`. To also run AI work on that server, install a worker there
yourself (section 7: `fleet-hub.sh add-worker`, then `fleet-worker.sh install --join ...`): the
next deployments keep it running and move it to the new version. Without `DEPLOY_HOST`, the
workflow does nothing.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]" && .venv/bin/pytest
```
