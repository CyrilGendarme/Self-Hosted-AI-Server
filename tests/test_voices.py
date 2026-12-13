"""Several voices in one text-to-speech request: one WAV per voice, or a dialogue joined into one WAV."""

import wave
from array import array
from io import BytesIO

import pytest

from jarvis.engines import wav as wavtools


def make_wav(rate: int, seconds: float, value: int = 1000) -> bytes:
    out = BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(array("h", [value] * round(rate * seconds)).tobytes())
    return out.getvalue()


def test_join_resamples_to_the_highest_rate_and_reports_spans():
    data, spans = wavtools.join([make_wav(22050, 1.0), make_wav(24000, 0.5)], pause_ms=250)
    samples, rate = wavtools.read(data)
    assert rate == 24000
    assert spans == [(0.0, 1.0), (1.25, 1.75)]
    assert len(samples) == 42000
    # each clip levelled to the same peak, silence in between
    assert samples[0] == wavtools.PEAK and samples[24000 + 100] == 0 and samples[-1] == wavtools.PEAK


def test_level_matches_quiet_and_loud_voices():
    quiet, loud = array("h", [0, 3000, -11000]), array("h", [0, 32767, -16000])
    assert max(map(abs, wavtools.level(quiet))) == max(map(abs, wavtools.level(loud))) == wavtools.PEAK
    assert wavtools.level(array("h", [0, 0])) == array("h", [0, 0])


def test_resample_keeps_length_ratio():
    assert len(wavtools.resample(array("h", range(220)), 22050, 24000)) == round(220 * 24000 / 22050)


@pytest.fixture
def fake_voices(monkeypatch):
    from jarvis.engines import kokoro, piper

    calls = []

    def fake_kokoro(text, voice, speed):
        calls.append(("kokoro:" + voice, text))
        return make_wav(24000, 0.5)

    def fake_piper(text, voice=None, length_scale=None, speaker_id=None):
        calls.append((voice, text, speaker_id))
        return make_wav(22050, 1.0)

    monkeypatch.setattr(kokoro, "synthesize", fake_kokoro)
    monkeypatch.setattr(piper, "synthesize", fake_piper)
    return calls


def test_same_text_in_several_voices(client, auth, fake_voices):
    r = client.post("/api/v1/audio/synthesize", headers=auth, json={
        "text": "Hello", "voices": ["kokoro:af_bella", "en_US-lessac-medium", "kokoro:bm_george"], "speaker_id": 0})
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    assert job["result"]["voices"] == ["kokoro:af_bella", "en_US-lessac-medium", "kokoro:bm_george"]
    assert [f["filename"] for f in job["result"]["files"]] == [
        "speech_kokoro_af_bella.wav", "speech_en_US-lessac-medium.wav", "speech_kokoro_bm_george.wav"]
    # speaker_id reaches Piper and is skipped for Kokoro
    assert fake_voices == [("kokoro:af_bella", "Hello"), ("en_US-lessac-medium", "Hello", 0),
                           ("kokoro:bm_george", "Hello")]


def test_dialogue_joins_lines_in_their_voices(client, auth, fake_voices):
    r = client.post("/api/v1/audio/synthesize", headers=auth, json={
        "voice": "kokoro:af_heart", "pause_ms": 500,
        "lines": [{"voice": "kokoro:bm_george", "text": "Hi fox!"}, {"text": "Hi George."},
                  {"voice": "en_US-lessac-medium", "text": "Hello both."}]})
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    res = job["result"]
    assert [(line["voice"], line["text"], line["start"], line["end"]) for line in res["lines"]] == [
        ("kokoro:bm_george", "Hi fox!", 0.0, 0.5), ("kokoro:af_heart", "Hi George.", 1.0, 1.5),
        ("en_US-lessac-medium", "Hello both.", 2.0, 3.0)]
    assert res["voices"] == ["en_US-lessac-medium", "kokoro:af_heart", "kokoro:bm_george"]
    assert [f["filename"] for f in res["files"]] == ["speech.wav"]


@pytest.mark.parametrize("body", [
    {},                                                                    # neither text nor lines
    {"text": "Hi", "lines": [{"text": "Hi"}]},                             # both
    {"text": "Hi", "voice": "a", "voices": ["b"]},                         # voice and voices
    {"text": "Hi", "voices": ["a", "a"]},                                  # duplicates
    {"text": "Hi", "voices": []},                                          # empty list
    {"lines": [{"text": "Hi"}], "voices": ["a"]},                          # voices with lines
    {"lines": [{"text": "x" * 5000}] * 5},                                 # over 20000 characters
    {"text": "Hi", "voices": [f"v{i}" for i in range(11)]},                # over 10 voices
])
def test_synthesize_validation(client, auth, body):
    assert client.post("/api/v1/audio/synthesize", headers=auth, json=body).status_code == 422
