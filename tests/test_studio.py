"""Studio voices (Pocket TTS, Qwen3-TTS, VoxCPM2, Ming-3.0), the models mocked: engine, API, fleet, node."""

import importlib.util
import io
import json
import wave
from pathlib import Path

import pytest

from jarvis import fleet
from jarvis.config import get_settings
from jarvis.db import JobKind
from jarvis.engines import EngineError, studio, voices

np = pytest.importorskip("numpy")
ROOT = Path(__file__).resolve().parent.parent
RATE = 1000


@pytest.fixture
def spoken(monkeypatch, tmp_path):
    """Models that say 15 letters a second; what they were asked, and what they answer (lengths) if set."""
    state = {"asked": [], "lengths": [], "loaded": []}

    def loader(pack):
        def load(language, progress):
            state["loaded"].append((pack, language))

            def speak(text, language, name, seed):
                state["asked"].append({"pack": pack, "text": text, "language": language, "name": name, "seed": seed})
                seconds = state["lengths"].pop(0) if state["lengths"] else max(0.5, len(text) / 15)
                return np.full((1, int(seconds * RATE)), 0.5), RATE
            return speak
        return load

    monkeypatch.setattr(studio, "LOADERS", {p: loader(p) for p in studio.PACKS})
    monkeypatch.setattr(studio, "_seed", lambda value: None)
    monkeypatch.setattr(studio, "_use_threads", lambda pack: None)
    monkeypatch.setattr(studio, "_check_memory", lambda pack: None)
    monkeypatch.setattr(get_settings(), "studio_dir", tmp_path)
    monkeypatch.setenv("HF_HOME", "")
    studio._loaded.clear()
    yield state
    studio._loaded.clear()


def seconds(data: bytes) -> float:
    with wave.open(io.BytesIO(data), "rb") as w:
        assert w.getnchannels() == 1 and w.getsampwidth() == 2
        return w.getnframes() / w.getframerate()


# -- Voices


def test_catalogue():
    assert studio.VOICES["qwen:fr-serena"] == {"id": "qwen:fr-serena", "name": "serena", "engine": "qwen",
                                               "language": "fr", "gender": "female"}
    assert studio.VOICES["ming:en-emma"]["language"] == "en-US"
    assert not {"pocket:en-cosette", "pocket:en-jean"} & set(studio.VOICES)  # not free for commercial use
    for pack in studio.PACKS:  # every pack speaks French
        assert any(v["engine"] == pack and v["language"] == "fr" for v in studio.VOICES.values())
    assert studio.pack_of("qwen:fr-serena") == "qwen"
    assert studio.pack_of("kokoro:af_heart") is studio.pack_of("fr_FR-siwis-medium") is studio.pack_of(None) is None


def test_reference_voices_are_all_there():
    named = {f"{language}-{name}.ogg" for language, names in studio.REFERENCE.items() for name in names}
    assert named == {p.name for p in studio.REFERENCES.glob("*.ogg")}
    assert set(studio.MING_LANGUAGES) == set(studio.REFERENCE_TEXTS) <= set(studio.REFERENCE)


# -- Text


def test_chunks_at_sentences_and_paragraphs():
    assert studio.chunks("Un. Deux.\n\nTrois.", 100) == ["Un. Deux.", "Trois."]
    assert studio.chunks("Une phrase. " * 10, 40) == ["Une phrase. Une phrase. Une phrase."] * 3 + ["Une phrase."]
    long = "mot " * 100
    parts = studio.chunks(long, 90)
    assert " ".join(parts).split() == long.split() and max(map(len, parts)) <= 90
    assert studio.chunks("你好。今天天气很好。", 18) == ["你好。", "今天天气很好。"]
    assert studio.chunks("... \n - ", 50) == []


@pytest.mark.parametrize("language, text, said", [
    ("fr", "Depuis 1987, 3 pièces.", "Depuis mille neuf cent quatre-vingt-sept, trois pièces."),
    ("fr", "Le 1er mai à 14h30.", "Le premier mai à quatorze heures trente."),
    ("fr", "1 250 000 euros, 12,5 %", "un million deux cent cinquante mille euros, douze virgule cinq pour cent"),
    ("en", "In 1987, 1,250 people.", "In nineteen eighty-seven, one thousand, two hundred and fifty people."),
    ("fr", "En 24h, de 9:05 à 18 h.", "En vingt-quatre heures, de neuf heures cinq à dix-huit heures."),
    ("fr", "Rien ici.", "Rien ici."),
])
def test_numbers_in_words(language, text, said):
    pytest.importorskip("num2words")
    assert studio.spell_numbers(text, language) == said


