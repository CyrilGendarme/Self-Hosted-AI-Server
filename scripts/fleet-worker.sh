#!/usr/bin/env bash
# An AI server of a JARVIS fleet: installs only the engines and models chosen here, joins the hub
# of a join code (made on the hub: scripts/fleet-hub.sh add-worker NAME) and runs its jobs.
# Linux (macOS: process mode). Docker optional (workers then run as processes).
#
#   scripts/fleet-worker.sh install --join CODE [what it offers]
#       --join CODE | --join-file FILE  the hub's join code for this server (its name comes with it);
#                                a code of another hub moves this server to that hub
#     Chat (Ollama):
#       --llm MODELS             Ollama models, comma-separated (e.g. qwen3:14b,qwen3:4b-instruct);
#                                "default" = the hub's default model
#       --llm-max N              chats at once (default 1)
#       --ollama native|docker   Ollama on the host (default; GPU, needs sudo) or in Docker (CPU)
#     Images and video (ComfyUI):
#       --images sd15,sdxl       image models: SD 1.5 (~2 GB; generate + edit), SDXL (~6.5 GB)
#       --video                  AnimateDiff video (SD 1.5 + ~1.8 GB)
#       --storyboard             Qwen-Image 2.1 Turbo (~17 GB; storyboards, qwen21 templates)
#       --music                  ACE-Step 1.5 Turbo (~10 GB; background music and songs, ace15_music)
#       --gpu cpu|nvidia|amd|intel  PyTorch build (default: detected)
#       --comfy-max N            ComfyUI jobs at once (default 1: one GPU)
#       --raw                    also raw ComfyUI workflows (admin keys)
#     Speech:
#       --tts                    text to speech: the hub's default Piper voice, Kokoro on first use
#       --voice NAME             one more Piper voice (repeatable)
#       --voice-languages en,fr  every pinned Piper voice of these languages
#       --stt                    speech to text (the hub's Whisper model, downloaded on first use)
#       --clone                  voice cloning (Chatterbox, 23 languages): heavy, ~3 GB of models
#                                and PyTorch, slow on CPU; reference voices in models/chatterbox-voices
#     Other:
#       --mode auto|docker|process  how workers run (default auto: Docker when usable)
#       --yes                    no questions
#   scripts/fleet-worker.sh status    this server's state as the hub sees it
#   scripts/fleet-worker.sh check     tunnel, hub version, engines, what would be offered
#   scripts/fleet-worker.sh stop      leaves the fleet (running jobs finish first)
#   scripts/fleet-worker.sh start     joins again
#   scripts/fleet-worker.sh leave     stops and removes the cron entry (engines and models stay)
source "$(dirname "$0")/lib.sh"
S="$ROOT/scripts"
AGENT="$ROOT/fleet/jarvis_node.py"
STATE="${JARVIS_NODE_STATE:-$HOME/.jarvis-node}"   # another folder: several servers on one machine (tests)

usage() { sed -n '2,/^source/p' "$0" | sed '$d; s/^# \{0,1\}//'; exit "${1:-0}"; }
step() { printf '\n\033[1m[%s] %s\033[0m\n' "$1" "$2"; }
config_path() { for f in "$STATE/jarvis_node.toml" "$STATE/jarvis_node.json"; do [ -f "$f" ] && { echo "$f"; return; }; done
  die "Not set up: scripts/fleet-worker.sh install --join CODE ..."; }
json_get() { python3 -c 'import json,sys; v=json.load(sys.stdin); [v:=v[k] for k in sys.argv[1:]]; print(v)' "$@"; }

cron_line() { echo "*/5 * * * * python3 $AGENT ensure -c $1 >/dev/null 2>&1"; }
cron_set() {
  command -v crontab >/dev/null || { warn "crontab not found: start the agent at boot yourself: $(cron_line "$1")"; return; }
  ({ crontab -l 2>/dev/null | grep -vF "$AGENT ensure" || true; }; cron_line "$1") | crontab -   # no crontab yet: grep fails
}
cron_remove() { command -v crontab >/dev/null && { crontab -l 2>/dev/null | grep -vF "$AGENT ensure" || true; } | crontab - || true; }

