"""fleet/jarvis_node_gui.py: the desktop window's controller (no display needed)."""

import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def gui():
    spec = importlib.util.spec_from_file_location("jarvis_node_gui", ROOT / "fleet" / "jarvis_node_gui.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeOllama(BaseHTTPRequestHandler):
    models = {"qwen3:4b-instruct": 2_500_000_000}

    def log_message(self, *args):
        pass

    def reply(self, body: bytes, status: int = 200):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self) -> dict:
        return json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")

    def do_GET(self):
        if self.path == "/api/tags":
            self.reply(json.dumps({"models": [{"name": n, "size": s, "details": {"parameter_size": "4B"}}
                                              for n, s in self.models.items()]}).encode())
        else:
            self.reply(b"{}", 404)

    def do_POST(self):
        if self.path == "/api/pull":
            name = self.body()["model"]
            events = [{"status": "pulling manifest"}, {"status": "downloading", "total": 100, "completed": 50},
                      {"status": "downloading", "total": 100, "completed": 100}, {"status": "success"}]
            if name == "nope":
                events = [{"error": "pull model manifest: file does not exist"}]
            else:
                FakeOllama.models[name] = 100
            self.reply(b"".join(json.dumps(e).encode() + b"\n" for e in events))

    def do_DELETE(self):
        FakeOllama.models.pop(self.body()["model"], None)
        self.reply(b"")


@pytest.fixture
def ollama():
    server = HTTPServer(("127.0.0.1", 0), FakeOllama)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture
def state(tmp_path, ollama):
    state = tmp_path / "node"
    (state / "run").mkdir(parents=True)
    (state / "worker.env").write_text("JARVIS_REDIS_URL=redis://worker:pw@redis:6379/0\n")
    (state / "jarvis_node.toml").write_text(f"""
[node]
name = "laptop-test"
mode = "process"
repository = {json.dumps(str(ROOT))}
state_dir = {json.dumps(str(state))}
hub_env = {json.dumps(str(state / "worker.env"))}

[tunnel]
target = "tunnel@hub.example.lan"
key = {json.dumps(str(state / "tunnel_key"))}
redis_port = 1
postgres_port = 2

[engines]
ollama_url = "{ollama}"
comfyui_url = "http://127.0.0.1:1"

[capabilities]
llm = {{ max = 2, models = ["qwen3:4b-instruct"], always_on = true }}
tts = 1
""")
    return state


def test_status_offline(gui, state):
    s = gui.Controller(str(state)).status()
    assert s["configured"] and s["name"] == "laptop-test"
    assert s["agent_pid"] is None
    assert s["tunnel"] == "down"
    assert s["redis"].startswith("unreachable")


def test_status_not_set_up(gui, tmp_path):
    s = gui.Controller(str(tmp_path / "none")).status()
    assert not s["configured"] and "install --join" in s["error"]


def test_save_keeps_backup_and_validates(gui, state):
    c = gui.Controller(str(state))
    raw = c.raw_config()
    raw["capabilities"]["llm"]["models"] = ["qwen3:4b-instruct", "qwen3:14b"]
    raw["capabilities"]["stt"] = {"max": 1}
    c.save_raw_config(raw)
    assert (state / "jarvis_node.toml.bak").exists()
    config = c.config()
    assert config.capabilities["llm"]["models"] == ["qwen3:4b-instruct", "qwen3:14b"]
    assert config.capabilities["llm"]["always_on"] is True
    assert "stt" in config.capabilities and config.tunnel["target"] == "tunnel@hub.example.lan"

    before = (state / "jarvis_node.toml").read_text()
    raw["capabilities"] = {"bogus": 1}
    with pytest.raises(ValueError):
        c.save_raw_config(raw)
    assert (state / "jarvis_node.toml").read_text() == before


def test_join_command_keeps_capabilities(gui, state):
    c = gui.Controller(str(state))
    cmd = c.join_command(state / "code.txt", c.raw_config())
    assert cmd[1].endswith("jarvis_node.py") and cmd[2] == "join"
    assert cmd[cmd.index("--llm") + 1] == "qwen3:4b-instruct"
    assert cmd[cmd.index("--llm-max") + 1] == "2"
    assert "--tts" in cmd and "--stt" not in cmd
    assert cmd[cmd.index("--state-dir") + 1] == str(state)


def test_ollama_models(gui, state):
    c = gui.Controller(str(state))
    assert [m["name"] for m in c.ollama_list()] == sorted(FakeOllama.models)
    seen = []
    c.ollama_pull("qwen3:1.7b", seen.append)
    assert seen[0] == "pulling manifest" and "50%" in seen[1] and seen[-1] == "success"
    assert "qwen3:1.7b" in [m["name"] for m in c.ollama_list()]
    with pytest.raises(RuntimeError):
        c.ollama_pull("nope", seen.append)
    c.ollama_delete("qwen3:1.7b")
    assert "qwen3:1.7b" not in [m["name"] for m in c.ollama_list()]


