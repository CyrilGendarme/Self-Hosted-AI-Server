"""Fleet: queue per model / workflow, servers offering them, job leases, the node agent."""

import importlib.util
import json
import time
import uuid
from datetime import timedelta
from pathlib import Path

import pytest

from jarvis import fleet
from jarvis.config import get_settings
from jarvis.db import Job, JobKind, JobStatus, get_sessionmaker, utcnow

ROOT = Path(__file__).resolve().parent.parent


class FakeRedis:
    """The few redis-py calls jarvis.fleet makes."""

    def __init__(self):
        self.data, self.lists, self.zsets = {}, {}, {}

    def scan_iter(self, pattern, count=None):
        prefix = pattern.rstrip("*")
        return [k for k in self.data if k.startswith(prefix)]

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    def llen(self, key):
        return len(self.lists.get(key, []))

    def zadd(self, key, mapping):
        self.zsets.setdefault(key, {}).update(mapping)

    def zrem(self, key, member):
        self.zsets.get(key, {}).pop(member, None)

    def expire(self, key, seconds):
        pass


@pytest.fixture
def fleet_on(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(get_settings(), "fleet", True)
    monkeypatch.setattr(fleet, "redis_client", lambda: r)
    return r


def publish_node(r, name, queues, version_ok=True, **extra):
    r.data[fleet.NODE_KEY.format(name=name)] = json.dumps(
        {"name": name, "queues": queues, "version_ok": version_ok, **extra})


def test_queue_per_model_and_template(fleet_on):
    assert fleet.queue_for(JobKind.chat, {"model": "qwen3:14b"}) == "llm.qwen3_14b"
    assert fleet.queue_for(JobKind.chat, {}) == "llm.qwen3_4b-instruct"   # the default model
    assert fleet.queue_for(JobKind.image_generate, {"template": "qwen21"}) == "comfy.qwen21"
    assert fleet.queue_for(JobKind.storyboard, {"template": "qwen21"}) == "comfy.qwen21"
    assert fleet.queue_for(JobKind.video_generate, {"template": "animatediff_txt2vid"}) == "comfy.animatediff_txt2vid"
    assert fleet.queue_for(JobKind.image_generate, {"workflow": {"1": {}}}) == "comfy.raw"
    assert fleet.queue_for(JobKind.audio_synthesize, {}) == "tts"
    assert fleet.queue_for(JobKind.audio_transcribe, {}) == "stt"


def test_without_fleet_the_engine_queues(monkeypatch):
    monkeypatch.setattr(get_settings(), "fleet", False)
    assert fleet.queue_for(JobKind.chat, {"model": "qwen3:14b"}) == "llm"
    assert fleet.queue_for(JobKind.storyboard, {"template": "qwen21"}) == "comfy"
    fleet.check_offered("llm.anything")  # no check


def test_only_offered_queues_are_accepted(fleet_on):
    publish_node(fleet_on, "gpu-1", ["llm.qwen3_14b", "comfy.qwen21"])
    publish_node(fleet_on, "laptop", ["comfy.qwen21", "tts"])
    publish_node(fleet_on, "old", ["stt"], version_ok=False)   # not the hub's version: not counted
    assert fleet.offered() == {"llm.qwen3_14b": ["gpu-1"], "comfy.qwen21": ["gpu-1", "laptop"], "tts": ["laptop"]}
    fleet.check_offered("comfy.qwen21")
    with pytest.raises(fleet.Unavailable, match="model 'qwen3_4b-instruct'"):
        fleet.check_offered("llm.qwen3_4b-instruct")
    with pytest.raises(fleet.Unavailable, match="stt"):
        fleet.check_offered("stt")


def test_api_refuses_what_no_server_offers(client, auth, fleet_on):
    r = client.post("/api/v1/chat", json={"prompt": "Hi", "model": "qwen3:14b", "async": True}, headers=auth)
    assert r.status_code == 503 and "qwen3_14b" in r.json()["detail"]
    r = client.post("/api/v1/audio/synthesize", json={"text": "Hi"}, headers=auth)
    assert r.status_code == 503


def test_fleet_endpoint(client, auth, admin_auth, fleet_on):
    publish_node(fleet_on, "gpu-1", ["llm.qwen3_14b"], capabilities={"llm": ["qwen3:14b"]})
    fleet_on.lists["llm.qwen3_14b"] = ["job"] * 2
    body = client.get("/api/v1/fleet", headers=admin_auth).json()
    assert body["queues"] == {"llm.qwen3_14b": {"servers": ["gpu-1"], "pending": 2}}
    assert [n["name"] for n in body["nodes"]] == ["gpu-1"]
    assert client.get("/api/v1/fleet", headers=auth).json() == {"fleet": True, "queues": {"llm.qwen3_14b": {"available": True}}}
    assert client.get("/api/v1/llm/models", headers=auth).json()["models"] == ["qwen3:14b"]


def test_job_goes_to_its_model_queue(client, auth, fleet_on, monkeypatch):
    from jarvis import worker

    publish_node(fleet_on, "gpu-1", ["llm.qwen3_14b"])
    sent = []
    monkeypatch.setattr(worker.run_job, "apply_async",
                        lambda args, queue: sent.append((args, queue)) or type("R", (), {"id": "t1"})())
    r = client.post("/api/v1/chat", json={"prompt": "Hi", "model": "qwen3:14b", "async": True}, headers=auth)
    assert r.status_code == 200, r.text
    (job_id, token), queue = sent[0]
    assert queue == "llm.qwen3_14b" and job_id == r.json()["id"] and len(token) == 36


# ---------------------------------------------------------------- leases


def make_job(status=JobStatus.queued, token=None, heartbeat=None, attempts=1, node=None):
    with get_sessionmaker()() as db:
        job = Job(kind=JobKind.audio_synthesize, params={"text": "Hi"}, status=status,
                  lease_token=token or str(uuid.uuid4()), heartbeat_at=heartbeat, attempts=attempts, node=node)
        db.add(job)
        db.commit()
        return job.id, job.lease_token


def load(job_id):
    with get_sessionmaker()() as db:
        return db.get(Job, job_id)


def test_only_the_current_dispatch_runs_a_job(monkeypatch):
    from jarvis import worker

    runs = []
    monkeypatch.setitem(worker.HANDLERS, JobKind.audio_synthesize, lambda ctx, p: runs.append(1) or {"ok": True})
    job_id, token = make_job()
    assert worker.run_job.run(job_id, str(uuid.uuid4())) == "skipped"   # an outdated dispatch
    assert worker.run_job.run(job_id, token) == "succeeded"
    assert worker.run_job.run(job_id, token) == "succeeded"             # redelivered: already done
    assert runs == [1]
    job = load(job_id)
    assert job.status == JobStatus.succeeded and job.node and job.heartbeat_at is not None


def test_a_worker_that_lost_its_lease_writes_nothing():
    from jarvis.worker import JobContext

    job_id, token = make_job()
    ctx = JobContext(job_id, token)
    assert ctx.claim() and ctx.heartbeat()
    with get_sessionmaker()() as db:  # the hub dispatched it again elsewhere
        db.get(Job, job_id).lease_token = str(uuid.uuid4())
        db.commit()
    assert not ctx.heartbeat() and ctx.is_cancelled()
    ctx.update(status=JobStatus.succeeded, result={"stale": True})
    assert load(job_id).result is None


def test_lost_jobs_are_dispatched_again_then_failed(monkeypatch):
    from jarvis import leases, worker

    sent = []
    monkeypatch.setattr(worker, "enqueue", lambda job: sent.append((job.id, job.lease_token)) or "t")
    old = utcnow() - timedelta(seconds=get_settings().lease_timeout_s + 5)
    lost_once, token = make_job(JobStatus.running, heartbeat=old, attempts=1, node="gpu-1")
    lost_twice, _ = make_job(JobStatus.running, heartbeat=old, attempts=2, node="gpu-1")
    alive, _ = make_job(JobStatus.running, heartbeat=utcnow(), attempts=1)
    recovered = leases.recover_lost_jobs()
    assert set(recovered) >= {lost_once, lost_twice} and alive not in recovered
    again = load(lost_once)
    assert again.status == JobStatus.queued and again.attempts == 2 and again.lease_token != token
    assert sent == [(lost_once, again.lease_token)]
    failed = load(lost_twice)
    assert failed.status == JobStatus.failed and "gpu-1" in failed.error
    assert load(alive).status == JobStatus.running


# ---------------------------------------------------------------- the node agent


@pytest.fixture(scope="module")
def node():
    spec = importlib.util.spec_from_file_location("jarvis_node", ROOT / "fleet" / "jarvis_node.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_example_configs_parse(node):
    for path in (ROOT / "fleet" / "examples").glob("*.toml"):
        config = node.Config(path)
        assert config.capabilities and config.name


def test_config_errors(node, tmp_path):
    bad = tmp_path / "c.toml"
    for text, error in [('[node]\nname="x"\n', "No \\[capabilities\\]"),
                        ('[capabilities]\nvideo = 1\n', "one of llm"),
                        ('[capabilities]\nllm = { max = 0 }\n', "max >= 1"),
                        ('[capabilities]\nllm = { models = "qwen3" }\n', "auto")]:
        bad.write_text(text)
        with pytest.raises(ValueError, match=error):
            node.Config(bad)


def test_template_needs_its_nodes_and_model_files(node):
    template = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "{{unet}}"}},
        "2": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "sd15.safetensors"}},
        "3": {"class_type": "LoadImage", "inputs": {"image": "{{reference_1}}"}},
        "meta": {"defaults": {"unet": "qwen.safetensors", "reference_1": None}},
    }
    info = {"UNETLoader": {"input": {"required": {"unet_name": [["qwen.safetensors"], {}]}}},
            "CheckpointLoaderSimple": {"input": {"required": {"ckpt_name": ["COMBO", {"options": ["sd15.safetensors"]}]}}},
            "LoadImage": {"input": {"required": {"image": [["a.png"], {}]}}}}
    assert node.template_missing(template, info) == []
    info["UNETLoader"]["input"]["required"]["unet_name"] = [[], {}]
    assert node.template_missing(template, info) == ["UNETLoader.unet_name qwen.safetensors"]
    del info["CheckpointLoaderSimple"]
    assert "node CheckpointLoaderSimple" in node.template_missing(template, info)


