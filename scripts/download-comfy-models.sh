#!/usr/bin/env bash
# Downloads the models the built-in templates use into engines/ComfyUI/models.
#   scripts/download-comfy-models.sh sd15          SD 1.5 fp16 checkpoint, ~2 GB (images, edits)
#   scripts/download-comfy-models.sh animatediff   AnimateDiff motion module, ~1.8 GB (video)
source "$(dirname "$0")/lib.sh"
M="$ENGINES_DIR/ComfyUI/models"
[ -d "$M" ] || die "ComfyUI not installed: scripts/install-comfyui.sh"
get() { info "$2 -> $1"; mkdir -p "$(dirname "$1")"; [ -f "$1" ] && { echo "already there"; return; }; curl -fL --retry 3 -o "$1.part" "$2" && mv "$1.part" "$1"; }
[ $# -gt 0 ] || die "Which model? sd15 and/or animatediff"
for m in "$@"; do case "$m" in
  sd15) get "$M/checkpoints/v1-5-pruned-emaonly-fp16.safetensors" \
          "https://huggingface.co/Comfy-Org/stable-diffusion-v1-5-archive/resolve/main/v1-5-pruned-emaonly-fp16.safetensors" ;;
  animatediff) get "$M/animatediff_models/mm_sd_v15_v2.ckpt" \
          "https://huggingface.co/guoyww/animatediff/resolve/main/mm_sd_v15_v2.ckpt" ;;
  *) die "Unknown model $m (sd15, animatediff)" ;;
esac; done
