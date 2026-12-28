#!/usr/bin/env python3
"""
fleet/jarvis_node_gui.py: a desktop window to manage this AI server's part of the JARVIS fleet.
Linux and Windows (Tk, standard library only; Linux needs the python3-tk package).

  Connection     agent running or not, tunnel, hub, versions, what each capability does now;
                 Connect (joins: agent + autostart) / Disconnect (leaves: running jobs finish
                 first, autostart removed); join another hub with a join code
  Models         Ollama models installed here: pull, delete, choose which ones are offered;
                 ComfyUI model packs (sd15, sdxl, animatediff, qwen21, ace15, wan22) and Piper voices: download
  Capabilities   llm / comfy / tts / stt: on or off, jobs at once, always on, ComfyUI templates
                 (Save writes the configuration; the running agent reloads it by itself)
  Log            the agent's log, and the output of what this window ran

Started by scripts/fleet-gui.sh / scripts/fleet-gui.ps1, or as the standalone app
(packaging/build_node_app.py). On a machine not set up yet it offers the first-run setup: a join code,
then git, a clone and scripts/fleet-worker.sh / .ps1 install, which this window manages afterwards.
"""

import base64
import importlib.util
import json
import os
import queue
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))  # the standalone app (packaging/build_node_app.py)
HERE = Path(getattr(sys, "_MEIPASS", None) or Path(__file__).resolve().parent)  # the app: its bundle folder
APP_HOME = Path(os.path.expanduser(os.getenv("JARVIS_NODE_STATE") or "~/.jarvis-node"))
# The clone the scripts, engines and pins come from when no configuration names one: this checkout, or for
# the app the one its first-run setup makes in the agent's folder.
ROOT = APP_HOME / "repository" if FROZEN else HERE.parent
AGENT_PATH = HERE / "jarvis_node.py"
WINDOWS = os.name == "nt"
REPOSITORY_URL = os.getenv("JARVIS_REPOSITORY_URL") or "https://github.com/CyrilGendarme/Self-Hosted-AI-Server.git"
APP_VERSION = (HERE / "app_version.txt").read_text().strip() if (HERE / "app_version.txt").is_file() else "source"
REFRESH_MS = 5000
COMFY_PACKS = {  # scripts/download-comfy-models.*: name -> (versions.env file key, what for)
    "sd15": ("SD15_FILE", "SD 1.5, ~2 GB: images, edits (txt2img_sd15, img2img_sd15)"),
    "sdxl": ("SDXL_FILE", "SDXL, ~6.5 GB: high-quality images (txt2img_sdxl)"),
    "animatediff": ("ANIMATEDIFF_FILE", "AnimateDiff, ~1.8 GB + SD 1.5: video (animatediff_*)"),
    "qwen21": (None, "Qwen-Image 2.1 Turbo, ~17 GB: storyboards (qwen21, qwen21_edit)"),
    "ace15": (None, "ACE-Step 1.5 Turbo, ~10 GB: music, background tracks and songs (ace15_music)"),
    "wan22": (None, "Wan 2.2 TI2V 5B, ~18 GB: video from text or a character image (wan22_5b)"),
    "wan22_14b": (None, "Wan 2.2 I2V A14B, ~31 GB: better character video, NVIDIA 24 GB+ (wan22_14b_i2v)"),
}

CAPABILITY_INFO = {  # capability -> (title, what it does)
    "llm": ("Chat", "Answers chat and completion requests with the Ollama models offered below."),
    "images": ("Images", "Runs the ComfyUI image templates: pictures from text, edits, storyboards."),
    "video": ("Video", "Runs the ComfyUI video templates: clips from text or a character image, short videos."),
    "music": ("Music", "Runs the ComfyUI music template: background tracks and songs."),
    "tts": ("Text to speech", "Reads text aloud with the Piper voices installed on this machine."),
    "stt": ("Speech to text", "Transcribes audio with Whisper. The model downloads itself on the first job."),
    "clone": ("Voice cloning", "Heavy: ~3.2 GB of models and PyTorch (~1 GB) on the first job, ~8 GB of RAM, "
                               "slow without a GPU."),
    "studio": ("Studio voices", "Higher quality voices, for long jobs: 1 to 7 times the length of the audio on a "
                                "fast processor. No GPU needed. Offers the packs downloaded below; "
                                "their packages (~2 GB) install by themselves."),
}
# Studio voices: pack -> (title, download, memory, time per minute of audio on 6 fast cores, languages)
STUDIO_PACK_INFO = {
    "pocket": ("Pocket TTS", "~0.7 GB", "3 GB", "1-2 min", "en, fr, de, es, it, pt, nl"),
    "qwen": ("Qwen3-TTS", "~4.5 GB", "6 GB", "~2 min", "en, fr, de, es, it, pt, ru, zh, ja, ko"),
    "voxcpm": ("VoxCPM2", "~5 GB", "12 GB", "4-7 min", "en, fr, nl, de, es, it, pt, pl, zh, ja, ko, hi"),
    "ming": ("Ming-3.0", "~3 GB", "10 GB", "~2 min", "en, fr, de, es, zh, ja, ko"),
}
PAGE_CAPABILITIES = {"chat": ("llm",), "images": ("images",), "video": ("video",), "music": ("music",),
                     "tts": ("tts",), "stt": ("stt",), "clone": ("clone",),
                     "studio": ("studio",)}
COMFY_KINDS = ("images", "video", "music")  # ComfyUI's capabilities: each offered, sized, kept on by itself

JOB_KEY = "jarvis:fleet:job:{id}"   # the hub's card of a job (jarvis/fleet.py job_card)
JOBS_LISTED = 200                   # waiting jobs read per queue (the oldest ones)
LOG_ONLY_S = 120                    # a job the hub does not show yet: started this recently (worker log)


def celery_job_id(raw: str) -> str | None:
    """The job id of a Celery message waiting in a queue (jarvis.run_job's first argument). Its other
    arguments (the lease token, the storage grants) are never read."""
    try:
        message = json.loads(raw)
        if (message.get("headers") or {}).get("task") != "jarvis.run_job":
            return None
        body = message["body"]
        if (message.get("properties") or {}).get("body_encoding") == "base64":
            body = base64.b64decode(body).decode()
        args = json.loads(body)[0]
        return str(args[0]) if args else None
    except (ValueError, KeyError, IndexError, TypeError):
        return None


WORKER_TASK_LINE = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)[,.]\d+: \w+/[\w-]+\] "
                              r"Task jarvis\.run_job\[([^\]]+)\] (\w+)")


def open_tasks(log: Path, tail_bytes: int = 256 * 1024) -> list[float]:
    """When the jobs a worker runs now started (epoch seconds, oldest first), from its Celery log: the
    tasks received and not finished since the worker last started ("ready")."""
    return [when for _, when in open_task_list(log, tail_bytes)]


def open_task_list(log: Path, tail_bytes: int = 256 * 1024) -> list[tuple[str, float]]:
    """open_tasks with the Celery task ids: [(task id, started)], oldest first."""
    try:
        with open(log, "rb") as f:
            f.seek(max(0, f.seek(0, 2) - tail_bytes))
            lines = f.read().decode(errors="replace").splitlines()
    except OSError:
        return []
    started = {}
    for line in lines:
        if line.endswith(" ready."):
            started.clear()
            continue
        m = WORKER_TASK_LINE.match(line)
        if not m:
            continue
        when, task, event = m.groups()
        if event == "received":
            started[task] = time.mktime(time.strptime(when, "%Y-%m-%d %H:%M:%S"))
        else:   # succeeded, raised, failed, retry, rejected, revoked
            started.pop(task, None)
    return sorted(started.items(), key=lambda kv: kv[1])


def clock(timestamp, now: float | None = None) -> str:
    """09:52:32 (1 min) today; 22/12 23:10 (10 h 42) before."""
    if not timestamp:
        return ""
    now = now or time.time()
    same_day = time.strftime("%Y%m%d", time.localtime(timestamp)) == time.strftime("%Y%m%d", time.localtime(now))
    text = time.strftime("%H:%M:%S" if same_day else "%d/%m %H:%M", time.localtime(timestamp))
    return f"{text} ({ago(timestamp, now)})"


# The files of each pack under ComfyUI's models folder, as scripts/download-comfy-models.sh --list prints them
PACK_FILE_KEYS = {
    "sd15": ("checkpoints/", ("SD15_FILE",)),
    "sdxl": ("checkpoints/", ("SDXL_FILE",)),
    "animatediff": ("animatediff_models/", ("ANIMATEDIFF_FILE",)),
    "qwen21": ("", ("QWEN21_UNET_FILE", "QWEN21_TE_FILE", "QWEN21_VAE_FILE")),
    "ace15": ("", ("ACE15_UNET_FILE", "ACE15_TE1_FILE", "ACE15_TE2_FILE", "ACE15_VAE_FILE")),
    "wan22": ("", ("WAN22_UNET_FILE", "WAN22_TE_FILE", "WAN22_VAE_FILE")),
    "wan22_14b": ("", ("WAN22_14B_HIGH_FILE", "WAN22_14B_LOW_FILE", "WAN22_14B_LORA_HIGH_FILE",
                       "WAN22_14B_LORA_LOW_FILE", "WAN22_14B_VAE_FILE", "WAN22_TE_FILE")),
}
PACK_NEEDS = {"animatediff": "sd15"}

# The ComfyUI pages of the window: key -> (title, side bar, blurb, its packs, its templates' name prefixes).
# One capability (comfy) and one card for the three; each page lists its own packs and templates.
COMFY_PAGES = {
    "images": ("Images", "Images", "ComfyUI pictures: from text, edits of a picture, storyboards with a "
               "recurring character.", ("sd15", "sdxl", "qwen21"), ("txt2img", "img2img", "qwen21")),
    "video": ("Video", "Video", "ComfyUI videos: short clips from text, from a character image, and short "
              "videos with a voice-over and music.", ("animatediff", "wan22", "wan22_14b"),
              ("animatediff", "wan22")),
    "music": ("Music", "Music", "ComfyUI music: background tracks and songs.", ("ace15",), ("ace15",)),
}
# Packs one page lists that another page's work uses too: (pack, the other page) -> what for
PACK_CROSSOVER = {
    ("sd15", "video"): "AnimateDiff video runs on it",
    ("qwen21", "video"): "short videos draw their character with it",
    ("ace15", "video"): "short videos take their background music from it",
}


def comfy_page(name: str, kind: str = "pack") -> str:
    """The page a pack or a template belongs on (Images when unknown)."""
    for key, (*_, packs, prefixes) in COMFY_PAGES.items():
        if name in packs if kind == "pack" else name.startswith(prefixes):
            return key
    return "images"


def split_comfy(caps: dict) -> dict:
    """Capabilities with an older combined "comfy" (every ComfyUI template, one setting) read as images, video
    and music, each with that setting and its own share of the templates; raw workflows go with images."""
    if "comfy" not in caps:
        return dict(caps)
    caps = dict(caps)
    spec = caps.pop("comfy")
    spec = {"max": spec} if isinstance(spec, int) else dict(spec or {})
    templates, raw = spec.get("templates", "auto"), bool(spec.get("raw", False))
    for kind in COMFY_KINDS:
        mine = templates if templates == "auto" else [t for t in templates if comfy_page(t, "template") == kind]
        if mine or (kind == "images" and raw):
            caps[kind] = {**spec, "templates": mine, "raw": raw and kind == "images"}
    return caps


def crossover(pack: str) -> str:
    """'Also Video: ...' for a pack another page needs; '' otherwise."""
    return "; ".join(f"Also {COMFY_PAGES[page][0]}: {why}" for (name, page), why in PACK_CROSSOVER.items()
                     if name == pack)

# Weak, medium, strong: a rough guide to pick by, not a benchmark (the window says so)
LEVELS = ("strong", "medium", "weak")
PACK_LEVEL = {"sd15": "weak", "animatediff": "weak", "sdxl": "medium", "ace15": "medium", "wan22": "medium",
              "qwen21": "strong", "wan22_14b": "strong"}
VOICE_LEVEL = {"x_low": "weak", "low": "weak", "medium": "medium", "high": "strong"}

# What each pack needs while it runs: (CPU, RAM, GPU) classes of README.md "Requirements per model" (estimates
# from the model sizes and the timings measured on an Intel Core Ultra 7 laptop). wan22_14b is not in that
# table: very high everywhere, an estimate from its ~31 GB of weights and its "NVIDIA 24 GB+".
PACK_REQUIREMENTS = {"sd15": ("high", "medium", "medium"), "sdxl": ("very high", "high", "high"),
                     "animatediff": ("very high", "high", "high"), "qwen21": ("very high", "very high", "very high"),
                     "ace15": ("high", "high", "medium"), "wan22": ("very high", "very high", "very high"),
                     "wan22_14b": ("very high", "very high", "very high")}
CPU_NEED = {"low": "any CPU, seconds", "medium": "4+ cores", "high": "8+ cores, minutes",
            "very high": "too slow on a CPU"}
RAM_NEED = {"low": "under 2 GB", "medium": "2-6 GB", "high": "6-16 GB", "very high": "over 16 GB"}
GPU_NEED = {"low": "not needed", "medium": "recommended", "high": "needed", "very high": "needed, 16 GB+"}
GPU_NEED_PACK = {"wan22_14b": "NVIDIA, 24 GB+"}


def pack_requirements(name: str) -> tuple[str, str, str]:
    """('8+ cores, minutes', '2-6 GB', 'recommended'): what a pack needs, in words; blanks when unknown."""
    cpu, ram, gpu = PACK_REQUIREMENTS.get(name, ("", "", ""))
    return CPU_NEED.get(cpu, ""), RAM_NEED.get(ram, ""), GPU_NEED_PACK.get(name) or GPU_NEED.get(gpu, "")


# Chat models to install from the window: (Ollama name, level, download size in GB, what it is). The sizes come
# from registry.ollama.ai (2026-12-23); the levels follow chat_level (gemma4:e4b: Ollama reports 7.5 B).
CHAT_CATALOG = [
    ("qwen3:0.6b", "weak", 0.52, "Qwen3, tiny: quick tests"),
    ("qwen3:1.7b", "weak", 1.36, "Qwen3, small"),
    ("llama3.2:3b", "weak", 2.02, "Meta Llama 3.2"),
    ("qwen3:4b-instruct", "weak", 2.5, "Qwen3, answers directly"),
    ("qwen3:4b", "weak", 2.5, "Qwen3, thinks before answering: better reasoning, slower"),
    ("gemma4:e2b", "weak", 4.59, "Google Gemma 4"),
    ("qwen3:8b", "medium", 5.23, "Qwen3"),
    ("gemma4:e4b", "medium", 6.58, "Google Gemma 4"),
    ("qwen3:14b", "medium", 9.28, "Qwen3"),
    ("mistral-small3.2:24b", "strong", 15.18, "Mistral Small 3.2"),
    ("qwen3:30b", "strong", 18.56, "Qwen3"),
    ("gemma4:26b", "strong", 18.73, "Google Gemma 4"),
    ("qwen3:32b", "strong", 20.2, "Qwen3"),
    ("gemma4:31b", "strong", 20.39, "Google Gemma 4"),
]


def chat_level(parameter_size: str) -> str:
    """By size: under 5 B parameters weak, up to 15 B medium, more strong ("" unknown)."""
    m = re.match(r"^([\d.]+)\s*([BM])", parameter_size or "", re.I)
    if not m:
        return ""
    billions = float(m.group(1)) / (1000 if m.group(2).upper() == "M" else 1)
    return "weak" if billions < 5 else "medium" if billions <= 15 else "strong"


def whisper_level(name: str) -> str:
    """tiny and base weak, small and medium medium, large and turbo strong (by size, not a benchmark)."""
    known = next((level for n, _, level, *_ in WHISPER_CATALOG if n == name), None)
    if known:
        return known
    base = name.rsplit("/", 1)[-1].removeprefix("faster-whisper-").removeprefix("distil-")
    if base.startswith(("tiny", "base")):
        return "weak"
    if base.startswith(("small", "medium")):
        return "medium"
    return "strong" if base.startswith(("large", "turbo")) else ""


WHISPER_REPO = "models--Systran--faster-whisper-"  # faster-whisper's own models in the Hugging Face cache
# Whisper sizes a client can ask for: (name, Hugging Face repository, level, download GB, what for).
# GB: model.bin + tokenizer and config files, from huggingface.co/api/models on 2026-12-23.
WHISPER_CATALOG = [
    ("tiny", "Systran/faster-whisper-tiny", "weak", 0.08, "Fastest, rough transcripts"),
    ("base", "Systran/faster-whisper-base", "weak", 0.15, "Fast, rough transcripts"),
    ("small", "Systran/faster-whisper-small", "medium", 0.49, "Good balance on a CPU"),
    ("medium", "Systran/faster-whisper-medium", "medium", 1.53, "Better, about 3 times slower than small"),
    ("turbo", "mobiuslabsgmbh/faster-whisper-large-v3-turbo", "strong", 1.62, "Large v3 with a faster decoder"),
    ("distil-large-v3", "Systran/faster-distil-whisper-large-v3", "strong", 1.52, "English only, fast"),
    ("large-v3", "Systran/faster-whisper-large-v3", "strong", 3.09, "Best, slowest: a GPU helps"),
]


def whisper_name(repo: str) -> str:
    """The cache folder's model name: models--Systran--faster-whisper-small -> small; another -> org/name."""
    for name, hf_repo, *_ in WHISPER_CATALOG:
        if repo == "models--" + hf_repo.replace("/", "--"):
            return name
    if repo.startswith(WHISPER_REPO):
        return repo[len(WHISPER_REPO):]
    return repo.removeprefix("models--").replace("--", "/")


PACK_GB = re.compile(r",?\s*~([\d.]+) GB")  # "SD 1.5, ~2 GB: images" -> the download size, out of the text


def cache_files(repo: Path) -> set[Path]:
    """The files a model of a Hugging Face cache holds: its links resolved (to its blobs or the shared ones)."""
    return {f.resolve() for f in repo.rglob("*") if f.is_file()}


def level_order(level: str) -> int:
    return LEVELS.index(level) if level in LEVELS else len(LEVELS)   # AnimateDiff animates the SD 1.5 checkpoint


def pack_files(name: str, versions: dict) -> list[str]:
    folder, keys = PACK_FILE_KEYS[name]
    return [folder + versions[k].removeprefix("split_files/") for k in keys if versions.get(k)]


def describe_queue(name: str) -> str:
    """What a queue's jobs need, in words: llm.qwen3_14b -> chat with qwen3_14b."""
    family, _, rest = name.partition(".")
    if family == "llm":
        return f"chat with {rest}" if rest else "chat"
    if family == "comfy":
        return f"ComfyUI {rest}" if rest else "ComfyUI workflow"
    if family == "tts":
        if rest.startswith("studio."):
            return f"studio voices ({STUDIO_PACK_INFO.get(rest[7:], (rest[7:],))[0]})"
        return f"cloned voice {rest[6:]}" if rest.startswith("clone.") else "voice cloning" if rest == "clone" \
            else "text to speech"
    if family == "stt":
        return "speech to text"
    return name


def ago(timestamp, now: float | None = None) -> str:
    """3 s, 12 min, 2 h 05: how long since timestamp (epoch seconds); "" when unknown."""
    if not timestamp:
        return ""
    seconds = max(0, int((now or time.time()) - float(timestamp)))
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h {seconds % 3600 // 60:02d}"


def iso_seconds(value) -> float | None:
    """An agent's ISO time (updated_at, started_at) as epoch seconds; None when missing or not a time."""
    if isinstance(value, (int, float)):
        return float(value)
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(value)).timestamp() if value else None
    except ValueError:
        return None


def capability_title(cap: str) -> str:
    """Chat, Images...; comfy: an agent that still runs images, video and music as one unit."""
    return "ComfyUI" if cap == "comfy" else CAPABILITY_INFO.get(cap, (cap,))[0]


def autostart_text(started_by_system, start_with_computer: bool) -> str:
    """The Autostart line: what starts the agent (cron, the scheduled task, the service) and the choice."""
    if not start_with_computer:
        return ("off: after a restart it stays stopped until Connect" +
                (" (while the computer stays on, it is restarted if it stops)" if started_by_system else ""))
    return {True: "on: starts with this computer, restarted within 5 minutes if it stops",
            False: "on from the next Connect (nothing starts it now)",
            None: "unknown"}[started_by_system]


def node_state(node: dict) -> str:
    """One word or two on a node the hub lists: leaving, version mismatch, working, idle, offers nothing."""
    units = node.get("units") or {}
    if node.get("leaving"):
        return "leaving"
    if node.get("version_ok") is False:
        return "not the hub's version"
    if not node.get("queues"):
        return "offers nothing"
    if any(str(u.get("status") or "").startswith("failed") for u in units.values()):
        return "a capability failed"
    return "working" if any(int(u.get("busy") or 0) for u in units.values()) else "ready"


VOICE_NAME = re.compile(r"^(([a-z]{2,3})_[A-Z]{2})-([^-/\\\s]+)-(x_low|low|medium|high)$")  # locale, family, speaker, quality
VOICE_LANGUAGES = ("fr_FR", "en_US", "en_GB")  # listed first, in this order; the others after
VOICE_QUALITIES = ("high", "medium", "low", "x_low")
VOICES_REPO = "https://huggingface.co/rhasspy/piper-voices/resolve"
VOICE_SAMPLES_SITE = "https://rhasspy.github.io/piper-samples/samples"
VOICES_INDEX_MAX_AGE_S = 7 * 24 * 3600


