#!/usr/bin/env bash
# Installs ComfyUI in engines/ComfyUI (own venv) with the PyTorch build for your GPU.
#   scripts/install-comfyui.sh --gpu cpu|nvidia|amd|intel [--video]
#     nvidia  CUDA 13 (RTX 20 series and newer)
#     amd     ROCm 7.2 (recent Radeon RX / PRO; integrated Radeon: use cpu)
#     intel   XPU (Arc, recent Iris Xe; needs Intel's GPU drivers)
#     --video also installs the AnimateDiff + VideoHelperSuite custom nodes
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
  cpu)    INDEX="https://download.pytorch.org/whl/cpu" ;;
  nvidia) INDEX="https://download.pytorch.org/whl/cu130" ;;
  amd)    INDEX="https://download.pytorch.org/whl/rocm7.2" ;;
  intel)  INDEX="https://download.pytorch.org/whl/xpu" ;;
  *) die "--gpu cpu|nvidia|amd|intel required (scripts/check-system.sh suggests one)" ;;
esac
command -v git >/dev/null || die "git required (sudo apt install git)"
PY="${PYTHON:-python3}"
"$PY" -c 'import sys; assert (3,11) <= sys.version_info[:2] <= (3,14)' 2>/dev/null \
  || die "Python 3.11-3.14 required (set PYTHON=python3.12 if several are installed)"
"$PY" -m venv --help >/dev/null 2>&1 || die "venv missing: sudo apt install python3-venv"

DIR="$ENGINES_DIR/ComfyUI"
mkdir -p "$ENGINES_DIR"
if [ -d "$DIR/.git" ]; then info "Updating $DIR"; git -C "$DIR" pull --ff-only
else info "Cloning ComfyUI into $DIR"; git clone --depth 1 https://github.com/Comfy-Org/ComfyUI.git "$DIR"; fi
[ -d "$DIR/venv" ] || "$PY" -m venv "$DIR/venv"
PIP="$DIR/venv/bin/pip"
"$PIP" install -U pip
info "PyTorch for $GPU ($INDEX)"
"$PIP" install torch torchvision torchaudio --index-url "$INDEX"
"$PIP" install -r "$DIR/requirements.txt"
if [ "$VIDEO" = 1 ]; then
  for repo in Kosinkadink/ComfyUI-AnimateDiff-Evolved Kosinkadink/ComfyUI-VideoHelperSuite; do
    dest="$DIR/custom_nodes/${repo#*/}"
    [ -d "$dest" ] || git clone --depth 1 "https://github.com/$repo.git" "$dest"
    [ -f "$dest/requirements.txt" ] && "$PIP" install -r "$dest/requirements.txt"
  done
fi
echo "$GPU" > "$DIR/.jarvis-gpu"
"$DIR/venv/bin/python" - "$GPU" <<'PY'
import sys, torch
gpu = sys.argv[1]
ok = {"nvidia": torch.cuda.is_available, "amd": torch.cuda.is_available,
      "intel": lambda: hasattr(torch, "xpu") and torch.xpu.is_available(), "cpu": lambda: True}[gpu]()
print(f"torch {torch.__version__}, {gpu} available: {ok}")
if not ok:
    print("GPU not usable by PyTorch: check drivers, or reinstall with --gpu cpu")
PY
info "Done. Start it: scripts/start-comfyui.sh   Models: scripts/download-comfy-models.sh"
