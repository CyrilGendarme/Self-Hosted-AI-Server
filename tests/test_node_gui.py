"""fleet/jarvis_node_gui.py: the desktop window's controller (no display needed)."""

import importlib.util
import base64
import json
import re
import subprocess
import sys
import time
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


def test_scripts_manage_this_windows_state_dir(gui, state, tmp_path):
    """Connect, Disconnect and downloads act on the --state-dir the window was opened with."""
    c = gui.Controller(str(state))
    assert c.script_env()["JARVIS_NODE_STATE"] == str(state)
    assert set(c.script_env()) <= {"JARVIS_NODE_STATE", "SUDO_ASKPASS"}  # sudo's password: a window
    out = []
    code = gui.run_streaming([sys.executable, "-c", "import os; print(os.environ['JARVIS_NODE_STATE'])"],
                             out.append, c.script_env())
    assert code == 0 and out == [str(state)]


def test_paths_follow_the_nodes_repository(gui, state, tmp_path):
    """A window started from another checkout manages the node's own clone: its engines, pins, scripts."""
    clone = tmp_path / "clone"
    (clone / "scripts").mkdir(parents=True)
    (clone / "engines" / "ComfyUI").mkdir(parents=True)
    config = state / "jarvis_node.toml"
    config.write_text(config.read_text().replace(f'repository = {json.dumps(str(ROOT))}',
                                                 f'repository = {json.dumps(str(clone))}'))
    c = gui.Controller(str(state))
    assert c.repository() == clone
    assert c.comfy_installed()
    assert c.connect_command()[1] == str(clone / "scripts" / "fleet-worker.sh") or gui.WINDOWS
    assert str(clone / "scripts") in " ".join(c.download_script("comfy", "sd15"))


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
    monkeypatch.setattr(c, "repository", lambda: root)  # the node's clone: its pins and voices lock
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


def test_weak_voices_are_not_proposed(gui, voices):
    """Low quality ones and those of piper-voices-weak.txt: left out, but for a language's only ones."""
    (gui.ROOT / "requirements" / "piper-voices-weak.txt").write_text("# voice  why\nfr_FR-mls-medium  noisy\n")
    index = {v["key"]: v for v in (
        fake_voice("fr_FR-mls-medium", "French", "France"),
        fake_voice("fr_FR-tom-medium", "French", "France"),
        fake_voice("kk_KZ-iseke-x_low", "Kazakh", "Kazakhstan"),
        fake_voice("kk_KZ-raya-low", "Kazakh", "Kazakhstan"))}
    (voices.state_dir / "voices.json").write_text(json.dumps(index), encoding="utf-8")
    (voices.voices_dir() / "fr_FR-gilles-low.onnx").write_bytes(b"")
    catalog = voices.voice_catalog()
    assert {v["name"] for v in catalog if v["weak"]} == {
        "fr_FR-mls-medium", "fr_FR-gilles-low", "fr_FR-mls_1840-x_low", "en_US-amy-low",
        "kk_KZ-iseke-x_low", "kk_KZ-raya-low"}
    assert next(v for v in catalog if v["name"] == "fr_FR-gilles-low")["installed"]  # weak, still listed as here
    assert [v["name"] for v in voices.proposed_voices(catalog)] == [
        "fr_FR-tom-medium", "en_US-lessac-high", "en_GB-alan-medium", "de_DE-thorsten-high", "kk_KZ-raya-low"]


def test_voices_without_commercial_use_are_never_proposed(gui, voices):
    """Not even as a language's only voice; one already on this machine is still listed as here."""
    (gui.ROOT / "jarvis").mkdir()
    (gui.ROOT / "jarvis" / "piper-voices-not-offered.txt").write_text(
        "# why\nen_US-lessac-high\nen_GB-alan-medium\nit_IT-paola-medium\n")
    catalog = voices.voice_catalog()
    assert {v["name"] for v in catalog if not v["offered"]} == {
        "en_US-lessac-high", "en_GB-alan-medium", "it_IT-paola-medium"}
    assert next(v for v in catalog if v["name"] == "it_IT-paola-medium")["installed"]
    assert [v["name"] for v in voices.proposed_voices(catalog)] == ["en_US-amy-low", "de_DE-thorsten-high"]


def test_every_language_keeps_a_voice(gui):
    """The list shipped with the repository: names of the pinned voices, or of other languages."""
    names = [line.split()[0] for line in (ROOT / "requirements" / "piper-voices-weak.txt").read_text().splitlines()
             if line.strip() and not line.startswith("#")]
    assert len(names) == len(set(names)) and all(gui.VOICE_NAME.match(n) for n in names)
    assert not {"en_US-kristin-medium", "en_US-ljspeech-high", "fr_FR-siwis-medium", "fr_FR-tom-medium"} & set(names)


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


def test_agent_started_by_its_service_not_cron(gui, state, tmp_path, monkeypatch):
    """scripts/fleet-worker.sh limit-cpu: systemd runs the agent in jarvis.slice; an old cron entry's
    ensure must not start a second one outside the CPU ceiling."""
    jn = gui.jn
    config = state / "jarvis_node.toml"
    unit = tmp_path / "jarvis-node.service"
    monkeypatch.setattr(jn, "NODE_UNIT", unit)
    assert not jn.node_service_for(config)
    unit.write_text(f"[Service]\nExecStart=/usr/bin/python3 /x/fleet/jarvis_node.py run -c {config}\n")
    assert jn.node_service_for(config) != jn.WINDOWS
    assert not jn.node_service_for(tmp_path / "other" / "jarvis_node.toml")

    def started(*args, **kwargs):
        raise AssertionError("ensure started an agent")

    monkeypatch.setattr(jn, "start_detached", started)
    if not jn.WINDOWS:
        assert jn.command_ensure(jn.Config(config), config) == 0


def test_window_downloads_are_capped(gui, state):
    c = gui.Controller(str(state))
    cmd = c.download_script("comfy", "sd15")
    if gui.WINDOWS:
        return
    prefix = c.capped()
    assert cmd[:len(prefix)] == prefix and cmd[len(prefix)] == "bash"
    if gui.shutil.which("nice"):
        assert ["nice", "-n", "19"] == prefix[prefix.index("nice"):prefix.index("nice") + 3]


