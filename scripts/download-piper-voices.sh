#!/usr/bin/env bash
# Downloads every Piper voice of some languages pinned in requirements/piper-voices.lock
# (checksum-verified, best quality per voice), but the weak ones: low, x_low and those of
# requirements/piper-voices-weak.txt, and those of jarvis/piper-voices-not-offered.txt (their licence
# forbids commercial use). English + French: 22 voices, about 1.6 GB.
#   scripts/download-piper-voices.sh en fr
source "$(dirname "$0")/lib.sh"
[ $# -gt 0 ] || die "Languages expected, e.g. en fr"
for lang in "$@"; do
  voices=$(grep -E "^${lang}_[A-Z]{2}-" "$ROOT/requirements/piper-voices.lock" | cut -d' ' -f1) || true
  [ -n "$voices" ] || die "No pinned voice for $lang: run scripts/pin-piper-voices.sh $lang first"
  # Those whose licence forbids commercial use: never
  voices=$(grep -vxF -f <(tr -d '\r' < "$ROOT/jarvis/piper-voices-not-offered.txt") <<<"$voices") || die "No voice of $lang may be used commercially"
  # Nothing but weak voices: all of them, sooner than none
  good=$(grep -vE -- '-(x_)?low$' <<<"$voices" | grep -vxF -f <(cut -d' ' -f1 "$ROOT/requirements/piper-voices-weak.txt")) || true
  for v in ${good:-$voices}; do "$ROOT/scripts/download-piper-voice.sh" "$v"; done
done
