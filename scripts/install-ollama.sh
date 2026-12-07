#!/usr/bin/env bash
# Installs Ollama (official script: systemd service) and makes it reachable by the JARVIS
# containers only: it listens on the docker0 address, not on the LAN.
#   scripts/install-ollama.sh [model]        default model: qwen3:4b (~2.5 GB, asks first)
source "$(dirname "$0")/lib.sh"
MODEL="${1:-qwen3:4b}"
if ! command -v ollama >/dev/null; then
  info "Installing Ollama (https://ollama.com/install.sh, needs sudo)"
  curl -fsSL https://ollama.com/install.sh | sh
fi
# OLLAMA_LISTEN overrides (e.g. 127.0.0.1 with Docker Desktop on Linux, which forwards it)
HOST_IP="${OLLAMA_LISTEN:-$(docker_host_ip)}"
[ -n "$HOST_IP" ] || die "docker0 not found: start Docker Engine first, or set OLLAMA_LISTEN=127.0.0.1 (Docker Desktop)"
info "Ollama will listen on $HOST_IP:11434 (containers reach it at host.docker.internal)"
sudo mkdir -p /etc/systemd/system/ollama.service.d
printf '[Service]\nEnvironment="OLLAMA_HOST=%s:11434"\n' "$HOST_IP" | sudo tee /etc/systemd/system/ollama.service.d/jarvis.conf >/dev/null
sudo systemctl daemon-reload && sudo systemctl restart ollama
export OLLAMA_HOST="$HOST_IP:11434"
for _ in $(seq 20); do curl -sf "http://$OLLAMA_HOST/api/version" >/dev/null && break; sleep 1; done
info "Ollama $(ollama --version 2>/dev/null | tail -1)"
warn "For the ollama CLI, add to your shell profile: export OLLAMA_HOST=$HOST_IP:11434"
read -rp "Pull model $MODEL now? [y/N] " yn
[[ "$yn" =~ ^[Yy] ]] && ollama pull "$MODEL" || echo "Later: OLLAMA_HOST=$HOST_IP:11434 ollama pull $MODEL"