def test_templates_without_comfyui(gui, state):
    templates = gui.Controller(str(state)).templates()
    assert {"txt2img_sd15", "qwen21"} <= {t["name"] for t in templates}
    assert all(t["runnable"] is None for t in templates)


def test_platform_commands(gui, state):
    c = gui.Controller(str(state))
    connect, leave = c.connect_command(), c.disconnect_command()
    script = "fleet-worker.ps1" if gui.WINDOWS else "fleet-worker.sh"
    assert connect[-2].endswith(script) and connect[-1] == "start"
    assert leave[-1] == "leave"


def fake_voice(name, language, country, size=60_000_000):
    locale, speaker, quality = name.split("-")
    family = locale.split("_")[0]
    base = f"{family}/{locale}/{speaker}/{quality}/{name}"
    return {"key": name, "quality": quality,
            "language": {"code": locale, "name_english": language, "country_english": country},
            "files": {f"{base}.onnx": {"size_bytes": size}, f"{base}.onnx.json": {"size_bytes": 5000}}}


@pytest.fixture
def voices(gui, state, tmp_path, monkeypatch):
    """A repository with a voices lock, a voices folder, and no network (voices.json from the cache)."""
    root = tmp_path / "repo"
    (root / "requirements").mkdir(parents=True)
    (root / "requirements" / "piper-voices.lock").write_text(
        "# voice  sha256(.onnx)  sha256(.onnx.json)\n"
        "de_DE-thorsten-high a b\n"
        "en_GB-alan-medium a b\n"
        "en_US-amy-low a b\n"
        "en_US-lessac-high a b\n"
        "fr_FR-gilles-low a b\n"
        "fr_FR-siwis-medium a b\n"
        "fr_FR-mls_1840-x_low a b\n")
    (root / "versions.env").write_text("PIPER_VOICES_REVISION=abc123\n")
    monkeypatch.setattr(gui, "ROOT", root)

    def offline(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(gui.urllib.request, "urlopen", offline)
    c = gui.Controller(str(state))
    folder = tmp_path / "models" / "piper"
    folder.mkdir(parents=True)
    (folder / "fr_FR-siwis-medium.onnx").write_bytes(b"")
    (folder / "it_IT-paola-medium.onnx").write_bytes(b"")  # installed, not in the lock
    monkeypatch.setattr(c, "voices_dir", lambda: folder)
    return c


def test_voice_catalog_pinned_only(gui, voices):
    """No voices.json (offline, no cache): the pinned voices and the installed ones."""
    catalog = voices.voice_catalog()
    assert [v["name"] for v in catalog] == [
        "fr_FR-siwis-medium", "fr_FR-gilles-low", "fr_FR-mls_1840-x_low",
        "en_US-lessac-high", "en_US-amy-low", "en_GB-alan-medium",
        "de_DE-thorsten-high", "it_IT-paola-medium"]
    assert {v["name"] for v in catalog if v["installed"]} == {"fr_FR-siwis-medium", "it_IT-paola-medium"}
    assert all(v["pinned"] for v in catalog if v["name"] != "it_IT-paola-medium")
    assert catalog[0]["language"] == "fr_FR" and catalog[0]["quality"] == "medium"
    (gui.ROOT / "requirements" / "piper-voices.lock").unlink()
    assert [v["name"] for v in voices.voice_catalog()] == ["fr_FR-siwis-medium", "it_IT-paola-medium"]


def test_voice_catalog_from_index(voices):
    """voices.json (here from the cache): every language, by readable name after fr/en."""
    index = {v["key"]: v for v in (
        fake_voice("fr_FR-siwis-medium", "French", "France"),
        fake_voice("fr_FR-tom-medium", "French", "France"),
        fake_voice("en_US-lessac-high", "English", "United States"),
        fake_voice("pt_PT-tug\u00e3o-medium", "Portuguese", "Portugal"),
        fake_voice("de_DE-thorsten-high", "German", "Germany"),
        fake_voice("ca_ES-upc_ona-x_low", "Catalan", "Spain"),
        fake_voice("it_IT-paola-medium", "Italian", "Italy"),
        {**fake_voice("fr_FR-upmc-medium", "French", "France"), "speaker_id_map": {"pierre": 1, "jessica": 0}})}
    (voices.state_dir / "voices.json").write_text(json.dumps(index), encoding="utf-8")
    catalog = voices.voice_catalog()
    names = [v["name"] for v in catalog]
    assert names[:5] == ["fr_FR-siwis-medium", "fr_FR-tom-medium", "fr_FR-upmc-medium", "fr_FR-gilles-low",
                         "fr_FR-mls_1840-x_low"]
    upmc = next(v for v in catalog if v["name"] == "fr_FR-upmc-medium")
    assert list(upmc["speakers"].items()) == [("jessica", 0), ("pierre", 1)]  # by id
    assert next(v for v in catalog if v["name"] == "fr_FR-tom-medium")["speakers"] == {}
    langs = voices.voice_languages(catalog)
    assert [code for code, _, _ in langs] == ["fr_FR", "en_US", "en_GB", "ca_ES", "de_DE", "it_IT", "pt_PT"]
    assert langs[0] == ("fr_FR", "French (France)", 5)
    pt = next(v for v in catalog if v["language"] == "pt_PT")
    assert pt["language_name"] == "Portuguese (Portugal)" and pt["size"] == 60_000_000 and not pt["pinned"]
    # gilles is pinned but missing from this index: its language's name from the others
    assert next(v for v in catalog if v["name"] == "fr_FR-gilles-low")["language_name"] == "French (France)"


def test_voice_sample_urls(voices):
    urls = voices.voice_sample_urls("pt_PT-tug\u00e3o-medium")
    assert urls == [
        "https://huggingface.co/rhasspy/piper-voices/resolve/abc123/pt/pt_PT/tug%C3%A3o/medium/samples/speaker_0.mp3",
        "https://rhasspy.github.io/piper-samples/samples/pt/pt_PT/tug%C3%A3o/medium/speaker_0.mp3"]
    assert voices.voice_sample_urls("not a voice") == []
    with pytest.raises(RuntimeError):
        voices.voice_sample("fr_FR-siwis-medium")  # offline, nothing cached
    cached = voices.state_dir / "voice-samples" / "fr_FR-siwis-medium.mp3"
    cached.parent.mkdir()
    cached.write_bytes(b"ID3")
    assert voices.voice_sample("fr_FR-siwis-medium") == cached


def test_voice_download_goes_to_agent_models(gui, state):
    c = gui.Controller(str(state))
    assert c.voices_dir() == c.config().models_dir / "piper"
    cmd = c.download_script("voice", "fr_FR-tom-medium")
    assert cmd[-2:] == ["fr_FR-tom-medium", str(c.voices_dir())]


def test_speaker_samples_and_offered_speakers_saved(gui, state, voices):
    assert voices.voice_sample_urls("fr_FR-mls-medium", 5)[0].endswith("/fr/fr_FR/mls/medium/samples/speaker_5.mp3")
    cached = voices.state_dir / "voice-samples" / "fr_FR-mls-medium_speaker5.mp3"
    cached.parent.mkdir(exist_ok=True)
    cached.write_bytes(b"ID3")
    assert voices.voice_sample("fr_FR-mls-medium", 5) == cached
    # what the Speakers window saves: the agent's own Config reads it back
    c = gui.Controller(str(state))
    raw = c.raw_config()
    raw["capabilities"]["tts"] = {"max": 1, "voices": {"fr_FR-mls-medium": ["1840", "3698"], "x.y-z": "all"}}
    c.save_raw_config(raw)
    assert c.config().capabilities["tts"]["voices"]["fr_FR-mls-medium"] == ["1840", "3698"]


def test_clone_voices_added_checked_and_deleted(gui, state, tmp_path):
    import io
    import wave

    def clip(seconds):
        out = io.BytesIO()
        with wave.open(out, "wb") as w:
            w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000)
            w.writeframes(b"\0\0" * int(16000 * seconds))
        return out.getvalue()

    c = gui.Controller(str(state))
    assert c.clone_dir() == c.config().models_dir / "chatterbox-voices"
    folder = tmp_path / "chatterbox-voices"
    c.clone_dir = lambda: folder
    good, short = tmp_path / "good.wav", tmp_path / "short.wav"
    good.write_bytes(clip(6))
    short.write_bytes(clip(1))
    c.add_clone_voice(good, "marie", "fr")
    with pytest.raises(ValueError, match="1.0 s"):
        c.add_clone_voice(short, "paul", None)
    with pytest.raises(ValueError, match="Name"):
        c.add_clone_voice(good, "../x", None)
    (tmp_path / "song.mp3").write_bytes(b"ID3")
    with pytest.raises(ValueError, match="WAV"):
        c.add_clone_voice(tmp_path / "song.mp3", "song", None)
    voices = c.clone_voices()
    assert [(v["name"], v["language"], round(v["seconds"])) for v in voices] == [("marie", "fr", 6)]
    c.delete_clone_voice("marie")
    assert c.clone_voices() == [] and not list(folder.iterdir())