def test_plausible_lengths():
    text = "Bonjour à tous, voici un exemple de ma voix pour ce projet."
    assert studio.plausible(text, 4) and not studio.plausible(text, 0.3) and not studio.plausible(text, 40)
    assert studio.plausible("Oui.", 0.5) and studio.plausible("每天清晨，集市慢慢热闹起来。", 3)


# -- Engine


def test_speaks_in_parts_with_progress(spoken):
    told = []
    text = "Voici une phrase assez longue pour ce test. " * 20
    data = studio.synthesize(text, "qwen:fr-serena", progress=told.append)
    assert len(spoken["asked"]) == 4 and {a["language"] for a in spoken["asked"]} == {"fr"}
    assert told == sorted(told) and told[0] == 0.05 and told[-1] < 1
    assert seconds(data) == pytest.approx(sum(len(a["text"]) / 15 for a in spoken["asked"]) + 0.6, abs=0.1)


def test_a_part_of_the_wrong_length_is_spoken_again(spoken):
    spoken["lengths"] = [60, 0.01, 1.5]
    assert seconds(studio.synthesize("Bonjour à tous les amis.", "voxcpm:fr-claire")) == pytest.approx(1.5, abs=0.01)
    assert [a["seed"] for a in spoken["asked"]] == [0, 1, 2]
    spoken["asked"].clear()
    spoken["lengths"] = [60, 60, 60]  # then its sentences apart
    assert seconds(studio.synthesize("Bonjour à tous. Au revoir.", "voxcpm:fr-claire")) < 3
    assert [a["text"] for a in spoken["asked"][3:]] == ["Bonjour à tous.", "Au revoir."]
    spoken["lengths"] = [60, 60, 60]
    with pytest.raises(EngineError, match="did not manage"):
        studio.synthesize("Bonjour à tous les amis.", "voxcpm:fr-claire")


def test_one_pack_in_memory(spoken):
    for voice in ("qwen:fr-serena", "qwen:en-ryan", "pocket:fr-estelle", "pocket:en-alba", "qwen:fr-serena"):
        studio.synthesize("Bonjour.", voice)
        assert len(studio._loaded) == 1
    assert spoken["loaded"] == [("qwen", "fr"), ("pocket", "fr"), ("pocket", "en"), ("qwen", "fr")]


def test_refusals(spoken, monkeypatch):
    with pytest.raises(EngineError, match="Unknown voice"):
        studio.synthesize("Bonjour.", "qwen:fr-nobody")
    with pytest.raises(EngineError, match="Nothing to say"):
        studio.synthesize(" ... ", "qwen:fr-serena")

    def stop(done):
        raise EngineError("Cancelled")
    with pytest.raises(EngineError, match="Cancelled"):
        studio.synthesize("Bonjour.", "qwen:fr-serena", progress=stop)


def test_not_enough_memory(monkeypatch):
    psutil = pytest.importorskip("psutil")
    monkeypatch.setattr(psutil, "virtual_memory", lambda: type("M", (), {"available": 4e9})())
    with pytest.raises(EngineError, match="VoxCPM2 needs about 12 GB"):
        studio._check_memory(studio.PACKS["voxcpm"])
    studio._check_memory(studio.PACKS["pocket"])


# -- API and jobs


def test_api_synthesizes(client, auth, spoken):
    r = client.post("/api/v1/audio/synthesize", json={"text": "Bonjour à tous.", "voice": "pocket:fr-estelle"},
                    headers=auth)
    assert r.status_code == 202, r.text
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded" and job["result"]["voice"] == "pocket:fr-estelle"
    assert job["result"]["files"][0]["content_type"] == "audio/wav"


def test_api_dialogue_in_one_pack(client, auth, spoken):
    lines = [{"voice": "qwen:fr-serena", "text": "Bonjour !"}, {"voice": "qwen:fr-ryan", "text": "Salut."}]
    r = client.post("/api/v1/audio/synthesize", json={"lines": lines}, headers=auth)
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded" and len(job["result"]["lines"]) == 2


