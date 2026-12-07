#!/usr/bin/env bash
# What this machine has, and which --gpu option to give install-comfyui.sh.
source "$(dirname "$0")/lib.sh"
echo "OS:      $(. /etc/os-release 2>/dev/null && echo "$PRETTY_NAME" || uname -sr)"
echo "CPU:     $(lscpu | awk -F: '/Model name/{gsub(/^ +/,"",$2); print $2; exit}')"
echo "RAM:     $(free -h | awk '/Mem:/{print $2}')"
echo "Disk /:  $(df -h / | awk 'NR==2{print $4" free of "$2}')"
echo "GPU(s):"; lspci -nn 2>/dev/null | grep -Ei 'vga|3d|display' | sed 's/^/  /' || echo "  (lspci not found)"
if command -v docker >/dev/null && docker --version >/dev/null 2>&1; then
  echo "Docker:  $(docker --version)"; echo "Compose: $(docker compose version 2>/dev/null || echo 'not installed')"
else echo "Docker:  not installed"; fi
echo "Python:  $(python3 --version 2>/dev/null || echo 'not installed')"
echo "docker0: $(docker_host_ip || true)"
gpus=$(lspci 2>/dev/null | grep -Ei 'vga|3d|display' || true)
if command -v nvidia-smi >/dev/null || grep -qi nvidia <<<"$gpus"; then rec=nvidia
elif grep -qiE 'amd|ati|radeon' <<<"$gpus"; then rec="amd (ROCm: recent Radeon RX/PRO GPUs; integrated Radeon -> cpu)"
elif grep -qi intel <<<"$gpus"; then rec="intel (Arc / recent Iris Xe; older iGPU -> cpu)"
else rec=cpu; fi
echo; echo "Suggested: scripts/install-comfyui.sh --gpu $rec"
