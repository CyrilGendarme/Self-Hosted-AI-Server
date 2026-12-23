#!/usr/bin/env bash
# Runs ComfyUI as a systemd service (jarvis-comfyui), started at boot once Docker is up, as
# your user, listening where the JARVIS containers reach it (docker0). Needs sudo.
#   scripts/comfyui-service.sh install     create, enable and start it
#   scripts/comfyui-service.sh remove      stop and delete it
#   scripts/comfyui-service.sh status|logs
source "$(dirname "$0")/lib.sh"
UNIT=jarvis-comfyui; FILE="/etc/systemd/system/$UNIT.service"
case "${1:-}" in
  install)
    [ -x "$ENGINES_DIR/ComfyUI/venv/bin/python" ] || die "ComfyUI not installed: scripts/install-comfyui.sh"
    command -v systemctl >/dev/null || die "systemd not found: start it yourself with scripts/start-comfyui.sh"
    jarvis_slice_install
    info "Writing $FILE (sudo)"
    sudo tee "$FILE" >/dev/null <<UNIT
[Unit]
Description=ComfyUI for JARVIS ($ROOT)
Wants=docker.service network-online.target
After=docker.service network-online.target

[Service]
User=$(id -un)
# With the other JARVIS processes, at most JARVIS_CPU_PERCENT % of the CPU (scripts/lib.sh)
Slice=$JARVIS_SLICE
$(g="$(for x in render video; do getent group "$x" >/dev/null && printf '%s ' "$x"; done)"; [ -n "$g" ] && echo "# GPU device access at boot, before anyone logs in"; [ -n "$g" ] && echo "SupplementaryGroups=${g% }")
WorkingDirectory=$ROOT
Environment=JARVIS_ENGINES_DIR=$ENGINES_DIR
${COMFYUI_LISTEN:+Environment=COMFYUI_LISTEN=$COMFYUI_LISTEN}
# The docker0 bridge must exist before ComfyUI binds to its address
ExecStartPre=/bin/sh -c 'for i in \$\$(seq 90); do ${COMFYUI_LISTEN:+exit 0;} ip -4 addr show docker0 2>/dev/null | grep -q inet && exit 0; sleep 1; done; exit 1'
ExecStart=$ROOT/scripts/start-comfyui.sh
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
    sudo systemctl daemon-reload
    sudo systemctl enable --now "$UNIT"
    info "Started; at each boot too. Logs: scripts/comfyui-service.sh logs" ;;
  remove)
    sudo systemctl disable --now "$UNIT" 2>/dev/null || true
    sudo rm -f "$FILE"; sudo systemctl daemon-reload; info "Removed $UNIT" ;;
  status) systemctl status "$UNIT" --no-pager ;;
  logs) journalctl -u "$UNIT" -n 100 -f ;;
  *) die "Usage: scripts/comfyui-service.sh install|remove|status|logs" ;;
esac
