#!/usr/bin/env bash
# Continuous deployment of the fleet manager (hub) on this server: GitHub Actions
# (.github/workflows/deploy.yml) connects with an SSH key whose only allowed command is this
# script, and sends the commit pushed on main. Same design as flask-react-template's deploy hub.
#
#   scripts/deploy-hub.sh [COMMIT]     update this clone to origin/main (COMMIT, if given, must be
#                                      on it), rebuild and restart the hub, start the agents
#                                      configured here; what GitHub runs, also by hand
#   scripts/deploy-hub.sh setup        once, after scripts/fleet-hub.sh install: makes GitHub's key
#                                      (allowed to run this script only) and prints the values to
#                                      put in the GitHub repository (secret and variables)
#
# Never touches .env, the database, the storage or the docker volumes. One deployment at a time.
source "$(dirname "$0")/lib.sh"
BRANCH="${JARVIS_DEPLOY_BRANCH:-main}"
AGENT="$ROOT/fleet/jarvis_node.py"
KEY_COMMENT="jarvis-github-deploy"

refuse() { printf 'Refused: %s\n' "$*" >&2; exit 2; }

installed() {
  [ -f "$ENV_FILE" ] && [ -n "$(env_get JARVIS_FLEET_HUB_HOST)" ] \
    || refuse "no fleet manager installed in $ROOT: run scripts/fleet-hub.sh install --host HOST first"
}

cmd_setup() {
  installed
  local host port line known pubkeys="$HOME/.ssh/authorized_keys"
  host="$(env_get JARVIS_FLEET_HUB_HOST)"; port="$(env_get JARVIS_FLEET_SSH_PORT)"; port="${port:-22}"
  [ -f /etc/ssh/ssh_host_ed25519_key.pub ] || die "No SSH host key (/etc/ssh/ssh_host_ed25519_key.pub): install openssh-server"
  if [ "$port" = 22 ]; then known="$host"; else known="[$host]:$port"; fi
  known="$known $(cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub)"
  git -C "$ROOT" ls-remote origin "$BRANCH" >/dev/null 2>&1 \
    || warn "This clone can't read origin ($(git -C "$ROOT" remote get-url origin)): give $(id -un) read access (a GitHub deploy key, read only) before the first deployment"

  SETUP_TMP="$(mktemp -d)"; trap 'rm -rf "${SETUP_TMP:-}"' EXIT; local tmp="$SETUP_TMP"
  ssh-keygen -q -t ed25519 -N "" -C "$KEY_COMMENT" -f "$tmp/key"
  line="command=\"$ROOT/scripts/deploy-hub.sh\",restrict $(cut -d' ' -f1,2 "$tmp/key.pub") $KEY_COMMENT"
  install -d -m 700 "$HOME/.ssh"; touch "$pubkeys"; chmod 600 "$pubkeys"
  grep -v " $KEY_COMMENT\$" "$pubkeys" > "$tmp/authorized_keys" || true
  echo "$line" >> "$tmp/authorized_keys"
  cat "$tmp/authorized_keys" > "$pubkeys"
  info "GitHub's key added to $pubkeys (it can only run scripts/deploy-hub.sh; an older one is replaced)"

  cat <<EOF

In GitHub: the repository > Settings > Secrets and variables > Actions.

  Variables (tab "Variables"):
    DEPLOY_HOST          $host
    DEPLOY_PORT          $port
    DEPLOY_USER          $(id -un)
    DEPLOY_KNOWN_HOSTS   $known

  Secret (tab "Secrets"), DEPLOY_SSH_KEY: the private key below, whole (shown once, not kept here):

$(cat "$tmp/key")

Or with the GitHub CLI, on a machine where it is logged in (paste the key into deploy_key first):
  gh variable set DEPLOY_HOST --body '$host'
  gh variable set DEPLOY_PORT --body '$port'
  gh variable set DEPLOY_USER --body '$(id -un)'
  gh variable set DEPLOY_KNOWN_HOSTS --body '$known'
  gh secret set DEPLOY_SSH_KEY < deploy_key && rm deploy_key

Then every push on $BRANCH deploys here (GitHub > Actions > Deploy; "Run workflow" deploys now).
EOF
}

