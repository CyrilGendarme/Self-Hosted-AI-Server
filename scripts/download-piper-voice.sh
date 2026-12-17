#!/usr/bin/env bash
# Downloads a Piper voice (ONNX + JSON, ~20-120 MB) into models/piper, at the pinned revision
# of versions.env. Voices with a PIPER_SHA256_* entry there, or a line in
# requirements/piper-voices.lock, are checksum-verified.
# Voices: https://huggingface.co/rhasspy/piper-voices  (samples: https://rhasspy.github.io/piper-samples/)
#   scripts/download-piper-voice.sh en_US-lessac-medium
#   scripts/download-piper-voice.sh fr_FR-siwis-medium
#   scripts/download-piper-voice.sh fr_FR-siwis-medium /path/models/piper   (another folder)
source "$(dirname "$0")/lib.sh"
VOICE="${1:?voice name, e.g. en_US-lessac-medium}"
DEST="${2:-$ROOT/models/piper}"
[[ "$VOICE" =~ ^(([a-z]{2,3})_[A-Z]{2})-([A-Za-z0-9_]+)-(x_low|low|medium|high)$ ]] || die "Voice name like en_US-lessac-medium expected"
locale="${BASH_REMATCH[1]}" lang="${BASH_REMATCH[2]}" name="${BASH_REMATCH[3]}" quality="${BASH_REMATCH[4]}"
base="https://huggingface.co/rhasspy/piper-voices/resolve/$PIPER_VOICES_REVISION/$lang/$locale/$name/$quality/$VOICE"
key="PIPER_SHA256_${VOICE//-/_}"
sum_onnx="$(eval "echo \${${key}_onnx:-}")" sum_json="$(eval "echo \${${key}_onnx_json:-}")"
if [ -z "$sum_onnx" ] && [ -f "$ROOT/requirements/piper-voices.lock" ]; then
  read -r _ sum_onnx sum_json < <(grep -m1 "^$VOICE " "$ROOT/requirements/piper-voices.lock" || true)
fi
fetch "$base.onnx" "$DEST/$VOICE.onnx" "$sum_onnx"
fetch "$base.onnx.json" "$DEST/$VOICE.onnx.json" "$sum_json"
info "Done: $DEST/$VOICE.onnx"