def test_builtin_templates_checked_against_a_comfyui(node):
    """Every built-in template is runnable on a ComfyUI having all its nodes and files."""
    templates = node.load_templates(ROOT)
    assert {"qwen21", "txt2img_sd15", "animatediff_txt2vid"} <= set(templates)
    info = {}
    for t in templates.values():
        defaults = t.get("meta", {}).get("defaults", {})
        for k, n in t.items():
            if isinstance(n, dict) and "class_type" in n:
                spec = info.setdefault(n["class_type"], {"input": {"required": {}}})["input"]["required"]
                for name, value in n["inputs"].items():
                    if isinstance(value, str) and value.startswith("{{"):
                        value = defaults.get(value[2:-2])
                    if isinstance(value, str) and value.endswith((".safetensors", ".ckpt", ".pth")):
                        spec.setdefault(name, [[]])[0].append(value)
    assert all(node.template_missing(t, info) == [] for t in templates.values())


def test_worker_env_from_the_hub(node):
    hub = {"JARVIS_DATABASE_URL": "postgresql+psycopg://jarvis:owner@db:5432/jarvis", "JARVIS_DB_PASSWORD": "owner",
           "JARVIS_DB_WORKER_PASSWORD": "w/1", "JARVIS_REDIS_PASSWORD": "admin", "JARVIS_REDIS_WORKER_PASSWORD": "rw",
           "JARVIS_STORAGE_BACKEND": "s3", "JARVIS_S3_ENDPOINT_URL": "http://r2s-garage:3900", "JARVIS_BIND": "0.0.0.0"}
    env, dropped, warnings = node.worker_env_from_hub(hub)
    assert env["JARVIS_DATABASE_URL"] == "postgresql+psycopg://jarvis_worker:w%2F1@db:5432/jarvis"
    assert env["JARVIS_REDIS_URL"] == "redis://worker:rw@redis:6379/0"
    assert env["JARVIS_FLEET"] == "true" and "JARVIS_DB_PASSWORD" in dropped and "JARVIS_BIND" in dropped
    assert "owner" not in json.dumps(env) and "admin" not in json.dumps(env) and warnings == []
    _, _, warnings = node.worker_env_from_hub({"JARVIS_REDIS_PASSWORD": "admin"})
    assert len(warnings) == 3  # owner's database user, Redis admin password, local storage


