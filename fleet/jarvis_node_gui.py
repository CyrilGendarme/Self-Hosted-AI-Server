#!/usr/bin/env python3
"""
fleet/jarvis_node_gui.py: a desktop window to manage this AI server's part of the JARVIS fleet.
Linux and Windows (Tk, standard library only; Linux needs the python3-tk package).

  Connection     agent running or not, tunnel, hub, versions, what each capability does now;
                 Connect (joins: agent + autostart) / Disconnect (leaves: running jobs finish
                 first, autostart removed); join another hub with a join code
  Models         Ollama models installed here: pull, delete, choose which ones are offered;
                 ComfyUI model packs (sd15, sdxl, animatediff, qwen21, ace15) and Piper voices: download
  Capabilities   llm / comfy / tts / stt: on or off, jobs at once, always on, ComfyUI templates
                 (Save writes the configuration; the running agent reloads it by itself)
  Log            the agent's log, and the output of what this window ran

Started by scripts/fleet-gui.sh / scripts/fleet-gui.ps1. The server must have been set up once
(scripts/fleet-worker.sh / .ps1 install --join CODE ...): this window manages that setup.
"""

import importlib.util
import json
import os
import queue
import re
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

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
AGENT_PATH = HERE / "jarvis_node.py"
WINDOWS = os.name == "nt"
REFRESH_MS = 5000
COMFY_PACKS = {  # scripts/download-comfy-models.*: name -> (versions.env file key, what for)
    "sd15": ("SD15_FILE", "SD 1.5, ~2 GB: images, edits (txt2img_sd15, img2img_sd15)"),
    "sdxl": ("SDXL_FILE", "SDXL, ~6.5 GB: high-quality images (txt2img_sdxl)"),
    "animatediff": ("ANIMATEDIFF_FILE", "AnimateDiff, ~1.8 GB + SD 1.5: video (animatediff_*)"),
    "qwen21": (None, "Qwen-Image 2.1 Turbo, ~17 GB: storyboards (qwen21, qwen21_edit)"),
    "ace15": (None, "ACE-Step 1.5 Turbo, ~10 GB: music, background tracks and songs (ace15_music)"),
}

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
        shutil.copy2(path, path.with_name(path.name + ".bak"))
        header = ("Written by fleet/jarvis_node_gui.py (or scripts/fleet-worker.sh / .ps1 install).\n"
                  "The running agent reloads it by itself; the previous version is kept as .bak.")
        jn.write_config(path, raw, header)
        return path

    # -- Agent and tunnel

    def agent_pid(self, config) -> int | None:
        pidfile = jn.agent_pidfile(config)
        try:
            pid = int(pidfile.read_text().strip() or 0)
        except (OSError, ValueError):
            return None
        return pid if jn.pid_alive(pid, "jarvis_node.py") else None

    def autostart(self) -> bool | None:
        """The cron entry (Linux) / scheduled task (Windows) that keeps the agent running."""
        try:
            if WINDOWS:
                out = jn.run(["schtasks", "/Query", "/TN", "JARVIS fleet agent"], 30)
                return out.returncode == 0
            if not shutil.which("crontab"):
                return None
            out = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10)
            return str(AGENT_PATH) in out.stdout and " ensure" in out.stdout
        except (OSError, subprocess.SubprocessError):
            return None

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
        """Everything the Connection tab shows; never raises."""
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
        out["autostart"] = self.autostart()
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

    def platform_script(self, *args) -> list:
        """scripts/fleet-worker.sh / .ps1: they also set up or remove the agent's autostart."""
        if WINDOWS:
            return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                    str(ROOT / "scripts" / "fleet-worker.ps1"), *args]
        return ["bash", str(ROOT / "scripts" / "fleet-worker.sh"), *args]

    def connect_command(self) -> list:
        return self.platform_script("start")

    def disconnect_command(self) -> list:
        return self.platform_script("leave")

    def agent_command(self, *args) -> list:
        return [sys.executable, str(AGENT_PATH), *args]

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
        return Path(os.getenv("JARVIS_ENGINES_DIR") or ROOT / "engines")

    def comfy_packs(self) -> list[dict]:
        """The model packs of scripts/download-comfy-models.*, and whether this machine has them."""
        versions = jn.read_env_file(ROOT / "versions.env") if (ROOT / "versions.env").exists() else {}
        models = self.engines_dir() / "ComfyUI" / "models"
        out = []
        for name, (key, what) in COMFY_PACKS.items():
            installed = None
            filename = versions.get(key) if key else None
            if filename:
                installed = any((models / sub / filename).is_file()
                                for sub in ("checkpoints", "animatediff_models"))
            elif name == "qwen21":
                installed = any(models.glob("**/*qwen*image*")) if models.is_dir() else False
            elif name == "ace15":
                unet = versions.get("ACE15_UNET_FILE", "").removeprefix("split_files/")
                installed = bool(unet) and (models / unet).is_file()
            out.append({"name": name, "what": what, "installed": installed})
        return out

    def comfy_installed(self) -> bool:
        return (self.engines_dir() / "ComfyUI").is_dir()

    def templates(self) -> list[dict]:
        """Every workflow template, and whether this server's ComfyUI can run it (None: ComfyUI down)."""
        try:
            config = self.config()
            url, root = config.comfyui_url, config.repository
        except Exception:
            url, root = "http://127.0.0.1:8188", ROOT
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

    def voices_revision(self) -> str:
        path = ROOT / "versions.env"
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
        lock = ROOT / "requirements" / "piper-voices.lock"
        if not lock.is_file():
            return set()
        return {line.split()[0] for line in lock.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.lstrip().startswith("#")}

    def voice_catalog(self) -> list[dict]:
        """Every Piper voice (voices.json), else the pinned ones, plus those installed here:
        {name, language (fr_FR), language_name (French (France)), quality, size, installed, pinned};
        French first, then US and UK English, then the other languages by name, best quality first."""
        installed = set(self.voices())
        pinned = self.pinned_voices()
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
        if kind == "voice":
            args = (*args, str(self.voices_dir()))  # into the agent's models folder, not this clone's
        if WINDOWS:
            return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                    str(ROOT / "scripts" / f"{name}.ps1"), *args]
        return ["bash", str(ROOT / "scripts" / f"{name}.sh"), *args]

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


