#!/usr/bin/env bash
# One-command install of JARVIS on Linux. Safe to run again: it keeps what is already done
# (.env values, database password, API keys, engines, models) and only adds what is missing.
# Every version it installs is pinned (versions.env, requirements/, compose.yaml, Dockerfile).
#
#   ./install.sh                 asks at each optional step
#   ./install.sh --yes           defaults everywhere, no questions
#   ./install.sh --offline       from an offline bundle (scripts/bundle.sh), no internet needed
#
# Options:
#   --yes                      accept the defaults below without asking
#   --ollama native|docker|skip  Ollama on the host (default; uses the GPU, needs sudo), in a
#                              container (CPU only, no sudo), or not installed here
#   --model NAME               Ollama model to pull (default qwen3:4b-instruct, ~2.5 GB); --no-pull to skip
#   --model-tier small|balanced|powerful  preset: qwen3:1.7b, qwen3:4b-instruct, or qwen3:14b
#   --model-tier writer-small|writer      natural French and English writing: gemma4:e4b (~6.6 GB),
#                              or gemma4:26b (~18 GB; MoE, fast on a CPU with 24 GB+ of RAM)
#   --comfyui | --no-comfyui   install ComfyUI for images and video (default: yes)
#   --gpu cpu|nvidia|amd|intel PyTorch build for ComfyUI (default: detected, see check-system)
#   --video                    also the AnimateDiff nodes and motion model (~1.8 GB)
#   --storyboard               also Qwen-Image 2.1 Turbo (~17 GB; same character from scene to scene,
#                              transparent images, /api/v1/storyboards); implies --video
#   --music                    also ACE-Step 1.5 Turbo (~10 GB; background music and songs, /api/v1/music)
#   --video-wan                also Wan 2.2 TI2V 5B (~18 GB; video from text, or a video profile's
#                              character animated; a GPU with 8 GB or more)
#   --no-models                don't download the SD 1.5 checkpoint (~2 GB)
#   --no-service               don't run ComfyUI as a boot service (systemd, needs sudo)
#   --voice NAME               Piper voice, repeatable (default en_US-kristin-medium); --no-voice
#   --voice-languages en,fr    also the good pinned Piper voices of these languages (en+fr: 27, ~2.0 GB)
#   --bundled-postgres         use the bundled Postgres (default on a new install)
#   --shared-postgres DIR      use the shared Postgres of standalone-postgresql-container in DIR
#   --offline [DIR]            install from an offline bundle (default DIR: ./offline)
#   --upgrade                  move engines to the versions of versions.env (scripts/upgrade.sh)
#   --no-start                 configure and install only, don't start the containers
#   --no-test                  skip the smoke test at the end
source "$(dirname "$0")/scripts/lib.sh"
S="$ROOT/scripts"

OLLAMA=""; MODEL=""; MODEL_TIER=""; PULL=""; COMFY=""; GPU=""; VIDEO=0; STORYBOARD=0; MUSIC=0; WAN=0; MODELS=1; SERVICE=""
VOICES=(); VOICE_LANGS=""; NO_VOICE=0; DB_MODE=auto; PG_DIR=""; START=1; TEST=1; ASSUME_YES=0; UPGRADE=0; OFFLINE=""
while [ $# -gt 0 ]; do case "$1" in
  --yes|-y) ASSUME_YES=1; shift ;;
  --ollama) OLLAMA="$2"; shift 2 ;;
  --model) MODEL="$2"; shift 2 ;;
  --model-tier) [ "$#" -ge 2 ] || die "--model-tier requires small|balanced|powerful|writer-small|writer"; MODEL_TIER="$2"; shift 2 ;;
  --no-pull) PULL=0; shift ;;
  --comfyui) COMFY=1; shift ;;
  --no-comfyui) COMFY=0; shift ;;
  --gpu) GPU="$2"; shift 2 ;;
  --video) VIDEO=1; shift ;;
  --storyboard) STORYBOARD=1; VIDEO=1; shift ;;
  --music) MUSIC=1; shift ;;
  --video-wan) WAN=1; shift ;;
  --no-models) MODELS=0; shift ;;
  --no-service) SERVICE=0; shift ;;
  --voice) VOICES+=("$2"); shift 2 ;;
  --voice-languages) VOICE_LANGS="${2//,/ }"; shift 2 ;;
  --no-voice) NO_VOICE=1; shift ;;
  --bundled-postgres) DB_MODE=bundled; shift ;;
  --shared-postgres) DB_MODE=shared; PG_DIR="$2"; shift 2 ;;
  --offline) if [ -n "${2:-}" ] && [ "${2#-}" = "$2" ]; then OFFLINE="$2"; shift 2; else OFFLINE="$ROOT/offline"; shift; fi ;;
  --upgrade) UPGRADE=1; shift ;;
  --no-start) START=0; shift ;;
  --no-test) TEST=0; shift ;;
  -h|--help) sed -n '2,/^source/p' "$0" | sed '$d; s/^# \{0,1\}//'; exit 0 ;;
  *) die "Unknown option $1 (--help)" ;;
