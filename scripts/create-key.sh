#!/usr/bin/env bash
# Creates an API key (printed once).   scripts/create-key.sh my-app [--admin]
source "$(dirname "$0")/lib.sh"
cd "$ROOT" && docker compose exec api python -m jarvis.cli create-key "${1:?key name}" ${2:+"$2"}