def celery_message(task, args):
    """A message as Celery 5 leaves it in a Redis queue (protocol 2, base64 body)."""
    body = base64.b64encode(json.dumps([args, {"grants": {"k": "signed"}}, {}]).encode()).decode()
    return json.dumps({"body": body, "content-encoding": "utf-8", "content-type": "application/json",
                       "headers": {"task": task, "id": "celery-id", "argsrepr": repr(tuple(args))},
                       "properties": {"body_encoding": "base64", "delivery_tag": "x"}})


def test_jobs_page_reads_the_hubs_queues(gui, state, monkeypatch):
    now = time.time()
    node = {"queues": ["llm.qwen3_4b-instruct", "tts"],
            "units": {"llm": {"jobs": ["run-1"]}, "tts": {"jobs": []}}}
    data = {gui.jn.NODE_KEY.format(name="laptop-test"): json.dumps(node),
            gui.JOB_KEY.format(id="run-1"): json.dumps({"kind": "chat", "queue": "llm.qwen3_4b-instruct",
                                                         "started": now - 90, "progress": 0.25,
                                                         "node": "laptop-test-llm-1"}),
            gui.JOB_KEY.format(id="wait-old"): json.dumps({"kind": "audio_synthesize", "queue": "tts",
                                                            "submitted": now - 600})}
    # LPUSH order: the newest first, the oldest last
    lists = {"llm.qwen3_4b-instruct": [celery_message("jarvis.run_job", ["wait-new", "lease-secret"])],
             "tts": [celery_message("jarvis.run_job", ["wait-old", "lease-secret"]),
                     celery_message("other.task", ["x"])]}

    class FakeRedis:
        def call(self, cmd, *args):
            if cmd == "GET":
                return data.get(args[0])
            if cmd == "LLEN":
                return len(lists.get(args[0], []))
            if cmd == "LRANGE":
                return lists.get(args[0], [])
            if cmd == "MGET":
                return [data.get(k) for k in args]
            if cmd == "SCAN":
                assert args[2] == "jarvis:fleet:busy:*@laptop-test"
                return ["0", ["jarvis:fleet:busy:tts-ab12@laptop-test"]]
            if cmd == "ZRANGE":   # one job beating, one whose heartbeats stopped
                return ["beat-1", str(now + 60), "gone-1", str(now - 5)]
            raise AssertionError(cmd)

        def close(self):
            pass

    c = gui.Controller(str(state))
    monkeypatch.setattr(c, "redis", lambda config: FakeRedis())
    jobs = c.jobs()
    assert jobs["online"] and [j["id"] for j in jobs["running"]] == ["run-1", "beat-1"]
    assert jobs["running"][1]["capability"] == "tts" and jobs["running"][1]["node"] == "tts-ab12@laptop-test"
    assert jobs["running"][0]["progress"] == 0.25 and jobs["running"][0]["capability"] == "llm"
    assert [j["id"] for j in jobs["waiting"]] == ["wait-old", "wait-new"]   # known times first, oldest first
    assert jobs["waiting"][0]["position"] == 2 and jobs["waiting"][1]["card"] is False
    assert "lease-secret" not in json.dumps(jobs) and "signed" not in json.dumps(jobs)
    assert gui.describe_queue("llm.qwen3_14b") == "chat with qwen3_14b"
    assert gui.describe_queue("tts.clone.anna") == "cloned voice anna"
    assert gui.describe_queue("comfy.wan22_5b") == "ComfyUI wan22_5b"
    assert gui.ago(now - 3725, now) == "1 h 02" and gui.ago(None) == ""


def test_short_jobs_seen_from_the_worker_log(gui, state, monkeypatch):
    """A hub that marks a job busy at its first heartbeat (20 s in) never shows a short one: the worker log
    does, from its first second. A task open too long ago without a hub record is not shown (a dead worker)."""
    now = time.time()
    stamp = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))  # noqa: E731
    logs = state / "logs"
    logs.mkdir(exist_ok=True)
    (logs / "llm.log").write_text(
        f"[{stamp(now - 50)},000: INFO/MainProcess] Task jarvis.run_job[long] received\n"
        f"[{stamp(now - 3)},000: INFO/MainProcess] Task jarvis.run_job[fresh] received\n")
    (logs / "tts.log").write_text(f"[{stamp(now - 900)},000: INFO/MainProcess] Task jarvis.run_job[dead] received\n")
    node = {"queues": ["llm.qwen3_4b-instruct", "tts"], "units": {"llm": {}, "tts": {}}}

    class FakeRedis:
        def call(self, cmd, *args):
            if cmd == "GET":
                return json.dumps(node) if args[0] == gui.jn.NODE_KEY.format(name="laptop-test") else None
            if cmd == "SCAN":
                return ["0", ["jarvis:fleet:busy:llm-ab12@laptop-test"]]
            if cmd == "ZRANGE":   # the long job: the hub knows it since its first heartbeat
                return ["job-long", str(now + 60)]
            if cmd in ("LLEN", "LRANGE"):
                return 0 if cmd == "LLEN" else []
            if cmd == "MGET":
                return [None for _ in args]
            raise AssertionError(cmd)

        def close(self):
            pass

    c = gui.Controller(str(state))
    monkeypatch.setattr(c, "redis", lambda config: FakeRedis())
    running = c.jobs()["running"]
    assert [j["id"] for j in running] == ["job-long", "fresh"]
    assert abs(running[0]["started"] - (now - 50)) < 2 and running[0]["started_from"] == "worker log"
    assert running[1]["from_log"] and running[1]["capability"] == "llm" and not running[1]["card"]


def test_start_times_from_the_worker_log(gui, tmp_path):
    """Hubs that publish no job cards: a running job's start is its open task in the worker's log."""
    log = tmp_path / "llm.log"
    log.write_text(
        "[2026-12-23 09:00:00,001: INFO/MainProcess] Task jarvis.run_job[old] received\n"
        "[2026-12-23 09:10:00,000: INFO/MainProcess] llm-ab12@laptop ready.\n"   # restarted: 'old' is gone
        "[2026-12-23 09:51:37,059: INFO/MainProcess] Task jarvis.run_job[a] received\n"
        "[2026-12-23 09:52:31,039: INFO/ForkPoolWorker-1] Task jarvis.run_job[a] succeeded in 53.9s: 'succeeded'\n"
        "[2026-12-23 09:52:32,417: INFO/MainProcess] Task jarvis.run_job[b] received\n"
        "[2026-12-23 09:52:40,000: ERROR/ForkPoolWorker-1] Task jarvis.run_job[c] raised unexpected: X\n")
    assert gui.open_tasks(log) == [time.mktime(time.strptime("2026-12-23 09:52:32", "%Y-%m-%d %H:%M:%S"))]
    assert gui.open_tasks(tmp_path / "missing.log") == []
    now = time.mktime(time.strptime("2026-12-23 09:54:00", "%Y-%m-%d %H:%M:%S"))
    assert gui.clock(now - 88, now) == "09:52:32 (1 min)"
    assert gui.clock(now - 11 * 3600, now) == "22/12 22:54 (11 h 00)" and gui.clock(None) == ""


