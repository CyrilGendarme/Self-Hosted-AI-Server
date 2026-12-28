#!/usr/bin/env bash
# Downloads a Piper voice (ONNX + JSON, ~20-120 MB) into models/piper, at the pinned revision
# of versions.env. Voices with a PIPER_SHA256_* entry there, or a line in
# requirements/piper-voices.lock, are checksum-verified.
# Voices: https://huggingface.co/rhasspy/piper-voices  (samples: https://rhasspy.github.io/piper-samples/)
#   scripts/download-piper-voice.sh en_US-kristin-medium
#   scripts/download-piper-voice.sh fr_FR-siwis-medium
#   scripts/download-piper-voice.sh fr_FR-siwis-medium /path/models/piper   (another folder)
source "$(dirname "$0")/lib.sh"
VOICE="${1:?voice name, e.g. en_US-kristin-medium}"
DEST="${2:-$ROOT/models/piper}"
[[ "$VOICE" =~ ^(([a-z]{2,3})_[A-Z]{2})-([^-/[:space:]]+)-(x_low|low|medium|high)$ ]] || die "Voice name like en_US-kristin-medium expected"
locale="${BASH_REMATCH[1]}" lang="${BASH_REMATCH[2]}" name="${BASH_REMATCH[3]}" quality="${BASH_REMATCH[4]}"
urlencode() {  # a few voice names are not ASCII (one Portuguese voice has a tilde): percent-encoded
  local LC_ALL=C s="$1" out="" c i
  for ((i = 0; i < ${#s}; i++)); do
    c="${s:i:1}"
    case "$c" in [A-Za-z0-9_.~-]) out+="$c" ;; *) out+="$(printf '%%%02X' "'$c")" ;; esac
  done
  printf '%s' "$out"
}
base="https://huggingface.co/rhasspy/piper-voices/resolve/$PIPER_VOICES_REVISION/$lang/$locale/$(urlencode "$name")/$quality/$(urlencode "$VOICE")"
key="PIPER_SHA256_${VOICE//-/_}"
sum_onnx="" sum_json=""
if [[ "$key" =~ ^[A-Za-z0-9_]+$ ]]; then  # a name that is not ASCII has no versions.env entry
  sum_onnx="$(eval "echo \${${key}_onnx:-}")" sum_json="$(eval "echo \${${key}_onnx_json:-}")"
fi
if [ -z "$sum_onnx" ] && [ -f "$ROOT/requirements/piper-voices.lock" ]; then
  # not in the lock: read finds nothing (and fails), the download goes on unverified
  read -r _ sum_onnx sum_json < <(grep -m1 "^$VOICE " "$ROOT/requirements/piper-voices.lock") || true
fi
fetch "$base.onnx" "$DEST/$VOICE.onnx" "$sum_onnx"
fetch "$base.onnx.json" "$DEST/$VOICE.onnx.json" "$sum_json"
info "Done: $DEST/$VOICE.onnx"
