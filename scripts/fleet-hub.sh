#!/usr/bin/env bash
# The fleet manager (hub): the JARVIS API, its database, queues and S3 storage, which AI servers
# join to run the jobs (scripts/fleet-worker.sh on each). Linux, Docker, an SSH server; needs sudo
# for the tunnel user.
#
#   scripts/fleet-hub.sh install --host HOST [options] [-- install.sh options]
#       HOST: this server's IP address or domain name, as the AI servers reach it over SSH
#       --ssh-port N         this server's SSH port (default 22)
#       --manager-only       no AI engine on this server: every job runs on the AI servers
#       --expose-api         the API on every interface (JARVIS_BIND=0.0.0.0), not just 127.0.0.1;
#                            plain HTTP: put HTTPS (reverse proxy) or a VPN in front
#       --storage garage|keep  S3 storage for the jobs' files: a Garage container here (default),
#                            or keep the JARVIS_S3_* settings of .env (an S3 every server reaches)
#       --s3-capacity SIZE   Garage capacity (default 100G)
#       --yes                no questions (also passed to install.sh)
#   scripts/fleet-hub.sh add-worker NAME      a join code for a new AI server (again: a new code,
#                                             the old one stops working)
#   scripts/fleet-hub.sh remove-worker NAME   revokes its access (its tunnel closes at the next reconnect)
#   scripts/fleet-hub.sh workers              the servers allowed, and those online with what they offer
source "$(dirname "$0")/lib.sh"
AGENT="$ROOT/fleet/jarvis_node.py"
TUNNEL_USER=tunnel
AUTH_KEYS="/home/$TUNNEL_USER/.ssh/authorized_keys"
HUB_STATE="$HOME/.jarvis-node-hub"

usage() { sed -n '2,/^source/p' "$0" | sed '$d; s/^# \{0,1\}//'; exit "${1:-0}"; }
step() { printf '\n\033[1m[%s] %s\033[0m\n' "$1" "$2"; }
garage() { docker exec -e RUST_LOG=error jarvis-garage /garage "$@"; }
dc() { (cd "$ROOT" && docker compose "$@"); }

valid_name() { [[ "$1" =~ ^[A-Za-z0-9_.-]+$ ]] || die "Name $1: letters, digits, '.', '_', '-' only"; }

garage_setup() {
  local capacity="$1" node info key_id secret
  info "Waiting for Garage"
  for i in $(seq 30); do garage status >/dev/null 2>&1 && break; sleep 2
    [ "$i" = 30 ] && { dc logs --tail 20 garage; die "Garage did not start (logs above)"; }; done
  node="$(garage status | awk '/HEALTHY NODES/{f=1; next} f && $1 ~ /^[0-9a-f]+$/ {print $1; exit}')"
  [ -n "$node" ] || die "Garage: no healthy node (docker logs jarvis-garage)"
  if garage status | grep -q "NO ROLE ASSIGNED"; then
    local version; version="$(garage layout show | awk '/Current cluster layout version:/{print $NF}')"
    garage layout assign -z dc1 -c "$capacity" "$node" >/dev/null
    garage layout apply --version "$(( ${version:-0} + 1 ))" >/dev/null
    info "Garage: node $node, $capacity"
  fi
  garage bucket info jarvis-outputs >/dev/null 2>&1 || garage bucket create jarvis-outputs >/dev/null
  garage key info jarvis >/dev/null 2>&1 || garage key create jarvis >/dev/null
  garage bucket allow --read --write --owner jarvis-outputs --key jarvis >/dev/null
  info="$(garage key info jarvis --show-secret)"
  key_id="$(awk -F': *' '/^Key ID:/{print $2}' <<<"$info")"
  secret="$(awk -F': *' '/^Secret key:/{print $2}' <<<"$info")"
  [ -n "$key_id" ] && [ -n "$secret" ] || die "Garage: could not read the key jarvis"
  env_set JARVIS_STORAGE_BACKEND s3
  env_set JARVIS_S3_ENDPOINT_URL http://garage:3900
  env_set JARVIS_S3_REGION garage
  env_set JARVIS_S3_BUCKET jarvis-outputs
  env_set JARVIS_S3_ACCESS_KEY_ID "$key_id"
  env_set JARVIS_S3_SECRET_ACCESS_KEY "$secret"
  info "Storage: bucket jarvis-outputs in Garage (jarvis-garage)"
}