@pytest.mark.skipif(sys.platform == "win32", reason="bash script")
def test_pack_files_match_the_downloader(gui):
    out = subprocess.run(["bash", str(ROOT / "scripts" / "download-comfy-models.sh"), "--list"],
                         capture_output=True, text=True, check=True).stdout
    listed = {}
    for line in out.splitlines():
        pack, path = line.split(" ", 1)
        listed.setdefault(pack, []).append(path)
    versions = gui.jn.read_env_file(ROOT / "versions.env")
    assert set(listed) == set(gui.COMFY_PACKS)
    assert {p: gui.pack_files(p, versions) for p in listed} == listed


def test_remove_pack_keeps_shared_files(gui, state, tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_ENGINES_DIR", str(tmp_path / "engines"))
    c = gui.Controller(str(state))
    models = c.comfy_models_dir()
    versions = c.pins()
    for pack in ("wan22", "wan22_14b"):
        for f in gui.pack_files(pack, versions):
            (models / f).parent.mkdir(parents=True, exist_ok=True)
            (models / f).write_bytes(b"x" * 10)
    packs = {p["name"]: p for p in c.comfy_packs()}
    # both complete: the shared encoder is neither's own (removing either keeps it)
    assert packs["wan22"]["installed"] is True and packs["wan22_14b"]["size"] == 50 and packs["sd15"]["installed"] is False
    assert packs["wan22"]["size"] == 20 and packs["wan22_14b"]["shared"] == packs["wan22"]["shared"] != []
    te = "text_encoders/" + versions["WAN22_TE_FILE"].rsplit("/", 1)[-1]
    result = c.remove_pack("wan22_14b")
    assert result["kept"] == {te: ["wan22"]} and len(result["removed"]) == 5 and result["freed"] == 50
    assert (models / te).is_file()
    packs = {p["name"]: p for p in c.comfy_packs()}
    # only the shared file is left of the 14B: not here, nothing to free; the 5B owns it now
    assert packs["wan22_14b"]["installed"] is False and packs["wan22_14b"]["size"] == 0
    assert packs["wan22"]["installed"] is True and packs["wan22"]["size"] == 30
    assert c.remove_pack("wan22_14b")["removed"] == []
    result = c.remove_pack("wan22")   # the 14B is gone: its encoder goes now
    assert te in result["removed"] and not (models / te).exists()
    with pytest.raises(ValueError):
        c.remove_pack("nope")


def test_remove_voice_and_its_speakers(gui, state, tmp_path, monkeypatch):
    c = gui.Controller(str(state))
    folder = tmp_path / "piper"
    folder.mkdir()
    monkeypatch.setattr(c, "voices_dir", lambda: folder)
    for name in ("fr_FR-mls-medium", "fr_FR-siwis-medium"):
        (folder / f"{name}.onnx").write_bytes(b"x" * 100)
        (folder / f"{name}.onnx.json").write_bytes(b"{}")
    raw = c.raw_config()
    raw["capabilities"]["tts"] = {"max": 1, "voices": {"fr_FR-mls-medium": ["a", "b"]}}
    c.save_raw_config(raw)
    assert c.remove_voice("fr_FR-mls-medium") == 102
    assert c.voices() == ["fr_FR-siwis-medium"]
    assert "voices" not in c.raw_config()["capabilities"]["tts"]
    with pytest.raises(ValueError):
        c.remove_voice("../../etc/passwd")


def test_whisper_models_listed_and_removed(gui, state, tmp_path, monkeypatch):
    """A Hugging Face cache: snapshot links to the model's blobs and to the shared (Xet) store; removing a
    model frees what no other model uses."""
    c = gui.Controller(str(state))
    folder = tmp_path / "whisper"
    monkeypatch.setattr(c, "whisper_dir", lambda: folder)

    def model(repo, files):
        snap = folder / repo / "snapshots" / "abc"
        snap.mkdir(parents=True)
        for name, (blob, size) in files.items():
            target = folder / blob
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                target.write_bytes(b"x" * size)
            (snap / name).symlink_to(target)

    model("models--Systran--faster-whisper-small", {"model.bin": ("blobs/42/big", 1000),
                                                     "config.json": ("blobs/shared", 10)})
    model("models--Systran--faster-whisper-tiny", {"model.bin": ("blobs/43/little", 100),
                                                    "config.json": ("blobs/shared", 10)})
    (folder / "blobs/42/big.refs").write_text("x")
    (folder / ".locks/models--Systran--faster-whisper-small").mkdir(parents=True)
    assert [(m["name"], m["size"]) for m in c.whisper_models()] == [("small", 1010), ("tiny", 110)]
    assert c.remove_whisper("small") == 1000          # the shared file stays for tiny
    assert not (folder / "blobs/42/big").exists() and not (folder / "blobs/42/big.refs").exists()
    assert (folder / "blobs/shared").exists() and not (folder / ".locks/models--Systran--faster-whisper-small").exists()
    assert [m["name"] for m in c.whisper_models()] == ["tiny"]
    with pytest.raises(ValueError):
        c.remove_whisper("../etc")
    assert c.whisper_settings()["model"] == "small"  # no hub setting: faster-whisper's default here
    assert [gui.whisper_level(n) for n in ("tiny", "base.en", "small", "medium", "large-v3", "turbo", "x")] == \
        ["weak", "weak", "medium", "medium", "strong", "strong", ""]
    assert gui.whisper_name("models--org--my-model") == "org/my-model"
    assert gui.whisper_name("models--mobiuslabsgmbh--faster-whisper-large-v3-turbo") == "turbo"
    with pytest.raises(RuntimeError):  # no node Python yet: the first job downloads it
        c.whisper_download_command("small")
    python = c.state_dir / "venv" / ("Scripts/python.exe" if gui.WINDOWS else "bin/python")
    python.parent.mkdir(parents=True)
    python.write_text("")
    command = c.whisper_download_command("medium")
    assert str(python) in command and command[-3:] == ["medium", str(folder), ""]
    assert c.whisper_download_command("small")[-1] == c.pins().get("WHISPER_SMALL_REVISION", "")
    with pytest.raises(ValueError):
        c.whisper_download_command("x; rm -rf /")
    assert {level for _, _, level, _, _ in gui.WHISPER_CATALOG} <= set(gui.LEVELS)


def test_levels(gui):
    assert [gui.chat_level(s) for s in ("4.0B", "7.5B", "15B", "25.2B", "600M", "")] == \
        ["weak", "medium", "medium", "strong", "weak", ""]
    assert set(gui.PACK_LEVEL) == set(gui.COMFY_PACKS) and set(gui.PACK_LEVEL.values()) <= set(gui.LEVELS)
    assert set(gui.VOICE_LEVEL) == set(gui.VOICE_QUALITIES)
    assert sorted(["weak", "", "strong", "medium"], key=gui.level_order) == ["strong", "medium", "weak", ""]



def test_chat_catalog(gui):
    names = [m[0] for m in gui.CHAT_CATALOG]
    assert len(names) == len(set(names)) and "qwen3:4b-instruct" in names
    for name, level, gb, what in gui.CHAT_CATALOG:
        assert level in gui.LEVELS and gb > 0 and what
        size = re.search(r":(\d+(?:\.\d+)?)b", name)   # the size in the tag, when it says
        if size:
            assert gui.chat_level(size.group(1) + "B") == level, name


# -- The standalone app (packaging/build_node_app.py): first-run setup, password window, Python stand-in


def test_first_run_setup_commands(gui, tmp_path, monkeypatch):
    c = gui.Controller(str(tmp_path / "fresh"))
    assert c.config_path() is None and c.setup_repository() == gui.ROOT  # from source: this checkout
    code = tmp_path / "code.txt"
    command = c.install_command(code, {"llm": True, "stt": True, "tts": False})
    if gui.WINDOWS:
        assert command[-6:] == ["-JoinFile", str(code), "-Yes", "-Llm", "default", "-Stt"]
    else:
        assert command[:2] == ["bash", str(gui.ROOT / "scripts" / "fleet-worker.sh")]
        assert command[2:] == ["install", "--join-file", str(code), "--yes", "--llm", "default", "--stt"]
        help_text = (gui.ROOT / "scripts" / "fleet-worker.sh").read_text()
        assert all(flag in help_text for flag in ("--join-file", "--yes", "--images", "--tts", "--stt"))
    with pytest.raises(ValueError):
        c.install_command(code, {})
    monkeypatch.setattr(gui, "FROZEN", True)  # the app: its own clone in the agent's folder
    assert c.setup_repository() == tmp_path / "fresh" / "repository"
    monkeypatch.setattr(c, "git", lambda: "/usr/bin/git")
    assert c.clone_command() == ["/usr/bin/git", "clone", "--filter=blob:none", gui.REPOSITORY_URL,
                                 str(tmp_path / "fresh" / "repository")]
    (tmp_path / "fresh" / "repository" / ".git").mkdir(parents=True)
    assert c.clone_command()[-2:] == ["pull", "--ff-only"]
    monkeypatch.setattr(c, "git", lambda: None)
    with pytest.raises(RuntimeError):
        c.clone_command()
    assert c.git_install_command() if gui.WINDOWS or any(
        gui.shutil.which(t) for t in ("apt-get", "dnf", "pacman", "zypper")) else True


@pytest.mark.skipif(sys.platform == "win32", reason="sudo and SUDO_ASKPASS: Linux")
def test_askpass_wrapper(gui, tmp_path, monkeypatch):
    c = gui.Controller(str(tmp_path / "node"))
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    assert c.askpass_env() == {}  # no desktop: nothing to show a window on
    monkeypatch.setenv("DISPLAY", ":0")
    env = c.script_env()
    wrapper = Path(env["SUDO_ASKPASS"])
    assert env["JARVIS_NODE_STATE"] == str(tmp_path / "node") and wrapper.stat().st_mode & 0o777 == 0o700
    text = wrapper.read_text()
    assert text.startswith("#!/bin/sh\nexec ") and text.rstrip().endswith('--askpass "$@"')
    assert "jarvis_node_gui.py" in text  # from source: python and this file


def test_app_runs_python_code_and_files(gui, tmp_path, capsys):
    """sys.executable is the app: the agent's own `sys.executable -c ...` and `sys.executable agent.py` work."""
    saved = sys.argv
    try:
        assert gui.run_like_python(["-c", "import sys; print('code', sys.argv[1:])", "a"]) == 0
        script = tmp_path / "tool.py"
        script.write_text("import sys\nprint('file', sys.argv[1:])\nsys.exit(3)\n")
        assert gui.run_like_python([str(script), "x"]) == 3
        assert gui.run_like_python(["--state-dir", "x"]) is None  # the window's own options: not for Python
    finally:
        sys.argv = saved
    assert capsys.readouterr().out.splitlines() == ["code ['a']", "file ['x']"]


def test_node_app_packaging_files():
    build = (ROOT / "packaging" / "build_node_app.py").read_text()
    iss = (ROOT / "packaging" / "windows" / "jarvis-fleet-node.iss").read_text()
    workflow = (ROOT / ".github" / "workflows" / "node-app.yml").read_text()
    name = re.search(r'^NAME = "(.+)"', build, re.M).group(1)
    assert f"dist\\{name}\\*" in iss and f"{name}.exe" in iss and "PrivilegesRequired=lowest" in iss
    assert "node-v*" in workflow and "packaging/build_node_app.py" in workflow and "jarvis-fleet-node.iss" in workflow


def test_every_pack_and_template_has_a_page(gui):
    """Images, Video, Music: each pack and template on one page; the crossovers name real packs and pages."""
    for name in gui.COMFY_PACKS:
        assert any(name in packs for *_, packs, _ in gui.COMFY_PAGES.values()), name
    pages = {path.stem: gui.comfy_page(path.stem, "template") for path in (ROOT / "jarvis" / "workflows").glob("*.json")}
    assert pages["txt2img_sd15"] == pages["qwen21_edit"] == "images"
    assert pages["wan22_5b"] == pages["wan22_14b_i2v"] == pages["animatediff_txt2vid"] == "video"
    assert pages["ace15_music"] == "music"
    for (pack, page) in gui.PACK_CROSSOVER:
        assert pack in gui.COMFY_PACKS and page in gui.COMFY_PAGES and gui.comfy_page(pack) != page
    assert gui.crossover("sd15").startswith("Also Video:") and gui.crossover("sdxl") == ""
    assert {k: page[4] for k, page in gui.COMFY_PAGES.items()} == gui.jn.COMFY_KINDS   # the agent's split


@pytest.fixture
def cli():
    sys.path.insert(0, str(ROOT / "fleet"))
    try:
        import jarvis_node_cli
    finally:
        sys.path.remove(str(ROOT / "fleet"))
    return jarvis_node_cli


def caps_of(gui, state):
    return gui.Controller(str(state)).raw_config()["capabilities"]


def test_cli_offers_and_stops_like_the_window(gui, cli, state, capsys):
    run = lambda *a: cli.main(["--state-dir", str(state), *a])  # noqa: E731
    assert run("offer", "video", "--max", "2", "--keep-running") == 0
    video = caps_of(gui, state)["video"]
    assert video == {"max": 2, "min": 1, "always_on": True, "templates": "auto", "raw": False}
    assert run("offer", "music") == 0 and caps_of(gui, state)["music"]["max"] == 1   # each its own setting
    assert run("offer", "speech") == 0 and caps_of(gui, state)["tts"]["memory"] == "4g"
    assert run("offer", "nope") == 1 and "No such capability" in capsys.readouterr().err
    assert run("stop", "music") == 0 and "music" not in caps_of(gui, state) and "video" in caps_of(gui, state)
    assert run("stop", "comfy") == 1   # all three: asks first (no terminal here)
    assert run("stop", "comfy", "-y") == 0 and "video" not in caps_of(gui, state)
    assert run("stop", "tts") == 0
    assert run("stop", "chat") == 1 and "offer nothing" in capsys.readouterr().err
    assert set(caps_of(gui, state)) == {"llm"}   # refused: nothing written


def test_cli_chat_models(gui, cli, state, capsys):
    run = lambda *a: cli.main(["--state-dir", str(state), *a])  # noqa: E731
    assert run("chat", "list") == 0 and "qwen3:4b-instruct" in capsys.readouterr().out
    assert run("chat", "install", "qwen3:1.7b") == 0 and "success" in capsys.readouterr().out
    assert run("chat", "offer", "qwen3:1.7b") == 0
    assert caps_of(gui, state)["llm"]["models"] == ["qwen3:1.7b", "qwen3:4b-instruct"]
    assert caps_of(gui, state)["llm"]["always_on"] is True   # the rest of its settings kept
    assert run("chat", "remove", "qwen3:1.7b") == 1           # asks first
    assert run("chat", "remove", "qwen3:1.7b", "-y") == 0
    assert caps_of(gui, state)["llm"]["models"] == ["qwen3:4b-instruct"]
    assert run("chat", "unoffer", "qwen3:4b-instruct") == 1    # would turn chat off: asks first
    assert run("chat", "offer-all") == 0 and caps_of(gui, state)["llm"]["models"] == "auto"


def test_cli_templates_and_packs(gui, cli, state, capsys, monkeypatch):
    run = lambda *a: cli.main(["--state-dir", str(state), *a])  # noqa: E731
    assert run("templates", "only", "txt2img_sd15") == 1 and "not offered" in capsys.readouterr().err
    run("offer", "images")
    run("offer", "video")
    assert run("templates", "only", "txt2img_sd15", "qwen21", "wan22_5b") == 0   # each on its own page
    assert caps_of(gui, state)["images"]["templates"] == ["qwen21", "txt2img_sd15"]
    assert caps_of(gui, state)["video"]["templates"] == ["wan22_5b"]
    assert run("templates", "drop", "qwen21", "txt2img_sd15") == 1 and "no template" in capsys.readouterr().err
    assert run("templates", "add", "nope") == 1
    assert run("templates", "raw", "on") == 0 and caps_of(gui, state)["images"]["raw"] is True
    assert run("templates", "auto", "video") == 0 and caps_of(gui, state)["video"]["templates"] == "auto"
    assert caps_of(gui, state)["images"]["templates"] == ["qwen21", "txt2img_sd15"]
    assert run("templates", "auto") == 0 and caps_of(gui, state)["images"]["templates"] == "auto"
    capsys.readouterr()
    assert run("templates", "list") == 0
    out = capsys.readouterr().out
    assert out.index("Images") < out.index("txt2img_sd15") < out.index("Video") < out.index("wan22_5b") < out.index("Music")
    assert run("packs", "list", "--page", "video") == 0
    out = capsys.readouterr().out
    assert "wan22" in out and "Also uses: sd15" in out and "sdxl" not in out
    assert run("packs", "list", "--json") == 0 and json.loads(capsys.readouterr().out)["packs"]
    assert run("packs", "install", "nope") == 1


def test_cli_voices_clone_and_status(gui, cli, state, tmp_path, capsys):
    run = lambda *a: cli.main(["--state-dir", str(state), *a])  # noqa: E731
    assert run("voices", "install", "not a voice") == 1 and "Not a Piper voice" in capsys.readouterr().err
    assert run("voices", "remove", "xx_XX-nobody-medium") == 1 and "Not on this machine" in capsys.readouterr().err
    clip = tmp_path / "clip.wav"
    import wave
    with wave.open(str(clip), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000)
        w.writeframes(b"\0\0" * 16000 * 5)
    assert run("clone", "add", str(clip), "anna") == 1 and "permission" in capsys.readouterr().err
    assert run("clone", "add", str(clip), "anna", "--language", "fr", "--consent") == 0
    assert "clone:anna added" in capsys.readouterr().out
    assert run("clone", "list", "--json") == 0 and json.loads(capsys.readouterr().out)["voices"][0]["name"] == "anna"
    assert run("clone", "remove", "anna", "-y") == 0
    assert run("status") == 0 and "laptop-test: disconnected" in capsys.readouterr().out
    assert cli.main(["--state-dir", str(tmp_path / "none"), "status"]) == 1
    assert run("join") == 1 and "join code" in capsys.readouterr().err


def test_an_older_combined_comfy_setting_read_and_split(gui, state):
    """A config with one comfy setting: read as three; written apart only once one of them changes."""
    c = gui.Controller(str(state))
    raw = c.raw_config()
    raw["capabilities"]["comfy"] = {"max": 2, "templates": ["txt2img_sd15", "wan22_5b"], "raw": True}
    c.save_raw_config(raw)
    caps = c.capabilities()
    assert caps["images"] == {"max": 2, "templates": ["txt2img_sd15"], "raw": True}
    assert caps["video"] == {"max": 2, "templates": ["wan22_5b"], "raw": False} and "music" not in caps
    c.set_capability("llm", True, max_jobs=3)
    assert "comfy" in c.raw_config()["capabilities"]          # not touched: kept as it was
    c.set_capability("music", True)
    saved = c.raw_config()["capabilities"]
    assert "comfy" not in saved and saved["images"]["templates"] == ["txt2img_sd15"]
    assert saved["music"]["templates"] == "auto" and saved["video"]["max"] == 2
    joined = c.join_command(Path("code"), c.raw_config())
    assert joined[joined.index("--comfy-templates") + 1] == "auto"


def test_save_checked_by_the_nodes_own_agent(gui, state, tmp_path):
    """A node whose clone has an older agent: a setting it cannot read is refused before it is written."""
    clone = tmp_path / "clone"
    (clone / "scripts").mkdir(parents=True)
    (clone / "fleet").mkdir()
    (clone / "fleet" / "jarvis_node.py").write_text(
        (ROOT / "fleet" / "jarvis_node.py").read_text().replace(
            'CAPABILITIES = ("llm", "comfy", "images", "video", "music", "tts", "stt", "clone", "studio")',
            'CAPABILITIES = ("llm", "comfy", "tts", "stt", "clone")'))
    c = gui.Controller(str(state))
    raw = c.raw_config()
    raw["node"]["repository"] = str(clone)
    c.save_raw_config(raw)
    with pytest.raises(ValueError, match="older than this window"):
        c.set_capability("images", True)
    assert "images" not in c.raw_config()["capabilities"]


def test_pack_requirements_follow_the_readme(gui):
    """CPU, RAM, GPU of every pack: those of README.md's "Requirements per model" table."""
    rows = {}
    for line in (ROOT / "README.md").read_text().splitlines():
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) == 7 and "(ComfyUI)" in cells[0]:
            rows[cells[1]] = tuple(c.split(" (")[0] for c in cells[3:6])
    templates = {"sd15": "txt2img_sd15", "sdxl": "txt2img_sdxl", "animatediff": "animatediff_txt2vid",
                 "qwen21": "qwen21", "ace15": "ace15_music", "wan22": "wan22_5b", "wan22_14b": "wan22_14b_i2v"}
    assert set(templates) == set(gui.COMFY_PACKS) == set(gui.PACK_REQUIREMENTS)
    for pack, template in templates.items():
        row = next(v for k, v in rows.items() if f"`{template}`" in k)
        assert gui.PACK_REQUIREMENTS[pack] == row, pack
        assert all(gui.pack_requirements(pack))


