#!/usr/bin/env bash
# Downloads the models the built-in templates use into engines/ComfyUI/models, at the pinned
# Hugging Face revisions of versions.env, and checks their SHA-256.
#   scripts/download-comfy-models.sh sd15          SD 1.5 fp16 checkpoint, ~2 GB (images, edits)
#   scripts/download-comfy-models.sh sdxl          SDXL 1.0 base checkpoint, ~6.5 GB (high-quality images)
#   scripts/download-comfy-models.sh animatediff   AnimateDiff motion module, ~1.8 GB (video)
#   scripts/download-comfy-models.sh qwen21        Qwen-Image 2.1 Turbo, ~17 GB (storyboards: same character
#                                                  from scene to scene, transparent images; ~20 GB of RAM or VRAM)
#   scripts/download-comfy-models.sh ace15         ACE-Step 1.5 Turbo, ~10 GB (music: background tracks, songs)
source "$(dirname "$0")/lib.sh"
M="$ENGINES_DIR/ComfyUI/models"
[ -d "$M" ] || die "ComfyUI not installed: scripts/install-comfyui.sh"
[ $# -gt 0 ] || die "Which model? sd15, sdxl, animatediff, qwen21 and/or ace15"
hf() { echo "https://huggingface.co/$1/resolve/$2/$3"; }
for m in "$@"; do case "$m" in
  sd15) fetch "$(hf "$SD15_REPO" "$SD15_REVISION" "$SD15_FILE")" "$M/checkpoints/$SD15_FILE" "$SD15_SHA256" ;;
  sdxl) fetch "$(hf "$SDXL_REPO" "$SDXL_REVISION" "$SDXL_FILE")" "$M/checkpoints/$SDXL_FILE" "$SDXL_SHA256" ;;
  animatediff) fetch "$(hf "$ANIMATEDIFF_REPO" "$ANIMATEDIFF_REVISION" "$ANIMATEDIFF_FILE")" \
                 "$M/animatediff_models/$ANIMATEDIFF_FILE" "$ANIMATEDIFF_SHA256" ;;
  qwen21) while read -r url path sum; do fetch "$url" "$M/$path" "$sum"; done <<<"$(qwen21_files)" ;;
  ace15) while read -r url path sum; do fetch "$url" "$M/$path" "$sum"; done <<<"$(ace15_files)" ;;
  *) die "Unknown model $m (sd15, sdxl, animatediff, qwen21, ace15)" ;;
esac; done
