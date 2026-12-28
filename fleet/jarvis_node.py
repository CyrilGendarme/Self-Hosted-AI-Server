#!/usr/bin/env python3
"""
fleet/jarvis_node.py <command> [-c CONFIG]

JARVIS fleet agent: one per AI server (the hub machine included), joining and leaving the fleet at
any time. Adapted from django-celery-batch-runner's workers_fleet_orchestration/agent/fleet_agent.py.

It offers this server's capabilities to the hub and runs their Celery workers on demand:
  - capabilities: llm (Ollama models), comfy (ComfyUI workflow templates; or images, video and music:
    its templates in three, each with settings of its own), tts, stt, clone (voice
    cloning: Chatterbox, heavy: several GB, slow on CPU), studio (higher quality voices,
    slower still: jobs that may take long); each one a
    worker subscribed to one queue per model / template (llm.qwen3_4b-instruct, comfy.qwen21...)
  - "auto": the Ollama models this server has, the templates whose nodes and model files its
    ComfyUI has; an engine down offers nothing (the hub refuses those jobs: 503, not a wait)
  - several servers offering a queue share its jobs (parallel); a model on one server only stays
    there (split)
  - a worker starts when its queues have jobs (after start_delay_s), stops once idle for
    idle_stop_s (never while it runs a job)
  - workers run as Docker containers (the repository's Dockerfile, targets api / audio) when
    Docker works here, else as processes of a virtualenv (requirements/*.lock)
  - from an immutable snapshot of the code (state_dir/code/<version>), and only when it is the
    hub's version; behind the hub: git pull (auto_update)
  - Redis and Postgres (and the S3 storage) reached directly (the hub machine) or through an SSH
    tunnel it keeps up
  - its state in Redis (jarvis:fleet:node:<name>, expiring): GET /api/v1/fleet
No job runs twice: the database lease does it (jarvis/worker.py, jarvis/leases.py).
Standard library only (Python >= 3.11 for TOML configurations; JSON ones: 3.10).

  run         the agent, in the foreground (Ctrl-C leaves the fleet)
  ensure      starts it in the background if it isn't running (cron)
  stop        stops it and its workers (running jobs finish first, up to stop_timeout_s)
  drain       leaves the fleet once its running jobs are done: no new job from now on, no time limit for
              those running, then the agent stops and stays stopped (state_dir/left) until started again;
              --cancel: takes jobs again (while it waits); --wait: until it has left
  status      this server's state, as published
  check       configuration, tunnel, Redis, hub version, engines, what would be offered
  limits      applies [node] cpu_cores, memory_gb, gpu_memory_gb where the agent cannot by itself:
              jarvis.slice (sudo), ComfyUI (--reserve-vram / --cpu, restarted), Ollama (OLLAMA_GPU_OVERHEAD)
  init        a new server: state folder, tunnel key, configuration from an example
  worker-env  (on the hub) the hub's .env reduced to what other servers' workers need
  join-code   (on the hub) a new server's join code: its tunnel key, the hub's host keys, worker env
  join        (on a server) joins the hub of a join code, with the capabilities given
"""

import argparse
import base64
import hashlib
import importlib.util
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

AGENT_DIR = Path(__file__).resolve().parent
DEFAULT_REPOSITORY = AGENT_DIR.parent
NODE_KEY = "jarvis:fleet:node:{name}"
HUB_KEY = "jarvis:fleet:hub"
BUSY_KEY = "jarvis:fleet:busy:{node}"
CAPABILITIES = ("llm", "comfy", "images", "video", "music", "tts", "stt", "clone", "studio")
# Packs of studio voices -> the memory (GB) one needs (jarvis/engines/studio.py PACKS)
STUDIO_PACKS = {"pocket": 3, "qwen": 6, "voxcpm": 12, "ming": 10}
# ComfyUI templates in three, by name: each its own capability (offered, jobs at once, a worker kept
# running), or all of them together as "comfy". A template no prefix matches is an image one.
COMFY_KINDS = {"images": ("txt2img", "img2img", "qwen21"), "video": ("animatediff", "wan22"), "music": ("ace15",)}
COMFY_CAPABILITIES = ("comfy", *COMFY_KINDS)
# Dockerfile targets; process mode: "clone" and "studio" have virtualenvs of their own (their PyTorch differs)
TARGET = {"llm": "api", "comfy": "api", "images": "api", "video": "api", "music": "api", "tts": "audio",
          "stt": "audio", "clone": "clone", "studio": "studio"}
OWN_ENVIRONMENT = ("clone", "studio")  # targets whose lock is complete (api packages included)


def comfy_kind(template: str) -> str:
    """images, video or music: the capability a ComfyUI template belongs to."""
    return next((kind for kind, prefixes in COMFY_KINDS.items() if template.startswith(prefixes)), "images")
SNAPSHOT_ITEMS = ("jarvis", "workflows", "requirements", "Dockerfile")
SNAPSHOT_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "static")
# ComfyUI nodes whose file choices are inputs, not installed models (checked by the job itself)
NOT_MODEL_LOADERS = {"LoadImage", "LoadImageMask", "LoadAudio", "VHS_LoadVideo", "VHS_LoadAudio"}
WINDOWS = os.name == "nt"
# Windows: what a process needs of the environment to start at all (sockets, temp files, the user)
WINDOWS_ENV = ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "USERPROFILE", "USERNAME",
               "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES",
               "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE")
# Windows: packages of the Linux-resolved locks that do not exist there
WINDOWS_SKIP = {"uvloop"}

# What workers of other servers get of the hub's .env: an allow-list (anything added to the .env
# later stays off the workers until listed here). Never: the database owner's password, the
# Redis administration password, API keys.
WORKER_ENV_ALLOWED = {
    "JARVIS_STORAGE_BACKEND", "JARVIS_S3_ENDPOINT_URL", "JARVIS_S3_REGION", "JARVIS_S3_BUCKET",
    "JARVIS_S3_ACCESS_KEY_ID", "JARVIS_S3_SECRET_ACCESS_KEY", "JARVIS_PUBLIC_BASE_URL",
    "JARVIS_OLLAMA_DEFAULT_MODEL", "JARVIS_OLLAMA_TIMEOUT", "JARVIS_OLLAMA_NUM_THREAD",
    "JARVIS_COMFYUI_TIMEOUT", "JARVIS_COMFYUI_POLL_INTERVAL", "JARVIS_COMFYUI_DEFAULT_CHECKPOINT",
    "JARVIS_WHISPER_MODEL", "JARVIS_WHISPER_REVISION", "JARVIS_WHISPER_DEVICE", "JARVIS_WHISPER_COMPUTE_TYPE",
    "JARVIS_PIPER_DEFAULT_VOICE", "JARVIS_HEARTBEAT_S", "JARVIS_LEASE_TIMEOUT_S", "JARVIS_MAX_ATTEMPTS",
    "JARVIS_MAX_UPLOAD_BYTES",
}


def log(message: str) -> None:
    print(f"{datetime.now().isoformat(timespec='seconds')} {message}", flush=True)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def age_s(iso: str) -> float:
    return time.time() - datetime.fromisoformat(iso).timestamp()


def files_hash(*paths: Path) -> str:
    digest = hashlib.sha256()
    for path in paths:
        if path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


def studio_packs(config, wanted) -> tuple[list[str], str]:
    """(the packs of studio voices offered, why others are not): only those the machine's memory, or the
    node's limit of it, can hold. wanted: "auto" (those downloaded here) or a list (one not downloaded
    comes with its first job)."""
    import studio_models

    if wanted == "auto":
        wanted = studio_models.packs_here(config.models_dir / "studio")
        if not wanted:
            return [], "no model downloaded yet (Studio voices page of the window, or `studio install`)"
    limit = node_limits(config)["memory"]
    room = min(x for x in (memory_total(), limit) if x) if (memory_total() or limit) else 0
    offer, small = [], []
    for pack in wanted:
        (offer if not room or room >= STUDIO_PACKS[pack] * 1e9 else small).append(pack)
    note = ", ".join(f"{p} needs {STUDIO_PACKS[p]} GB" for p in small)
    return offer, f"not enough memory ({room / 1e9:.0f} GB): {note}" if small else ""


def slug(name: str) -> str:
    """As jarvis/fleet.py: a model or template name as a queue name."""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


def read_env_file(path: Path) -> dict:
    """KEY=VALUE lines: comments, blank lines, quotes, `export` handled."""
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].strip()
        values[key] = value
    return values


def with_netloc(url: str, host: str, port: int | str, user: str | None = None, password: str | None = None) -> str:
    """The URL with another host:port (and credentials when given)."""
    parts = urlsplit(url)
    user = parts.username if user is None else user
    password = parts.password if password is None else password
    auth = ""
    if user or password:
        auth = quote(user or "", safe="") + (":" + quote(password, safe="") if password else "") + "@"
    return urlunsplit((parts.scheme, f"{auth}{host}:{port}", parts.path, parts.query, parts.fragment))


def presigned_storage(env: dict) -> dict:
    """The env of a server of another machine: S3 through URLs the hub signs for each job, no key."""
    if env.get("JARVIS_STORAGE_BACKEND") != "s3":
        return env
    env = {k: v for k, v in env.items() if k not in ("JARVIS_S3_ACCESS_KEY_ID", "JARVIS_S3_SECRET_ACCESS_KEY")}
    env["JARVIS_STORAGE_BACKEND"] = "presigned"
    return env


def worker_env_from_hub(hub_env: dict, presigned: bool = False) -> tuple[dict, list, list]:
    """
    (env, dropped keys, warnings) of the fleet's workers from the hub's .env: allowed keys, the
    database and Redis as the workers' restricted users when set up (JARVIS_DB_WORKER_PASSWORD:
    scripts/create-worker-db-role.sql; JARVIS_REDIS_WORKER_PASSWORD: compose.fleet.yaml).
    Hosts are the hub's compose services; a tunnel's agent rewrites them. presigned: for the
    servers of other machines, without the S3 key (presigned_storage).
    """
    env = {k: v for k, v in hub_env.items() if k in WORKER_ENV_ALLOWED}
    dropped = sorted(k for k in hub_env if k not in WORKER_ENV_ALLOWED)
    warnings = []
    db = hub_env.get("JARVIS_DATABASE_URL") or "postgresql+psycopg://jarvis:@db:5432/jarvis"
    if hub_env.get("JARVIS_DB_WORKER_PASSWORD"):
        db = with_netloc(db, urlsplit(db).hostname or "db", urlsplit(db).port or 5432,
                         "jarvis_worker", hub_env["JARVIS_DB_WORKER_PASSWORD"])
    else:
        warnings.append("JARVIS_DB_WORKER_PASSWORD not set: workers get the database owner's credentials "
                        "(scripts/create-worker-db-role.sql sets up a restricted role)")
    env["JARVIS_DATABASE_URL"] = db
    redis_url = hub_env.get("JARVIS_FLEET_REDIS_URL") or "redis://redis:6379/0"
    if hub_env.get("JARVIS_REDIS_WORKER_PASSWORD"):
        redis_url = with_netloc(redis_url, urlsplit(redis_url).hostname or "redis", urlsplit(redis_url).port or 6379,
                                "worker", hub_env["JARVIS_REDIS_WORKER_PASSWORD"])
    elif hub_env.get("JARVIS_REDIS_PASSWORD"):
        redis_url = with_netloc(redis_url, urlsplit(redis_url).hostname or "redis", urlsplit(redis_url).port or 6379,
                                "", hub_env["JARVIS_REDIS_PASSWORD"])
        warnings.append("JARVIS_REDIS_WORKER_PASSWORD not set: workers get Redis' administration password")
    env["JARVIS_REDIS_URL"] = redis_url
    if env.get("JARVIS_STORAGE_BACKEND", "local") != "s3":
        warnings.append("storage is local: only workers on the hub machine can write the jobs' files "
                        "(other servers need JARVIS_STORAGE_BACKEND=s3, docs/reference.md 'Fleet')")
    env["JARVIS_FLEET"] = "true"
    if presigned:
        env = presigned_storage(env)
    return env, dropped, warnings


# region Configuration


class Unit:
    """One capability's worker: its queues are found again every detection (models pulled...)."""

    def __init__(self, capability: str, spec: dict, machine_delay: float):
        self.capability = self.label = capability
        self.target = TARGET[capability]
        self.max = int(spec["max"])
        self.min = int(spec["min"])
        self.always_on = bool(spec["always_on"])
        self.start_delay_s = float(spec.get("start_delay_s", machine_delay))
        self.spec = spec
        self.queues: list[str] = []
        self.offer: list[str] = []  # the models / templates behind the queues
        self.note = ""              # why something is not offered

    def node(self, machine: str, tag: str) -> str:
        return f"{self.label}-{tag}@{machine}"