def load_agent_module():
    """fleet/jarvis_node.py as a module: the GUI reuses its configuration, Redis and engine code."""
    spec = importlib.util.spec_from_file_location("jarvis_node", AGENT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


jn = load_agent_module()
if str(HERE) not in sys.path:  # this file loaded by its path
    sys.path.append(str(HERE))
import studio_models  # noqa: E402


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return str(n)


# region Controller: everything but the window (testable without a display)


class Controller:
    """This server's fleet setup: configuration, agent, hub state, engines."""

    def __init__(self, state_dir: str | None = None):
        self.state_dir = Path(os.path.expanduser(
            state_dir or os.getenv("JARVIS_NODE_STATE") or "~/.jarvis-node"))

    # -- Configuration

    def config_path(self) -> Path | None:
        for name in ("jarvis_node.toml", "jarvis_node.json"):
            if (self.state_dir / name).is_file():
                return self.state_dir / name
        return None

    def raw_config(self) -> dict:
        path = self.config_path()
        if not path:
            raise FileNotFoundError(f"No configuration in {self.state_dir}: set this server up once with "
                                    "scripts/fleet-worker.sh (Windows: .ps1) install --join CODE")
        with open(path, "rb") as f:
            if path.suffix == ".json":
                return json.load(f)
            import tomllib
            return tomllib.load(f)

    def config(self):
        path = self.config_path()
        if not path:
            self.raw_config()  # raises the "not set up" error
        return jn.Config(path)

    def save_raw_config(self, raw: dict) -> Path:
        """Validated by the agent's own Config first; the previous file kept as .bak."""
        path = self.config_path()
        with tempfile.TemporaryDirectory() as tmp:
            trial = Path(tmp) / path.name
            jn.write_config(trial, raw, "")
            jn.Config(trial)  # raises ValueError on a bad configuration: nothing written
            agent = self.node_agent()
            if agent is not None:  # the agent that reads it: this node's clone, maybe older than this window
                try:
                    agent.Config(trial)
                except ValueError as e:
                    raise ValueError(f"this node's agent ({agent.__file__}) refuses it: {e}. Its code is older "
                                     f"than this window's: update it (git pull in {Path(agent.__file__).parent.parent}), "
                                     "then try again.") from None
        shutil.copy2(path, path.with_name(path.name + ".bak"))
        header = ("Written by fleet/jarvis_node_gui.py (or scripts/fleet-worker.sh / .ps1 install).\n"
                  "The running agent reloads it by itself; the previous version is kept as .bak.")
        jn.write_config(path, raw, header)
        return path

    # -- Settings: the window and the command line (jarvis_node_cli.py) change them the same way

    @staticmethod
    def capability_spec(cap: str, old=None, max_jobs: int | None = None, always_on: bool | None = None) -> dict:
        """A capability's settings with the defaults of a new one: chat offers every model, ComfyUI every
        template it can run, speech gets 4 GB of memory, voice cloning 10 GB."""
        spec = {"max": old} if isinstance(old, int) else dict(old or {})
        if max_jobs is not None:
            spec["max"] = max(1, int(max_jobs))
        spec["max"] = int(spec.get("max", 1))
        spec["min"] = min(int(spec.get("min", 1)), spec["max"])
        if always_on is True:
            spec["always_on"] = True
        elif always_on is False:
            spec.pop("always_on", None)
        if cap == "llm":
            spec.setdefault("models", "auto")
        if cap in ("comfy", *COMFY_KINDS):
            spec.setdefault("templates", "auto")
            spec.setdefault("raw", False)
        if cap in ("tts", "stt"):
            spec.setdefault("memory", "4g")
        if cap == "clone":
            spec.setdefault("memory", "10g")
        if cap == "studio":
            spec.setdefault("packs", "auto")
            spec.setdefault("memory", "14g")
        return spec

    def capabilities(self) -> dict:
        """The capabilities as the pages show them: images, video and music apart (split_comfy)."""
        return split_comfy(self.raw_config().get("capabilities") or {})

    def set_capability(self, cap: str, on: bool, max_jobs: int | None = None, always_on: bool | None = None) -> dict:
        """Offer a capability (with these settings) or stop offering it; the capabilities saved."""
        if cap not in CAPABILITY_INFO:
            raise ValueError(f"No such capability: {cap!r} (one of {', '.join(CAPABILITY_INFO)})")
        raw = self.raw_config()
        caps = raw.setdefault("capabilities", {})
        if cap in COMFY_KINDS:  # one of the three changes: the others written apart too
            caps = raw["capabilities"] = split_comfy(caps)
        if on:
            caps[cap] = self.capability_spec(cap, caps.get(cap), max_jobs, always_on)
        else:
            caps.pop(cap, None)
        if not caps:
            raise ValueError("This would offer nothing. To stop working for the hub, disconnect instead.")
        self.save_raw_config(raw)
        return caps

    def set_llm_models(self, models) -> None:
        """models: a list or "auto"; written to capabilities.llm.models (chat turned on if off)."""
        raw = self.raw_config()
        caps = raw.setdefault("capabilities", {})
        spec = self.capability_spec("llm", caps.get("llm", {"max": 1}))
        spec["models"] = models
        caps["llm"] = spec
        self.save_raw_config(raw)

    def studio_dir(self) -> Path:
        """Where the studio worker keeps its models: models_dir/studio."""
        try:
            return self.config().models_dir / "studio"
        except Exception:
            return ROOT / "models" / "studio"

    def studio_models(self) -> list[dict]:
        """Every model of the studio voices (Pocket TTS: one per language): {name, pack, title, downloaded,
        size (bytes here), offered, download, memory, pace, languages}."""
        folder, packs = self.studio_dir(), self.offered_studio_packs()
        out = []
        for name in studio_models.NAMES:
            pack, _, language = name.partition(":")
            title, download, memory, pace, languages = STUDIO_PACK_INFO[pack]
            here = studio_models.downloaded(folder, name)
            out.append({"name": name, "pack": pack, "title": f"{title} ({language})" if language else title,
                        "downloaded": here, "size": studio_models.size(folder, name), "offered": here and pack in packs,
                        "download": "~0.35 GB" if name == "pocket:en" else download, "memory": memory, "pace": pace,
                        "languages": language or languages})
        return out

    def offered_studio_packs(self) -> list[str]:
        """The packs the settings offer; "auto": those with a model downloaded here."""
        spec = self.capabilities().get("studio")
        if spec is None:
            return []
        wanted = spec.get("packs", "auto") if isinstance(spec, dict) else "auto"
        return studio_models.packs_here(self.studio_dir()) if wanted == "auto" else list(wanted)

    def set_studio_packs(self, packs) -> None:
        """packs: "auto" (those downloaded here) or a list; written to capabilities.studio.packs (offered if
        it was not)."""
        unknown = [] if packs == "auto" else [p for p in packs if p not in STUDIO_PACK_INFO]
        if unknown:
            raise ValueError(f"No such pack: {', '.join(unknown)} (one of {', '.join(STUDIO_PACK_INFO)})")
        if not packs:
            raise ValueError("No pack left: stop offering the studio voices instead.")
        raw = self.raw_config()
        caps = raw.setdefault("capabilities", {})
        spec = self.capability_spec("studio", caps.get("studio", {"max": 1}))
        spec["packs"] = "auto" if packs == "auto" else [p for p in STUDIO_PACK_INFO if p in packs]
        caps["studio"] = spec
        self.save_raw_config(raw)

    def offer_studio_packs(self, packs, on: bool) -> None:
        """Offer these packs too, or no longer; the others stay as they are."""
        unknown = [p for p in packs if p not in STUDIO_PACK_INFO]
        if unknown:
            raise ValueError(f"No such pack: {', '.join(unknown)} (one of {', '.join(STUDIO_PACK_INFO)})")
        now = set(self.offered_studio_packs())
        self.set_studio_packs(sorted(now | set(packs) if on else now - set(packs)))

    def studio_download_command(self, names) -> list:
        """Downloads these models with this window's Python (standard library only), capped like every
        download of this window."""
        for name in names:
            if name not in studio_models.NAMES:
                raise ValueError(f"No such studio model: {name} (one of {', '.join(studio_models.NAMES)})")
        python = sys.executable
        if WINDOWS and python.lower().endswith("pythonw.exe"):  # no output of its own
            python = python[:-len("pythonw.exe")] + "python.exe"
        return [*([] if WINDOWS else self.capped()), python, str(HERE / "studio_models.py"),
                str(self.studio_dir()), *names]

    def studio_downloaded(self, names) -> None:
        """After a download: a list of offered packs gets those just downloaded ("auto" has them already)."""
        spec = self.capabilities().get("studio")
        if isinstance(spec, dict) and spec.get("packs", "auto") != "auto":
            self.offer_studio_packs(sorted({studio_models.pack_of(n) for n in names}), True)

    def remove_studio_model(self, name: str) -> int:
        """Deletes a model of the studio voices from this machine; the bytes freed. A pack with nothing left
        here is no longer offered (else its next job would download it again)."""
        freed = studio_models.remove(self.studio_dir(), name)
        spec, pack = self.capabilities().get("studio"), studio_models.pack_of(name)
        if isinstance(spec, dict) and spec.get("packs", "auto") != "auto" and pack in spec["packs"] \
                and pack not in studio_models.packs_here(self.studio_dir()):
            self.set_studio_packs([p for p in spec["packs"] if p != pack] or "auto")
        return freed

    def set_templates(self, kind: str, templates=None, raw_workflows: bool | None = None) -> dict:
        """kind: images, video or music; templates: "auto" (every one of its templates this ComfyUI can
        run) or a list (None: unchanged); raw_workflows: also raw ComfyUI workflows (admin keys)."""
        if kind not in COMFY_KINDS:
            raise ValueError(f"No such ComfyUI capability: {kind!r} (images, video or music)")
        raw = self.raw_config()
        caps = raw["capabilities"] = split_comfy(raw.get("capabilities") or {})
        if kind not in caps:
            raise ValueError(f"{CAPABILITY_INFO[kind][0]} is not offered: offer it first.")
        spec = self.capability_spec(kind, caps[kind])
        if templates is not None:
            other = [] if templates == "auto" else [t for t in templates if comfy_page(t, "template") != kind]
            if other:
                raise ValueError(f"Not {kind} templates: {', '.join(other)}")
            spec["templates"] = templates if templates == "auto" else sorted(set(templates))
        if raw_workflows is not None:
            spec["raw"] = bool(raw_workflows)
        if spec["templates"] == [] and not spec["raw"]:
            raise ValueError(f"{CAPABILITY_INFO[kind][0]} would offer no template: choose some, or every one "
                             "(auto), or stop offering it.")
        caps[kind] = spec
        self.save_raw_config(raw)
        return spec

    def set_speakers(self, voice: str, speakers) -> None:
        """The speakers of a multi-speaker Piper voice this server offers: "all" or a list of names."""
        raw = self.raw_config()
        caps = raw.setdefault("capabilities", {})
        if "tts" not in caps:
            raise ValueError("Text to speech is not offered: offer it first.")
        spec = self.capability_spec("tts", caps["tts"])
        voices = spec.get("voices", "auto")
        voices = dict(voices) if isinstance(voices, dict) else {}
        if speakers == "all":
            voices.pop(voice, None)
        else:
            voices[voice] = list(speakers)
        if voices:
            spec["voices"] = voices
        else:
            spec.pop("voices", None)
        caps["tts"] = spec
        self.save_raw_config(raw)

    def node_agent(self):
        """The node's own fleet/jarvis_node.py as a module, when it is another file than this window's."""
        try:
            path = (self.repository() / "fleet" / "jarvis_node.py").resolve()
        except Exception:
            return None
        if not path.is_file() or path == AGENT_PATH.resolve():
            return None
        key = (str(path), path.stat().st_mtime)
        if getattr(self, "_node_agent", (None, None))[0] != key:
            spec = importlib.util.spec_from_file_location("jarvis_node_of_this_node", path)
            module = importlib.util.module_from_spec(spec)
            try:
                spec.loader.exec_module(module)
            except Exception:
                return None
            self._node_agent = (key, module)
        return self._node_agent[1]

    # -- Agent and tunnel

    def agent_pid(self, config) -> int | None:
        pidfile = jn.agent_pidfile(config)
        try:
            pid = int(pidfile.read_text().strip() or 0)
        except (OSError, ValueError):
            return None
        return pid if jn.pid_alive(pid, "jarvis_node.py") else None

    def autostart(self) -> bool | None:
        """The system service in the CPU ceiling, or the cron entry (Linux) / scheduled task (Windows) that
        keeps the agent running."""
        try:
            path = self.config_path()
            if path and jn.node_service_for(path):
                out = subprocess.run(["systemctl", "is-enabled", jn.NODE_UNIT.name], capture_output=True,
                                     text=True, timeout=10)
                return out.stdout.strip() == "enabled" and not (path.parent / "left").exists()
            if WINDOWS:
                out = jn.run(["schtasks", "/Query", "/TN", "JARVIS fleet agent"], 30)
                return out.returncode == 0
            if not shutil.which("crontab"):
                return None
            out = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10)
            return bool(path) and f" ensure -c {path}" in out.stdout  # from any clone
        except (OSError, subprocess.SubprocessError):
            return None

    def autostart_off_file(self) -> Path:
        return self.state_dir / "no-autostart"   # jn.autostart_off_file: also before the configuration exists

    def start_with_computer(self) -> bool:
        """The choice: start the agent with the computer (default), or leave it stopped until Connect."""
        return not self.autostart_off_file().exists()

    def set_start_with_computer(self, on: bool) -> None:
        if on:
            self.autostart_off_file().unlink(missing_ok=True)
        else:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            self.autostart_off_file().write_text("Not started with the computer: written by the fleet node window "
                                                 "(Start with this computer) or jarvis_node_cli.py autostart off.\n")

    def jobs(self) -> dict:
        """The Jobs page: the jobs this server runs now, and those waiting in the queues it offers (the first
        free server offering a queue takes its next job: this one or another). From the hub's Redis: the
        agent's published state, the Celery queues, the hub's job cards (kind, times, progress; never a
        job's content)."""
        config = self.config()
        r = self.redis(config)
        try:
            node = json.loads(r.call("GET", jn.NODE_KEY.format(name=config.name)) or "null") or {}
            running = [{"id": job_id, "capability": label}
                       for label, unit in sorted((node.get("units") or {}).items())
                       for job_id in unit.get("jobs") or []]
            # The workers' own heartbeats (jarvis:fleet:busy:<unit>-<tag>@<server>, scored by expiry): what an
            # agent publishing no job ids (older versions) runs, and a job started since its last tick
            known, now, cursor = {j["id"] for j in running}, time.time(), "0"
            while True:
                cursor, keys = r.call("SCAN", cursor, "MATCH", jn.BUSY_KEY.format(node=f"*@{config.name}"),
                                      "COUNT", "500")
                for key in keys:
                    worker = key.rsplit(":", 1)[-1]
                    pairs = r.call("ZRANGE", key, "0", "-1", "WITHSCORES") or []
                    for job_id, expires in zip(pairs[::2], pairs[1::2]):
                        if float(expires) > now and job_id not in known:
                            known.add(job_id)
                            running.append({"id": job_id, "capability": worker.split("-")[0], "node": worker})
                if cursor == "0":
                    break
            waiting, more = [], {}
            for queue_name in node.get("queues") or []:
                total = int(r.call("LLEN", queue_name) or 0)
                # Celery on Redis: LPUSH, workers BRPOP: the oldest message is the last one
                entries = r.call("LRANGE", queue_name, str(-JOBS_LISTED), "-1") or []
                for position, raw in enumerate(reversed(entries), start=1):
                    job_id = celery_job_id(raw)
                    if job_id:
                        waiting.append({"id": job_id, "queue": queue_name, "position": position})
                if total > len(entries):
                    more[queue_name] = total - len(entries)
            jobs = running + waiting
            cards = r.call("MGET", *[JOB_KEY.format(id=j["id"]) for j in jobs]) if jobs else []
        finally:
            r.close()
        for job, card in zip(jobs, cards):
            try:
                job.update(json.loads(card) if card else {})
            except ValueError:
                pass
            job["card"] = bool(card)
        # This machine's worker logs (process mode): when the jobs the hub shows started (it has no start time
        # before its next version), and the jobs it does not show yet: a worker of that version marks a job
        # busy at its first heartbeat, 20 s in, so a short job may never appear there
        for capability in sorted({*(node.get("units") or {}), *(j["capability"] for j in running)}):
            tasks = open_task_list(self.state_dir / "logs" / f"{capability}.log")
            if not tasks:
                continue
            known = [j for j in running if j["capability"] == capability]  # older: marked busy after 20 s
            untimed = [j for j in known if not j.get("started")]
            if len(tasks) >= len(known):
                for job, (_, when) in zip(untimed, tasks[:len(untimed)]):
                    job["started"], job["started_from"] = when, "worker log"
            for task_id, when in tasks[len(known):]:
                if time.time() - when < LOG_ONLY_S:
                    running.append({"id": task_id, "capability": capability, "started": when, "card": False,
                                    "from_log": True, "node": f"{capability} worker (not on the hub yet)"})
        return {"online": bool(node), "queues": node.get("queues") or [], "running": running,
                "waiting": sorted(waiting, key=lambda j: (j.get("submitted") or float("inf"), j["position"])), "more": more}

    def fleet(self) -> dict:
        """The Fleet page: every node connected to the same hub (this one included), as each agent publishes
        itself (jarvis:fleet:node:<name>, gone a few check intervals after its agent stops)."""
        config = self.config()
        r = self.redis(config)
        try:
            hub = json.loads(r.call("GET", jn.HUB_KEY) or "null") or {}
            keys, cursor = set(), "0"
            while True:
                cursor, found = r.call("SCAN", cursor, "MATCH", jn.NODE_KEY.format(name="*"), "COUNT", "500")
                keys.update(found)
                if cursor == "0":
                    break
            raws = r.call("MGET", *sorted(keys)) if keys else []
        finally:
            r.close()
        nodes = []
        for raw in raws:
            try:
                node = json.loads(raw) if raw else None
            except ValueError:
                node = None
            if not isinstance(node, dict) or not node.get("name"):
                continue
            units = node.get("units") or {}
            nodes.append({
                "name": node["name"], "me": node["name"] == config.name, "mode": node.get("mode"),
                "state": node_state(node), "version": node.get("version"), "version_ok": node.get("version_ok"),
                "capabilities": sorted({label.split(":")[0] for label in units} | set(node.get("capabilities") or {})),
                "queues": node.get("queues") or [],
                "busy": sum(int(u.get("busy") or 0) for u in units.values()),
                "pending": sum(int(u.get("pending") or 0) for u in units.values()),
                "tunnel": node.get("tunnel"),
                "started": iso_seconds(node.get("started_at")), "seen": iso_seconds(node.get("updated_at")),
            })
        nodes.sort(key=lambda n: (not n["me"], n["name"].lower()))
        return {"me": config.name, "hub_version": hub.get("version"), "nodes": nodes}

    def cpu_ceiling(self) -> dict | None:
        """The CPU ceiling (jarvis.slice, Linux with systemd): its share of the CPU, and which of the
        agent, ComfyUI and Ollama run inside it. None: no such thing here (Windows, macOS)."""
        if WINDOWS or not Path("/sys/fs/cgroup/cgroup.controllers").exists():
            return None
        out = {"percent": None, "cores": os.cpu_count() or 1, "inside": [], "outside": []}
        try:
            quota, period = Path("/sys/fs/cgroup/jarvis.slice/cpu.max").read_text().split()
            if quota != "max":
                out["percent"] = round(int(quota) / int(period) * 100 / out["cores"])
        except (OSError, ValueError):
            pass
        markers = {"agent": ("jarvis_node.py", " run "), "ComfyUI": ("ComfyUI", "main.py"),
                   "Ollama": ("ollama", " serve")}
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit():
                continue
            try:
                cmd = (proc / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
                group = (proc / "cgroup").read_text()
            except OSError:
                continue
            for name, words in markers.items():
                if all(w in cmd for w in words) and "jarvis_node_gui" not in cmd:
                    (out["inside"] if "/jarvis.slice/" in group else out["outside"]).append(name)
        out["inside"] = sorted(set(out["inside"]))
        out["outside"] = sorted(set(out["outside"]) - set(out["inside"]))
        return out

    def hub_env(self, config) -> dict:
        raw = jn.read_env_file(config.hub_env) if config.hub_env.exists() else {}
        if config.hub_env_kind == "hub":
            raw = jn.worker_env_from_hub(raw)[0]
        return raw

    def redis(self, config):
        env = self.hub_env(config)
        url = env.get("JARVIS_REDIS_URL", "redis://127.0.0.1:6379/0")
        if config.tunnel:
            host, port = "127.0.0.1", int(config.tunnel["redis_port"])
        else:
            from urllib.parse import urlsplit
            conn = config.connection
            host = conn.get("redis_host") or urlsplit(url).hostname
            port = int(conn.get("redis_port") or urlsplit(url).port or 6379)
        r = jn.redis_from_url(url, host, port)
        r.sock.settimeout(4)
        return r

    def status(self) -> dict:
        """Everything the Overview shows; never raises."""
        out = {"configured": False, "state_dir": str(self.state_dir)}
        try:
            config = self.config()
        except FileNotFoundError as e:
            out["error"] = str(e)
            return out
        except Exception as e:
            out["error"] = f"configuration: {e}"
            return out
        out.update(configured=True, name=config.name, config=str(config.path), mode=config.mode,
                   hub=(config.tunnel or {}).get("target") or "this machine (no tunnel)",
                   repository=str(config.repository))
        out["agent_pid"] = self.agent_pid(config)
        out["leaving"] = jn.drain_file(config).exists()   # asked to leave once its jobs are done
        out["left"] = jn.left_file(config).exists()       # left: not started again until Connect
        out["autostart"] = self.autostart()
        out["start_with_computer"] = self.start_with_computer()
        out["cpu"] = self.cpu_ceiling()
        if config.tunnel:
            port = int(config.tunnel["redis_port"])
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                out["tunnel"] = "up"
            except OSError:
                out["tunnel"] = "down"
        try:
            versions = jn.load_code_version(config.repository)
            out["local_version"] = versions.code_version(config.repository)
        except Exception as e:
            out["local_version"] = f"? ({e})"
        try:
            r = self.redis(config)
            try:
                out["hub_state"] = json.loads(r.call("GET", jn.HUB_KEY) or "null")
                out["node"] = json.loads(r.call("GET", jn.NODE_KEY.format(name=config.name)) or "null")
                out["redis"] = "ok"
            finally:
                r.close()
        except Exception as e:
            out["redis"] = f"unreachable ({e})"
        return out

    # -- Commands (each returns the command line; the window runs it and shows its output)

    def repository(self) -> Path:
        """The clone this node runs from (its configuration's node.repository): its engines, models, pins and
        scripts. Not necessarily the clone of this window's code (another checkout, a worktree)."""
        try:
            configured = (self.raw_config().get("node") or {}).get("repository")
        except Exception:
            configured = None
        if configured and (Path(configured) / "scripts").is_dir():
            return Path(configured)
        return ROOT

    def platform_script(self, *args) -> list:
        """scripts/fleet-worker.sh / .ps1: they also set up or remove the agent's autostart."""
        if WINDOWS:
            return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                    str(self.repository() / "scripts" / "fleet-worker.ps1"), *args]
        return ["bash", str(self.repository() / "scripts" / "fleet-worker.sh"), *args]

    def script_env(self) -> dict:
        """For the scripts this window runs: the agent's folder this window manages (--state-dir), not the
        default one; on Linux, sudo's password asked in a window (SUDO_ASKPASS)."""
        return {"JARVIS_NODE_STATE": str(self.state_dir), **self.askpass_env()}

    def askpass_env(self) -> dict:
        """SUDO_ASKPASS: a small script that runs this window in --askpass mode (sudo calls it with no terminal)."""
        if WINDOWS or not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
            return {}
        if FROZEN:
            program = [os.getenv("APPIMAGE") or sys.executable]
        else:
            program = [sys.executable, str(Path(__file__).resolve())]
        wrapper = self.state_dir / "askpass.sh"
        text = "#!/bin/sh\nexec " + " ".join(shlex.quote(p) for p in program) + ' --askpass "$@"\n'
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            if not wrapper.is_file() or wrapper.read_text() != text:
                wrapper.write_text(text)
            wrapper.chmod(0o700)
        except OSError:
            return {}
        return {"SUDO_ASKPASS": str(wrapper)}

    # -- First-run setup (the app: nothing but this window on the machine yet)

    def setup_repository(self) -> Path:
        """Where the first-run setup puts the code: the agent's folder for the app, else this checkout."""
        return self.state_dir / "repository" if FROZEN else ROOT

    def git(self) -> str | None:
        found = shutil.which("git")
        if found or not WINDOWS:
            return found
        for base in (os.getenv("ProgramFiles", r"C:\Program Files"), os.path.join(os.getenv("LOCALAPPDATA", ""), "Programs")):
            exe = Path(base) / "Git" / "cmd" / "git.exe"  # installed a moment ago: not in this PATH yet
            if exe.is_file():
                return str(exe)
        return None

    @staticmethod
    def git_install_command() -> list:
        if WINDOWS:
            return ["winget", "install", "--id", "Git.Git", "-e", "--source", "winget", "--silent",
                    "--accept-package-agreements", "--accept-source-agreements", "--disable-interactivity"]
        for tool, command in (("apt-get", ["sudo", "apt-get", "install", "-y", "git"]),
                              ("dnf", ["sudo", "dnf", "install", "-y", "git"]),
                              ("pacman", ["sudo", "pacman", "-S", "--noconfirm", "git"]),
                              ("zypper", ["sudo", "zypper", "--non-interactive", "install", "git"])):
            if shutil.which(tool):
                return command
        raise RuntimeError("git is missing and no known package manager is: install git, then Set up again")

    def clone_command(self) -> list:
        """The JARVIS code: cloned the first time (blobs fetched as needed), updated after."""
        git = self.git()
        if not git:
            raise RuntimeError("git is not installed")
        repo = self.setup_repository()
        if (repo / ".git").is_dir():
            return [git, "-C", str(repo), "pull", "--ff-only"]
        return [git, "clone", "--filter=blob:none", REPOSITORY_URL, str(repo)]

    def install_command(self, code_file: Path, offers: dict) -> list:
        """scripts/fleet-worker.sh / .ps1 install of the setup's clone, without questions.
        offers: {"llm", "tts", "stt", "images"} -> bool."""
        scripts = self.setup_repository() / "scripts"
        if WINDOWS:
            args = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                    str(scripts / "fleet-worker.ps1"), "install", "-JoinFile", str(code_file), "-Yes"]
            flags = {"llm": ["-Llm", "default"], "tts": ["-Tts"], "stt": ["-Stt"], "images": ["-Images", "sd15"]}
        else:
            args = ["bash", str(scripts / "fleet-worker.sh"), "install", "--join-file", str(code_file), "--yes"]
            flags = {"llm": ["--llm", "default"], "tts": ["--tts"], "stt": ["--stt"], "images": ["--images", "sd15"]}
        for key, extra in flags.items():
            if offers.get(key):
                args += extra
        if args[-1] in ("-Yes", "--yes"):
            raise ValueError("Choose at least one thing this machine offers")
        return args

    def connect_command(self) -> list:
        return self.platform_script("start")

    # -- Limits of what the node runs (the Overview's Limits, jarvis_node_cli.py limits)

    def machine(self) -> dict:
        """This machine's cores, RAM and GPUs (cached a minute: nvidia-smi, ComfyUI)."""
        cached = getattr(self, "_machine", None)
        if cached and time.time() - cached[0] < 60:
            return cached[1]
        try:
            url = self.config().comfyui_url
        except Exception:
            url = None
        found = jn.machine(url)
        self._machine = (time.time(), found)
        return found

    def limits(self) -> dict:
        """{cpu_cores, memory_gb, gpu_memory_gb}: None = no limit of that kind (cores: 90 % of them)."""
        node = self.raw_config().get("node") or {}
        return {k: node.get(k) for k in ("cpu_cores", "memory_gb", "gpu_memory_gb", "rest_between_jobs_s")}

    def set_rest(self, minutes) -> None:
        """A rest after each job before the next, in minutes (None or 0: none); for a VPS, not a laptop."""
        if minutes is not None and not 0 <= float(minutes) <= 120:
            raise ValueError("Rest between jobs: 0 to 120 minutes")
        raw = self.raw_config()
        node = raw.setdefault("node", {})
        if minutes:
            node["rest_between_jobs_s"] = round(float(minutes) * 60)
        else:
            node.pop("rest_between_jobs_s", None)
        self.save_raw_config(raw)

    def set_limits(self, cpu_cores=None, memory_gb=None, gpu_memory_gb=None) -> list:
        """Writes the limits (None: none of that kind; gpu_memory_gb 0: no GPU) and returns what is left to
        apply by limits_command (slice, ComfyUI, Ollama); the agent applies the rest when it reloads."""
        found = self.machine()
        memory_total = found["memory"] / 1024 ** 3
        gpu_total = max((g["memory"] for g in found["gpus"]), default=0) / 1024 ** 3
        if cpu_cores is not None and not 0.1 <= float(cpu_cores) <= found["max_cores"]:
            raise ValueError(f"CPU cores: between 0.1 and {found['max_cores']:g} (90 % of the "
                             f"{found['cores']} cores of this machine)")
        if memory_gb is not None and (float(memory_gb) < 0.5 or (memory_total and float(memory_gb) > memory_total)):
            raise ValueError(f"RAM: between 0.5 and {memory_total:.1f} GB (this machine's RAM)")
        if gpu_memory_gb is not None and (float(gpu_memory_gb) < 0 or (
                gpu_total and float(gpu_memory_gb) > gpu_total)):
            raise ValueError(f"GPU memory: between 0 (no GPU) and {gpu_total:.1f} GB")
        raw = self.raw_config()
        node = raw.setdefault("node", {})
        before = self.limits()
        for key, value in (("cpu_cores", cpu_cores), ("memory_gb", memory_gb), ("gpu_memory_gb", gpu_memory_gb)):
            if value is None:
                node.pop(key, None)
            else:
                node[key] = round(float(value), 1)
        self.save_raw_config(raw)
        after = self.limits()
        pending = []
        if jn.jarvis_slice() and (before["cpu_cores"], before["memory_gb"]) != (after["cpu_cores"], after["memory_gb"]):
            pending.append("jarvis.slice")
        if before["gpu_memory_gb"] != after["gpu_memory_gb"]:
            pending.append("ComfyUI and Ollama")
        return pending

    def limits_command(self) -> list:
        return self.agent_command("limits", "-c", str(self.config_path()))

    def drain_command(self, cancel: bool = False) -> list:
        """Leave once the running jobs are done (no new job meanwhile), or take jobs again (cancel)."""
        return self.agent_command("drain", "-c", str(self.config_path()), *(["--cancel"] if cancel else []))

    def disconnect_command(self) -> list:
        return self.platform_script("leave")

    def agent_command(self, *args) -> list:
        """The agent of the node's clone with the node's Python; the app's own copy when there is neither."""
        if not FROZEN:
            return [sys.executable, str(AGENT_PATH), *args]
        agent = self.repository() / "fleet" / "jarvis_node.py"
        python = self.agent_python()
        if agent.is_file() and python:
            return [python, str(agent), *args]
        return [sys.executable, str(AGENT_PATH), *args]  # the app runs a .py file it is given (main)

    def agent_python(self) -> str | None:
        try:
            configured = (self.raw_config().get("process") or {}).get("python")
        except Exception:
            configured = None
        if configured and Path(configured).exists():
            return configured
        return None if WINDOWS else shutil.which("python3")

    def join_command(self, code_file: Path, raw: dict) -> list:
        """join with this server's current capabilities (fine-tuning is put back after: apply_capabilities)."""
        caps = raw.get("capabilities") or {}
        node = raw.get("node") or {}
        args = ["join", "--code-file", str(code_file), "--state-dir", str(self.state_dir),
                "--repository", str(node.get("repository") or ROOT), "--mode", node.get("mode", "auto")]
        engines = raw.get("engines") or {}
        if engines.get("ollama_url"):
            args += ["--ollama-url", engines["ollama_url"]]
        if engines.get("comfyui_url"):
            args += ["--comfyui-url", engines["comfyui_url"]]
        llm = caps.get("llm")
        if llm is not None:
            llm = {"max": llm} if isinstance(llm, int) else llm
            models = llm.get("models", "auto")
            args += ["--llm", ",".join(models) if isinstance(models, list) else "auto",
                     "--llm-max", str(llm.get("max", 1))]
        comfy = caps.get("comfy")
        if comfy is None and any(k in caps for k in COMFY_KINDS):
            comfy = {"templates": "auto", "max": max(int((caps[k] or {}).get("max", 1)) if isinstance(caps[k], dict)
                                                     else int(caps[k]) for k in COMFY_KINDS if k in caps)}
        if comfy is not None:
            comfy = {"max": comfy} if isinstance(comfy, int) else comfy
            templates = comfy.get("templates", "auto")
            args += ["--comfy-templates", ",".join(templates) if isinstance(templates, list) else "auto",
                     "--comfy-max", str(comfy.get("max", 1))] + (["--raw"] if comfy.get("raw") else [])
        if "tts" in caps:
            args.append("--tts")
        if "stt" in caps:
            args.append("--stt")
        if "clone" in caps:
            args.append("--clone")
        if "studio" in caps:
            args.append("--studio")
        if not caps:
            args.append("--tts")
        python = (raw.get("process") or {}).get("python")
        if python:
            args += ["--python", python]
        return self.agent_command(*args)

    def apply_capabilities(self, capabilities: dict) -> None:
        """After a join: this server's capabilities exactly as they were (join keeps only the basics)."""
        raw = self.raw_config()
        raw["capabilities"] = capabilities
        self.save_raw_config(raw)

    # -- Ollama

    def ollama_url(self) -> str:
        try:
            return self.config().ollama_url
        except Exception:
            return "http://127.0.0.1:11434"

    def ollama_list(self) -> list[dict]:
        data = jn.http_json(f"{self.ollama_url()}/api/tags", timeout=5)
        return sorted(({"name": m["name"], "size": m.get("size", 0),
                        "family": (m.get("details") or {}).get("parameter_size", "")}
                       for m in data.get("models", [])), key=lambda m: m["name"])

    def ollama_pull(self, model: str, progress) -> None:
        """Streams Ollama's progress to progress(text)."""
        request = urllib.request.Request(f"{self.ollama_url()}/api/pull", method="POST",
                                         data=json.dumps({"model": model, "stream": True}).encode(),
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=3600) as response:
            last = ""
            for line in response:
                if not line.strip():
                    continue
                event = json.loads(line)
                if event.get("error"):
                    raise RuntimeError(event["error"])
                text = event.get("status", "")
                if event.get("total"):
                    text += f"  {100 * event.get('completed', 0) / event['total']:.0f}% of {human_size(event['total'])}"
                if text != last:
                    progress(text)
                    last = text

    def ollama_delete(self, model: str) -> None:
        request = urllib.request.Request(f"{self.ollama_url()}/api/delete", method="DELETE",
                                         data=json.dumps({"model": model}).encode(),
                                         headers={"Content-Type": "application/json"})
        urllib.request.urlopen(request, timeout=60).close()

    # -- ComfyUI and voices

    def engines_dir(self) -> Path:
        return Path(os.getenv("JARVIS_ENGINES_DIR") or self.repository() / "engines")

    def pins(self) -> dict:
        """versions.env: the node's clone wins; this window's pins name packs it may not know yet."""
        versions = {}
        for pins in dict.fromkeys((ROOT / "versions.env", self.repository() / "versions.env")):
            if pins.exists():
                versions.update(jn.read_env_file(pins))
        return versions

    def comfy_models_dir(self) -> Path:
        return self.engines_dir() / "ComfyUI" / "models"

    def comfy_packs(self) -> list[dict]:
        """The model packs of scripts/download-comfy-models.*: whether this machine has them (all their
        files; None: some of them), and the disk space their files take here."""
        versions, models = self.pins(), self.comfy_models_dir()
        files = {name: pack_files(name, versions) for name in COMFY_PACKS}
        present = {f for fs in files.values() for f in fs if (models / f).is_file()}
        complete = {name for name, fs in files.items() if fs and all(f in present for f in fs)}
        out = []
        for name, (_, what) in COMFY_PACKS.items():
            # its own files here: not those another complete pack uses (they stay when it goes)
            shared = {f for f in files[name] if any(f in files[o] for o in complete if o != name)}
            own = [f for f in files[name] if f in present and f not in shared]
            installed = True if name in complete else None if own else False
            out.append({"name": name, "what": what, "installed": installed, "files": files[name],
                        "size": sum((models / f).stat().st_size for f in own),   # what removing it frees
                        "shared": sorted(shared & present)})
        return out

    def remove_pack(self, name: str) -> dict:
        """Deletes a pack's files from this machine, except those another pack here still uses (the Wan text
        encoder of the 5B and the 14B) when it is complete. {"removed": [paths], "kept": {path: [the packs using it]}, "freed": bytes}"""
        packs = {p["name"]: p for p in self.comfy_packs()}
        if name not in packs:
            raise ValueError(f"no pack {name}")
        models = self.comfy_models_dir()
        # a file another complete pack uses stays (a half-removed pack keeps nothing)
        others = {other: set(p["files"]) for other, p in packs.items() if other != name and p["installed"] is True}
        out = {"removed": [], "kept": {}, "freed": 0}
        for f in packs[name]["files"]:
            users = sorted(other for other, files in others.items() if f in files)
            path = models / f
            if users:
                out["kept"][f] = users
            elif path.is_file():
                out["freed"] += path.stat().st_size
                path.unlink()
                out["removed"].append(f)
        return out


    def comfy_installed(self) -> bool:
        return (self.engines_dir() / "ComfyUI").is_dir()

    def templates(self) -> list[dict]:
        """Every workflow template, and whether this server's ComfyUI can run it (None: ComfyUI down)."""
        try:
            config = self.config()
            url, root = config.comfyui_url, config.repository
        except Exception:
            url, root = "http://127.0.0.1:8188", self.repository()
        names = sorted(jn.load_templates(root))
        try:
            runnable, lacking = jn.comfy_templates(url, root)
        except Exception:
            return [{"name": n, "runnable": None, "missing": ""} for n in names]
        return [{"name": n, "runnable": n in runnable, "missing": ", ".join(lacking.get(n, [])[:3])} for n in names]

    def voices_dir(self) -> Path:
        """Where the agent reads Piper voices: the configured models_dir (default: its repository's models)."""
        try:
            return self.config().models_dir / "piper"
        except Exception:
            return ROOT / "models" / "piper"

    def voices(self) -> list[str]:
        folder = self.voices_dir()
        return sorted(p.name[:-5] for p in folder.glob("*.onnx")) if folder.is_dir() else []

    def remove_voice(self, name: str) -> int:
        """Deletes a Piper voice from this machine (its .onnx and .onnx.json) and its saved choice of speakers;
        the bytes freed. The agent stops offering it at its next look."""
        if not VOICE_NAME.match(name):
            raise ValueError(f"Not a Piper voice name: {name!r}")
        freed = 0
        for path in (self.voices_dir() / f"{name}.onnx", self.voices_dir() / f"{name}.onnx.json"):
            if path.is_file():
                freed += path.stat().st_size
                path.unlink()
        raw = self.raw_config()
        spec = (raw.get("capabilities") or {}).get("tts")
        if isinstance(spec, dict) and isinstance(spec.get("voices"), dict) and name in spec["voices"]:
            spec["voices"].pop(name)
            if not spec["voices"]:
                spec.pop("voices")
            self.save_raw_config(raw)
        return freed

    def default_voice(self) -> str | None:
        """The hub's default Piper voice (JARVIS_PIPER_DEFAULT_VOICE of the hub env)."""
        try:
            return self.hub_env(self.config()).get("JARVIS_PIPER_DEFAULT_VOICE") or None
        except Exception:
            return None

    def whisper_dir(self) -> Path:
        """Where workers keep Whisper models: models_dir/whisper (a Hugging Face cache)."""
        try:
            return self.config().models_dir / "whisper"
        except Exception:
            return ROOT / "models" / "whisper"

    def whisper_settings(self) -> dict:
        """What the hub gives its workers: the default model, the device and the precision."""
        try:
            env = self.hub_env(self.config())
        except Exception:
            env = {}
        return {"model": env.get("JARVIS_WHISPER_MODEL") or "small",
                "device": env.get("JARVIS_WHISPER_DEVICE") or "cpu",
                "compute": env.get("JARVIS_WHISPER_COMPUTE_TYPE") or "int8"}

    def whisper_models(self) -> list[dict]:
        """The Whisper models downloaded here: {name, repo, size}, strongest first."""
        folder = self.whisper_dir()
        out = []
        for repo in folder.glob("models--*") if folder.is_dir() else []:
            if repo.is_dir():
                out.append({"name": whisper_name(repo.name), "repo": repo.name,
                            "size": sum(f.stat().st_size for f in cache_files(repo))})
        return sorted(out, key=lambda m: (level_order(whisper_level(m["name"])), m["name"]))

    def whisper_download_command(self, name: str) -> list:
        """Downloads a Whisper model into the agent's models folder with the node's own Python (faster-whisper
        is in its virtualenv), capped like every download of this window."""
        python = self.state_dir / "venv" / ("Scripts/python.exe" if WINDOWS else "bin/python")
        if not python.exists():
            raise RuntimeError("The node has no Python environment yet: a worker downloads the model on its "
                               "first job instead.")
        if not re.fullmatch(r"[\w.\-/]+", name):
            raise ValueError(f"Not a Whisper model name: {name!r}")
        revision = self.pins().get("WHISPER_SMALL_REVISION", "") if name == "small" else ""
        code = ("import sys; from faster_whisper.utils import download_model; "
                "print(download_model(sys.argv[1], cache_dir=sys.argv[2], revision=sys.argv[3] or None))")
        return [*([] if WINDOWS else self.capped()), str(python), "-c", code, name, str(self.whisper_dir()), revision]

    def remove_whisper(self, name: str) -> int:
        """Deletes a downloaded Whisper model (its folder, and its blobs no other model uses); the bytes freed.
        A job that asks for it downloads it again."""
        folder = self.whisper_dir()
        model = next((m for m in self.whisper_models() if m["name"] == name), None)
        if model is None:
            raise ValueError(f"No Whisper model {name!r} here")
        repo = folder / model["repo"]
        others = set()
        for other in folder.glob("models--*"):
            if other.is_dir() and other.name != repo.name:
                others |= cache_files(other)
        freed = 0
        for f in cache_files(repo) - others:
            if folder.resolve() in f.parents:  # never outside the cache
                freed += f.stat().st_size
                f.unlink()
                for extra in (f.with_name(f.name + ".refs"), f.with_name(f.name + ".lock")):
                    extra.unlink(missing_ok=True)
        shutil.rmtree(repo)
        shutil.rmtree(folder / ".locks" / repo.name, ignore_errors=True)
        return freed

    def voices_revision(self) -> str:
        path = self.repository() / "versions.env"
        return (jn.read_env_file(path).get("PIPER_VOICES_REVISION") or "main") if path.exists() else "main"

    def voices_index(self) -> dict | None:
        """Piper's voices.json at the pinned revision (every voice, every language): cached in the state
        folder and fetched again after 7 days; offline, the cache however old; None without either."""
        cache = self.state_dir / "voices.json"
        try:
            fresh = time.time() - cache.stat().st_mtime < VOICES_INDEX_MAX_AGE_S
        except OSError:
            fresh = False
        if not fresh:
            try:
                url = f"{VOICES_REPO}/{self.voices_revision()}/voices.json"
                with urllib.request.urlopen(url, timeout=15) as response:
                    data = response.read()
                json.loads(data)  # only a valid index replaces the cache
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_bytes(data)
            except Exception:
                pass
        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def pinned_voices(self) -> set[str]:
        """requirements/piper-voices.lock: the voices whose download is checksum-verified."""
        lock = self.repository() / "requirements" / "piper-voices.lock"
        if not lock.is_file():
            return set()
        return {line.split()[0] for line in lock.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.lstrip().startswith("#")}

    def weak_voices(self) -> set[str]:
        """requirements/piper-voices-weak.txt: the voices not proposed though Piper calls them medium or high."""
        return self.voice_list("requirements/piper-voices-weak.txt")

    def voices_not_offered(self) -> set[str]:
        """jarvis/piper-voices-not-offered.txt: the voices whose licence forbids commercial use."""
        return self.voice_list("jarvis/piper-voices-not-offered.txt")

    def voice_list(self, name: str) -> set[str]:
        path = self.repository() / name
        if not path.is_file():  # an older clone: this window's own list
            path = ROOT / name
        if not path.is_file():
            return set()
        return {line.split()[0] for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.lstrip().startswith("#")}

    @staticmethod
    def proposed_voices(catalog: list[dict]) -> list[dict]:
        """The voices to propose for download: neither installed nor weak. A language with nothing but weak
        voices keeps its best one. Those whose licence forbids commercial use: never."""
        catalog = [v for v in catalog if v["offered"]]
        good = {v["language"] for v in catalog if not v["weak"]}
        best = {}
        for v in catalog:  # best quality first
            if v["language"] not in good:
                best.setdefault(v["language"], v["name"])
        return [v for v in catalog if not v["installed"] and (not v["weak"] or best.get(v["language"]) == v["name"])]

    def voice_catalog(self) -> list[dict]:
        """Every Piper voice (voices.json), else the pinned ones, plus those installed here:
        {name, language (fr_FR), language_name (French (France)), quality, size, installed, pinned,
        weak (low quality, or in weak_voices: proposed_voices leaves it out), offered (False: its licence
        forbids commercial use, the hub does not list it)};
        French first, then US and UK English, then the other languages by name, best quality first."""
        installed = set(self.voices())
        pinned, weak = self.pinned_voices(), self.weak_voices()
        forbidden = self.voices_not_offered()
        index = self.voices_index() or {}
        out = []
        for name in set(index) | pinned | installed:
            match = VOICE_NAME.match(name)
            language, quality = (match.group(1), match.group(4)) if match else ("?", "?")
            info = index.get(name) or {}
            lang = info.get("language") or {}
            label = language
            if lang.get("name_english"):
                label = lang["name_english"] + (f" ({lang['country_english']})" if lang.get("country_english") else "")
            size = sum(f.get("size_bytes", 0) for path, f in (info.get("files") or {}).items() if path.endswith(".onnx"))
            speakers = info.get("speaker_id_map") or {}
            if not speakers and name in installed:  # not in the index: the installed model's own config
                try:
                    cfg = json.loads((self.voices_dir() / f"{name}.onnx.json").read_text(encoding="utf-8"))
                    speakers = cfg.get("speaker_id_map") or {}
                except (OSError, ValueError):
                    pass
            out.append({"name": name, "language": language, "language_name": label, "quality": quality,
                        "size": size, "installed": name in installed, "pinned": name in pinned,
                        "weak": quality in ("low", "x_low") or name in weak,
                        "offered": name not in forbidden,
                        "speakers": dict(sorted(speakers.items(), key=lambda kv: kv[1])) if len(speakers) > 1 else {}})
        names = {v["language"]: v["language_name"] for v in out if v["language_name"] != v["language"]}
        for v in out:  # a voice missing from the index: its language's name from another voice
            v["language_name"] = names.get(v["language"], v["language_name"])

        def order(v):
            first = VOICE_LANGUAGES.index(v["language"]) if v["language"] in VOICE_LANGUAGES else len(VOICE_LANGUAGES)
            quality = VOICE_QUALITIES.index(v["quality"]) if v["quality"] in VOICE_QUALITIES else len(VOICE_QUALITIES)
            return first, v["language_name"].casefold(), v["language"], quality, v["name"]

        return sorted(out, key=order)

    @staticmethod
    def voice_languages(catalog: list[dict]) -> list[tuple[str, str, int]]:
        """(code, readable name, number of voices) for each language, in the catalog's order."""
        out = {}
        for v in catalog:
            code, label, count = out.get(v["language"], (v["language"], v["language_name"], 0))
            out[v["language"]] = (code, label, count + 1)
        return list(out.values())

    def voice_sample_urls(self, name: str, speaker_id: int = 0) -> list[str]:
        """A sample sentence (MP3) of the voice, or of one of its speakers: next to the model at the pinned
        revision, else the samples site."""
        match = VOICE_NAME.match(name)
        if not match:
            return []
        locale, family, speaker, quality = match.groups()
        path = "/".join(urllib.parse.quote(p) for p in (family, locale, speaker, quality))
        return [f"{VOICES_REPO}/{self.voices_revision()}/{path}/samples/speaker_{int(speaker_id)}.mp3",
                f"{VOICE_SAMPLES_SITE}/{path}/speaker_{int(speaker_id)}.mp3"]

    def voice_sample(self, name: str, speaker_id: int = 0) -> Path:
        """The sample's MP3, downloaded once into the state folder (voice-samples/)."""
        suffix = f"_speaker{int(speaker_id)}" if speaker_id else ""
        target = self.state_dir / "voice-samples" / f"{name}{suffix}.mp3"
        if target.is_file() and target.stat().st_size > 0:
            return target
        errors = []
        for url in self.voice_sample_urls(name, speaker_id):
            try:
                with urllib.request.urlopen(url, timeout=30) as response:
                    data = response.read()
                if not data:
                    raise ValueError("empty file")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                return target
            except Exception as e:
                errors.append(f"{url}: {e}")
        raise RuntimeError(f"No sample for {name}: " + "; ".join(errors) if errors else f"{name}: not a voice name")

    # -- Cloned voices (Chatterbox): reference clips kept on this server, offered as clone:<name>

    def clone_dir(self) -> Path:
        try:
            return self.config().models_dir / "chatterbox-voices"
        except Exception:
            return ROOT / "models" / "chatterbox-voices"

    def clone_voices(self) -> list[dict]:
        out = []
        folder = self.clone_dir()
        for path in sorted(folder.glob("*.wav")) if folder.is_dir() else []:
            language, seconds = None, None
            try:
                language = json.loads(path.with_suffix(".json").read_text(encoding="utf-8")).get("language")
            except (OSError, ValueError, AttributeError):
                pass
            try:
                seconds = wav_seconds(path.read_bytes())
            except ValueError:
                pass
            out.append({"name": path.stem, "language": language, "seconds": seconds, "path": path})
        return out

    def add_clone_voice(self, source: Path, name: str, language: str | None) -> Path:
        """A copy of a WAV clip (3 to 30 s, one person speaking) as a reference voice of this server."""
        if not CLONE_NAME.match(name):
            raise ValueError("Name: letters, digits, '_', '.', '-' (up to 64), starting with a letter or digit")
        data = Path(source).read_bytes()
        seconds = wav_seconds(data)
        if not 3 <= seconds <= 30:
            raise ValueError(f"The clip lasts {seconds:.1f} s: choose 3 to 30 seconds of one person speaking")
        folder = self.clone_dir()
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{name}.wav"
        target.write_bytes(data)
        meta = target.with_suffix(".json")
        if language:
            meta.write_text(json.dumps({"language": language}), encoding="utf-8")
        else:
            meta.unlink(missing_ok=True)
        return target

    def delete_clone_voice(self, name: str) -> None:
        if not CLONE_NAME.match(name):
            raise ValueError(f"Not a voice name: {name!r}")
        for ext in (".wav", ".json"):
            (self.clone_dir() / f"{name}{ext}").unlink(missing_ok=True)

    def download_script(self, kind: str, *args) -> list:
        name = {"comfy": "download-comfy-models", "voice": "download-piper-voice"}[kind]
        if not WINDOWS:  # outside jarvis.slice (only root puts a process there): under one core, lowest priority
            return [*self.capped(), "bash", str(self.repository() / "scripts" / f"{name}.sh"),
                    *((*args, str(self.voices_dir())) if kind == "voice" else args)]
        if kind == "voice":
            args = (*args, str(self.voices_dir()))  # into the agent's models folder, not this clone's
        if WINDOWS:
            return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                    str(self.repository() / "scripts" / f"{name}.ps1"), *args]
        return ["bash", str(self.repository() / "scripts" / f"{name}.sh"), *args]

    @staticmethod
    def capped() -> list:
        """A prefix for a command this window runs: at most 90 % of one core (a user scope), idle priority."""
        prefix = []
        if shutil.which("systemd-run") and os.getenv("XDG_RUNTIME_DIR"):
            prefix += ["systemd-run", "--user", "--scope", "--quiet", "-p", f"CPUQuota={jn.cpu_percent()}%"]
        if shutil.which("nice"):
            prefix += ["nice", "-n", "19"]
        if shutil.which("ionice"):
            prefix += ["ionice", "-c", "3"]
        return prefix

    def agent_log(self, lines: int = 300) -> str:
        path = self.state_dir / "logs" / "agent.log"
        try:
            with open(path, "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 200_000))
                return "\n".join(f.read().decode(errors="replace").splitlines()[-lines:])
        except OSError:
            return f"(no agent log yet: {path})"


# endregion

CLONE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
CLONE_LANGUAGES = ("fr", "en", "de", "es", "it", "pt", "nl", "pl", "ru", "tr", "sv", "da", "no", "fi", "el",
                   "ar", "he", "hi", "ja", "ko", "ms", "sw", "zh")  # Chatterbox Multilingual


def wav_seconds(data: bytes) -> float:
    import io
    import wave
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            return w.getnframes() / float(w.getframerate() or 1)
    except (wave.Error, EOFError) as e:
        raise ValueError(f"Not a WAV file ({e}): convert it first, e.g. ffmpeg -i clip.mp3 clip.wav") from e


def play_audio(path: Path) -> None:
    """Plays a sound file to the end, with what the system has (no extra Python package):
    Windows' MCI (plays MP3), else ffplay, mpv, paplay or the desktop's default player."""
    if WINDOWS:
        import ctypes
        mci = ctypes.windll.winmm.mciSendStringW
        alias = f"jarvis{threading.get_ident()}"
        error = mci(f'open "{path}" type mpegvideo alias {alias}', None, 0, None)
        if error:
            raise RuntimeError(f"Windows could not open the sound (MCI error {error})")
        try:
            error = mci(f"play {alias} wait", None, 0, None)
            if error:
                raise RuntimeError(f"Windows could not play the sound (MCI error {error})")
        finally:
            mci(f"close {alias}", None, 0, None)
        return
    for cmd in (["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet"], ["mpv", "--no-video", "--really-quiet"],
                ["paplay"]):
        if shutil.which(cmd[0]):
            if subprocess.run([*cmd, str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0:
                return
    if shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return
    raise RuntimeError("No audio player found: install ffmpeg (ffplay) or mpv")


# region Window


_WINDOW_JOB = []   # Windows: the ceiling's job, opened once


def cpu_summary(s: dict) -> tuple:
    """The CPU ceiling as the status shows it: (text, "Good" | "Warn" | "Bad")."""
    published = (s.get("node") or {}).get("cpu") if s.get("agent_pid") else None
    local = s.get("cpu") or {}
    outside = sorted(set(local.get("outside") or []) | set((published or {}).get("outside") or []))
    if published:
        text = (f"{published['percent']} % of {published['cores']} cores, "
                + ("hard" if published.get("hard") else "NOT hard") + f" ({published.get('how')})"
                + f"; at most {published.get('threads')} threads")
        if outside:
            text += f"; outside it: {', '.join(outside)}" + ("" if WINDOWS else " (scripts/fleet-worker.sh limit-cpu)")
        return text, "Good" if published.get("hard") and not outside else "Warn"
    if local.get("percent"):
        return (f"{local['percent']} % of {local['cores']} cores (jarvis.slice)"
                + (f"; outside it: {', '.join(outside)}" if outside else ""), "Warn" if outside else "Good")
    return f"set when the agent starts: {jn.cpu_percent()} % at most", "Warn"


def cpu_capped(cmd: list) -> list:
    """Linux: every command this window runs inside a systemd scope at the CPU ceiling (90 % at most)."""
    if WINDOWS or (cmd and cmd[0] == "systemd-run") or jn.user_systemd_env() is None:
        return cmd
    return jn.scope_command(jn.cpu_percent(), cmd)


def window_job_add(pid: int) -> None:
    """Windows: a command this window runs into the ceiling's job (what it starts afterwards is too)."""
    try:
        if not _WINDOW_JOB:
            _WINDOW_JOB.append(jn.windows_job(jn.cpu_percent()))
        jn.windows_into_job(_WINDOW_JOB[0], pid)
    except OSError:
        pass


def run_streaming(cmd: list, emit, env: dict | None = None) -> int:
    """Runs cmd (env: added variables), sending each output line to emit(line); its exit code."""
    kwargs = {}
    if WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    else:  # no controlling terminal: sudo asks for the password with SUDO_ASKPASS (a window), never unseen
        kwargs["start_new_session"] = True
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "ASSUME_YES": "1", **(env or {})}
    cmd = cpu_capped(cmd)
    process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               cwd=str(ROOT if ROOT.is_dir() else Path.home()), env=env, **kwargs)
    if WINDOWS:
        window_job_add(process.pid)
    for raw in process.stdout:
        emit(raw.decode(errors="replace").rstrip())
    return process.wait()


class App:
    def __init__(self, root, controller: Controller):
        import tkinter as tk
        from tkinter import ttk

        self.tk, self.ttk = tk, ttk
        self.root = root
        self.c = controller
        self.events: queue.Queue = queue.Queue()
        self.busy = set()          # names of the long tasks running (one at a time per name)
        self.raw = {}              # the configuration as last read
        self.loading = False       # load_capabilities is setting the controls: no save
        self.save_job = None       # the pending autosave (after id)
        self.units = {}            # capability -> its unit as the agent published it ({} offline)
        self.online = False
        self.summary = {}          # capability -> one line on its models, templates or voices
        self.pages = {}            # page key -> frame
        self.page = tk.StringVar(value="overview")
        self.installed_models: list = []

        root.title("JARVIS fleet node" + (f" {APP_VERSION}" if FROZEN else ""))
        root.geometry("1120x760")
        root.minsize(940, 640)
        self.styles()

        header = ttk.Frame(root, padding=(16, 12, 16, 10))
        header.pack(fill="x")
        titles = ttk.Frame(header)
        titles.pack(side="left", fill="x", expand=True)
        self.headline = ttk.Label(titles, text="\u2026", style="Big.TLabel")
        self.headline.pack(anchor="w")
        self.subline = ttk.Label(titles, text="", style="Hint.TLabel")
        self.subline.pack(anchor="w")
        self.connect_btn = ttk.Button(header, text="Connect", style="Accent.TButton", command=self.connect)
        self.disconnect_btn = ttk.Button(header, text="Disconnect", command=self.disconnect)
        self.leave_btn = ttk.Button(header, text="Finish jobs, then leave", command=self.leave_after_jobs, width=21)
        ttk.Button(header, text="\u21bb Refresh", command=self.refresh_all).pack(side="right")
        self.disconnect_btn.pack(side="right", padx=6)
        self.leave_btn.pack(side="right")
        self.connect_btn.pack(side="right")
        ttk.Separator(root).pack(fill="x")

        self.status_bar = ttk.Label(root, text="", anchor="w", padding=(14, 4), style="Hint.TLabel")
        self.status_bar.pack(fill="x", side="bottom")
        ttk.Separator(root).pack(fill="x", side="bottom")

        body = ttk.Frame(root)
        body.pack(fill="both", expand=True)
        self.nav = ttk.Frame(body, style="Side.TFrame", padding=(8, 12))
        self.nav.pack(side="left", fill="y")
        ttk.Separator(body, orient="vertical").pack(side="left", fill="y")
        self.content = ttk.Frame(body)
        self.content.pack(side="left", fill="both", expand=True)

        self.nav_buttons = {}
        self.build_overview()
        self.build_jobs()
        self.build_fleet()
        self.nav_heading("Capabilities")
        self.build_chat()
        for key in COMFY_PAGES:
            self.build_comfy(key)
        self.build_tts()
        self.build_stt()
        self.build_clone()
        self.build_studio()
        self.nav_heading("")
        self.build_log()
        self.show_page()

        root.after(100, self.pump)
        self.refresh()
        self.load_capabilities()
        self.refresh_models()
        root.after(REFRESH_MS, self.tick)

    def styles(self):
        ttk = self.ttk
        style = ttk.Style()
        if "clam" in style.theme_names() and not WINDOWS:
            style.theme_use("clam")
        base = style.lookup("TFrame", "background") or "#dcdad5"
        card, side = "#ffffff", "#e9e7e2"
        colours = {"Good": "#1a7f37", "Bad": "#b42318", "Warn": "#9a6700"}
        style.configure("Big.TLabel", font=("TkDefaultFont", 15, "bold"))
        for tone, colour in colours.items():
            style.configure(f"{tone}.TLabel", foreground=colour)
            style.configure(f"Head{tone}.TLabel", font=("TkDefaultFont", 15, "bold"), foreground=colour)
            style.configure(f"Card{tone}.TLabel", foreground=colour, background=card)
        style.configure("Hint.TLabel", foreground="#666")
        style.configure("Key.TLabel", foreground="#555")
        style.configure("Page.TLabel", font=("TkDefaultFont", 16, "bold"))
        style.configure("Section.TLabel", font=("TkDefaultFont", 11, "bold"))
        style.configure("Card.TFrame", background=card, relief="solid", borderwidth=1)
        style.configure("Card.TLabel", background=card)
        style.configure("CardTitle.TLabel", background=card, font=("TkDefaultFont", 12, "bold"))
        style.configure("CardHint.TLabel", background=card, foreground="#666")
        style.configure("Card.TCheckbutton", background=card)
        style.map("Card.TCheckbutton", background=[("active", card)])
        style.configure("Side.TFrame", background=side)
        style.configure("SideHead.TLabel", background=side, foreground="#777", font=("TkDefaultFont", 9, "bold"))
        style.configure("Nav.Toolbutton", anchor="w", padding=(12, 7), background=side, relief="flat",
                        font=("TkDefaultFont", 10))
        style.map("Nav.Toolbutton", background=[("selected", card), ("active", "#f4f3f0")],
                  relief=[("selected", "flat")])
        style.configure("Treeview", rowheight=24)
        style.configure("Accent.TButton", font=("TkDefaultFont", 10, "bold"))
        style.configure("Link.TButton", padding=(8, 2))
        self.card_bg, self.base_bg = card, base

    # -- Navigation

    def nav_heading(self, text: str):
        label = self.ttk.Label(self.nav, text=text.upper(), style="SideHead.TLabel", padding=(12, 14, 0, 4))
        label.pack(fill="x")

    def add_page(self, key: str, title: str, nav: str, blurb: str = ""):
        """A page of the window and its button in the side bar; returns the frame to fill."""
        ttk = self.ttk
        page = ttk.Frame(self.content, padding=(18, 14, 18, 12))
        self.pages[key] = page
        button = ttk.Radiobutton(self.nav, text=nav, value=key, variable=self.page, style="Nav.Toolbutton",
                                 command=self.show_page, width=22)
        button.pack(fill="x", pady=1)
        self.nav_buttons[key] = (button, nav)
        ttk.Label(page, text=title, style="Page.TLabel").pack(anchor="w")
        if blurb:
            ttk.Label(page, text=blurb, style="Hint.TLabel", wraplength=820, justify="left").pack(anchor="w")
        ttk.Frame(page, height=10).pack()
        return page

    def show_page(self, key: str | None = None):
        if key:
            self.page.set(key)
        for name, page in self.pages.items():
            if name != self.page.get():
                page.pack_forget()
        self.pages[self.page.get()].pack(fill="both", expand=True)
        if self.page.get() == "log":
            self.background("log", self.c.agent_log, self.show_agent_log)
        if self.page.get() == "jobs":
            self.refresh_jobs()
        if self.page.get() == "fleet":
            self.refresh_fleet()

    def current_tab(self) -> str:
        return self.page.get()

    def go(self, key: str):
        return lambda: self.show_page(key)

    # -- Building blocks

    def section(self, parent, title: str, expand: bool = False, action=None, **pack):
        """A titled group: returns the frame to fill. action: (text, command) at the right of the title."""
        ttk = self.ttk
        outer = ttk.Frame(parent)
        outer.pack(fill="both" if expand else "x", expand=expand, **{"pady": (0, 12), **pack})
        head = ttk.Frame(outer)
        head.pack(fill="x", pady=(0, 4))
        ttk.Label(head, text=title, style="Section.TLabel").pack(side="left")
        if action:
            ttk.Button(head, text=action[0], command=action[1], style="Link.TButton").pack(side="right")
        body = ttk.Frame(outer)
        body.pack(fill="both", expand=True)
        body.outer = outer
        return body

    def scroll_area(self, parent):
        """A frame that scrolls up and down when it is taller than the window (the wheel scrolls it, except
        over a list or text, which scroll themselves). Returns the frame to fill."""
        ttk, tk = self.ttk, self.tk
        outer = ttk.Frame(parent)
        outer.pack(fill="both", expand=True)
        background = ttk.Style().lookup("TFrame", "background") or "#dcdad5"
        canvas = tk.Canvas(outer, highlightthickness=0, borderwidth=0, background=background)
        bar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        window = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=bar.set)
        canvas.pack(side="left", fill="both", expand=True)

        def resized(_=None):
            canvas.configure(scrollregion=(0, 0, inner.winfo_reqwidth(), inner.winfo_reqheight()))
            canvas.itemconfigure(window, width=canvas.winfo_width())
            if inner.winfo_reqheight() > canvas.winfo_height() + 1:  # the bar only when it scrolls
                bar.pack(side="right", fill="y")
            else:
                bar.pack_forget()
                canvas.yview_moveto(0)

        inner.bind("<Configure>", resized)
        canvas.bind("<Configure>", resized)

        def wheel(event):
            widget = event.widget
            if not str(widget).startswith(str(canvas)) or isinstance(widget, (ttk.Treeview, tk.Text, tk.Listbox)) \
                    or not bar.winfo_ismapped():
                return
            step = -1 if getattr(event, "num", 0) == 4 or getattr(event, "delta", 0) > 0 else 1
            canvas.yview_scroll(step * 3, "units")

        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.root.bind_all(sequence, wheel, add="+")
        return inner

    def hint(self, parent, text: str, wrap: int = 820, style: str = "Hint.TLabel"):
        label = self.ttk.Label(parent, text=text, style=style, wraplength=wrap, justify="left")
        label.pack(anchor="w", pady=(4, 0))
        return label

    def tree(self, parent, columns, height: int, **kw):
        """A Treeview with a vertical scrollbar; columns: (id, title, width, stretch), "#0" first."""
        box = self.ttk.Frame(parent)
        box.pack(fill="both", expand=True, pady=(0, 6))
        view = self.ttk.Treeview(box, columns=[c[0] for c in columns[1:]], height=height, **kw)
        for col, title, width, stretch in columns:
            view.heading(col, text=title, anchor="w")
            view.column(col, width=width, stretch=stretch, anchor="center" if title == "\U0001F50A" else "w")
        view.pack(side="left", fill="both", expand=True)
        bar = self.ttk.Scrollbar(box, orient="vertical", command=view.yview)
        view.configure(yscrollcommand=bar.set)
        bar.pack(side="left", fill="y")
        return view

    def model_tabs(self, parent, title: str, name: str, download, remove, extra_here=(), extra_more=(),
                   height: int = 7, listen: bool = False, here_options: bool = False, more_options: bool = False,
                   level: bool = True, what: str = "What for"):
        """The one shape of every list of models: a status line, then two tabs. 'On this machine' (Remove from
        this machine) and 'Install more' (Download selected), both Name | (\U0001F50A) | Level | Size | extra |
        What for. Returns its parts: here, more (the lists), *_options, *_buttons, note, box, tabs."""
        ttk = self.ttk
        box = self.section(parent, title, expand=True, pady=0, action=("\u21bb Refresh", self.refresh_models))
        note = ttk.Label(box, text="", wraplength=820, justify="left")
        note.pack(anchor="w", pady=(0, 4))
        tabs = ttk.Notebook(box)
        tabs.pack(fill="both", expand=True)
        parts = {"box": box, "note": note, "tabs": tabs}
        for key, label, size, extra, command, button, options in (
                ("here", "On this machine", "Size", extra_here, remove, "Remove from this machine\u2026",
                 here_options),
                ("more", "Install more", "Download", extra_more, download, "Download selected", more_options)):
            frame = ttk.Frame(tabs, padding=(8, 6))
            tabs.add(frame, text=label)
            if options:
                parts[f"{key}_options"] = ttk.Frame(frame)
                parts[f"{key}_options"].pack(fill="x", pady=(0, 4))
            columns = [("#0", name, 210, False), *([("listen", "\U0001F50A", 40, False)] if listen else []),
                       *([("level", "Level", 70, False)] if level else []), ("size", size, 85 if level else 100, False), *extra,
                       ("what", what, 260, True)]
            parts[key] = self.tree(frame, columns, height, selectmode="extended")
            buttons = ttk.Frame(frame)
            buttons.pack(fill="x")
            parts[f"{key}_button"] = ttk.Button(buttons, text=button, command=command)
            parts[f"{key}_button"].pack(side="left", padx=(0, 6))
            parts[f"{key}_buttons"] = buttons
        return parts

    def fill_tabs(self, parts: dict, here: list, more: list):
        """here, more: [(iid, values)]; the tabs' titles count them."""
        self.fill(parts["here"], here)
        self.fill(parts["more"], more)
        parts["tabs"].tab(0, text=f"On this machine ({len(here)})")
        parts["tabs"].tab(1, text=f"Install more ({len(more)})")

    def by_name(self, parent, command, width: int = 22):
        """'Another, by name: [   ] Download' at the right of an options line; returns its text variable."""
        ttk, tk = self.ttk, self.tk
        var = tk.StringVar()
        ttk.Button(parent, text="Download", command=command).pack(side="right")
        entry = ttk.Entry(parent, textvariable=var, width=width)
        entry.pack(side="right", padx=4)
        entry.bind("<Return>", lambda e: command())
        ttk.Label(parent, text="Another, by name:").pack(side="right")
        return var

    def capability_card(self, parent, cap: str):
        """Offer it or not, how many jobs at once, a worker kept running; its live state from the hub."""
        ttk, tk = self.ttk, self.tk
        title, blurb = CAPABILITY_INFO[cap]
        card = ttk.Frame(parent, style="Card.TFrame", padding=(14, 10))
        card.pack(fill="x", pady=(0, 12))
        top = ttk.Frame(card, style="Card.TFrame", borderwidth=0)
        top.pack(fill="x")
        ttk.Label(top, text=title, style="CardTitle.TLabel").pack(side="left")
        state = ttk.Label(top, text="", style="CardHint.TLabel")
        state.pack(side="right")
        self.hint(card, blurb, wrap=780, style="CardHint.TLabel")
        row = ttk.Frame(card, style="Card.TFrame", borderwidth=0)
        row.pack(fill="x", pady=(8, 0))
        v = self.cap_vars.get(cap) or {"on": tk.BooleanVar(), "max": tk.IntVar(value=1),
                                       "always_on": tk.BooleanVar()}   # a card on several pages: one setting
        ttk.Checkbutton(row, text="Offer to the hub", variable=v["on"], style="Card.TCheckbutton").pack(side="left")
        ttk.Label(row, text="Jobs at once", style="Card.TLabel").pack(side="left", padx=(24, 6))
        ttk.Spinbox(row, from_=1, to=16, width=4, textvariable=v["max"]).pack(side="left")
        ttk.Checkbutton(row, text="Keep a worker running (faster first job, holds memory)",
                        variable=v["always_on"], style="Card.TCheckbutton").pack(side="left", padx=(24, 0))
        offers = ttk.Label(card, text="", style="CardHint.TLabel", wraplength=780, justify="left")
        offers.pack(anchor="w", pady=(6, 0))
        if cap == "tts" and not hasattr(self, "offer_picker"):  # 1000+ voices and speakers: two dropdowns
            picker = ttk.Frame(card, style="Card.TFrame", borderwidth=0)
            ttk.Label(picker, text="Voice", style="Card.TLabel").pack(side="left")
            voice = ttk.Combobox(picker, state="readonly", width=40)
            voice.pack(side="left", padx=(6, 18))
            ttk.Label(picker, text="Speakers", style="Card.TLabel").pack(side="left")
            speaker = ttk.Combobox(picker, state="readonly", width=24)
            speaker.pack(side="left", padx=6)
            voice.bind("<<ComboboxSelected>>", lambda e: self.show_offered_speakers())
            self.offer_picker = {"frame": picker, "voice": voice, "speaker": speaker, "groups": {}, "after": offers}
        if cap not in self.cap_vars:
            for var in v.values():
                var.trace_add("write", lambda *_: self.mark_dirty())
        self.cap_vars[cap] = v
        self.cap_state.setdefault(cap, []).append((state, offers))

    # -- Overview

    def build_overview(self):
        ttk = self.ttk
        self.cap_vars, self.cap_state, self.overview_cards = {}, {}, {}
        page = self.add_page("overview", "Overview", "\u2302  Overview",
                             "What this server offers to the hub, and how it is doing. Each capability has "
                             "its own page on the left.")
        grid = ttk.Frame(page)
        grid.pack(fill="x", pady=(0, 14))
        for i, (cap, key) in enumerate((("llm", "chat"), ("images", "images"), ("video", "video"),
                                        ("music", "music"), ("tts", "tts"), ("stt", "stt"), ("clone", "clone"),
                                        ("studio", "studio"))):
            card = ttk.Frame(grid, style="Card.TFrame", padding=(14, 10))
            card.grid(row=i // 4, column=i % 4, sticky="nsew", padx=(0 if i % 4 == 0 else 6, 0), pady=(0, 8))
            grid.columnconfigure(i % 4, weight=1, uniform="cards")
            ttk.Label(card, text=CAPABILITY_INFO[cap][0], style="CardTitle.TLabel").pack(anchor="w")
            row = ttk.Frame(card, style="Card.TFrame", borderwidth=0)
            row.pack(fill="x", pady=(4, 0))
            ttk.Button(row, text="Open \u203a", style="Link.TButton", width=7, command=self.go(key)).pack(
                side="right")
            state = ttk.Label(row, text="", style="Card.TLabel", wraplength=120, justify="left")
            state.pack(side="left", anchor="w")
            detail = ttk.Label(card, text="", style="CardHint.TLabel", wraplength=165, justify="left")
            detail.pack(anchor="w", pady=(2, 0))
            self.overview_cards[cap] = (state, detail)

        self.build_limits(page)
        bottom = ttk.Frame(page)
        bottom.pack(fill="both", expand=True)
        box = self.section(bottom, "Connection", side="left", padx=(0, 14))
        box.outer.pack_configure(fill="both", expand=True)
        self.fields = {}
        rows = [("name", "Server"), ("hub", "Hub"), ("agent", "Agent"), ("autostart", "Autostart"),
                ("tunnel", "Tunnel"), ("redis", "Hub reachable"), ("version", "Code version"),
                ("queues", "Offered queues"), ("cpu", "CPU ceiling"), ("config", "Configuration")]
        box.columnconfigure(1, weight=1)
        for i, (key, label) in enumerate(rows):
            ttk.Label(box, text=label, style="Key.TLabel").grid(row=i, column=0, sticky="nw", pady=2)
            value = ttk.Label(box, text="\u2026", anchor="w", wraplength=560, justify="left")
            value.grid(row=i, column=1, sticky="w", padx=(14, 0), pady=2)
            self.fields[key] = value
        actions = self.section(bottom, "Actions", side="left")
        actions.outer.pack_configure(fill="y")
        self.join_btn = ttk.Button(actions, text="Join a hub with a join code\u2026", command=self.join_dialog)
        self.join_btn.pack(fill="x")
        self.boot_var = self.tk.BooleanVar(value=self.c.start_with_computer())
        ttk.Checkbutton(actions, text="Start with this computer", variable=self.boot_var,
                        command=self.toggle_start_with_computer).pack(anchor="w", pady=(8, 0))
        self.hint(actions, "Off: after a restart this server stays stopped until Connect.", wrap=230)
        ttk.Button(actions, text="Check tunnel, hub and engines", command=self.check).pack(fill="x", pady=6)
        ttk.Button(actions, text="Open the log", command=self.go("log")).pack(fill="x")

    GPU_CHOICES = ("Whole GPU", "No GPU", "At most")

    def build_limits(self, page):
        """CPU cores, RAM and GPU memory for everything this server runs, each beside what the machine has."""
        ttk, tk = self.ttk, self.tk
        box = self.section(page, "Limits", action=("Save limits", self.save_limits))
        self.limit_vars = {"cpu": tk.StringVar(), "ram": tk.StringVar(), "gpu_mode": tk.StringVar(value="Whole GPU"),
                           "gpu": tk.StringVar()}
        self.limit_info = {}
        self.limit_vars["rest"] = tk.StringVar()
        rows = (("cpu", "CPU cores"), ("ram", "RAM (GB)"), ("gpu", "GPU memory (GB)"),
                ("rest", "Rest between jobs (min)"))
        for i, (key, label) in enumerate(rows):
            ttk.Label(box, text=label, style="Key.TLabel").grid(row=i, column=0, sticky="w", pady=2)
            cell = ttk.Frame(box)
            cell.grid(row=i, column=1, sticky="w", padx=(14, 10), pady=2)
            if key == "gpu":
                mode = ttk.Combobox(cell, textvariable=self.limit_vars["gpu_mode"], values=self.GPU_CHOICES,
                                    state="readonly", width=11)
                mode.pack(side="left", padx=(0, 6))
                mode.bind("<<ComboboxSelected>>", lambda _e: self.gpu_mode_changed())
            spin = ttk.Spinbox(cell, textvariable=self.limit_vars[key], width=7, from_=0, to=1024,
                               increment=0.5 if key == "cpu" else 1)
            spin.pack(side="left")
            if key == "gpu":
                self.gpu_spin = spin
            info = ttk.Label(box, text="\u2026", style="Hint.TLabel", wraplength=380, justify="left")
            info.grid(row=i, column=2, sticky="w", pady=2)
            self.limit_info[key] = info
        box.columnconfigure(2, weight=1)
        self.root.after_idle(self.load_limits)   # once the whole window is built (its buttons too)

    def gpu_mode_changed(self):
        limited = self.limit_vars["gpu_mode"].get() == "At most"
        self.gpu_spin.state(["!disabled"] if limited else ["disabled"])
        if not limited:
            self.limit_vars["gpu"].set("")

    def load_limits(self):
        """The saved limits in the fields; what the machine has beside them (found in the background)."""
        try:
            limits = self.c.limits()
        except Exception:
            limits = {}
        for key, field in (("cpu", "cpu_cores"), ("ram", "memory_gb")):
            self.limit_vars[key].set("" if limits.get(field) is None else f"{limits[field]:g}")
        gpu = limits.get("gpu_memory_gb")
        self.limit_vars["gpu_mode"].set("Whole GPU" if gpu is None else "No GPU" if gpu == 0 else "At most")
        self.limit_vars["gpu"].set(f"{gpu:g}" if gpu else "")
        self.gpu_mode_changed()
        rest = limits.get("rest_between_jobs_s")
        self.limit_vars["rest"].set(f"{rest / 60:g}" if rest else "")
        self.limit_info["rest"].config(text="A pause after each job, so the CPU is not busy for hours: for a VPS "
                                            "(its host may slow it down otherwise), not a laptop. Empty: none.")
        self.background("machine", self.c.machine, self.show_machine)

    def show_machine(self, found):
        if isinstance(found, Exception):
            for key, info in self.limit_info.items():
                if key != "rest":
                    info.config(text=f"(this machine could not be read: {found})")
            return
        self.limit_info["cpu"].config(
            text=f"This machine: {found['cores']} cores ({found['physical_cores']} physical). At most "
                 f"{found['max_cores']:g} (90 %); empty: {found['max_cores']:g}.")
        ram = found["memory"] / 1024 ** 3
        self.limit_info["ram"].config(text=(f"This machine: {ram:.1f} GB. " if ram else "") + "Empty: no limit.")
        if found["gpus"]:
            names = "; ".join(g["name"] + (f", {g['memory'] / 1024 ** 3:.0f} GB" if g["memory"] else "")
                              + (" shared with the RAM" if g.get("shared") else "") for g in found["gpus"])
            text = f"This machine: {names}. No GPU: chat and speech on the CPU, no images, video or music on the GPU."
        else:
            text = "No GPU found on this machine: everything runs on the CPU."
        self.limit_info["gpu"].config(text=text)

    def save_limits(self):
        def number(key, label):
            text = self.limit_vars[key].get().strip().replace(",", ".")
            if not text:
                return None
            try:
                return float(text)
            except ValueError:
                raise ValueError(f"{label}: a number, or empty for no limit") from None

        try:
            mode = self.limit_vars["gpu_mode"].get()
            gpu = None if mode == "Whole GPU" else 0.0 if mode == "No GPU" else number("gpu", "GPU memory")
            if mode == "At most" and gpu is None:
                raise ValueError("GPU memory: how many GB, or Whole GPU")
            pending = self.c.set_limits(number("cpu", "CPU cores"), number("ram", "RAM"), gpu)
            self.c.set_rest(number("rest", "Rest between jobs"))
        except (ValueError, OSError) as e:
            self.say(f"Limits not saved: {e}")
            return
        if pending:
            self.say(f"Limits saved; applying them to {', '.join(pending)} (may ask for your password)")
            self.run_command("limits", self.c.limits_command(), title="Applying the limits")
        else:
            self.say("Limits saved: the agent applies them within a minute (its workers once their jobs end)")

    def show_offered_voices(self, offers: list) -> str:
        """The Text to speech card: what it offers, grouped by Piper voice (en_GB-vctk-medium#p239: a speaker
        of en_GB-vctk-medium) in the Voice dropdown, its speakers in the Speakers one; returns the summary."""
        groups: dict = {}

        def order(item):  # as the voice lists: French, US English, UK English first, then by name
            locale = item.split("-", 1)[0]
            return (VOICE_LANGUAGES.index(locale) if locale in VOICE_LANGUAGES else len(VOICE_LANGUAGES), item)

        for item in sorted(offers, key=order):
            voice, _, speaker = item.partition("#")
            groups.setdefault(voice, []).append(speaker)
        picker = getattr(self, "offer_picker", None)
        if picker is not None and groups != picker["groups"]:
            picker["groups"] = groups
            picker["labels"] = {(f"{v}  ({len(s)} speakers)" if len(s) > 1 or s[0] else v): v
                                for v, s in groups.items()}
            current = picker["voice"].get()
            picker["voice"].config(values=list(picker["labels"]))
            if current not in picker["labels"]:
                picker["voice"].set(next(iter(picker["labels"])))
            self.show_offered_speakers()
        speakers = sum(len(s) for s in groups.values())
        return f"Offers {len(groups)} voice(s)" + (f", {speakers} speakers in all" if speakers > len(groups) else "") + \
            ". Choose one below to see its speakers."

    def show_offered_speakers(self):
        picker = self.offer_picker
        voice = picker.get("labels", {}).get(picker["voice"].get())
        speakers = [s for s in picker["groups"].get(voice, []) if s]
        if speakers:
            picker["speaker"].config(values=speakers, state="readonly")
            picker["speaker"].set(f"{len(speakers)}: {speakers[0]}, \u2026" if len(speakers) > 1 else speakers[0])
        else:
            picker["speaker"].config(values=[], state="disabled")
            picker["speaker"].set("one speaker")

    def check(self):
        self.run_command("check", self.c.agent_command("check", "-c", str(self.c.config_path())), title="Check")
        self.show_page("log")

    def update_overview(self):
        """The cards, the capability pages' state lines and the side bar, from the saved configuration and
        what the agent published."""
        caps = split_comfy(self.raw.get("capabilities") or {})
        for cap in CAPABILITY_INFO:
            on = cap in caps
            unit = self.units.get(cap)
            if unit is None and cap in COMFY_KINDS and self.units.get("comfy"):  # the agent still runs them as one
                unit = dict(self.units["comfy"], offers=[t for t in self.units["comfy"].get("offers") or []
                                                         if comfy_page(t, "template") == cap])
            if not on:
                text, style, offers = "Off", "Hint", ""
            elif unit:
                status = str(unit.get("status") or "?")
                text = f"On \u00b7 {status}"
                if unit.get("busy"):
                    text += f" \u00b7 {unit['busy']} busy"
                if unit.get("pending"):
                    text += f" \u00b7 {unit['pending']} waiting"
                style = "Bad" if status.startswith("failed") else "Good"
                listed = unit.get("offers") or []
                if cap == "tts" and listed:
                    offers = self.show_offered_voices(listed)
                else:
                    offers = ", ".join(listed[:12]) + (f" and {len(listed) - 12} more" if len(listed) > 12 else "")
                    offers = "Offers " + offers if offers else "Offers nothing yet"
                offers += f"  ({unit['note']})" if unit.get("note") else ""
            else:
                text = "On \u00b7 agent not connected" if not self.online else "On \u00b7 starting"
                style, offers = "Warn", ""
            state, detail = self.overview_cards[cap]
            state.config(text=text, style=f"Card{style}.TLabel" if style != "Hint" else "CardHint.TLabel")
            detail.config(text=self.summary.get(cap, ""))
            for label, offers_label in self.cap_state[cap]:
                label.config(text=text, style=f"Card{style}.TLabel" if style != "Hint" else "CardHint.TLabel")
                offers_label.config(text=offers)
                if offers:
                    offers_label.pack(anchor="w", pady=(6, 0))
                else:
                    offers_label.pack_forget()
            if cap == "tts" and hasattr(self, "offer_picker"):
                picker = self.offer_picker
                if offers and picker["groups"]:
                    picker["frame"].pack(anchor="w", pady=(6, 0), after=picker["after"])
                else:
                    picker["frame"].pack_forget()
        for key, (button, text) in self.nav_buttons.items():
            group = PAGE_CAPABILITIES.get(key)
            if group:
                button.config(text=("\u25cf  " if any(c in caps for c in group) else "\u25cb  ") + text)

    # -- Jobs

    def build_jobs(self):
        ttk = self.ttk
        page = self.add_page("jobs", "Jobs", "\u25b6  Jobs",
                             "What this server works on now, and the jobs waiting that it can take. A waiting "
                             "job goes to the first free server offering its queue: this one or another.")
        self.jobs_note = ttk.Label(page, text="", style="Hint.TLabel", wraplength=820, justify="left")
        self.jobs_note.pack(anchor="w", pady=(0, 8))
        box = self.section(page, "Working on now", expand=True)
        self.running_view = self.tree(box, (("#0", "Job", 110, False), ("kind", "Kind", 150, False),
                                            ("what", "Needs", 180, True), ("started", "Started", 140, False),
                                            ("progress", "Progress", 70, False), ("worker", "Worker", 170, False)), 4)
        box = self.section(page, "Waiting, that this server can take", expand=True, pady=0)
        self.waiting_view = self.tree(box, (("#0", "Job", 110, False), ("kind", "Kind", 150, False),
                                            ("what", "Needs", 200, True), ("waiting", "Waiting since", 140, False),
                                            ("place", "Place in its queue", 130, False)), 6)
        row = ttk.Frame(box)
        row.pack(fill="x")
        ttk.Button(row, text="Copy the job id", command=self.copy_job_id).pack(side="left")
        self.jobs_more = ttk.Label(row, text="", style="Hint.TLabel")
        self.jobs_more.pack(side="left", padx=10)
        for view in (self.running_view, self.waiting_view):
            view.bind("<Double-1>", lambda e: self.copy_job_id())

    def refresh_jobs(self):
        self.background("jobs", self.c.jobs, self.show_jobs)

    def show_jobs(self, result):
        for view in (self.running_view, self.waiting_view):
            view.delete(*view.get_children())
        if isinstance(result, Exception):
            self.jobs_note.config(text=f"The hub's queues cannot be read: {result}", style="Bad.TLabel")
            self.set_jobs_count(None)
            return
        now = time.time()
        for job in result["running"]:
            progress = job.get("progress")
            self.running_view.insert("", "end", iid=f"r{job['id']}", text=job["id"][:8], values=(
                (job.get("kind") or "?").replace("_", " "), describe_queue(job.get("queue") or job["capability"]),
                clock(job.get("started"), now), f"{progress * 100:.0f} %" if isinstance(progress, (int, float)) else "",
                job.get("node") or job["capability"]))
        for job in result["waiting"]:
            self.waiting_view.insert("", "end", iid=f"w{job['id']}", text=job["id"][:8], values=(
                (job.get("kind") or "?").replace("_", " "), describe_queue(job["queue"]),
                clock(job.get("submitted"), now), job["position"]))
        if not result["online"]:
            note, style = "This server is not connected: it takes no job (Connect, at the top).", "Warn.TLabel"
        elif not result["queues"]:
            note, style = "This server offers nothing to the hub yet, so no job can come to it.", "Warn.TLabel"
        else:
            note, style = f"Queues offered: {', '.join(result['queues'])}", "Hint.TLabel"
            if any(not j["card"] for j in result["running"] + result["waiting"]):
                note += ". Kind and times unknown (?): the hub publishes them from its next version on."
        self.jobs_note.config(text=note, style=style)
        self.jobs_more.config(text="; ".join(f"{n} more waiting in {q}" for q, n in result["more"].items()))
        if not result["running"]:
            self.running_view.insert("", "end", iid="none", text="", values=("", "nothing right now", "", "", ""))
        self.set_jobs_count((len(result["running"]), len(result["waiting"]) + sum(result["more"].values())))

    def set_jobs_count(self, counts):
        button, text = self.nav_buttons["jobs"]
        button.config(text=text if not counts else f"{text}   {counts[0]} \u00b7 {counts[1]}")

    def copy_job_id(self):
        for view in (self.running_view, self.waiting_view):
            selected = [i for i in view.selection() if i != "none"]
            if selected:
                job_id = selected[0][1:]
                self.root.clipboard_clear()
                self.root.clipboard_append(job_id)
                self.say(f"Copied the job id {job_id}")
                return
        self.say("Select a job first")

    # -- Fleet: the nodes connected to the same hub

    def build_fleet(self):
        ttk = self.ttk
        page = self.add_page("fleet", "Fleet", "\u2637  Fleet",
                             "The servers connected to the same hub, this one included, as each publishes itself. "
                             "A server leaves this list a few check intervals after its agent stops.")
        self.fleet_result = None
        self.fleet_note = ttk.Label(page, text="", style="Hint.TLabel", wraplength=820, justify="left")
        self.fleet_note.pack(anchor="w", pady=(0, 8))
        box = self.section(page, "Connected servers", expand=True, pady=0)
        self.fleet_view = self.tree(box, (("#0", "Server", 130, False), ("state", "State", 160, False),
                                          ("offers", "Offers", 170, True), ("jobs", "Jobs", 145, False),
                                          ("version", "Version", 75, False), ("seen", "Seen", 50, False),
                                          ("up", "Connected", 85, False)), 12)
        self.fleet_view.tag_configure("me", font=("TkDefaultFont", 10, "bold"))
        self.fleet_view.tag_configure("bad", foreground="#b42318")
        self.fleet_view.tag_configure("warn", foreground="#9a6700")
        self.fleet_queues = ttk.Label(box, text="", style="Hint.TLabel", wraplength=820, justify="left")
        self.fleet_queues.pack(anchor="w")
        self.fleet_view.bind("<<TreeviewSelect>>", lambda e: self.show_fleet_queues())

    def refresh_fleet(self):
        self.background("fleet", self.c.fleet, self.show_fleet)

    def show_fleet(self, result):
        view = self.fleet_view
        selected = view.selection()
        view.delete(*view.get_children())
        if isinstance(result, Exception):
            self.fleet_note.config(text=f"The hub cannot be read: {result}", style="Bad.TLabel")
            self.fleet_result = None
            self.show_fleet_queues()
            return
        self.fleet_result = result
        now = time.time()
        for node in result["nodes"]:
            jobs = f"{node['busy']} running" + (f", {node['pending']} waiting" if node["pending"] else "")
            tags = ["me"] if node["me"] else []
            if node["state"] in ("a capability failed", "not the hub's version"):
                tags.append("bad")
            elif node["state"] in ("leaving", "offers nothing"):
                tags.append("warn")
            view.insert("", "end", iid=node["name"], tags=tags,
                        text=("\u25cf " if node["me"] else "   ") + node["name"], values=(
                            node["state"], ", ".join(capability_title(c) for c in node["capabilities"]),
                            jobs, (node.get("version") or "?")[:8], ago(node["seen"], now), ago(node["started"], now)))
        if not result["nodes"]:
            view.insert("", "end", iid="none", text="", values=("no server connected", "", "", "", "", ""))
        kept = [i for i in selected if view.exists(i)]
        if kept:
            view.selection_set(kept)
        mine = any(n["me"] for n in result["nodes"])
        note = (f"{len(result['nodes'])} server(s) connected to the hub (hub code version "
                f"{result.get('hub_version') or '?'}). ")
        note += "\u25cf this server. Select one to see the queues it takes." if mine else \
            "This server is not among them: Connect, at the top."
        self.fleet_note.config(text=note, style="Hint.TLabel" if mine else "Warn.TLabel")
        button, text = self.nav_buttons["fleet"]
        button.config(text=f"{text}   {len(result['nodes'])}")
        self.show_fleet_queues()

    def show_fleet_queues(self):
        chosen = [i for i in self.fleet_view.selection() if i != "none"]
        node = next((n for n in (self.fleet_result or {}).get("nodes", []) if chosen and n["name"] == chosen[0]),
                    None)
        if node is None:
            self.fleet_queues.config(text="")
            return
        queues = ", ".join(describe_queue(q) for q in node["queues"]) or "none"
        self.fleet_queues.config(text=f"{node['name']} ({node.get('mode') or '?'} workers"
                                      f"{', through a tunnel' if node.get('tunnel') else ''}, code version "
                                      f"{node.get('version') or '?'}) takes: {queues}")

    # -- Capability pages

    def build_chat(self):
        ttk, tk = self.ttk, self.tk
        page = self.add_page("chat", "Chat", "Chat", "Language models served by Ollama on this machine.")
        self.capability_card(page, "llm")
        parts = self.chat_parts = self.model_tabs(
            page, "Models", "Model", self.pull_selected, self.delete_model,
            extra_here=(("offered", "Offered", 80, False),), here_options=True, more_options=True)
        self.ollama_note, self.models_here, self.models_more = parts["note"], parts["here"], parts["more"]
        self.pull_btn = parts["more_button"]
        self.models_here.bind("<Double-1>", lambda e: self.toggle_offered())
        self.models_more.bind("<Double-1>", lambda e: self.pull_selected())
        self.offer_all = tk.BooleanVar()
        ttk.Checkbutton(parts["here_options"], text="Offer every installed model", variable=self.offer_all,
                        command=self.set_offer_all).pack(side="left")
        ttk.Button(parts["here_buttons"], text="Offer / stop offering", command=self.toggle_offered).pack(side="left")
        self.pull_offer = tk.BooleanVar(value=True)
        ttk.Checkbutton(parts["more_options"], text="Offer what I download", variable=self.pull_offer).pack(
            side="left")
        self.pull_name = self.by_name(parts["more_options"], self.pull_model)
        self.pull_progress = ttk.Label(parts["more_buttons"], text="", style="Hint.TLabel")
        self.pull_progress.pack(side="left", padx=4)
        self.hint(parts["box"], "Level, a rough guide by size, not a benchmark: under 5 B parameters weak, up to "
                                "15 B medium, above strong. A model needs about its size in memory. "
                                "Names as on ollama.com/library.")

    def build_comfy(self, key: str):
        ttk, tk = self.ttk, self.tk
        title, nav, blurb, packs, _ = COMFY_PAGES[key]
        page = self.add_page(key, title, nav, blurb)
        self.capability_card(page, key)
        if not hasattr(self, "comfy_pages"):
            self.comfy_pages, self.template_runnable = {}, set()
            self.templates_auto, self.template_choice = {}, {}
            self.raw_var = tk.BooleanVar()   # raw workflows: with images
            self.raw_var.trace_add("write", lambda *_: self.mark_dirty())
        self.templates_auto[key], self.template_choice[key] = tk.BooleanVar(value=True), set()
        self.templates_auto[key].trace_add("write", lambda *_: self.mark_dirty())
        panes = ttk.Frame(page)
        panes.pack(fill="both", expand=True)
        needs = (("cpu", "CPU", 120, False), ("ram", "RAM", 80, False), ("gpu", "GPU", 110, False))
        parts = self.model_tabs(panes, "Model packs", "Pack", lambda: self.download_pack(key),
                                lambda: self.remove_pack(key), height=3, extra_here=needs, extra_more=needs)
        parts["box"].outer.pack_configure(pady=(0, 12))
        shared = sorted({name for (name, other) in PACK_CROSSOVER if name in packs})
        borrowed = {}
        for (name, other) in PACK_CROSSOVER:
            if other == key:
                borrowed.setdefault(COMFY_PAGES[comfy_page(name)][0], []).append(name)
        crossing = ((f"Shared: {', '.join(shared)} also serve{'s' if len(shared) == 1 else ''} other pages "
                     "(What for says which). ") if shared else "") + (
            "Also uses " + "; ".join(f"{', '.join(n)} from the {page} page" for page, n in borrowed.items()) + ". "
            if borrowed else "")
        self.hint(parts["box"], crossing + "Size: what removing frees. Level: a rough guide. CPU, RAM, GPU: what it "
                                           "needs while it runs, estimates (README, Requirements per model); keep "
                                           "2 to 4 GB of RAM free on top.")

        box = self.section(panes, "Templates offered", expand=True, pady=0,
                           action=("Check against ComfyUI", self.refresh_templates))
        opts = ttk.Frame(box)
        opts.pack(fill="x", pady=(0, 4))
        ttk.Checkbutton(opts, text=f"Every {title.lower().rstrip('s')} template this ComfyUI can run",
                        variable=self.templates_auto[key]).pack(side="left")
        if key == "images":
            ttk.Checkbutton(opts, text="Also raw workflows (admin keys)", variable=self.raw_var).pack(
                side="left", padx=16)
        view = self.tree(box, (("#0", "Template", 230, False), ("offered", "Chosen", 90, False),
                               ("here", "Runnable here", 440, True)), 3, selectmode="extended")
        view.bind("<Double-1>", lambda e: self.toggle_template(key))
        self.hint(box, "To offer only some templates, double-click them: this turns 'every template' off.")
        self.comfy_pages[key] = {"parts": parts, "templates": view}

    def build_tts(self):
        ttk, tk = self.ttk, self.tk
        page = self.scroll_area(self.add_page("tts", "Text to speech", "Text to speech",
                                              "Piper voices: fast, light, run on the CPU."))
        self.capability_card(page, "tts")
        parts = self.voice_parts = self.model_tabs(
            page, "Voices", "Voice", self.download_selected_voices, self.remove_voices, listen=True, height=12,
            extra_here=(("speakers", "Speakers offered", 120, False),), extra_more=(("speakers", "Speakers", 80, False),),
            more_options=True)
        self.voices_note, self.voices_here, self.voices_more = parts["note"], parts["here"], parts["more"]
        for view in (self.voices_here, self.voices_more):
            view.bind("<ButtonRelease-1>", lambda e, v=view: self.voice_clicked(v, e))
        self.voices_here.bind("<Double-1>", lambda e: self.open_speakers())
        self.voices_more.bind("<Double-1>", lambda e: self.download_selected_voices())
        ttk.Button(parts["here_buttons"], text="\U0001F50A Listen",
                   command=lambda: self.listen_selected_voice(self.voices_here)).pack(side="left")
        ttk.Button(parts["here_buttons"], text="Speakers\u2026", command=self.open_speakers).pack(side="left", padx=6)
        ttk.Button(parts["more_buttons"], text="\U0001F50A Listen",
                   command=lambda: self.listen_selected_voice(self.voices_more)).pack(side="left")
        options = parts["more_options"]
        ttk.Label(options, text="Language").pack(side="left")
        self.voice_language = tk.StringVar()
        self.voice_filter = ttk.Combobox(options, textvariable=self.voice_language, values=[], state="readonly",
                                         width=22)
        self.voice_filter.pack(side="left", padx=6)
        self.voice_filter.bind("<<ComboboxSelected>>", lambda e: self.show_voices())
        self.voice_language_codes = {}  # dropdown text -> language code ("" for all)
        ttk.Label(options, text="Search").pack(side="left", padx=(8, 4))
        self.voice_search = tk.StringVar()
        self.voice_search.trace_add("write", lambda *_: self.show_voices())
        ttk.Entry(options, textvariable=self.voice_search, width=10).pack(side="left")
        self.voice_name = self.by_name(options, self.download_voice, width=16)
        self.hint(parts["box"], "Every voice on this machine is offered, but those whose licence forbids commercial "
                                "use. Click \U0001F50A to hear a sample. 'Install more' leaves these out, and the "
                                "voices known as weak or experimental: they still download by name.")
        self.voice_rows = []

    def build_stt(self):
        page = self.add_page("stt", "Speech to text", "Speech to text",
                             "Whisper (faster-whisper): transcripts and subtitles, in about 100 languages.")
        self.capability_card(page, "stt")
        parts = self.whisper_parts = self.model_tabs(
            page, "Models", "Model", self.download_whisper, self.remove_whisper,
            extra_here=(("use", "Used", 90, False),), extra_more=(("use", "Used", 90, False),))
        self.whisper_note, self.whisper_here_view, self.whisper_more = parts["note"], parts["here"], parts["more"]
        self.whisper_more.bind("<Double-1>", lambda e: self.download_whisper())
        self.hint(parts["box"], "Downloading ahead is optional: a worker downloads the hub's default on its first "
                                "job, and any other size a client asks for. Level: by size, not a benchmark.")

    def build_studio(self):
        page = self.add_page("studio", "Studio voices", "Studio voices",
                             "Four packs of higher quality voices, for jobs that may take long. Clients ask for "
                             "a voice such as qwen:fr-serena.")
        self.capability_card(page, "studio")
        about = (("memory", "Memory", 80, False), ("time", "Time", 75, False))
        parts = self.studio_parts = self.model_tabs(
            page, "Models", "Model", self.download_studio, self.remove_studio,
            extra_here=(*about, ("offered", "Offered", 80, False)), extra_more=about, level=False,
            what="Languages")
        self.studio_here, self.studio_more = parts["here"], parts["more"]
        self.studio_more.bind("<Double-1>", lambda e: self.download_studio())
        self.studio_here.bind("<Double-1>", lambda e: self.toggle_studio_pack())
        self.ttk.Button(parts["here_buttons"], text="Offer / stop offering",
                        command=self.toggle_studio_pack).pack(side="left")
        self.hint(parts["box"], "Time: to make one minute of audio on six fast processor cores. Memory: what a pack "
                                "needs while it speaks; one this machine cannot hold is not offered. Pocket TTS has "
                                "one model per language, offered together: a language missing here downloads itself "
                                "with its first job.")

    def show_studio(self, models: list[dict]):
        self.studio_rows = {m["name"]: m for m in models}
        here = [m for m in models if m["downloaded"]]
        total = human_size(sum(m["size"] for m in models))
        note = f"Models in {self.c.studio_dir()}: {len(here)} here, {total}."
        if here and self.c.capabilities().get("studio") is None:
            note += " Not offered: tick 'Offer to the hub' above."
        self.studio_parts["note"].config(text=note)
        self.fill_tabs(
            self.studio_parts,
            [(m["name"], (human_size(m["size"]), m["memory"], m["pace"], "yes" if m["offered"] else "no",
                          m["languages"]), m["title"]) for m in here],
            [(m["name"], (m["download"] + (f" ({human_size(m['size'])} here)" if m["size"] else ""), m["memory"],
                          m["pace"], m["languages"]), m["title"]) for m in models if not m["downloaded"]])
        self.summary["studio"] = ", ".join(dict.fromkeys(
            STUDIO_PACK_INFO[m["pack"]][0] for m in here)) or "4 packs of higher quality voices, none downloaded"

    def download_studio(self):
        from tkinter import messagebox

        names = list(self.studio_more.selection())
        if not names:
            self.say("Select one or more models in 'Install more'")
            return
        try:
            command = self.c.studio_download_command(names)
        except ValueError as e:
            messagebox.showinfo("Download", str(e), parent=self.root)
            return

        def then(code):
            if code == 0:
                self.c.studio_downloaded(names)
                self.load_capabilities()
            self.refresh_models()

        self.run_command("studio", command, then,
                         title=f"Download {', '.join(self.studio_rows[n]['title'] for n in names)}")

    def remove_studio(self):
        from tkinter import messagebox

        names = list(self.studio_here.selection())
        if not names:
            self.say("Select one or more models in 'On this machine'")
            return
        titles = ", ".join(self.studio_rows[n]["title"] for n in names)
        if not messagebox.askyesno("Remove", f"Delete {titles} from this machine?\n\nDownload it again to use it "
                                   "here.", icon="warning", parent=self.root):
            return
        freed = 0
        for name in names:
            try:
                freed += self.c.remove_studio_model(name)
            except (OSError, ValueError) as e:
                messagebox.showerror("Remove", f"{name}: {e}", parent=self.root)
                break
        self.load_capabilities()
        self.say(f"Removed {titles}: {human_size(freed)} freed")
        self.refresh_models()

    def toggle_studio_pack(self):
        from tkinter import messagebox

        packs = {self.studio_rows[n]["pack"] for n in self.studio_here.selection()}
        if not packs:
            self.say("Select one or more models in 'On this machine'")
            return
        now = set(self.c.offered_studio_packs())
        try:
            self.c.set_studio_packs(sorted(now ^ packs))
        except ValueError as e:
            messagebox.showerror("Studio voices", str(e), parent=self.root)
            return
        self.load_capabilities()
        self.show_studio(self.c.studio_models())

    def build_clone(self):
        ttk = self.ttk
        page = self.add_page("clone", "Voice cloning", "Voice cloning",
                             "Speech in the voice of a short reference clip, with Chatterbox. Clients ask "
                             "for the voice clone:<name>.")
        self.capability_card(page, "clone")
        box = self.section(page, "Reference voices", expand=True, pady=0)
        self.clone_view = self.tree(box, (("#0", "Name (clone:<name>)", 300, True),
                                          ("listen", "\U0001F50A", 40, False), ("language", "Language", 100, False),
                                          ("length", "Length", 80, False)), 5)
        self.clone_view.bind("<ButtonRelease-1>", self.clone_clicked)
        row = ttk.Frame(box)
        row.pack(fill="x")
        ttk.Button(row, text="Add from a WAV file\u2026", command=self.add_clone_voice).pack(side="left")
        ttk.Button(row, text="Delete\u2026", command=self.delete_clone_voice).pack(side="left", padx=6)
        self.clone_note = ttk.Label(row, text="", style="Hint.TLabel")
        self.clone_note.pack(side="left", padx=6)
        self.hint(box, "Only with the person's permission: anyone using the hub can then speak with their voice.")

    # -- Plumbing: background work, results back on the Tk thread

    def background(self, name: str, work, done=None):
        """work() in a thread; done(result_or_exception) on the Tk thread. One task per name at once."""
        if name in self.busy:
            return
        self.busy.add(name)
        self.update_buttons()

        def target():
            try:
                result = work()
            except Exception as e:  # shown, never crashes the window
                result = e
            self.events.put((name, done, result))

        threading.Thread(target=target, daemon=True).start()

    def call_soon(self, fn, *args):
        self.events.put((None, lambda _: fn(*args), None))

    def pump(self):
        try:
            while True:
                name, done, result = self.events.get_nowait()
                if name:
                    self.busy.discard(name)
                if done:
                    try:
                        done(result)
                    except Exception as e:
                        self.say(f"error: {e}")
                self.update_buttons()
        except queue.Empty:
            pass
        self.root.after(100, self.pump)

    def say(self, text: str):
        self.status_bar.config(text=text)
        self.append_output(text)

    def run_command(self, name: str, cmd: list, then=None, title: str = ""):
        """A command whose output goes to the log; then(exit code) after."""
        self.append_output(f"$ {' '.join(cmd)}")
        self.status_bar.config(text=f"{title or name}…")

        def work():
            return run_streaming(cmd, lambda line: self.call_soon(self.append_output, line), self.c.script_env())

        def done(code):
            if isinstance(code, Exception):
                self.say(f"{title or name}: failed to run ({code})")
                code = -1
            else:
                self.say(f"{title or name}: {'done' if code == 0 else f'failed (exit {code}), see the log'}")
            if then:
                then(code)
            self.refresh()

        self.background(name, work, done)

    def tick(self):
        if self.current_tab() in ("overview", "chat", *COMFY_PAGES, "tts", "stt", "clone", "studio"):
            self.refresh()
        self.refresh_jobs()   # its count in the side bar, wherever the window is
        if self.current_tab() == "fleet":
            self.refresh_fleet()
        self.root.after(REFRESH_MS, self.tick)

    def refresh_all(self):
        self.refresh()
        self.load_capabilities()
        self.refresh_models()

    def update_buttons(self):
        connecting = bool(self.busy & {"connect", "disconnect", "join", "git", "clone", "install"})
        for button in (self.connect_btn, self.disconnect_btn, self.join_btn, self.leave_btn):
            button.state(["disabled"] if connecting else ["!disabled"])
        self.pull_btn.state(["disabled"] if "pull" in self.busy else ["!disabled"])

    # -- Connection state

    def refresh(self):
        self.background("status", self.c.status, self.show_status)

    def show_status(self, s):
        if isinstance(s, Exception):
            self.headline.config(text=f"Error: {s}", style="HeadBad.TLabel")
            return
        f = self.fields
        if not s.get("configured"):
            self.headline.config(text="Not set up", style="HeadBad.TLabel")
            self.subline.config(text="Join a hub with a join code (Overview) to start.")
            f["name"].config(text=s.get("error", ""))
            for key in f:
                if key != "name":
                    f[key].config(text="")
            return
        node = s.get("node") or {}
        hub_state = s.get("hub_state") or {}
        running = bool(s.get("agent_pid"))
        online = running and s.get("redis") == "ok" and bool(node)
        busy = sum(int(u.get("busy") or 0) for u in (node.get("units") or {}).values())
        self.leaving = bool(s.get("leaving")) and running
        self.leave_btn.config(text="Cancel leaving" if self.leaving else "Finish jobs, then leave")
        if self.leaving:
            self.headline.config(text=f"● {s['name']}: leaving, {busy} job(s) to finish, no new one",
                                 style="HeadWarn.TLabel")
        elif s.get("left") and not running:
            self.headline.config(text=f"○ {s['name']}: " + ("stopped, not started with this computer (Connect)"
                                 if not s.get("start_with_computer", True) else
                                 "left the fleet (Connect to join again)"), style="HeadBad.TLabel")
        elif online and node.get("units") and all(str(u.get("status") or "").startswith("failed")
                                                  for u in node["units"].values()):
            self.headline.config(text=f"● {s['name']}: connected, but nothing can run here (see Overview)",
                                 style="HeadBad.TLabel")
        elif online and node.get("version_ok"):
            self.headline.config(text=f"● {s['name']}: connected, working for the hub", style="HeadGood.TLabel")
        elif online:
            self.headline.config(text=f"● {s['name']}: connected, waiting for the hub's code version",
                                 style="HeadWarn.TLabel")
        elif running:
            self.headline.config(text=f"● {s['name']}: agent running, hub not reached yet", style="HeadWarn.TLabel")
        else:
            self.headline.config(text=f"○ {s['name']}: disconnected", style="HeadBad.TLabel")
        units = node.get("units") or {}
        self.subline.config(text=f"Hub {s.get('hub') or '?'}  \u00b7  " + (
            f"{len(units)} capabilit{'y' if len(units) == 1 else 'ies'} published, "
            f"{sum(int(u.get('busy') or 0) for u in units.values())} job(s) running" if node else "not published"))
        f["name"].config(text=f"{s['name']}  (workers: {node.get('mode') or s.get('mode')})")
        f["hub"].config(text=s.get("hub", ""))
        f["agent"].config(text=f"running (pid {s['agent_pid']})" if running else "not running")
        f["autostart"].config(text=autostart_text(s.get("autostart"), s.get("start_with_computer", True)))
        if hasattr(self, "boot_var") and self.boot_var.get() != s.get("start_with_computer", True):
            self.boot_var.set(s.get("start_with_computer", True))
        f["tunnel"].config(text=s.get("tunnel", "none (hub machine)"))
        f["redis"].config(text=s.get("redis", "?"))
        local, hub = s.get("local_version"), hub_state.get("version")
        running_version = node.get("version")
        text = f"this clone {local}, hub {hub or '?'}"
        if running_version and running_version != local:
            text += f", workers run {running_version}"
        if node.get("update"):
            text += f"  ({node['update']})"
        f["version"].config(text=text)
        f["queues"].config(text=", ".join(node.get("queues") or []) or "none")
        text, level = cpu_summary(s)
        f["cpu"].config(text=text, style=f"{level}.TLabel")
        f["config"].config(text=s.get("config", ""))
        self.online = bool(node)
        self.units = {label.split(":")[0]: unit for label, unit in units.items()}
        self.update_overview()

    def toggle_start_with_computer(self):
        on = self.boot_var.get()
        try:
            self.c.set_start_with_computer(on)
        except OSError as e:
            self.boot_var.set(not on)
            self.say(f"Not changed: {e}")
            return
        self.say("Starts with this computer" if on else
                 "Not started with this computer any more: after a restart, Connect to work for the hub")
        self.refresh()

    def connect(self):
        if not self.c.config_path():
            self.join_dialog()
            return
        self.run_command("connect", self.c.connect_command(), title="Connect")

    def leave_after_jobs(self):
        """No new job; once the running ones are done, the agent leaves the fleet (drain). Again: cancelled."""
        from tkinter import messagebox
        if not self.c.config_path():
            return
        if getattr(self, "leaving", False):
            self.run_command("drain", self.c.drain_command(cancel=True), title="Cancel leaving")
            return
        if not messagebox.askyesno("Finish jobs, then leave", (
                "Take no new job from now on. The jobs running now finish, however long they take; then this "
                "server leaves the fleet and the hub no longer lists it. It is not started again (not even at "
                "boot) until you press Connect.\n\nWhile it waits, the same button cancels it.")):
            return
        self.run_command("drain", self.c.drain_command(), title="Finish jobs, then leave")

    def disconnect(self):
        from tkinter import messagebox
        if not messagebox.askyesno("Disconnect", "Leave the fleet?\n\nRunning jobs finish first (this can take "
                                   "a while), then the agent and its workers stop and the autostart is removed. "
                                   "Engines and models stay; Connect joins again."):
            return
        self.run_command("disconnect", self.c.disconnect_command(), title="Disconnect")

    def join_dialog(self):
        if not self.c.config_path():
            self.setup_dialog()
            return
        tk, ttk = self.tk, self.ttk
        dialog = tk.Toplevel(self.root)
        dialog.title("Join a hub")
        dialog.transient(self.root)
        ttk.Label(dialog, padding=10, wraplength=520, justify="left", text=(
            "Paste the join code made on the hub (scripts/fleet-hub.sh add-worker NAME). The server's name "
            "comes with the code; a code of another hub moves this server there. The capabilities set here "
            "are kept.")).pack(fill="x")
        text = tk.Text(dialog, height=8, width=70, wrap="char")
        text.pack(fill="both", expand=True, padx=10)
        buttons = ttk.Frame(dialog, padding=10)
        buttons.pack(fill="x")

        def join():
            code = text.get("1.0", "end").strip()
            if not code:
                return
            dialog.destroy()
            self.join(code)

        ttk.Button(buttons, text="Join", command=join).pack(side="right")
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right", padx=6)
        text.focus_set()

    def setup_dialog(self, code: str = ""):
        """First run: a join code and what to offer; then git, the code and the install script, in the log."""
        tk, ttk = self.tk, self.ttk
        from tkinter import messagebox
        if "install" in self.busy:
            self.show_page("log")
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Set up this machine")
        dialog.transient(self.root)
        ttk.Label(dialog, padding=(12, 12, 12, 4), wraplength=560, justify="left", text=(
            "This machine is not part of a JARVIS fleet yet. Paste the join code made for it on the hub "
            "(scripts/fleet-hub.sh add-worker NAME), choose what it offers, then Set up.\n\n"
            "The setup installs what is missing (git, the JARVIS code, Python, Ollama, voices...) and asks for "
            "your password when a step needs it. It can take a while: follow it on the Log page. Everything "
            "else (more models, voices, images) is added afterwards from this window.")).pack(fill="x")
        text = tk.Text(dialog, height=6, width=72, wrap="char")
        text.pack(fill="both", expand=True, padx=12)
        if code:
            text.insert("1.0", code)
        offers = ttk.Frame(dialog, padding=(12, 8))
        offers.pack(fill="x")
        choices = {}
        for key, label, on in (("llm", "Chat: Ollama with the hub's default model", True),
                               ("tts", "Text to speech: Piper, the hub's default voice", True),
                               ("stt", "Speech to text: Whisper", True),
                               ("images", "Images: ComfyUI with SD 1.5 (~2 GB, slow without a GPU)", False)):
            choices[key] = tk.BooleanVar(value=on)
            ttk.Checkbutton(offers, text=label, variable=choices[key]).pack(anchor="w")
        buttons = ttk.Frame(dialog, padding=12)
        buttons.pack(fill="x")

        def start():
            value = "".join(text.get("1.0", "end").split())
            try:
                jn.decode_join(value)
            except Exception as e:
                messagebox.showerror("Set up", f"Not a join code: {e}", parent=dialog)
                return
            chosen = {k: v.get() for k, v in choices.items()}
            if not any(chosen.values()):
                messagebox.showerror("Set up", "Choose at least one thing this machine offers.", parent=dialog)
                return
            dialog.destroy()
            self.setup(value, chosen)

        ttk.Button(buttons, text="Set up", command=start).pack(side="right")
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right", padx=6)
        text.focus_set()

    def setup(self, code: str, offers: dict):
        from tkinter import messagebox
        self.c.state_dir.mkdir(parents=True, exist_ok=True)
        code_file = self.c.state_dir / "join_code.txt"
        code_file.write_text(code)
        try:
            os.chmod(code_file, 0o600)
        except OSError:
            pass
        steps = []
        if FROZEN:
            if not self.c.git():
                steps.append(("git", self.c.git_install_command, "Install git"))
            steps.append(("clone", self.c.clone_command, "Get the JARVIS code"))
        steps.append(("install", lambda: self.c.install_command(code_file, offers), "Set up this machine"))
        self.show_page("log")

        def finish(code):
            code_file.unlink(missing_ok=True)
            if code == 0:
                self.load_capabilities()
                self.refresh_all()
                self.show_page("overview")
                messagebox.showinfo("Set up", "This machine is set up and connected to the hub. Its pages manage "
                                              "what it offers from now on.")
            else:
                messagebox.showerror("Set up", "The setup stopped: the Log page shows why. Set up again carries "
                                               "on from there.")

        def run(i):
            if i == len(steps):
                finish(0)
                return
            name, make, title = steps[i]
            try:
                command = make()
            except Exception as e:
                self.append_output(f"{title}: {e}")
                finish(1)
                return
            self.run_command(name, command, lambda code: run(i + 1) if code == 0 else finish(code), title=title)

        run(0)

    def join(self, code: str):
        from tkinter import messagebox
        try:
            raw = self.c.raw_config() if self.c.config_path() else {}
        except Exception as e:
            messagebox.showerror("Join", f"Configuration unreadable: {e}")
            return
        if not self.c.config_path():
            self.setup_dialog(code)
            return
        capabilities = raw.get("capabilities") or {}
        self.c.state_dir.mkdir(parents=True, exist_ok=True)
        code_file = self.c.state_dir / "join_code.txt"
        code_file.write_text(code)
        try:
            os.chmod(code_file, 0o600)
        except OSError:
            pass

        def after_join(exit_code):
            code_file.unlink(missing_ok=True)
            if exit_code != 0:
                return
            try:
                self.c.apply_capabilities(capabilities)
            except Exception as e:
                self.say(f"joined, but the capabilities were not restored: {e}")
            self.load_capabilities()
            self.run_command("connect", self.c.connect_command(), title="Connect")

        self.run_command("join", self.c.join_command(code_file, raw), after_join, title="Join")

    # -- Chat models, packs, voices

    def llm_spec(self) -> dict | None:
        spec = (self.raw.get("capabilities") or {}).get("llm")
        if spec is None:
            return None
        return {"max": spec} if isinstance(spec, int) else dict(spec)

    def refresh_models(self):
        def work():
            try:
                models, error = self.c.ollama_list(), None
            except Exception as e:
                models, error = [], e
            return (models, error, self.c.comfy_packs(), self.c.comfy_installed(), self.c.voice_catalog(),
                    self.c.clone_voices(), self.c.whisper_models(), self.c.whisper_settings())

        self.background("models", work, self.show_models)

    def show_models(self, result):
        if isinstance(result, Exception):
            self.say(f"models: {result}")
            return
        models, error, packs, comfy, voices, clones, whisper, settings = result
        self.installed_models = [m["name"] for m in models]
        try:
            self.raw = self.c.raw_config()
        except Exception:
            pass
        spec = self.llm_spec()
        offered = "off" if spec is None else spec.get("models", "auto")
        self.offer_all.set(offered == "auto")
        if error:
            self.ollama_note.config(text=f"Ollama not answering at {self.c.ollama_url()}: {error}", style="Bad.TLabel")
        elif spec is None:
            self.ollama_note.config(text="Chat is not offered: tick 'Offer to the hub' above", style="Warn.TLabel")
        else:
            pass  # written with the list below
        notes = {name: what for name, _, _, what in CHAT_CATALOG}
        rows = []
        for m in models:
            is_offered = spec is not None and (offered == "auto" or (isinstance(offered, list) and m["name"] in offered))
            rows.append((0, chat_level(m["family"]), m["size"], m["name"], (
                chat_level(m["family"]), human_size(m["size"]), "yes" if is_offered else "no",
                notes.get(m["name"]) or f"{m['family']} parameters")))
        for name in offered if isinstance(offered, list) else []:
            if name not in self.installed_models:
                rows.append((1, "", 0, name, ("", "", "Offered to the hub but not here: download it")))
        for name, level, gb, what in CHAT_CATALOG:
            if name not in self.installed_models and not any(r[3] == name for r in rows):
                rows.append((1, level, gb * 1e9, name, (level, human_size(gb * 1e9), what)))
        rows.sort(key=lambda r: (r[0], level_order(r[1]), r[2], r[3]))
        self.fill_tabs(self.chat_parts, [(r[3], r[4]) for r in rows if r[0] == 0],
                       [(r[3], r[4]) for r in rows if r[0] == 1])
        total = sum(m["size"] for m in models)
        if not error:
            self.ollama_note.config(text=f"Ollama at {self.c.ollama_url()}: {len(models)} model(s) here, "
                                         f"{human_size(total)}." + (" Chat is not offered: tick 'Offer to the hub' "
                                                                    "above." if spec is None else ""),
                                    style="Warn.TLabel" if spec is None else "TLabel")

        def pack_row(p, here: bool):
            gb = PACK_GB.search(p["what"])
            what = PACK_GB.sub("", p["what"], count=1)
            if crossover(p["name"]):
                what += " \u2013 " + crossover(p["name"])
            if p["installed"] is None:  # some of its files: in both tabs
                what = ("Incomplete: " if here else "Complete it: ") + what
            size = human_size(p["size"]) if here else (f"~{gb.group(1)} GB" if gb else "")
            return p["name"], (PACK_LEVEL.get(p["name"], ""), size, *pack_requirements(p["name"]), what)

        packs_sorted = sorted(packs, key=lambda p: (level_order(PACK_LEVEL.get(p["name"], "")), p["name"]))
        self.pack_rows = {p["name"]: p for p in packs}
        here = sum(p["size"] for p in packs) + sum(  # the shared files once
            (self.c.comfy_models_dir() / f).stat().st_size for f in {f for p in packs for f in p["shared"]}
            if (self.c.comfy_models_dir() / f).is_file())
        for key, page in self.comfy_pages.items():
            mine = [p for p in packs_sorted if comfy_page(p["name"]) == key]
            self.fill_tabs(page["parts"],
                           [pack_row(p, True) for p in mine if comfy and p["installed"] is not False],
                           [pack_row(p, False) for p in mine if not comfy or p["installed"] is not True])
            page["parts"]["note"].config(
                text=f"{len([p for p in mine if p['installed']])} of these {len(mine)} pack(s) here. ComfyUI "
                     f"models, every page: {human_size(here)} in {self.c.comfy_models_dir().name}/."
                if comfy else "ComfyUI is not installed on this machine.")
        self.show_clone_voices(clones)
        self.show_studio(self.c.studio_models())
        self.voice_rows = voices
        languages = self.c.voice_languages(self.c.proposed_voices(voices))
        current = self.voice_language_codes.get(self.voice_language.get(), "fr_FR")
        self.voice_language_codes = {f"All languages ({len(languages)})": ""}
        for code, label, count in languages:
            self.voice_language_codes[f"{label} \u2013 {count}"] = code
        self.voice_filter.config(values=list(self.voice_language_codes))
        by_code = {code: text for text, code in self.voice_language_codes.items()}
        self.voice_language.set(by_code.get(current) or next(iter(self.voice_language_codes)))
        self.show_voices()
        self.show_whisper(whisper, settings)

        if error:
            self.summary["llm"] = "Ollama not answering"
        else:
            count = len(models) if offered == "auto" else len([m for m in models if m["name"] in offered]) \
                if isinstance(offered, list) else 0
            self.summary["llm"] = f"{len(models)} model(s) installed, {count} offered"
        for kind in COMFY_KINDS:
            ready = [p["name"] for p in packs if p["installed"] and comfy_page(p["name"]) == kind]
            self.summary[f"packs_{kind}"] = ("packs: " + ", ".join(ready)) if comfy and ready else \
                "no model pack" if comfy else "ComfyUI not installed"
            self.summary.setdefault(kind, self.summary[f"packs_{kind}"])
        self.summary["tts"] = f"{len([v for v in voices if v['installed']])} Piper voice(s) installed"
        self.summary["stt"] = (f"Whisper {settings['model']}" + (", downloaded" if any(
            m["name"] == settings["model"] for m in whisper) else ", downloaded on the first job"))
        self.summary["clone"] = f"{len(clones)} reference voice(s)"
        self.update_overview()

    def show_voices(self):
        """The voices of the chosen language (or those here), here first, then by language and level."""
        default = self.c.default_voice()
        installed = [v for v in self.voice_rows if v["installed"]]
        spec = (self.raw.get("capabilities") or {}).get("tts")
        note = f"Piper voices in {self.c.voices_dir()}: {len(installed)} here, " \
               f"{human_size(sum(v['size'] for v in installed))}."
        if spec is None:
            self.voices_note.config(text=note + " Text to speech is not offered: tick 'Offer to the hub' above.",
                                    style="Warn.TLabel")
        else:
            self.voices_note.config(text=note + (f" Jobs that name no voice use {default}." if default else ""),
                                    style="TLabel")
        language = self.voice_language_codes.get(self.voice_language.get(), "")
        search = self.voice_search.get().strip().casefold()
        more = [v for v in self.c.proposed_voices(self.voice_rows) if language in ("", v["language"])
                and (not search or search in v["name"].casefold() or search in v["language_name"].casefold())]

        def row(v):
            return v["name"], ("\U0001F50A", VOICE_LEVEL.get(v["quality"], v["quality"]),
                               human_size(v["size"]) if v["size"] else "",
                               self.speakers_text(v) if v["installed"] else str(len(v["speakers"]) or 1),
                               v["language_name"] + ("  (the hub's default)" if v["name"] == default else ""))

        self.fill_tabs(self.voice_parts, [row(v) for v in installed], [row(v) for v in more])

    def fill(self, view, rows):
        """Replaces a list's rows (iid, values[, name shown]), keeping the selection that still exists."""
        selected = set(view.selection())
        view.delete(*view.get_children())
        for iid, values, *text in rows:
            view.insert("", "end", iid=iid, text=text[0] if text else iid, values=values)
        keep = [i for i in selected if view.exists(i)]
        if keep:
            view.selection_set(keep)

    def show_whisper(self, models: list[dict], settings: dict):
        here = {m["name"]: m for m in models}
        default = settings["model"]
        self.whisper_note.config(text=f"Whisper models in {self.c.whisper_dir()}: {len(models)} here. The hub's "
                                      f"default is {default}, on the {settings['device'].upper()} "
                                      f"({settings['compute']}).")
        rows = []
        for name, _, level, gb, what in WHISPER_CATALOG:
            m = here.pop(name, None)
            rows.append((m is None, name, (level, human_size(m["size"] if m else gb * 1e9),
                                           "default" if name == default else "if asked", what)))
        for name, m in here.items():  # downloaded, not in the list above
            rows.append((False, name, (whisper_level(name), human_size(m["size"]),
                                       "default" if name == default else "if asked", "")))
        if default not in {r[1] for r in rows}:
            rows.append((True, default, (whisper_level(default), "", "default", "The hub's choice")))
        self.fill_tabs(self.whisper_parts, [(name, values) for more, name, values in rows if not more],
                       [(name, values) for more, name, values in rows if more])
        self.whisper_here = {r[1] for r in rows if not r[0]}

    def download_whisper(self):
        from tkinter import messagebox
        wanted = [n for n in self.whisper_more.selection() if n not in getattr(self, "whisper_here", set())]
        if not wanted:
            self.say("Select one or more models in 'Install more'")
            return
        try:
            commands = [(name, self.c.whisper_download_command(name)) for name in wanted]
        except (RuntimeError, ValueError) as e:
            messagebox.showinfo("Download", str(e))
            return

        def step(rest):
            if not rest:
                return
            (name, command), more = rest[0], rest[1:]
            self.run_command("whisper", command, lambda code: (self.refresh_models(), code == 0 and step(more)),
                             title=f"Download Whisper {name}" + (f" ({len(more)} more after)" if more else ""))

        step(commands)

    def remove_whisper(self):
        from tkinter import messagebox
        here = getattr(self, "whisper_here", set())
        selected = [n for n in self.whisper_here_view.selection() if n in here]
        if not selected:
            self.say("Select one or more models in 'On this machine'")
            return
        default = self.c.whisper_settings()["model"]
        text = f"Delete the Whisper model(s) {', '.join(selected)} from this machine?\n\nA job that asks for " \
               "one downloads it again."
        if default in selected:
            text += f"\n\n{default} is the hub's default: the next transcription waits for its download."
        if not messagebox.askyesno("Remove", text, icon="warning"):
            return
        freed = 0
        for name in selected:
            try:
                freed += self.c.remove_whisper(name)
            except (OSError, ValueError) as e:
                messagebox.showerror("Remove", f"{name}: {e}")
                break
        self.say(f"Removed Whisper {', '.join(selected)}: {human_size(freed)} freed")
        self.refresh_models()

    def save_llm_models(self, models):
        """models: a list or "auto"; written to capabilities.llm.models (chat turned on if off)."""
        self.c.set_llm_models(models)
        self.load_capabilities()
        self.say("Saved: the agent picks it up within a few seconds")

    def set_offer_all(self):
        from tkinter import messagebox
        try:
            if self.offer_all.get():
                self.save_llm_models("auto")
            else:
                self.save_llm_models(list(self.installed_models))
        except Exception as e:
            messagebox.showerror("Models", str(e))
        self.refresh_models()

    def toggle_offered(self):
        from tkinter import messagebox
        spec = self.llm_spec() or {}
        listed = spec.get("models") if isinstance(spec.get("models"), list) else []
        selected = [n for n in self.models_here.selection() if n in self.installed_models or n in listed]
        if not selected:
            self.say("Select a model here, or one offered but not here")
            return
        current = spec.get("models", "auto") if spec else []
        offered = list(self.installed_models) if current == "auto" else list(current)
        for name in selected:
            if name in offered and spec:
                offered.remove(name)
            elif name not in offered:
                offered.append(name)
        try:
            if not offered:
                if not messagebox.askyesno("Models", "No model offered: turn chat off for this server?"):
                    return
                raw = self.c.raw_config()
                raw.get("capabilities", {}).pop("llm", None)
                self.c.save_raw_config(raw)
                self.load_capabilities()
            else:
                self.save_llm_models(sorted(offered))
        except Exception as e:
            messagebox.showerror("Models", str(e))
        self.refresh_models()

    def delete_model(self):
        from tkinter import messagebox
        selected = [n for n in self.models_here.selection() if n in getattr(self, "installed_models", [])]
        if not selected or not messagebox.askyesno(
                "Delete", f"Delete {', '.join(selected)} from this machine?\nIt has to be downloaded again to be used."):
            return

        def work():
            for name in selected:
                self.c.ollama_delete(name)
            spec = self.llm_spec()
            if spec and isinstance(spec.get("models"), list):
                remaining = [m for m in spec["models"] if m not in selected]
                return remaining
            return None

        def done(result):
            if isinstance(result, Exception):
                messagebox.showerror("Delete", str(result))
            elif result is not None:
                if result:
                    self.save_llm_models(result)
                else:
                    self.say("Deleted: chat offers nothing now")
            self.refresh_models()

        self.background("delete", work, done)

    def pull_selected(self):
        installed = set(getattr(self, "installed_models", []))
        wanted = [n for n in self.models_more.selection() if n not in installed]
        if not wanted:
            self.say("Select one or more models in 'Install more'")
            return
        self.pull_model(wanted[0], wanted[1:])

    def pull_model(self, name: str | None = None, rest=()):
        """Downloads a model through Ollama, then the next of rest."""
        from tkinter import messagebox
        name = (name or self.pull_name.get()).strip()
        if not name or "pull" in self.busy:
            return
        offer = self.pull_offer.get()
        self.pull_progress.config(text="starting…")

        def progress(text):
            self.call_soon(lambda: self.pull_progress.config(text=text))

        def done(result):
            if isinstance(result, Exception):
                self.pull_progress.config(text="failed")
                messagebox.showerror("Pull", f"{name}: {result}")
                return
            self.pull_progress.config(text=f"{name} installed")
            self.say(f"{name} installed")
            spec = self.llm_spec()
            if offer and (spec is None or isinstance(spec.get("models"), list)):
                current = list((spec or {}).get("models") or [])
                if name not in current:
                    try:
                        self.save_llm_models(sorted(current + [name]))
                    except Exception as e:
                        messagebox.showerror("Pull", str(e))
            self.refresh_models()
            if rest:
                self.pull_model(rest[0], rest[1:])

        self.background("pull", lambda: self.c.ollama_pull(name, progress), done)

    def download_pack(self, page: str = "images"):
        selected = self.comfy_pages[page]["parts"]["more"].selection()
        if not selected:
            self.say("Select one or more packs (Ctrl or Shift + click for several)")
            return
        if not self.c.comfy_installed():
            from tkinter import messagebox
            messagebox.showinfo("ComfyUI", "ComfyUI is not installed on this machine: run "
                                "scripts/install-comfyui.sh (Windows: .ps1) first, or install the server "
                                "again with --images / -Images.")
            return
        self.run_command("pack", self.c.download_script("comfy", *selected),
                         lambda code: self.refresh_models(), title=f"Download {', '.join(selected)}")

    def remove_pack(self, page: str = "images"):
        from tkinter import messagebox
        from tkinter import messagebox as box
        rows = getattr(self, "pack_rows", {})
        selected = list(self.comfy_pages[page]["parts"]["here"].selection())
        if not selected:
            box.showinfo("Remove a model pack", "Select a pack first.")
            return
        if not rows.get(selected[0], {}).get("size"):
            shared = rows.get(selected[0], {}).get("shared")
            box.showinfo("Remove a model pack", f"{selected[0]} has nothing of its own on this machine" + (
                f": what is left ({', '.join(shared)}) is used by another pack, removed with it." if shared else "."))
            return
        name = selected[0]
        pack = self.pack_rows[name]
        users = [other for other, need in PACK_NEEDS.items()
                 if need == name and self.pack_rows.get(other, {}).get("installed")]
        templates = pack["what"].rsplit("(", 1)[-1].rstrip(")")
        text = (f"Delete the {name} pack from this machine ({human_size(pack['size'])})?\n\n"
                f"Its templates ({templates}) stop being runnable here, and this server stops offering them "
                "within a minute. A job running with it now fails. Download it again to get it back.")
        if users:
            text += f"\n\n{', '.join(users)} needs it too: those templates stop working as well."
        if crossover(name):
            text += f"\n\n{crossover(name)}."
        if not messagebox.askyesno("Remove a model pack", text, icon="warning"):
            return

        def done(result):
            if isinstance(result, Exception):
                messagebox.showerror("Remove a model pack", str(result))
            else:
                kept = "\n".join(f"Kept {f}: {', '.join(u)} uses it." for f, u in result["kept"].items())
                text = (f"{name}: {len(result['removed'])} file(s) removed, {human_size(result['freed'])} freed."
                        if result["removed"] else f"{name}: nothing removed.") + (f"\n\n{kept}" if kept else "")
                self.say(text.replace("\n\n", " ").replace("\n", " "))
                messagebox.showinfo("Remove a model pack", text)
            self.refresh_models()
            self.refresh_templates()

        self.background("remove", lambda: self.c.remove_pack(name), done)

    def remove_voices(self):
        from tkinter import messagebox
        installed = {v["name"]: v for v in self.voice_rows if v["installed"]}
        selected = [n for n in self.voices_here.selection() if n in installed]
        if not selected:
            self.say("Select one or more voices in 'On this machine'")
            return
        text = f"Delete {', '.join(selected)} from this machine?\n\nThis server stops offering " + (
            "it" if len(selected) == 1 else "them") + " within a minute. Download again to get it back."
        default = self.c.default_voice()
        if default in selected:
            text += f"\n\n{default} is the hub's default voice: the jobs that name no voice use it."
        if not messagebox.askyesno("Remove voices", text, icon="warning"):
            return
        freed, removed = 0, []
        for name in selected:
            try:
                freed += self.c.remove_voice(name)
                removed.append(name)
            except (OSError, ValueError) as e:
                messagebox.showerror("Remove voices", f"{name}: {e}")
                break
        if removed:
            self.say(f"Removed {', '.join(removed)}: {human_size(freed)} freed")
        self.refresh_models()

    def download_voice(self):
        voice = self.voice_name.get().strip()
        if voice:
            self.download_voices([voice])

    def voice_clicked(self, view, event):
        if view.identify_region(event.x, event.y) != "cell":
            return
        if view.identify_column(event.x) == "#1":  # the speaker column
            row = view.identify_row(event.y)
            if row:
                self.listen(row)

    def listen_selected_voice(self, view):
        selected = view.selection()
        if not selected:
            self.say("Select a voice to hear it")
            return
        self.listen(selected[0])

    def show_clone_voices(self, clones: list[dict]):
        self.clone_view.delete(*self.clone_view.get_children())
        for v in clones:
            self.clone_view.insert("", "end", iid=v["name"], text=v["name"], values=(
                "\U0001F50A", v["language"] or "any", f"{v['seconds']:.1f} s" if v["seconds"] else "?"))
        on = "clone" in (self.raw.get("capabilities") or {})
        self.clone_note.config(text=("offered to the hub" if on else
                                     "not offered: tick 'Offer to the hub' above") if clones else
                               "A clip of 5 to 30 s of one person speaking, with their permission")

    def clone_clicked(self, event):
        row = self.clone_view.identify_row(event.y)
        if row and self.clone_view.identify_region(event.x, event.y) == "cell" and \
                self.clone_view.identify_column(event.x) == "#1":
            self.play_file(self.c.clone_dir() / f"{row}.wav", f"clone:{row}")

    def play_file(self, path: Path, label: str):
        if "listen" in self.busy:
            self.say("A sample is already playing")
            return
        self.status_bar.config(text=f"Playing {label}\u2026")
        self.background("listen", lambda: play_audio(path), lambda result: self.say(
            f"{label}: {result}" if isinstance(result, Exception) else f"Played {label}"))

    def add_clone_voice(self):
        from tkinter import filedialog, messagebox, simpledialog
        source = filedialog.askopenfilename(parent=self.root, title="A WAV clip of the voice to clone (3 to 30 s)",
                                            filetypes=[("WAV audio", "*.wav"), ("All files", "*.*")])
        if not source:
            return
        if not messagebox.askyesno("Voice cloning", "Do you have this person's permission to clone their voice? "
                                   "Anyone using the hub could then speak with it.", parent=self.root):
            return
        default = re.sub(r"[^A-Za-z0-9_.-]", "_", Path(source).stem)[:64].lstrip("_.-") or "voice"
        name = simpledialog.askstring("Voice cloning", "Name (clients ask for the voice clone:<name>):",
                                      initialvalue=default, parent=self.root)
        if not name:
            return
        language = simpledialog.askstring(
            "Voice cloning", f"Language of the clip ({', '.join(CLONE_LANGUAGES)}), or empty:",
            initialvalue="fr", parent=self.root)
        language = (language or "").strip().lower() or None
        if language and language not in CLONE_LANGUAGES:
            messagebox.showerror("Voice cloning", f"Chatterbox does not speak {language!r}", parent=self.root)
            return
        try:
            self.c.add_clone_voice(Path(source), name.strip(), language)
        except (OSError, ValueError) as e:
            messagebox.showerror("Voice cloning", str(e), parent=self.root)
            return
        self.say(f"Reference voice clone:{name} added (the agent offers it within a minute)")
        self.refresh_models()

    def delete_clone_voice(self):
        from tkinter import messagebox
        selected = self.clone_view.selection()
        if not selected:
            self.say("Select a reference voice first")
            return
        if not messagebox.askyesno("Voice cloning", f"Delete {', '.join(selected)} from this server?",
                                   parent=self.root):
            return
        for name in selected:
            self.c.delete_clone_voice(name)
        self.refresh_models()

    def offered_speakers(self) -> dict:
        """capabilities.tts.voices as saved: {model: "all" | [speaker names]} ("auto": {})."""
        spec = (self.raw.get("capabilities") or {}).get("tts")
        voices = spec.get("voices", "auto") if isinstance(spec, dict) else "auto"
        return voices if isinstance(voices, dict) else {}

    def speakers_text(self, v: dict) -> str:
        if not v["speakers"]:
            return "1"
        chosen = self.offered_speakers().get(v["name"], "all")
        total = len(v["speakers"])
        return str(total) if chosen == "all" else f"{len([s for s in chosen if s in v['speakers']])}/{total}"

    def open_speakers(self):
        """The speakers of a multi-speaker voice: hear each one, choose which ones this server offers."""
        selected = self.voices_here.selection()
        voice = next((v for v in self.voice_rows if selected and v["name"] == selected[0]), None)
        if voice is None:
            self.say("Select a voice first")
            return
        if not voice["installed"]:
            self.say(f"Download {voice['name']} first: its speakers are chosen once it is here")
            return
        if not voice["speakers"]:
            self.say(f"{voice['name']} has a single speaker: nothing to choose")
            return
        ttk, tk = self.ttk, self.tk
        speakers = voice["speakers"]
        chosen = self.offered_speakers().get(voice["name"], "all")
        offered = set(speakers) if chosen == "all" else set(chosen) & set(speakers)
        win = tk.Toplevel(self.root)
        win.title(f"Speakers of {voice['name']}")
        win.geometry("460x480")
        ttk.Label(win, padding=8, wraplength=440, justify="left", text=(
            f"{len(speakers)} speakers. Click \U0001F50A to hear one; double-click (or Space) to offer it or not. "
            "Clients ask for a speaker as the voice " + voice["name"] + "#<speaker>.")).pack(anchor="w")
        box = ttk.Frame(win, padding=(8, 0))
        box.pack(fill="both", expand=True)
        view = ttk.Treeview(box, columns=("listen", "id", "offered"), selectmode="extended")
        for col, text, width in (("#0", "Speaker", 170), ("listen", "\U0001F50A", 40), ("id", "Id", 60),
                                 ("offered", "Offered", 80)):
            view.heading(col, text=text)
            view.column(col, width=width, stretch=col == "#0", anchor="center" if col == "listen" else "w")
        scroll = ttk.Scrollbar(box, orient="vertical", command=view.yview)
        view.configure(yscrollcommand=scroll.set)
        view.pack(side="left", fill="both", expand=True)
        scroll.pack(side="left", fill="y")
        for name, sid in speakers.items():
            view.insert("", "end", iid=name, text=name, values=("\U0001F50A", sid, "yes" if name in offered else "no"))

        def toggle(names=None):
            for name in names or view.selection():
                offered.symmetric_difference_update({name})
                view.set(name, "offered", "yes" if name in offered else "no")

        def clicked(event):
            row = view.identify_row(event.y)
            if row and view.identify_region(event.x, event.y) == "cell" and view.identify_column(event.x) == "#1":
                self.listen(voice["name"], speakers[row], label=f"{voice['name']}#{row}")

        def set_all(on: bool):
            offered.clear()
            if on:
                offered.update(speakers)
            for name in speakers:
                view.set(name, "offered", "yes" if on else "no")

        def save():
            from tkinter import messagebox
            try:
                raw = self.c.raw_config()
            except Exception as e:
                messagebox.showerror("Speakers", str(e), parent=win)
                return
            caps = raw.setdefault("capabilities", {})
            if "tts" not in caps:
                messagebox.showerror("Speakers", "Text to speech is not offered: tick 'Offer to the hub' on "
                                     "the Text to speech page first.", parent=win)
                return
            spec = caps["tts"]
            spec = {"max": spec} if isinstance(spec, int) else dict(spec)
            voices = spec.get("voices", "auto")
            voices = dict(voices) if isinstance(voices, dict) else {}
            if offered == set(speakers):
                voices.pop(voice["name"], None)
            else:
                voices[voice["name"]] = [name for name in speakers if name in offered]
            if voices:
                spec["voices"] = voices
            else:
                spec.pop("voices", None)
            caps["tts"] = spec
            try:
                self.c.save_raw_config(raw)
            except Exception as e:
                messagebox.showerror("Speakers", f"Not saved: {e}", parent=win)
                return
            self.raw = raw
            self.say(f"{voice['name']}: {len(offered)} of {len(speakers)} speakers offered "
                     "(the agent picks it up within a few seconds)")
            self.show_voices()
            win.destroy()

        view.bind("<ButtonRelease-1>", clicked)
        view.bind("<Double-1>", lambda e: toggle([view.identify_row(e.y)]) if view.identify_row(e.y) else None)
        view.bind("<space>", lambda e: toggle())
        row = ttk.Frame(win, padding=8)
        row.pack(fill="x")
        ttk.Button(row, text="Offer all", command=lambda: set_all(True)).pack(side="left")
        ttk.Button(row, text="Offer none", command=lambda: set_all(False)).pack(side="left", padx=4)
        ttk.Button(row, text="Save", command=save).pack(side="right")
        ttk.Button(row, text="Cancel", command=win.destroy).pack(side="right", padx=4)

    def listen(self, voice: str, speaker_id: int = 0, label: str = ""):
        """Downloads the voice's sample sentence once, then plays it (in the background)."""
        label = label or voice
        if "listen" in self.busy:
            self.say("A sample is already playing")
            return
        self.status_bar.config(text=f"Playing a sample of {label}\u2026")

        def work():
            play_audio(self.c.voice_sample(voice, speaker_id))

        def done(result):
            self.say(f"Sample of {label}: {result}" if isinstance(result, Exception) else f"Played a sample of {label}")

        self.background("listen", work, done)

    def download_selected_voices(self):
        installed = {v["name"] for v in self.voice_rows if v["installed"]}
        wanted = [name for name in self.voices_more.selection() if name not in installed]
        if not wanted:
            self.say("Select one or more voices in 'Install more' (Ctrl or Shift + click for several)")
            return
        self.download_voices(wanted)

    def download_voices(self, voices: list[str]):
        """One after another; the list is refreshed after each one."""
        voice, rest = voices[0], voices[1:]

        def then(code):
            self.refresh_models()
            if rest and code == 0:
                self.download_voices(rest)

        self.run_command("voice", self.c.download_script("voice", voice), then,
                         title=f"Download voice {voice}" + (f" ({len(rest)} more after)" if rest else ""))

    # -- Capability settings: saved by themselves, a moment after the last change

    def mark_dirty(self):
        if self.loading:
            return
        if self.save_job:
            self.root.after_cancel(self.save_job)
        self.save_job = self.root.after(900, self.save_capabilities)
        self.status_bar.config(text="Saving\u2026")

    def load_capabilities(self):
        try:
            self.raw = self.c.raw_config()
        except Exception as e:
            self.say(f"configuration: {e}")
            return
        caps = split_comfy(self.raw.get("capabilities") or {})
        self.loading = True
        try:
            for cap, v in self.cap_vars.items():
                spec = caps.get(cap)
                spec = {"max": spec} if isinstance(spec, int) else (spec or {})
                v["on"].set(cap in caps)
                v["max"].set(int(spec.get("max", 1)))
                v["always_on"].set(bool(spec.get("always_on", False)))
            for kind in COMFY_KINDS:
                spec = caps.get(kind)
                spec = {"max": spec} if isinstance(spec, int) else (spec or {})
                templates = spec.get("templates", "auto")
                self.templates_auto[kind].set(templates == "auto")
                self.template_choice[kind] = set(templates) if isinstance(templates, list) else set()
            images = caps.get("images")
            self.raw_var.set(bool(isinstance(images, dict) and images.get("raw", False)))
        finally:
            self.loading = False
        self.update_overview()
        self.refresh_templates()

    def save_capabilities(self):
        """Writes the capability controls to the configuration; a refused change puts the controls back."""
        from tkinter import messagebox
        self.save_job = None
        try:
            raw = self.c.raw_config()
        except Exception as e:
            messagebox.showerror("Save", str(e))
            return
        original = raw.get("capabilities") or {}
        old = split_comfy(original)
        caps = {}
        problem = None
        for cap, v in self.cap_vars.items():
            if not v["on"].get():
                continue
            try:
                max_jobs = max(1, int(v["max"].get()))
            except (ValueError, self.tk.TclError):
                max_jobs = 1
            spec = self.c.capability_spec(cap, old.get(cap), max_jobs, bool(v["always_on"].get()))
            if cap in COMFY_KINDS:
                spec["templates"] = "auto" if self.templates_auto[cap].get() else sorted(self.template_choice[cap])
                spec["raw"] = cap == "images" and bool(self.raw_var.get())
                if spec["templates"] == [] and not spec["raw"]:
                    problem = (f"{CAPABILITY_INFO[cap][0]} would offer no template: double-click the templates to "
                               f"offer on its page, tick 'every template', or stop offering it.")
            caps[cap] = spec
        if "comfy" in original:  # an older combined setting: kept as it is unless one of the three changed
            norm = lambda d: {k: self.c.capability_spec(k, d[k]) for k in COMFY_KINDS if k in d}  # noqa: E731
            if norm(caps) == norm(old):
                caps = {k: v for k, v in caps.items() if k not in COMFY_KINDS}
                caps["comfy"] = original["comfy"]
        if not caps:
            problem = "This would offer nothing. To stop working for the hub, use Disconnect instead."
        if problem:
            messagebox.showwarning("Not saved", problem)
            self.load_capabilities()
            self.say("Not saved")
            return
        if caps == original:
            self.status_bar.config(text="")
            return
        raw["capabilities"] = caps
        try:
            self.c.save_raw_config(raw)
        except Exception as e:
            messagebox.showerror("Save", f"Not saved: {e}")
            self.load_capabilities()
            return
        self.raw = raw
        self.say("Saved: the agent reloads within a few seconds (running jobs finish first)")
        self.update_overview()
        self.refresh_models()

    def refresh_templates(self):
        self.background("templates", self.c.templates, self.show_templates)

    def show_templates(self, templates):
        if isinstance(templates, Exception):
            self.say(f"templates: {templates}")
            return
        for page in self.comfy_pages.values():
            page["templates"].delete(*page["templates"].get_children())
        names = {t["name"] for t in templates}
        self.template_runnable = {t["name"] for t in templates if t["runnable"]}
        chosen_anywhere = set().union(*self.template_choice.values())
        for t in templates + [{"name": n, "runnable": False, "missing": "no such template"}
                              for n in sorted(chosen_anywhere - names)]:
            kind = comfy_page(t["name"], "template")
            here = ("ComfyUI not answering" if t["runnable"] is None else
                    "yes" if t["runnable"] else f"no: {t['missing']}")
            chosen = "auto" if self.templates_auto[kind].get() else \
                "yes" if t["name"] in self.template_choice[kind] else "no"
            self.comfy_pages[kind]["templates"].insert("", "end", iid=t["name"], text=t["name"],
                                                       values=(chosen, here))
        for kind in COMFY_KINDS:
            mine = [t for t in templates if comfy_page(t["name"], "template") == kind]
            packs = self.summary.get(f"packs_{kind}", "")
            if packs == "ComfyUI not installed":
                self.summary[kind] = packs
            elif any(t["runnable"] is None for t in mine):
                self.summary[kind] = "ComfyUI not answering" + (f"; {packs}" if packs else "")
            else:
                self.summary[kind] = f"{sum(1 for t in mine if t['runnable'])} of {len(mine)} templates " \
                                     f"runnable" + (f"; {packs}" if packs else "")
        self.update_overview()

    def toggle_template(self, page: str = "images"):
        selected = self.comfy_pages[page]["templates"].selection()
        if not selected:
            return
        if self.templates_auto[page].get():  # from 'every template': start from its runnable ones
            self.template_choice[page] = {t for t in self.template_runnable if comfy_page(t, "template") == page}
        for name in selected:
            self.template_choice[page] ^= {name}
        self.templates_auto[page].set(False)
        view = self.comfy_pages[page]["templates"]
        for name in view.get_children():
            view.set(name, "offered", "yes" if name in self.template_choice[page] else "no")
        self.mark_dirty()

    # -- Log

    def build_log(self):
        ttk, tk = self.ttk, self.tk
        page = self.add_page("log", "Log", "\u2263  Log")
        panes = ttk.PanedWindow(page, orient="vertical")
        panes.pack(fill="both", expand=True)
        texts = []
        for title in ("Agent log", "Commands run from this window"):
            frame = ttk.Frame(panes)
            ttk.Label(frame, text=title, style="Section.TLabel").pack(anchor="w", pady=(0, 4))
            box = ttk.Frame(frame)
            box.pack(fill="both", expand=True)
            text = tk.Text(box, height=12, wrap="none", font=("TkFixedFont", 9), relief="flat",
                           background="#1e1e1e", foreground="#d4d4d4", insertbackground="#d4d4d4")
            bar = ttk.Scrollbar(box, orient="vertical", command=text.yview)
            text.configure(yscrollcommand=bar.set)
            bar.pack(side="right", fill="y")
            text.pack(fill="both", expand=True)
            panes.add(frame, weight=3 if not texts else 2)
            texts.append(text)
        self.agent_log, self.output = texts

    def append_output(self, line: str):
        self.output.insert("end", line + "\n")
        self.output.see("end")

    def show_agent_log(self, text):
        if isinstance(text, Exception):
            return
        at_end = self.agent_log.yview()[1] > 0.98
        self.agent_log.delete("1.0", "end")
        self.agent_log.insert("end", text)
        if at_end:
            self.agent_log.see("end")


def askpass(prompt: str) -> int:
    """SUDO_ASKPASS: sudo's question in a small window; the password on stdout (exit 1: cancelled)."""
    import tkinter as tk
    from tkinter import ttk
    root = tk.Tk()
    root.title("JARVIS fleet node: password")
    root.attributes("-topmost", True)
    frame = ttk.Frame(root, padding=14)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="A setup step needs administrator rights.", wraplength=380).pack(anchor="w")
    ttk.Label(frame, text=prompt.strip() or "Password:", wraplength=380).pack(anchor="w", pady=(6, 4))
    value = tk.StringVar()
    entry = ttk.Entry(frame, textvariable=value, show="\u2022", width=36)
    entry.pack(fill="x")
    result = {"ok": False}

    def done(ok: bool):
        result["ok"] = ok
        root.destroy()

    row = ttk.Frame(frame)
    row.pack(fill="x", pady=(10, 0))
    ttk.Button(row, text="OK", command=lambda: done(True)).pack(side="right")
    ttk.Button(row, text="Cancel", command=lambda: done(False)).pack(side="right", padx=6)
    entry.bind("<Return>", lambda e: done(True))
    root.bind("<Escape>", lambda e: done(False))
    entry.focus_force()
    root.mainloop()
    if not result["ok"]:
        return 1
    sys.stdout.write(value.get() + "\n")
    return 0