esac; done
export ASSUME_YES
[ -z "$OLLAMA" ] || case "$OLLAMA" in native|docker|skip) ;; *) die "--ollama native|docker|skip" ;; esac
[ -z "$MODEL_TIER" ] || case "$MODEL_TIER" in small|balanced|powerful|writer-small|writer) ;; *) die "--model-tier small|balanced|powerful|writer-small|writer" ;; esac
[ -z "$MODEL" ] || [ -z "$MODEL_TIER" ] || die "--model and --model-tier cannot be used together"
[ -z "$GPU" ] || case "$GPU" in cpu|nvidia|amd|intel) ;; *) die "--gpu cpu|nvidia|amd|intel" ;; esac
step() { printf '\n\033[1m[%s] %s\033[0m\n' "$1" "$2"; }
COMFY_DIR="$ENGINES_DIR/ComfyUI"

if [ -n "$OFFLINE" ]; then
  OFFLINE="$(cd "$OFFLINE" 2>/dev/null && pwd)" || die "Offline bundle folder not found (--offline DIR)"
  [ -f "$OFFLINE/manifest.env" ] || die "$OFFLINE is not an offline bundle (no manifest.env): scripts/bundle.sh makes one"
  # shellcheck source=/dev/null
  source "$OFFLINE/manifest.env"
  [ "${BUNDLE_TARGET:-}" = linux ] || die "This bundle is for ${BUNDLE_TARGET:-?}, not Linux"
  export JARVIS_OFFLINE_DIR="$OFFLINE"; OFFLINE_DIR="$OFFLINE"
  GPU="${GPU:-${BUNDLE_GPU:-}}"; [ "${BUNDLE_VIDEO:-0}" = 1 ] && VIDEO=1; [ "${BUNDLE_STORYBOARD:-0}" = 1 ] && STORYBOARD=1; [ "${BUNDLE_SD15:-1}" = 1 ] || MODELS=0
  [ -n "${BUNDLE_GPU:-}" ] || COMFY="${COMFY:-0}"
  PULL=0
fi

# --- 1. Prerequisites ----------------------------------------------------------------------
step 1 "Prerequisites"
"$S/check-system.sh" | sed 's/^/  /'
command -v curl >/dev/null || die "curl required (sudo apt install curl)"
command -v docker >/dev/null || die "Docker required: https://docs.docker.com/engine/install/ (then: sudo usermod -aG docker \$USER, log in again)"
docker info >/dev/null 2>&1 || die "Docker is installed but not reachable: start it (sudo systemctl start docker), or add yourself to the docker group"
cv="$(docker compose version --short 2>/dev/null | sed 's/^v//')" || true
[ -n "$cv" ] || die "Docker Compose plugin required (sudo apt install docker-compose-plugin)"
[ "$(printf '%s\n2.20\n' "$cv" | sort -V | head -1)" = 2.20 ] || die "Docker Compose 2.20 or newer required (found $cv)"
# Docker Desktop for Linux has no docker0 bridge: engines then listen on 127.0.0.1
if grep -qi 'docker desktop' <<<"$(docker info --format '{{.OperatingSystem}}' 2>/dev/null)"; then
  export OLLAMA_LISTEN="${OLLAMA_LISTEN:-127.0.0.1}" COMFYUI_LISTEN="${COMFYUI_LISTEN:-127.0.0.1}"
  info "Docker Desktop: Ollama and ComfyUI will listen on 127.0.0.1"
