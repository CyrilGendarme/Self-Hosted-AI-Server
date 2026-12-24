#!/usr/bin/env bash
# Downloads every Piper voice of some languages pinned in requirements/piper-voices.lock
# (checksum-verified, best quality per voice), but the weak ones: low, x_low and those of
# requirements/piper-voices-weak.txt. English + French: 27 voices, about 2.0 GB.
#   scripts/download-piper-voices.sh en fr
source "$(dirname "$0")/lib.sh"
[ $# -gt 0 ] || die "Languages expected, e.g. en fr"
for lang in "$@"; do
  voices=$(grep -E "^${lang}_[A-Z]{2}-" "$ROOT/requirements/piper-voices.lock" | cut -d' ' -f1) || true
  [ -n "$voices" ] || die "No pinned voice for $lang: run scripts/pin-piper-voices.sh $lang first"
  # Nothing but weak voices: all of them, sooner than none
  good=$(grep -vE -- '-(x_)?low$' <<<"$voices" | grep -vxF -f <(cut -d' ' -f1 "$ROOT/requirements/piper-voices-weak.txt")) || true
  for v in ${good:-$voices}; do "$ROOT/scripts/download-piper-voice.sh" "$v"; done
done