def run_streaming(cmd: list, emit) -> int:
    """Runs cmd, sending each output line to emit(line); its exit code."""
    kwargs = {}
    if WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "ASSUME_YES": "1"}
    process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               cwd=str(ROOT), env=env, **kwargs)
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
        self.dirty = False         # Capabilities edited, not saved

        root.title("JARVIS fleet node")
        root.geometry("980x680")
        root.minsize(820, 560)
        style = ttk.Style()
        if "clam" in style.theme_names() and not WINDOWS:
            style.theme_use("clam")
        style.configure("Big.TLabel", font=("TkDefaultFont", 13, "bold"))
        style.configure("Good.TLabel", foreground="#1a7f37")
        style.configure("Bad.TLabel", foreground="#b42318")
        style.configure("Warn.TLabel", foreground="#9a6700")

        header = ttk.Frame(root, padding=(12, 10))
        header.pack(fill="x")
        self.headline = ttk.Label(header, text="…", style="Big.TLabel")
        self.headline.pack(side="left")
        self.connect_btn = ttk.Button(header, text="Connect", command=self.connect)
        self.disconnect_btn = ttk.Button(header, text="Disconnect", command=self.disconnect)
        ttk.Button(header, text="Refresh", command=self.refresh).pack(side="right")
        self.disconnect_btn.pack(side="right", padx=4)
        self.connect_btn.pack(side="right", padx=4)

        self.tabs = ttk.Notebook(root)
        self.tabs.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.build_connection()
        self.build_models()
        self.build_capabilities()
        self.build_log()

        self.status_bar = ttk.Label(root, text="", anchor="w", padding=(10, 2))
        self.status_bar.pack(fill="x", side="bottom")

        root.after(100, self.pump)
        self.refresh()
        self.load_capabilities()
        self.refresh_models()
        root.after(REFRESH_MS, self.tick)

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
        """A command whose output goes to the Log tab; then(exit code) after."""
        self.append_output(f"$ {' '.join(cmd)}")
        self.status_bar.config(text=f"{title or name}…")

        def work():
            return run_streaming(cmd, lambda line: self.call_soon(self.append_output, line))

        def done(code):
            if isinstance(code, Exception):
                self.say(f"{title or name}: failed to run ({code})")
                code = -1
            else:
                self.say(f"{title or name}: {'done' if code == 0 else f'failed (exit {code}), see the Log tab'}")
            if then:
                then(code)
            self.refresh()

        self.background(name, work, done)

    def tick(self):
        if self.tabs.index("current") in (0, 3):
            self.refresh()
        self.root.after(REFRESH_MS, self.tick)

    def update_buttons(self):
        connecting = bool(self.busy & {"connect", "disconnect", "join"})
        for button in (self.connect_btn, self.disconnect_btn, self.join_btn):
            button.state(["disabled"] if connecting else ["!disabled"])
        self.pull_btn.state(["disabled"] if "pull" in self.busy else ["!disabled"])

    # -- Connection tab

    def build_connection(self):
        ttk = self.ttk
        tab = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(tab, text="Connection")
        grid = ttk.Frame(tab)
        grid.pack(fill="x")
        self.fields = {}
        rows = [("name", "Server"), ("hub", "Hub"), ("agent", "Agent"), ("autostart", "Autostart"),
                ("tunnel", "Tunnel"), ("redis", "Hub reachable"), ("version", "Code version"),
                ("queues", "Offered queues"), ("config", "Configuration")]
        for i, (key, label) in enumerate(rows):
            ttk.Label(grid, text=label + ":", width=16, anchor="e").grid(row=i, column=0, sticky="e", pady=2)
            value = ttk.Label(grid, text="…", anchor="w", wraplength=700, justify="left")
            value.grid(row=i, column=1, sticky="w", padx=8, pady=2)
            self.fields[key] = value

        actions = ttk.Frame(tab)
        actions.pack(fill="x", pady=(10, 6))
        self.join_btn = ttk.Button(actions, text="Join a hub with a join code…", command=self.join_dialog)
        self.join_btn.pack(side="left")
        ttk.Button(actions, text="Check (tunnel, hub, engines)",
                   command=lambda: self.run_command("check", self.c.agent_command(
                       "check", "-c", str(self.c.config_path())), title="Check")).pack(side="left", padx=6)

        ttk.Label(tab, text="What this server does now", style="Big.TLabel").pack(anchor="w", pady=(10, 4))
        columns = ("status", "offers", "pending", "busy", "note")
        self.units_view = ttk.Treeview(tab, columns=columns, height=6)
        self.units_view.heading("#0", text="Capability")
        self.units_view.column("#0", width=110, stretch=False)
        for col, width in zip(columns, (90, 330, 70, 60, 300)):
            self.units_view.heading(col, text=col.capitalize())
            self.units_view.column(col, width=width, stretch=col in ("offers", "note"))
        self.units_view.pack(fill="both", expand=True)

    def refresh(self):
        self.background("status", self.c.status, self.show_status)

    def show_status(self, s):
        if isinstance(s, Exception):
            self.headline.config(text=f"Error: {s}")
            return
        f = self.fields
        if not s.get("configured"):
            self.headline.config(text="Not set up", style="Bad.TLabel")
            f["name"].config(text=s.get("error", ""))
            for key in f:
                if key != "name":
                    f[key].config(text="")
            return
        node = s.get("node") or {}
        hub_state = s.get("hub_state") or {}
        running = bool(s.get("agent_pid"))
        online = running and s.get("redis") == "ok" and bool(node)
        if online and node.get("version_ok"):
            self.headline.config(text=f"● {s['name']}: connected, working for the hub", style="Good.TLabel")
        elif online:
            self.headline.config(text=f"● {s['name']}: connected, waiting for the hub's code version",
                                 style="Warn.TLabel")
        elif running:
            self.headline.config(text=f"● {s['name']}: agent running, hub not reached yet", style="Warn.TLabel")
        else:
            self.headline.config(text=f"○ {s['name']}: disconnected", style="Bad.TLabel")
        f["name"].config(text=f"{s['name']}  (workers: {node.get('mode') or s.get('mode')})")
        f["hub"].config(text=s.get("hub", ""))
        f["agent"].config(text=f"running (pid {s['agent_pid']})" if running else "not running")
        auto = s.get("autostart")
        f["autostart"].config(text={True: "on (starts at log-on, restarted every 5 minutes)",
                                    False: "off", None: "unknown"}[auto])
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
        f["config"].config(text=s.get("config", ""))
        self.units_view.delete(*self.units_view.get_children())
        for label, unit in sorted((node.get("units") or {}).items()):
            self.units_view.insert("", "end", text=label, values=(
                unit.get("status"), ", ".join(unit.get("offers") or []) or "nothing",
                unit.get("pending"), unit.get("busy"), unit.get("note") or ""))
        if not node:
            self.units_view.insert("", "end", text="—", values=("offline", "", "", "", "not published to the hub"))

    def connect(self):
        if not self.c.config_path():
            self.join_dialog()
            return
        self.run_command("connect", self.c.connect_command(), title="Connect")

    def disconnect(self):
        from tkinter import messagebox
        if not messagebox.askyesno("Disconnect", "Leave the fleet?\n\nRunning jobs finish first (this can take "
                                   "a while), then the agent and its workers stop and the autostart is removed. "
                                   "Engines and models stay; Connect joins again."):
            return
        self.run_command("disconnect", self.c.disconnect_command(), title="Disconnect")

    def join_dialog(self):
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

    def join(self, code: str):
        from tkinter import messagebox
        try:
            raw = self.c.raw_config() if self.c.config_path() else {}
        except Exception as e:
            messagebox.showerror("Join", f"Configuration unreadable: {e}")
            return
        if not self.c.config_path():
            messagebox.showinfo("Join", "This server is not set up yet: the first time, run "
                                "scripts/fleet-worker.sh (Windows: .ps1) install --join CODE with what it "
                                "offers; it installs the engines too. This window manages it afterwards.")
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

    # -- Models tab

    def build_models(self):
        ttk, tk = self.ttk, self.tk
        tab = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(tab, text="Models")

        top = ttk.Frame(tab)
        top.pack(fill="both", expand=True)
        ttk.Label(top, text="Chat models (Ollama)", style="Big.TLabel").pack(anchor="w")
        self.ollama_note = ttk.Label(top, text="")
        self.ollama_note.pack(anchor="w")
        self.models_view = ttk.Treeview(top, columns=("offered", "size", "params"), height=5)
        self.models_view.heading("#0", text="Model")
        self.models_view.column("#0", width=300)
        for col, width, title in (("offered", 150, "Offered to the hub"), ("size", 100, "Size"),
                                  ("params", 100, "Parameters")):
            self.models_view.heading(col, text=title)
            self.models_view.column(col, width=width, stretch=False)
        self.models_view.pack(fill="both", expand=True, pady=4)
        self.models_view.bind("<Double-1>", lambda e: self.toggle_offered())

        row = ttk.Frame(top)
        row.pack(fill="x")
        ttk.Button(row, text="Offer / stop offering", command=self.toggle_offered).pack(side="left")
        ttk.Button(row, text="Delete from this machine", command=self.delete_model).pack(side="left", padx=6)
        ttk.Button(row, text="Refresh", command=self.refresh_models).pack(side="left")
        self.offer_all = tk.BooleanVar()
        ttk.Checkbutton(row, text="Offer every installed model (auto)", variable=self.offer_all,
                        command=self.set_offer_all).pack(side="right")

        pull = ttk.Frame(top)
        pull.pack(fill="x", pady=(8, 0))
        ttk.Label(pull, text="Install a model:").pack(side="left")
        self.pull_name = tk.StringVar()
        entry = ttk.Entry(pull, textvariable=self.pull_name, width=32)
        entry.pack(side="left", padx=6)
        entry.bind("<Return>", lambda e: self.pull_model())
        self.pull_btn = ttk.Button(pull, text="Pull", command=self.pull_model)
        self.pull_btn.pack(side="left")
        self.pull_offer = tk.BooleanVar(value=True)
        ttk.Checkbutton(pull, text="and offer it", variable=self.pull_offer).pack(side="left", padx=6)
        self.pull_progress = ttk.Label(pull, text="")
        self.pull_progress.pack(side="left", padx=6)
        ttk.Label(top, text="Names as on ollama.com/library, e.g. qwen3:4b-instruct, qwen3:14b, gemma4:e4b",
                  foreground="#666").pack(anchor="w")

        ttk.Separator(tab).pack(fill="x", pady=10)
        bottom = ttk.Frame(tab)
        bottom.pack(fill="x")
        left = ttk.Frame(bottom)
        left.pack(side="left", fill="both", expand=True)
        ttk.Label(left, text="Image and video models (ComfyUI)", style="Big.TLabel").pack(anchor="w")
        self.packs_view = ttk.Treeview(left, columns=("state", "what"), height=4)
        self.packs_view.heading("#0", text="Pack")
        self.packs_view.column("#0", width=110, stretch=False)
        self.packs_view.heading("state", text="Here")
        self.packs_view.column("state", width=100, stretch=False)
        self.packs_view.heading("what", text="What for")
        self.packs_view.column("what", width=300)
        self.packs_view.pack(fill="x", pady=4)
        ttk.Button(left, text="Download selected pack", command=self.download_pack).pack(anchor="w")

        ttk.Label(left, text="Cloned voices (Chatterbox)", style="Big.TLabel").pack(anchor="w", pady=(10, 0))
        self.clone_view = ttk.Treeview(left, columns=("listen", "language", "length"), height=3)
        for col, text, width in (("#0", "Reference voice (clone:<name>)", 220), ("listen", "\U0001F50A", 34),
                                 ("language", "Language", 80), ("length", "Length", 70)):
            self.clone_view.heading(col, text=text)
            self.clone_view.column(col, width=width, stretch=col == "#0", anchor="center" if col == "listen" else "w")
        self.clone_view.pack(fill="x", pady=4)
        self.clone_view.bind("<ButtonRelease-1>", self.clone_clicked)
        crow = ttk.Frame(left)
        crow.pack(fill="x")
        ttk.Button(crow, text="Add from a WAV file\u2026", command=self.add_clone_voice).pack(side="left")
        ttk.Button(crow, text="Delete", command=self.delete_clone_voice).pack(side="left", padx=4)
        self.clone_note = ttk.Label(crow, text="", foreground="#666")
        self.clone_note.pack(side="left", padx=6)

        right = ttk.Frame(bottom, padding=(16, 0, 0, 0))
        right.pack(side="left", fill="y")
        head = ttk.Frame(right)
        head.pack(fill="x")
        ttk.Label(head, text="Voices (Piper)", style="Big.TLabel").pack(side="left")
        self.voice_language = tk.StringVar()
        self.voice_filter = ttk.Combobox(head, textvariable=self.voice_language, values=[], state="readonly", width=26)
        self.voice_filter.pack(side="right")
        self.voice_filter.bind("<<ComboboxSelected>>", lambda e: self.show_voices())
        self.voice_language_codes = {}  # dropdown text -> language code ("" for all)
        box = ttk.Frame(right)
        box.pack(fill="y", pady=4)
        self.voices_view = ttk.Treeview(box, columns=("listen", "quality", "speakers", "size", "here"), height=6)
        for col, text, width in (("#0", "Voice", 175), ("listen", "\U0001F50A", 34), ("quality", "Quality", 56),
                                 ("speakers", "Speakers", 62), ("size", "Size", 58), ("here", "Installed", 58)):
            self.voices_view.heading(col, text=text)
            self.voices_view.column(col, width=width, stretch=col == "#0", anchor="center" if col == "listen" else "w")
        scroll = ttk.Scrollbar(box, orient="vertical", command=self.voices_view.yview)
        self.voices_view.configure(yscrollcommand=scroll.set)
        self.voices_view.pack(side="left", fill="y")
        scroll.pack(side="left", fill="y")
        self.voices_view.bind("<ButtonRelease-1>", self.voice_clicked)
        self.voices_view.bind("<Double-1>", lambda e: self.open_speakers())
        self.voice_rows = []
        vrow = ttk.Frame(right)
        vrow.pack(fill="x")
        ttk.Button(vrow, text="\U0001F50A Listen", command=self.listen_selected_voice).pack(side="left")
        ttk.Button(vrow, text="Download selected", command=self.download_selected_voices).pack(side="left", padx=4)
        ttk.Button(vrow, text="Speakers\u2026", command=self.open_speakers).pack(side="left")
        ttk.Label(vrow, text="or:").pack(side="left", padx=(6, 4))
        self.voice_name = tk.StringVar()
        entry = ttk.Entry(vrow, textvariable=self.voice_name, width=18)
        entry.pack(side="left")
        entry.bind("<Return>", lambda e: self.download_voice())
        ttk.Button(vrow, text="Download", command=self.download_voice).pack(side="left", padx=4)
        ttk.Label(right, text="Click \U0001F50A to hear a voice; several speakers: double-click to hear and choose "
                  "them. Installed voices are offered when Text to speech is on.", foreground="#666",
                  wraplength=470, justify="left").pack(anchor="w")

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
                    self.c.clone_voices())

        self.background("models", work, self.show_models)

    def show_models(self, result):
        if isinstance(result, Exception):
            self.say(f"models: {result}")
            return
        models, error, packs, comfy, voices, clones = result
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
            self.ollama_note.config(text="Chat is off for this server (Capabilities tab)", style="Warn.TLabel")
        else:
            self.ollama_note.config(text=f"Ollama at {self.c.ollama_url()}: {len(models)} model(s)", style="TLabel")
        self.models_view.delete(*self.models_view.get_children())
        for m in models:
            is_offered = offered == "auto" or (isinstance(offered, list) and m["name"] in offered)
            self.models_view.insert("", "end", iid=m["name"], text=m["name"], values=(
                "yes" if is_offered and spec is not None else "no", human_size(m["size"]), m["family"]))
        if isinstance(offered, list):
            for name in offered:
                if name not in self.installed_models:
                    self.models_view.insert("", "end", iid=name, text=name,
                                            values=("yes (not pulled here)", "", ""))
        self.packs_view.delete(*self.packs_view.get_children())
        for p in packs:
            state = "no ComfyUI" if not comfy else {True: "yes", False: "no", None: "?"}[p["installed"]]
            self.packs_view.insert("", "end", iid=p["name"], text=p["name"], values=(state, p["what"]))
        self.show_clone_voices(clones)
        self.voice_rows = voices
        languages = self.c.voice_languages(voices)
        current = self.voice_language_codes.get(self.voice_language.get(), "fr_FR")
        self.voice_language_codes = {f"All languages ({len(languages)}, {len(voices)} voices)": ""}
        for code, label, count in languages:
            self.voice_language_codes[f"{label} \u2013 {count}"] = code
        self.voice_filter.config(values=list(self.voice_language_codes))
        by_code = {code: text for text, code in self.voice_language_codes.items()}
        self.voice_language.set(by_code.get(current) or next(iter(self.voice_language_codes)))
        self.show_voices()

    def show_voices(self):
        selected = set(self.voices_view.selection())
        language = self.voice_language_codes.get(self.voice_language.get(), "")
        self.voices_view.delete(*self.voices_view.get_children())
        for v in self.voice_rows:
            if language in ("", v["language"]):
                self.voices_view.insert("", "end", iid=v["name"], text=v["name"], values=(
                    "\U0001F50A", v["quality"], self.speakers_text(v), human_size(v["size"]) if v["size"] else "",
                    "yes" if v["installed"] else "no"))
        keep = [name for name in selected if self.voices_view.exists(name)]
        if keep:
            self.voices_view.selection_set(keep)

    def save_llm_models(self, models):
        """models: a list or "auto"; written to capabilities.llm.models (chat turned on if off)."""
        raw = self.c.raw_config()
        caps = raw.setdefault("capabilities", {})
        spec = caps.get("llm", {"max": 1})
        spec = {"max": spec} if isinstance(spec, int) else dict(spec)
        spec["models"] = models
        caps["llm"] = spec
        self.c.save_raw_config(raw)
        self.raw = raw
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
        selected = self.models_view.selection()
        if not selected:
            return
        spec = self.llm_spec() or {}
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
        selected = [n for n in self.models_view.selection() if n in getattr(self, "installed_models", [])]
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
                    self.say("Deleted: chat offers nothing now (Capabilities tab to turn it off)")
            self.refresh_models()

        self.background("delete", work, done)

    def pull_model(self):
        from tkinter import messagebox
        name = self.pull_name.get().strip()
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

        self.background("pull", lambda: self.c.ollama_pull(name, progress), done)

    def download_pack(self):
        selected = self.packs_view.selection()
        if not selected:
            return
        if not self.c.comfy_installed():
            from tkinter import messagebox
            messagebox.showinfo("ComfyUI", "ComfyUI is not installed on this machine: run "
                                "scripts/install-comfyui.sh (Windows: .ps1) first, or install the server "
                                "again with --images / -Images.")
            return
        self.run_command("pack", self.c.download_script("comfy", *selected),
                         lambda code: self.refresh_models(), title=f"Download {', '.join(selected)}")

    def download_voice(self):
        voice = self.voice_name.get().strip()
        if voice:
            self.download_voices([voice])

    def voice_clicked(self, event):
        if self.voices_view.identify_region(event.x, event.y) != "cell":
            return
        if self.voices_view.identify_column(event.x) == "#1":  # the speaker column
            row = self.voices_view.identify_row(event.y)
            if row:
                self.listen(row)

    def listen_selected_voice(self):
        selected = self.voices_view.selection()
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
                                     "Voice cloning is off (Capabilities tab)") if clones else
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
        selected = self.voices_view.selection()
        voice = next((v for v in self.voice_rows if selected and v["name"] == selected[0]), None)
        if voice is None:
            self.say("Select a voice first")
            return
        if not voice["speakers"]:
            self.say(f"{voice['name']} has a single speaker")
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
                messagebox.showerror("Speakers", "Text to speech is off on this server: turn it on in the "
                                     "Capabilities tab first.", parent=win)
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
        wanted = [name for name in self.voices_view.selection() if name not in installed]
        if not wanted:
            self.say("Select one or more voices not installed yet (Ctrl or Shift + click for several)")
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

    # -- Capabilities tab

    def build_capabilities(self):
        ttk, tk = self.ttk, self.tk
        tab = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(tab, text="Capabilities")
        ttk.Label(tab, wraplength=900, justify="left", text=(
            "What this server offers to the hub. A worker starts when jobs wait (after the start delay) and "
            "stops when idle; 'always on' keeps it running. Save: the running agent reloads within seconds "
            "(running jobs finish first).")).pack(anchor="w", pady=(0, 8))
        self.cap_vars = {}
        grid = ttk.Frame(tab)
        grid.pack(fill="x")
        for col, title in enumerate(("Capability", "On", "Jobs at once", "Always on", "")):
            ttk.Label(grid, text=title, font=("TkDefaultFont", 10, "bold")).grid(row=0, column=col, sticky="w", padx=6)
        labels = {"llm": "Chat (Ollama)", "comfy": "Images / video (ComfyUI)",
                  "tts": "Text to speech", "stt": "Speech to text", "clone": "Voice cloning (Chatterbox)"}
        for row, cap in enumerate(jn.CAPABILITIES, start=1):
            v = {"on": tk.BooleanVar(), "max": tk.IntVar(value=1), "always_on": tk.BooleanVar()}
            ttk.Label(grid, text=labels[cap]).grid(row=row, column=0, sticky="w", padx=6, pady=3)
            ttk.Checkbutton(grid, variable=v["on"], command=self.mark_dirty).grid(row=row, column=1, padx=6)
            ttk.Spinbox(grid, from_=1, to=16, width=5, textvariable=v["max"], command=self.mark_dirty).grid(
                row=row, column=2, padx=6, sticky="w")
            ttk.Checkbutton(grid, variable=v["always_on"], command=self.mark_dirty).grid(row=row, column=3, padx=6)
            self.cap_vars[cap] = v
            for var in v.values():
                var.trace_add("write", lambda *_: self.mark_dirty())
        hints = {"llm": "models: Models tab",
                 "clone": "heavy: ~3.2 GB of models + PyTorch (~1 GB) on first job, slow on CPU, "
                          "~8 GB of RAM; reference voices: Models tab"}
        for row, cap in enumerate(jn.CAPABILITIES, start=1):
            if cap in hints:
                ttk.Label(grid, text=hints[cap], foreground="#666").grid(row=row, column=4, sticky="w")

        ttk.Label(tab, text="ComfyUI templates", style="Big.TLabel").pack(anchor="w", pady=(14, 2))
        opts = ttk.Frame(tab)
        opts.pack(fill="x")
        self.templates_auto = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, text="Offer every template this ComfyUI can run (auto)", variable=self.templates_auto,
                        command=self.mark_dirty).pack(side="left")
        self.templates_auto.trace_add("write", lambda *_: self.mark_dirty())
        self.raw_var = tk.BooleanVar()
        ttk.Checkbutton(opts, text="Also raw workflows (admin keys)", variable=self.raw_var,
                        command=self.mark_dirty).pack(side="left", padx=16)
        ttk.Button(opts, text="Check templates against ComfyUI", command=self.refresh_templates).pack(side="right")
        self.templates_view = ttk.Treeview(tab, columns=("offered", "here"), height=7, selectmode="extended")
        self.templates_view.heading("#0", text="Template")
        self.templates_view.column("#0", width=240)
        self.templates_view.heading("offered", text="Offered (if not auto)")
        self.templates_view.column("offered", width=150, stretch=False)
        self.templates_view.heading("here", text="Runnable here")
        self.templates_view.column("here", width=420)
        self.templates_view.pack(fill="both", expand=True, pady=4)
        self.templates_view.bind("<Double-1>", lambda e: self.toggle_template())
        self.template_choice: set = set()

        bottom = ttk.Frame(tab)
        bottom.pack(fill="x", pady=(6, 0))
        self.dirty_label = ttk.Label(bottom, text="", style="Warn.TLabel")
        self.dirty_label.pack(side="left")
        ttk.Button(bottom, text="Save", command=self.save_capabilities).pack(side="right")
        ttk.Button(bottom, text="Revert", command=self.load_capabilities).pack(side="right", padx=6)

    def mark_dirty(self):
        self.dirty = True
        self.dirty_label.config(text="Not saved")

    def load_capabilities(self):
        try:
            self.raw = self.c.raw_config()
        except Exception as e:
            self.dirty_label.config(text=str(e))
            return
        caps = self.raw.get("capabilities") or {}
        for cap, v in self.cap_vars.items():
            spec = caps.get(cap)
            spec = {"max": spec} if isinstance(spec, int) else (spec or {})
            v["on"].set(cap in caps)
            v["max"].set(int(spec.get("max", 1)))
            v["always_on"].set(bool(spec.get("always_on", False)))
        comfy = caps.get("comfy")
        comfy = {"max": comfy} if isinstance(comfy, int) else (comfy or {})
        templates = comfy.get("templates", "auto")
        self.templates_auto.set(templates == "auto")
        self.template_choice = set(templates) if isinstance(templates, list) else set()
        self.raw_var.set(bool(comfy.get("raw", False)))
        self.dirty = False
        self.dirty_label.config(text="")
        self.refresh_templates()

    def refresh_templates(self):
        self.background("templates", self.c.templates, self.show_templates)

    def show_templates(self, templates):
        if isinstance(templates, Exception):
            self.say(f"templates: {templates}")
            return
        self.templates_view.delete(*self.templates_view.get_children())
        names = {t["name"] for t in templates}
        for t in templates + [{"name": n, "runnable": False, "missing": "no such template"}
                              for n in sorted(self.template_choice - names)]:
            here = ("ComfyUI not answering" if t["runnable"] is None else
                    "yes" if t["runnable"] else f"no: {t['missing']}")
            self.templates_view.insert("", "end", iid=t["name"], text=t["name"],
                                       values=("yes" if t["name"] in self.template_choice else "no", here))

    def toggle_template(self):
        for name in self.templates_view.selection():
            self.template_choice ^= {name}
            self.templates_view.set(name, "offered", "yes" if name in self.template_choice else "no")
        if self.templates_view.selection():
            self.templates_auto.set(False)
            self.mark_dirty()

    def save_capabilities(self):
        from tkinter import messagebox
        try:
            raw = self.c.raw_config()
        except Exception as e:
            messagebox.showerror("Save", str(e))
            return
        old = raw.get("capabilities") or {}
        caps = {}
        for cap, v in self.cap_vars.items():
            if not v["on"].get():
                continue
            spec = old.get(cap)
            spec = {"max": spec} if isinstance(spec, int) else dict(spec or {})
            try:
                spec["max"] = max(1, int(v["max"].get()))
            except (ValueError, self.tk.TclError):
                spec["max"] = 1
            spec["min"] = min(int(spec.get("min", 1)), spec["max"])
            if v["always_on"].get():
                spec["always_on"] = True
            else:
                spec.pop("always_on", None)
            if cap == "llm":
                spec.setdefault("models", "auto")
            if cap == "comfy":
                spec["templates"] = "auto" if self.templates_auto.get() else sorted(self.template_choice)
                spec["raw"] = bool(self.raw_var.get())
                if spec["templates"] == [] and not spec["raw"]:
                    messagebox.showerror("Save", "ComfyUI is on but offers no template: choose some, or auto")
                    return
            if cap in ("tts", "stt"):
                spec.setdefault("memory", "4g")
            if cap == "clone":
                spec.setdefault("memory", "10g")
            caps[cap] = spec
        if not caps:
            messagebox.showerror("Save", "Nothing offered. To stop working for the hub, use Disconnect instead.")
            return
        raw["capabilities"] = caps
        try:
            self.c.save_raw_config(raw)
        except Exception as e:
            messagebox.showerror("Save", f"Not saved: {e}")
            return
        self.raw = raw
        self.dirty = False
        self.dirty_label.config(text="")
        self.say("Capabilities saved: the agent reloads them within a few seconds")
        self.refresh_models()

    # -- Log tab

    def build_log(self):
        ttk, tk = self.ttk, self.tk
        tab = ttk.Frame(self.tabs, padding=8)
        self.tabs.add(tab, text="Log")
        panes = ttk.PanedWindow(tab, orient="vertical")
        panes.pack(fill="both", expand=True)
        agent = ttk.Labelframe(panes, text="Agent log")
        self.agent_log = tk.Text(agent, height=14, wrap="none", font=("TkFixedFont", 9))
        self.agent_log.pack(fill="both", expand=True)
        output = ttk.Labelframe(panes, text="Commands run from this window")
        self.output = tk.Text(output, height=10, wrap="none", font=("TkFixedFont", 9))
        self.output.pack(fill="both", expand=True)
        panes.add(agent, weight=3)
        panes.add(output, weight=2)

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


def main() -> int:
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

    def refresh_log():
        if app.tabs.index("current") == 3:
            app.background("log", app.c.agent_log, app.show_agent_log)
        root.after(3000, refresh_log)

    refresh_log()
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
