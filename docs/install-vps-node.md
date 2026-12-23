# Text-only fleet node on a small Linux VPS

A node that runs one text model (`gemma4:e4b`) for the hub, one job at a time, on one CPU core.

Fits a VPS with 8 GB RAM and no GPU. Needs Ubuntu or Debian with systemd and sudo.

## Before you start

- Make a join code on the hub: `scripts/fleet-hub.sh add-worker vps-1`. It is secret: it holds the node's key and passwords.
- RAM: `gemma4:e4b` uses about 6.5 GiB (measured, README §3 "Requirements per model"). 8 GB leaves almost no margin, so the steps below add 4 GB of swap.
- With 16 GB or more, skip the swap step.

## Install

```bash
# 1. Swap (safety net against the out-of-memory killer)
sudo fallocate -l 4G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab

# 2. Tools and code
sudo apt update && sudo apt install -y git curl openssh-client python3 python3-venv python3-pip
git clone https://github.com/CyrilGendarme/Self-Hosted-AI-Server.git ~/Self-Hosted-AI-Server
cd ~/Self-Hosted-AI-Server

# 3. Join the fleet: one text model, one job at a time
install -m 600 /dev/null ~/join_code.txt && nano ~/join_code.txt   # paste the code, save
scripts/fleet-worker.sh install --join-file ~/join_code.txt --llm gemma4:e4b --llm-max 1 --yes
rm ~/join_code.txt

# 4. One CPU core for everything the node runs
JARVIS_CPU_PERCENT=$(( 100 / $(nproc) )) scripts/fleet-worker.sh limit-cpu
sudo systemctl set-property jarvis.slice AllowedCPUs=0
```

## Check

```bash
python3 fleet/jarvis_node_cli.py status                            # working for the hub
systemctl show jarvis.slice -p CPUQuotaPerSecUSec -p AllowedCPUs   # about 1s, and 0
systemd-cgls -u jarvis.slice                                       # Ollama and the agent listed
```

## What to expect

- Quality: natural French, rare grammar slips (README §3 "Requirements per model").
- Speed: 2 to 4 tokens/s on one core (estimate, not measured). A 1,000-word post can take 10 minutes or more.
- Time limit: the hub gives each request 10 minutes (`JARVIS_OLLAMA_TIMEOUT`, 600 s). Long texts may time out on one core.

## If jobs time out: two cores

```bash
JARVIS_CPU_PERCENT=$(( 200 / $(nproc) )) scripts/fleet-worker.sh limit-cpu
sudo systemctl set-property jarvis.slice AllowedCPUs=0-1
```

## Day to day

```bash
python3 fleet/jarvis_node_cli.py jobs --watch   # what it is running
scripts/fleet-worker.sh drain                   # finish running jobs, take no new one, then leave
scripts/fleet-worker.sh start                   # join again
scripts/fleet-worker.sh leave                   # stop for good (models stay)
```
