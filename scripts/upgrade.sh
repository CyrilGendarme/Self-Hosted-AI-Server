#!/usr/bin/env bash
# Upgrades an installation to the versions of this repository: pulls the code (git), then runs
# the installer in upgrade mode, which keeps your choices (.env, Ollama mode, GPU, video, voices)
# and moves Ollama, ComfyUI, custom nodes, models and containers to the pinned versions.
#   scripts/upgrade.sh [--no-pull] [install.sh options]
#     --no-pull  don't git pull (e.g. you already checked out the version you want)
source "$(dirname "$0")/lib.sh"
PULL=1; [ "${1:-}" = --no-pull ] && { PULL=0; shift; }
cd "$ROOT" || exit 1
if [ "$PULL" = 1 ] && [ -d .git ]; then
  [ -z "$(git status --porcelain --untracked-files=no)" ] || die "Local changes in the repository: commit or stash them, or use --no-pull"
  before="$(git rev-parse --short HEAD)"; git pull --ff-only; after="$(git rev-parse --short HEAD)"
  [ "$before" = "$after" ] && info "Code already up to date ($after)" || { info "Code $before -> $after"; git log --oneline "$before..$after" | sed 's/^/  /'; }
fi
# The installer re-execs from the updated files
exec "$ROOT/install.sh" --yes --upgrade --no-test "$@"
