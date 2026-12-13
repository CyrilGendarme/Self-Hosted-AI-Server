import wave
from io import BytesIO

import pytest

from jarvis.engines import EngineError
from jarvis.engines import kokoro


class FakeAudio:
    def detach(self):
        return self

    def cpu(self):
        return self

    def tolist(self):
        return [-1.0, 0.0, 1.0]


class FakePipeline:
    def __call__(self, text, *, voice, speed):
        assert text == "Hello"
        assert voice == "af_heart"
        assert speed == 1.25
        yield "", "", FakeAudio()


def test_synthesize_returns_mono_24khz_wav(monkeypatch):
    monkeypatch.setattr(kokoro, "_pipeline", lambda language: FakePipeline())
    output = kokoro.synthesize("Hello", voice="af_heart", speed=1.25)

    with wave.open(BytesIO(output), "rb") as wav:
        assert wav.getnchannels() == 1
        assert wav.getframerate() == 24000
        assert wav.getsampwidth() == 2
        assert wav.getnframes() == 3


@pytest.mark.parametrize("text, voice", [("", "af_heart"), ("Hello", "unknown")])
def test_synthesize_rejects_empty_text_and_unknown_voice(text, voice):
    with pytest.raises(EngineError):
        kokoro.synthesize(text, voice=voice)
