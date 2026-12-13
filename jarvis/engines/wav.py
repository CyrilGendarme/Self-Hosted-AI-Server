"""Join mono 16-bit WAV clips from different voices (Piper 22.05 kHz, Kokoro 24 kHz) into one file."""

import sys
import wave
from array import array
from io import BytesIO

from jarvis.engines import EngineError


def read(data: bytes) -> tuple[array, int]:
    """Mono 16-bit samples and the sample rate of a WAV file."""
    with wave.open(BytesIO(data), "rb") as w:
        if w.getsampwidth() != 2:
            raise EngineError("Only 16-bit WAV can be joined")
        channels, rate = w.getnchannels(), w.getframerate()
        samples = array("h", w.readframes(w.getnframes()))
    if sys.byteorder != "little":
        samples.byteswap()
    if channels > 1:  # mix down to mono
        samples = array("h", (sum(samples[i:i + channels]) // channels for i in range(0, len(samples), channels)))
    return samples, rate


def resample(samples: array, rate: int, target: int) -> array:
    """Linear interpolation: plenty for speech between 22.05 and 24 kHz."""
    if rate == target or not samples:
        return samples
    n = max(1, round(len(samples) * target / rate))
    step = (len(samples) - 1) / max(1, n - 1)
    out = array("h")
    last = len(samples) - 1
    for i in range(n):
        x = i * step
        j = int(x)
        k = min(j + 1, last)
        out.append(round(samples[j] + (samples[k] - samples[j]) * (x - j)))
    return out


PEAK = 29204  # -1 dBFS


def level(samples: array, peak: int = PEAK) -> array:
    """Scale to a common peak: Piper voices come out about 3x louder than Kokoro ones."""
    top = max((abs(x) for x in samples), default=0)
    if not top:
        return samples
    return array("h", (max(-32768, min(32767, round(x * peak / top))) for x in samples))


def join(clips: list[bytes], pause_ms: int = 300) -> tuple[bytes, list[tuple[float, float]]]:
    """One WAV at the highest sample rate among the clips, each levelled, with a silence between them.

    Returns the WAV and the (start, end) of each clip in seconds."""
    if not clips:
        raise EngineError("Nothing to join")
    decoded = [read(c) for c in clips]
    rate = max(r for _, r in decoded)
    gap = array("h", bytes(2 * round(rate * pause_ms / 1000)))
    pcm, spans = array("h"), []
    for i, (samples, r) in enumerate(decoded):
        if i:
            pcm.extend(gap)
        start = len(pcm)
        pcm.extend(level(resample(samples, r, rate)))
        spans.append((round(start / rate, 3), round(len(pcm) / rate, 3)))
    if sys.byteorder != "little":
        pcm.byteswap()
    out = BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())
    return out.getvalue(), spans