cmd_install() {
  local code="" code_file="" llm="" llm_max=1 ollama=native images="" video=0 storyboard=0 music=0 gpu="" comfy_max=1
  local raw=0 tts=0 stt=0 clone=0 voices=() voice_langs="" mode=auto
  while [ $# -gt 0 ]; do case "$1" in
    --join) code="${2:?--join CODE}"; shift 2 ;;
    --join-file) code_file="${2:?--join-file FILE}"; shift 2 ;;
    --llm) llm="${2:?--llm MODELS}"; shift 2 ;;
    --llm-max) llm_max="${2:?}"; shift 2 ;;
    --ollama) ollama="${2:?}"; shift 2 ;;
    --images) images="${2:?--images sd15,sdxl}"; shift 2 ;;
    --video) video=1; shift ;;
    --storyboard) storyboard=1; shift ;;
    --music) music=1; shift ;;
    --gpu) gpu="${2:?}"; shift 2 ;;
    --comfy-max) comfy_max="${2:?}"; shift 2 ;;
    --raw) raw=1; shift ;;
    --tts) tts=1; shift ;;
    --voice) tts=1; voices+=("${2:?}"); shift 2 ;;
    --voice-languages) tts=1; voice_langs="${2//,/ }"; shift 2 ;;
    --stt) stt=1; shift ;;
    --clone) clone=1; shift ;;
    --mode) mode="${2:?}"; shift 2 ;;
    --yes|-y) export ASSUME_YES=1; shift ;;
    -h|--help) usage ;;
    *) die "Unknown option $1 (--help)" ;;
  esac; done
  [ -n "$code" ] || [ -n "$code_file" ] || die "--join CODE: made on the hub with scripts/fleet-hub.sh add-worker NAME"
  case "$ollama" in native|docker) ;; *) die "--ollama native|docker" ;; esac
  case "$mode" in auto|docker|process) ;; *) die "--mode auto|docker|process" ;; esac
  [ -z "$gpu" ] || case "$gpu" in cpu|nvidia|amd|intel) ;; *) die "--gpu cpu|nvidia|amd|intel" ;; esac
  [[ "$llm_max$comfy_max" =~ ^[0-9]+$ ]] || die "--llm-max / --comfy-max: numbers"

  # What ComfyUI needs: models to download, templates to offer
  local models=() templates=() m
  for m in ${images//,/ }; do case "$m" in
    sd15) models+=(sd15); templates+=(txt2img_sd15 img2img_sd15) ;;
    sdxl) models+=(sdxl); templates+=(txt2img_sdxl) ;;
    *) die "--images: sd15 and/or sdxl (not $m)" ;;
  esac; done
  [ "$video" = 0 ] || { models+=(sd15 animatediff); templates+=(animatediff_txt2vid animatediff_txt2vid_1080p); }
  [ "$storyboard" = 0 ] || { models+=(qwen21); templates+=(qwen21 qwen21_edit); }
  [ "$music" = 0 ] || { models+=(ace15); templates+=(ace15_music); }
  local comfy=0; [ "${#templates[@]}" = 0 ] || comfy=1
  [ -n "$llm" ] || [ "$comfy" = 1 ] || [ "$tts" = 1 ] || [ "$stt" = 1 ] || [ "$clone" = 1 ] \
    || die "Offers nothing: choose --llm, --images, --video, --storyboard, --music, --tts, --stt and/or --clone"

  step 1 "Prerequisites"
  command -v python3 >/dev/null || die "python3 required (3.10+)"
  python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || die "Python 3.10+ required"
  command -v ssh >/dev/null || die "ssh required (sudo apt install openssh-client)"
  command -v curl >/dev/null || die "curl required"
  local dhost=""
  if [ "$mode" != process ] && command -v docker >/dev/null && docker info >/dev/null 2>&1; then
    dhost="$(docker_host_ip)"
    info "Docker $(docker version --format '{{.Server.Version}}'): workers run in containers"
  else
    [ "$mode" != docker ] || die "--mode docker: Docker not usable here"
    [ "$ollama" = native ] || die "--ollama docker needs Docker"
    info "No Docker: workers run as processes"
  fi
  [ -n "$dhost" ] || { dhost=127.0.0.1; export OLLAMA_LISTEN=127.0.0.1 COMFYUI_LISTEN=127.0.0.1; }

  step 2 "Join the hub"
  local args=(join --state-dir "$STATE" --repository "$ROOT" --mode "$mode"
              --ollama-url "http://$dhost:11434" --comfyui-url "http://$dhost:8188")
  if [ -n "$code_file" ]; then args+=(--code-file "$code_file"); else args+=(--code "$code"); fi
  local hub_default="" joined
  if [ -n "$llm" ]; then
    if [[ ",$llm," == *,default,* ]]; then   # the hub's default model, from the join code
      [ -z "$code_file" ] || code="$(cat "$code_file")"
      hub_default="$(JOIN_CODE="$code" python3 -c 'import os, sys; sys.path.insert(0, sys.argv[1]); import jarvis_node as j
