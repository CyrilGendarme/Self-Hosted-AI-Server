#!/usr/bin/env bash
# Registers JARVIS's database in the shared Postgres (standalone-postgresql-container) the way
# that project creates its databases: a DB_NAME_N / DB_USER_N / DB_PASS_N entry in its
# init_db_creation/.env.db_secrets, applied by create_multiple_dbs.sh at each start. Then
# restarts the "postgres" container (a few seconds of downtime for its other apps) and writes
# JARVIS_DATABASE_URL in .env. Safe to run again: an existing entry is kept.
#   scripts/register-postgres-db.sh [--postgres-dir DIR] [--no-restart]
source "$(dirname "$0")/lib.sh"
PG_DIR="$ROOT/../standalone-postgresql-container"; DB_NAME=jarvis; DB_USER=jarvis; CONTAINER=postgres; RESTART=1
while [ $# -gt 0 ]; do case "$1" in
  --postgres-dir) PG_DIR="$2"; shift 2 ;; --no-restart) RESTART=0; shift ;; *) die "Unknown option $1" ;;
esac; done
SECRETS="$PG_DIR/init_db_creation/.env.db_secrets"
[ -f "$SECRETS" ] || die "Not found: $SECRETS (--postgres-dir)"

idx=$(grep -E "^DB_NAME_[0-9]+=${DB_NAME}\s*$" "$SECRETS" | head -1 | sed -E 's/^DB_NAME_([0-9]+)=.*/\1/' || true)
if [ -n "$idx" ]; then
  pass=$(grep -E "^DB_PASS_${idx}=" "$SECRETS" | head -1 | cut -d= -f2- | tr -d '\r ')
  info "Database $DB_NAME already registered as entry $idx"
else
  last=$(grep -oE '^DB_NAME_[0-9]+' "$SECRETS" | grep -oE '[0-9]+' | sort -n | tail -1 || true)
  idx=$(( ${last:-0} + 1 ))
  pass=$(openssl rand -hex 24 2>/dev/null || head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')
  printf '\n# JARVIS (SelfHostedIAServer)\nDB_NAME_%s=%s\nDB_USER_%s=%s\nDB_PASS_%s=%s\n' \
    "$idx" "$DB_NAME" "$idx" "$DB_USER" "$idx" "$pass" >> "$SECRETS"
  info "Added entry $idx ($DB_NAME / $DB_USER) to $SECRETS"
fi

ENV="$ROOT/.env"
[ -f "$ENV" ] || cp "$ROOT/.env.example" "$ENV"
grep -v '^JARVIS_DATABASE_URL=' "$ENV" > "$ENV.tmp" || true
echo "JARVIS_DATABASE_URL=postgresql+psycopg://${DB_USER}:${pass}@${CONTAINER}:5432/${DB_NAME}" >> "$ENV.tmp"
mv "$ENV.tmp" "$ENV"; chmod 600 "$ENV"
info "JARVIS_DATABASE_URL written to .env"
if [ "$RESTART" = 1 ]; then
  info "Restarting container $CONTAINER to create the database"
  docker restart "$CONTAINER" >/dev/null; sleep 5; docker logs --tail 20 "$CONTAINER"
fi
