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


@pytest.fixture
def piper_voices(monkeypatch):
    from jarvis.engines import piper

    monkeypatch.setattr(piper, "list_voices", lambda: ["en_US-lessac-medium", "fr_FR-siwis-medium", "nl_BE-nathalie-x_low"])


def test_voices_have_languages_and_filter(client, auth, piper_voices):
    body = client.get("/api/v1/audio/voices", headers=auth).json()
    by_id = {v["id"]: v for v in body["details"]}
    assert by_id["fr_FR-siwis-medium"]["language"] == "fr-FR"          # from the name when no .onnx.json
    assert by_id["kokoro:ff_siwis"] == {"id": "kokoro:ff_siwis", "engine": "kokoro", "language": "fr-FR",
                                        "gender": "female", "language_name": "French (France)"}
    assert by_id["kokoro:bm_george"]["language_name"] == "English (UK)"
    langs = {l["code"]: l["voices"] for l in body["languages"]}
    assert langs["fr-FR"] == 2 and langs["nl-BE"] == 1 and langs["es-ES"] == 3

    fr = client.get("/api/v1/audio/voices?language=fr", headers=auth).json()
    assert fr["voices"] == ["fr_FR-siwis-medium", "kokoro:ff_siwis"]
    assert fr["default"] == "fr_FR-siwis-medium"
    assert client.get("/api/v1/audio/voices?language=en-GB", headers=auth).json()["voices"] == [
        "kokoro:bf_alice", "kokoro:bf_emma", "kokoro:bf_isabella", "kokoro:bf_lily",
        "kokoro:bm_daniel", "kokoro:bm_fable", "kokoro:bm_george", "kokoro:bm_lewis"]
    assert client.get("/api/v1/audio/voices?language=xx", headers=auth).json()["voices"] == []


def test_voices_without_commercial_use_are_not_offered(client, auth, monkeypatch, fake_voices):
    """Neither listed nor a default, even when set as the default; still spoken when named."""
    from jarvis.config import get_settings
    from jarvis.engines import piper, voices

    listed = lambda query="": client.get(f"/api/v1/audio/voices{query}", headers=auth).json()
    here = ["en_US-lessac-high", "en_US-joe-medium", "en_US-kristin-medium", "th_TH-tsync2-medium"]
    monkeypatch.setattr(piper, "list_voices", lambda: here)
    monkeypatch.setattr(get_settings(), "piper_default_voice", "en_US-lessac-high")
    answer = listed()
    assert [v for v in answer["voices"] if v in here] == ["en_US-joe-medium", "en_US-kristin-medium"]
    assert "th-TH" not in {language["code"] for language in answer["languages"]}
    assert answer["default"] == listed("?language=en")["default"] == "en_US-kristin-medium"
    assert listed("?language=th")["default"] is None

    def spoken(**body):
        r = client.post("/api/v1/audio/synthesize", headers=auth, json={"text": "Hello", **body})
        assert r.status_code == 202, r.text
        return client.get(f"/api/v1/jobs/{r.json()['id']}?wait=5", headers=auth).json()["result"]["voice"]

    assert spoken() == "en_US-kristin-medium"
    assert spoken(voice="en_US-lessac-high") == "en_US-lessac-high"

    here.remove("en_US-kristin-medium")
    assert voices.server_default() == "en_US-joe-medium"
    here.clear()
    assert voices.server_default().startswith("kokoro:a")
    assert not voices.is_offered("en_GB-semaine-medium#prudence") and voices.is_offered("en_GB-vctk-medium#p225")
    assert voices.is_offered(voices.DEFAULT_VOICE)


def test_language_picks_a_voice(client, auth, piper_voices, fake_voices):
    r = client.post("/api/v1/audio/synthesize", headers=auth, json={"text": "Bonjour", "language": "fr"})
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["result"]["voice"] == "fr_FR-siwis-medium"
    r = client.post("/api/v1/audio/synthesize", headers=auth, json={"text": "Hola", "language": "es"})
    assert client.get(r.json()["status_url"], headers=auth).json()["result"]["voice"] == "kokoro:ef_dora"
    # dialogue lines without a voice take the language's
    r = client.post("/api/v1/audio/synthesize", headers=auth,
                    json={"language": "it", "lines": [{"text": "Ciao"}, {"voice": "kokoro:af_heart", "text": "Hi"}]})
    lines = client.get(r.json()["status_url"], headers=auth).json()["result"]["lines"]
    assert [line["voice"] for line in lines] == ["kokoro:if_sara", "kokoro:af_heart"]
    # an explicit voice wins
    r = client.post("/api/v1/audio/synthesize", headers=auth,
                    json={"text": "Hi", "language": "fr", "voice": "kokoro:af_heart"})
    assert client.get(r.json()["status_url"], headers=auth).json()["result"]["voice"] == "kokoro:af_heart"