tunnel_user() {
  if ! id "$TUNNEL_USER" >/dev/null 2>&1; then
    info "Creating the user $TUNNEL_USER (no shell, SSH port forwarding only; sudo)"
    sudo useradd --system --create-home --home-dir "/home/$TUNNEL_USER" --shell "$(command -v nologin || echo /usr/sbin/nologin)" "$TUNNEL_USER"
  fi
  sudo usermod -p '*' "$TUNNEL_USER"   # no password, but not locked: key logins work
  sudo install -d -m 700 -o "$TUNNEL_USER" -g "$(id -gn "$TUNNEL_USER")" "/home/$TUNNEL_USER/.ssh"
  sudo test -f "$AUTH_KEYS" || sudo install -m 600 -o "$TUNNEL_USER" -g "$(id -gn "$TUNNEL_USER")" /dev/null "$AUTH_KEYS"
  local sshd; sshd="$(sudo sshd -T 2>/dev/null || true)"
  if [ -z "$sshd" ]; then warn "No SSH server found: install it (sudo apt install openssh-server); AI servers join over SSH"
  else
    grep -qi '^allowtcpforwarding \(yes\|local\|all\)' <<<"$sshd" \
      || warn "sshd: AllowTcpForwarding is off: allow it for $TUNNEL_USER (Match User $TUNNEL_USER / AllowTcpForwarding local)"
    if grep -qi '^allowusers ' <<<"$sshd" && ! grep -qiw "$TUNNEL_USER" <<<"$(grep -i '^allowusers ' <<<"$sshd")"; then
      warn "sshd: AllowUsers does not list $TUNNEL_USER: add it"
    fi
    systemctl is-active --quiet ssh 2>/dev/null || systemctl is-active --quiet sshd 2>/dev/null \
      || warn "The SSH server is not running (sudo systemctl enable --now ssh)"
  fi
}

hub_agent() {
  local project net ollama_url ollama_worker dhost config="$HUB_STATE/jarvis_node.toml"
  project="$(dc config 2>/dev/null | sed -n 's/^name: //p' | head -1)"; net="${project}_jarvis"
  dhost="$(docker_host_ip)"; dhost="${dhost:-127.0.0.1}"
  if [[ ",$(env_get COMPOSE_PROFILES)," == *,ollama,* ]]; then
    ollama_url="http://127.0.0.1:$(env_get JARVIS_FLEET_OLLAMA_PORT | grep . || echo 11434)"; ollama_worker="http://ollama:11434"
  else ollama_url="http://$dhost:11434"; ollama_worker="http://host.docker.internal:11434"; fi
  mkdir -p "$HUB_STATE"; chmod 700 "$HUB_STATE"
  [ ! -f "$config" ] || cp -p "$config" "$config.bak"
  cat > "$config" <<EOF
# The hub machine's own AI server (scripts/fleet-hub.sh install): its workers run in Docker on the
# compose network and offer what this machine has installed ("auto").
[node]
name = "hub"
mode = "docker"
repository = "$ROOT"
state_dir = "$HUB_STATE"
hub_env = "$ENV_FILE"
hub_env_kind = "hub"
idle_stop_s = 900
prebuild = true

[connection]
redis_host = "127.0.0.1"
redis_port = 16379

[engines]
ollama_url = "$ollama_url"
ollama_worker_url = "$ollama_worker"
comfyui_url = "http://$dhost:8188"
comfyui_worker_url = "http://host.docker.internal:8188"

[capabilities]
llm = { max = 2, models = "auto" }
comfy = { max = 1, templates = "auto", raw = true }
tts = { max = 1, memory = "4g" }
stt = { max = 1, memory = "4g" }

[docker]
networks = ["$net"]
EOF
  info "Hub agent: $config"
  cron_ensure "$config"
  python3 "$AGENT" ensure -c "$config"
}

cron_ensure() {
  local line="*/5 * * * * python3 $AGENT ensure -c $1 >/dev/null 2>&1"
  if command -v crontab >/dev/null; then
    ({ crontab -l 2>/dev/null | grep -vF "ensure -c $1" || true; }; echo "$line") | crontab -
    info "cron: the agent is started again within 5 minutes after a reboot or a crash"
  else warn "crontab not found: start the agent at boot yourself: $line"; fi
}