cmd_deploy() {
  local requested="${1:-}" previous new port
  [ -z "$requested" ] || [[ "$requested" =~ ^[0-9a-f]{40}$ ]] || refuse "expected a commit id (40 hex characters)"
  installed
  exec 9>"$ROOT/data/.deploy.lock"
  flock 9   # a deployment in progress: this one waits for it

  info "Updating $ROOT to origin/$BRANCH"
  cd "$ROOT"
  [ "$(git rev-parse --abbrev-ref HEAD)" = "$BRANCH" ] || refuse "$ROOT is on $(git rev-parse --abbrev-ref HEAD), expected $BRANCH"
  previous="$(git rev-parse HEAD)"
  git fetch --prune origin "$BRANCH"
  if [ -n "$requested" ] && ! git merge-base --is-ancestor "$requested" "origin/$BRANCH" 2>/dev/null; then
    refuse "$requested is not on origin/$BRANCH"
  fi
  git reset --hard "origin/$BRANCH"
  new="$(git rev-parse HEAD)"
  info "${previous:0:7} -> ${new:0:7}: $(git log -1 --format=%s)"

  info "Rebuilding and restarting the hub"
  docker compose up -d --build --remove-orphans
  docker image prune -f >/dev/null
  port="$(env_get JARVIS_PORT)"; port="${port:-18000}"
  for i in $(seq 90); do curl -fsS "http://127.0.0.1:$port/health" >/dev/null 2>&1 && break; sleep 2
    [ "$i" = 90 ] && { docker compose logs --tail 40 api; die "The API did not come back (logs above)"; }; done
  info "API healthy on 127.0.0.1:$port"

  if docker ps --format '{{.Names}}' | grep -qx jarvis-db; then
    docker exec -i jarvis-db psql -q -U jarvis -d jarvis -v ON_ERROR_STOP=1 \
      -v worker_password="$(env_get JARVIS_DB_WORKER_PASSWORD)" < scripts/create-worker-db-role.sql >/dev/null
    info "Workers' database role up to date"
  fi

  # Agents set up on this server by hand (the hub's own, or fleet-worker.sh): started if not
  # running; a running one restarts itself on new code and moves its workers to the new version
  local c found=0
  for c in "$HOME/.jarvis-node-hub/jarvis_node.toml" "$HOME/.jarvis-node/jarvis_node.toml" "$HOME/.jarvis-node/jarvis_node.json"; do
    [ -f "$c" ] || continue
    found=1; python3 "$AGENT" ensure -c "$c" || warn "Agent $c did not start (its logs folder)"
  done
  [ "$found" = 1 ] || info "No AI worker on this server (manager only)"

  docker compose ps --format 'table {{.Service}}\t{{.Status}}'
  info "Deployed ${new:0:7}"
}

# GitHub sends "<commit>" through the forced command (SSH_ORIGINAL_COMMAND); by hand: arguments.
# In braces: bash reads the whole block before running it, so the update of this file by git
# (a deployment of a new version of it) can't change what runs.
{
if [ -n "${SSH_ORIGINAL_COMMAND+x}" ]; then
  read -r -a words <<<"$SSH_ORIGINAL_COMMAND"
  [ "${#words[@]}" -le 1 ] || refuse "expected: <commit>"
  [ "${words[0]:-}" != setup ] || refuse "setup runs on the server only"
  cmd_deploy "${words[0]:-}"
else
  case "${1:-}" in
    setup) cmd_setup ;;
    -h|--help) sed -n '2,/^source/p' "$0" | sed '$d; s/^# \{0,1\}//' ;;
    *) cmd_deploy "${1:-}" ;;
  esac
fi
exit
}
