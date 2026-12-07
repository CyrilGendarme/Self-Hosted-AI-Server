# Shared helpers for the bash scripts (sourced).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENGINES_DIR="${JARVIS_ENGINES_DIR:-$ROOT/engines}"
info() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mxx\033[0m %s\n' "$*" >&2; exit 1; }
# Address engines listen on so the JARVIS containers reach them, but not the LAN:
# the docker0 bridge gateway (what host.docker.internal / host-gateway resolves to).
docker_host_ip() {
  ip -4 addr show docker0 2>/dev/null | awk '/inet /{sub(/\/.*/,"",$2); print $2; exit}' || true
}