class Config:
    def __init__(self, path: Path):
        with open(path, "rb") as f:
            if path.suffix == ".json":
                raw = json.load(f)
            else:
                try:
                    import tomllib
                except ModuleNotFoundError:
                    raise SystemExit(f"{path}: TOML needs Python 3.11+; use a .json configuration")
                raw = tomllib.load(f)
        node = raw.get("node", {})
        self.path = path
        self.name = node.get("name") or socket.gethostname().split(".")[0]
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", self.name):
            raise ValueError(f"node.name {self.name!r}: letters, digits, '.', '_', '-' only")
        self.mode = node.get("mode", "auto")
        if self.mode not in ("auto", "docker", "process"):
            raise ValueError("node.mode: auto, docker or process")
        self.repository = Path(os.path.expanduser(node.get("repository") or DEFAULT_REPOSITORY))
        self.state_dir = Path(os.path.expanduser(node.get("state_dir", "~/.jarvis-node")))
        self.hub_env = Path(os.path.expanduser(node.get("hub_env") or self.state_dir / "worker.env"))
        # "worker": the output of `worker-env` (other servers); "hub": the hub's own .env (hub machine)
        self.hub_env_kind = node.get("hub_env_kind", "worker")
        if self.hub_env_kind not in ("worker", "hub"):
            raise ValueError("node.hub_env_kind: worker or hub")
        self.models_dir = Path(os.path.expanduser(node.get("models_dir") or self.repository / "models"))
        self.check_interval_s = float(node.get("check_interval_s", 10))
        self.cpu_percent = node.get("cpu_percent")   # under 90 to give AI work less; never above 90
        # Limits of everything the node runs (the window's Limits): cores (never past 90 % of them), RAM in GB,
        # GPU memory in GB (0: no GPU). Absent: 90 % of the cores, no RAM limit, the whole GPU.
        self.cpu_cores = check_limit(node, "cpu_cores", 0.1)
        self.memory_gb = check_limit(node, "memory_gb", 0.5)
        self.gpu_memory_gb = check_limit(node, "gpu_memory_gb", 0.0)
        # A rest after each job before the next (a VPS on shared hardware: no CPU at 100 % for hours)
        self.rest_between_jobs_s = check_limit(node, "rest_between_jobs_s", 0.0) or 0.0
        self.detect_interval_s = float(node.get("detect_interval_s", 60))
        self.idle_stop_s = float(node.get("idle_stop_s", 600))
        self.stop_timeout_s = float(node.get("stop_timeout_s", 1800))
        self.start_delay_s = float(node.get("start_delay_s", 0))
        self.auto_update = bool(node.get("auto_update", False))
        self.prebuild = bool(node.get("prebuild", False))
        self.keep_snapshots = int(node.get("keep_snapshots", 3))
        self.log_max_mb = float(node.get("log_max_mb", 20))

        engines = raw.get("engines", {})
        # As the agent reaches them; *_worker_url: as the workers do, when it differs (an engine
        # on a compose network: http://ollama:11434). Default: the same, 127.0.0.1 seen from Docker.
        self.ollama_url = engines.get("ollama_url", "http://127.0.0.1:11434").rstrip("/")
        self.comfyui_url = engines.get("comfyui_url", "http://127.0.0.1:8188").rstrip("/")
        self.ollama_worker_url = engines.get("ollama_worker_url")
        self.comfyui_worker_url = engines.get("comfyui_worker_url")

        self.capabilities = {}
        for capability, spec in (raw.get("capabilities") or {}).items():
            if capability not in CAPABILITIES:
                raise ValueError(f"capabilities.{capability}: one of {', '.join(CAPABILITIES)}")
            spec = {"max": spec} if isinstance(spec, int) else dict(spec)
            spec.setdefault("max", 1)
            spec.setdefault("min", 1)
            spec.setdefault("always_on", False)
            if not 0 <= int(spec["min"]) <= int(spec["max"]) or int(spec["max"]) < 1:
                raise ValueError(f"capabilities.{capability}: 0 <= min <= max, max >= 1")
            if capability == "llm":
                spec.setdefault("models", "auto")
            if capability in COMFY_CAPABILITIES:
                spec.setdefault("templates", "auto")
                spec.setdefault("raw", False)
            for key in ("models", "templates", "packs"):
                value = spec.get(key)
                if value is not None and value != "auto" and not (
                        isinstance(value, list) and all(isinstance(v, str) for v in value)):
                    raise ValueError(f"capabilities.{capability}.{key}: \"auto\" or a list of names")
            if capability == "studio":
                spec.setdefault("packs", "auto")
                unknown = [] if spec["packs"] == "auto" else [p for p in spec["packs"] if p not in STUDIO_PACKS]
                if unknown:
                    raise ValueError(f"capabilities.studio.packs: {', '.join(unknown)}: not among "
                                     f"{', '.join(STUDIO_PACKS)}")
            if capability == "tts":
                spec["voices"] = check_tts_voices(spec.get("voices", "auto"))
            self.capabilities[capability] = spec
        if not self.capabilities:
            raise ValueError("No [capabilities]: what this server offers (llm, comfy, tts, stt, clone, studio)")
        if "comfy" in self.capabilities and set(COMFY_KINDS) & set(self.capabilities):
            raise ValueError("capabilities: comfy (every ComfyUI template) or images / video / music, not both")
        for kind in COMFY_KINDS:
            templates = (self.capabilities.get(kind) or {}).get("templates")
            other = [t for t in templates if comfy_kind(t) != kind] if isinstance(templates, list) else []
            if other:
                raise ValueError(f"capabilities.{kind}.templates: not {kind} templates: {', '.join(other)}")

        self.connection = raw.get("connection", {})
        self.tunnel = raw.get("tunnel") or None
        if self.tunnel:
            for key in ("target", "key", "redis_port", "postgres_port"):
                if not self.tunnel.get(key):
                    raise ValueError(f"tunnel.{key} missing")
            self.tunnel["key"] = os.path.expanduser(self.tunnel["key"])
            self.tunnel.setdefault("known_hosts", str(self.state_dir / "known_hosts"))
            self.tunnel["known_hosts"] = os.path.expanduser(self.tunnel["known_hosts"])
            self.tunnel.setdefault("remote_redis", "127.0.0.1:16379")
            self.tunnel.setdefault("remote_postgres", "127.0.0.1:15432")
            self.tunnel.setdefault("remote_s3", "127.0.0.1:3900")
        self.env = {k: str(v) for k, v in (raw.get("env") or {}).items()}
        self.docker = raw.get("docker", {})
        self.process = raw.get("process", {})

    def units(self) -> dict:
        return {c: Unit(c, spec, self.start_delay_s) for c, spec in self.capabilities.items()}


# endregion

# region Redis (minimal RESP client)


class Redis:
    def __init__(self, host: str, port: int, password: str = "", db: int = 0, timeout: float = 5,
                 username: str = ""):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.file = self.sock.makefile("rb")
        if password:
            self.call("AUTH", *([username] if username else []), password)
        if db:
            self.call("SELECT", str(db))

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def call(self, *args):
        payload = [f"*{len(args)}\r\n".encode()]
        for arg in args:
            data = arg if isinstance(arg, bytes) else str(arg).encode()
            payload.append(b"$%d\r\n%s\r\n" % (len(data), data))
        self.sock.sendall(b"".join(payload))
        return self._read()

    def _read(self):
        line = self.file.readline()
        if not line:
            raise ConnectionError("Redis closed the connection")
        kind, rest = line[:1], line[1:-2]
        if kind == b"+":
            return rest.decode()
        if kind == b"-":
            raise RuntimeError(f"Redis: {rest.decode()}")
        if kind == b":":
            return int(rest)
        if kind == b"$":
            size = int(rest)
            if size < 0:
                return None
            return self.file.read(size + 2)[:-2].decode()
        if kind == b"*":
            size = int(rest)
            return None if size < 0 else [self._read() for _ in range(size)]
        raise RuntimeError(f"Redis: unexpected reply {line!r}")

    def busy(self, node: str) -> int:
        """How many jobs the worker `node` runs (its heartbeats, jarvis/worker.py)."""
        return len(self.busy_jobs(node))

    def busy_jobs(self, node: str) -> list[str]:
        """The ids of the jobs the worker `node` runs, expired heartbeats dropped."""
        key = BUSY_KEY.format(node=node)
        self.call("ZREMRANGEBYSCORE", key, "-inf", f"{time.time():.3f}")
        return list(self.call("ZRANGE", key, "0", "-1") or [])


def redis_from_url(url: str, host: str | None = None, port: int | None = None) -> Redis:
    parts = urlsplit(url)
    db = int((parts.path or "/0").lstrip("/") or 0)
    return Redis(host or parts.hostname or "127.0.0.1", int(port or parts.port or 6379),
                 password=parts.password or "", db=db, username=parts.username or "")


# endregion

# region Engines: what this server can offer


def http_json(url: str, timeout: float = 10):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode())


def check_tts_voices(value):
    """capabilities.tts.voices: "auto" (every installed Piper voice, every speaker) or
    {model: "all" | [speaker names]}: a multi-speaker model offers only those speakers; a model
    absent from it offers all of them."""
    if value == "auto":
        return value
    if not isinstance(value, dict):
        raise ValueError('capabilities.tts.voices: "auto" or {voice = "all" or a list of speaker names}')
    for model, speakers in value.items():
        if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9_.\-]+", model):
            raise ValueError(f"capabilities.tts.voices: {model!r} is not a voice name")
        if speakers != "all" and not (isinstance(speakers, list) and all(isinstance(x, str) for x in speakers)):
            raise ValueError(f'capabilities.tts.voices.{model}: "all" or a list of speaker names')
    return value


