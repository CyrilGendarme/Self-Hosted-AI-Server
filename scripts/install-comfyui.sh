#!/usr/bin/env bash
# Installs ComfyUI in engines/ComfyUI (own venv) with the PyTorch build for your GPU, at the
# versions pinned in versions.env (ComfyUI commit, torch, custom nodes) and with the
# dependency versions of requirements/comfyui-constraints.txt.
#   scripts/install-comfyui.sh --gpu cpu|nvidia|amd|intel [--video]
#     nvidia  CUDA 13 (RTX 20 series and newer)
#     amd     ROCm 7.2 (recent Radeon RX / PRO; integrated Radeon: use cpu)
#     intel   XPU (Arc, Core Ultra integrated Arc, recent Iris Xe). Without Intel's driver
#             packages, a pinned user-space driver is set up (scripts/install-intel-gpu-runtime.sh)
#     --video also installs the AnimateDiff + VideoHelperSuite custom nodes
# Offline (JARVIS_OFFLINE_DIR set, see scripts/bundle.sh): sources and wheels from the bundle.
# Commands from https://github.com/Comfy-Org/ComfyUI/blob/master/docs/installation.md
# No model is downloaded: scripts/download-comfy-models.sh
source "$(dirname "$0")/lib.sh"
GPU=""; VIDEO=0
while [ $# -gt 0 ]; do
  case "$1" in
    --gpu) GPU="$2"; shift 2 ;;
    --video) VIDEO=1; shift ;;
    *) die "Unknown option $1" ;;
  esac
done
case "$GPU" in
  cpu) TAG=cpu ;; nvidia) TAG=cu130 ;; amd) TAG=rocm7.2 ;; intel) TAG=xpu ;;
  *) die "--gpu cpu|nvidia|amd|intel required (scripts/check-system.sh suggests one)" ;;
esac
INDEX="https://download.pytorch.org/whl/$TAG"
PY="${PYTHON:-python3}"
if [ -n "$OFFLINE_DIR" ]; then
  # The bundle's wheels are built for one Python version
  BUNDLE_PYTHON="$(sed -n 's/^BUNDLE_PYTHON=//p' "$OFFLINE_DIR/manifest.env" 2>/dev/null)"
  if [ -n "$BUNDLE_PYTHON" ] && [ -z "${PYTHON:-}" ] && command -v "python$BUNDLE_PYTHON" >/dev/null; then PY="python$BUNDLE_PYTHON"; fi
  have="$("$PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)"
  [ -z "$BUNDLE_PYTHON" ] || [ "$have" = "$BUNDLE_PYTHON" ] || die "The bundle's ComfyUI wheels are for Python $BUNDLE_PYTHON, found ${have:-none}: install python$BUNDLE_PYTHON (or set PYTHON=)"
fi
"$PY" -c 'import sys; assert (3,11) <= sys.version_info[:2] <= (3,14)' 2>/dev/null \
  || die "Python 3.11-3.14 required, 3.12 recommended (set PYTHON=python3.12 if several are installed)"
"$PY" -m venv --help >/dev/null 2>&1 || die "venv missing: sudo apt install python3-venv"

DIR="$ENGINES_DIR/ComfyUI"
NODES=("ComfyUI-AnimateDiff-Evolved Kosinkadink/ComfyUI-AnimateDiff-Evolved $ANIMATEDIFF_EVOLVED_COMMIT"
       "ComfyUI-VideoHelperSuite Kosinkadink/ComfyUI-VideoHelperSuite $VIDEOHELPERSUITE_COMMIT")