def test_fleet_lists_the_nodes_of_the_same_hub(gui, cli, state, monkeypatch, capsys):
    """The Fleet page and `fleet`: every node the hub lists, this one first, never a lease or a job's content."""
    now = time.time()
    from datetime import datetime, timezone
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")  # noqa: E731
    nodes = {
        "laptop-test": {"name": "laptop-test", "mode": "process", "version": "v1", "version_ok": True,
                        "queues": ["llm.qwen3_4b-instruct", "tts"], "capabilities": {"llm": {}, "tts": {}},
                        "units": {"llm": {"busy": 1, "pending": 2, "status": "running"}, "tts": {"status": "idle"}},
                        "started_at": iso(now - 3700), "updated_at": iso(now - 4)},
        "gpu-box": {"name": "gpu-box", "mode": "docker", "version": "v0", "version_ok": False, "queues": [],
                    "units": {"comfy:images": {"status": "idle"}}, "updated_at": iso(now - 20), "tunnel": True},
        "old-vps": {"name": "old-vps", "leaving": iso(now - 60), "version_ok": True, "queues": ["stt"],
                    "units": {"stt": {"busy": 1}}},
    }
    data = {gui.jn.NODE_KEY.format(name=n): json.dumps(v) for n, v in nodes.items()}
    data[gui.jn.NODE_KEY.format(name="broken")] = "not json"
    data[gui.jn.HUB_KEY] = json.dumps({"version": "v1"})

    class FakeRedis:
        def call(self, cmd, *args):
            if cmd == "GET":
                return data.get(args[0])
            if cmd == "SCAN":
                assert args[2] == "jarvis:fleet:node:*"
                keys = sorted(k for k in data if k.startswith("jarvis:fleet:node:"))
                return ("7", keys[:2]) if args[0] == "0" else ("0", keys[2:])
            if cmd == "MGET":
                return [data.get(k) for k in args]
            raise AssertionError(cmd)

        def close(self):
            pass

    c = gui.Controller(str(state))
    monkeypatch.setattr(gui.Controller, "redis", lambda self, config: FakeRedis())
    result = c.fleet()
    assert result["me"] == "laptop-test" and result["hub_version"] == "v1"
    assert [n["name"] for n in result["nodes"]] == ["laptop-test", "gpu-box", "old-vps"]   # this one first
    me, gpu, vps = result["nodes"]
    assert me["me"] and me["state"] == "working" and me["busy"] == 1 and me["pending"] == 2
    assert me["capabilities"] == ["llm", "tts"] and gui.ago(me["started"], now) == "1 h 01"
    assert gui.ago(me["seen"], now) in ("4 s", "5 s")
    assert gpu["state"] == "not the hub's version" and gpu["capabilities"] == ["comfy"]
    assert vps["state"] == "leaving" and vps["seen"] is None
    assert gui.node_state({"version_ok": True, "queues": ["tts"], "units": {"tts": {"status": "failed: x"}}}) \
        == "a capability failed"
    assert gui.node_state({"version_ok": True, "queues": []}) == "offers nothing"

    monkeypatch.setattr(cli.g.Controller, "redis", lambda self, config: FakeRedis())   # its own copy of the module
    assert cli.main(["--state-dir", str(state), "fleet"]) == 0
    out = capsys.readouterr().out
    assert "laptop-test *" in out and "gpu-box" in out and "1 running, 2 waiting" in out


