"""Kokoro text-to-speech adapter. Runs inside the audio worker."""

import sys
import threading
import wave
from array import array
from functools import lru_cache
from io import BytesIO

from jarvis.engines import EngineError

# Kokoro's language codes: the first letter of each voice name. Japanese (j) and Chinese (z) are left out:
# they need extra phonemizer packages.
LANGUAGES = {
    "a": "en-US",
    "b": "en-GB",
    "e": "es-ES",
    "f": "fr-FR",
    "h": "hi-IN",
    "i": "it-IT",
    "p": "pt-BR",
}
_VOICES = """
af_heart af_alloy af_aoede af_bella af_jessica af_kore af_nicole af_nova af_river af_sarah af_sky
am_adam am_echo am_eric am_fenrir am_liam am_michael am_onyx am_puck am_santa
bf_alice bf_emma bf_isabella bf_lily bm_daniel bm_fable bm_george bm_lewis
ef_dora em_alex em_santa  ff_siwis  hf_alpha hf_beta hm_omega hm_psi  if_sara im_nicola  pf_dora pm_alex pm_santa
""".split()
VOICE_LANGUAGES = {voice: voice[0] for voice in _VOICES}


def voice_details() -> list[dict]:
    return [{"id": f"kokoro:{v}", "engine": "kokoro", "language": LANGUAGES[v[0]],
             "gender": "female" if v[1] == "f" else "male"} for v in _VOICES]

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