fi
info "Docker $(docker version --format '{{.Server.Version}}'), Compose $cv"
if [ -n "$OFFLINE" ]; then
  info "Loading the container images of the offline bundle"
  docker load -i "$OFFLINE/images.tar"
fi

# --- 2. Settings (.env) --------------------------------------------------------------------
step 2 "Settings (.env)"
if [ -f "$ENV_FILE" ]; then info "Keeping the existing .env"
else cp "$ROOT/.env.example" "$ENV_FILE"; chmod 600 "$ENV_FILE"; info "Created .env from .env.example"; fi
mkdir -p "$ROOT/data/outputs" "$ROOT/models/piper" "$ROOT/models/whisper" "$ROOT/models/kokoro"
# Docker creates a missing bind-mount folder as root: the workers (uid 1000) then cannot write to it
for d in data/outputs models/whisper models/kokoro; do
  [ -w "$ROOT/$d" ] || warn "$d is not writable by $(id -un): run  sudo chown -R $(id -u):$(id -g) $ROOT/$d"
done
# CPU ceiling (scripts/lib.sh): the slice, and the containers in it
slice="$(jarvis_slice_name)"
if [ -n "$slice" ]; then
  JARVIS_CPU_PERCENT="$(env_get JARVIS_CPU_PERCENT)" jarvis_slice_install
  env_set JARVIS_CGROUP_PARENT "$slice"
fi
if [ "$(env_get JARVIS_WHISPER_MODEL)" = small ] || [ -z "$(env_get JARVIS_WHISPER_MODEL)" ]; then
  env_set JARVIS_WHISPER_REVISION "$WHISPER_SMALL_REVISION"
fi
if [ -n "$OFFLINE" ]; then
  env_list_add COMPOSE_FILE "${OFFLINE#"$ROOT"/}/compose.offline.yaml" ';'
  env_set HF_HUB_OFFLINE 1
  info "Offline: images from the bundle only, no Hugging Face access from the containers"
fi

# --- 3. Database ---------------------------------------------------------------------------
step 3 "Database"
url="$(env_get JARVIS_DATABASE_URL)"
if [ "$DB_MODE" = auto ]; then
  if [ -z "$url" ] || [[ "$url" == *CHANGE_ME* ]] || [[ "$url" == *@db:* ]]; then DB_MODE=bundled; else DB_MODE=external; fi
fi
case "$DB_MODE" in
  bundled)
    pw="$(env_get JARVIS_DB_PASSWORD)"
    if [ -z "$pw" ]; then
      project="$(cd "$ROOT" && docker compose config 2>/dev/null | sed -n 's/^name: //p' | head -1)"
      [ -z "$(docker volume ls -q --filter "name=^${project}_postgres_data$")" ] \
        || warn "A bundled Postgres volume exists but .env has no JARVIS_DB_PASSWORD: if it fails to connect, remove the volume (docker compose down -v) or restore the old password"
      pw="$(random_hex 24)"; env_set JARVIS_DB_PASSWORD "$pw"; info "Generated the database password"
    fi
    env_set JARVIS_DATABASE_URL "postgresql+psycopg://jarvis:${pw}@db:5432/jarvis"
    env_list_add COMPOSE_PROFILES db ,
    env_list_remove COMPOSE_FILE compose.shared-postgres.yaml ';'
    info "Bundled Postgres (container jarvis-db, volume postgres_data)" ;;
  shared)
    [ -d "$PG_DIR" ] || die "Not a folder: $PG_DIR"
    net="$(env_get SHARED_NETWORK)"; net="${net:-vps_microservices}"
    docker network inspect "$net" >/dev/null 2>&1 || die "Docker network $net not found: start the shared Postgres first (or set SHARED_NETWORK in .env)"
    "$S/register-postgres-db.sh" --postgres-dir "$PG_DIR"
    env_list_add COMPOSE_FILE compose.shared-postgres.yaml ';'
    env_list_remove COMPOSE_PROFILES db ,
    info "Shared Postgres on network $net" ;;
  external)
    env_list_remove COMPOSE_PROFILES db ,
    info "Keeping the external database of .env (${url%%:*}://…@${url#*@}); --bundled-postgres to switch" ;;
