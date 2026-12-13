"""Kokoro text-to-speech adapter. Runs inside the audio worker."""

import sys
import threading
import wave
from array import array
from functools import lru_cache
from io import BytesIO

from jarvis.engines import EngineError

VOICE_LANGUAGES = {
    "af_heart": "a",
    "af_bella": "a",
    "af_nicole": "a",
    "af_sarah": "a",
    "am_michael": "a",
    "bf_emma": "b",
    "bf_isabella": "b",
    "bm_george": "b",
    "ff_siwis": "f",
}

_lock = threading.Lock()


@lru_cache(maxsize=3)
def _pipeline(language: str):
    try:
        from kokoro import KPipeline
    except ImportError as e:
        raise EngineError("Kokoro is not installed in this process (audio worker only)") from e
    return KPipeline(lang_code=language)


def synthesize(text: str, voice: str = "af_heart", speed: float = 1.0) -> bytes:
    if not text.strip():
        raise EngineError("Empty text")
    language = VOICE_LANGUAGES.get(voice)
    if language is None:
        raise EngineError(f"Unknown Kokoro voice {voice!r}")
    if speed <= 0:
        raise EngineError("Kokoro speed must be greater than zero")

    pcm = array("h")
    try:
        with _lock:
            for _, _, audio in _pipeline(language)(text, voice=voice, speed=speed):
                samples = audio.detach().cpu().tolist()
                if samples and isinstance(samples[0], list):
                    samples = [sample for channel in samples for sample in channel]
                pcm.extend(max(-32768, min(32767, round(float(sample) * 32767))) for sample in samples)
    except EngineError:
        raise
    except Exception as e:
        raise EngineError(f"Kokoro synthesis failed: {e}") from e
    if not pcm:
        raise EngineError("Kokoro returned no audio")
    if sys.byteorder != "little":
        pcm.byteswap()

    output = BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(24000)
        wav.writeframes(pcm.tobytes())
    return output.getvalue()
