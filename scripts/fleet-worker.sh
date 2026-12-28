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
#       --video-wan              Wan 2.2 TI2V 5B (~18 GB; video from text or a profile's character, wan22_5b)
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
#       --studio                 studio voices (Pocket TTS, Qwen3-TTS, VoxCPM2, Ming-3.0): higher quality,
#                                1 to 7 times the length of the audio, 3 to 12 GB of memory, no GPU
#     Other:
#       --mode auto|docker|process  how workers run (default auto: Docker when usable)
#       --yes                    no questions
#   scripts/fleet-worker.sh status    this server's state as the hub sees it
#   scripts/fleet-worker.sh check     tunnel, hub version, engines, what would be offered
#   scripts/fleet-worker.sh stop      leaves the fleet (running jobs finish first)
#   scripts/fleet-worker.sh drain     takes no new job and leaves once its running jobs are done (no time
#                                     limit); drain --cancel: takes jobs again; start: joins again after
#   scripts/fleet-worker.sh start     joins again
#   scripts/fleet-worker.sh leave     stops it for good: not started at boot (engines and models stay)
#   scripts/fleet-worker.sh limits    applies the limits set in the window (cores, RAM, GPU memory) to
#                                     jarvis.slice, ComfyUI and Ollama (sudo for the slice and Ollama)
#   scripts/fleet-worker.sh limit-cpu everything this server runs for the hub (agent, workers, ComfyUI,
#                                     Ollama) inside one CPU ceiling, JARVIS_CPU_PERCENT (90) % of the
#                                     cores: Linux with systemd, once, with sudo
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

# Every cron entry of this configuration, whatever clone it was made from
cron_remove_config() {
  command -v crontab >/dev/null || return 0
  { crontab -l 2>/dev/null | grep -vF "ensure -c $1" || true; } | crontab - || true
}
node_agent() {  # config: the agent of the clone this node runs from (its node.repository), else this one
  local repo
  repo="$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import jarvis_node as j, pathlib; print(j.Config(pathlib.Path(sys.argv[2])).repository)' \
    "$ROOT/fleet" "$1" 2>/dev/null)"
  if [ -n "$repo" ] && [ -f "$repo/fleet/jarvis_node.py" ]; then echo "$repo/fleet/jarvis_node.py"; else echo "$AGENT"; fi
}
node_stop_timeout() {
  python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import jarvis_node as j, pathlib; print(int(j.Config(pathlib.Path(sys.argv[2])).stop_timeout_s))' \
    "$ROOT/fleet" "$1" 2>/dev/null || echo 1800
}
systemctl_as_user() {  # the polkit rule (jarvis_polkit_install) lets the user; else sudo (a terminal)
  systemctl "$@" 2>/dev/null || sudo systemctl "$@"
}
# Starts the agent: the system service in the CPU ceiling when it runs this configuration, else cron
agent_start() {  # config
  if jarvis_node_service_for "$1"; then
    rm -f "$(dirname "$1")/left" "$(dirname "$1")/run/drain.json"
    cron_remove_config "$1"
    systemctl_as_user start "$JARVIS_NODE_UNIT"
    info "Agent: service $JARVIS_NODE_UNIT, in $JARVIS_SLICE (logs: $(dirname "$1")/logs/agent.log)"
  else
    cron_set "$1"
    python3 "$AGENT" ensure --rejoin -c "$1"
  fi
}
agent_leave() {  # config
  if jarvis_node_service_for "$1"; then
    touch "$(dirname "$1")/left"   # not started at boot any more
    info "Stopping $JARVIS_NODE_UNIT (running jobs finish first)"
    systemctl_as_user stop "$JARVIS_NODE_UNIT"
  else
    cron_remove
    python3 "$AGENT" stop -c "$1"
  fi
}
# The agent moves from cron into the service (sudo): the running one stops first, its jobs finish
agent_to_service() {  # config
  jarvis_node_service_for "$1" && return 0
  local pidfile; pidfile="$(dirname "$1")/run/agent.pid"
  cron_remove_config "$1"
  if [ -f "$pidfile" ] && kill -0 "$(cat "$pidfile")" 2>/dev/null && ! systemctl is-active -q "$JARVIS_NODE_UNIT"; then
    info "Stopping the agent started by cron (running jobs finish first: this can take a while)"
    python3 "$AGENT" stop -c "$1"
  fi
  jarvis_node_service_install "$1" "$(node_agent "$1")" "$(node_stop_timeout "$1")"
}
# The Ollama container into the slice: recreated (its models stay in their volume)
ollama_container_to_slice() {
  command -v docker >/dev/null && docker inspect jarvis-ollama >/dev/null 2>&1 || return 0
  if [ "$(docker inspect -f '{{.HostConfig.CgroupParent}}' jarvis-ollama)" = "$JARVIS_SLICE" ]; then
    info "Ollama (container): already in $JARVIS_SLICE"; return 0
  fi
  local wd; wd="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' jarvis-ollama)"
  if [ -n "$wd" ]; then   # the hub's compose stack
    if ! awk '/^  ollama:/{f=1; next} /^  [a-z]/{f=0} f && /cgroup_parent/{found=1} END{exit !found}' "$wd/compose.yaml"; then
      warn "Ollama (container of $wd): that clone's compose.yaml has no cgroup_parent yet: update it (git pull), then run this again"
      return 0
    fi
    (cd "$wd" && JARVIS_CGROUP_PARENT="$JARVIS_SLICE" docker compose --profile ollama up -d --no-deps --force-recreate ollama)
  else                    # started by scripts/fleet-worker.sh install --ollama docker
    local image port volume
    image="$(docker inspect -f '{{.Config.Image}}' jarvis-ollama)"
    port="$(docker inspect -f '{{range $p, $b := .HostConfig.PortBindings}}{{range $b}}{{.HostIp}}{{end}}{{end}}' jarvis-ollama)"
    volume="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/root/.ollama"}}{{.Source}}{{end}}{{end}}' jarvis-ollama)"
    docker rm -f jarvis-ollama >/dev/null
    docker run -d --name jarvis-ollama --restart unless-stopped --cgroup-parent "$JARVIS_SLICE" \
      -p "${port:-127.0.0.1}:11434:11434" -e OLLAMA_KEEP_ALIVE=30m -v "$volume:/root/.ollama" "$image" >/dev/null
  fi
  info "Ollama (container): now in $JARVIS_SLICE"
}