esac

# --- 4. Ollama (LLM) -----------------------------------------------------------------------
step 4 "Ollama (LLM)"
MODEL="${MODEL:-$(env_get JARVIS_OLLAMA_DEFAULT_MODEL)}"; MODEL="${MODEL:-$OLLAMA_DEFAULT_MODEL}"
MODEL_SIZE="model-dependent size"
case "$MODEL_TIER" in
  small) MODEL=qwen3:1.7b; MODEL_SIZE="~1.4 GB" ;;
  balanced) MODEL=qwen3:4b-instruct; MODEL_SIZE="~2.5 GB" ;;
  powerful) MODEL=qwen3:14b; MODEL_SIZE="~9.3 GB" ;;
  writer-small) MODEL=gemma4:e4b; MODEL_SIZE="~6.6 GB" ;;
  writer) MODEL=gemma4:26b; MODEL_SIZE="~18 GB" ;;
  *) case "$MODEL" in
    qwen3:1.7b) MODEL_SIZE="~1.4 GB" ;;
    qwen3:4b-instruct) MODEL_SIZE="~2.5 GB" ;;
    qwen3:14b) MODEL_SIZE="~9.3 GB" ;;
    gemma4:e4b) MODEL_SIZE="~6.6 GB" ;;
    gemma4:26b) MODEL_SIZE="~18 GB" ;;
  esac ;;
esac
if [ -z "$OLLAMA" ]; then
  # Keep the current choice on a re-run / upgrade
  if command -v ollama >/dev/null; then OLLAMA=native
  elif [[ ",$(env_get COMPOSE_PROFILES)," == *,ollama,* ]]; then OLLAMA=docker
  elif [ -n "$OFFLINE" ]; then OLLAMA=docker
  elif ask "Install Ollama on this machine (needs sudo; 'n' = run it in Docker, CPU only)?" y; then OLLAMA=native
  else OLLAMA=docker; fi
fi
if [ -z "$PULL" ] && [ "$OLLAMA" != skip ]; then ask "Pull the model $MODEL ($MODEL_SIZE)?" y && PULL=1 || PULL=0; fi
env_set JARVIS_OLLAMA_DEFAULT_MODEL "$MODEL"
case "$OLLAMA" in
  native)
    env_list_remove COMPOSE_PROFILES ollama ,
    [ "$(env_get JARVIS_OLLAMA_URL)" != http://ollama:11434 ] || env_set JARVIS_OLLAMA_URL http://host.docker.internal:11434
    args=("$MODEL"); if [ "$PULL" = 1 ]; then args+=(--pull); else args+=(--no-pull); fi
    [ "$UPGRADE" = 1 ] && args+=(--upgrade)
    "$S/install-ollama.sh" "${args[@]}" ;;
  docker)
    env_list_add COMPOSE_PROFILES ollama ,
    env_set JARVIS_OLLAMA_URL http://ollama:11434
    info "Ollama in Docker (container jarvis-ollama, models in ./models/ollama)$([ "$PULL" = 1 ] && echo "; $MODEL is pulled after the start")" ;;
  skip) info "Skipped: JARVIS_OLLAMA_URL in .env says where Ollama runs" ;;
esac