def test_cli_status_says_what_the_hub_does_not_get(gui, cli, state, capsys, monkeypatch):
    """A unit whose workers cannot be built: NOT OFFERED with the reason, not its model list."""
    base = cli.g.Controller(str(state)).status()   # the CLI's own import of the window module
    failed = "failed: workers need Python 3.11 or newer, /usr/bin/python3 is 3.10: install Python 3.12"
    node = {"version_ok": True, "units": {"llm": {"offers": ["gemma4:e4b"], "status": failed, "busy": 0}}}
    monkeypatch.setattr(cli.g.Controller, "status", lambda self: {**base, "agent_pid": 1, "redis": "ok", "node": node})
    assert cli.main(["--state-dir", str(state), "status"]) == 0
    out = capsys.readouterr().out
    assert "nothing can run here" in out and "NOT OFFERED, workers need Python 3.11" in out
    assert "gemma4:e4b" not in out and "the hub sends no job here" in out


def test_start_with_this_computer_toggle(gui, cli, state, capsys):
    c = gui.Controller(str(state))
    assert c.start_with_computer() and c.status()["start_with_computer"] is True
    c.set_start_with_computer(False)
    assert (state / "no-autostart").exists() and c.status()["start_with_computer"] is False
    assert gui.autostart_text(True, False).startswith("off: after a restart")
    assert gui.autostart_text(False, True) == "on from the next Connect (nothing starts it now)"
    run = lambda *a: cli.main(["--state-dir", str(state), *a])  # noqa: E731
    assert run("autostart") == 0 and "Not started with this computer" in capsys.readouterr().out
    assert run("autostart", "on") == 0 and "Starts with this computer" in capsys.readouterr().out
    assert c.start_with_computer() and not (state / "no-autostart").exists()
    assert c.autostart_off_file().name == gui.jn.autostart_off_file(c.config()).name   # the agent's file


