#!/usr/bin/env bash
# Downloads the models the built-in templates use into engines/ComfyUI/models, at the pinned
# Hugging Face revisions of versions.env, and checks their SHA-256.
#   scripts/download-comfy-models.sh sd15          SD 1.5 fp16 checkpoint, ~2 GB (images, edits)
#   scripts/download-comfy-models.sh animatediff   AnimateDiff motion module, ~1.8 GB (video)
source "$(dirname "$0")/lib.sh"
M="$ENGINES_DIR/ComfyUI/models"
[ -d "$M" ] || die "ComfyUI not installed: scripts/install-comfyui.sh"
[ $# -gt 0 ] || die "Which model? sd15 and/or animatediff"
hf() { echo "https://huggingface.co/$1/resolve/$2/$3"; }
for m in "$@"; do case "$m" in
  sd15) fetch "$(hf "$SD15_REPO" "$SD15_REVISION" "$SD15_FILE")" "$M/checkpoints/$SD15_FILE" "$SD15_SHA256" ;;
  animatediff) fetch "$(hf "$ANIMATEDIFF_REPO" "$ANIMATEDIFF_REVISION" "$ANIMATEDIFF_FILE")" \
                 "$M/animatediff_models/$ANIMATEDIFF_FILE" "$ANIMATEDIFF_SHA256" ;;
  *) die "Unknown model $m (sd15, animatediff)" ;;
esac; done