def piper_voices(folder: Path, wanted="auto") -> tuple[list[dict], str]:
    """The Piper voices this server offers: one per model, or one per speaker of a multi-speaker model
    (<model>#<speaker>, as the API names them), restricted by capabilities.tts.voices; and a note."""
    out, notes = [], []
    restricted = wanted if isinstance(wanted, dict) else {}
    for model in sorted(p.name[:-5] for p in folder.glob("*.onnx")) if folder.is_dir() else []:
        try:
            cfg = json.loads((folder / f"{model}.onnx.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # no config: the engine cannot load it either
        code = (cfg.get("language") or {}).get("code") or model.split("-", 1)[0]
        quality = model.rsplit("-", 1)[-1]
        base = {"engine": "piper", "language": code.replace("_", "-"), "quality": quality}
        speakers = cfg.get("speaker_id_map") or {}
        if cfg.get("num_speakers", 1) > 1 and speakers:
            chosen = restricted.get(model, "all")
            names = sorted(speakers, key=speakers.get)
            if chosen != "all":
                missing = [x for x in chosen if x not in speakers]
                if missing:
                    notes.append(f"{model} has no speaker {', '.join(missing[:3])}")
                names = [x for x in names if x in chosen]
            out += [{"id": f"{model}#{x}", "model": model, "speaker": x, "speaker_id": speakers[x], **base}
                    for x in names]
        else:
            out.append({"id": model, **base})
    absent = [m for m in restricted if not (folder / f"{m}.onnx").exists()]
    if absent:
        notes.append(f"not installed here: {', '.join(absent)}")
    return out, "; ".join(notes)


def clone_voices(folder: Path) -> list[dict]:
    """The reference voices kept on this server for voice cloning: <name>.wav (+ <name>.json with its
    language), offered as clone:<name> (what jarvis/engines/chatterbox.py local_voices finds)."""
    out = []
    for path in sorted(folder.glob("*.wav")) if folder.is_dir() else []:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", path.stem):
            continue
        language = None
        try:
            language = json.loads(path.with_suffix(".json").read_text(encoding="utf-8")).get("language")
        except (OSError, ValueError, AttributeError):
            pass
        out.append({"id": f"clone:{path.stem}", "name": path.stem, "engine": "chatterbox", "language": language})
    return out


def ollama_models(url: str) -> list[str]:
    """The models this server's Ollama has (raises when it does not answer)."""
    return sorted(m["name"] for m in http_json(f"{url}/api/tags").get("models", []))


def combo_options(spec) -> list | None:
    """The choices of a ComfyUI combo input ([[...], {...}] or ["COMBO", {"options": [...]}]), else None."""
    if isinstance(spec, list) and spec:
        if isinstance(spec[0], list):
            return spec[0]
        if spec[0] == "COMBO" and len(spec) > 1 and isinstance(spec[1], dict):
            return spec[1].get("options") or []
    return None


def load_templates(root: Path) -> dict:
    """{name: workflow}: jarvis/workflows, then workflows/ (same name: the user's one wins)."""
    found = {}
    for folder in (root / "jarvis" / "workflows", root / "workflows"):
        for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
            try:
                found[path.stem] = json.loads(path.read_text(encoding="utf-8"))  # Windows: not the ANSI page
            except (OSError, ValueError):
                pass
    return found


def template_missing(template: dict, object_info: dict) -> list[str]:
    """What this ComfyUI lacks to run the template: node types, model files. Empty: runnable."""
    defaults = (template.get("meta") or {}).get("defaults") or {}
    missing = []
    nodes = template["workflow"] if isinstance(template.get("workflow"), dict) else template  # a template file, or its nodes
    for node_id, node in nodes.items():
        if node_id == "meta" or not isinstance(node, dict) or "class_type" not in node:
            continue
        cls = node["class_type"]
        info = object_info.get(cls)
        if info is None:
            missing.append(f"node {cls}")
            continue
        if cls in NOT_MODEL_LOADERS:
            continue
        specs = {**(info.get("input", {}).get("required") or {}), **(info.get("input", {}).get("optional") or {})}
        for name, value in (node.get("inputs") or {}).items():
            options = combo_options(specs.get(name))
            if options is None or not isinstance(value, str):
                continue
            m = re.fullmatch(r"\{\{(\w+)\}\}", value)
            if m:
                value = defaults.get(m.group(1))
                if not isinstance(value, str):
                    # no default here: the request or the hub's settings name it, among the files there are
                    if not options:
                        missing.append(f"{cls}.{name} (no file installed)")
                    continue
            if value not in options:
                missing.append(f"{cls}.{name} {value}")
    return missing


def comfy_templates(url: str, root: Path) -> tuple[list[str], dict]:
    """(templates this ComfyUI can run, {template: what it lacks}); raises when it does not answer."""
    object_info = http_json(f"{url}/object_info", timeout=60)
    ok, lacking = [], {}
    for name, template in load_templates(root).items():
        missing = template_missing(template, object_info)
        if missing:
            lacking[name] = missing
        else:
            ok.append(name)
    return ok, lacking


def comfy_device(url: str) -> str | None:
    try:
        devices = http_json(f"{url}/system_stats", timeout=5).get("devices") or []
        return devices[0].get("name") if devices else None
    except Exception:
        return None


# endregion

# region Processes


_cmdlines: dict = {}


def _win_process(pid: int):
    """Windows: (alive, creation time) of a process, without touching it (os.kill(pid, 0) there
    terminates it)."""
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False, 0
    try:
        code, times = wintypes.DWORD(), [wintypes.FILETIME() for _ in range(4)]
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
            return False, 0
        kernel32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times))
        return True, (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    finally:
        kernel32.CloseHandle(handle)


def _win_cmdline(pid: int) -> str:
    alive, created = _win_process(pid)
    if not alive:
        return ""
    if (pid, created) not in _cmdlines:   # a PID reused by another process: another creation time
        out = run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                   f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"], 60)
        _cmdlines[(pid, created)] = out.stdout
    return _cmdlines[(pid, created)]


def pid_alive(pid: int, marker: str) -> bool:
    if not pid or pid < 0:
        return False
    if WINDOWS:
        return marker in _win_cmdline(pid)
    try:
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    cmdline = Path(f"/proc/{pid}/cmdline")
    if cmdline.exists():
        # Just started, a process has an empty command line for an instant: taken for a dead one,
        # its worker was forgotten while it ran, and another started next to it
        for _ in range(100):
            try:
                command = cmdline.read_bytes()
                state = Path(f"/proc/{pid}/stat").read_text(errors="replace").rpartition(")")[2].split()[0]
            except OSError:   # Ended meanwhile
                return False
            if command or state in "ZX":   # Z: ended, its parent hasn't read its result yet
                break
            time.sleep(0.01)
        return marker in command.replace(b"\0", b" ").decode(errors="replace")
    out = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
    return marker in out.stdout


NODE_UNIT = Path("/etc/systemd/system/jarvis-node.service")


def node_service_for(config_path: Path) -> bool:
    """The agent of this configuration runs as the system service in the CPU ceiling
    (scripts/fleet-worker.sh limit-cpu): systemd starts it, not cron."""
    try:
        return not WINDOWS and f"-c {config_path}" in NODE_UNIT.read_text()
    except OSError:
        return False


def jarvis_slice() -> str | None:
    """The systemd slice with JARVIS's CPU ceiling (scripts/lib.sh: jarvis_slice_install), when it exists."""
    if WINDOWS or not Path("/etc/systemd/system/jarvis.slice").exists():
        return None
    return "jarvis.slice"


# region CPU ceiling: never more than CPU_CEILING_MAX % of the machine, on every system
CPU_CEILING_MAX = 90
_CPU_JOB = None   # Windows: the job object holding the agent, its workers and its engines


def check_limit(node: dict, key: str, least: float):
    value = node.get(key)
    if value in (None, ""):
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < least:
        raise ValueError(f"node.{key}: a number, at least {least:g}")
    return float(value)


def cpu_percent(config=None) -> int:
    """The share of the whole CPU JARVIS may use: JARVIS_CPU_PERCENT, else [node] cpu_cores (as a share of
    the cores), else [node] cpu_percent, else 90; never above 90 (a lower value is kept)."""
    raw = os.getenv("JARVIS_CPU_PERCENT")
    cores = getattr(config, "cpu_cores", None) if config else None
    if not raw and cores:
        raw = cores * 100 / (os.cpu_count() or 1)
    raw = raw or (getattr(config, "cpu_percent", None) if config else None)
    try:
        value = int(float(raw)) if raw not in (None, "") else CPU_CEILING_MAX
    except (TypeError, ValueError):
        value = CPU_CEILING_MAX
    return max(1, min(CPU_CEILING_MAX, value))


def cpu_threads(percent: int) -> int:
    """Threads that keep busy cores under the ceiling: each runs on at most one core."""
    return max(1, (os.cpu_count() or 1) * percent // 100)


def physical_cores() -> int:
    """Ollama's own default thread count (one per physical core); the logical count when unknown."""
    logical = os.cpu_count() or 1
    try:
        if sys.platform.startswith("linux"):
            cores, ids = set(), {}
            for line in Path("/proc/cpuinfo").read_text().splitlines() + [""]:
                key, _, value = line.partition(":")
                if key.strip() in ("physical id", "core id"):
                    ids[key.strip()] = value.strip()
                elif not line.strip() and "core id" in ids:
                    cores.add((ids.get("physical id"), ids["core id"]))
                    ids = {}
            return len(cores) or logical
        if sys.platform == "darwin":
            return int(run(["sysctl", "-n", "hw.physicalcpu"], 10).stdout.strip()) or logical
        if WINDOWS:
            out = run(["powershell", "-NoProfile", "-Command",
                       "(Get-CimInstance Win32_Processor | Measure-Object NumberOfCores -Sum).Sum"], 60).stdout
            return int(out.strip()) or logical
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return logical


def size_bytes(value) -> int:
    """4g, 512m, 2048 (bytes) as Docker writes them."""
    text = str(value).strip().lower()
    units = {"k": 1024, "m": 1024 ** 2, "g": 1024 ** 3, "t": 1024 ** 4}
    if text and text[-1] == "b":
        text = text[:-1]
    if text and text[-1] in units:
        return int(float(text[:-1]) * units[text[-1]])
    return int(float(text or 0))


def max_cores() -> float:
    """The most cores the node may be given: 90 % of them."""
    return round((os.cpu_count() or 1) * CPU_CEILING_MAX / 100, 1)


def memory_total() -> int:
    """This machine's RAM in bytes (0: unknown)."""
    try:
        if sys.platform.startswith("linux"):
            for line in Path("/proc/meminfo").read_text().splitlines():
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) * 1024
        if sys.platform == "darwin":
            return int(run(["sysctl", "-n", "hw.memsize"], 10).stdout.strip())
        if WINDOWS:
            import ctypes

            class Status(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

            status = Status(dwLength=ctypes.sizeof(Status))
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
            return int(status.ullTotalPhys)
    except (OSError, ValueError, subprocess.SubprocessError, AttributeError):
        pass
    return 0


def gpus(comfyui_url: str | None = None) -> list[dict]:
    """This machine's GPUs: [{name, memory (bytes, 0: unknown), shared (uses the system RAM)}]. NVIDIA from
    nvidia-smi; else what ComfyUI reports (Intel, AMD); else the adapters' names (Linux lspci, Windows)."""
    found = []
    if shutil.which("nvidia-smi"):
        try:
            out = run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"], 20).stdout
            for line in out.splitlines():
                name, _, mib = line.rpartition(",")
                if name.strip():
                    found.append({"name": name.strip(), "memory": int(float(mib)) * 1024 * 1024, "shared": False})
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    if found:
        return found
    if comfyui_url:
        try:
            for device in http_json(f"{comfyui_url}/system_stats", timeout=5).get("devices") or []:
                if device.get("type") not in (None, "cpu"):
                    name = re.sub(r"^\w+:\d+\s*", "", str(device.get("name") or "")) or str(device.get("type"))
                    total = int(device.get("vram_total") or 0)
                    found.append({"name": name, "memory": total,
                                  "shared": device.get("type") in ("xpu", "mps") or total >= memory_total() * 0.8})
        except Exception:
            pass
    if found:
        return found
    try:
        if sys.platform.startswith("linux") and shutil.which("lspci"):
            for line in run(["lspci"], 10).stdout.splitlines():
                if re.search(r"VGA|3D controller|Display controller", line):
                    found.append({"name": line.split(": ", 1)[-1], "memory": 0, "shared": False})
        elif WINDOWS:
            out = run(["powershell", "-NoProfile", "-Command",
                       "(Get-CimInstance Win32_VideoController).Name"], 60).stdout
            found += [{"name": n.strip(), "memory": 0, "shared": False} for n in out.splitlines() if n.strip()]
    except (OSError, subprocess.SubprocessError):
        pass
    return found


def machine(comfyui_url: str | None = None) -> dict:
    """What this machine has (the window's Limits show it beside each setting)."""
    return {"cores": os.cpu_count() or 1, "physical_cores": physical_cores(), "max_cores": max_cores(),
            "memory": memory_total(), "gpus": gpus(comfyui_url)}


def node_limits(config) -> dict:
    """The limits as applied: CPU share, RAM bytes (None: none), GPU memory bytes (None: all, 0: no GPU)."""
    memory = getattr(config, "memory_gb", None)
    gpu = getattr(config, "gpu_memory_gb", None)
    return {"percent": cpu_percent(config), "memory": int(memory * 1024 ** 3) if memory else None,
            "gpu_memory": None if gpu is None else int(gpu * 1024 ** 3)}


def own_cgroup_percent() -> int | None:
    """Linux cgroup v2: the CPU share this process's group (or a parent of it) is held to."""
    try:
        group = Path("/proc/self/cgroup").read_text().strip().split("::", 1)[1]
    except (OSError, IndexError):
        return None
    shares = []
    path = Path("/sys/fs/cgroup" + group)
    while str(path).startswith("/sys/fs/cgroup") and path != Path("/sys/fs/cgroup"):
        try:
            quota, period = (path / "cpu.max").read_text().split()
            if quota != "max":
                shares.append(int(quota) / int(period) * 100 / (os.cpu_count() or 1))
        except (OSError, ValueError):
            pass
        path = path.parent
    return round(min(shares)) if shares else None


def user_systemd_env() -> dict | None:
    """The environment that reaches this user's systemd (cron leaves it out), when there is one."""
    if WINDOWS or not shutil.which("systemd-run"):
        return None
    env = dict(os.environ)
    runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    if not Path(runtime, "bus").exists():
        return None
    env.setdefault("XDG_RUNTIME_DIR", runtime)
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime}/bus")
    return env


def scope_command(percent: int, argv: list, memory: int | None = None) -> list:
    quota = percent * (os.cpu_count() or 1)
    limits = ["-p", f"CPUQuota={quota}%"] + (["-p", f"MemoryMax={memory}"] if memory else [])
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect", *limits, *argv]


def in_jarvis_slice() -> bool:
    try:
        return "/jarvis.slice/" in Path("/proc/self/cgroup").read_text()
    except OSError:
        return False


def own_cgroup_memory() -> int | None:
    """Linux cgroup v2: the smallest memory.max of this process's group and its parents (None: none)."""
    try:
        group = Path("/proc/self/cgroup").read_text().strip().split("::", 1)[1]
    except (OSError, IndexError):
        return None
    found, path = [], Path("/sys/fs/cgroup" + group)
    while str(path).startswith("/sys/fs/cgroup") and path != Path("/sys/fs/cgroup"):
        try:
            value = (path / "memory.max").read_text().strip()
            if value != "max":
                found.append(int(value))
        except (OSError, ValueError):
            pass
        path = path.parent
    return min(found) if found else None


def windows_job(percent: int, memory: int | None = None):
    """A named job object with a hard CPU cap (JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP); the same one for
    every agent of this user, so a reloaded agent and its older workers share one ceiling."""
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    job = k.CreateJobObjectW(None, "Local\\JARVIS-fleet-node-cpu")
    if not job:
        raise OSError(f"CreateJobObject failed ({ctypes.get_last_error()})")

    class CpuRate(ctypes.Structure):
        _fields_ = [("ControlFlags", wintypes.DWORD), ("CpuRate", wintypes.DWORD)]

    rate = CpuRate(0x1 | 0x4, percent * 100)   # ENABLE | HARD_CAP; in 1/100 % of the whole machine
    if not k.SetInformationJobObject(job, 15, ctypes.byref(rate), ctypes.sizeof(rate)):  # CpuRateControl
        raise OSError(f"CPU rate of the job refused ({ctypes.get_last_error()})")

    class Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    limits = Extended()
    if memory:   # JOB_OBJECT_LIMIT_JOB_MEMORY: all its processes together
        limits.BasicLimitInformation.LimitFlags = 0x200
        limits.JobMemoryLimit = memory
    if not k.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):  # ExtendedLimit
        raise OSError(f"memory limit of the job refused ({ctypes.get_last_error()})")
    return job


def windows_into_job(job, pid: int | None = None) -> bool:
    """Puts a process (None: this one) in the job; its children started afterwards are in it too."""
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.GetCurrentProcess.restype = wintypes.HANDLE
    k.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    handle = k.GetCurrentProcess() if pid is None else k.OpenProcess(0x0100 | 0x0001 | 0x1000, False, pid)
    if not handle:
        return False
    try:
        inside = wintypes.BOOL()
        if k.IsProcessInJob(handle, job, ctypes.byref(inside)) and inside.value:
            return True
        return bool(k.AssignProcessToJobObject(job, handle))
    finally:
        if pid is not None:
            k.CloseHandle(handle)


def windows_listeners(ports: set) -> set:
    """Pids listening on these local TCP ports (Ollama, ComfyUI started outside the agent)."""
    found = set()
    for line in run(["netstat", "-ano", "-p", "TCP"], 30).stdout.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[3].upper() == "LISTENING" and parts[1].rsplit(":", 1)[-1] in {str(p) for p in ports}:
            found.add(int(parts[4]))
    return found


def apply_cpu_ceiling(config) -> dict:
    """Puts this agent (and so every worker and tunnel it starts) under the ceiling, the hardest way this
    system allows; Linux may re-execute it inside a systemd scope (same pid). What it got, for the status."""
    global _CPU_JOB
    limits = node_limits(config)
    percent, memory = limits["percent"], limits["memory"]
    info = {"percent": percent, "cores": os.cpu_count() or 1, "threads": cpu_threads(percent),
            "hard": False, "how": "", "memory": memory, "memory_hard": memory is None}
    if WINDOWS:
        try:
            job = windows_job(percent, memory)
            if windows_into_job(job):
                _CPU_JOB = job
                info.update(hard=True, memory_hard=True,
                            how="Windows job object (agent, workers, Ollama and ComfyUI)")
                return info
            info["how"] = "Windows job refused for this process"
        except OSError as e:
            info["how"] = f"Windows job not available ({e})"
    elif sys.platform.startswith("linux"):
        held, held_memory = own_cgroup_percent(), own_cgroup_memory()
        in_slice = in_jarvis_slice()
        memory_ok = memory is None or (held_memory is not None and held_memory <= memory)
        if in_slice and held is not None and held <= percent:
            # in the slice, only root changes its quotas: scripts/fleet-worker.sh limits (the window runs it)
            info.update(percent=held, threads=cpu_threads(held), hard=True, memory_hard=memory_ok,
                        memory=held_memory if memory_ok and held_memory else memory, how="jarvis.slice")
            return info
        if not in_slice and held is not None and abs(held - percent) <= 1 and held_memory == memory:
            info.update(percent=held, threads=cpu_threads(held), hard=True, memory_hard=True,
                        how="systemd scope")   # the scope of these very limits
            return info
        env = user_systemd_env()
        signature = f"{percent}:{memory}"
        if env is not None and os.getenv("JARVIS_CPU_SCOPE") != signature:   # new limits: a new scope
            check = run(scope_command(percent, ["true"], memory), 30, env=env)
            if check.returncode == 0:
                env["JARVIS_CPU_SCOPE"] = signature
                log(f"CPU ceiling: re-running the agent in a systemd scope at {percent} % of the machine"
                    + (f", {memory / 1024 ** 3:.1f} GB of RAM" if memory else ""))
                argv = [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]]
                os.execvpe("systemd-run", scope_command(percent, argv, memory), env)
            info["how"] = f"no user systemd scope ({check.stderr.strip()[-120:]})"
        elif os.getenv("JARVIS_CPU_SCOPE"):
            info["how"] = "systemd scope without a CPU quota (cpu controller not delegated)"
        else:
            info["how"] = "no systemd here"
    else:
        info["how"] = f"{platform.system()} has no CPU quota"
    if not WINDOWS:   # the fallback: low priority, and thread caps (see worker_env_base)
        try:
            os.nice(10)
        except OSError:
            pass
    info["how"] = "soft: " + info["how"] + "; threads capped, low priority"
    return info


# endregion


def start_detached(args: list, log_path: Path, env: dict = None, cwd: str = None) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as out:
        if not WINDOWS:
            process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                       env=env, cwd=cwd, start_new_session=True)
            return process.pid
        # Its own hidden console (Ctrl-C reaches it there: stop_process), outliving the caller's
        # job (a terminal, the task scheduler) where the job allows it
        flags = subprocess.CREATE_NO_WINDOW
        # CREATE_BREAKAWAY_FROM_JOB, except from the agent's CPU ceiling job: its workers stay in it
        for extra in ((0,) if _CPU_JOB else (0x01000000, 0)):
            try:
                process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                           env=env, cwd=cwd, creationflags=flags | extra)
                return process.pid
            except PermissionError:
                if not extra:
                    raise
    raise AssertionError("unreachable")


# Windows: a process started by one that ignores Ctrl-C ignores it too (the attribute is
# inherited); the agent and its workers accept it again, it is how they are stopped
ACCEPT_CTRL_C = "import ctypes; ctypes.windll.kernel32.SetConsoleCtrlHandler(None, 0)"
CELERY_WINDOWS = ACCEPT_CTRL_C + "; import sys; from celery.__main__ import main; sys.argv[0] = 'celery'; sys.exit(main())"