FAKE_MACHINE = {"cores": 4, "physical_cores": 4, "max_cores": 3.6, "memory": 16 * 1024 ** 3,
                "gpus": [{"name": "Test GPU", "memory": 8 * 1024 ** 3, "shared": False}]}


def test_limits_checked_against_the_machine(gui, state, monkeypatch):
    c = gui.Controller(str(state))
    monkeypatch.setattr(c, "machine", lambda: FAKE_MACHINE)
    monkeypatch.setattr(gui.jn, "jarvis_slice", lambda: None)
    assert c.limits() == {"cpu_cores": None, "memory_gb": None, "gpu_memory_gb": None, "rest_between_jobs_s": None}
    for bad in ((4, None, None), (0, None, None), (None, 32, None), (None, None, 12)):
        with pytest.raises(ValueError):
            c.set_limits(*bad)
    assert c.set_limits(1, 6, 0) == ["ComfyUI and Ollama"]           # the GPU changed: engines to restart
    assert c.limits()["cpu_cores"] == 1 and c.config().gpu_memory_gb == 0
    assert c.set_limits(2, 6, 0) == []                                # no slice here, same GPU
    c.set_rest(3)
    assert c.limits()["rest_between_jobs_s"] == 180 and c.config().rest_between_jobs_s == 180
    with pytest.raises(ValueError):
        c.set_rest(-1)
    c.set_rest(0)
    assert c.limits()["rest_between_jobs_s"] is None and c.config().rest_between_jobs_s == 0
    assert c.set_limits(None, None, None) == ["ComfyUI and Ollama"]
    assert c.config().cpu_cores is None