print(j.decode_join(os.environ["JOIN_CODE"])["worker_env"].get("JARVIS_OLLAMA_DEFAULT_MODEL", ""))' "$ROOT/fleet")" \
        || die "Join code refused (above)"
      [ -n "$hub_default" ] || die "The hub has no default model: name the models (--llm qwen3:4b-instruct)"
      llm="$(sed "s/\(^\|,\)default\(,\|$\)/\1$hub_default\2/" <<<"$llm")"
    fi
    args+=(--llm "$llm" --llm-max "$llm_max")
  fi
  if [ "$comfy" = 1 ]; then
    args+=(--comfy-templates "$(printf '%s\n' "${templates[@]}" | awk '!s[$0]++' | paste -sd, -)" --comfy-max "$comfy_max")
    [ "$raw" = 0 ] || args+=(--raw)
  fi
  [ "$tts" = 0 ] || args+=(--tts)
  [ "$stt" = 0 ] || args+=(--stt)
  [ "$clone" = 0 ] || args+=(--clone)
  joined="$(python3 "$AGENT" "${args[@]}")" || die "Join code refused (above)"
  local name hub config
  name="$(json_get name <<<"$joined")"; hub="$(json_get hub <<<"$joined")"; config="$(json_get config <<<"$joined")"
  info "Server $name of the hub $hub: $config"

  step 3 "Chat (Ollama)"
  if [ -z "$llm" ]; then info "Skipped"
  else
    local list=(${llm//,/ })
    if [ "$ollama" = native ]; then
      "$S/install-ollama.sh" "${list[0]}" --pull
      for m in "${list[@]:1}"; do OLLAMA_HOST="$dhost:11434" ollama pull "$m"; done
    else
      local image; image="$(awk '/^  ollama:/{f=1} f && /image:/{print $2; exit}' "$ROOT/compose.yaml")"
      mkdir -p "$ROOT/models/ollama"
      docker inspect jarvis-ollama >/dev/null 2>&1 || docker run -d --name jarvis-ollama --restart unless-stopped \
        -p "$dhost:11434:11434" -e OLLAMA_KEEP_ALIVE=30m -v "$ROOT/models/ollama:/root/.ollama" "$image" >/dev/null
      for _ in $(seq 30); do curl -fsS "http://$dhost:11434/api/version" >/dev/null 2>&1 && break; sleep 1; done
      for m in "${list[@]}"; do docker exec jarvis-ollama ollama pull "$m"; done
    fi
    info "Ollama models: ${list[*]}"
  fi

  step 4 "Images, video and music (ComfyUI)"
  if [ "$comfy" = 0 ]; then info "Skipped"
  else
    local cdir="$ENGINES_DIR/ComfyUI" cargs
    gpu="${gpu:-$(cat "$cdir/.jarvis-gpu" 2>/dev/null || suggest_gpu)}"
    cargs=(--gpu "$gpu"); { [ "$video" = 1 ] || [ "$storyboard" = 1 ]; } && cargs+=(--video)
    "$S/install-comfyui.sh" "${cargs[@]}"
    # shellcheck disable=SC2046 # one argument per model
    "$S/download-comfy-models.sh" $(printf '%s\n' "${models[@]}" | awk '!s[$0]++')
    if curl -fsS "http://$dhost:8188/system_stats" >/dev/null 2>&1; then info "ComfyUI already running"
    elif command -v systemctl >/dev/null && ask "Run ComfyUI as a service, started at boot (needs sudo)?" y; then
      "$S/comfyui-service.sh" install
    else
      nohup "$S/start-comfyui.sh" > "$ENGINES_DIR/comfyui.log" 2>&1 &
      info "ComfyUI started until the next reboot (log: $ENGINES_DIR/comfyui.log)"
    fi
    for _ in $(seq 90); do curl -fsS "http://$dhost:8188/system_stats" >/dev/null 2>&1 && break; sleep 2; done
  fi

  step 5 "Speech"
  if [ "$tts" = 1 ]; then
    local default_voice; default_voice="$(json_get worker_env JARVIS_PIPER_DEFAULT_VOICE <<<"$joined")"
    for m in ${default_voice:-en_US-lessac-medium} "${voices[@]}"; do "$S/download-piper-voice.sh" "$m"; done
    # shellcheck disable=SC2086 # one argument per language
    [ -z "$voice_langs" ] || "$S/download-piper-voices.sh" $voice_langs
    info "Kokoro voices: downloaded by the first Kokoro job (models/kokoro)"
  fi
  [ "$stt" = 0 ] || info "Whisper $(json_get worker_env JARVIS_WHISPER_MODEL <<<"$joined" | grep . || echo small): downloaded by the first transcription (models/whisper)"
  [ "$clone" = 0 ] || info "Voice cloning: its models (~3.2 GB, models/chatterbox) and packages (PyTorch) come with its first job"
  [ "$tts$stt$clone" != 000 ] || info "Skipped"

  step 6 "Start"
  python3 "$AGENT" check -c "$config" || warn "Check failed (above): the agent keeps retrying; logs in $STATE/logs"
  cron_set "$config"
  python3 "$AGENT" ensure -c "$config"
  cat <<EOF

$(info "Server $name works for the hub $hub")
  State     scripts/fleet-worker.sh status        (on the hub: scripts/fleet-hub.sh workers)
  Logs      $STATE/logs/
  Change    run install again with other options; another hub: a join code of that hub
  Leave     scripts/fleet-worker.sh leave
EOF
}

case "${1:-}" in
  install) shift; cmd_install "$@" ;;
  status) python3 "$AGENT" status -c "$(config_path)" ;;
  check) python3 "$AGENT" check -c "$(config_path)" ;;
  stop) python3 "$AGENT" stop -c "$(config_path)" ;;
  start) c="$(config_path)"; cron_set "$c"; python3 "$AGENT" ensure -c "$c" ;;
  leave) c="$(config_path)"; cron_remove; python3 "$AGENT" stop -c "$c"
         info "Left the fleet. Engines and models stay; to join again: scripts/fleet-worker.sh start" ;;
  -h|--help|"") usage ;;
  *) die "Unknown command $1 (--help)" ;;
esac
