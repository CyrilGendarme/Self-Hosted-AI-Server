#!/usr/bin/env bash
# Starts ComfyUI from engines/ComfyUI, listening where the JARVIS containers reach it:
# the docker0 address (not the LAN). Its web UI: http://<that address>:8188
#   scripts/start-comfyui.sh [extra ComfyUI flags]      e.g. --lowvram
source "$(dirname "$0")/lib.sh"
DIR="$ENGINES_DIR/ComfyUI"
[ -x "$DIR/venv/bin/python" ] || die "ComfyUI not installed: scripts/install-comfyui.sh"
LISTEN="${COMFYUI_LISTEN:-$(docker_host_ip)}"; LISTEN="${LISTEN:-127.0.0.1}"
FLAGS=()
GPU="$(cat "$DIR/.jarvis-gpu" 2>/dev/null)"
[ "$GPU" = cpu ] && FLAGS+=(--cpu)
# The fleet node's GPU limit (fleet/jarvis_node.py limits): --reserve-vram N or --cpu
[ -f "$DIR/.jarvis-flags" ] && read -r -a extra <"$DIR/.jarvis-flags" && FLAGS+=("${extra[@]}")
if [ "$GPU" = intel ]; then
  intel_runtime_env  # the user-space Intel driver, when installed
  # Buffers over 4 GB (video VAE decode); without it the decode runs out of memory and crashes
  export UR_L0_ENABLE_RELAXED_ALLOCATION_LIMITS=1
fi
info "ComfyUI on http://$LISTEN:8188"
# Absolute paths: the process is then identifiable (uninstall, service)
cd "$DIR" && exec "$DIR/venv/bin/python" "$DIR/main.py" --listen "$LISTEN" --port 8188 "${FLAGS[@]}" "$@"