mkdir -p "$ENGINES_DIR"
if [ -n "$OFFLINE_DIR" ]; then
  # The bundle holds each source as a tar of its folder at the pinned commit
  src() { local t="$OFFLINE_DIR/src/$1.tar.gz"; [ -f "$t" ] || die "$1 not in the offline bundle"
          rm -rf "$2"; mkdir -p "$2"; tar -xzf "$t" -C "$2"; }
  info "ComfyUI $COMFYUI_VERSION from the offline bundle"
  [ -f "$DIR/.jarvis-commit" ] && [ "$(cat "$DIR/.jarvis-commit")" = "$COMFYUI_COMMIT" ] \
    || { [ -d "$DIR/models" ] && mv "$DIR/models" "$ENGINES_DIR/.models.keep"; src ComfyUI "$DIR"
         [ -d "$ENGINES_DIR/.models.keep" ] && { rm -rf "$DIR/models"; mv "$ENGINES_DIR/.models.keep" "$DIR/models"; }
         echo "$COMFYUI_COMMIT" > "$DIR/.jarvis-commit"; }
  if [ "$VIDEO" = 1 ]; then for n in "${NODES[@]}"; do set -- $n; src "$1" "$DIR/custom_nodes/$1"; done; fi
else
  command -v git >/dev/null || die "git required (sudo apt install git)"
  info "ComfyUI $COMFYUI_VERSION ($COMFYUI_COMMIT) in $DIR"
  git_at_commit https://github.com/Comfy-Org/ComfyUI.git "$DIR" "$COMFYUI_COMMIT"
  echo "$COMFYUI_COMMIT" > "$DIR/.jarvis-commit"
  if [ "$VIDEO" = 1 ]; then for n in "${NODES[@]}"; do set -- $n
    info "Custom node $1 ($3)"; git_at_commit "https://github.com/$2.git" "$DIR/custom_nodes/$1" "$3"; done; fi
fi

[ -d "$DIR/venv" ] || "$PY" -m venv "$DIR/venv"
PIP=("$DIR/venv/bin/python" -m pip --disable-pip-version-check)
CONSTRAINTS="$ROOT/requirements/comfyui-constraints.txt"
TORCH=("torch==$TORCH_VERSION+$TAG" "torchvision==$TORCHVISION_VERSION+$TAG" "torchaudio==$TORCHAUDIO_VERSION+$TAG")
if [ -n "$OFFLINE_DIR" ]; then
  W="$OFFLINE_DIR/wheels/comfyui-$GPU"; [ -d "$W" ] || die "No wheels for --gpu $GPU in the offline bundle ($W)"
  SRC=(--no-index --find-links "$W"); TSRC=("${SRC[@]}")
else SRC=(); TSRC=(--index-url "$INDEX"); "${PIP[@]}" install -q -U pip; fi
info "PyTorch $TORCH_VERSION for $GPU ($TAG)"
"${PIP[@]}" install "${TSRC[@]}" "${TORCH[@]}"
info "ComfyUI requirements"
"${PIP[@]}" install "${SRC[@]}" -r "$DIR/requirements.txt" -c "$CONSTRAINTS"
if [ "$VIDEO" = 1 ]; then for n in "${NODES[@]}"; do set -- $n
  [ -f "$DIR/custom_nodes/$1/requirements.txt" ] && "${PIP[@]}" install "${SRC[@]}" -r "$DIR/custom_nodes/$1/requirements.txt" -c "$CONSTRAINTS"
done; fi
echo "$GPU" > "$DIR/.jarvis-gpu"
if [ "$GPU" = intel ]; then "$(dirname "$0")/install-intel-gpu-runtime.sh"; intel_runtime_env; fi
"$DIR/venv/bin/python" - "$GPU" <<'PY'
import sys, torch
gpu = sys.argv[1]
ok = {"nvidia": torch.cuda.is_available, "amd": torch.cuda.is_available,
      "intel": lambda: hasattr(torch, "xpu") and torch.xpu.is_available(), "cpu": lambda: True}[gpu]()
print(f"torch {torch.__version__}, {gpu} available: {ok}" + (f" ({torch.xpu.get_device_name(0)})" if gpu == "intel" and ok else ""))
if not ok:
    print("GPU not usable by PyTorch: check drivers, or reinstall with --gpu cpu")
PY
info "Done. Start it: scripts/start-comfyui.sh   Models: scripts/download-comfy-models.sh"
