"""Piper adapter (text-to-speech). Runs inside the audio worker.

Voices are ONNX files with their JSON config, in JARVIS_PIPER_VOICES_DIR:
    <voice>.onnx  and  <voice>.onnx.json      e.g. en_US-kristin-medium.onnx
Download them with scripts/download_piper_voice.ps1 / .sh (from huggingface.co/rhasspy/piper-voices).
"""

import io
import json
import re
import threading
import wave
from functools import lru_cache
from pathlib import Path

from jarvis.config import get_settings
from jarvis.engines import EngineError

_VOICE_NAME = re.compile(r"^[A-Za-z0-9_.\-]+$")
_lock = threading.Lock()


def voices_dir() -> Path:
    return Path(get_settings().piper_voices_dir)


def list_voices() -> list[str]:
    d = voices_dir()
    if not d.is_dir():
        return []
    return sorted(p.name[: -len(".onnx")] for p in d.glob("*.onnx") if p.with_suffix(".onnx.json").exists())


QUALITY = {"x_low": 0, "low": 1, "medium": 2, "high": 3}


@lru_cache(maxsize=256)
def _config(name: str, mtime: float) -> dict:
    try:
        return json.loads((voices_dir() / f"{name}.onnx.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def config(name: str) -> dict:
    """The voice's .onnx.json (language, speakers), cached until the file changes."""
    path = voices_dir() / f"{name}.onnx.json"
    return _config(name, path.stat().st_mtime if path.exists() else 0.0)


def offered_speakers() -> dict:
    """{model: [speaker names]} this server keeps to (JARVIS_PIPER_SPEAKERS); "all" or absent: every one."""
    raw = get_settings().piper_speakers
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return {m: s for m, s in value.items() if isinstance(s, list)} if isinstance(value, dict) else {}


def speaker_offered(model: str, speaker: str) -> bool:
    chosen = offered_speakers().get(model)
    return chosen is None or speaker in chosen


def voice_details() -> list[dict]:
    """Installed voices with their language. A multi-speaker model gives one voice per speaker:
    <model>#<speaker>, e.g. en_GB-vctk-medium#p225."""
    out = []
    for name in list_voices():
        cfg = config(name)
        code = (cfg.get("language") or {}).get("code") or name.split("-", 1)[0]
        quality = name.rsplit("-", 1)[-1]
        base = {"engine": "piper", "language": code.replace("_", "-"), "gender": None,
                "quality": quality if quality in QUALITY else None}
        speakers = cfg.get("speaker_id_map") or {}
        if cfg.get("num_speakers", 1) > 1 and speakers:
            for speaker in sorted(speakers, key=speakers.get):
                if speaker_offered(name, speaker):
                    out.append({"id": f"{name}#{speaker}", "model": name, "speaker": speaker,
                                "speaker_id": speakers[speaker], **base})
        else:
            out.append({"id": name, **base})
    return out


def _split(voice: str, speaker_id: int | None) -> tuple[str, int | None]:
    """"model#speaker" -> (model, speaker id); a plain model keeps the speaker_id given."""
    if "#" not in voice:
        if speaker_id is not None and voice in offered_speakers():
            names = {i: n for n, i in (config(voice).get("speaker_id_map") or {}).items()}
            if not speaker_offered(voice, names.get(speaker_id, "")):
                raise EngineError(f"Speaker {speaker_id} of {voice!r} is not offered by this server")
        return voice, speaker_id
    model, speaker = voice.split("#", 1)
    if not (voices_dir() / f"{model}.onnx").exists():
        return model, speaker_id  # _voice reports the missing model
    speakers = config(model).get("speaker_id_map") or {}
    if speaker not in speakers:
        raise EngineError(f"Voice {model!r} has no speaker {speaker!r}")
    if not speaker_offered(model, speaker):
        raise EngineError(f"Speaker {speaker!r} of {model!r} is not offered by this server")
    return model, speakers[speaker]


@lru_cache(maxsize=4)
def _voice(name: str):
    try:
        try:
            from piper_tts import PiperVoice  # piper-tts >= 1.4
        except ImportError:
            from piper import PiperVoice
    except ImportError as e:
        raise EngineError("piper-tts is not installed in this process (audio worker only)") from e
    if not _VOICE_NAME.match(name):
        raise EngineError(f"Invalid voice name {name!r}")
    model = voices_dir() / f"{name}.onnx"
    if not model.exists():
        raise EngineError(f"Voice {name!r} not found in {voices_dir()} (available: {', '.join(list_voices()) or 'none'})")
    return PiperVoice.load(str(model))


def synthesize(text: str, voice: str | None = None, length_scale: float | None = None,
               speaker_id: int | None = None) -> bytes:
    """Text -> WAV bytes."""
    if not text.strip():
        raise EngineError("Empty text")
    name, speaker_id = _split(voice or get_settings().piper_default_voice, speaker_id)
    v = _voice(name)
    buf = io.BytesIO()
    with _lock, wave.open(buf, "wb") as wav:
        if hasattr(v, "synthesize_wav"):  # piper-tts >= 1.3
            syn_config = None
            if length_scale is not None or speaker_id is not None:
                try:
                    from piper_tts import SynthesisConfig
                except ImportError:
                    from piper import SynthesisConfig

                syn_config = SynthesisConfig(length_scale=length_scale, speaker_id=speaker_id)
            v.synthesize_wav(text, wav, syn_config=syn_config)
        else:  # piper-tts 1.2
            kwargs = {}
            if length_scale is not None:
                kwargs["length_scale"] = length_scale
            if speaker_id is not None:
                kwargs["speaker_id"] = speaker_id
            v.synthesize(text, wav, **kwargs)
    return buf.getvalue()