# Everything this server runs for the hub inside one CPU ceiling (jarvis.slice): the agent and its
# workers, ComfyUI, Ollama. Once, with sudo.
cmd_limit_cpu() {
  jarvis_systemd || die "The CPU ceiling needs systemd (Linux): not available here"
  local config=""; [ -f "$STATE/jarvis_node.toml" ] || [ -f "$STATE/jarvis_node.json" ] && config="$(config_path)"
  step 1 "The ceiling: $JARVIS_SLICE"
  jarvis_slice_install
  step 2 "ComfyUI and Ollama"
  if systemctl cat jarvis-comfyui.service >/dev/null 2>&1; then
    if [ "$(systemctl show -p Slice --value jarvis-comfyui.service)" = "$JARVIS_SLICE" ]; then info "ComfyUI: already in $JARVIS_SLICE"
    elif ask "Restart ComfyUI inside the ceiling (a running image or video job is lost)?" y; then
      jarvis_slice_move_service jarvis-comfyui.service
    else warn "ComfyUI stays outside the ceiling"; fi
  fi
  if systemctl cat ollama.service >/dev/null 2>&1 && [ "$(systemctl show -p Slice --value ollama.service)" != "$JARVIS_SLICE" ]; then
    jarvis_slice_move_service ollama.service
  fi
  ollama_container_to_slice
  step 3 "The agent and its workers"
  if [ -n "$config" ]; then agent_to_service "$config"; agent_start "$config"
  else info "No fleet node set up here (scripts/fleet-worker.sh install --join CODE): skipped"; fi
  jarvis_polkit_install
  echo
  info "CPU ceiling: $(systemctl show -p CPUQuotaPerSecUSec --value "$JARVIS_SLICE") of CPU time per second for everything in $JARVIS_SLICE"
  systemd-cgls --no-pager -u "$JARVIS_SLICE" 2>/dev/null | head -20 || true
}

# The Python of process-mode workers: 3.11+ with venv (pyproject.toml); 3.12 first, what the hub and the tests run
worker_python() {
  local p
  for p in python3.12 python3 python3.13 python3.11; do
    command -v "$p" >/dev/null || continue
    "$p" -c 'import sys, venv, ensurepip; sys.exit(sys.version_info < (3, 11))' 2>/dev/null && { command -v "$p"; return 0; }
  done
  return 1
}