def stop_process(pid: int, force: bool = False) -> None:
    """SIGTERM (a warm shutdown: the running job finishes) or SIGKILL. Windows: Ctrl-C in the
    process's console (Python: SIGINT, the same warm shutdown), or the whole tree killed."""
    if not WINDOWS:
        os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
        return
    if not force:
        code = ("import ctypes, sys; k = ctypes.WinDLL('kernel32'); k.FreeConsole(); "
                "ok = k.AttachConsole(int(sys.argv[1])) and k.SetConsoleCtrlHandler(None, 1) "
                "and k.GenerateConsoleCtrlEvent(0, 0); sys.exit(0 if ok else 1)")
        if run([sys.executable, "-c", code, str(pid)], 30).returncode == 0:
            return
        log(f"pid {pid}: no console to interrupt: killed")
    run(["taskkill", "/T", "/F", "/PID", str(pid)], 60)


def run(args: list, timeout: float = None, **kwargs) -> subprocess.CompletedProcess:
    if WINDOWS:
        kwargs.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)  # no console window flashing
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, **kwargs)


WORKER_PYTHON = (3, 11)   # pyproject.toml requires-python; the hub's images and the tests run 3.12


def python_problem(python: str) -> str:
    """Empty when this Python can hold the workers' virtualenv, else what to do about it."""
    fix = ("install Python 3.12 (Ubuntu 22.04: sudo add-apt-repository -y ppa:deadsnakes/ppa && "
           "sudo apt install -y python3.12 python3.12-venv), then scripts/fleet-worker.sh install again")
    try:
        found = run([python, "-c", "import sys; print('%d.%d' % sys.version_info[:2]); import venv, ensurepip"], 60)
    except (OSError, subprocess.SubprocessError) as e:
        return f"Python {python} not usable ({e}): {fix}"
    version = found.stdout.strip().splitlines()[:1]
    try:
        major_minor = tuple(int(n) for n in version[0].split("."))
    except (IndexError, ValueError):
        return f"Python {python} not usable ({found.stderr.strip()[-200:]}): {fix}"
    if major_minor < WORKER_PYTHON:
        return f"workers need Python 3.11 or newer, {python} is {version[0]}: {fix}"
    if found.returncode != 0:
        return (f"{python} has no venv module: sudo apt install -y python{version[0]}-venv, "
                "then scripts/fleet-worker.sh install again")
    return ""


