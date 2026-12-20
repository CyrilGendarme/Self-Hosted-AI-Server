# shellcheck shell=bash
# Shared helpers for the bash scripts (sourced).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export ENGINES_DIR="${JARVIS_ENGINES_DIR:-$ROOT/engines}"
# Pinned versions and checksums (versions.env)
# shellcheck source=../versions.env
source "$ROOT/versions.env"
# Offline bundle (scripts/bundle.sh): downloads come from $JARVIS_OFFLINE_DIR/files instead
OFFLINE_DIR="${JARVIS_OFFLINE_DIR:-}"
info() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mxx\033[0m %s\n' "$*" >&2; exit 1; }
# Address engines listen on so the JARVIS containers reach them, but not the LAN:
# the docker0 bridge gateway (what host.docker.internal / host-gateway resolves to).
docker_host_ip() {
  ip -4 addr show docker0 2>/dev/null | awk '/inet /{sub(/\/.*/,"",$2); print $2; exit}' || true
}

# --- .env helpers (KEY=VALUE lines; no quoting, values must not contain newlines) ----------
ENV_FILE="$ROOT/.env"
env_get() { [ -f "$ENV_FILE" ] && grep -E "^$1=" "$ENV_FILE" | tail -1 | cut -d= -f2- | tr -d '\r' || true; }
# Replaces KEY's line in place, or appends it; keeps the file private
env_set() {
  local tmp="$ENV_FILE.tmp"
  K="$1" V="$2" awk 'BEGIN{k=ENVIRON["K"]; v=ENVIRON["V"]} index($0, k"=")==1 {if(!d) print k"="v; d=1; next} {print} END{if(!d) print k"="v}' "$ENV_FILE" > "$tmp"
  mv "$tmp" "$ENV_FILE"; chmod 600 "$ENV_FILE"
}
# Adds / removes an item of a separated list value (COMPOSE_FILE ";", COMPOSE_PROFILES ",")
env_list_add() { local cur; cur="$(env_get "$1")"
  case "$3$cur$3" in *"$3$2$3"*) ;; *) env_set "$1" "${cur:+$cur$3}$2" ;; esac; }
env_list_remove() { local cur; cur="$(env_get "$1")"
  env_set "$1" "$(printf '%s' "$cur" | tr "$3" '\n' | grep -vxF "$2" | paste -sd "$3" -)"; }

random_hex() { openssl rand -hex "${1:-24}" 2>/dev/null || head -c "${1:-24}" /dev/urandom | od -An -tx1 | tr -d ' \n'; }

# ask "Question" y|n -> 0 for yes. ASSUME_YES=1 answers the default without asking.
ask() {
  local q="$1" def="${2:-n}" yn
  if [ "${ASSUME_YES:-0}" = 1 ] || [ ! -t 0 ]; then [ "$def" = y ]; return; fi
  read -rp "$q [$([ "$def" = y ] && echo Y/n || echo y/N)] " yn
  yn="${yn:-$def}"; [[ "$yn" =~ ^[Yy] ]]
}

# --gpu value for install-comfyui.sh, conservative: a GPU build only where it is likely to work
suggest_gpu() {
  local gpus; gpus=$(lspci 2>/dev/null | grep -Ei 'vga|3d|display' || true)
  if command -v nvidia-smi >/dev/null || grep -qi nvidia <<<"$gpus"; then echo nvidia
  elif { [ -d /opt/rocm ] || command -v rocminfo >/dev/null; } && grep -qiE 'amd|ati|radeon' <<<"$gpus"; then echo amd
  elif grep -qiE 'intel.*arc' <<<"$gpus"; then echo intel
  else echo cpu; fi
}

# --- Downloads -----------------------------------------------------------------------------
sha256_of() { if command -v sha256sum >/dev/null; then sha256sum "$1" | cut -d' ' -f1; else shasum -a 256 "$1" | cut -d' ' -f1; fi; }

# fetch URL DEST [SHA256]: skips a DEST already there (re-checks its checksum), downloads to
# DEST.part, verifies, then renames. Offline: takes $OFFLINE_DIR/files/<name of DEST>.
fetch() {
  local url="$1" dest="$2" sum="${3:-}" name; name="$(basename "$dest")"
  mkdir -p "$(dirname "$dest")"
  if [ -f "$dest" ]; then
    if [ -z "$sum" ] || [ "$(sha256_of "$dest")" = "$sum" ]; then info "$name already there"; return; fi
    warn "$name: checksum mismatch, downloading again"; rm -f "$dest"
  fi
  if [ -n "$OFFLINE_DIR" ]; then
    [ -f "$OFFLINE_DIR/files/$name" ] || die "$name not in the offline bundle ($OFFLINE_DIR/files)"
    info "$name (offline bundle)"; cp "$OFFLINE_DIR/files/$name" "$dest.part"
  else
    info "Downloading $name"
    if [ -t 2 ]; then curl -fL --retry 3 -# -o "$dest.part" "$url"; else curl -fsSL --retry 3 -o "$dest.part" "$url"; fi
  fi
  if [ -n "$sum" ]; then
    local got; got="$(sha256_of "$dest.part")"
    [ "$got" = "$sum" ] || { rm -f "$dest.part"; die "$name: SHA-256 $got, expected $sum (download corrupted or file changed upstream)"; }
  else warn "$name: no pinned checksum, not verified"; fi
  mv "$dest.part" "$dest"
}

