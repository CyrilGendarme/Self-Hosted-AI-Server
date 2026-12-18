"""Voice cloning (Chatterbox Multilingual), the model mocked: engine, API, fleet routing."""

import io
import wave

import pytest

from jarvis import fleet
from jarvis.config import get_settings
from jarvis.db import JobKind
from jarvis.engines import EngineError, chatterbox


def clip(seconds: float, rate: int = 16000) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(rate)
        w.writeframes(b"\1\0" * int(seconds * rate))
    return out.getvalue()


class FakeAudio:
    def __init__(self, n):
        self.values = [0.5] * n

    def detach(self):
        return self

    def cpu(self):
        return self

    def reshape(self, *shape):
        return self

    def tolist(self):
        return self.values


class FakeModel:
    sr = 24000

    def __init__(self):
        self.calls = []

    def generate(self, text, language_id, audio_prompt_path, exaggeration, cfg_weight):
        self.calls.append({"text": text, "language": language_id, "reference": audio_prompt_path,
                           "exaggeration": exaggeration, "cfg_weight": cfg_weight})
        return FakeAudio(2400)


@pytest.fixture
def model(monkeypatch):
    fake = FakeModel()
    monkeypatch.setattr(chatterbox, "_model", lambda: fake)
    return fake


@pytest.fixture
def held(monkeypatch, tmp_path):
    """Reference voices kept on this server."""
    monkeypatch.setattr(get_settings(), "chatterbox_voices_dir", tmp_path)
    (tmp_path / "marie.wav").write_bytes(clip(6))
    (tmp_path / "marie.json").write_text('{"language": "fr"}')
    return tmp_path


def test_chunks_cut_at_sentences():
    text = "Bonjour. " * 40 + "Une phrase " + "très " * 80 + "longue."
    parts = chatterbox.chunks(text)
    assert all(len(p) <= chatterbox.CHUNK_CHARS for p in parts)
    assert parts[0].startswith("Bonjour. Bonjour.") and " ".join(parts).count("Bonjour.") == 40
    assert chatterbox.chunks("Salut !") == ["Salut !"]


def test_reference_must_be_a_short_wav():
    assert chatterbox.check_reference(clip(5)) == pytest.approx(5)
    for bad in (clip(1), clip(45), b"ID3 not a wav"):
        with pytest.raises(EngineError):
            chatterbox.check_reference(bad)
    assert chatterbox.language_of("fr-BE") == "fr" and chatterbox.language_of("xx") is None


def test_synthesize_joins_chunks_into_one_wav(model, tmp_path):
    ref = tmp_path / "ref.wav"
    ref.write_bytes(clip(5))
    wav = chatterbox.synthesize("Première phrase. " * 30, "fr-FR", ref, exaggeration=0.7)
    with wave.open(io.BytesIO(wav)) as w:
        assert w.getframerate() == 24000 and w.getnchannels() == 1
        frames = w.getnframes()
    assert len(model.calls) > 1 and frames > 2400 * len(model.calls)   # chunks + pauses
    assert {c["language"] for c in model.calls} == {"fr"} and model.calls[0]["exaggeration"] == 0.7
    with pytest.raises(EngineError, match="speaks"):
        chatterbox.synthesize("Hi", "xx", ref)


def test_local_voices(held):
    (held / "bad name.wav").write_bytes(clip(5))
    assert chatterbox.local_voices() == [{"id": "clone:marie", "name": "marie", "engine": "chatterbox",
                                          "language": "fr"}]


def test_held_voice_job(client, auth, model, held):
    r = client.post("/api/v1/audio/synthesize", headers=auth, json={"text": "Bonjour à tous.", "voice": "clone:marie"})
    assert r.status_code == 202, r.text
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    assert job["result"]["voice"] == "clone:marie"
    assert model.calls[0]["language"] == "fr" and model.calls[0]["reference"].endswith("marie.wav")