def port_open(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        return True
    except OSError:
        return False


def rotate_logs(folder: Path, max_mb: float) -> None:
    for path in folder.glob("*.log"):
        try:
            if path.stat().st_size > max_mb * 1024 * 1024:
                shutil.copyfile(path, path.with_suffix(".log.1"))
                with open(path, "r+b") as f:
                    f.truncate(0)
        except OSError:
            pass


# endregion

# region Code: versions, snapshots, updates


def load_code_version(repository: Path):
    """jarvis/code_version.py of the clone (standard library only)."""
    spec = importlib.util.spec_from_file_location("jarvis_code_version", repository / "jarvis" / "code_version.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def git_update(repository: Path) -> str:
    if not (repository / ".git").exists():
        return "not a git clone: not updated"
    dirty = run(["git", "-C", str(repository), "status", "--porcelain", "--untracked-files=no"], 60)
    if dirty.returncode != 0:
        return f"git status failed: {dirty.stderr.strip()[-300:]}"
    if dirty.stdout.strip():
        return "local changes in the clone: not updated (use a dedicated clone)"
    pull = run(["git", "-C", str(repository), "pull", "--ff-only", "--quiet"], 300)
    if pull.returncode != 0:
        return f"git pull failed: {pull.stderr.strip()[-300:]}"
    return "updated"


class Snapshots:
    """Immutable copies of the clone's code (state_dir/code/<version>): workers run from them,
    never from the clone an update rewrites under them."""

    def __init__(self, config: Config):
        self.config = config
        self.root = config.state_dir / "code"
        self.versions = load_code_version(config.repository)
        self.current = None  # {"version", "path"}

    def _copy(self, target: Path) -> None:
        repo = self.config.repository
        target.mkdir(parents=True)
        for name in SNAPSHOT_ITEMS:
            source = repo / name
            if source.is_dir():
                shutil.copytree(source, target / name, ignore=SNAPSHOT_IGNORE, symlinks=True)
            elif source.is_file():
                shutil.copy2(source, target / name)
        (target / "workflows").mkdir(exist_ok=True)

    def refresh(self) -> dict:
        clone_version = self.versions.code_version(self.config.repository)
        if self.current and self.current["version"] == clone_version:
            return self.current
        path = self.root / clone_version
        if not path.exists():
            tmp = self.root / f".tmp-{uuid.uuid4().hex[:8]}"
            try:
                self._copy(tmp)
                if self.versions.code_version(tmp) != clone_version:
                    shutil.rmtree(tmp, ignore_errors=True)  # changed during the copy: next time
                    return self.current
                tmp.rename(path)
            except FileExistsError:
                shutil.rmtree(tmp, ignore_errors=True)
            log(f"code snapshot {clone_version}")
        self.current = {"version": clone_version, "path": path}
        return self.current

    def prune(self, in_use: set) -> None:
        if not self.root.exists():
            return
        snapshots = sorted((p for p in self.root.iterdir() if p.is_dir() and not p.name.startswith(".")),
                           key=lambda p: p.stat().st_mtime, reverse=True)
        keep = {p.name for p in snapshots[: self.config.keep_snapshots]} | set(in_use)
        if self.current:
            keep.add(self.current["version"])
        for path in snapshots:
            if path.name not in keep:
                shutil.rmtree(path, ignore_errors=True)
        for tmp in self.root.glob(".tmp-*"):
            if time.time() - tmp.stat().st_mtime > 3600:
                shutil.rmtree(tmp, ignore_errors=True)


# endregion

# region Backends: how a worker runs here


class Backend:
    mode = ""

    def __init__(self, config: Config):
        self.config = config
        self.builder = ThreadPoolExecutor(max_workers=1, thread_name_prefix="build")
        self.builds = {}
        self.failed = {}
        self.lock = threading.Lock()

    def build_key(self, unit: Unit, snapshot: dict) -> str:
        raise NotImplementedError

    def is_built(self, unit: Unit, snapshot: dict) -> bool:
        raise NotImplementedError

    def build(self, unit: Unit, snapshot: dict) -> None:
        raise NotImplementedError

    def ready(self, unit: Unit, snapshot: dict) -> str:
        """"ready", "building" (started now if needed) or "failed: <reason>"."""
        key = self.build_key(unit, snapshot)
        with self.lock:
            if key in self.failed:
                return f"failed: {self.failed[key]}"
            future = self.builds.get(key)
            if future is not None and not future.done():
                return "building"
        if self.is_built(unit, snapshot):
            return "ready"
        with self.lock:
            future = self.builds.get(key)
            if future is None or future.done():
                self.builds[key] = self.builder.submit(self._build, key, unit, snapshot)
        return "building"

    def _build(self, key: str, unit: Unit, snapshot: dict) -> None:
        try:
            self.build(unit, snapshot)
        except Exception as e:
            log(f"{unit.label}: build failed: {e}")
            with self.lock:
                self.failed[key] = str(e)[-300:]

    def new_version(self) -> None:
        with self.lock:
            self.failed.clear()

    def preflight(self) -> str:
        """Why no worker can be built here at all (empty: nothing against it), checked before any job comes."""
        return ""

    def workers(self) -> list:
        raise NotImplementedError

    def start(self, unit: Unit, snapshot: dict, version: str, env: dict, env_hash: str, tag: str) -> None:
        raise NotImplementedError

    def request_stop(self, worker: dict, force: bool = False) -> None:
        raise NotImplementedError

    def celery_args(self, unit: Unit, tag: str, windows: bool = False) -> list:
        # Windows processes: no prefork pool (nor its autoscaling) there, threads instead
        pool = ["--pool", "threads", "--concurrency", str(unit.max)] if windows else ["--autoscale", f"{unit.max},{unit.min}"]
        return ["-A", "jarvis.worker", "worker", "-Q", ",".join(unit.queues),
                "-n", unit.node(self.config.name, tag), *pool,
                "--loglevel", os.getenv("JARVIS_NODE_LOGLEVEL", "info")]

    def model_paths(self) -> dict:
        """Where the audio models are, as the worker sees them."""
        return {}

    def cleanup(self) -> None:
        rotate_logs(self.config.state_dir / "logs", self.config.log_max_mb)


class ProcessBackend(Backend):
    """Workers as processes of a virtualenv (requirements/*.lock), running a code snapshot."""

    mode = "process"

    def __init__(self, config: Config):
        super().__init__(config)
        self.venv = config.state_dir / "venv"  # api / audio targets; clone: venv-clone, studio: venv-studio
        self.run_dir = config.state_dir / "run" / "workers"
        self.python = config.process.get("python") or sys.executable
        self._preflight = (0.0, "")

    def preflight(self):
        checked, problem = self._preflight
        if checked and (not problem or time.time() - checked < 60):   # a fixed machine is seen within a minute
            return problem
        problem = python_problem(self.python)
        if problem and problem != self._preflight[1]:
            log(f"workers cannot be built: {problem}")
        self._preflight = (time.time(), problem)
        return problem

    def venv_of(self, unit: Unit) -> Path:
        return self.venv.with_name(f"venv-{unit.target}") if unit.target in OWN_ENVIRONMENT else self.venv

    def bin_of(self, unit: Unit) -> Path:
        return self.venv_of(unit) / ("Scripts" if WINDOWS else "bin")

    def _locks(self, unit: Unit, snapshot: dict) -> list[Path]:
        if unit.target in OWN_ENVIRONMENT:
            names = [f"{unit.target}.lock"]
        else:
            names = ["api.lock"] + (["audio.lock"] if unit.target == "audio" else [])
        if WINDOWS and (snapshot["path"] / "requirements" / "windows-extra.lock").exists():
            names.append("windows-extra.lock")
        return [snapshot["path"] / "requirements" / n for n in names]

    def _installable(self, lock: Path, venv: Path | None = None) -> Path:
        """The lock as pip installs it here: Windows, without its packages that don't exist there."""
        if not WINDOWS:
            return lock
        kept, skip = [], False
        for line in lock.read_text(encoding="utf-8").splitlines(keepends=True):
            name = re.match(r"([A-Za-z0-9_.-]+)\s*(==|@)", line)
            if name:
                skip = name.group(1).lower().replace("_", "-") in WINDOWS_SKIP
            elif line.strip() and not line[:1].isspace():
                skip = False
            if not skip:
                kept.append(line)
        filtered = (venv or self.venv) / "locks" / lock.name
        filtered.parent.mkdir(parents=True, exist_ok=True)
        filtered.write_text("".join(kept), encoding="utf-8")
        return filtered

    def build_key(self, unit, snapshot):
        return "venv:" + ",".join(files_hash(p) for p in self._locks(unit, snapshot))

    def is_built(self, unit, snapshot):
        venv = self.venv_of(unit)
        marker = venv / ".python"
        if not marker.exists() or marker.read_text().strip() != self.python:
            return False
        return all((venv / f".{p.name}").exists() and (venv / f".{p.name}").read_text() == files_hash(p)
                   for p in self._locks(unit, snapshot))

    def build(self, unit, snapshot):
        venv = self.venv_of(unit)
        marker = venv / ".python"
        if not marker.exists() or marker.read_text().strip() != self.python:
            log(f"virtualenv {venv.name} ({self.python})")
            shutil.rmtree(venv, ignore_errors=True)
            created = run([self.python, "-m", "venv", str(venv)], 600)
            if created.returncode != 0:
                raise RuntimeError(f"virtualenv not created: {created.stderr.strip()[-300:]}")
            marker.write_text(self.python)
        for lock in self._locks(unit, snapshot):
            stamp = venv / f".{lock.name}"
            if stamp.exists() and stamp.read_text() == files_hash(lock):
                continue
            log(f"dependencies: {lock.name} (in the background)")
            # Windows: its extra lock along with each lock (what that lock's packages need there)
            extra = [f for f in self._locks(unit, snapshot) if f.name == "windows-extra.lock" and f != lock]
            # These locks are complete but leave out what their packages declare and never need (gradio)
            no_deps = ["--no-deps"] if lock.stem in OWN_ENVIRONMENT else []
            installed = run([str(self.bin_of(unit) / "python"), "-m", "pip", "install", "--quiet", "--require-hashes",
                             *no_deps, *(a for f in [lock, *extra] for a in ("-r", str(self._installable(f, venv))))],
                            3600)
            if installed.returncode != 0:
                raise RuntimeError("dependencies not installable here: " + installed.stderr.strip()[-300:])
            stamp.write_text(files_hash(lock))

    def workers(self):
        found = []
        if not self.run_dir.exists():
            return found
        for path in self.run_dir.glob("*.json"):
            info = json.loads(path.read_text())
            if pid_alive(info["pid"], f"-n {info['node']}"):
                found.append({**info, "id": path.stem})
            else:
                path.unlink(missing_ok=True)
        return found

    def model_paths(self):
        m = self.config.models_dir
        return {"JARVIS_PIPER_VOICES_DIR": str(m / "piper"), "JARVIS_WHISPER_DOWNLOAD_ROOT": str(m / "whisper"),
                "HF_HOME": str(m / "kokoro" / "huggingface"), "JARVIS_CHATTERBOX_DIR": str(m / "chatterbox"),
                "JARVIS_CHATTERBOX_VOICES_DIR": str(m / "chatterbox-voices"), "JARVIS_STUDIO_DIR": str(m / "studio")}

    def start(self, unit, snapshot, version, env, env_hash, tag):
        node = unit.node(self.config.name, tag)
        system = {k: os.environ[k] for k in WINDOWS_ENV if WINDOWS and k in os.environ}
        env = {**system, **env, "PYTHONPATH": str(snapshot["path"]), "HOME": os.environ.get("HOME", str(Path.home())),
               "PATH": f"{self.bin_of(unit)}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
               "JARVIS_WORKFLOWS_DIR": str(snapshot["path"] / "workflows"),
               "JARVIS_STORAGE_LOCAL_ROOT": env.get("JARVIS_STORAGE_LOCAL_ROOT") or str(self.config.repository / "data" / "outputs")}
        worker_id = f"{unit.label}-{tag}"
        command = ([str(self.bin_of(unit) / "python"), "-c", CELERY_WINDOWS] if WINDOWS
                   else [str(self.bin_of(unit) / "celery")])
        pid = start_detached([*command, *self.celery_args(unit, tag, windows=WINDOWS)],
                             self.config.state_dir / "logs" / f"{unit.label}.log", env=env, cwd=str(snapshot["path"]))
        self.run_dir.mkdir(parents=True, exist_ok=True)
        (self.run_dir / f"{worker_id}.json").write_text(json.dumps({
            "pid": pid, "unit": unit.label, "version": version, "env": env_hash, "node": node,
            "snapshot": snapshot["version"], "since": now_iso(), "stopping_since": None}))

    def request_stop(self, worker, force=False):
        path = self.run_dir / f"{worker['id']}.json"
        if not path.exists() or not pid_alive(worker["pid"], f"-n {worker['node']}"):
            return
        stop_process(worker["pid"], force)  # not forced: a warm shutdown
        info = json.loads(path.read_text())
        info["stopping_since"] = info.get("stopping_since") or now_iso()
        path.write_text(json.dumps(info))


class DockerBackend(Backend):
    """Workers as containers of the repository's images (Dockerfile targets api / audio, built
    here), the code snapshot mounted read-only."""

    mode = "docker"

    def __init__(self, config: Config):
        super().__init__(config)
        self.prefix = config.docker.get("image_prefix", "jarvis-node")
        self.linux = platform.system() == "Linux"
        self.stopping_file = config.state_dir / "run" / "stopping.json"
        self.images = set()

    def host_network(self) -> bool:
        """Linux with a tunnel: the container shares the host's network (tunnel and engines on
        127.0.0.1). The hub machine: its compose network instead (docker.networks)."""
        return self.linux and (bool(self.config.tunnel) or bool(self.config.docker.get("host_network")))

    def _image(self, unit, snapshot) -> str:
        versions = load_code_version(snapshot["path"])
        return f"{self.prefix}-{unit.target}:{versions.image_version(snapshot['path'], unit.target)}"

    def build_key(self, unit, snapshot):
        return "image:" + self._image(unit, snapshot)

    def is_built(self, unit, snapshot):
        image = self._image(unit, snapshot)
        if image in self.images:
            return True
        if run(["docker", "image", "inspect", image], 60).returncode == 0:
            self.images.add(image)
            return True
        return False

    def build(self, unit, snapshot):
        image = self._image(unit, snapshot)
        log(f"building {image} (in the background)")
        built = run(["docker", "build", "-q", "--target", unit.target, "-t", image, str(snapshot["path"])], 3600)
        if built.returncode != 0:
            raise RuntimeError("image build failed: " + built.stderr.strip()[-300:])
        self.images.add(image)
        log(f"built {image}")
        out = run(["docker", "image", "ls", f"{self.prefix}-{unit.target}", "--format", "{{.Repository}}:{{.Tag}}"], 60)
        for old in out.stdout.split():
            if old != image and run(["docker", "image", "rm", old], 120).returncode == 0:
                self.images.discard(old)

    def _stopping(self) -> dict:
        try:
            return json.loads(self.stopping_file.read_text())
        except (OSError, ValueError):
            return {}

    def _save_stopping(self, stopping: dict) -> None:
        self.stopping_file.parent.mkdir(parents=True, exist_ok=True)
        self.stopping_file.write_text(json.dumps(stopping))

    def workers(self):
        out = run(["docker", "ps", "--filter", f"label=jarvis.node={self.config.name}",
                   "--format", "{{.Names}}\t{{json .Labels}}"], 60)
        stopping = self._stopping()
        found = []
        for line in out.stdout.splitlines():
            name, labels_json = line.split("\t", 1)
            labels = dict(item.split("=", 1) for item in json.loads(labels_json).split(",") if "=" in item)
            found.append({"id": name, "unit": labels.get("jarvis.unit"), "version": labels.get("jarvis.version"),
                          "env": labels.get("jarvis.env"), "node": labels.get("jarvis.worker"),
                          "snapshot": labels.get("jarvis.snapshot"), "since": labels.get("jarvis.since"),
                          "stopping_since": stopping.get(name)})
        names = {w["id"] for w in found}
        if set(stopping) - names:
            self._save_stopping({k: v for k, v in stopping.items() if k in names})
        return found

    def model_paths(self):
        return {"JARVIS_PIPER_VOICES_DIR": "/models/piper", "JARVIS_WHISPER_DOWNLOAD_ROOT": "/models/whisper",
                "HF_HOME": "/models/kokoro/huggingface", "JARVIS_CHATTERBOX_DIR": "/models/chatterbox",
                "JARVIS_CHATTERBOX_VOICES_DIR": "/models/chatterbox-voices", "JARVIS_STUDIO_DIR": "/models/studio"}

    def start(self, unit, snapshot, version, env, env_hash, tag):
        image = self._image(unit, snapshot)
        name = f"jarvis-node-{self.config.name}-{unit.label}-{tag}"
        run(["docker", "rm", "-f", name], 60)
        env_file = self.config.state_dir / "env" / f"{unit.label}.env"
        env_file.parent.mkdir(parents=True, exist_ok=True)
        env_file.write_text("".join(f"{k}={v}\n" for k, v in {**env, "JARVIS_WORKFLOWS_DIR": "/workflows",
                                                              "JARVIS_STORAGE_LOCAL_ROOT": "/data/outputs"}.items()))
        env_file.chmod(0o600)
        code = snapshot["path"]
        args = ["docker", "create", "--name", name, "--rm", "--init",
                "--label", f"jarvis.node={self.config.name}", "--label", f"jarvis.unit={unit.label}",
                "--label", f"jarvis.version={version}", "--label", f"jarvis.env={env_hash}",
                "--label", f"jarvis.worker={unit.node(self.config.name, tag)}",
                "--label", f"jarvis.snapshot={snapshot['version']}", "--label", f"jarvis.since={now_iso()}",
                "--env-file", str(env_file), "--stop-timeout", str(int(self.config.stop_timeout_s)),
                "--add-host", "host.docker.internal:host-gateway",
                "--log-opt", "max-size=10m", "--log-opt", "max-file=3",
                "-v", f"{code / 'jarvis'}:/app/jarvis:ro", "-v", f"{code / 'workflows'}:/workflows:ro"]
        if unit.target == "audio":
            models = self.config.models_dir
            for sub in ("piper", "whisper", "kokoro"):
                (models / sub).mkdir(parents=True, exist_ok=True)
            args += ["-v", f"{models / 'piper'}:/models/piper:ro", "-v", f"{models / 'whisper'}:/models/whisper",
                     "-v", f"{models / 'kokoro'}:/models/kokoro"]
        if unit.target == "clone":
            models = self.config.models_dir
            for sub in ("chatterbox", "chatterbox-voices"):
                (models / sub).mkdir(parents=True, exist_ok=True)
            args += ["-v", f"{models / 'chatterbox'}:/models/chatterbox",
                     "-v", f"{models / 'chatterbox-voices'}:/models/chatterbox-voices:ro"]
        if unit.target == "studio":
            (self.config.models_dir / "studio").mkdir(parents=True, exist_ok=True)
            args += ["-v", f"{self.config.models_dir / 'studio'}:/models/studio"]
        for volume in self.config.docker.get("volumes") or []:
            args += ["-v", os.path.expanduser(volume)]
        if unit.spec.get("cpus"):
            args += ["--cpus", str(unit.spec["cpus"])]
        if jarvis_slice():  # the CPU ceiling shared by every JARVIS process (scripts/lib.sh)
            args += ["--cgroup-parent", jarvis_slice()]
        elif not unit.spec.get("cpus"):   # no slice: each container under the ceiling by itself
            args += ["--cpus", f"{(os.cpu_count() or 1) * cpu_percent(self.config) / 100:.2f}"]
        memory = node_limits(self.config)["memory"]   # each container within the node's RAM limit too
        if unit.spec.get("memory") and not (memory and size_bytes(unit.spec["memory"]) > memory):
            args += ["--memory", str(unit.spec["memory"])]
        elif memory:
            args += ["--memory", str(memory)]
        networks = list(self.config.docker.get("networks") or [])
        if self.host_network():
            args += ["--network", "host"]
            networks = []
        elif networks:
            args += ["--network", networks[0]]
        args += [image, "celery", *self.celery_args(unit, tag)]
        created = run(args, 120)
        if created.returncode != 0:
            raise RuntimeError(f"docker create failed: {created.stderr.strip()[-500:]}")
        for network in networks[1:]:
            run(["docker", "network", "connect", network, name], 60)
        started = run(["docker", "start", name], 120)
        if started.returncode != 0:
            raise RuntimeError(f"docker start failed: {started.stderr.strip()[-500:]}")

    def request_stop(self, worker, force=False):
        run(["docker", "kill", "--signal", "KILL" if force else "TERM", worker["id"]], 60)
        stopping = self._stopping()
        stopping.setdefault(worker["id"], now_iso())
        self._save_stopping(stopping)


def docker_usable() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return run(["docker", "info", "--format", "{{.ServerVersion}}"], 20).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def make_backend(config: Config) -> Backend:
    mode = config.mode
    if mode == "auto":
        mode = "docker" if docker_usable() else "process"
    return DockerBackend(config) if mode == "docker" else ProcessBackend(config)


# endregion

# region Agent


class Agent:
    def __init__(self, config: Config):
        self.config = config
        self.backend = make_backend(config)
        self.units = config.units()
        self.snapshots = Snapshots(config)
        self.snapshot = None
        self.snapshot_checked = 0.0
        self.detected_at = 0.0
        self.engines = {}
        self.voices: list[dict] = []  # Piper voices offered (tts)
        self.clone_voices: list[dict] = []  # reference voices kept here (clone)
        self.last_activity = {}
        self.pending_since = {}
        self.update_note = ""
        self.last_update = 0.0
        self.redis = None
        self.stopping = False
        self.signalled = False      # stopped by a signal (stop, Ctrl-C): a cancelled drain does not undo it
        self.draining = None        # since when it leaves once its jobs are done (drain)
        self.tunnel_gap_since = None  # since when the tunnel runs without its Redis port (half open)
        self.cpu = {}                 # the CPU ceiling it got (apply_cpu_ceiling), published for the windows
        self.engines_jobbed = 0.0     # Windows: when Ollama and ComfyUI were last put in the ceiling's job
        self.ollama_threads = None    # Ollama's default threads under the ceiling (physical cores, capped)
        self.started_at = now_iso()
        raw = read_env_file(config.hub_env) if config.hub_env.exists() else {}
        if config.hub_env_kind == "hub":
            self.hub_env, _, warnings = worker_env_from_hub(raw)
            for warning in warnings:
                log(f"note: {warning}")
        else:  # a join code of an older hub may hold the S3 key: its workers don't use it
            self.hub_env = presigned_storage(raw)
        self.env_hash = self.compute_env_hash()

    def compute_env_hash(self) -> str:
        """Workers started with another env (hub settings, tunnel, mode, thread caps) are replaced."""
        return hashlib.sha256(json.dumps(
            [self.worker_env_base(), self.config.tunnel, self.backend.mode], sort_keys=True, default=str
        ).encode()).hexdigest()[:12]

    # -- Connection

    def local_host(self) -> str:
        """The host loopback as the workers see it."""
        if self.backend.mode == "docker" and not (isinstance(self.backend, DockerBackend) and self.backend.host_network()):
            return "host.docker.internal"
        return "127.0.0.1"

    def redis_address(self) -> tuple:
        if self.config.tunnel:
            return "127.0.0.1", int(self.config.tunnel["redis_port"])
        conn = self.config.connection
        url = self.hub_env.get("JARVIS_REDIS_URL", "redis://127.0.0.1:6379/0")
        return conn.get("redis_host") or urlsplit(url).hostname, int(conn.get("redis_port") or urlsplit(url).port or 6379)

    def ensure_tunnel(self) -> None:
        tunnel = self.config.tunnel
        if not tunnel:
            return
        pidfile = self.config.state_dir / "run" / "tunnel.pid"
        port = int(tunnel["redis_port"])
        if pidfile.exists() and pid_alive(int(pidfile.read_text()), tunnel["key"]):
            if port_open(port):
                self.tunnel_gap_since = None
                return
            # ssh alive without its Redis port (seen after an install changed the ports under it): replaced
            self.tunnel_gap_since = self.tunnel_gap_since or time.time()
            if time.time() - self.tunnel_gap_since < TUNNEL_GAP_S:
                return
            log(f"tunnel running without 127.0.0.1:{port} for {TUNNEL_GAP_S}s: restarting it")
            try:
                os.kill(int(pidfile.read_text()), signal.SIGTERM)
            except OSError:
                pass
            for _ in range(10):
                if not pid_alive(int(pidfile.read_text()), tunnel["key"]):
                    break
                time.sleep(0.5)
        self.tunnel_gap_since = None
        log(f"starting the tunnel to {tunnel['target']}")
        pid = start_detached(tunnel_command(tunnel), self.config.state_dir / "logs" / "tunnel.log")
        pidfile.parent.mkdir(parents=True, exist_ok=True)
        pidfile.write_text(str(pid))
        for _ in range(15):
            if port_open(port):
                return
            time.sleep(1)
        log("tunnel not up yet (logs/tunnel.log)")

    def connect(self) -> Redis:
        if self.redis is None:
            host, port = self.redis_address()
            self.redis = redis_from_url(self.hub_env.get("JARVIS_REDIS_URL", "redis://127.0.0.1:6379/0"), host, port)
        return self.redis

    def worker_env_base(self) -> dict:
        """The hub's env as this server's workers get it (no unit-specific value)."""
        env = dict(self.hub_env)
        tunnel = self.config.tunnel
        if tunnel:
            host = self.local_host()
            if env.get("JARVIS_DATABASE_URL"):
                env["JARVIS_DATABASE_URL"] = with_netloc(env["JARVIS_DATABASE_URL"], host, tunnel["postgres_port"])
            if env.get("JARVIS_REDIS_URL"):
                env["JARVIS_REDIS_URL"] = with_netloc(env["JARVIS_REDIS_URL"], host, tunnel["redis_port"])
            if tunnel.get("s3_port") and env.get("JARVIS_S3_ENDPOINT_URL"):
                env["JARVIS_S3_ENDPOINT_URL"] = with_netloc(env["JARVIS_S3_ENDPOINT_URL"], host, tunnel["s3_port"])
        loopback = self.local_host()
        for key, url, worker_url in (
                ("JARVIS_OLLAMA_URL", self.config.ollama_url, self.config.ollama_worker_url),
                ("JARVIS_COMFYUI_URL", self.config.comfyui_url, self.config.comfyui_worker_url)):
            parts = urlsplit(url)
            if worker_url:
                url = worker_url
            elif parts.hostname in ("127.0.0.1", "localhost"):
                url = with_netloc(url, loopback, parts.port or (11434 if "OLLAMA" in key else 8188))
            env[key] = url
        env.update(self.backend.model_paths())
        env.update(JARVIS_FLEET="true", PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1")
        env.update(self.config.env)  # this server's own settings last
        return {**env, **self.thread_caps(env)}   # ...but never past the CPU ceiling

    def thread_caps(self, env: dict) -> dict:
        """Compute threads of the workers and of Ollama's generation: none above the ceiling's share."""
        threads = self.cpu.get("threads") or cpu_threads(cpu_percent(self.config))
        if self.ollama_threads is None:
            self.ollama_threads = min(physical_cores(), threads)

        def capped(key, default):
            try:
                return str(max(1, min(int(env[key]), threads)))
            except (KeyError, ValueError):
                return str(default)

        caps = {"JARVIS_OLLAMA_MAX_THREAD": str(threads),
                "JARVIS_OLLAMA_NUM_THREAD": capped("JARVIS_OLLAMA_NUM_THREAD", self.ollama_threads)}
        for key in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
            caps[key] = capped(key, threads)
        limits = node_limits(self.config)
        caps["JARVIS_NODE_LIMITS"] = f"{limits['percent']}:{limits['memory']}:{limits['gpu_memory']}"
        if self.config.rest_between_jobs_s:
            caps["JARVIS_REST_AFTER_JOB_S"] = f"{self.config.rest_between_jobs_s:g}"
        if limits["gpu_memory"] == 0:   # GPU off: Ollama's generation and the speech engines on the CPU
            caps.update(JARVIS_OLLAMA_NUM_GPU="0", JARVIS_WHISPER_DEVICE="cpu", JARVIS_CHATTERBOX_DEVICE="cpu")
        return caps

    def jobs_for_engines(self) -> None:
        """Windows: Ollama and ComfyUI on this machine into the ceiling's job (each minute: restarted ones
        too); what they start afterwards (Ollama's model runners) is in it as well."""
        if not (WINDOWS and _CPU_JOB) or time.time() - self.engines_jobbed < 60:
            return
        self.engines_jobbed = time.time()
        ports = {}
        for name, url in (("Ollama", self.config.ollama_url), ("ComfyUI", self.config.comfyui_url)):
            parts = urlsplit(url)
            if parts.hostname in ("127.0.0.1", "localhost", "host.docker.internal"):
                ports[parts.port or (11434 if name == "Ollama" else 8188)] = name
        inside, outside = set(), set()
        for port, name in ports.items():
            for pid in windows_listeners({port}):
                (inside if windows_into_job(_CPU_JOB, pid) else outside).add(name)
        self.cpu.update(inside=sorted(inside), outside=sorted(outside - inside))

    # -- Engines

    def detect(self, force: bool = False) -> None:
        """What each capability offers here: models, templates; engines down offer nothing."""
        if not force and time.time() - self.detected_at < self.config.detect_interval_s:
            return
        self.detected_at = time.time()
        root = self.snapshot["path"] if self.snapshot else self.config.repository
        for unit in self.units.values():
            spec, before = unit.spec, list(unit.queues)
            unit.note = ""
            try:
                if unit.capability == "llm":
                    have = ollama_models(self.config.ollama_url)
                    self.engines["ollama"] = {"online": True}
                    wanted = have if spec["models"] == "auto" else [m for m in spec["models"] if m in have]
                    absent = [] if spec["models"] == "auto" else [m for m in spec["models"] if m not in have]
                    if absent:
                        unit.note = f"not pulled here: {', '.join(absent)}"
                    unit.offer = wanted
                    unit.queues = [f"llm.{slug(m)}" for m in wanted]
                elif unit.capability in COMFY_CAPABILITIES:
                    runnable, lacking = comfy_templates(self.config.comfyui_url, root)
                    if unit.capability != "comfy":  # images, video or music: its own templates only
                        runnable = [t for t in runnable if comfy_kind(t) == unit.capability]
                        lacking = {t: m for t, m in lacking.items() if comfy_kind(t) == unit.capability}
                    self.engines["comfyui"] = {"online": True, "device": comfy_device(self.config.comfyui_url)}
                    if spec["templates"] == "auto":
                        wanted = runnable
                    else:
                        wanted = [t for t in spec["templates"] if t in runnable]
                        lacking = {t: lacking.get(t, ["no such template"]) for t in spec["templates"] if t not in runnable}
                    if lacking:
                        unit.note = "; ".join(f"{t}: {', '.join(m[:2])}" for t, m in sorted(lacking.items()))
                    device = self.engines["comfyui"]["device"] or ""
                    if self.config.gpu_memory_gb == 0 and not device.lower().startswith("cpu"):
                        wanted, spec = [], {**spec, "raw": False}   # GPU off: ComfyUI's jobs would use it
                        unit.note = f"GPU off in the limits, and ComfyUI runs on {device} (start it with --cpu)"
                    unit.offer = wanted
                    unit.queues = [f"comfy.{slug(t)}" for t in wanted] + (["comfy.raw"] if spec.get("raw") else [])
                elif unit.capability == "clone":
                    self.clone_voices = clone_voices(self.config.models_dir / "chatterbox-voices")
                    unit.offer = ["clone"] + [v["id"] for v in self.clone_voices]
                    unit.queues = ["tts.clone"] + [f"tts.clone.{slug(v['name'])}" for v in self.clone_voices]
                elif unit.capability == "studio":
                    unit.offer, unit.note = studio_packs(self.config, spec["packs"])
                    unit.queues = [f"tts.studio.{p}" for p in unit.offer]
                elif unit.capability == "tts":
                    self.voices, unit.note = piper_voices(self.config.models_dir / "piper", spec["voices"])
                    unit.offer = [v["id"] for v in self.voices]
                    if not self.voices:
                        unit.note = unit.note or "no Piper voice installed here (Kokoro voices only)"
                    unit.queues = ["tts"]
                else:
                    unit.offer = [unit.capability]
                    unit.queues = [unit.capability]
            except (OSError, urllib.error.URLError, ValueError) as e:
                engine = "ollama" if unit.capability == "llm" else "comfyui"
                self.engines[engine] = {"online": False, "error": str(e)[:200]}
                unit.offer, unit.queues, unit.note = [], [], f"{engine} not answering: {e}"
            if unit.queues != before:
                log(f"{unit.label}: offers {', '.join(unit.offer) or 'nothing'}"
                    + (f" ({unit.note})" if unit.note else ""))

    # -- Versions

    def unit_version(self, unit: Unit) -> str:
        """Code + queues: a model pulled or a template added restarts the worker with them
        (tts: and the speakers it may use)."""
        extra = json.dumps(unit.spec.get("voices"), sort_keys=True) if unit.capability == "tts" else ""
        return hashlib.sha256(f"{self.snapshot['version']}|{','.join(unit.queues)}{extra}".encode()).hexdigest()[:16]

    def unit_env(self, unit: Unit) -> dict:
        """What one capability's worker gets on top of the hub's env."""
        voices = unit.spec.get("voices")
        if unit.capability == "tts" and isinstance(voices, dict):
            return {"JARVIS_PIPER_SPEAKERS": json.dumps(voices, sort_keys=True)}
        return {}

    def refresh_code(self, hub: dict) -> None:
        behind = bool(self.snapshot and hub and hub.get("version") != self.snapshot["version"])
        interval = 5 if behind else 60
        if self.snapshot is None or time.time() - self.snapshot_checked > interval:
            previous = self.snapshot and self.snapshot["version"]
            self.snapshot = self.snapshots.refresh() or self.snapshot
            self.snapshot_checked = time.time()
            if self.snapshot and self.snapshot["version"] != previous:
                self.backend.new_version()
                self.detect(force=True)  # templates may have changed
                if self.config.prebuild:
                    for unit in self.units.values():
                        self.backend.ready(unit, self.snapshot)
        if not self.snapshot or not hub:
            return
        if hub.get("version") == self.snapshot["version"]:
            self.update_note = ""
        elif self.config.auto_update and time.time() - self.last_update > 60:
            self.last_update = time.time()
            self.update_note = f"{git_update(self.config.repository)} (hub runs {hub.get('version')})"
            log(f"version: {self.update_note}")
            self.snapshot_checked = 0
        elif not self.config.auto_update:
            self.update_note = f"hub runs {hub.get('version')}, this clone {self.snapshot['version']} (auto_update off)"

    # -- Loop

    def tick(self) -> dict:
        self.ensure_tunnel()
        try:
            redis = self.connect()
            hub = json.loads(redis.call("GET", HUB_KEY) or "null")
        except (OSError, ConnectionError, RuntimeError) as e:
            if self.redis:
                self.redis.close()
            self.redis = None
            log(f"Redis unreachable ({e}): workers left as they are")
            return {}
        self.refresh_code(hub)
        self.detect()
        snapshot = self.snapshot
        version_ok = bool(snapshot) and (not hub or hub.get("version") == snapshot["version"])
        now = time.time()

        self.jobs_for_engines()
        workers = self.backend.workers()
        problem = self.backend.preflight()
        units_state = {}
        for label, unit in self.units.items():
            pending = sum(int(redis.call("LLEN", q) or 0) for q in unit.queues)
            mine = [w for w in workers if w["unit"] == label]
            jobs = {w["node"]: redis.busy_jobs(w["node"]) for w in mine if w.get("node")}
            busy = {node: len(ids) for node, ids in jobs.items()}
            if pending:
                self.pending_since.setdefault(label, now)
            else:
                self.pending_since.pop(label, None)
            if pending or any(busy.values()):
                self.last_activity[label] = now

            version = self.unit_version(unit) if snapshot else None
            ok = version_ok and bool(unit.queues)
            current = [w for w in mine if not w["stopping_since"] and w["version"] == version
                       and w["env"] == self.env_hash and ok]
            former = [w for w in mine if not w["stopping_since"] and w not in current]
            draining = [w for w in mine if w["stopping_since"]]
            if mine:
                self.last_activity.setdefault(label, now)

            for worker in draining:
                if not self.draining and age_s(worker["stopping_since"]) > self.config.stop_timeout_s:
                    log(f"{label}: {worker['id']} still running {self.config.stop_timeout_s:.0f}s after its stop: "
                        "killed (its job's lease expires, the hub runs it again)")
                    self.backend.request_stop(worker, force=True)

            wanted = ok and (unit.always_on or (pending > 0 and now - self.pending_since.get(label, now) >= unit.start_delay_s))
            status, started = "idle", False
            if not current and wanted and not self.stopping:
                readiness = f"failed: {problem}" if problem else self.backend.ready(unit, snapshot)
                if readiness == "ready":
                    tag = version[:6] + self.env_hash[:4]
                    why = "replacing an outdated one" if former else f"{pending} job(s) waiting"
                    log(f"{label}: starting its worker {tag} ({why})")
                    try:
                        env = {**self.worker_env_base(), **self.unit_env(unit),
                               "JARVIS_NODE_NAME": unit.node(self.config.name, tag)}
                        self.backend.start(unit, snapshot, version, env, self.env_hash, tag)
                        self.last_activity[label] = now
                        started = True
                    except Exception as e:
                        log(f"{label}: not started: {e}")
                else:
                    status = readiness

            for worker in former:
                changed = worker["version"] != version or not ok
                if self.stopping or changed or started or current or not wanted:
                    why = ("agent stopping" if self.stopping else "not the hub's version" if not version_ok
                           else "offers changed or code updated" if changed else "env changed")
                    log(f"{label}: stopping {worker['id']} ({why}; running jobs finish first)")
                    self.backend.request_stop(worker)

            for worker in current:
                idle = now - self.last_activity.get(label, now) > self.config.idle_stop_s
                if self.stopping or (idle and not unit.always_on and not busy.get(worker["node"])):
                    log(f"{label}: stopping {worker['id']} ({'agent stopping' if self.stopping else 'idle'}; "
                        "running jobs finish first)")
                    self.backend.request_stop(worker)
                else:
                    status = "running"
            if started:
                status = "running"
            elif draining and status == "idle":
                status = "draining"
            elif problem and status == "idle":
                status = f"failed: {problem}"
            units_state[label] = {
                "queues": unit.queues, "offers": unit.offer, "note": unit.note or None, "max": unit.max,
                "always_on": unit.always_on, "start_delay_s": unit.start_delay_s, "pending": pending,
                "status": status, "busy": sum(busy.values()),
                "jobs": sorted({i for ids in jobs.values() for i in ids}),   # the node window's Jobs page
            }

        workers = self.backend.workers()
        self.snapshots.prune({w["snapshot"] for w in workers if w.get("snapshot")})
        self.backend.cleanup()
        offered = [u for u in self.units.values() if not str(units_state[u.label]["status"]).startswith("failed")]
        state = {
            "name": self.config.name,
            "mode": self.backend.mode,
            "version": snapshot and snapshot["version"],
            "hub_version": (hub or {}).get("version"),
            "version_ok": version_ok,
            "update": self.update_note or None,
            "queues": sorted({q for u in offered for q in u.queues}) if version_ok and not self.stopping else [],
            "capabilities": {u.capability: u.offer for u in offered},
            # Piper voices of the tts capability, with their language (the hub lists them)
            "voices": (self.voices if any(u.capability == "tts" for u in offered) else [])
                      + (self.clone_voices if any(u.capability == "clone" for u in offered) else []),
            "engines": self.engines,
            "cpu": self.cpu or None,   # the CPU ceiling it runs under (the windows show it)
            "limits": {"cpu_cores": self.config.cpu_cores, "memory_gb": self.config.memory_gb,
                       "gpu_memory_gb": self.config.gpu_memory_gb, "rest_between_jobs_s": self.config.rest_between_jobs_s},
            "units": units_state,
            "workers": [{k: w.get(k) for k in ("id", "unit", "node", "since", "stopping_since")} for w in workers],
            "tunnel": bool(self.config.tunnel),
            "leaving": self.draining,   # since when it leaves once its running jobs are done
            "started_at": self.started_at,
            "updated_at": now_iso(),
        }
        try:
            redis.call("SET", NODE_KEY.format(name=self.config.name), json.dumps(state),
                       "EX", str(int(self.config.check_interval_s * 3 + 10)))
        except (OSError, ConnectionError, RuntimeError):
            self.redis = None
        return state

    def watched(self) -> str:
        return files_hash(Path(__file__).resolve(), self.config.path, self.config.hub_env)

    def reload_if_changed(self, watched: str) -> None:
        if self.stopping or self.watched() == watched:
            return
        log("agent code, configuration or hub env changed: restarting it (workers kept; a changed env restarts them)")
        if self.redis:
            self.redis.close()
        self.backend.builder.shutdown(wait=False, cancel_futures=True)
        os.execv(sys.executable, [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]])

    def run(self) -> None:
        watched = self.watched()

        def stop(signum, frame):
            self.stopping = self.signalled = True

        self.cpu = apply_cpu_ceiling(self.config)   # first: every worker started afterwards is under it
        self.ollama_threads = None
        self.env_hash = self.compute_env_hash()      # its thread caps are part of the workers' env
        log(f"CPU ceiling: {self.cpu['percent']} % of {self.cpu['cores']} cores, "
            f"{'hard' if self.cpu['hard'] else 'NOT hard'} ({self.cpu['how']}); threads at most {self.cpu['threads']}")
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)   # Windows: how stop_process stops it
        if WINDOWS:
            signal.signal(signal.SIGBREAK, stop)
        log(f"agent of {self.config.name} ({self.backend.mode}): {', '.join(self.units)}")
        while True:
            try:
                self.check_drain()
                self.tick()
                if not any(b.running() for b in self.backend.builds.values()):
                    self.reload_if_changed(watched)
            except Exception as e:
                log(f"error: {e}")
            if self.stopping and not self.backend.workers():
                break
            time.sleep(1 if self.stopping else self.config.check_interval_s)
        self.backend.builder.shutdown(wait=False, cancel_futures=True)
        if self.redis:
            try:
                self.redis.call("DEL", NODE_KEY.format(name=self.config.name))
            except Exception:
                pass
        if self.draining:
            left_file(self.config).touch()
            drain_file(self.config).unlink(missing_ok=True)
            log("left the fleet: its jobs are done. Not started again until started by hand "
                "(scripts/fleet-worker.sh start, or Connect in the window)")
        log("agent stopped, its workers too")

    def check_drain(self) -> None:
        """drain asked (its file): no new job, running ones finish without a time limit, then it leaves;
        the file gone before that: it takes jobs again."""
        asked = drain_file(self.config).exists()
        if asked and not self.draining:
            try:
                self.draining = json.loads(drain_file(self.config).read_text()).get("since") or now_iso()
            except (OSError, ValueError):
                self.draining = now_iso()
            self.stopping = True
            log("leaving the fleet: no new job; running jobs finish (no time limit), then the agent stops")
        elif not asked and self.draining:
            self.draining = None
            self.stopping = self.signalled
            log("leaving cancelled: taking jobs again")


TUNNEL_GAP_S = 60   # a tunnel without its Redis port that long is restarted


def tunnel_command(tunnel: dict) -> list:
    """ssh -N with the forwards: Redis, Postgres, and the S3 storage when s3_port is set."""
    forwards = ["-L", f"127.0.0.1:{tunnel['redis_port']}:{tunnel['remote_redis']}",
                "-L", f"127.0.0.1:{tunnel['postgres_port']}:{tunnel['remote_postgres']}"]
    if tunnel.get("s3_port"):
        forwards += ["-L", f"127.0.0.1:{tunnel['s3_port']}:{tunnel['remote_s3']}"]
    if int(tunnel.get("port") or 22) != 22:
        forwards += ["-p", str(int(tunnel["port"]))]
    return ["ssh", "-N", "-i", tunnel["key"], "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={tunnel['known_hosts']}",
            "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
            *forwards, tunnel["target"]]


# endregion

# region Commands


def agent_pidfile(config: Config) -> Path:
    return config.state_dir / "run" / "agent.pid"


def drain_file(config: Config) -> Path:
    """Asks the running agent to leave once its jobs are done (command drain)."""
    return config.state_dir / "run" / "drain.json"


def left_file(config: Config) -> Path:
    """This server left the fleet: not started again (ensure, the service at boot) until started by hand."""
    return config.state_dir / "left"


def autostart_off_file(config: Config) -> Path:
    """Not started with the computer (the window's 'Start with this computer' unticked): after a reboot it
    stays stopped until started by hand. Crashes are still restarted until then."""
    return config.state_dir / "no-autostart"


def started_file(config: Config) -> Path:
    """Touched at each start of the agent: the first start since the computer started finds it older."""
    return config.state_dir / "run" / "started"


def boot_time() -> float | None:
    """When the computer started (epoch seconds); None when unknown (then autostart cannot be turned off)."""
    try:
        if WINDOWS:
            import ctypes
            ctypes.windll.kernel32.GetTickCount64.restype = ctypes.c_uint64
            return time.time() - ctypes.windll.kernel32.GetTickCount64() / 1000
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, ValueError, AttributeError):
        pass
    return None


