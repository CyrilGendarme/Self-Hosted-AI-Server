#!/usr/bin/env bash
# The desktop window of this AI server's fleet agent (fleet/jarvis_node_gui.py): connect to the
# hub or leave it, Ollama models (pull, delete, offer), ComfyUI packs, voices, capabilities.
# Set the server up once first: scripts/fleet-worker.sh install --join CODE ...
#   scripts/fleet-gui.sh              opens the window
#   scripts/fleet-gui.sh --shortcut   adds "JARVIS fleet node" to the applications menu
source "$(dirname "$0")/lib.sh"
GUI="$ROOT/fleet/jarvis_node_gui.py"

if ! python3 -c "import tkinter" 2>/dev/null; then
  if command -v apt-get >/dev/null && ask "Tk (python3-tk) is missing: install it with sudo apt?" y; then
    sudo apt-get install -y python3-tk || die "apt-get install python3-tk failed"
  elif command -v dnf >/dev/null && ask "Tk (python3-tkinter) is missing: install it with sudo dnf?" y; then
    sudo dnf install -y python3-tkinter || die "dnf install python3-tkinter failed"
  else
    die "Tk is missing: install python3-tk (Debian, Ubuntu) or python3-tkinter (Fedora)"
  fi
fi

if [ "${1:-}" = "--shortcut" ]; then
  apps="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
  mkdir -p "$apps"
  cat >"$apps/jarvis-fleet-node.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=JARVIS fleet node
Comment=Connect this AI server to the JARVIS hub, manage its models and capabilities
Exec=python3 "$GUI"
Icon=network-server
Terminal=false
Categories=Utility;Network;
DESKTOP
  info "Added to the applications menu: $apps/jarvis-fleet-node.desktop"
  exit 0
fi
exec python3 "$GUI" "$@"