def run_like_python(args: list) -> int | None:
    """The app stands in for Python where the agent's code expects sys.executable to be one: `-c CODE` and
    `FILE.py ARGS`. None: not such a call."""
    import runpy
    for name in ("stdout", "stderr"):  # a windowed app (Windows) may have none: output to nowhere, no crash
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w"))
    if args[:1] == ["-c"] and len(args) > 1:
        sys.argv = ["-c", *args[2:]]
        exec(compile(args[1], "<string>", "exec"), {"__name__": "__main__"})
        return 0
    if args and args[0].endswith(".py"):
        sys.argv = list(args)
        try:
            runpy.run_path(args[0], run_name="__main__")
        except SystemExit as e:
            return e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        return 0
    return None


def main() -> int:
    if FROZEN and not WINDOWS:  # PyInstaller's library path is for the app itself, not what it starts
        original = os.environ.pop("LD_LIBRARY_PATH_ORIG", None)
        if original is not None:
            os.environ["LD_LIBRARY_PATH"] = original
        else:
            os.environ.pop("LD_LIBRARY_PATH", None)
    if sys.argv[1:2] == ["--askpass"]:
        return askpass(" ".join(sys.argv[2:]))
    if sys.argv[1:2] == ["cli"]:  # the command line (jarvis_node_cli.py): machines without a screen
        if FROZEN and WINDOWS:  # a windowed app has no console: write to the one it was started from
            try:
                import ctypes
                if ctypes.windll.kernel32.AttachConsole(-1):
                    sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace")
                    sys.stderr = sys.stdout
                    sys.stdin = open("CONIN$", encoding="utf-8", errors="replace")
            except Exception:
                pass
        import jarvis_node_cli
        return jarvis_node_cli.main(sys.argv[2:])
    if FROZEN:
        code = run_like_python(sys.argv[1:])
        if code is not None:
            return code
    if not WINDOWS and sys.platform != "darwin" and not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
        print("No screen here (DISPLAY is not set). Manage this node from the terminal instead:\n  "
              + (f"{Path(sys.argv[0]).name} cli --help" if FROZEN else f"{sys.executable} {HERE / 'jarvis_node_cli.py'} --help"),
              file=sys.stderr)
        return 1
    try:
        import tkinter as tk
    except ImportError:
        print("Tk is missing. Linux: sudo apt install python3-tk (Fedora: python3-tkinter). "
              "Windows: the python.org installer includes it (tcl/tk option).", file=sys.stderr)
        return 1
    import argparse
    parser = argparse.ArgumentParser(description="JARVIS fleet node: desktop window")
    parser.add_argument("--state-dir", help="the agent's folder (default ~/.jarvis-node, or JARVIS_NODE_STATE)")
    args = parser.parse_args()
    if WINDOWS:
        try:  # crisp text on high-DPI screens
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    root = tk.Tk()
    app = App(root, Controller(args.state_dir))
    if not app.c.config_path():
        root.after(600, app.setup_dialog)

    def refresh_log():
        if app.current_tab() == "log":
            app.background("log", app.c.agent_log, app.show_agent_log)
        root.after(3000, refresh_log)

    refresh_log()
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