cmd_install() {
  local host="" port=22 manager=0 expose=0 storage=garage capacity=100G yes=0 pass=()
  while [ $# -gt 0 ]; do case "$1" in
    --host) host="${2:?--host HOST}"; shift 2 ;;
    --ssh-port) port="${2:?}"; shift 2 ;;
    --manager-only) manager=1; shift ;;
    --expose-api) expose=1; shift ;;
    --storage) storage="${2:?}"; shift 2 ;;
    --s3-capacity) capacity="${2:?}"; shift 2 ;;
    --yes|-y) yes=1; pass+=(--yes); shift ;;
    --) shift; pass+=("$@"); break ;;
    -h|--help) usage ;;
    *) die "Unknown option $1 (--help)" ;;
  esac; done
  [ -n "$host" ] || die "--host HOST: this server's IP address or domain name (--help)"
  [[ "$host" =~ ^[A-Za-z0-9.:-]+$ ]] || die "--host $host: an IP address or a domain name"
  [[ "$port" =~ ^[0-9]+$ ]] || die "--ssh-port: a number"
  case "$storage" in garage|keep) ;; *) die "--storage garage|keep" ;; esac
  export ASSUME_YES="$yes"

  step 1 "Prerequisites"
  command -v docker >/dev/null && docker info >/dev/null 2>&1 || die "Docker required and running (README, Prerequisites)"
  command -v python3 >/dev/null || die "python3 required"
  command -v jq >/dev/null || die "jq required (sudo apt install jq)"
  command -v openssl >/dev/null || die "openssl required"
  sudo -v || die "sudo needed (the tunnel user)"
  local out; out="$(ls -A "$ROOT/data/outputs" 2>/dev/null || true)"
  [ "$storage" != garage ] || [ -z "$out" ] || [ "$(env_get JARVIS_STORAGE_BACKEND)" = s3 ] \
    || warn "data/outputs holds files of earlier jobs: once on S3 storage, the API no longer serves them"

  step 2 "Fleet settings (.env)"
  [ -f "$ENV_FILE" ] || { cp "$ROOT/.env.example" "$ENV_FILE"; chmod 600 "$ENV_FILE"; }
  [ -n "$(env_get COMPOSE_FILE)" ] || env_set COMPOSE_FILE compose.yaml
  env_set COMPOSE_PATH_SEPARATOR ';'
  env_list_add COMPOSE_FILE compose.fleet.yaml ';'
  for k in JARVIS_REDIS_PASSWORD JARVIS_REDIS_WORKER_PASSWORD JARVIS_DB_WORKER_PASSWORD; do
    [ -n "$(env_get "$k")" ] || env_set "$k" "$(random_hex 24)"
  done
  env_set JARVIS_FLEET_HUB_HOST "$host"
  env_set JARVIS_FLEET_SSH_PORT "$port"
  if [ "$expose" = 1 ]; then
    env_set JARVIS_BIND 0.0.0.0
    env_set JARVIS_PUBLIC_BASE_URL "http://$host:$(env_get JARVIS_PORT | grep . || echo 18000)"
    warn "The API answers on every interface in plain HTTP: allow port 18000 only from where it is needed, or put HTTPS in front"
  fi
  info "Fleet hub: $host (SSH port $port)"

  step 3 "Storage"
  if [ "$storage" = garage ]; then
    env_list_add COMPOSE_FILE compose.fleet-storage.yaml ';'
    [ -n "$(env_get GARAGE_RPC_SECRET)" ] || env_set GARAGE_RPC_SECRET "$(random_hex 32)"
    [ -n "$(env_get GARAGE_ADMIN_TOKEN)" ] || env_set GARAGE_ADMIN_TOKEN "$(random_hex 32)"
    dc up -d garage
    garage_setup "$capacity"
  else
    [ "$(env_get JARVIS_STORAGE_BACKEND)" = s3 ] || die "--storage keep: set JARVIS_STORAGE_BACKEND=s3 and JARVIS_S3_* in .env first"
    info "Keeping the S3 storage of .env ($(env_get JARVIS_S3_ENDPOINT_URL)): every AI server must reach it"
  fi

  step 4 "JARVIS (install.sh)"
  if [ "$manager" = 1 ]; then pass+=(--ollama skip --no-comfyui --no-voice); fi
  "$ROOT/install.sh" --no-test "${pass[@]}"

  step 5 "Workers' database role"
  if docker ps --format '{{.Names}}' | grep -qx jarvis-db; then
    docker exec -i jarvis-db psql -q -U jarvis -d jarvis -v ON_ERROR_STOP=1 \
      -v worker_password="$(env_get JARVIS_DB_WORKER_PASSWORD)" < "$ROOT/scripts/create-worker-db-role.sql" >/dev/null
    info "Role jarvis_worker: reads and updates the jobs only"
  else
    warn "Not the bundled Postgres: run scripts/create-worker-db-role.sql on your database (its header says how)"
  fi

  step 6 "SSH tunnel user"
  tunnel_user

  step 7 "The hub's own AI server"
  if [ "$manager" = 1 ]; then info "Skipped (--manager-only): jobs wait for the AI servers"
  else hub_agent; fi

  cat <<EOF