def held_at_boot(config: Config) -> bool:
    """A start the computer made (cron, the scheduled task, the service at boot) while autostart is off: the
    agent's first start since the computer started. It is not started and is marked as left, so it waits
    for Connect / start. Every start, held or not, is recorded (started_file)."""
    started, boot = started_file(config), boot_time()
    first = boot is not None and (not started.exists() or started.stat().st_mtime < boot)
    started.parent.mkdir(parents=True, exist_ok=True)
    started.touch()   # the next start since the computer started (Connect, a crash) is not held
    if first and autostart_off_file(config).exists():
        left_file(config).touch()
        print(f"autostart off ({autostart_off_file(config)}): not started with the computer; start it by hand")
        return True
    return False


def command_ensure(config: Config, config_path: Path, rejoin: bool = False) -> int:
    if rejoin:   # started by hand (start, Connect): joins again after a leave
        left_file(config).unlink(missing_ok=True)
        drain_file(config).unlink(missing_ok=True)
    elif left_file(config).exists():
        print(f"left the fleet ({left_file(config)}): start it by hand to join again")
        return 0
    pidfile = agent_pidfile(config)
    if pidfile.exists() and pid_alive(int(pidfile.read_text()), "jarvis_node.py"):
        return 0
    if node_service_for(config_path):   # an old cron entry: systemd starts it (or it left the fleet)
        print(f"started by {NODE_UNIT.name}, not here")
        return 0
    if rejoin:
        started_file(config).touch()
    elif held_at_boot(config):
        return 0
    rotate_logs(config.state_dir / "logs", config.log_max_mb)
    python = sys.executable
    if WINDOWS and Path(python).name.lower() == "pythonw.exe":   # the scheduled task's: no console to stop it with
        python = str(Path(python).with_name("python.exe"))
    pid = start_detached([python, str(Path(__file__).resolve()), "run", "-c", str(config_path)],
                         config.state_dir / "logs" / "agent.log")
    pidfile.write_text(str(pid))
    print(f"agent started (pid {pid}, logs {config.state_dir / 'logs' / 'agent.log'})")
    return 0


