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


def test_voice_catalog_order_and_installed(gui, state, tmp_path, monkeypatch):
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
    monkeypatch.setattr(gui, "ROOT", root)
    c = gui.Controller(str(state))
    voices = tmp_path / "models" / "piper"
    voices.mkdir(parents=True)
    (voices / "fr_FR-siwis-medium.onnx").write_bytes(b"")
    (voices / "it_IT-paola-medium.onnx").write_bytes(b"")  # installed, not in the lock
    monkeypatch.setattr(c, "voices_dir", lambda: voices)
    catalog = c.voice_catalog()
    assert [v["name"] for v in catalog] == [
        "fr_FR-siwis-medium", "fr_FR-gilles-low", "fr_FR-mls_1840-x_low",
        "en_US-lessac-high", "en_US-amy-low", "en_GB-alan-medium",
        "de_DE-thorsten-high", "it_IT-paola-medium"]
    assert {v["name"] for v in catalog if v["installed"]} == {"fr_FR-siwis-medium", "it_IT-paola-medium"}
    assert catalog[0]["language"] == "fr_FR" and catalog[0]["quality"] == "medium"
    # No lock: only what is installed here
    (root / "requirements" / "piper-voices.lock").unlink()
    assert [v["name"] for v in c.voice_catalog()] == ["fr_FR-siwis-medium", "it_IT-paola-medium"]


def test_voice_download_goes_to_agent_models(gui, state):
    c = gui.Controller(str(state))
    assert c.voices_dir() == c.config().models_dir / "piper"
    cmd = c.download_script("voice", "fr_FR-tom-medium")
    assert cmd[-2:] == ["fr_FR-tom-medium", str(c.voices_dir())]
