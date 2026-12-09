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
rec=$(suggest_gpu)
[ "$rec" = cpu ] && grep -qiE 'amd|ati|radeon' <<<"$gpus" && rec="cpu (Radeon: amd needs ROCm, recent RX / PRO cards only)"
[ "$rec" = cpu ] && grep -qi intel <<<"$gpus" && rec="cpu (Intel Arc / recent Iris Xe: intel)"
echo; echo "Suggested: scripts/install-comfyui.sh --gpu $rec"
