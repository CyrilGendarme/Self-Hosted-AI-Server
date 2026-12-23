#!/usr/bin/env bash
# Installs Ollama $OLLAMA_VERSION (versions.env) with the official script of that release
# (checksum-verified; it sets up a systemd service) and makes it reachable by the JARVIS
# containers only: it listens on the docker0 address, not on the LAN.
#   scripts/install-ollama.sh [model] [--pull|--no-pull] [--upgrade]
#     --upgrade  reinstall when the installed version differs from versions.env
#     default model: qwen3:4b-instruct (~2.5 GB); asks before pulling unless --pull / --no-pull
source "$(dirname "$0")/lib.sh"
MODEL="$OLLAMA_DEFAULT_MODEL"; PULL=ask; UPGRADE=0
for a in "$@"; do case "$a" in --pull) PULL=1 ;; --no-pull) PULL=0 ;; --upgrade) UPGRADE=1 ;; -*) die "Unknown option $a" ;; *) MODEL="$a" ;; esac; done
have="$(ollama --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | tail -1 || true)"
if [ -z "$have" ] || { [ "$UPGRADE" = 1 ] && [ "$have" != "$OLLAMA_VERSION" ]; }; then
  [ -z "$OFFLINE_DIR" ] || die "Native Ollama can't be installed offline: use install.sh --ollama docker"
  info "Installing Ollama $OLLAMA_VERSION (official script, needs sudo)"
  tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
  fetch "https://raw.githubusercontent.com/ollama/ollama/v$OLLAMA_VERSION/scripts/install.sh" "$tmp/install.sh" "$OLLAMA_INSTALL_SH_SHA256"
  OLLAMA_VERSION="$OLLAMA_VERSION" sh "$tmp/install.sh"
else
  [ "$have" = "$OLLAMA_VERSION" ] || warn "Ollama $have installed, versions.env pins $OLLAMA_VERSION (--upgrade, or scripts/upgrade.sh)"
fi
# OLLAMA_LISTEN overrides (e.g. 127.0.0.1 with Docker Desktop on Linux, which forwards it)
HOST_IP="${OLLAMA_LISTEN:-$(docker_host_ip)}"
[ -n "$HOST_IP" ] || die "docker0 not found: start Docker Engine first, or set OLLAMA_LISTEN=127.0.0.1 (Docker Desktop)"
info "Ollama will listen on $HOST_IP:11434 (containers reach it at host.docker.internal)"
sudo mkdir -p /etc/systemd/system/ollama.service.d
jarvis_slice_install
printf '[Service]\nEnvironment="OLLAMA_HOST=%s:11434"\nSlice=%s\n' "$HOST_IP" "$JARVIS_SLICE" | sudo tee /etc/systemd/system/ollama.service.d/jarvis.conf >/dev/null
sudo systemctl daemon-reload && sudo systemctl restart ollama
export OLLAMA_HOST="$HOST_IP:11434"
for _ in $(seq 20); do curl -sf "http://$OLLAMA_HOST/api/version" >/dev/null && break; sleep 1; done
info "Ollama $(ollama --version 2>/dev/null | tail -1)"
warn "For the ollama CLI, add to your shell profile: export OLLAMA_HOST=$HOST_IP:11434"
if [ "$PULL" = ask ]; then ask "Pull model $MODEL now?" n && PULL=1 || PULL=0; fi
if [ "$PULL" = 1 ]; then ollama pull "$MODEL"; else echo "Later: OLLAMA_HOST=$HOST_IP:11434 ollama pull $MODEL"; fi