def test_cli_limits(cli, state, capsys, monkeypatch):
    monkeypatch.setattr(cli.g.Controller, "machine", lambda self: FAKE_MACHINE)
    monkeypatch.setattr(cli.g.jn, "jarvis_slice", lambda: None)
    run = lambda *a: cli.main(["--state-dir", str(state), *a])  # noqa: E731
    assert run("limits", "--cores", "1", "--ram", "6", "--rest", "3") == 0
    out = capsys.readouterr().out
    assert "Rest between jobs: 3 min" in out and "6 GB" in out
    assert run("limits", "--cores", "9") == 1 and "CPU cores" in capsys.readouterr().err
    assert run("limits", "--json") == 0
    dumped = json.loads(capsys.readouterr().out)
    assert dumped["limits"]["cpu_cores"] == 1 and dumped["limits"]["rest_between_jobs_s"] == 180
    assert run("limits", "--rest", "0") == 0
    assert cli.g.Controller(str(state)).limits()["rest_between_jobs_s"] is None


@pytest.fixture
def studio_folder(gui, tmp_path, monkeypatch):
    folder = tmp_path / "models" / "studio"
    monkeypatch.setattr(gui.Controller, "studio_dir", lambda self: folder)
    return folder


def put_studio(gui, folder, name):
    m = gui.studio_models
    if name.startswith("pocket:"):
        files = [m._pocket_path(folder, r, p) for r, p in m._pocket_files(name[7:])]
    else:
        files = [folder / name / "model.safetensors", folder / name / ".revision"]
    for f in files:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(m.REPOSITORIES[name][1] if f.name == ".revision" else "x" * 10)


def test_studio_packs_chosen(gui, cli, state, studio_folder):
    c = gui.Controller(state)
    assert not any(m["offered"] or m["downloaded"] for m in c.studio_models())
    c.set_capability("studio", True)
    assert c.offered_studio_packs() == []  # auto: nothing downloaded yet
    put_studio(gui, studio_folder, "qwen"), put_studio(gui, studio_folder, "pocket:fr")
    assert c.offered_studio_packs() == ["pocket", "qwen"]
    assert [m["name"] for m in c.studio_models() if m["offered"]] == ["pocket:fr", "qwen"]
    c.offer_studio_packs(["pocket"], False)
    assert c.capabilities()["studio"]["packs"] == ["qwen"]
    with pytest.raises(ValueError, match="No pack left"):
        c.offer_studio_packs(["qwen"], False)
    with pytest.raises(ValueError, match="No such pack"):
        c.set_studio_packs(["magpie"])
    put_studio(gui, studio_folder, "ming")
    c.studio_downloaded(["ming"])  # just downloaded: joins the list
    assert c.capabilities()["studio"]["packs"] == ["qwen", "ming"]
    assert c.remove_studio_model("ming") > 0
    assert c.capabilities()["studio"]["packs"] == ["qwen"] and not (studio_folder / "ming").exists()
    c.set_studio_packs("auto")
    assert c.capabilities()["studio"]["packs"] == "auto"
    assert set(gui.STUDIO_PACK_INFO) == set(gui.jn.STUDIO_PACKS) == {gui.studio_models.pack_of(n) for n in gui.studio_models.NAMES}
    assert gui.describe_queue("tts.studio.qwen") == "studio voices (Qwen3-TTS)"