# --- 5. ComfyUI (images, video) ------------------------------------------------------------
step 5 "ComfyUI (images, video, music)"
if [ -z "$COMFY" ]; then
  if [ -x "$COMFY_DIR/venv/bin/python" ]; then COMFY=1
  else ask "Install ComfyUI for images and video (PyTorch, several GB)?" y && COMFY=1 || COMFY=0; fi
fi
if [ "$COMFY" = 1 ]; then
  GPU="${GPU:-$(cat "$COMFY_DIR/.jarvis-gpu" 2>/dev/null || suggest_gpu)}"
  [ -d "$COMFY_DIR/custom_nodes/ComfyUI-AnimateDiff-Evolved" ] && VIDEO=1
  [ -f "$COMFY_DIR/models/$QWEN21_UNET_FILE" ] && STORYBOARD=1  # re-run: keep it
  [ -f "$COMFY_DIR/models/${ACE15_UNET_FILE#split_files/}" ] && MUSIC=1
  [ -f "$COMFY_DIR/models/${WAN22_UNET_FILE#split_files/}" ] && WAN=1
  if [ -x "$COMFY_DIR/venv/bin/python" ] && [ "$(cat "$COMFY_DIR/.jarvis-gpu" 2>/dev/null)" = "$GPU" ] \
     && [ "$(cat "$COMFY_DIR/.jarvis-commit" 2>/dev/null)" = "$COMFYUI_COMMIT" ] \
     && { [ "$VIDEO" = 0 ] || [ -d "$COMFY_DIR/custom_nodes/ComfyUI-AnimateDiff-Evolved" ]; }; then
    info "ComfyUI $COMFYUI_VERSION already installed in $COMFY_DIR ($GPU)"
  else
    args=(--gpu "$GPU"); [ "$VIDEO" = 1 ] && args+=(--video)
    "$S/install-comfyui.sh" "${args[@]}"
  fi
  if [ "$MODELS" = 1 ]; then
    models=(sd15); [ "$VIDEO" = 1 ] && models+=(animatediff); [ "$STORYBOARD" = 1 ] && models+=(qwen21)
    [ "$MUSIC" = 1 ] && models+=(ace15)
    [ "$WAN" = 1 ] && models+=(wan22)
    "$S/download-comfy-models.sh" "${models[@]}"
  fi
else info "Skipped"; fi

# --- 6. Piper voices (text to speech) ------------------------------------------------------
step 6 "Piper voices"
# Without --voice: the default set, unless its licence keeps it from being offered
if [ "${#VOICES[@]}" -eq 0 ]; then
  VOICES=("$(env_get JARVIS_PIPER_DEFAULT_VOICE)")
  if voice_offered "${VOICES[0]}"; then :; else VOICES=(en_US-kristin-medium); env_set JARVIS_PIPER_DEFAULT_VOICE en_US-kristin-medium; fi
fi
[ -n "${VOICES[0]}" ] || VOICES=(en_US-kristin-medium)
if [ "$NO_VOICE" = 1 ]; then info "Skipped"
else
  for v in "${VOICES[@]}"; do "$S/download-piper-voice.sh" "$v"; done
  # shellcheck disable=SC2086 # one argument per language
  [ -z "$VOICE_LANGS" ] || "$S/download-piper-voices.sh" $VOICE_LANGS
  [ -f "$ROOT/models/piper/$(env_get JARVIS_PIPER_DEFAULT_VOICE).onnx" ] || env_set JARVIS_PIPER_DEFAULT_VOICE "${VOICES[0]}"
fi

if [ "$START" = 0 ]; then
  info "Installed. Start with: docker compose up -d --build   (then scripts/create-key.sh admin --admin)"
  exit 0
fi

# --- 7. Start ------------------------------------------------------------------------------
step 7 "Start JARVIS"
cd "$ROOT"
if [ -n "$OFFLINE" ]; then docker compose up -d --no-build; else docker compose up -d --build; fi
port="$(env_get JARVIS_PORT)"; BASE="http://127.0.0.1:${port:-18000}"
info "Waiting for the API on $BASE"
for i in $(seq 90); do curl -fsS "$BASE/health" >/dev/null 2>&1 && break; sleep 2
  [ "$i" = 90 ] && { docker compose ps; docker compose logs --tail 30 api; die "The API did not start (logs above)"; }; done