def test_unknown_language(client, auth, piper_voices):
    assert client.post("/api/v1/audio/synthesize", headers=auth, json={"text": "Hi", "language": "xx"}).status_code == 422
    assert client.post("/api/v1/audio/synthesize", headers=auth, json={"text": "Hi", "language": "x!"}).status_code == 422


@pytest.fixture
def voice_dir(monkeypatch, tmp_path):
    """A voices folder with one single-speaker and one multi-speaker model."""
    from jarvis.config import get_settings
    from jarvis.engines import piper

    monkeypatch.setattr(get_settings(), "piper_voices_dir", tmp_path)
    for name, cfg in {
        "fr_FR-siwis-medium": {"language": {"code": "fr_FR"}, "num_speakers": 1},
        "fr_FR-gilles-low": {"language": {"code": "fr_FR"}, "num_speakers": 1},
        "fr_FR-mls-medium": {"language": {"code": "fr_FR"}, "num_speakers": 3,
                             "speaker_id_map": {"1840": 0, "123": 2, "3698": 1}},
    }.items():
        (tmp_path / f"{name}.onnx").write_bytes(b"")
        (tmp_path / f"{name}.onnx.json").write_text(__import__("json").dumps(cfg))
    piper._config.cache_clear()
    return tmp_path


def test_each_speaker_is_a_voice(voice_dir):
    from jarvis.engines import piper, voices

    ids = [v["id"] for v in piper.voice_details()]
    assert ids == ["fr_FR-gilles-low", "fr_FR-mls-medium#1840", "fr_FR-mls-medium#3698", "fr_FR-mls-medium#123",
                   "fr_FR-siwis-medium"]
    assert piper._split("fr_FR-mls-medium#123", None) == ("fr_FR-mls-medium", 2)
    assert piper._split("fr_FR-siwis-medium", 4) == ("fr_FR-siwis-medium", 4)
    with pytest.raises(Exception, match="no speaker"):
        piper._split("fr_FR-mls-medium#999", None)
    # best single-speaker Piper voice: medium beats low, a speaker of a multi-speaker model comes after
    assert voices.default_voice("fr") == "fr_FR-siwis-medium"


def test_speaker_voice_reaches_piper_with_its_id(client, auth, voice_dir, monkeypatch):
    from jarvis.engines import piper

    used = []

    class FakeVoice:  # the piper-tts 1.2 interface: no SynthesisConfig needed here
        def synthesize(self, text, wav, speaker_id=None):
            used.append(speaker_id)
            wav.setnchannels(1), wav.setsampwidth(2), wav.setframerate(22050)
            wav.writeframes(b"\0\0" * 10)

    monkeypatch.setattr(piper, "_voice", lambda name: FakeVoice())
    r = client.post("/api/v1/audio/synthesize", headers=auth,
                    json={"text": "Salut", "voices": ["fr_FR-mls-medium#3698", "fr_FR-mls-medium#123"]})
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    assert used == [1, 2]


def test_speakers_kept_to_the_offered_ones(client, auth, voice_dir, monkeypatch):
    """JARVIS_PIPER_SPEAKERS (set by the agent from capabilities.tts.voices): only those speakers."""
    from jarvis.config import get_settings
    from jarvis.engines import piper

    monkeypatch.setattr(get_settings(), "piper_speakers", '{"fr_FR-mls-medium": ["3698"]}')
    ids = [v["id"] for v in piper.voice_details()]
    assert [i for i in ids if "#" in i] == ["fr_FR-mls-medium#3698"]
    assert piper._split("fr_FR-mls-medium#3698", None) == ("fr_FR-mls-medium", 1)
    with pytest.raises(Exception, match="not offered"):
        piper._split("fr_FR-mls-medium#123", None)
    with pytest.raises(Exception, match="not offered"):
        piper._split("fr_FR-mls-medium", 2)        # the same speaker by its id
    assert piper._split("fr_FR-siwis-medium", None) == ("fr_FR-siwis-medium", None)

    used = []

    class FakeVoice:
        def synthesize(self, text, wav, speaker_id=None):
            used.append(speaker_id)
            wav.setnchannels(1), wav.setsampwidth(2), wav.setframerate(22050)
            wav.writeframes(b"\0\0" * 10)

    monkeypatch.setattr(piper, "_voice", lambda name: FakeVoice())
    r = client.post("/api/v1/audio/synthesize", headers=auth, json={"text": "Salut", "voice": "fr_FR-mls-medium#123"})
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "failed" and "not offered" in job["error"]
    r = client.post("/api/v1/audio/synthesize", headers=auth, json={"text": "Salut", "voice": "fr_FR-mls-medium#3698"})
    assert client.get(r.json()["status_url"], headers=auth).json()["status"] == "succeeded"
    assert used == [1]
