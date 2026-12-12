#!/usr/bin/env bash
# Intel GPU driver for PyTorch XPU (ComfyUI --gpu intel), in user space: the Level Zero and
# OpenCL GPU drivers, their shader compiler and the Level Zero loader, at the versions of versions.env,
# checksum-verified and unpacked into engines/intel-gpu-runtime. No sudo, no system package.
# Skipped when the system has Intel's drivers already (libze_loader, libze_intel_gpu, OpenCL ICD).
#   scripts/install-intel-gpu-runtime.sh [--force]
# Offline (JARVIS_OFFLINE_DIR set): the .deb files come from the bundle.
source "$(dirname "$0")/lib.sh"
FORCE=0; [ "${1:-}" = --force ] && FORCE=1
if [ "$FORCE" = 0 ] && intel_system_driver; then
  info "Intel GPU driver found on the system: using it"; rm -rf "${INTEL_RUNTIME_DIR:?}/root"; exit 0
fi
STAMP="$INTEL_COMPUTE_RUNTIME_VERSION igc-$INTEL_IGC_VERSION ze-$LEVEL_ZERO_VERSION ocl"
if [ "$FORCE" = 0 ] && [ "$(cat "$INTEL_RUNTIME_DIR/root/.jarvis-version" 2>/dev/null)" = "$STAMP" ]; then
  info "Intel GPU driver $STAMP already in $INTEL_RUNTIME_DIR"; exit 0
fi
info "Intel GPU driver $STAMP, user space, in $INTEL_RUNTIME_DIR"
DEBS="$INTEL_RUNTIME_DIR/debs"; NEW="$INTEL_RUNTIME_DIR/root.new"
rm -rf "$NEW"; mkdir -p "$DEBS" "$NEW"
while read -r url file sum; do
  fetch "$url" "$DEBS/$file" "$sum"
  if command -v dpkg-deb >/dev/null; then dpkg-deb -x "$DEBS/$file" "$NEW"
  else  # not Debian/Ubuntu: a .deb is an ar archive holding data.tar.*
    command -v ar >/dev/null || die "dpkg-deb or ar (binutils) required to unpack $file"
    data="$(ar t "$DEBS/$file" | grep '^data\.tar')"
    (cd "$DEBS" && ar x "$file" "$data") && tar -xf "$DEBS/$data" -C "$NEW" && rm -f "$DEBS/$data" \
      || die "Could not unpack $file"
  fi
done <<<"$(intel_runtime_files)"
echo "$STAMP" > "$NEW/.jarvis-version"
rm -rf "${INTEL_RUNTIME_DIR:?}/root"; mv "$NEW" "$INTEL_RUNTIME_DIR/root"
for d in /dev/dri/renderD*; do
  [ -e "$d" ] || { warn "No /dev/dri/renderD* device: is the Intel GPU kernel driver (i915 / xe) loaded?"; break; }
  id -nG | grep -qw render || warn "$(id -un) is not in the 'render' group: the GPU is reachable only from a logged-in session (sudo usermod -aG render $(id -un); the ComfyUI service gets the group anyway)"
  break
done
info "Done ($(du -sh "$INTEL_RUNTIME_DIR/root" | cut -f1))"
