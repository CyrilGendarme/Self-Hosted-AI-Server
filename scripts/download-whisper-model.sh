#!/usr/bin/env bash
# Downloads the Whisper model of .env (JARVIS_WHISPER_MODEL, default small, ~460 MB) into
# models/whisper at its pinned revision, so the first transcription does not wait for it.
# Runs in the audio worker image (built by docker compose): no Python needed on the host.
#   scripts/download-whisper-model.sh [model]
source "$(dirname "$0")/lib.sh"
M="${1:-$(env_get JARVIS_WHISPER_MODEL)}"; M="${M:-small}"
REV=""; [ "$M" = small ] && REV="$WHISPER_SMALL_REVISION"
docker image inspect jarvis-audio:latest >/dev/null 2>&1 || die "Image jarvis-audio not built yet: docker compose build worker-audio"
mkdir -p "$ROOT/models/whisper"
info "Whisper $M${REV:+ @ $REV} -> models/whisper"
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -e "M=$M" -e "REV=$REV" -v "$ROOT/models/whisper:/models/whisper" \
  jarvis-audio:latest python -c "import os; from faster_whisper.utils import download_model; print(download_model(os.environ['M'], cache_dir='/models/whisper', revision=os.environ['REV'] or None))"
