# Text-only fleet node on a small Linux VPS

A node that runs one text model (`gemma4:e4b`) for the hub, one job at a time, on one CPU core
(two if long texts time out: see below).

Fits a VPS with 8 GB RAM and no GPU. Needs Ubuntu or Debian with systemd and sudo, and Python 3.12 for the workers (step 2).

## Before you start

- Make a join code on the hub: `scripts/fleet-hub.sh add-worker vps-1`. It is secret: it holds the node's key and passwords.
- RAM: `gemma4:e4b` uses about 6.5 GiB (measured, README §3 "Requirements per model"). 8 GB leaves almost no margin, so the steps below add 4 GB of swap.
- With 16 GB or more, skip the swap step.

## Install

```bash
# 1. Swap (safety net against the out-of-memory killer)
sudo fallocate -l 4G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab

# 2. Tools, Python 3.12 and code
#    Workers need Python 3.11+; 3.12 is what the hub and the tests run (Ubuntu 22.04 has 3.10: deadsnakes PPA)
sudo apt update && sudo apt install -y git curl openssh-client python3 python3-venv python3-pip software-properties-common
python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' || {
  sudo add-apt-repository -y ppa:deadsnakes/ppa && sudo apt update && sudo apt install -y python3.12 python3.12-venv; }
git clone https://github.com/CyrilGendarme/Self-Hosted-AI-Server.git ~/Self-Hosted-AI-Server
cd ~/Self-Hosted-AI-Server

# 3. Join the fleet: one text model, one job at a time
install -m 600 /dev/null ~/join_code.txt && nano ~/join_code.txt   # paste the code, save
scripts/fleet-worker.sh install --join-file ~/join_code.txt --llm gemma4:e4b --llm-max 1 --yes
rm ~/join_code.txt

# 4. One CPU core for everything the node runs (without this step: 90 % of the machine, never more)
JARVIS_CPU_PERCENT=$(( 100 / $(nproc) )) scripts/fleet-worker.sh limit-cpu
sudo systemctl set-property jarvis.slice AllowedCPUs=0
```

The install finds Python 3.12 by itself and stops with what to install if there is no 3.11+.

## Check

```bash
python3 fleet/jarvis_node_cli.py status                            # working for the hub
systemctl show jarvis.slice -p CPUQuotaPerSecUSec -p AllowedCPUs   # about 1s, and 0
systemd-cgls -u jarvis.slice                                       # Ollama and the agent listed
```

## What to expect

- Quality: natural French, rare grammar slips (README §3 "Requirements per model").
- Speed on one core (measured on vps-1, 4-core VPS, 24 Dec 2026, translation sections): most requests
  took 70 to 230 s (the first one includes loading the model); a longer section ran past 600 s and failed.
- Time limit: the hub gives each request 10 minutes (`JARVIS_OLLAMA_TIMEOUT`, 600 s); Makero waits 15
  (`AI_GENERATION_TIMEOUT_S`, 900 s). Past it, Makero says "did not finish this text within its time limit".

## If jobs time out

Best first:

1. Two cores (roughly twice as fast: estimate, not measured). The node raises its thread cap to match
   when it restarts. Three cores: `300` and `0-2`.

   ```bash
   cd ~/Self-Hosted-AI-Server
   JARVIS_CPU_PERCENT=$(( 200 / $(nproc) )) scripts/fleet-worker.sh limit-cpu
   sudo systemctl set-property jarvis.slice AllowedCPUs=0-1
   sudo systemctl restart jarvis-node.service                       # the running job finishes first
   grep -a "CPU ceiling" ~/.jarvis-node/logs/agent.log | tail -1    # 50 % of 4 cores ... threads at most 2
   ```

2. A faster model: `--llm qwen3:4b-instruct` in step 3 (about 1.5 to 2 times faster on the laptop
   measurements, README §3; French "correct, repetitive" instead of "natural").
3. A longer limit: raise `JARVIS_OLLAMA_TIMEOUT` in the hub's `.env` and `AI_GENERATION_TIMEOUT_S` in
   Makero. Nothing fails, but each long section waits longer; it applies to every node.

Then retry the task in Makero. To see how long each request took:
`grep "succeeded in" ~/.jarvis-node/logs/llm.log | tail` (`'failed'` at the end: it hit the limit).

## Not busy for hours (shared VPS)

Hostinger slows a VPS down for a while when its CPU stays busy for hours, even below 100 %
(hostinger.com support page on VPS CPU limits, updated 10 Dec 2026). A rest after each job breaks long busy stretches:

```bash
python3 fleet/jarvis_node_cli.py limits --rest 3    # 3 minutes after each job; --rest 0: none (laptops)
```

The running job finishes first; a task of many sections then takes longer (3 minutes more per section).

## Node installed before Python 3.12 ("build failed ... annotated-doc")

```bash
sudo add-apt-repository -y ppa:deadsnakes/ppa && sudo apt update && sudo apt install -y python3.12 python3.12-venv
cd ~/Self-Hosted-AI-Server && git pull
rm -rf ~/.jarvis-node/venv
# then step 3 again (a new join code), or set "process": {"python": "/usr/bin/python3.12"} in ~/.jarvis-node/jarvis_node.json
sudo systemctl restart jarvis-node.service
```

## Day to day

```bash
python3 fleet/jarvis_node_cli.py status          # NOT OFFERED = the hub sends nothing here (reason shown)
python3 fleet/jarvis_node_cli.py jobs --watch   # what it is running (Ctrl+C closes the view only)
scripts/fleet-worker.sh drain                   # finish running jobs, take no new one, then leave
scripts/fleet-worker.sh start                   # join again
scripts/fleet-worker.sh leave                   # stop for good (models stay)
```