# Shallow clone of one pinned commit (works for any commit GitHub serves)
git_at_commit() {
  local url="$1" dir="$2" commit="$3"
  if [ -d "$dir/.git" ] && [ "$(git -C "$dir" rev-parse HEAD 2>/dev/null)" = "$commit" ]; then return; fi
  [ -d "$dir/.git" ] || git init -q "$dir"
  git -C "$dir" fetch -q --depth 1 "$url" "$commit"
  git -C "$dir" -c advice.detachedHead=false checkout -q --force FETCH_HEAD
}

# Qwen-Image 2.1 Turbo: one line per file, URL PATH-UNDER-models/ SHA256 (the variables come from versions.env)
# shellcheck disable=SC2154
qwen21_files() {
  local f
  for f in UNET TE VAE; do
    local file="QWEN21_${f}_FILE" sum="QWEN21_${f}_SHA256"
    printf '%s %s %s\n' "https://huggingface.co/$QWEN21_REPO/resolve/$QWEN21_REVISION/${!file}" "${!file}" "${!sum}"
  done
}

# ACE-Step 1.5: URL, path under ComfyUI's models folder (split_files/ dropped), SHA-256
ace15_files() {
  local f
  for f in UNET TE1 TE2 VAE; do
    local file="ACE15_${f}_FILE" sum="ACE15_${f}_SHA256"
    printf '%s %s %s\n' "https://huggingface.co/$ACE15_REPO/resolve/$ACE15_REVISION/${!file}" "${!file#split_files/}" "${!sum}"
  done
}

# --- Intel GPU driver in user space (see versions.env) --------------------------------------
INTEL_RUNTIME_DIR="$ENGINES_DIR/intel-gpu-runtime"

# One line per package: URL FILE SHA256 (the variables come from versions.env)
# shellcheck disable=SC2154
intel_runtime_files() {
  local cr="https://github.com/intel/compute-runtime/releases/download/$INTEL_COMPUTE_RUNTIME_VERSION"
  local igc="https://github.com/intel/intel-graphics-compiler/releases/download/v$INTEL_IGC_VERSION"
  local lz="https://github.com/oneapi-src/level-zero/releases/download/v$LEVEL_ZERO_VERSION"
  local ib="${INTEL_IGC_VERSION}+${INTEL_IGC_BUILD}"
  printf '%s %s %s\n' \
    "$cr/libze-intel-gpu1_${INTEL_COMPUTE_RUNTIME_VERSION}-0_amd64.deb" "libze-intel-gpu1_${INTEL_COMPUTE_RUNTIME_VERSION}-0_amd64.deb" "$INTEL_SHA256_libze_intel_gpu1" \
    "$cr/intel-opencl-icd_${INTEL_COMPUTE_RUNTIME_VERSION}-0_amd64.deb" "intel-opencl-icd_${INTEL_COMPUTE_RUNTIME_VERSION}-0_amd64.deb" "$INTEL_SHA256_intel_opencl_icd" \
    "$cr/libigdgmm12_${INTEL_GMMLIB_VERSION}_amd64.deb" "libigdgmm12_${INTEL_GMMLIB_VERSION}_amd64.deb" "$INTEL_SHA256_libigdgmm12" \
    "$igc/intel-igc-core-2_${ib//+/%2B}_amd64.deb" "intel-igc-core-2_${ib}_amd64.deb" "$INTEL_SHA256_igc_core" \
    "$igc/intel-igc-opencl-2_${ib//+/%2B}_amd64.deb" "intel-igc-opencl-2_${ib}_amd64.deb" "$INTEL_SHA256_igc_opencl" \
    "$lz/libze1_${LEVEL_ZERO_VERSION}%2Bu24.04_amd64.deb" "libze1_${LEVEL_ZERO_VERSION}+u24.04_amd64.deb" "$LEVEL_ZERO_SHA256_libze1"
}

# The system has a Level Zero loader and Intel GPU driver of its own (Intel's packages installed)
intel_system_driver() {
  local libs; libs="$(ldconfig -p 2>/dev/null)"
  grep -q 'libze_loader\.so\.1 ' <<<"$libs" && grep -q 'libze_intel_gpu\.so\.1 ' <<<"$libs" \
    && [ -e /etc/OpenCL/vendors/intel.icd ]
}

# For processes that use the GPU (ComfyUI): put the unpacked driver on the library path
intel_runtime_env() {
  local r="$INTEL_RUNTIME_DIR/root"
  [ -d "$r" ] || return 0
  export LD_LIBRARY_PATH="$r/usr/lib/x86_64-linux-gnu:$r/usr/local/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
  export OCL_ICD_FILENAMES="$r/usr/lib/x86_64-linux-gnu/intel-opencl/libigdrcl.so"  # OpenCL GPU driver
}
