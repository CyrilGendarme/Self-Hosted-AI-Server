#!/usr/bin/env bash
# Downloads a Piper voice (ONNX + JSON, ~20-120 MB) into models/piper.
# Voices: https://huggingface.co/rhasspy/piper-voices  (samples: https://rhasspy.github.io/piper-samples/)
#   scripts/download-piper-voice.sh en_US-lessac-medium
#   scripts/download-piper-voice.sh fr_FR-siwis-medium
source "$(dirname "$0")/lib.sh"
VOICE="${1:?voice name, e.g. en_US-lessac-medium}"
[[ "$VOICE" =~ ^(([a-z]{2,3})_[A-Z]{2})-([A-Za-z0-9_]+)-(x_low|low|medium|high)$ ]] || die "Voice name like en_US-lessac-medium expected"
locale="${BASH_REMATCH[1]}" lang="${BASH_REMATCH[2]}" name="${BASH_REMATCH[3]}" quality="${BASH_REMATCH[4]}"
base="https://huggingface.co/rhasspy/piper-voices/resolve/main/$lang/$locale/$name/$quality/$VOICE"
mkdir -p "$ROOT/models/piper"
for ext in .onnx .onnx.json; do
  info "Downloading $VOICE$ext"
  curl -fL --retry 3 -o "$ROOT/models/piper/$VOICE$ext" "$base$ext"
done
info "Done: models/piper/$VOICE.onnx"