$(info "Fleet hub installed on $host")
  API             http://$([ "$expose" = 1 ] && echo "$host" || echo 127.0.0.1):$(env_get JARVIS_PORT | grep . || echo 18000)/docs
  Fleet state     GET /api/v1/fleet (admin key: what each server offers)
  Add a server    scripts/fleet-hub.sh add-worker gpu-1    then, on that server:
                  scripts/fleet-worker.sh install --join <code> --llm qwen3:14b ...
  Servers         scripts/fleet-hub.sh workers
EOF
}

cmd_add_worker() {
  local name="${1:-}"; [ -n "$name" ] || die "add-worker NAME (e.g. gpu-1)"; valid_name "$name"
  local host port json line
  host="$(env_get JARVIS_FLEET_HUB_HOST)"; port="$(env_get JARVIS_FLEET_SSH_PORT)"
  [ -n "$host" ] || die "Not a fleet hub yet: scripts/fleet-hub.sh install --host HOST"
  sudo test -f "$AUTH_KEYS" || die "$AUTH_KEYS missing: scripts/fleet-hub.sh install"
  json="$(python3 "$AGENT" join-code --name "$name" --hub-host "$host" --ssh-port "${port:-22}" --hub-env "$ENV_FILE")" \
    || die "No join code (above)"
  line="$(jq -r .authorized_line <<<"$json")"
  sudo sed -i "/ jarvis-node-$name\$/d" "$AUTH_KEYS"
  printf '%s\n' "$line" | sudo tee -a "$AUTH_KEYS" >/dev/null
  info "Server $name allowed (SSH port forwarding to Redis, Postgres and S3 only)"
  printf '\n  Join code of %s (secret: it holds its key and the workers'"'"' passwords; valid until remove-worker):\n\n%s\n\n' \
    "$name" "$(jq -r .code <<<"$json")"
  printf '  On %s:  scripts/fleet-worker.sh install --join <code> --llm ... (scripts/fleet-worker.sh --help)\n' "$name"
}

cmd_remove_worker() {
  local name="${1:-}"; [ -n "$name" ] || die "remove-worker NAME"; valid_name "$name"
  sudo grep -q " jarvis-node-$name\$" "$AUTH_KEYS" 2>/dev/null || die "No server $name in $AUTH_KEYS"
  sudo sed -i "/ jarvis-node-$name\$/d" "$AUTH_KEYS"
  sudo pkill -u "$TUNNEL_USER" -f "sshd: $TUNNEL_USER" 2>/dev/null || true   # open tunnels close; the others reconnect
  info "Server $name removed: it can no longer reach the hub"
}

cmd_workers() {
  local pw online
  echo "Allowed:"
  sudo sed -n 's/.* jarvis-node-\(.*\)$/  \1/p' "$AUTH_KEYS" 2>/dev/null || true
  pw="$(env_get JARVIS_REDIS_PASSWORD)"
  online="$(dc exec -T redis sh -c "redis-cli -a \"\$1\" --no-auth-warning --scan --pattern 'jarvis:fleet:node:*' \
    | while read -r k; do redis-cli -a \"\$1\" --no-auth-warning get \"\$k\"; done" _ "$pw" 2>/dev/null || true)"
  echo "Online:"
  if [ -z "$online" ]; then echo "  none"; return; fi
  jq -r '"  \(.name)  \(if .version_ok then "ok" else "version \(.version // "?") != hub \(.hub_version // "?")" end)  queues: \(.queues | join(", "))"' <<<"$online" 2>/dev/null \
    || echo "$online"
}

case "${1:-}" in
  install) shift; cmd_install "$@" ;;
  add-worker) shift; cmd_add_worker "$@" ;;
  remove-worker) shift; cmd_remove_worker "$@" ;;
  workers) shift; cmd_workers ;;
  -h|--help|"") usage ;;
  *) die "Unknown command $1 (--help)" ;;
esac
