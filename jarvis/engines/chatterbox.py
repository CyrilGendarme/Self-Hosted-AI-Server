"""Chatterbox Multilingual (Resemble AI, MIT license): speech in a voice cloned from a short clip.

Runs inside the voice-cloning worker only (fleet capability "clone", requirements/clone.lock): it
needs PyTorch and about 3.2 GB of model files, downloaded on first use from Hugging Face at the
revision pinned in jarvis/config.py (chatterbox_revision) into JARVIS_CHATTERBOX_DIR. CPU works, slowly
(several seconds per second of speech).

Reference voices: a WAV clip of 5 to 30 seconds of one person speaking. Two kinds:
  - this server's own, in JARVIS_CHATTERBOX_VOICES_DIR: <name>.wav (+ <name>.json: {"language": "fr"})
  - one given with the request (a stored file), or registered through the API for one API key.
"""

import json
import re
import sys
import threading
import wave
from array import array
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from jarvis.config import get_settings
from jarvis.engines import EngineError

LANGUAGES = {
    "ar": "Arabic", "da": "Danish", "de": "German", "el": "Greek", "en": "English", "es": "Spanish",
    "fi": "Finnish", "fr": "French", "he": "Hebrew", "hi": "Hindi", "it": "Italian", "ja": "Japanese",
    "ko": "Korean", "ms": "Malay", "nl": "Dutch", "no": "Norwegian", "pl": "Polish", "pt": "Portuguese",
    "ru": "Russian", "sv": "Swedish", "sw": "Swahili", "tr": "Turkish", "zh": "Chinese",
}
# The multilingual model's files (ChatterboxMultilingualTTS.from_local reads these)
FILES = ["ve.pt", "t3_mtl23ls_v2.safetensors", "s3gen.pt", "grapheme_mtl_merged_expanded_v1.json",
         "conds.pt", "Cangjie5_TC.json"]
REPO = "ResembleAI/chatterbox"
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MIN_REFERENCE_S, MAX_REFERENCE_S = 3.0, 30.0
CHUNK_CHARS = 280  # the model speaks one sentence or a few at a time: longer text is cut at sentences

_lock = threading.Lock()


def language_of(tag: str | None) -> str | None:
    """fr, fr-FR, fr_BE -> fr (when Chatterbox speaks it)."""
    if not tag:
        return None
    code = tag.replace("_", "-").split("-")[0].lower()
    return code if code in LANGUAGES else None


def voices_dir() -> Path:
    return Path(get_settings().chatterbox_voices_dir)


def check_reference(data: bytes) -> float:
    """A reference clip must be a readable WAV of 3 to 30 seconds; its length in seconds."""
    try:
        with wave.open(BytesIO(data), "rb") as w:
            seconds = w.getnframes() / float(w.getframerate() or 1)
    except (wave.Error, EOFError) as e:
        raise EngineError(f"The reference voice must be a WAV file ({e})") from e
    if not MIN_REFERENCE_S <= seconds <= MAX_REFERENCE_S:
        raise EngineError(f"The reference clip lasts {seconds:.1f} s: give {MIN_REFERENCE_S:.0f} to "
                          f"{MAX_REFERENCE_S:.0f} seconds of one person speaking")
    return seconds


def local_voices(folder: Path | None = None) -> list[dict]:
    """This server's reference voices: {id: clone:<name>, name, language, engine}."""
    folder = folder or voices_dir()
    out = []
    for path in sorted(folder.glob("*.wav")) if folder.is_dir() else []:
        name = path.stem
        if not NAME.match(name):
            continue
        language = None
        try:
            language = language_of(json.loads(path.with_suffix(".json").read_text("utf-8")).get("language"))
        except (OSError, ValueError, AttributeError):
            pass
        out.append({"id": f"clone:{name}", "name": name, "engine": "chatterbox", "language": language})
    return out