info "API online: $BASE/docs"
if [ "$OLLAMA" = docker ] && [ "$PULL" = 1 ]; then
  info "Pulling $MODEL into the Ollama container"
  if [ -t 1 ]; then docker compose exec -T ollama ollama pull "$MODEL"
  else docker compose exec -T ollama ollama pull "$MODEL" 2>&1 | tr '\r' '\n' | sed 's/\x1b\[[0-9;?]*[A-Za-z]//g' | grep -vE '^\s*$|pulling manifest' | tail -1; fi
fi
if [ -z "$OFFLINE" ] && [ "$(env_get JARVIS_WHISPER_MODEL)" = small ]; then
  "$S/download-whisper-model.sh"
fi
if [ "$COMFY" = 1 ]; then
  listen="${COMFYUI_LISTEN:-$(docker_host_ip)}"; listen="${listen:-127.0.0.1}"
  if systemctl cat jarvis-comfyui >/dev/null 2>&1; then
    [ "$UPGRADE" = 1 ] && { info "Restarting the ComfyUI service"; sudo systemctl restart jarvis-comfyui; }
    info "ComfyUI runs as the jarvis-comfyui service"
  elif curl -fsS "http://$listen:8188/system_stats" >/dev/null 2>&1; then info "ComfyUI already running on $listen:8188"
  elif [ "$SERVICE" != 0 ] && command -v systemctl >/dev/null && ask "Run ComfyUI as a service, started at boot (needs sudo)?" y; then
    "$S/comfyui-service.sh" install
  else
    nohup "$S/start-comfyui.sh" > "$ENGINES_DIR/comfyui.log" 2>&1 &
    info "ComfyUI started in the background until the next reboot (log: $ENGINES_DIR/comfyui.log)"
  fi
  info "Waiting for ComfyUI on http://$listen:8188"
  for _ in $(seq 90); do curl -fsS "http://$listen:8188/system_stats" >/dev/null 2>&1 && break; sleep 2; done
fi

# --- 8. Admin key and check ----------------------------------------------------------------
step 8 "Admin key and check"
KEY=""; CHECK_KEY=""
new_key() { grep -oE 'jv_[A-Za-z0-9_-]+' <<<"$(docker compose exec -T api python -m jarvis.cli create-key "$@")" | head -1; }
if grep -qE '^admin ' <<<"$(docker compose exec -T api python -m jarvis.cli list-keys)"; then
  info "An 'admin' key exists already. Keys for apps: scripts/create-key.sh <name>"
  if [ "$TEST" = 1 ]; then  # re-run: check with a temporary key, revoked right after
    CHECK_KEY="install-check-$(random_hex 4)"; KEY="$(new_key "$CHECK_KEY")"
  fi
else
  KEY="$(new_key admin --admin)"
  printf '\n  Admin API key (shown once, keep it somewhere safe):\n\n    \033[1m%s\033[0m\n\n' "$KEY"
fi
if [ "$TEST" = 1 ] && [ -n "$KEY" ]; then
  if command -v jq >/dev/null; then "$S/smoke-test.sh" "$KEY" "$BASE" || warn "Smoke test failed (output above)"
  else warn "jq not installed: smoke test skipped (sudo apt install jq; scripts/smoke-test.sh <key>)"; fi
fi
[ -n "$CHECK_KEY" ] && docker compose exec -T api python -m jarvis.cli revoke-key "$CHECK_KEY" >/dev/null

cat <<EOF

$(info "JARVIS is installed")
  API and docs    $BASE/docs
  New app key     scripts/create-key.sh my-app
  Containers      docker compose ps | logs -f | down
  Upgrade         scripts/upgrade.sh          Uninstall   scripts/uninstall.sh
EOF