def comfy_flags_file(config: Config) -> Path:
    """Extra flags scripts/start-comfyui.sh / .ps1 add: the node's GPU limit (--reserve-vram, --cpu)."""
    engines = Path(os.getenv("JARVIS_ENGINES_DIR") or config.repository / "engines")
    return engines / "ComfyUI" / ".jarvis-flags"


def gpu_plan(config: Config, found: list) -> dict:
    """What the GPU limit asks of ComfyUI and Ollama: {"comfy": flags, "ollama_overhead": bytes | None}."""
    limit = node_limits(config)["gpu_memory"]
    total = max((g["memory"] for g in found), default=0)
    if limit is None or not total:
        return {"comfy": [], "ollama_overhead": None, "total": total}
    if limit == 0:
        return {"comfy": ["--cpu"], "ollama_overhead": None, "total": total}
    reserve = max(0, total - limit)   # what the engines leave alone
    return {"comfy": ["--reserve-vram", f"{reserve / 1024 ** 3:.1f}"] if reserve else [],
            "ollama_overhead": reserve or None, "total": total}


def command_limits(config: Config) -> int:
    """Applies the node's limits to what the agent does not start itself: jarvis.slice (CPU and RAM, sudo),
    ComfyUI (its GPU memory: restarted with --reserve-vram or --cpu) and Ollama (OLLAMA_GPU_OVERHEAD, sudo on
    Linux). The agent applies the rest by itself when it reloads (a user scope, a Windows job)."""
    limits = node_limits(config)
    plan = gpu_plan(config, gpus(config.comfyui_url))
    print(f"CPU: {limits['percent']} % of {os.cpu_count()} cores; RAM: "
          + (f"{limits['memory'] / 1024 ** 3:.1f} GB" if limits["memory"] else "no limit") + "; GPU: "
          + ("all" if limits["gpu_memory"] is None else "off" if limits["gpu_memory"] == 0
             else f"{limits['gpu_memory'] / 1024 ** 3:.1f} GB of {plan['total'] / 1024 ** 3:.1f}"))
    code = 0
    if not WINDOWS and jarvis_slice() and shutil.which("systemctl"):
        quota = limits["percent"] * (os.cpu_count() or 1)
        memory = str(limits["memory"]) if limits["memory"] else "infinity"
        done = subprocess.run(["sudo", "systemctl", "set-property", "jarvis.slice", f"CPUQuota={quota}%",
                               f"MemoryMax={memory}"])
        print("jarvis.slice: " + ("set" if done.returncode == 0 else "NOT set (sudo refused)"))
        code |= done.returncode
    flags = comfy_flags_file(config)
    if flags.parent.is_dir():
        old = flags.read_text().strip() if flags.exists() else ""
        new = " ".join(plan["comfy"])
        if new != old:
            if new:
                flags.write_text(new + "\n")
            else:
                flags.unlink(missing_ok=True)
            print(f"ComfyUI: {new or 'no extra flag'}; restarting it")
            if not WINDOWS and shutil.which("systemctl"):
                subprocess.run(["systemctl", "restart", "jarvis-comfyui.service"])   # polkit: no sudo
            else:
                print("  restart ComfyUI yourself for it to take effect")
    overhead = plan["ollama_overhead"]
    if WINDOWS:
        subprocess.run(["setx", "OLLAMA_GPU_OVERHEAD", str(overhead or 0)], capture_output=True)
        print("Ollama: OLLAMA_GPU_OVERHEAD set for your user; quit and start Ollama again for it to take effect")
    elif shutil.which("systemctl") and run(["systemctl", "cat", "ollama.service"], 10).returncode == 0:
        dropin = Path("/etc/systemd/system/ollama.service.d/jarvis-gpu.conf")
        wanted = f"[Service]\nEnvironment=OLLAMA_GPU_OVERHEAD={overhead}\n" if overhead else ""
        current = dropin.read_text() if dropin.exists() else ""
        if wanted != current:
            script = (f"mkdir -p {dropin.parent} && printf '%s' '{wanted}' > {dropin}" if wanted
                      else f"rm -f {dropin}") + " && systemctl daemon-reload && systemctl restart ollama.service"
            done = subprocess.run(["sudo", "sh", "-c", script])
            print("Ollama: " + ("GPU memory set, restarted" if done.returncode == 0 else "NOT set (sudo refused)"))
            code |= done.returncode
    return 1 if code else 0


def command_drain(config: Config, cancel: bool = False, wait: bool = False) -> int:
    pidfile = agent_pidfile(config)
    running = pidfile.exists() and pid_alive(int(pidfile.read_text() or 0), "jarvis_node.py")
    if cancel:
        if not drain_file(config).exists():
            print("not leaving")
            return 0
        drain_file(config).unlink()
        print("leaving cancelled: it takes jobs again" if running else "leaving cancelled")
        return 0
    if not running:
        left_file(config).touch()
        print("agent not running: it stays stopped (left the fleet) until started by hand")
        return 0
    drain_file(config).parent.mkdir(parents=True, exist_ok=True)
    if not drain_file(config).exists():
        drain_file(config).write_text(json.dumps({"since": now_iso()}))
    print("leaving: no new job from now on; it leaves once its running jobs are done (no time limit)")
    if not wait:
        return 0
    pid = int(pidfile.read_text())
    while pid_alive(pid, "jarvis_node.py"):
        if not drain_file(config).exists() and not left_file(config).exists():
            print("leaving cancelled")
            return 1
        time.sleep(5)
    print("left the fleet" if left_file(config).exists() else "agent stopped")
    return 0


def command_stop(config: Config) -> int:
    pidfile = agent_pidfile(config)
    if not (pidfile.exists() and pid_alive(int(pidfile.read_text()), "jarvis_node.py")):
        print("agent not running")
        return 0
    pid = int(pidfile.read_text())
    stop_process(pid)
    print(f"stopping (running jobs finish first, up to {int(config.stop_timeout_s)}s)...")
    deadline = time.time() + config.stop_timeout_s + 60
    while time.time() < deadline and pid_alive(pid, "jarvis_node.py"):
        time.sleep(2)
    print("stopped" if not pid_alive(pid, "jarvis_node.py") else "still stopping")
    return 0


def command_status(config: Config) -> int:
    agent = Agent(config)
    pidfile = agent_pidfile(config)
    alive = pidfile.exists() and pid_alive(int(pidfile.read_text()), "jarvis_node.py")
    print(f"server {config.name}, mode {agent.backend.mode}, agent {'running' if alive else 'not running'}")
    try:
        state = json.loads(agent.connect().call("GET", NODE_KEY.format(name=config.name)) or "null")
    except Exception as e:
        state = None
        print(f"Redis unreachable: {e}")
    print(json.dumps(state, indent=2) if state else "workers: " + json.dumps(agent.backend.workers(), indent=2))
    return 0


def command_check(config: Config) -> int:
    agent = Agent(config)
    versions = load_code_version(config.repository)
    print(f"server: {config.name}  mode: {agent.backend.mode}  capabilities: {', '.join(agent.units)}")
    print(f"clone: {config.repository}  version {versions.code_version(config.repository)}")
    print(f"hub env: {config.hub_env} ({'found' if config.hub_env.exists() else 'MISSING'}, {config.hub_env_kind})")
    failed = 0
    agent.ensure_tunnel()
    try:
        hub = json.loads(agent.connect().call("GET", HUB_KEY) or "null")
        print(f"Redis {agent.redis_address()}: ok, hub version {hub and hub.get('version')}"
              + ("" if not hub or hub.get("version") == versions.code_version(config.repository)
                 else "  DIFFERENT from this clone (update it)"))
    except Exception as e:
        print(f"Redis {agent.redis_address()}: FAILED ({e})")
        failed = 1
    agent.detect(force=True)
    for unit in agent.units.values():
        print(f"  {unit.label}: {', '.join(unit.offer) or 'nothing'}" + (f"  [{unit.note}]" if unit.note else ""))
    return failed


def command_init(args) -> int:
    state = Path(os.path.expanduser(args.state_dir))
    state.mkdir(parents=True, exist_ok=True)
    os.chmod(state, 0o700)
    key = state / "tunnel_key"
    if args.hub_host and not key.exists():
        made = run(["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(key), "-C", f"jarvis-node-{args.name}"], 60)
        if made.returncode != 0:
            print(made.stderr, file=sys.stderr)
            return 1
    known = state / "known_hosts"
    if args.hub_host and not known.exists():
        scan = run(["ssh-keyscan", "-t", "ed25519", args.hub_host], 30)
        if not scan.stdout.strip():
            print(f"ssh-keyscan {args.hub_host} failed: {scan.stderr.strip()}", file=sys.stderr)
            return 1
        known.write_text(scan.stdout)
    config = state / "jarvis_node.toml"
    if not config.exists():
        text = (AGENT_DIR / "examples" / f"{args.example}.toml").read_text()
        text = re.sub(r'^name = ".*?"', f'name = "{args.name}"', text, count=1, flags=re.M)
        if args.hub_host:
            text = text.replace("hub.example.lan", args.hub_host)
        text = text.replace("~/.jarvis-node", args.state_dir)
        config.write_text(text)
    steps = [f"Server {args.name}: {state}"]
    if args.hub_host:
        steps.append(f"""1. On the hub, add this line to /home/tunnel/.ssh/authorized_keys:
   {authorized_line((state / 'tunnel_key.pub').read_text(), args.name)}""")
    steps.append(f"""2. On the hub: fleet/jarvis_node.py worker-env --hub-env .env > worker.env, copied to
   {state / 'worker.env'} (chmod 600)
3. Edit {config} (capabilities; repository: a dedicated clone, installed with its engines)
4. {Path(__file__).resolve()} check -c {config}, then run (or ensure)""")
    print("\n".join(steps))
    return 0


def command_worker_env(args) -> int:
    env, dropped, warnings = worker_env_from_hub(read_env_file(Path(os.path.expanduser(args.hub_env))))
    serious = [w for w in warnings if "credentials" in w or "administration" in w]
    if serious and not args.allow_owner_credentials:
        print("\n".join(serious) + "\nSet up the restricted users first, or pass --allow-owner-credentials.",
              file=sys.stderr)
        return 1
    for warning in warnings:
        print(f"# note: {warning}", file=sys.stderr)
    if dropped:
        print(f"# Not given to workers: {', '.join(dropped)}", file=sys.stderr)
    print("# Workers of the fleet's other servers (fleet/jarvis_node.py worker-env): chmod 600")
    for key, value in env.items():
        print(f"{key}={value}")
    return 0


# A join code: what a new server needs to join one hub, in one line made on the hub
# (scripts/fleet-hub.sh add-worker): its own tunnel key, the hub's SSH host keys (no trust on
# first use), the workers' env (restricted users). It holds secrets: pass it like a password.
JOIN_PREFIX = "jvj1."
JOIN_FIELDS = ("name", "hub", "port", "user", "known_hosts", "key", "worker_env")
FLEET_PORTS = {"redis": 16379, "postgres": 15432, "s3": 3900}   # on the hub, 127.0.0.1 (compose.fleet*.yaml)


def authorized_line(public_key: str, name: str, s3_port: int = FLEET_PORTS["s3"]) -> str:
    """The hub's authorized_keys line of a server: port forwarding to Redis, Postgres, S3 only."""
    kind, body = public_key.split()[:2]
    opens = ",".join(f'permitopen="127.0.0.1:{p}"' for p in (FLEET_PORTS["redis"], FLEET_PORTS["postgres"], s3_port))
    return f'restrict,port-forwarding,command="/bin/false",{opens} {kind} {body} jarvis-node-{name}'


def encode_join(payload: dict) -> str:
    raw = zlib.compress(json.dumps(payload, separators=(",", ":")).encode(), 9)
    return JOIN_PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_join(code: str) -> dict:
    code = "".join(code.split())
    if not code.startswith(JOIN_PREFIX):
        raise ValueError(f"not a JARVIS join code (it starts with {JOIN_PREFIX})")
    body = code[len(JOIN_PREFIX):]
    try:
        payload = json.loads(zlib.decompress(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))))
    except (ValueError, zlib.error) as e:
        raise ValueError(f"damaged join code (copied whole?): {e}") from None
    missing = [k for k in JOIN_FIELDS if not payload.get(k)]
    if missing:
        raise ValueError(f"join code without {', '.join(missing)}")
    return payload