def test_registered_voice_round_trip(client, auth, other_auth, model, held):
    files = {"file": ("me.wav", clip(8), "audio/wav")}
    r = client.post("/api/v1/audio/clone-voices", headers=auth, files=files, data={"name": "moi", "consent": "false"})
    assert r.status_code == 422 and "permission" in r.text
    r = client.post("/api/v1/audio/clone-voices", headers=auth, files={"file": ("x.wav", clip(1), "audio/wav")},
                    data={"name": "moi", "consent": "true"})
    assert r.status_code == 422 and "seconds" in r.text
    r = client.post("/api/v1/audio/clone-voices", headers=auth, files=files,
                    data={"name": "moi", "language": "fr", "consent": "true"})
    assert r.status_code == 201, r.text
    assert r.json()["voice"] == "clone:moi" and r.json()["seconds"] == 8.0

    listed = client.get("/api/v1/audio/clone-voices", headers=auth).json()
    assert [v["name"] for v in listed["registered"]] == ["moi"]
    assert [v["name"] for v in listed["servers"]] == ["marie"]
    assert client.get("/api/v1/audio/clone-voices", headers=other_auth).json()["registered"] == []
    assert client.get("/api/v1/audio/clone-voices/moi", headers=auth).content == clip(8)
    assert client.get("/api/v1/audio/clone-voices/moi", headers=other_auth).status_code == 404
    voices = client.get("/api/v1/audio/voices?language=fr", headers=auth).json()["voices"]
    assert "clone:moi" in voices and "clone:marie" in voices

    r = client.post("/api/v1/audio/synthesize", headers=auth,
                    json={"text": "Salut.", "voice": "clone:moi", "exaggeration": 1.2})
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    assert model.calls[-1]["exaggeration"] == 1.2 and model.calls[-1]["reference"].endswith("reference.wav")
    # another key does not see it: a voice kept on a server is looked for instead, and not found
    r = client.post("/api/v1/audio/synthesize", headers=other_auth, json={"text": "Salut.", "voice": "clone:moi"})
    assert client.get(r.json()["status_url"], headers=other_auth).json()["status"] == "failed"

    assert client.delete("/api/v1/audio/clone-voices/moi", headers=auth).status_code == 204
    assert client.get("/api/v1/audio/clone-voices", headers=auth).json()["registered"] == []


def test_clone_with_an_uploaded_reference(client, auth, model):
    r = client.post("/api/v1/audio/synthesize/clone", headers=auth, files={"file": ("ref.wav", clip(5), "audio/wav")},
                    data={"text": "Hello there.", "language": "en", "consent": "true"})
    assert r.status_code == 202, r.text
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    assert model.calls[-1]["language"] == "en"
    r = client.post("/api/v1/audio/synthesize/clone", headers=auth, files={"file": ("ref.wav", clip(5), "audio/wav")},
                    data={"text": "Hi", "language": "tlh", "consent": "true"})
    assert r.status_code == 422


def test_clone_requests_refused(client, auth, held):
    for body, error in [({"text": "Hi", "voices": ["clone:marie", "fr_FR-siwis-medium"]}, "mixed"),
                        ({"text": "Hi", "voice": "clone:marie", "speaker_id": 2}, "Piper"),
                        ({"text": "Hi", "voices": ["clone:marie", "clone:paul"]}, "one at a time"),
                        ({"text": "Hi", "voice": "clone:marie", "language": "tlh"}, "speaks")]:
        r = client.post("/api/v1/audio/synthesize", headers=auth, json=body)
        assert r.status_code == 422 and error in r.text, (body, r.text)


def test_clone_jobs_go_to_the_servers_that_can(monkeypatch):
    from test_fleet import FakeRedis, publish_node

    r = FakeRedis()
    monkeypatch.setattr(get_settings(), "fleet", True)
    monkeypatch.setattr(fleet, "redis_client", lambda: r)
    held = {"text": "Hi", "voice": "clone:marie"}
    sent = {"text": "Hi", "voice": "clone:reference", "references": {"clone:reference": {"key": "k"}}}
    assert fleet.queue_for(JobKind.audio_synthesize, held) == "tts.clone.marie"
    assert fleet.queue_for(JobKind.audio_synthesize, sent) == "tts.clone"
    assert fleet.queue_for(JobKind.audio_synthesize, {"text": "Hi"}) == "tts"
    with pytest.raises(fleet.Unavailable, match="voice cloning"):
        fleet.check_job(JobKind.audio_synthesize, sent)
    publish_node(r, "laptop", ["tts", "tts.clone", "tts.clone.marie"],
                 voices=[{"id": "clone:marie", "name": "marie", "engine": "chatterbox", "language": "fr"},
                         {"id": "fr_FR-siwis-medium", "engine": "piper", "language": "fr-FR"}])
    fleet.check_job(JobKind.audio_synthesize, sent)
    fleet.check_job(JobKind.audio_synthesize, held)
    with pytest.raises(fleet.Unavailable, match="cloned voice 'paul'"):
        fleet.check_job(JobKind.audio_synthesize, {"text": "Hi", "voice": "clone:paul"})
    assert [v["id"] for v in fleet.tts_voices()] == ["clone:marie", "fr_FR-siwis-medium"]


def test_api_refuses_cloning_nobody_offers(client, auth, monkeypatch):
    from test_fleet import FakeRedis, publish_node

    r = FakeRedis()
    monkeypatch.setattr(get_settings(), "fleet", True)
    monkeypatch.setattr(fleet, "redis_client", lambda: r)
    publish_node(r, "laptop", ["tts"])
    resp = client.post("/api/v1/audio/synthesize/clone", headers=auth, files={"file": ("r.wav", clip(5), "audio/wav")},
                       data={"text": "Bonjour", "language": "fr", "consent": "true"})
    assert resp.status_code == 503 and "voice cloning" in resp.json()["detail"]
