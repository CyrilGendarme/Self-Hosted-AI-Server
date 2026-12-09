#!/usr/bin/env bash
# Removes JARVIS from this machine. By default it stops and removes the containers and the
# ComfyUI service but keeps your data (database, outputs, models, engines, .env), so a new
# ./install.sh brings everything back. --purge deletes those too.
#   scripts/uninstall.sh [--purge] [--yes]
#     --purge  also delete: database and Redis volumes (jobs, API keys), images, data/outputs,
#              models/, engines/ (ComfyUI), .env. Ollama itself stays (shared app; see below).
source "$(dirname "$0")/lib.sh"
PURGE=0; ASSUME_YES=0
for a in "$@"; do case "$a" in --purge) PURGE=1 ;; --yes|-y) ASSUME_YES=1 ;; *) die "Unknown option $a" ;; esac; done
cd "$ROOT" || exit 1
if [ "$PURGE" = 1 ]; then
  warn "This deletes the database (jobs, API keys), outputs, models, ComfyUI and .env in $ROOT"
  [ "$ASSUME_YES" = 1 ] || { read -rp "Type 'delete' to confirm: " c; [ "$c" = delete ] || die "Cancelled"; }
fi
if systemctl cat jarvis-comfyui >/dev/null 2>&1; then "$ROOT/scripts/comfyui-service.sh" remove; fi
pkill -f "$ENGINES_DIR/ComfyUI/main.py" 2>/dev/null && info "Stopped ComfyUI" || true
if [ -f .env ]; then
  info "Stopping and removing the containers"
  if [ "$PURGE" = 1 ]; then docker compose --profile db --profile ollama down -v --rmi local
    docker image rm jarvis-api:latest jarvis-audio:latest 2>/dev/null || true
  else docker compose --profile db --profile ollama down; fi
fi
if [ "$PURGE" = 1 ]; then
  info "Deleting data, models, engines and .env"
  rm -rf "$ROOT/data/outputs" "$ROOT/engines" "$ENGINES_DIR"
  find "$ROOT/models" -mindepth 1 -not -name .gitkeep -not -path "$ROOT/models/piper" -delete 2>/dev/null || true
  rm -f "$ROOT/.env"
  info "Purged. The repository files are still here; delete the folder to remove everything."
else
  info "Containers removed; data kept (volumes, data/, models/, engines/, .env). ./install.sh restores it."
fi
command -v ollama >/dev/null && cat <<'TXT'
Ollama (native) is not removed, other apps may use it. To remove it:
  sudo systemctl disable --now ollama && sudo rm -rf /etc/systemd/system/ollama.service* \
    /usr/local/bin/ollama /usr/local/lib/ollama /usr/share/ollama && sudo userdel ollama
TXT
true