def host_keys(host: str, port: int, ssh_dir: Path = Path("/etc/ssh")) -> list[str]:
    """known_hosts lines of this machine's SSH server, ed25519 first."""
    name = host if port == 22 else f"[{host}]:{port}"
    files = sorted(ssh_dir.glob("ssh_host_*_key.pub"), key=lambda f: ("ed25519" not in f.name, f.name))
    return [f"{name} {' '.join(f.read_text().split()[:2])}" for f in files]


def s3_through_tunnel(env: dict) -> bool:
    """The workers' S3 endpoint is a compose service of the hub (no dot: garage, r2s-garage): through the tunnel."""
    if env.get("JARVIS_STORAGE_BACKEND") not in ("s3", "presigned"):
        return False
    host = urlsplit(env.get("JARVIS_S3_ENDPOINT_URL", "")).hostname or ""
    return "." not in host or host in ("127.0.0.1", "localhost")


def command_join_code(args) -> int:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", args.name or ""):
        print("--name: letters, digits, '.', '_', '-' only", file=sys.stderr)
        return 1
    hub_env = read_env_file(Path(os.path.expanduser(args.hub_env)))
    env, _, warnings = worker_env_from_hub(hub_env, presigned=True)
    blocking = [w for w in warnings if "credentials" in w or "administration" in w or "storage is local" in w]
    if blocking:
        print("\n".join(blocking), file=sys.stderr)
        return 1
    keys = host_keys(args.hub_host, args.ssh_port, Path(args.ssh_dir))
    if not keys:
        print(f"No SSH host key in {args.ssh_dir}: is the SSH server installed?", file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory() as tmp:
        key = Path(tmp) / "key"
        made = run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key), "-C", f"jarvis-node-{args.name}"], 60)
        if made.returncode != 0:
            print(made.stderr, file=sys.stderr)
            return 1
        private, public = key.read_text(), (Path(tmp) / "key.pub").read_text()
    s3_port = int(hub_env.get("JARVIS_FLEET_S3_PORT") or FLEET_PORTS["s3"])
    payload = {"v": 1, "name": args.name, "hub": args.hub_host, "port": args.ssh_port, "user": args.ssh_user,
               "known_hosts": keys, "key": private, "worker_env": env,
               "s3_tunnel": s3_port if s3_through_tunnel(env) else 0}
    print(json.dumps({"authorized_line": authorized_line(public, args.name, s3_port), "code": encode_join(payload)}))
    return 0


def toml_key(key) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", str(key)) else json.dumps(str(key))


def toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{toml_key(k)} = {toml_value(v)}" for k, v in value.items()) + " }"
    return json.dumps(str(value))


def write_config(path: Path, config: dict, header: str) -> None:
    if path.suffix == ".json":
        path.write_text(json.dumps(config, indent=2) + "\n")
        return
    lines = [f"# {line}" for line in header.splitlines()]
    for section, values in config.items():
        lines += ["", f"[{section}]"] + [f"{toml_key(k)} = {toml_value(v)}" for k, v in values.items()]
    path.write_text("\n".join(lines) + "\n")


def names(value: str | None) -> list[str]:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


def port_free(port: int) -> bool:
    """Nothing listens on 127.0.0.1:port (a tunnel can open its local end there)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def local_port(preferred: int, taken: set) -> int:
    """preferred when free here, else preferred + 10000, + 10001, ...; added to taken."""
    for port in [preferred, *range(preferred + 10000, preferred + 10100)]:
        if port < 65536 and port not in taken and port_free(port):
            taken.add(port)
            return port
    raise RuntimeError(f"no free local port near {preferred} for the tunnel")


def command_join(args) -> int:
    code = Path(os.path.expanduser(args.code_file)).read_text() if args.code_file else args.code
    if not code:
        print("join: --code <join code> or --code-file <file>", file=sys.stderr)
        return 1
    try:
        payload = decode_join(code)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    capabilities = {}
    if args.llm:
        capabilities["llm"] = {"max": args.llm_max, "models": names(args.llm)}
    if args.comfy_templates:
        capabilities["comfy"] = {"max": args.comfy_max, "templates": names(args.comfy_templates), "raw": args.raw}
    if args.tts:
        capabilities["tts"] = {"max": 1, "memory": "4g"}
    if args.stt:
        capabilities["stt"] = {"max": 1, "memory": "4g"}
    if getattr(args, "clone", False):
        capabilities["clone"] = {"max": 1, "memory": "10g"}
    if getattr(args, "studio", None):
        capabilities["studio"] = {"max": 1, "memory": "14g", "packs": names(args.studio)}
    if not capabilities:
        print("join: nothing offered (--llm, --comfy-templates, --tts, --stt, --clone, --studio)", file=sys.stderr)
        return 1
    state = Path(os.path.expanduser(args.state_dir))
    for folder in (state, state / "run", state / "logs"):
        folder.mkdir(parents=True, exist_ok=True)
    os.chmod(state, 0o700)

    def secret(path: Path, text: str) -> None:
        path.touch(mode=0o600)
        os.chmod(path, 0o600)
        path.write_text(text, newline="\n")   # Windows: OpenSSH reads no CRLF key

    secret(state / "tunnel_key", payload["key"] if payload["key"].endswith("\n") else payload["key"] + "\n")
    (state / "known_hosts").write_text("\n".join(payload["known_hosts"]) + "\n", newline="\n")
    secret(state / "worker.env", f"# Hub {payload['hub']}: from the join code of {payload['name']}\n"
           + "".join(f"{k}={v}\n" for k, v in payload["worker_env"].items()))
    # Another hub, or a new key: the old tunnel goes (the agent starts the new one)
    tunnel_pid = state / "run" / "tunnel.pid"
    if tunnel_pid.exists():
        pid = int(tunnel_pid.read_text() or 0)
        if pid_alive(pid, str(state / "tunnel_key")):
            stop_process(pid, force=True)
        tunnel_pid.unlink()

    # Local ends of the tunnel: the usual ports, or free ones when this machine already uses them
    # (a hub of its own on it publishes 16379 and 15432: the workers would reach that one instead)
    taken: set[int] = set()
    tunnel = {"target": f"{payload['user']}@{payload['hub']}", "port": int(payload["port"]),
              "key": str(state / "tunnel_key"), "known_hosts": str(state / "known_hosts"),
              "redis_port": local_port(FLEET_PORTS["redis"], taken),
              "postgres_port": local_port(FLEET_PORTS["postgres"], taken)}
    if payload.get("s3_tunnel"):
        tunnel.update(s3_port=local_port(13900, taken), remote_s3=f"127.0.0.1:{int(payload['s3_tunnel'])}")
    config = {
        "node": {"name": payload["name"], "mode": args.mode, "repository": str(Path(args.repository).resolve()),
                 "state_dir": str(state), "hub_env": str(state / "worker.env"), "idle_stop_s": 600,
                 "stop_timeout_s": 1800, "auto_update": True},
        "tunnel": tunnel,
        "engines": {"ollama_url": args.ollama_url, "comfyui_url": args.comfyui_url},
        "capabilities": capabilities,
    }
    if getattr(args, "python", None):
        config["process"] = {"python": args.python}
    has_toml = importlib.util.find_spec("tomllib") is not None
    path = state / ("jarvis_node.toml" if has_toml else "jarvis_node.json")   # 3.10: no TOML reader
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".bak"))
    write_config(path, config, f"Server {payload['name']} of the hub {payload['hub']}: written by "
                 "scripts/fleet-worker.sh / .ps1 (fleet/jarvis_node.py join).\nRun it again to change it; "
                 "the previous version is kept as .bak.")
    print(json.dumps({"config": str(path), "name": payload["name"], "hub": payload["hub"],
                      "worker_env": {k: payload["worker_env"].get(k, "") for k in (
                          "JARVIS_OLLAMA_DEFAULT_MODEL", "JARVIS_PIPER_DEFAULT_VOICE", "JARVIS_WHISPER_MODEL")}}))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["run", "ensure", "stop", "drain", "status", "check", "limits", "init",
                                            "worker-env", "join-code", "join"])
    parser.add_argument("--rejoin", action="store_true", help="ensure: started by hand, joins again after a leave")
    parser.add_argument("--cancel", action="store_true", help="drain: take jobs again")
    parser.add_argument("--wait", action="store_true", help="drain: until it has left")
    parser.add_argument("-c", "--config", default=os.getenv("JARVIS_NODE_CONFIG", "~/.jarvis-node/jarvis_node.toml"))
    parser.add_argument("--name", help="init, join-code: the server's name (init: default the host name)")
    parser.add_argument("--example", choices=["gpu-server", "laptop", "hub"], default="gpu-server", help="init")
    parser.add_argument("--hub-host", help="init, join-code: the hub's address (SSH tunnel)")
    parser.add_argument("--state-dir", default="~/.jarvis-node", help="init, join")
    parser.add_argument("--hub-env", help="worker-env, join-code: the hub's .env")
    parser.add_argument("--ssh-port", type=int, default=22, help="join-code: the hub's SSH port")
    parser.add_argument("--ssh-user", default="tunnel", help="join-code: the hub's tunnel user")
    parser.add_argument("--ssh-dir", default="/etc/ssh", help="join-code: the hub's SSH host keys")
    parser.add_argument("--code", help="join: the join code")
    parser.add_argument("--code-file", help="join: a file holding the join code")
    parser.add_argument("--repository", default=str(DEFAULT_REPOSITORY), help="join: this server's clone")
    parser.add_argument("--mode", choices=["auto", "docker", "process"], default="auto", help="join: how workers run")
    parser.add_argument("--llm", help="join: Ollama models offered, comma-separated")
    parser.add_argument("--llm-max", type=int, default=1, help="join: LLM jobs at once")
    parser.add_argument("--comfy-templates", help="join: ComfyUI templates offered, comma-separated")
    parser.add_argument("--comfy-max", type=int, default=1, help="join: ComfyUI jobs at once")
    parser.add_argument("--raw", action="store_true", help="join: also raw ComfyUI workflows (admin keys)")
    parser.add_argument("--tts", action="store_true", help="join: offer text to speech")
    parser.add_argument("--clone", action="store_true",
                        help="join: offer voice cloning (Chatterbox: ~3 GB of models, PyTorch; slow on CPU)")
    parser.add_argument("--studio", nargs="?", const="auto", metavar="PACKS",
                        help="join: offer studio voices, high quality and slow (auto: those downloaded, or pocket,qwen,voxcpm,ming)")
    parser.add_argument("--stt", action="store_true", help="join: offer speech to text")
    parser.add_argument("--python", help="join: the Python of process-mode workers' virtualenv (default: this one)")
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434", help="join: this server's Ollama")
    parser.add_argument("--comfyui-url", default="http://127.0.0.1:8188", help="join: this server's ComfyUI")
    parser.add_argument("--allow-owner-credentials", action="store_true",
                        help="worker-env: without the workers' restricted users (not recommended)")
    args = parser.parse_args()
    if args.command == "init":
        args.name = args.name or socket.gethostname().split(".")[0]
        return command_init(args)
    if args.command == "join-code":
        if not (args.name and args.hub_host and args.hub_env):
            parser.error("join-code: --name, --hub-host and --hub-env")
        return command_join_code(args)
    if args.command == "join":
        return command_join(args)
    if args.command == "worker-env":
        if not args.hub_env:
            parser.error("worker-env: --hub-env <the hub's .env>")
        return command_worker_env(args)
    config_path = Path(os.path.expanduser(args.config)).resolve()
    config = Config(config_path)
    for folder in ("run", "logs"):
        (config.state_dir / folder).mkdir(parents=True, exist_ok=True)
    os.chmod(config.state_dir, 0o700)
    if args.command == "run":
        pidfile = agent_pidfile(config)
        if pidfile.exists() and int(pidfile.read_text() or 0) != os.getpid() and pid_alive(int(pidfile.read_text()), "jarvis_node.py"):
            print("an agent already runs for this state_dir", file=sys.stderr)
            return 1
        if os.getenv("INVOCATION_ID"):   # started by systemd: no ensure to rotate the logs first
            if held_at_boot(config):     # at boot with autostart off (exit 0: no restart)
                return 0
            rotate_logs(config.state_dir / "logs", config.log_max_mb)
        pidfile.write_text(str(os.getpid()))
        if WINDOWS:   # Ctrl-C stops it (stop_process), whoever started it
            import ctypes
            ctypes.windll.kernel32.SetConsoleCtrlHandler(None, 0)
        Agent(config).run()
        return 0
    return {"ensure": lambda: command_ensure(config, config_path, args.rejoin), "stop": lambda: command_stop(config),
            "drain": lambda: command_drain(config, args.cancel, args.wait),
            "status": lambda: command_status(config), "check": lambda: command_check(config),
            "limits": lambda: command_limits(config)}[args.command]()


if __name__ == "__main__":
    sys.exit(main())
