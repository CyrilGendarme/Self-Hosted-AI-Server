"""faster-whisper adapter (speech recognition). Runs inside the audio worker.

The model (JARVIS_WHISPER_MODEL, default "small", ~460 MB) is downloaded on first use into
JARVIS_WHISPER_DOWNLOAD_ROOT, then kept in memory by the worker.
"""

import threading
from functools import lru_cache
from pathlib import Path

from jarvis.config import get_settings
from jarvis.engines import EngineError

_lock = threading.Lock()


@lru_cache(maxsize=2)
def _model(name: str, device: str, compute_type: str, root: str, revision: str | None = None):
    try:
        from faster_whisper import WhisperModel
    except ImportError as e:  # the API image does not ship it: only the audio worker
        raise EngineError("faster-whisper is not installed in this process (audio worker only)") from e
    Path(root).mkdir(parents=True, exist_ok=True)
    return WhisperModel(name, device=device, compute_type=compute_type, download_root=root,
                        revision=revision or None)


def transcribe(audio_path: str | Path, language: str | None = None, model: str | None = None,
               task: str = "transcribe", vad_filter: bool = True, word_timestamps: bool = False) -> dict:
    s = get_settings()
    name = model or s.whisper_model
    revision = s.whisper_revision if name == s.whisper_model else None
    m = _model(name, s.whisper_device, s.whisper_compute_type, str(s.whisper_download_root), revision)
    with _lock:  # one transcription at a time per process (CPU-bound)
        segments, info = m.transcribe(
            str(audio_path), language=language, task=task,
            vad_filter=vad_filter, word_timestamps=word_timestamps,
        )
        segs = []
        for seg in segments:
            item = {"start": round(seg.start, 2), "end": round(seg.end, 2), "text": seg.text.strip()}
            if word_timestamps and seg.words:
                item["words"] = [{"start": round(w.start, 2), "end": round(w.end, 2), "word": w.word} for w in seg.words]
            segs.append(item)
    return {
        "text": " ".join(s["text"] for s in segs).strip(),
        "language": info.language,
        "language_probability": round(info.language_probability, 3),
        "duration": round(info.duration, 2),
        "segments": segs,
    }


def to_srt(segments: list[dict]) -> str:
    def ts(t: float) -> str:
        ms = int(round(t * 1000))
        h, ms = divmod(ms, 3_600_000)
        m, ms = divmod(ms, 60_000)
        s, ms = divmod(ms, 1000)
        return f"{h:02}:{m:02}:{s:02},{ms:03}"

    return "\n".join(
        f"{i}\n{ts(seg['start'])} --> {ts(seg['end'])}\n{seg['text']}\n" for i, seg in enumerate(segments, 1)
    )