def local_reference(name: str) -> Path:
    if not NAME.match(name):
        raise EngineError(f"Invalid reference voice name {name!r}")
    path = voices_dir() / f"{name}.wav"
    if not path.is_file():
        raise EngineError(f"Reference voice {name!r} not found on this server ({voices_dir()})")
    return path


def model_dir() -> Path:
    return Path(get_settings().chatterbox_dir)


def ensure_model() -> Path:
    """The model files, downloaded once at the pinned revision."""
    folder = model_dir()
    if all((folder / f).is_file() for f in FILES):
        return folder
    try:
        from huggingface_hub import snapshot_download
    except ImportError as e:
        raise EngineError("Voice cloning is not installed in this process (clone worker only)") from e
    revision = get_settings().chatterbox_revision
    try:
        snapshot_download(repo_id=REPO, revision=revision, allow_patterns=FILES, local_dir=str(folder))
    except Exception as e:
        raise EngineError(f"Chatterbox model not downloadable ({REPO}@{revision[:12]}): {e}") from e
    return folder


def device() -> str:
    import torch

    wanted = get_settings().chatterbox_device
    if wanted != "auto":
        return wanted
    return "cuda" if torch.cuda.is_available() else "cpu"


@lru_cache(maxsize=1)
def _model():
    try:
        from chatterbox.mtl_tts import ChatterboxMultilingualTTS
    except ImportError as e:
        raise EngineError("Voice cloning (chatterbox-tts) is not installed in this process "
                          "(clone worker only: requirements/clone.lock)") from e
    return ChatterboxMultilingualTTS.from_local(ensure_model(), device())


def chunks(text: str, limit: int = CHUNK_CHARS) -> list[str]:
    """Sentences grouped up to `limit` characters (a sentence longer than that is cut at spaces)."""
    sentences = [s for s in re.split(r"(?<=[.!?…;:])\s+|\n+", text.strip()) if s.strip()]
    out, current = [], ""
    for sentence in sentences:
        while len(sentence) > limit:
            cut = sentence.rfind(" ", 0, limit)
            cut = cut if cut > limit // 2 else limit
            out.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if current and len(current) + 1 + len(sentence) > limit:
            out.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        out.append(current)
    return out


def _pcm(audio) -> array:
    """The model's float tensor (1, samples) as 16-bit samples."""
    samples = audio.detach().cpu().reshape(-1).tolist()
    return array("h", (max(-32768, min(32767, round(float(x) * 32767))) for x in samples))


def synthesize(text: str, language: str, reference: Path, exaggeration: float = 0.5,
               cfg_weight: float = 0.5, pause_ms: int = 150, progress=None) -> bytes:
    """Text -> mono 16-bit WAV in the voice of the reference clip."""
    if not text.strip():
        raise EngineError("Empty text")
    lang = language_of(language)
    if not lang:
        raise EngineError(f"Voice cloning speaks {', '.join(sorted(LANGUAGES))}; not {language!r}")
    if not 0.25 <= exaggeration <= 2.0:
        raise EngineError("exaggeration: 0.25 to 2")
    check_reference(Path(reference).read_bytes())
    parts = chunks(text)
    pcm = array("h")
    try:
        with _lock:
            model = _model()
            rate = int(model.sr)
            gap = array("h", bytes(2 * round(rate * pause_ms / 1000)))
            for i, part in enumerate(parts):
                if progress:
                    progress(i / len(parts))
                audio = model.generate(part, language_id=lang, audio_prompt_path=str(reference),
                                       exaggeration=exaggeration, cfg_weight=cfg_weight)
                if pcm:
                    pcm.extend(gap)
                pcm.extend(_pcm(audio))
    except EngineError:
        raise
    except Exception as e:
        raise EngineError(f"Voice cloning failed: {e}") from e
    if not pcm:
        raise EngineError("Voice cloning returned no audio")
    if sys.byteorder != "little":
        pcm.byteswap()
    out = BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())
    return out.getvalue()
