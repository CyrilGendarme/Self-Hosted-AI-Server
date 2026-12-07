"""Piper adapter (text-to-speech). Runs inside the audio worker.

Voices are ONNX files with their JSON config, in JARVIS_PIPER_VOICES_DIR:
    <voice>.onnx  and  <voice>.onnx.json      e.g. en_US-lessac-medium.onnx
Download them with scripts/download_piper_voice.ps1 / .sh (from huggingface.co/rhasspy/piper-voices).
"""

import io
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
    v = _voice(voice or get_settings().piper_default_voice)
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