def test_studio_command_line(gui, cli, state, studio_folder, monkeypatch, capsys):
    monkeypatch.setattr(cli.g.Controller, "studio_dir", lambda self: studio_folder)
    ran = []

    def run(c, cmd):
        ran.append(cmd)
        [put_studio(gui, studio_folder, n) for n in cmd[cmd.index(str(studio_folder)) + 1:]]
        return 0

    monkeypatch.setattr(cli, "run", run)
    do = lambda *a: cli.main(["--state-dir", str(state), "studio", *a])  # noqa: E731
    assert do("install", "pocket:fr", "qwen") == 0 and ran[0][-2:] == ["pocket:fr", "qwen"]
    assert "not offered to the hub yet" in capsys.readouterr().out
    assert do("install", "magpie") == 1 and do("install") == 1 and do("remove", "ming", "-y") == 1
    assert len(ran) == 1
    assert do("offer", "qwen") == 0
    assert do("remove", "pocket:fr", "-y") == 0
    capsys.readouterr()
    assert do("list", "--json") == 0
    got = json.loads(capsys.readouterr().out)
    assert got["offered"] and [m["name"] for m in got["models"] if m["downloaded"]] == ["qwen"]


def test_agent_offers_the_studio_packs_downloaded(gui, monkeypatch, tmp_path):
    from types import SimpleNamespace
    jn, config = gui.jn, SimpleNamespace(models_dir=tmp_path)
    monkeypatch.setattr(jn, "node_limits", lambda c: {"memory": 0})
    monkeypatch.setattr(jn, "memory_total", lambda: 8e9)
    offer, note = jn.studio_packs(config, "auto")
    assert offer == [] and "no model downloaded" in note
    put_studio(gui, tmp_path / "studio", "qwen"), put_studio(gui, tmp_path / "studio", "voxcpm")
    offer, note = jn.studio_packs(config, "auto")
    assert offer == ["qwen"] and "voxcpm needs 12 GB" in note
    assert jn.studio_packs(config, ["pocket"]) == (["pocket"], "")  # asked by name: comes with its first job


def test_studio_models_are_those_of_the_worker(gui):
    """The same repositories, revisions, languages and voices as jarvis/engines/studio.py."""
    pytest.importorskip("numpy")
    from jarvis.engines import studio
    m = gui.studio_models
    assert m.REPOSITORIES == {p.name: (p.repo, p.revision) for p in studio.PACKS.values() if p.revision}
    assert m.POCKET_REPOSITORY == studio.PACKS["pocket"].repo
    assert {k: v[0] for k, v in m.POCKET.items()} == studio.POCKET_MODELS
    assert {k: set(v[3].split()) for k, v in m.POCKET.items()} == {k: set(v) for k, v in studio.POCKET.items()}


def test_studio_download(gui, tmp_path, monkeypatch):
    """A cut connection continues where it stopped; a wrong file is refused; the README isn't fetched."""
    import hashlib
    m, body, asked = gui.studio_models, b"model" * 100_000, []

    class Site(BaseHTTPRequestHandler):
        cut, sent = True, body

        def log_message(self, *args):
            pass

        def do_GET(self):
            asked.append((self.path, self.headers.get("Range")))
            if self.path.startswith("/api/"):
                data = json.dumps({"siblings": [
                    {"rfilename": "README.md", "size": 3},
                    {"rfilename": "sub/model.safetensors", "size": len(body),
                     "lfs": {"sha256": hashlib.sha256(body).hexdigest()}}]}).encode()
                start = 0
            else:
                data, start = Site.sent, int((self.headers.get("Range") or "bytes=0-")[6:-1])
            self.send_response(206 if start else 200)
            self.send_header("Content-Length", str(len(data) - start))
            self.end_headers()
            if Site.cut and not self.path.startswith("/api/"):
                Site.cut = False
                self.wfile.write(data[:200_000])
                self.close_connection = True
            else:
                self.wfile.write(data[start:])

    server = HTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(m, "SITE", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    try:
        m.download(tmp_path, "qwen")
        assert (tmp_path / "qwen" / "sub" / "model.safetensors").read_bytes() == body
        assert m.downloaded(tmp_path, "qwen") and m.packs_here(tmp_path) == ["qwen"]
        assert [r for p, r in asked if "/resolve/" in p] == [None, "bytes=200000-"]
        Site.sent = b"other" * 100_000
        with pytest.raises(ValueError, match="not the expected file"):
            m.download(tmp_path, "ming")
        assert not m.downloaded(tmp_path, "ming")
    finally:
        server.shutdown()


def test_removing_a_pocket_language_keeps_the_others(gui, tmp_path):
    """The worker's own downloads: links to blobs, one of them shared by two languages."""
    m = gui.studio_models
    blobs = m._pocket_repository(tmp_path) / "blobs"
    blobs.mkdir(parents=True)
    for language in ("fr", "de"):
        for i, (r, p) in enumerate(m._pocket_files(language)):
            blob = blobs / ("shared" if i == 1 else f"{language}{i}")
            blob.write_text("x" * 10)
            link = m._pocket_path(tmp_path, r, p)
            link.parent.mkdir(parents=True, exist_ok=True)
            try:
                link.symlink_to(blob)
            except OSError:
                pytest.skip("no symbolic links here")
    m.remove(tmp_path, "pocket:fr")
    assert not m.downloaded(tmp_path, "pocket:fr") and m.downloaded(tmp_path, "pocket:de")
    assert {b.name for b in blobs.iterdir()} == {"shared", "de0", "de2"}