def test_tunnel_rewrites_hosts_and_forwards_s3(node, tmp_path):
    config = tmp_path / "c.toml"
    config.write_text((ROOT / "fleet" / "examples" / "gpu-server.toml").read_text()
                      .replace("~/.jarvis-node", str(tmp_path)).replace('mode = "auto"', 'mode = "process"')
                      .replace("~/jarvis-node/repo", str(ROOT)))
    (tmp_path / "worker.env").write_text("JARVIS_DATABASE_URL=postgresql+psycopg://jarvis_worker:p@db:5432/jarvis\n"
                                         "JARVIS_REDIS_URL=redis://worker:r@redis:6379/0\n"
                                         "JARVIS_S3_ENDPOINT_URL=http://r2s-garage:3900\n")
    agent = node.Agent(node.Config(config))
    env = agent.worker_env_base()
    assert env["JARVIS_DATABASE_URL"] == "postgresql+psycopg://jarvis_worker:p@127.0.0.1:15432/jarvis"
    assert env["JARVIS_REDIS_URL"] == "redis://worker:r@127.0.0.1:16379/0"
    assert env["JARVIS_S3_ENDPOINT_URL"] == "http://127.0.0.1:13900"
    assert env["JARVIS_OLLAMA_URL"] == "http://127.0.0.1:11434"
    cmd = node.tunnel_command(agent.config.tunnel)
    assert "127.0.0.1:13900:127.0.0.1:3900" in cmd and cmd[-1] == "tunnel@hub.example.lan"


