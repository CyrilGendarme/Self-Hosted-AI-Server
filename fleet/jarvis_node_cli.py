#!/usr/bin/env python3
"""JARVIS fleet node from a terminal: everything the window (jarvis_node_gui.py) does, for machines without a
screen (a server over SSH). The same code underneath: what one does, the other shows.

  status                         connected or not, hub, versions, what each capability offers
  jobs [--watch]                 the jobs running here, and those waiting that this server can take
  connect | disconnect           join the fleet's work / leave it (running jobs finish first)
  drain [--cancel] [--wait]      no new job; leave once the running ones are done (no time limit)
  limits [--cores N] [--ram GB] [--gpu all|off|GB] [--rest MIN]
                                 what this machine has, and the limits of what the node runs
  setup CODE                     first run: install what is missing, join the hub, connect
  join CODE                      move to a hub (a new join code); the capabilities set here are kept
  offer CAP [--max N]            offer a capability: chat, images, video, music, tts, stt, clone,
                                 studio
  stop CAP                       stop offering it
  chat     list | install NAME.. | remove NAME.. | offer NAME.. | unoffer NAME.. | offer-all
  packs    list [--page images|video|music] | install NAME.. | remove NAME
  templates list | auto [images|video|music] | only NAME.. | add NAME.. | drop NAME.. | raw on|off
  voices   list [--language fr_FR] [--all] | install NAME.. | remove NAME.. | speakers NAME [--only A,B | --all]
  whisper  list | install NAME | remove NAME
  clone    list | add FILE NAME [--language fr] --consent | remove NAME
  studio   list | install NAME.. | remove NAME.. | offer PACK.. | unoffer PACK.. | auto
                                 higher quality voices, slow: qwen, voxcpm, ming, pocket:fr, pocket:en...
  log [-n 100]                   the agent's log

Examples:
  jarvis_node_cli.py status
  jarvis_node_cli.py chat install qwen3:4b && jarvis_node_cli.py chat offer qwen3:4b
  jarvis_node_cli.py packs list --page video
  jarvis_node_cli.py offer video --max 1 && jarvis_node_cli.py stop music

Removing asks first (-y: no question; without a terminal, -y is required). --json: machine-readable lists.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jarvis_node_gui as g  # noqa: E402  (the window's controller: no Tk needed)

CAPABILITY_ALIASES = {"chat": "llm", "llm": "llm", "text": "llm", "comfy": "comfy", "images": "images",
                      "image": "images", "video": "video", "music": "music", "tts": "tts", "speech": "tts",
                      "stt": "stt", "transcription": "stt", "clone": "clone", "cloning": "clone",
                      "studio": "studio"}


class Failed(Exception):
    """A message for the user; exit code 1."""


# -- Output

def table(rows: list[tuple], headers: tuple) -> None:
    if not rows:
        print("  (none)")
        return
    rows = [tuple("" if c is None else str(c) for c in r) for r in rows]
    widths = [max(len(h), *(len(r[i]) for r in rows)) for i, h in enumerate(headers)]
    widths[-1] = 0  # the last column: as long as it is
    print("  " + "  ".join(h.ljust(w) for h, w in zip(headers, widths)).rstrip())
    for r in rows:
        print("  " + "  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())


def dump(data) -> None:
    print(json.dumps(data, indent=2, default=str))


def confirm(args, question: str) -> None:
    if args.yes:
        return
    if not sys.stdin.isatty():
        raise Failed(f"{question} Add -y to confirm without a terminal.")
    if input(f"{question} [y/N] ").strip().lower() not in ("y", "yes"):
        raise Failed("Nothing done.")


def run(c: g.Controller, cmd: list) -> int:
    """A script of the window, in this terminal: its output here, sudo asks here for a password."""
    print("$ " + " ".join(str(x) for x in cmd), flush=True)
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "JARVIS_NODE_STATE": str(c.state_dir)}
    cwd = str(g.ROOT if g.ROOT.is_dir() else Path.home())
    try:
        return subprocess.call(cmd, env=env, cwd=cwd)
    except KeyboardInterrupt:
        return 130


def run_all(c: g.Controller, cmds: list[list]) -> int:
    for cmd in cmds:
        code = run(c, cmd)
        if code != 0:
            raise Failed(f"Stopped: exit {code}.")
    return 0


def raw_config(c: g.Controller) -> dict:
    try:
        return c.raw_config()
    except FileNotFoundError as e:
        raise Failed(f"{e}\nFirst run: jarvis_node_cli.py setup CODE")


def capabilities(c: g.Controller) -> dict:
    return raw_config(c).get("capabilities") or {}


# -- Status and jobs

def cmd_status(c, args) -> int:
    s = c.status()
    if args.json:
        dump(s)
        return 0
    if not s.get("configured"):
        print(f"Not set up: {s.get('error', '')}\nFirst run: jarvis_node_cli.py setup CODE")
        return 1
    node, hub_state = s.get("node") or {}, s.get("hub_state") or {}
    running = bool(s.get("agent_pid"))
    online = running and s.get("redis") == "ok" and bool(node)
    busy = sum(int(u.get("busy") or 0) for u in (node.get("units") or {}).values())
    head = (f"leaving, {busy} job(s) to finish, no new one (drain --cancel: take jobs again)"
            if running and s.get("leaving") else
            "left the fleet (connect to join again)" if s.get("left") and not running else
            "connected, but nothing can run here (NOT OFFERED below)" if online and node.get("units") and all(
                str(u.get("status") or "").startswith("failed") for u in node["units"].values()) else
            "connected, working for the hub" if online and node.get("version_ok") else
            "connected, waiting for the hub's code version" if online else
            "agent running, hub not reached yet" if running else "disconnected")
    print(f"{s['name']}: {head}")
    local, hub = s.get("local_version"), hub_state.get("version")
    version = f"this clone {local}, hub {hub or '?'}"
    if node.get("version") and node["version"] != local:
        version += f", workers run {node['version']}"
    if node.get("update"):
        version += f" ({node['update']})"
    cpu_text = g.cpu_summary(s)[0]
    for label, value in (("Hub", s.get("hub")), ("Workers", node.get("mode") or s.get("mode")),
                         ("Agent", f"running (pid {s['agent_pid']})" if running else "not running"),
                         ("Autostart", g.autostart_text(s.get("autostart"), s.get("start_with_computer", True))),
                         ("Tunnel", s.get("tunnel", "none (hub machine)")), ("Hub Redis", s.get("redis", "?")),
                         ("Versions", version), ("CPU ceiling", cpu_text), ("Configuration", s.get("config"))):
        print(f"  {label + ':':15}{value}")
    print("\nCapabilities")
    caps, units, rows, failed = c.capabilities(), node.get("units") or {}, [], []
    for cap, (title, _) in g.CAPABILITY_INFO.items():
        spec = caps.get(cap)
        if spec is None:
            rows.append((cap, title, "off", "", ""))
            continue
        spec = {"max": spec} if isinstance(spec, int) else spec
        unit = units.get(cap) or {}
        if not unit and cap in g.COMFY_KINDS and units.get("comfy"):  # the agent still runs them as one
            unit = dict(units["comfy"], offers=[t for t in units["comfy"].get("offers") or []
                                                if g.comfy_page(t, "template") == cap])
        listed = unit.get("offers") or []
        offers = (", ".join(listed[:4]) + (f" and {len(listed) - 4} more" if len(listed) > 4 else "")) or (
            "nothing yet" if unit else "agent not connected")
        if unit.get("note"):
            offers += f" ({unit['note']})"
        if str(unit.get("status") or "").startswith("failed"):   # the hub gets none of it: say so first
            reason = str(unit["status"])[len("failed"):].lstrip(": ")
            offers = "NOT OFFERED, " + (reason[:160] + "..." if len(reason) > 160 else reason)
            failed.append(cap)
        rows.append((cap, title, f"on, {spec.get('max', 1)} at once" + (", kept running" if spec.get("always_on")
                                                                         else ""), unit.get("busy", 0), offers))
    table(rows, ("name", "what", "setting", "busy", "offers"))
    if failed:
        print(f"\n{', '.join(failed)}: the hub sends no job here until that is fixed "
              f"(details: {Path(s.get('config') or '~/.jarvis-node/x').parent / 'logs' / 'agent.log'})")
    return 0


def cmd_jobs(c, args) -> int:
    while True:
        try:
            result = c.jobs()
        except Exception as e:
            raise Failed(f"The hub's queues cannot be read: {e}")
        if args.json:
            dump(result)
            return 0
        if args.watch:
            print("\033[2J\033[H", end="")
        now = time.time()
        print(f"Running here ({len(result['running'])})")
        table([(j["id"], (j.get("kind") or "?").replace("_", " "), g.describe_queue(j.get("queue") or j["capability"]),
                g.clock(j.get("started"), now),
                f"{j['progress'] * 100:.0f} %" if isinstance(j.get("progress"), (int, float)) else "",
                j.get("node") or j["capability"]) for j in result["running"]],
              ("id", "kind", "queue", "started", "progress", "worker"))
        waiting = len(result["waiting"]) + sum(result["more"].values())
        print(f"\nWaiting in the queues this server offers ({waiting})")
        table([(j["id"], (j.get("kind") or "?").replace("_", " "), g.describe_queue(j["queue"]),
                g.clock(j.get("submitted"), now), j["position"]) for j in result["waiting"]],
              ("id", "kind", "queue", "submitted", "position"))
        for queue, n in result["more"].items():
            print(f"  and {n} more waiting in {queue}")
        if not result["online"]:
            print("\nThis server is not connected: it takes no job (connect).")
        elif not result["queues"]:
            print("\nThis server offers nothing to the hub yet, so no job can come to it.")
        if not args.watch:
            return 0
        try:
            time.sleep(g.REFRESH_MS / 1000)
        except KeyboardInterrupt:
            return 0


def cmd_fleet(c, args) -> int:
    try:
        result = c.fleet()
    except Exception as e:
        raise Failed(f"The hub cannot be read: {e}")
    if args.json:
        dump(result)
        return 0
    now = time.time()
    print(f"Servers connected to the hub ({len(result['nodes'])}), hub code version {result.get('hub_version') or '?'}")
    table([(n["name"] + (" *" if n["me"] else ""), n["state"],
            ", ".join(g.capability_title(cap) for cap in n["capabilities"]),
            f"{n['busy']} running" + (f", {n['pending']} waiting" if n["pending"] else ""),
            n.get("version") or "?", g.ago(n["seen"], now)) for n in result["nodes"]],
          ("server", "state", "offers", "jobs", "version", "seen"))
    if not any(n["me"] for n in result["nodes"]):
        print(f"\nThis server ({result['me']}) is not among them: connect.")
    else:
        print("\n* this server")
    return 0


def cmd_autostart(c, args) -> int:
    if args.state:
        c.set_start_with_computer(args.state == "on")
    on = c.start_with_computer()
    print("Starts with this computer" if on else "Not started with this computer: after a restart it stays "
          "stopped until connect")
    return 0


# -- Joining and leaving

def code_from(args) -> str:
    code = Path(args.code_file).read_text().strip() if args.code_file else (args.code or "").strip()
    if code == "-":
        code = sys.stdin.read().strip()
    if not code:
        raise Failed("Give the join code made on the hub (scripts/fleet-hub.sh add-worker NAME): CODE, "
                     "--code-file FILE, or - to read it from stdin.")
    try:
        g.jn.decode_join(code)
    except Exception as e:
        raise Failed(f"Not a join code: {e}")
    return code


def code_file(c, code: str) -> Path:
    c.state_dir.mkdir(parents=True, exist_ok=True)
    path = c.state_dir / "join_code.txt"
    path.write_text(code)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def cmd_setup(c, args) -> int:
    code = code_from(args)
    offers = {"llm": not args.no_chat, "tts": not args.no_tts, "stt": not args.no_stt, "images": args.images}
    if not any(offers.values()):
        raise Failed("Offer at least one thing.")
    path = code_file(c, code)
    try:
        if g.FROZEN:
            if not c.git():
                run_all(c, [c.git_install_command()])
            run_all(c, [c.clone_command()])
        run_all(c, [c.install_command(path, offers)])
    finally:
        path.unlink(missing_ok=True)
    print("Set up and connected. jarvis_node_cli.py status shows how it is doing.")
    return 0


def cmd_join(c, args) -> int:
    if not c.config_path():
        return cmd_setup(c, args)
    raw = raw_config(c)
    kept = raw.get("capabilities") or {}
    path = code_file(c, code_from(args))
    try:
        run_all(c, [c.join_command(path, raw)])
    finally:
        path.unlink(missing_ok=True)
    c.apply_capabilities(kept)
    return run(c, c.connect_command())


def cmd_connect(c, args) -> int:
    raw_config(c)
    return run(c, c.connect_command())


def cmd_drain(c, args) -> int:
    raw_config(c)
    if not args.cancel:
        s = c.status()
        busy = sum(int(u.get("busy") or 0) for u in ((s.get("node") or {}).get("units") or {}).values())
        confirm(args, f"Take no new job, and leave the fleet once the {busy} running job(s) are done (however "
                      "long they take)? It is not started again, not even at boot, until connect.")
    return run(c, [*c.drain_command(args.cancel), *(["--wait"] if args.wait and not args.cancel else [])])


def cmd_limits(c, args) -> int:
    """Shows the machine and the limits; with options, changes them (empty string or none: no limit)."""
    raw_config(c)
    found, limits = c.machine(), c.limits()
    if args.json and args.cores is None and args.ram is None and args.gpu is None and args.rest is None:
        dump({"machine": found, "limits": limits})
        return 0
    if args.rest is not None:
        try:
            c.set_rest(None if args.rest.strip().lower() in ("", "none") else float(args.rest.replace(",", ".")))
        except ValueError as e:
            raise Failed(f"--rest: {e}") from None
        limits = c.limits()
    if args.cores is not None or args.ram is not None or args.gpu is not None:
        def value(text, key):
            if text is None:
                return limits[key]
            if text.strip().lower() in ("", "none", "all"):
                return None
            if key == "gpu_memory_gb" and text.strip().lower() == "off":
                return 0.0
            try:
                return float(text.replace(",", "."))
            except ValueError:
                raise Failed(f"{text!r}: a number, or none") from None

        try:
            pending = c.set_limits(value(args.cores, "cpu_cores"), value(args.ram, "memory_gb"),
                                   value(args.gpu, "gpu_memory_gb"))
        except ValueError as e:
            raise Failed(str(e)) from None
        limits = c.limits()
        print("Saved: the agent applies them within a minute (its workers once their jobs end).")
        if pending:
            print(f"Applying them to {', '.join(pending)} (may ask for your password):")
            code = run(c, c.limits_command())
            if code:
                return code
    gpu_total = max((x["memory"] for x in found["gpus"]), default=0) / 1024 ** 3
    gpus = "; ".join(x["name"] + (f", {x['memory'] / 1024 ** 3:.0f} GB" if x["memory"] else "")
                     + (" shared with the RAM" if x.get("shared") else "") for x in found["gpus"]) or "none found"
    cores, ram, gpu = limits["cpu_cores"], limits["memory_gb"], limits["gpu_memory_gb"]
    table([("CPU cores", f"{found['cores']} ({found['physical_cores']} physical)",
            f"{cores:g}" if cores else f"{found['max_cores']:g} (90 %, the most)"),
           ("RAM", f"{found['memory'] / 1024 ** 3:.1f} GB" if found["memory"] else "?",
            f"{ram:g} GB" if ram else "no limit"),
           ("GPU", gpus, "whole GPU" if gpu is None else "off (CPU only)" if gpu == 0
            else f"{gpu:g} GB" + (f" of {gpu_total:.0f}" if gpu_total else ""))],
          ("", "this machine", "the node's limit"))
    rest = limits.get("rest_between_jobs_s")
    print(f"\nRest between jobs: {rest / 60:g} min" if rest else "\nRest between jobs: none (--rest MIN, for a VPS)")
    return 0


def cmd_disconnect(c, args) -> int:
    confirm(args, "Leave the fleet? Running jobs finish first, then the agent and its workers stop and the "
                  "autostart is removed. Engines and models stay; connect joins again.")
    return run(c, c.disconnect_command())


# -- Capabilities

def capability(name: str) -> str:
    cap = CAPABILITY_ALIASES.get(name.lower())
    if not cap:
        raise Failed(f"No such capability: {name} (chat, images, video, music, tts, stt, clone, studio)")
    return cap


def cmd_offer(c, args) -> int:
    cap = capability(args.capability)
    always = True if args.keep_running else False if args.no_keep_running else None
    for one in g.COMFY_KINDS if cap == "comfy" else (cap,):  # comfy: images, video and music
        caps = c.set_capability(one, True, args.max, always)
        print(f"Offered: {one}, {caps[one]['max']} job(s) at once.")
    print("The agent picks it up within a few seconds.")
    return 0


def cmd_stop(c, args) -> int:
    cap = capability(args.capability)
    wanted = [k for k in (g.COMFY_KINDS if cap == "comfy" else (cap,)) if k in c.capabilities()]
    if not wanted:
        print(f"{args.capability} is not offered.")
        return 0
    if cap == "comfy":
        confirm(args, "Stop offering images, video and music?")
    for one in wanted:
        c.set_capability(one, False)
    print(f"No longer offered: {', '.join(wanted)}. Running jobs finish first.")
    return 0


# -- Chat models

def llm_spec(c) -> dict | None:
    spec = capabilities(c).get("llm")
    return None if spec is None else {"max": spec} if isinstance(spec, int) else dict(spec)


def cmd_chat(c, args) -> int:
    spec = llm_spec(c) if c.config_path() else None
    offered = "off" if spec is None else spec.get("models", "auto")
    if args.action == "list":
        try:
            here = c.ollama_list()
        except Exception as e:
            raise Failed(f"Ollama not answering at {c.ollama_url()}: {e}")
        names = {m["name"] for m in here}
        if args.json:
            dump({"offered": offered, "here": here, "catalog": [dict(zip(("name", "level", "gb", "what"), m))
                                                                 for m in g.CHAT_CATALOG if m[0] not in names]})
            return 0
        print(f"On this machine ({len(here)}), Ollama at {c.ollama_url()}; offered: "
              + ("every model here" if offered == "auto" else "nothing (chat is off)" if offered == "off"
                 else ", ".join(offered) or "nothing"))
        table([(m["name"], g.chat_level(m["family"]), g.human_size(m["size"]),
                "yes" if offered == "auto" or isinstance(offered, list) and m["name"] in offered else "no")
               for m in sorted(here, key=lambda m: (g.level_order(g.chat_level(m["family"])), m["name"]))],
              ("name", "level", "size", "offered"))
        more = [m for m in g.CHAT_CATALOG if m[0] not in names]
        print(f"\nInstall more ({len(more)}): chat install NAME (any Ollama name works)")
        table([(n, lvl, f"~{gb:.1f} GB", what) for n, lvl, gb, what in more], ("name", "level", "download", "what for"))
        return 0
    if args.action == "offer-all":
        c.set_llm_models("auto")
        print("Chat offers every model on this machine.")
        return 0
    if not args.names:
        raise Failed(f"chat {args.action} NAME...")
    if args.action == "install":
        for name in args.names:
            print(f"Downloading {name}...")
            try:
                c.ollama_pull(name, lambda text: print("  " + text, flush=True))
            except Exception as e:
                raise Failed(f"{name}: {e}")
        print("Downloaded." + ("" if offered == "auto" else " Offer it: chat offer " + " ".join(args.names)))
        return 0
    here = [m["name"] for m in c.ollama_list()]
    if args.action == "remove":
        missing = [n for n in args.names if n not in here]
        if missing:
            raise Failed(f"Not on this machine: {', '.join(missing)}")
        confirm(args, f"Delete {', '.join(args.names)} from this machine? It has to be downloaded again to be used.")
        for name in args.names:
            c.ollama_delete(name)
        if isinstance(offered, list):
            rest = [m for m in offered if m not in args.names]
            if rest:
                c.set_llm_models(rest)
            else:
                print("Chat offers nothing now: chat offer NAME, or stop chat.")
        print("Deleted.")
        return 0
    current = list(here) if offered == "auto" else [] if offered == "off" else list(offered)
    if args.action == "offer":
        missing = [n for n in args.names if n not in here]
        if missing:
            print(f"Not on this machine yet (offered once downloaded): {', '.join(missing)}")
        c.set_llm_models(sorted({*current, *args.names}))
    else:  # unoffer
        rest = [m for m in current if m not in args.names]
        if not rest:
            confirm(args, "No model would be offered: turn chat off for this server?")
            c.set_capability("llm", False)
            print("Chat is off.")
            return 0
        c.set_llm_models(sorted(rest))
    print("Saved: the agent picks it up within a few seconds.")
    return 0


# -- ComfyUI: packs and templates

def cmd_packs(c, args) -> int:
    packs = c.comfy_packs()
    names = {p["name"]: p for p in packs}
    if args.action == "list":
        installed = c.comfy_installed()
        if args.json:
            dump({"comfyui_installed": installed, "packs": [
                {**p, "needs": dict(zip(("cpu", "ram", "gpu"), g.PACK_REQUIREMENTS.get(p["name"], ("", "", ""))))}
                for p in packs]})
            return 0
        if not installed:
            print("ComfyUI is not installed on this machine: scripts/install-comfyui.sh (Windows: .ps1).")
        for key, (title, *_rest) in g.COMFY_PAGES.items():
            if args.page and args.page != key:
                continue
            mine = sorted((p for p in packs if g.comfy_page(p["name"]) == key),
                          key=lambda p: (g.level_order(g.PACK_LEVEL.get(p["name"], "")), p["name"]))
            print(f"{title}")
            rows = []
            for p in mine:
                state = {True: "here", None: "incomplete", False: "-"}[p["installed"]] if installed else "-"
                gb = g.PACK_GB.search(p["what"])
                size = g.human_size(p["size"]) if p["installed"] is not False else (f"~{gb.group(1)} GB" if gb else "")
                what = g.PACK_GB.sub("", p["what"], count=1) + (f". {g.crossover(p['name'])}" if g.crossover(p["name"])
                                                                else "")
                rows.append((p["name"], state, g.PACK_LEVEL.get(p["name"], ""), size,
                             *g.pack_requirements(p["name"]), what))
            table(rows, ("name", "state", "level", "size", "cpu", "ram", "gpu", "what for"))
            borrowed = [f"{n} ({why})" for (n, page), why in g.PACK_CROSSOVER.items() if page == key]
            if borrowed:
                print("  Also uses: " + "; ".join(borrowed))
            print()
        print("Size: what removing frees, or the download. Level: a rough guide, not a benchmark.\n"
              "CPU, RAM, GPU: what a pack needs while it runs; estimates (README.md, Requirements per model).\n"
              "Keep 2 to 4 GB of RAM free on top; ComfyUI itself adds ~3 GB (CPU build) to ~9 GB (GPU build).")
        return 0
    if not args.names:
        raise Failed(f"packs {args.action} NAME...")
    unknown = [n for n in args.names if n not in names]
    if unknown:
        raise Failed(f"No such pack: {', '.join(unknown)} ({', '.join(names)})")
    if args.action == "install":
        if not c.comfy_installed():
            raise Failed("ComfyUI is not installed on this machine: run scripts/install-comfyui.sh (Windows: .ps1) "
                         "first, or install the server again with --images / -Images.")
        needs = [g.PACK_NEEDS[n] for n in args.names if n in g.PACK_NEEDS and names[g.PACK_NEEDS[n]]["installed"]
                 is not True and g.PACK_NEEDS[n] not in args.names]
        if needs:
            print(f"Also needed, add it: {', '.join(needs)}")
        return run(c, c.download_script("comfy", *args.names))
    # remove: one at a time, as in the window
    name = args.names[0]
    pack = names[name]
    if not pack["size"]:
        shared = pack.get("shared")
        raise Failed(f"{name} has nothing of its own on this machine" +
                     (f": what is left ({', '.join(shared)}) is used by another pack, removed with it." if shared else "."))
    users = [o for o, need in g.PACK_NEEDS.items() if need == name and names.get(o, {}).get("installed")]
    templates = pack["what"].rsplit("(", 1)[-1].rstrip(")")
    question = (f"Delete the {name} pack from this machine ({g.human_size(pack['size'])})? Its templates ({templates}) "
                "stop being runnable here; a job running with it now fails.")
    if users:
        question += f" {', '.join(users)} needs it too."
    if g.crossover(name):
        question += f" {g.crossover(name)}."
    confirm(args, question)
    result = c.remove_pack(name)
    print(f"{name}: {len(result['removed'])} file(s) removed, {g.human_size(result['freed'])} freed.")
    for f, used in result["kept"].items():
        print(f"  kept {f}: {', '.join(used)} uses it")
    return 0


def cmd_templates(c, args) -> int:
    caps = c.capabilities()

    def chosen(kind):
        spec = caps.get(kind)
        return "off" if spec is None else (spec if isinstance(spec, dict) else {}).get("templates", "auto")

    if args.action == "list":
        templates = c.templates()
        if args.json:
            dump({"offered": {k: chosen(k) for k in g.COMFY_KINDS},
                  "raw": bool((caps.get("images") or {}).get("raw")) if isinstance(caps.get("images"), dict) else False,
                  "templates": [{**t, "page": g.comfy_page(t["name"], "template")} for t in templates]})
            return 0
        for kind, (title, *_rest) in g.COMFY_PAGES.items():
            pick = chosen(kind)
            print(f"{title}: " + ("not offered (offer " + kind + ")" if pick == "off" else
                                  "every one this ComfyUI can run" if pick == "auto" else ", ".join(pick) or "none")
                  + (", plus raw workflows" if kind == "images" and isinstance(caps.get("images"), dict)
                     and caps["images"].get("raw") else ""))
            table([(t["name"], "-" if pick == "off" else "auto" if pick == "auto" else
                    "yes" if t["name"] in pick else "no",
                    "ComfyUI not answering" if t["runnable"] is None else "yes" if t["runnable"]
                    else f"no: {t['missing']}") for t in templates if g.comfy_page(t["name"], "template") == kind],
                  ("template", "chosen", "runnable here"))
            print()
        return 0
    if args.action == "raw":
        if args.names not in (["on"], ["off"]):
            raise Failed("templates raw on|off (raw workflows go with images)")
        c.set_templates("images", raw_workflows=args.names == ["on"])
    elif args.action == "auto":
        kinds = args.names or [k for k in g.COMFY_KINDS if k in caps]
        unknown = [k for k in kinds if k not in g.COMFY_KINDS]
        if unknown:
            raise Failed(f"templates auto [images|video|music]: not {', '.join(unknown)}")
        for kind in kinds:
            c.set_templates(kind, "auto")
    else:
        if not args.names:
            raise Failed(f"templates {args.action} NAME...")
        templates = c.templates()
        known = {t["name"] for t in templates}
        unknown = [n for n in args.names if n not in known]
        if unknown:
            raise Failed(f"No such template: {', '.join(unknown)} ({', '.join(sorted(known))})")
        for kind in g.COMFY_KINDS:  # each name on its own page; the other pages unchanged
            named = {n for n in args.names if g.comfy_page(n, "template") == kind}
            if not named:
                continue
            current = chosen(kind)
            if current == "auto":  # from 'every template': start from the runnable ones, as the window does
                current = [t["name"] for t in templates if t["runnable"] and g.comfy_page(t["name"], "template") == kind]
            elif current == "off":
                current = []
            new = {"only": named, "add": {*current, *named}, "drop": set(current) - named}[args.action]
            c.set_templates(kind, sorted(new))
    print("Saved: the agent picks it up within a few seconds.")
    return 0


# -- Voices, Whisper, cloned voices

def cmd_voices(c, args) -> int:
    catalog = c.voice_catalog()
    by_name = {v["name"]: v for v in catalog}
    tts = capabilities(c).get("tts") if c.config_path() else None
    chosen = (tts.get("voices", "auto") if isinstance(tts, dict) else "auto") if tts is not None else "off"
    if args.action == "list":
        here = [v for v in catalog if v["installed"]]
        more = [v for v in c.proposed_voices(catalog) if not args.language or v["language"] == args.language]
        if args.json:
            dump({"offered": chosen, "voices": catalog})
            return 0

        def speakers(v):
            if not v["speakers"]:
                return "1"
            pick = chosen.get(v["name"], "all") if isinstance(chosen, dict) else "all"
            return str(len(v["speakers"])) if pick == "all" else f"{len(pick)}/{len(v['speakers'])}"

        print(f"On this machine ({len(here)}), in {c.voices_dir()}" + ("; text to speech is off" if chosen == "off"
                                                                         else ""))
        table([(v["name"], v["language_name"], g.VOICE_LEVEL.get(v["quality"], ""), g.human_size(v["size"])
                if v["size"] else "", speakers(v)) for v in here], ("name", "language", "level", "size", "speakers"))
        shown = more if args.all or args.language else more[:15]
        print(f"\nInstall more ({len(more)}" + (f" in {args.language}" if args.language else "") + "): voices install NAME")
        table([(v["name"], v["language_name"], g.VOICE_LEVEL.get(v["quality"], ""),
                g.human_size(v["size"]) if v["size"] else "", len(v["speakers"]) or 1) for v in shown],
              ("name", "language", "level", "download", "speakers"))
        if len(shown) < len(more):
            print(f"  ... {len(more) - len(shown)} more: --all, or --language fr_FR (languages: "
                  + ", ".join(code for code, _, _ in c.voice_languages(more)[:12]) + ", ...)")
        print("  Left out: voices known as weak or experimental, and those whose licence forbids commercial use."
              "\n  They still install by name, but the hub does not list the latter.")
        return 0
    if not args.names:
        raise Failed(f"voices {args.action} NAME...")
    if args.action == "install":
        for name in args.names:
            if not g.VOICE_NAME.match(name):
                raise Failed(f"Not a Piper voice name: {name} (like fr_FR-siwis-medium)")
        return run_all(c, [c.download_script("voice", name) for name in args.names])
    if args.action == "remove":
        missing = [n for n in args.names if not by_name.get(n, {}).get("installed")]
        if missing:
            raise Failed(f"Not on this machine: {', '.join(missing)}")
        question = f"Delete {', '.join(args.names)} from this machine? This server stops offering it within a minute."
        if c.default_voice() in args.names:
            question += f" {c.default_voice()} is the hub's default voice: jobs naming no voice use it."
        confirm(args, question)
        freed = sum(c.remove_voice(n) for n in args.names)
        print(f"Removed: {g.human_size(freed)} freed.")
        return 0
    # speakers NAME [--only A,B | --all]
    voice = by_name.get(args.names[0])
    if not voice or not voice["installed"]:
        raise Failed(f"{args.names[0]} is not on this machine: download it first.")
    names = list(voice["speakers"])
    if not names:
        print(f"{voice['name']} has a single speaker: nothing to choose.")
        return 0
    if args.only:
        wanted = [s.strip() for s in args.only.split(",") if s.strip()]
        unknown = [s for s in wanted if s not in names]
        if unknown or not wanted:
            raise Failed(f"Speakers of {voice['name']}: {', '.join(names)}")
        c.set_speakers(voice["name"], "all" if set(wanted) == set(names) else [s for s in names if s in wanted])
        print("Saved: the agent picks it up within a few seconds.")
    elif args.all:
        c.set_speakers(voice["name"], "all")
        print("Saved: every speaker offered.")
    else:
        pick = chosen.get(voice["name"], "all") if isinstance(chosen, dict) else "all"
        table([(s, "yes" if pick == "all" or s in pick else "no") for s in names], ("speaker", "offered"))
        print("  Choose: --only NAME,NAME or --all. Hear them: the window, or rhasspy.github.io/piper-samples")
    return 0


def cmd_whisper(c, args) -> int:
    here = {m["name"]: m for m in c.whisper_models()}
    settings = c.whisper_settings()
    if args.action == "list":
        if args.json:
            dump({"settings": settings, "here": list(here.values()), "catalog": [dict(zip(
                ("name", "repo", "level", "gb", "what"), m)) for m in g.WHISPER_CATALOG]})
            return 0
        print(f"On this machine ({len(here)}), in {c.whisper_dir()}. The hub's default: {settings['model']} on the "
              f"{settings['device'].upper()} ({settings['compute']}); it downloads itself on the first job.")
        table([(m["name"], g.whisper_level(m["name"]), g.human_size(m["size"]),
                "default" if m["name"] == settings["model"] else "") for m in here.values()],
              ("name", "level", "size", ""))
        print("\nInstall more")
        table([(n, lvl, f"~{gb:.2f} GB", what) for n, _, lvl, gb, what in g.WHISPER_CATALOG if n not in here],
              ("name", "level", "download", "what for"))
        return 0
    if not args.names:
        raise Failed(f"whisper {args.action} NAME")
    name = args.names[0]
    if args.action == "install":
        try:
            return run(c, c.whisper_download_command(name))
        except (RuntimeError, ValueError) as e:
            raise Failed(str(e))
    if name not in here:
        raise Failed(f"Not on this machine: {name}")
    question = f"Delete Whisper {name} ({g.human_size(here[name]['size'])})?"
    if name == settings["model"]:
        question += " It is the hub's default: the next job downloads it again."
    confirm(args, question)
    print(f"Removed: {g.human_size(c.remove_whisper(name))} freed.")
    return 0


def cmd_clone(c, args) -> int:
    on = "clone" in capabilities(c)
    if args.action == "list":
        voices = c.clone_voices()
        if args.json:
            dump({"offered": on, "voices": [{**v, "path": str(v["path"])} for v in voices]})
            return 0
        print(f"Reference voices ({len(voices)}), in {c.clone_dir()}: " + (
            "offered to the hub" if on else "not offered (offer clone)"))
        table([(v["name"], v["language"] or "any", f"{v['seconds']:.1f} s" if v["seconds"] else "?")
               for v in voices], ("name (clone:<name>)", "language", "length"))
        return 0
    if args.action == "add":
        if len(args.names) != 2:
            raise Failed("clone add FILE NAME [--language fr] --consent")
        if not args.consent:
            raise Failed("Voice cloning needs the person's permission: anyone using the hub could then speak "
                         "with their voice. Add --consent to confirm you have it.")
        language = (args.language or "").strip().lower() or None
        if language and language not in g.CLONE_LANGUAGES:
            raise Failed(f"Chatterbox does not speak {language!r} ({', '.join(g.CLONE_LANGUAGES)})")
        try:
            c.add_clone_voice(Path(args.names[0]), args.names[1], language)
        except (OSError, ValueError) as e:
            raise Failed(str(e))
        print(f"Reference voice clone:{args.names[1]} added" + (" (the agent offers it within a minute)." if on
                                                                  else ". Offer it: offer clone"))
        return 0
    if not args.names:
        raise Failed("clone remove NAME...")
    confirm(args, f"Delete {', '.join(args.names)} from this server?")
    for name in args.names:
        try:
            c.delete_clone_voice(name)
        except ValueError as e:
            raise Failed(str(e))
    print("Deleted.")
    return 0


def cmd_studio(c, args) -> int:
    if args.action not in ("list", "auto") and not args.names:
        raise Failed(f"studio {args.action} " + (
            f"NAME... ({', '.join(g.studio_models.NAMES)})" if args.action in ("install", "remove") else
            f"PACK... ({', '.join(g.STUDIO_PACK_INFO)})"))
    if args.action == "install":
        code = run(c, c.studio_download_command(args.names))
        if code != 0:
            return code
        c.studio_downloaded(args.names)
    elif args.action == "remove":
        here = {m["name"]: m["size"] for m in c.studio_models()}
        for name in args.names:
            if name not in here:
                raise Failed(f"No such studio model: {name} (one of {', '.join(here)})")
            if not here[name]:
                raise Failed(f"Not on this machine: {name}")
        confirm(args, f"Delete {', '.join(args.names)} ({g.human_size(sum(here[n] for n in args.names))})?")
        print(f"Removed: {g.human_size(sum(c.remove_studio_model(n) for n in args.names))} freed.")
    elif args.action == "auto":
        c.set_studio_packs("auto")
        print("Offered: every pack downloaded on this machine.")
    elif args.action != "list":
        c.offer_studio_packs(args.names, args.action == "offer")
        print("The agent picks it up within a few seconds.")
    models, on = c.studio_models(), "studio" in capabilities(c)
    if args.json:
        dump({"offered": on, "models": models})
        return 0
    if not on:
        print("Studio voices are not offered to the hub yet: `offer studio`.")
    table([(m["name"], "yes" if m["offered"] else "no", studio_here(m), m["download"], m["memory"], m["pace"],
            m["languages"]) for m in models],
          ("name", "offered", "here", "download", "memory", "per minute of audio", "languages"))
    return 0


def studio_here(m: dict) -> str:
    return g.human_size(m["size"]) + ("" if m["downloaded"] else ", unfinished") if m["size"] else "-"


def cmd_log(c, args) -> int:
    print(c.agent_log(args.lines))
    return 0


# -- The command line

def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="jarvis_node_cli.py", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--state-dir", help="the agent's folder (default ~/.jarvis-node, or JARVIS_NODE_STATE)")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-y", "--yes", action="store_true", help="no question before removing")
    common.add_argument("--json", action="store_true", help="machine-readable output (lists, status, jobs)")
    sub = p.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name, func, help_text, **kw):
        s = sub.add_parser(name, parents=[common], help=help_text, description=help_text, **kw)
        s.set_defaults(func=func)
        return s

    add("status", cmd_status, "connected or not, hub, versions, what each capability offers")
    add("jobs", cmd_jobs, "the jobs running here and those waiting").add_argument(
        "--watch", action="store_true", help=f"refresh every {g.REFRESH_MS // 1000} s (Ctrl+C stops)")
    add("fleet", cmd_fleet, "the servers connected to the same hub, this one included")
    add("autostart", cmd_autostart, "start with this computer, or stay stopped after a restart until connect"
        ).add_argument("state", nargs="?", choices=["on", "off"], help="leave out: show it")
    add("connect", cmd_connect, "start working for the hub (and at log-on)")
    add("disconnect", cmd_disconnect, "leave the fleet: running jobs finish first")
    s = add("limits", cmd_limits, "what this machine has, and the limits of what the node runs")
    s.add_argument("--cores", help="CPU cores (at most 90 %% of them); none: the most")
    s.add_argument("--ram", help="RAM in GB; none: no limit")
    s.add_argument("--gpu", help="GPU memory in GB; off: no GPU; all: the whole GPU")
    s.add_argument("--rest", help="minutes of rest after each job before the next (a VPS); none or 0: none")
    s = add("drain", cmd_drain, "no new job; leave once the running ones are done (no time limit)")
    s.add_argument("--cancel", action="store_true", help="take jobs again (while it waits)")
    s.add_argument("--wait", action="store_true", help="stay until it has left")
    for name, func, text in (("setup", cmd_setup, "first run: install what is missing, join the hub, connect"),
                             ("join", cmd_join, "join a hub with a join code (capabilities kept)")):
        s = add(name, func, text)
        s.add_argument("code", nargs="?", help="the join code (- : read it from stdin)")
        s.add_argument("--code-file", help="a file holding the join code")
        if name == "setup":
            s.add_argument("--no-chat", action="store_true", help="do not offer chat (Ollama)")
            s.add_argument("--no-tts", action="store_true", help="do not offer text to speech")
            s.add_argument("--no-stt", action="store_true", help="do not offer speech to text")
            s.add_argument("--images", action="store_true", help="also install ComfyUI and SD 1.5")
    s = add("offer", cmd_offer, "offer a capability (chat, images/video/music, tts, stt, clone, studio)")
    s.add_argument("capability")
    s.add_argument("--max", type=int, help="jobs at once")
    s.add_argument("--keep-running", action="store_true", help="a worker kept running (faster first job)")
    s.add_argument("--no-keep-running", action="store_true", help="workers start with the first job")
    add("stop", cmd_stop, "stop offering a capability").add_argument("capability")

    def group(name, func, actions, text):
        s = add(name, func, text)
        s.add_argument("action", choices=actions)
        s.add_argument("names", nargs="*", metavar="NAME")
        return s

    group("chat", cmd_chat, ["list", "install", "remove", "offer", "unoffer", "offer-all"], "chat models (Ollama)")
    group("packs", cmd_packs, ["list", "install", "remove"], "ComfyUI model packs").add_argument(
        "--page", choices=list(g.COMFY_PAGES), help="list: only images, video or music")
    group("templates", cmd_templates, ["list", "auto", "only", "add", "drop", "raw"],
          "ComfyUI templates offered, on their page (images, video, music)")
    s = group("voices", cmd_voices, ["list", "install", "remove", "speakers"], "Piper voices (text to speech)")
    s.add_argument("--language", help="list: only this language (fr_FR, en_US...)")
    s.add_argument("--all", action="store_true", help="list: every voice; speakers: offer every speaker")
    s.add_argument("--only", help="speakers: offer only these, comma-separated")
    group("whisper", cmd_whisper, ["list", "install", "remove"], "Whisper models (speech to text)")
    s = group("clone", cmd_clone, ["list", "add", "remove"], "reference voices (voice cloning)")
    s.add_argument("--language", help="add: the clip's language (fr, en...)")
    s.add_argument("--consent", action="store_true", help="add: you have this person's permission")
    group("studio", cmd_studio, ["list", "install", "remove", "offer", "unoffer", "auto"],
          "studio voices (higher quality, slow): their models, and which packs are offered")
    add("log", cmd_log, "the agent's log").add_argument("-n", "--lines", type=int, default=100)
    return p


def main(argv: list | None = None) -> int:
    args = parser().parse_args(argv)
    c = g.Controller(args.state_dir)
    try:
        return args.func(c, args) or 0
    except Failed as e:
        print(e, file=sys.stderr)
        return 1
    except ValueError as e:  # a setting the configuration refuses: nothing written
        print(f"Not saved: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