cmd_install() {
  local code="" code_file="" llm="" llm_max=1 ollama=native images="" video=0 storyboard=0 music=0 wan=0 gpu="" comfy_max=1
  local raw=0 tts=0 stt=0 clone=0 studio=0 voices=() voice_langs="" mode=auto worker_python=""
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
    --video-wan) wan=1; shift ;;
    --gpu) gpu="${2:?}"; shift 2 ;;
    --comfy-max) comfy_max="${2:?}"; shift 2 ;;
    --raw) raw=1; shift ;;
    --tts) tts=1; shift ;;
    --voice) tts=1; voices+=("${2:?}"); shift 2 ;;
    --voice-languages) tts=1; voice_langs="${2//,/ }"; shift 2 ;;
    --stt) stt=1; shift ;;
    --clone) clone=1; shift ;;
    --studio) studio=1; shift ;;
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
  [ "$wan" = 0 ] || { models+=(wan22); templates+=(wan22_5b); }
  local comfy=0; [ "${#templates[@]}" = 0 ] || comfy=1
  [ -n "$llm" ] || [ "$comfy" = 1 ] || [ "$tts" = 1 ] || [ "$stt" = 1 ] || [ "$clone" = 1 ] || [ "$studio" = 1 ] \
    || die "Offers nothing: choose --llm, --images, --video, --storyboard, --music, --video-wan, --tts, --stt, --clone and/or --studio"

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
    worker_python="$(worker_python)" || die "Workers run as processes here and need Python 3.11+ with its venv module \
(python3 is $(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')). Ubuntu 22.04:
  sudo add-apt-repository -y ppa:deadsnakes/ppa && sudo apt install -y python3.12 python3.12-venv
then run this install again"
    info "Workers' Python: $worker_python ($("$worker_python" --version 2>&1))"
  fi
  [ -n "$dhost" ] || { dhost=127.0.0.1; export OLLAMA_LISTEN=127.0.0.1 COMFYUI_LISTEN=127.0.0.1; }

  step 2 "Join the hub"
  local args=(join --state-dir "$STATE" --repository "$ROOT" --mode "$mode"
              --ollama-url "http://$dhost:11434" --comfyui-url "http://$dhost:8188")
  if [ -n "$code_file" ]; then args+=(--code-file "$code_file"); else args+=(--code "$code"); fi
  [ -z "$worker_python" ] || args+=(--python "$worker_python")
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
  [ "$studio" = 0 ] || args+=(--studio)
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
      local cg=(); [ -z "$(jarvis_slice_name)" ] || cg=(--cgroup-parent "$(jarvis_slice_name)")
      docker inspect jarvis-ollama >/dev/null 2>&1 || docker run -d --name jarvis-ollama --restart unless-stopped "${cg[@]}" \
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
    voice_offered "$default_voice" || default_voice=""
    for m in ${default_voice:-en_US-kristin-medium} "${voices[@]}"; do "$S/download-piper-voice.sh" "$m"; done
    # shellcheck disable=SC2086 # one argument per language
    [ -z "$voice_langs" ] || "$S/download-piper-voices.sh" $voice_langs
    info "Kokoro voices: downloaded by the first Kokoro job (models/kokoro)"
  fi
  [ "$stt" = 0 ] || info "Whisper $(json_get worker_env JARVIS_WHISPER_MODEL <<<"$joined" | grep . || echo small): downloaded by the first transcription (models/whisper)"
  [ "$clone" = 0 ] || info "Voice cloning: its models (~3.2 GB, models/chatterbox) and packages (PyTorch) come with its first job"
  [ "$studio" = 0 ] || info "Studio voices: choose their models in the window (Studio voices page) or with: python3 fleet/jarvis_node_cli.py studio install qwen (or pocket:fr, voxcpm, ming)"
  [ "$tts$stt$clone$studio" != 0000 ] || info "Skipped"

  step 6 "Start"
  python3 "$AGENT" check -c "$config" || warn "Check failed (above): the agent keeps retrying; logs in $STATE/logs"
  if jarvis_systemd && ! jarvis_node_service_for "$config" && [ "$STATE" = "$HOME/.jarvis-node" ] &&
     ask "Run the agent as a service inside the CPU ceiling (${JARVIS_CPU_PERCENT:-90} % of the CPU; needs sudo)?" y; then
    agent_to_service "$config"
  fi
  agent_start "$config"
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
  drain) shift; python3 "$AGENT" drain -c "$(config_path)" "$@" ;;
  start) agent_start "$(config_path)" ;;
  limit-cpu) cmd_limit_cpu ;;
  limits) python3 "$AGENT" limits -c "$(config_path)" ;;
  leave) agent_leave "$(config_path)"
         info "Left the fleet. Engines and models stay; to join again: scripts/fleet-worker.sh start" ;;
  -h|--help|"") usage ;;
  *) die "Unknown command $1 (--help)" ;;
esac