class AgentRedis:
    def __init__(self):
        self.data, self.lists, self.busy_nodes = {}, {}, {}

    def call(self, *args):
        cmd = args[0]
        if cmd == "GET":
            return self.data.get(args[1])
        if cmd == "SET":
            self.data[args[1]] = args[2]
            return "OK"
        if cmd == "LLEN":
            return len(self.lists.get(args[1], []))
        if cmd == "ZREMRANGEBYSCORE":
            return 0
        if cmd == "ZCARD":
            return self.busy_nodes.get(args[1].split(":", 3)[-1], 0)
        if cmd == "DEL":
            return 1
        raise AssertionError(args)

    def busy(self, node):
        return self.busy_nodes.get(node, 0)


class FakeBackend:
    mode = "process"

    def __init__(self):
        self.running, self.started, self.stopped, self.builds = [], [], [], {}

    def ready(self, unit, snapshot):
        return "ready"

    def new_version(self):
        pass

    def workers(self):
        return list(self.running)

    def start(self, unit, snapshot, version, env, env_hash, tag):
        self.started.append((unit.label, list(unit.queues), env))
        self.running.append({"id": f"{unit.label}-{tag}", "unit": unit.label, "version": version, "env": env_hash,
                             "node": unit.node("n", tag), "snapshot": snapshot["version"], "since": "x",
                             "stopping_since": None})

    def request_stop(self, worker, force=False):
        self.stopped.append(worker["id"])
        self.running = [w for w in self.running if w["id"] != worker["id"]]

    def model_paths(self):
        return {}

    def cleanup(self):
        pass


@pytest.fixture
def agent(node, tmp_path, monkeypatch):
    config = tmp_path / "c.toml"
    config.write_text(f'[node]\nname = "gpu-1"\nmode = "process"\nstate_dir = "{tmp_path}"\nrepository = "{ROOT}"\n'
                      'idle_stop_s = 0.2\n[connection]\nredis_host = "127.0.0.1"\n'
                      '[capabilities]\nllm = { max = 2, models = "auto" }\ncomfy = { templates = ["qwen21", "nope"] }\n')
    monkeypatch.setattr(node, "ollama_models", lambda url: ["qwen3:14b", "qwen3:4b-instruct"])
    monkeypatch.setattr(node, "comfy_templates", lambda url, root: (["qwen21", "txt2img_sd15"], {}))
    monkeypatch.setattr(node, "comfy_device", lambda url: "xpu:0")
    a = node.Agent(node.Config(config))
    a.backend = FakeBackend()
    a.redis = AgentRedis()
    a.snapshots.refresh = lambda: {"version": "v1", "path": ROOT}
    return a


def test_agent_offers_detected_models_and_starts_on_demand(agent, node):
    agent.redis.data[node.HUB_KEY] = json.dumps({"version": "v1"})
    state = agent.tick()
    assert state["version_ok"] is True
    assert state["queues"] == ["comfy.qwen21", "llm.qwen3_14b", "llm.qwen3_4b-instruct"]
    assert state["capabilities"] == {"llm": ["qwen3:14b", "qwen3:4b-instruct"], "comfy": ["qwen21"]}
    assert "nope" in state["units"]["comfy"]["note"]
    assert agent.backend.started == []                       # nothing waits: no worker
    published = json.loads(agent.redis.data[node.NODE_KEY.format(name="gpu-1")])
    assert published["queues"] == state["queues"]

    agent.redis.lists["llm.qwen3_14b"] = ["job"]
    agent.tick()
    (label, queues, env), = agent.backend.started
    assert label == "llm" and queues == ["llm.qwen3_14b", "llm.qwen3_4b-instruct"]
    assert env["JARVIS_NODE_NAME"].startswith("llm-") and env["JARVIS_FLEET"] == "true"

    agent.redis.lists["llm.qwen3_14b"] = []
    worker = agent.backend.running[0]
    agent.redis.busy_nodes[worker["node"]] = 1               # still running a job: kept
    time.sleep(0.3)
    agent.tick()
    assert agent.backend.stopped == []
    agent.redis.busy_nodes[worker["node"]] = 0               # idle: stopped
    time.sleep(0.3)
    agent.tick()
    assert agent.backend.stopped == [worker["id"]]


def test_agent_behind_the_hub_offers_nothing(agent, node):
    agent.redis.data[node.HUB_KEY] = json.dumps({"version": "v2"})
    agent.redis.lists["llm.qwen3_14b"] = ["job"]
    state = agent.tick()
    assert state["version_ok"] is False and state["queues"] == [] and agent.backend.started == []


def test_agent_engine_down_offers_nothing(agent, node, monkeypatch):
    def down(url):
        raise OSError("connection refused")

    monkeypatch.setattr(node, "ollama_models", down)
    agent.redis.data[node.HUB_KEY] = json.dumps({"version": "v1"})
    state = agent.tick()
    assert state["queues"] == ["comfy.qwen21"] and state["engines"]["ollama"]["online"] is False