@pytest.mark.parametrize("body, message", [
    ({"text": "Hi", "voice": "qwen:fr-nobody"}, "No such voice"),
    ({"text": "Hi", "voice": "qwen:fr-serena", "length_scale": 1.2}, "length_scale"),
    ({"text": "Hi", "voices": ["qwen:fr-serena", "ming:fr-claire"]}, "mixed"),
    ({"text": "Hi", "voices": ["qwen:fr-serena", "kokoro:af_heart"]}, "mixed"),
    ({"text": "Hi", "voices": ["qwen:fr-serena", "clone:anna"]}, "mixed"),
])
def test_api_refuses(client, auth, body, message):
    r = client.post("/api/v1/audio/synthesize", json=body, headers=auth)
    assert r.status_code == 422 and message in r.text


# -- Fleet


def test_queues_and_offered_voices(monkeypatch):
    monkeypatch.setattr(get_settings(), "fleet", True)
    queue = lambda **p: fleet.queue_for(JobKind.audio_synthesize, p)  # noqa: E731
    assert queue(voice="qwen:fr-serena") == "tts.studio.qwen"
    assert queue(lines=[{"voice": "ming:fr-claire", "text": "a"}]) == "tts.studio.ming"
    assert queue(voice="fr_FR-siwis-medium") == queue(voice="kokoro:ff_siwis") == "tts"
    monkeypatch.setattr(fleet, "nodes", lambda: [{"name": "laptop", "queues": ["tts", "tts.studio.qwen"]}])
    found = voices.studio_voices()
    assert {v["engine"] for v in found} == {"qwen"} and found[0]["servers"] == ["laptop"]
    with pytest.raises(fleet.Unavailable, match="pack 'ming'"):
        fleet.check_job(JobKind.audio_synthesize, {"voice": "ming:fr-claire"})
    fleet.check_job(JobKind.audio_synthesize, {"voice": "qwen:fr-serena"})
    # Far slower than the others: never chosen for a language alone
    monkeypatch.setattr(voices, "piper_voices", lambda: [])
    assert voices.default_voice("ru") is None and voices.default_voice("fr").startswith("kokoro:")


@pytest.fixture
def node():
    spec = importlib.util.spec_from_file_location("jarvis_node_studio", ROOT / "fleet" / "jarvis_node.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_node_offers_the_packs_its_memory_holds(node, monkeypatch, tmp_path):
    assert node.STUDIO_PACKS == {p.name: p.memory_gb for p in studio.PACKS.values()}
    path = tmp_path / "node.json"

    def config(spec, **limits):
        path.write_text(json.dumps({"node": {"name": "n", "state_dir": str(tmp_path), **limits},
                                    "capabilities": {"studio": spec}}))
        return node.Config(path)

    monkeypatch.setattr(node, "memory_total", lambda: int(64e9))
    assert node.studio_packs(config(1), list(node.STUDIO_PACKS)) == (["pocket", "qwen", "voxcpm", "ming"], "")
    offer, note = node.studio_packs(config(1, memory_gb=8), list(node.STUDIO_PACKS))
    assert offer == ["pocket", "qwen"] and "voxcpm needs 12 GB" in note
    assert config({"packs": ["qwen"]}).capabilities["studio"]["packs"] == ["qwen"]
    with pytest.raises(ValueError, match="nothing"):
        config({"packs": ["nothing"]})


def test_node_gives_the_packs_their_own_environment(node, tmp_path):
    (tmp_path / "node.json").write_text(json.dumps({"node": {"name": "n", "state_dir": str(tmp_path)},
                                                    "capabilities": {"studio": 1, "tts": 1}}))
    config = node.Config(tmp_path / "node.json")
    backend, units = node.ProcessBackend(config), config.units()
    assert backend.venv_of(units["studio"]).name == "venv-studio" and backend.venv_of(units["tts"]).name == "venv"
    assert [p.name for p in backend._locks(units["studio"], {"path": ROOT})] == ["studio.lock"]
    assert backend.model_paths()["JARVIS_STUDIO_DIR"].endswith("studio")


def test_threads_back_after_pocket(monkeypatch):
    """Pocket TTS leaves the process on one thread."""
    torch = pytest.importorskip("torch")
    before = torch.get_num_threads()
    monkeypatch.setenv("OMP_NUM_THREADS", "3")
    try:
        seen = [studio._use_threads(pack) or torch.get_num_threads() for pack in ("pocket", "qwen", "pocket", "ming")]
    finally:
        torch.set_num_threads(before)
    assert seen == [1, 3, 1, 3]
