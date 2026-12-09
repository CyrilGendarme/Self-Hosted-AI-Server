"""The Whisper model revision pinned in settings reaches faster-whisper (default model only)."""

import sys
import types

from jarvis.config import get_settings
from jarvis.engines import whisper


def _fake_faster_whisper(monkeypatch):
    calls = []

    class FakeModel:
        def __init__(self, name, **kwargs):
            calls.append((name, kwargs))

        def transcribe(self, *args, **kwargs):
            return iter(()), types.SimpleNamespace(language="en", language_probability=1.0, duration=0.0)

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=FakeModel))
    whisper._model.cache_clear()
    return calls


def test_revision_passed_for_default_model(monkeypatch, tmp_path):
    calls = _fake_faster_whisper(monkeypatch)
    monkeypatch.setattr(get_settings(), "whisper_revision", "abc123")
    monkeypatch.setattr(get_settings(), "whisper_download_root", tmp_path)
    whisper.transcribe(tmp_path / "a.wav")
    assert calls[-1][0] == get_settings().whisper_model
    assert calls[-1][1]["revision"] == "abc123"


def test_no_revision_for_other_models(monkeypatch, tmp_path):
    calls = _fake_faster_whisper(monkeypatch)
    monkeypatch.setattr(get_settings(), "whisper_revision", "abc123")
    monkeypatch.setattr(get_settings(), "whisper_download_root", tmp_path)
    whisper.transcribe(tmp_path / "a.wav", model="tiny")
    assert calls[-1][1]["revision"] is None
