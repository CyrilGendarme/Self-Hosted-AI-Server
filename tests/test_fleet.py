"""Fleet: queue per model / workflow, servers offering them, job leases, the node agent."""

import importlib.util
import json
import os
import subprocess
import sys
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

    def delete(self, key):
        self.data.pop(key, None)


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
                        lambda args, kwargs, queue: sent.append((args, kwargs, queue)) or type("R", (), {"id": "t1"})())
    r = client.post("/api/v1/chat", json={"prompt": "Hi", "model": "qwen3:14b", "async": True}, headers=auth)
    assert r.status_code == 200, r.text
    (job_id, token), kwargs, queue = sent[0]
    assert queue == "llm.qwen3_14b" and job_id == r.json()["id"] and len(token) == 36
    assert kwargs == {"grants": None}   # local storage here: nothing to sign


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


def test_a_queued_job_says_it_waits_behind_a_running_one(client, fleet_on):
    """A client waiting for its speech: the same workers read another one, whoever asked for it."""
    def add(kind, status, params, heartbeat=None):
        with get_sessionmaker()() as db:
            job = Job(kind=kind, status=status, params=params, heartbeat_at=heartbeat, started_at=heartbeat)
            db.add(job)
            db.commit()
            return job.id

    def behind(job_id):
        with get_sessionmaker()() as db:
            return fleet.behind_running(db, db.get(Job, job_id))

    speech, now = JobKind.audio_synthesize, utcnow()
    waiting = add(speech, JobStatus.queued, {"text": "a", "voice": "qwen:fr-serena"})
    add(speech, JobStatus.running, {"text": "a", "voice": "fr_FR-siwis-medium"}, now)
    add(speech, JobStatus.running, {"text": "a", "voice": "ming:fr-claire"}, now - timedelta(hours=1))  # its server is gone
    assert not behind(waiting)
    add(speech, JobStatus.running, {"text": "a", "voice": "voxcpm:fr-claire"}, now)
    assert behind(waiting)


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
                        ('[capabilities]\nnope = 1\n', "one of llm"),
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


def test_template_without_any_checkpoint_installed(node):
    """SD 1.5 names no file itself (the hub's default checkpoint): not offered once the folder is empty."""
    template = {"4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "{{checkpoint}}"}},
                "meta": {"defaults": {"steps": 20}}}
    info = {"CheckpointLoaderSimple": {"input": {"required": {"ckpt_name": [[], {}]}}}}
    assert node.template_missing(template, info) == ["CheckpointLoaderSimple.ckpt_name (no file installed)"]
    info["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"] = [["sd15.safetensors"], {}]
    assert node.template_missing(template, info) == []


def test_builtin_templates_checked_against_a_comfyui(node):
    """Every built-in template is runnable on a ComfyUI having all its nodes and files."""
    templates = node.load_templates(ROOT)
    assert {"qwen21", "txt2img_sd15", "animatediff_txt2vid"} <= set(templates)
    info = {}
    for t in templates.values():
        defaults = t.get("meta", {}).get("defaults", {})
        for k, n in t["workflow"].items():
            if isinstance(n, dict) and "class_type" in n:
                spec = info.setdefault(n["class_type"], {"input": {"required": {}}})["input"]["required"]
                for name, value in n["inputs"].items():
                    if isinstance(value, str) and value.startswith("{{"):
                        value = defaults.get(value[2:-2])
                    if isinstance(value, str) and value.endswith((".safetensors", ".ckpt", ".pth")):
                        spec.setdefault(name, [[]])[0].append(value)
    assert all(node.template_missing(t, info) == [] for t in templates.values())
    del info["KSampler"]   # the real files are read: a missing node is seen
    assert "node KSampler" in node.template_missing(templates["txt2img_sd15"], info)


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
                      .replace("~/.jarvis-node", tmp_path.as_posix()).replace('mode = "auto"', 'mode = "process"')
                      .replace("~/jarvis-node/repo", ROOT.as_posix()))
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


def _join_args(node, **kw):
    import argparse
    base = dict(name=None, hub_host=None, hub_env=None, ssh_port=22, ssh_user="tunnel", ssh_dir="/etc/ssh",
                code=None, code_file=None, repository=str(ROOT), mode="process", llm=None, llm_max=1,
                comfy_templates=None, comfy_max=1, raw=False, tts=False, stt=False,
                ollama_url="http://172.17.0.1:11434", comfyui_url="http://172.17.0.1:8188", state_dir=None)
    base.update(kw)
    return argparse.Namespace(**base)


def test_join_code_round_trip(node, tmp_path, capsys, monkeypatch):
    """A join code made on the hub sets a server up: key, pinned host key, worker env, its capabilities."""
    monkeypatch.setattr(node, "port_free", lambda port: True)   # as on a machine without a hub
    ssh = tmp_path / "ssh"
    ssh.mkdir()
    (ssh / "ssh_host_rsa_key.pub").write_text("ssh-rsa AAAArsa root@hub\n")
    (ssh / "ssh_host_ed25519_key.pub").write_text("ssh-ed25519 AAAAed root@hub\n")
    hub_env = tmp_path / ".env"
    hub_env.write_text("JARVIS_DATABASE_URL=postgresql+psycopg://jarvis:owner@db:5432/jarvis\n"
                       "JARVIS_DB_WORKER_PASSWORD=dbw\nJARVIS_REDIS_PASSWORD=admin\nJARVIS_REDIS_WORKER_PASSWORD=rw\n"
                       "JARVIS_STORAGE_BACKEND=s3\nJARVIS_S3_ENDPOINT_URL=http://garage:3900\n"
                       "JARVIS_S3_ACCESS_KEY_ID=k\nJARVIS_S3_SECRET_ACCESS_KEY=s\n")
    args = _join_args(node, name="gpu-1", hub_host="hub.example.com", hub_env=str(hub_env), ssh_port=2222, ssh_dir=str(ssh))
    assert node.command_join_code(args) == 0
    made = json.loads(capsys.readouterr().out)
    assert made["authorized_line"].startswith('restrict,port-forwarding,command="/bin/false",permitopen="127.0.0.1:16379"')
    assert made["authorized_line"].endswith(" jarvis-node-gpu-1") and "PRIVATE" not in made["authorized_line"]
    assert "owner" not in json.dumps(node.decode_join(made["code"]))  # restricted users only
    worker_env = node.decode_join(made["code"])["worker_env"]
    assert worker_env["JARVIS_STORAGE_BACKEND"] == "presigned"   # no S3 key: URLs signed per job
    assert "JARVIS_S3_ACCESS_KEY_ID" not in worker_env and "JARVIS_S3_SECRET_ACCESS_KEY" not in worker_env

    state = tmp_path / "state"
    args = _join_args(node, code=made["code"], state_dir=str(state), llm="qwen3:14b", llm_max=2,
                      comfy_templates="qwen21,qwen21_edit", tts=True)
    assert node.command_join(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["name"] == "gpu-1" and out["hub"] == "hub.example.com"
    assert (state / "known_hosts").read_text().splitlines()[0] == "[hub.example.com]:2222 ssh-ed25519 AAAAed"
    assert "PRIVATE KEY" in (state / "tunnel_key").read_text()
    if os.name != "nt":  # Windows: no modes, the profile's ACL protects it
        assert oct((state / "tunnel_key").stat().st_mode & 0o777) == "0o600"
        assert oct((state / "worker.env").stat().st_mode & 0o777) == "0o600"
    config = node.Config(Path(out["config"]))
    assert config.name == "gpu-1" and set(config.capabilities) == {"llm", "comfy", "tts"}
    assert config.capabilities["llm"]["models"] == ["qwen3:14b"] and config.capabilities["llm"]["max"] == 2
    assert config.capabilities["comfy"]["templates"] == ["qwen21", "qwen21_edit"]
    cmd = node.tunnel_command(config.tunnel)
    assert cmd[-1] == "tunnel@hub.example.com" and cmd[cmd.index("-p") + 1] == "2222"
    assert "127.0.0.1:13900:127.0.0.1:3900" in cmd  # Garage of the hub, through the tunnel
    env = node.Agent(config).worker_env_base()
    assert env["JARVIS_DATABASE_URL"] == "postgresql+psycopg://jarvis_worker:dbw@127.0.0.1:15432/jarvis"
    assert env["JARVIS_S3_ENDPOINT_URL"] == "http://127.0.0.1:13900"
    assert env["JARVIS_STORAGE_BACKEND"] == "presigned"
    assert env["JARVIS_OLLAMA_URL"] == "http://172.17.0.1:11434"

    # A join code of an older hub held the S3 key: the workers don't get it
    (state / "worker.env").write_text((state / "worker.env").read_text().replace(
        "JARVIS_STORAGE_BACKEND=presigned", "JARVIS_STORAGE_BACKEND=s3") + "JARVIS_S3_SECRET_ACCESS_KEY=s\n")
    env = node.Agent(node.Config(Path(out["config"]))).worker_env_base()
    assert env["JARVIS_STORAGE_BACKEND"] == "presigned" and "JARVIS_S3_SECRET_ACCESS_KEY" not in env

    # Run again with another offer: the config changes, the previous one is kept
    assert node.command_join(_join_args(node, code=made["code"], state_dir=str(state), stt=True)) == 0
    assert set(node.Config(Path(out["config"])).capabilities) == {"stt"}
    assert Path(out["config"] + ".bak").exists()


def test_join_code_refusals(node, tmp_path, capsys):
    ssh = tmp_path / "ssh"
    ssh.mkdir()
    (ssh / "ssh_host_ed25519_key.pub").write_text("ssh-ed25519 AAAAed root@hub\n")
    hub_env = tmp_path / ".env"
    hub_env.write_text("JARVIS_DB_WORKER_PASSWORD=d\nJARVIS_REDIS_WORKER_PASSWORD=r\nJARVIS_REDIS_PASSWORD=a\n")
    args = _join_args(node, name="gpu-1", hub_host="hub", hub_env=str(hub_env), ssh_dir=str(ssh))
    assert node.command_join_code(args) == 1  # local storage: other servers can't write the files
    assert "storage is local" in capsys.readouterr().err
    with pytest.raises(ValueError, match="not a JARVIS join code"):
        node.decode_join("hello")
    with pytest.raises(ValueError, match="damaged"):
        node.decode_join(node.JOIN_PREFIX + "abc")
    good = node.encode_join({"name": "n", "hub": "h", "port": 22, "user": "tunnel", "known_hosts": ["x"],
                             "key": "k", "worker_env": {"A": "1"}})
    assert node.decode_join(good[:40] + "\n  " + good[40:])["name"] == "n"  # wrapped when pasted
    assert node.command_join(_join_args(node, code=good, state_dir=str(tmp_path / "s"))) == 1  # offers nothing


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

    def busy_jobs(self, node):
        return [f"{node}-job-{i}" for i in range(self.busy_nodes.get(node, 0))]


class FakeBackend:
    mode = "process"

    def __init__(self):
        self.running, self.started, self.stopped, self.builds = [], [], [], {}

    problem = ""

    def ready(self, unit, snapshot):
        return "ready"

    def new_version(self):
        pass

    def preflight(self):
        return self.problem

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
    config.write_text(f'[node]\nname = "gpu-1"\nmode = "process"\nstate_dir = "{tmp_path.as_posix()}"\nrepository = "{ROOT.as_posix()}"\n'
                      'idle_stop_s = 0.2\n[connection]\nredis_host = "127.0.0.1"\n'
                      '[capabilities]\nllm = { max = 2, models = "auto" }\ncomfy = { templates = ["qwen21", "nope"] }\n')
    monkeypatch.setattr(node, "ollama_models", lambda url: ["qwen3:14b", "qwen3:4b-instruct"])
    monkeypatch.setattr(node, "comfy_templates", lambda url, root: (["qwen21", "txt2img_sd15"], {}))
    monkeypatch.setattr(node, "comfy_device", lambda url: "xpu:0")
    real_ceiling = node.apply_cpu_ceiling
    monkeypatch.setattr(node, "apply_cpu_ceiling", lambda config: {   # never re-runs the test process
        "percent": 90, "cores": 4, "threads": 3, "hard": True, "how": "test"})
    a = node.Agent(node.Config(config))
    a.real_apply_cpu_ceiling = real_ceiling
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


def test_join_tunnel_ports_avoid_a_local_hub(node, tmp_path, capsys, monkeypatch):
    """On a machine that runs a hub too (16379, 15432 taken), the tunnel opens on free ports instead."""
    monkeypatch.setattr(node, "port_free", lambda port: port not in (16379, 15432))
    ssh = tmp_path / "ssh"
    ssh.mkdir()
    (ssh / "ssh_host_ed25519_key.pub").write_text("ssh-ed25519 AAAAed root@hub\n")
    hub_env = tmp_path / ".env"
    hub_env.write_text("JARVIS_DATABASE_URL=postgresql+psycopg://jarvis:owner@db:5432/jarvis\n"
                       "JARVIS_REDIS_URL=redis://redis:6379/0\n"
                       "JARVIS_DB_WORKER_PASSWORD=dbw\nJARVIS_REDIS_PASSWORD=admin\nJARVIS_REDIS_WORKER_PASSWORD=rw\n"
                       "JARVIS_STORAGE_BACKEND=s3\nJARVIS_S3_ENDPOINT_URL=http://garage:3900\n"
                       "JARVIS_S3_ACCESS_KEY_ID=k\nJARVIS_S3_SECRET_ACCESS_KEY=s\n")
    assert node.command_join_code(_join_args(node, name="laptop", hub_host="hub", hub_env=str(hub_env),
                                             ssh_dir=str(ssh))) == 0
    made = json.loads(capsys.readouterr().out)
    state = tmp_path / "state"
    assert node.command_join(_join_args(node, code=made["code"], state_dir=str(state), llm="qwen3:4b")) == 0
    config = node.Config(Path(json.loads(capsys.readouterr().out)["config"]))
    assert (config.tunnel["redis_port"], config.tunnel["postgres_port"]) == (26379, 25432)
    assert config.tunnel["s3_port"] == 13900   # free: kept
    cmd = node.tunnel_command(config.tunnel)
    assert "127.0.0.1:26379:127.0.0.1:16379" in cmd and "127.0.0.1:25432:127.0.0.1:15432" in cmd
    env = node.Agent(config).worker_env_base()
    assert "@127.0.0.1:25432/" in env["JARVIS_DATABASE_URL"] and "@127.0.0.1:26379/" in env["JARVIS_REDIS_URL"]


def test_windows_process_workers(node, tmp_path, monkeypatch):
    """Windows: thread pool instead of prefork autoscaling, locks without Linux-only packages."""
    lock = tmp_path / "api.lock"
    lock.write_text("anyio==4.0 \\\n    --hash=sha256:aa\n    # via x\nuvloop==0.24.0 \\\n    --hash=sha256:bb\n"
                    "    # via uvicorn\nvine==5.1.0 \\\n    --hash=sha256:cc\n")
    config = tmp_path / "c.toml"
    config.write_text(f'[node]\nname = "w"\nmode = "process"\nstate_dir = "{tmp_path.as_posix()}"\n'
                      f'repository = "{ROOT.as_posix()}"\n[capabilities]\nstt = 2\n')
    backend = node.ProcessBackend(node.Config(config))
    unit = node.Config(config).units()["stt"]
    unit.queues = ["stt"]
    assert "--autoscale" in backend.celery_args(unit, "t")
    args = backend.celery_args(unit, "t", windows=True)
    assert args[args.index("--pool") + 1] == "threads" and args[args.index("--concurrency") + 1] == "2"
    monkeypatch.setattr(node, "WINDOWS", True)
    text = backend._installable(lock).read_text()
    assert "uvloop" not in text and "sha256:bb" not in text and "anyio==4.0" in text and "vine==5.1.0" in text
    monkeypatch.setattr(node, "WINDOWS", False)
    assert backend._installable(lock) == lock


@pytest.mark.skipif(os.name != "nt", reason="Windows processes")
def test_windows_pid_alive_does_not_kill(node):
    import sys as _sys
    import subprocess as _sp
    p = _sp.Popen([_sys.executable, "-c", "import time; time.sleep(30)  # marker-xyz"])
    try:
        assert node.pid_alive(p.pid, "marker-xyz") and node.pid_alive(p.pid, "marker-xyz")
        assert not node.pid_alive(p.pid, "another")
        assert p.poll() is None   # os.kill(pid, 0) there would have terminated it
    finally:
        p.kill()
        p.wait()
    assert not node.pid_alive(p.pid, "marker-xyz")


def test_fleet_lists_and_checks_the_published_voices(client, auth, fleet_on):
    voices = [{"id": "fr_FR-siwis-medium", "engine": "piper", "language": "fr-FR", "quality": "medium"},
              {"id": "fr_FR-mls-medium#1840", "model": "fr_FR-mls-medium", "speaker": "1840", "speaker_id": 0,
               "engine": "piper", "language": "fr-FR", "quality": "medium"}]
    publish_node(fleet_on, "laptop", ["tts"], voices=voices)
    publish_node(fleet_on, "old", ["tts"], version_ok=False, voices=[{"id": "en_US-ryan-high"}])
    body = client.get("/api/v1/audio/voices?language=fr", headers=auth).json()
    assert body["voices"] == ["fr_FR-mls-medium#1840", "fr_FR-siwis-medium"] + [
        v for v in body["voices"] if v.startswith("kokoro:")]
    assert body["details"][0]["servers"] == ["laptop"]
    assert body["default"] == "fr_FR-siwis-medium"

    for refused in ({"text": "Hi", "voice": "en_US-ryan-high"},
                    {"text": "Hi", "voices": ["fr_FR-siwis-medium", "fr_FR-mls-medium#123"]},
                    {"lines": [{"text": "Hi", "voice": "fr_FR-mls-medium#9"}]}):
        r = client.post("/api/v1/audio/synthesize", json=refused, headers=auth)
        assert r.status_code == 503 and "offers the voice" in r.json()["detail"], refused


def test_fleet_without_published_voices_checks_none(fleet_on):
    publish_node(fleet_on, "laptop", ["tts"])   # an agent too old to publish its voices
    fleet.check_job(JobKind.audio_synthesize, {"text": "Hi", "voice": "anything"})


def test_tts_voices_config(node, tmp_path):
    bad = tmp_path / "c.toml"
    for text in ('[capabilities]\ntts = { voices = "some" }\n',
                 '[capabilities]\ntts = { voices = { "fr_FR-mls-medium" = "most" } }\n',
                 '[capabilities]\ntts = { voices = { "../x" = "all" } }\n'):
        bad.write_text(text)
        with pytest.raises(ValueError, match="tts.voices"):
            node.Config(bad)
    bad.write_text('[capabilities]\ntts = { voices = { "fr_FR-mls-medium" = ["1840"], "fr_FR-upmc-medium" = "all" } }\n')
    assert node.Config(bad).capabilities["tts"]["voices"]["fr_FR-mls-medium"] == ["1840"]
    bad.write_text('[capabilities]\ntts = 1\n')
    assert node.Config(bad).capabilities["tts"]["voices"] == "auto"


def test_agent_offers_its_piper_voices_and_speakers(node, tmp_path, monkeypatch):
    piper = tmp_path / "models" / "piper"
    piper.mkdir(parents=True)
    for name, cfg in {"fr_FR-siwis-medium": {"language": {"code": "fr_FR"}, "num_speakers": 1},
                      "fr_FR-mls-medium": {"language": {"code": "fr_FR"}, "num_speakers": 3,
                                           "speaker_id_map": {"1840": 0, "3698": 1, "123": 2}}}.items():
        (piper / f"{name}.onnx").write_bytes(b"")
        (piper / f"{name}.onnx.json").write_text(json.dumps(cfg))
    config = tmp_path / "c.toml"
    config.write_text(f'[node]\nname = "laptop"\nmode = "process"\nstate_dir = "{tmp_path.as_posix()}"\n'
                      f'repository = "{ROOT.as_posix()}"\nmodels_dir = "{(tmp_path / "models").as_posix()}"\n'
                      '[connection]\nredis_host = "127.0.0.1"\n'
                      '[capabilities]\ntts = { voices = { "fr_FR-mls-medium" = ["3698", "123", "nobody"], '
                      '"fr_FR-tom-medium" = "all" } }\n')
    a = node.Agent(node.Config(config))
    a.backend, a.redis = FakeBackend(), AgentRedis()
    a.snapshots.refresh = lambda: {"version": "v1", "path": ROOT}
    a.redis.data[node.HUB_KEY] = json.dumps({"version": "v1"})
    state = a.tick()
    assert state["capabilities"]["tts"] == ["fr_FR-mls-medium#3698", "fr_FR-mls-medium#123", "fr_FR-siwis-medium"]
    assert [v["speaker_id"] for v in state["voices"] if "speaker" in v] == [1, 2]
    note = state["units"]["tts"]["note"]
    assert "no speaker nobody" in note and "not installed here: fr_FR-tom-medium" in note
    a.redis.lists["tts"] = ["job"]
    a.tick()
    (label, queues, env), = a.backend.started
    assert queues == ["tts"] and json.loads(env["JARVIS_PIPER_SPEAKERS"])["fr_FR-mls-medium"] == ["3698", "123", "nobody"]


def test_agent_offers_voice_cloning_with_its_own_venv(node, tmp_path):
    voices = tmp_path / "models" / "chatterbox-voices"
    voices.mkdir(parents=True)
    (voices / "marie.wav").write_bytes(b"RIFF")
    (voices / "marie.json").write_text('{"language": "fr"}')
    config = tmp_path / "c.toml"
    config.write_text(f'[node]\nname = "laptop"\nmode = "process"\nstate_dir = "{tmp_path.as_posix()}"\n'
                      f'repository = "{ROOT.as_posix()}"\nmodels_dir = "{(tmp_path / "models").as_posix()}"\n'
                      '[connection]\nredis_host = "127.0.0.1"\n[capabilities]\nclone = { max = 1 }\n')
    a = node.Agent(node.Config(config))
    a.backend, a.redis = FakeBackend(), AgentRedis()
    a.snapshots.refresh = lambda: {"version": "v1", "path": ROOT}
    a.redis.data[node.HUB_KEY] = json.dumps({"version": "v1"})
    state = a.tick()
    assert state["queues"] == ["tts.clone", "tts.clone.marie"]
    assert state["voices"] == [{"id": "clone:marie", "name": "marie", "engine": "chatterbox", "language": "fr"}]

    backend = node.ProcessBackend(node.Config(config))
    unit = node.Config(config).units()["clone"]
    snapshot = {"path": ROOT, "version": "v1"}
    assert [p.name for p in backend._locks(unit, snapshot)][0] == "clone.lock"
    assert backend.venv_of(unit).name == "venv-clone"
    assert backend.model_paths()["JARVIS_CHATTERBOX_VOICES_DIR"].endswith("chatterbox-voices")
    tts = node.Unit("tts", {"max": 1, "min": 1, "always_on": False}, 0)
    assert backend.venv_of(tts).name == "venv" and "clone.lock" not in [p.name for p in backend._locks(tts, snapshot)]


def test_job_cards_for_the_node_windows(fleet_on, monkeypatch):
    """Queued: kind, queue, time; running: worker, progress; done: gone. Never the job's content."""
    from jarvis import worker

    class Sent:
        id = "celery-1"

    monkeypatch.setattr(worker.run_job, "apply_async", lambda *a, **k: Sent())
    job = Job(id="job-1", kind=JobKind.chat, params={"model": "qwen3:14b", "messages": [{"content": "secret"}]},
              lease_token="token-1", created_at=utcnow())
    worker.enqueue(job)
    card = json.loads(fleet_on.data[fleet.JOB_KEY.format(id="job-1")])
    assert card["kind"] == "chat" and card["queue"] == "llm.qwen3_14b" and card["submitted"] > 0
    assert "secret" not in json.dumps(card) and "token-1" not in json.dumps(card)
    fleet.job_card("job-1", node="laptop-llm-1", progress=0.5, started=None)
    card = json.loads(fleet_on.data[fleet.JOB_KEY.format(id="job-1")])
    assert card["node"] == "laptop-llm-1" and card["progress"] == 0.5 and card["queue"] == "llm.qwen3_14b"
    fleet.unmark_busy("laptop-llm-1", "job-1")
    assert fleet.JOB_KEY.format(id="job-1") not in fleet_on.data


def test_images_video_music_offered_apart(node, tmp_path, monkeypatch):
    """Each its own worker, jobs at once and templates; the hub sees the same comfy.<template> queues."""
    config = tmp_path / "c.toml"
    head = (f'[node]\nname = "gpu-1"\nmode = "process"\nstate_dir = "{tmp_path.as_posix()}"\n'
            f'repository = "{ROOT.as_posix()}"\n[connection]\nredis_host = "127.0.0.1"\n[capabilities]\n')
    config.write_text(head + 'images = { max = 2 }\nvideo = { templates = ["wan22_5b"], always_on = true }\n')
    monkeypatch.setattr(node, "comfy_templates", lambda url, root: (
        ["txt2img_sd15", "qwen21", "wan22_5b", "animatediff_txt2vid", "ace15_music"], {"wan22_14b_i2v": ["x"]}))
    monkeypatch.setattr(node, "comfy_device", lambda url: "cpu")
    a = node.Agent(node.Config(config))
    a.backend, a.redis = FakeBackend(), AgentRedis()
    a.snapshots.refresh = lambda: {"version": "v1", "path": ROOT}
    a.redis.data[node.HUB_KEY] = json.dumps({"version": "v1"})
    state = a.tick()
    assert state["capabilities"] == {"images": ["txt2img_sd15", "qwen21"], "video": ["wan22_5b"]}
    assert state["units"]["images"]["note"] is None   # a video template lacking files: not the images unit's
    assert a.units["images"].max == 2 and a.units["video"].always_on and a.units["video"].max == 1
    assert node.comfy_kind("ace15_music") == "music" and node.comfy_kind("something_new") == "images"
    for bad, why in (('comfy = 1\nimages = 1\n', "not both"),
                     ('music = { templates = ["wan22_5b"] }\n', "not music templates")):
        config.write_text(head + bad)
        with pytest.raises(ValueError, match=why):
            node.Config(config)


class WarmStopBackend(FakeBackend):
    """A stopped worker keeps running its job (Celery's warm shutdown); a forced stop kills it."""

    def __init__(self):
        super().__init__()
        self.killed = []
        self.builder = type("Builder", (), {"shutdown": lambda self, **kw: None})()   # what run() shuts at the end

    def request_stop(self, worker, force=False):
        if force:
            self.killed.append(worker["id"])
            self.running = [w for w in self.running if w["id"] != worker["id"]]
        else:
            self.stopped.append(worker["id"])
            worker["stopping_since"] = "2000-01-01T00:00:00+00:00"   # long past stop_timeout_s


def test_drain_finishes_running_jobs_without_a_time_limit_then_leaves(agent, node, monkeypatch):
    agent.backend = WarmStopBackend()
    agent.redis.data[node.HUB_KEY] = json.dumps({"version": "v1"})
    agent.redis.lists["llm.qwen3_14b"] = ["job"]
    agent.tick()
    worker = agent.backend.running[0]
    agent.redis.busy_nodes[worker["node"]] = 1

    assert node.command_drain(agent.config) == 0 and node.left_file(agent.config).exists()  # no agent: left at once
    node.left_file(agent.config).unlink()
    node.drain_file(agent.config).parent.mkdir(parents=True, exist_ok=True)
    node.drain_file(agent.config).write_text(json.dumps({"since": "2026-12-23T18:00:00+00:00"}))
    agent.check_drain()
    state = agent.tick()
    assert state["queues"] == [] and state["leaving"] == "2026-12-23T18:00:00+00:00"   # no new job
    assert agent.backend.stopped == [worker["id"]]                                     # warm stop
    agent.tick()
    assert agent.backend.killed == []          # still running long after stop_timeout_s: not killed

    node.drain_file(agent.config).unlink()      # cancelled: takes jobs again
    agent.check_drain()
    assert agent.draining is None and agent.stopping is False and agent.tick()["queues"]

    node.drain_file(agent.config).write_text("{}")
    agent.backend.running = []                  # its job done
    monkeypatch.setattr(agent, "reload_if_changed", lambda watched: None)
    agent.run()                                 # leaves at once: nothing runs
    assert node.left_file(agent.config).exists() and not node.drain_file(agent.config).exists()


def test_a_server_that_left_is_not_started_again_until_by_hand(agent, node, monkeypatch, capsys):
    started = []
    monkeypatch.setattr(node, "start_detached", lambda cmd, log: started.append(cmd) or 4242)
    monkeypatch.setattr(node, "node_service_for", lambda path: False)
    node.left_file(agent.config).touch()
    node.agent_pidfile(agent.config).parent.mkdir(parents=True, exist_ok=True)
    assert node.command_ensure(agent.config, agent.config.path) == 0 and started == []   # cron: stays out
    assert "left the fleet" in capsys.readouterr().out
    assert node.command_ensure(agent.config, agent.config.path, rejoin=True) == 0 and len(started) == 1
    assert not node.left_file(agent.config).exists()


def test_autostart_off_holds_only_the_first_start_after_a_reboot(agent, node, monkeypatch, capsys):
    """Start with this computer unticked: cron / the task / the service at boot do not start it after a
    reboot; Connect does, and while the computer stays on a crashed agent is restarted as before."""
    started = []
    monkeypatch.setattr(node, "start_detached", lambda cmd, log: started.append(cmd) or 4242)
    monkeypatch.setattr(node, "node_service_for", lambda path: False)
    monkeypatch.setattr(node, "pid_alive", lambda pid, name: False)   # the agent is not running
    monkeypatch.setattr(node, "boot_time", lambda: time.time() - 3600)
    reboot = lambda: os.utime(node.started_file(agent.config), (time.time() - 7200,) * 2)  # noqa: E731  last start: before it
    node.agent_pidfile(agent.config).parent.mkdir(parents=True, exist_ok=True)
    ensure = lambda **kw: node.command_ensure(agent.config, agent.config.path, **kw)  # noqa: E731

    assert ensure() == 0 and len(started) == 1           # autostart on (default): started
    node.autostart_off_file(agent.config).touch()
    assert ensure() == 0 and len(started) == 2           # same boot: a crash is still restarted
    reboot()                                              # the computer restarts
    assert ensure() == 0 and len(started) == 2           # held, marked as left
    assert node.left_file(agent.config).exists() and "autostart off" in capsys.readouterr().out
    assert ensure() == 0 and len(started) == 2           # cron again: stays out
    assert ensure(rejoin=True) == 0 and len(started) == 3   # Connect
    assert ensure() == 0 and len(started) == 4           # then a crash: restarted
    node.autostart_off_file(agent.config).unlink()
    reboot()
    assert ensure() == 0 and len(started) == 5           # autostart on again: started after a reboot
    monkeypatch.setattr(node, "boot_time", lambda: None)  # unknown boot time: never held
    node.autostart_off_file(agent.config).touch()
    assert ensure() == 0 and len(started) == 6


def test_a_too_old_python_is_refused_before_any_job(node, tmp_path, monkeypatch):
    """Workers' virtualenv on Python 3.10 (Ubuntu 22.04): said at once, not after a job waited for a build."""
    assert node.python_problem(sys.executable) == ""              # this one (3.11+, with venv): fine
    reply = {"out": "3.10\n", "code": 0}
    monkeypatch.setattr(node, "run", lambda args, timeout=None, **kw: subprocess.CompletedProcess(
        args, reply["code"], reply["out"], "No module named ensurepip" if reply["code"] else ""))
    problem = node.python_problem("/usr/bin/python3")
    assert "3.11 or newer" in problem and "3.10" in problem and "python3.12-venv" in problem
    reply.update(out="3.12\n", code=1)
    assert "python3.12-venv" in node.python_problem("/usr/bin/python3.12")
    reply.update(code=0)
    assert node.python_problem("/usr/bin/python3.12") == ""


def test_units_not_offered_while_no_worker_can_be_built(agent, node):
    agent.redis.data[node.HUB_KEY] = json.dumps({"version": "v1"})
    agent.backend.problem = "workers need Python 3.11 or newer, /usr/bin/python3 is 3.10: install Python 3.12"
    agent.redis.lists["llm.qwen3_14b"] = ["job"]
    state = agent.tick()
    assert all(u["status"].startswith("failed: workers need Python") for u in state["units"].values())
    assert state["queues"] == [] and agent.backend.started == []   # the hub refuses at once (no offer)
    agent.backend.problem = ""                                       # fixed: offered and started again
    state = agent.tick()
    assert "llm.qwen3_14b" in state["queues"] and agent.backend.started


def test_a_half_open_tunnel_is_restarted(agent, node, monkeypatch, tmp_path):
    """ssh alive without its Redis port (seen on a server after its install): replaced after TUNNEL_GAP_S."""
    agent.config.tunnel = {"key": str(tmp_path / "key"), "target": "tunnel@hub", "redis_port": 26380,
                           "postgres_port": 25432, "remote_redis": "127.0.0.1:16379",
                           "remote_postgres": "127.0.0.1:15432", "known_hosts": str(tmp_path / "kh")}
    alive, opened, killed = {111}, {"port": False}, []
    (tmp_path / "run").mkdir(exist_ok=True)
    (tmp_path / "run" / "tunnel.pid").write_text("111")
    monkeypatch.setattr(node, "pid_alive", lambda pid, needle=None: pid in alive)
    monkeypatch.setattr(node, "port_open", lambda port: opened["port"])
    monkeypatch.setattr(node.time, "sleep", lambda s: None)
    monkeypatch.setattr(node, "TUNNEL_GAP_S", 60)

    def start(args, log_path):
        alive.add(222)
        opened["port"] = True
        return 222

    def kill(pid, sig):
        killed.append(pid)
        alive.discard(pid)

    monkeypatch.setattr(node, "start_detached", start)
    monkeypatch.setattr(node.os, "kill", kill)
    agent.ensure_tunnel()
    assert killed == [] and agent.tunnel_gap_since                 # within the grace time: left alone
    agent.tunnel_gap_since -= 61
    agent.ensure_tunnel()
    assert killed == [111] and (tmp_path / "run" / "tunnel.pid").read_text() == "222"
    agent.ensure_tunnel()
    assert killed == [111] and agent.tunnel_gap_since is None      # whole again: kept


def test_cpu_percent_never_above_90(node, monkeypatch):
    for raw, expected in (("150", 90), ("90", 90), ("25", 25), ("oops", 90), ("0", 1)):
        monkeypatch.setenv("JARVIS_CPU_PERCENT", raw)
        assert node.cpu_percent() == expected, raw
    monkeypatch.delenv("JARVIS_CPU_PERCENT")
    assert node.cpu_percent() == 90
    assert node.cpu_percent(type("C", (), {"cpu_percent": 120})()) == 90

    monkeypatch.setattr(node.os, "cpu_count", lambda: 4)
    assert node.cpu_threads(90) == 3 and node.cpu_threads(25) == 1 and node.cpu_threads(5) == 1


def test_workers_threads_capped_by_the_ceiling(agent, node, monkeypatch):
    monkeypatch.setattr(node, "physical_cores", lambda: 8)
    agent.cpu = {"percent": 90, "cores": 16, "threads": 14, "hard": True, "how": "test"}
    agent.ollama_threads = None
    agent.hub_env = {**agent.hub_env, "JARVIS_OLLAMA_NUM_THREAD": "32"}
    agent.config.env = {"OMP_NUM_THREADS": "64"}        # this server's own setting: capped all the same
    env = agent.worker_env_base()
    assert env["JARVIS_OLLAMA_MAX_THREAD"] == "14" and env["JARVIS_OLLAMA_NUM_THREAD"] == "14"
    assert env["OMP_NUM_THREADS"] == "14" and env["MKL_NUM_THREADS"] == "14"
    agent.hub_env.pop("JARVIS_OLLAMA_NUM_THREAD")
    assert agent.worker_env_base()["JARVIS_OLLAMA_NUM_THREAD"] == "8"   # Ollama's default: physical cores


def test_linux_agent_puts_itself_under_the_ceiling(node, agent, monkeypatch):
    if node.WINDOWS:
        pytest.skip("Linux")
    monkeypatch.setattr(node.sys, "platform", "linux")
    monkeypatch.setattr(node.os, "cpu_count", lambda: 4)
    monkeypatch.delenv("JARVIS_CPU_SCOPE", raising=False)
    monkeypatch.delenv("JARVIS_CPU_PERCENT", raising=False)
    monkeypatch.setattr(node.os, "nice", lambda n: 0)
    monkeypatch.setattr(node, "own_cgroup_memory", lambda: None)
    monkeypatch.setattr(node, "in_jarvis_slice", lambda: True)

    monkeypatch.setattr(node, "own_cgroup_percent", lambda: 25)        # jarvis.slice at 25 %: kept
    got = agent.real_apply_cpu_ceiling(agent.config)
    assert got["hard"] and got["percent"] == 25 and got["threads"] == 1

    monkeypatch.setattr(node, "in_jarvis_slice", lambda: False)
    monkeypatch.setattr(node, "own_cgroup_percent", lambda: None)      # nothing: into a systemd scope
    monkeypatch.setattr(node, "user_systemd_env", lambda: {"PATH": "/usr/bin"})
    monkeypatch.setattr(node, "run", lambda args, timeout=None, **kw: subprocess.CompletedProcess(args, 0, "", ""))
    execs = []

    def execvpe(file, args, env):
        execs.append((args, env))
        raise SystemExit   # exec never returns

    monkeypatch.setattr(node.os, "execvpe", execvpe)
    with pytest.raises(SystemExit):
        agent.real_apply_cpu_ceiling(agent.config)
    (args, env), = execs
    assert args[:2] == ["systemd-run", "--user"] and "CPUQuota=360%" in args and env["JARVIS_CPU_SCOPE"] == "90:None"

    monkeypatch.setenv("JARVIS_CPU_SCOPE", "90:None")                   # re-run, but no quota there
    got = agent.real_apply_cpu_ceiling(agent.config)
    assert not got["hard"] and got["how"].startswith("soft") and got["threads"] == 3

    monkeypatch.setattr(node, "user_systemd_env", lambda: None)         # no systemd at all: soft
    monkeypatch.delenv("JARVIS_CPU_SCOPE")
    got = agent.real_apply_cpu_ceiling(agent.config)
    assert not got["hard"] and "no systemd" in got["how"]


def test_docker_workers_capped_without_the_slice(node, tmp_path, monkeypatch):
    monkeypatch.setattr(node, "jarvis_slice", lambda: None)
    monkeypatch.setattr(node.os, "cpu_count", lambda: 8)
    monkeypatch.delenv("JARVIS_CPU_PERCENT", raising=False)
    config = tmp_path / "c.toml"
    config.write_text(f'[node]\nname = "d"\nmode = "docker"\nstate_dir = "{tmp_path.as_posix()}"\n'
                      f'repository = "{ROOT.as_posix()}"\n[capabilities]\nstt = 1\n')
    backend = node.DockerBackend(node.Config(config))
    unit = node.Config(config).units()["stt"]
    unit.queues = ["stt"]
    calls = []
    monkeypatch.setattr(backend, "_image", lambda unit, snapshot: "jarvis-node-audio:v1")
    monkeypatch.setattr(node, "run", lambda args, timeout=None, **kw: calls.append(args)
                        or subprocess.CompletedProcess(args, 0, "", ""))
    backend.start(unit, {"version": "v1", "path": ROOT}, "v1", {}, "e", "t")
    args, = [a for a in calls if a[:2] == ["docker", "create"]]
    assert args[args.index("--cpus") + 1] == "7.20"   # 90 % of 8 cores


def test_jobs_name_the_hub_defaults(client, auth, fleet_on, monkeypatch):
    """A server's own defaults may differ from the hub's: the job says which model to run."""
    import jarvis.worker as worker

    monkeypatch.setattr(worker, "enqueue", lambda job: "x")
    s = get_settings()
    publish_node(fleet_on, "a", [f"llm.{fleet.slug(s.ollama_default_model)}", "comfy.txt2img_sd15", "tts", "stt"])

    def params(path, **kw):
        job = client.post(f"/api/v1/{path}", headers=auth, **kw)
        assert job.status_code == 202 or job.status_code == 200, job.text
        with get_sessionmaker()() as db:
            return db.get(Job, job.json()["id"]).params

    assert params("chat", json={"prompt": "hi", "async": True})["model"] == s.ollama_default_model
    image = params("images/generate", json={"prompt": "a cat"})
    assert (image["template"], image["params"]["checkpoint"]) == ("txt2img_sd15", s.comfyui_default_checkpoint)
    other = params("images/generate", json={"prompt": "a cat", "checkpoint": "mine.safetensors"})
    assert other["params"]["checkpoint"] == "mine.safetensors"
    assert params("audio/synthesize", json={"text": "hi"})["voice"] == s.piper_default_voice
    assert params("audio/transcribe", files={"file": ("a.wav", b"x", "audio/wav")})["model"] == s.whisper_model


def test_default_voice_is_on_every_server(fleet_on, monkeypatch):
    """The speech servers share a queue: a voice only one of them has is not a default."""
    from jarvis.engines import voices

    def piper(*names):
        return [{"id": n, "engine": "piper", "language": n[:5].replace("_", "-"), "quality": n.rsplit("-", 1)[1]}
                for n in names]

    monkeypatch.setattr(get_settings(), "piper_default_voice", "en_US-lessac-medium")
    both = ("en_US-lessac-medium", "fr_FR-tom-medium")
    publish_node(fleet_on, "a", ["tts"], voices=piper("en_US-kristin-medium", "fr_FR-siwis-high", *both))
    assert voices.server_default() == "en_US-kristin-medium" and voices.default_voice("fr") == "fr_FR-siwis-high"
    publish_node(fleet_on, "b", ["tts"], voices=piper(*both))
    assert voices.server_default() == voices.default_voice("en") == "kokoro:af_heart"
    assert voices.default_voice("fr") == "fr_FR-tom-medium"
    publish_node(fleet_on, "b", ["tts"], voices=piper("en_US-kristin-medium", *both))
    assert voices.server_default() == "en_US-kristin-medium"


def test_default_templates_told(client, auth):
    listed = client.get("/api/v1/workflows", headers=auth).json()
    assert {n for n, t in listed.items() if t["kind"] == "image_generate" and t["default"]} == {"txt2img_sd15"}


def _defaults(client, auth, kind="image_generate"):
    listed = client.get("/api/v1/workflows", headers=auth).json()
    return {n for n, t in listed.items() if t["kind"] == kind and t["default"]}


def test_default_image_template_is_one_offered(client, auth, fleet_on, monkeypatch):
    import jarvis.worker as worker

    monkeypatch.setattr(worker, "enqueue", lambda job: "x")

    def generate(**body):
        return client.post("/api/v1/images/generate", headers=auth, json={"prompt": "a cat", **body})

    def template(answer):
        assert answer.status_code == 202, answer.text
        with get_sessionmaker()() as db:
            return db.get(Job, answer.json()["id"]).params["template"]

    publish_node(fleet_on, "a", ["comfy.qwen21", "comfy.txt2img_sdxl"])
    assert _defaults(client, auth) == {"txt2img_sdxl"} and template(generate()) == "txt2img_sdxl"
    assert generate(checkpoint="mine.safetensors").status_code == 503   # made for the usual template
    publish_node(fleet_on, "b", ["comfy.txt2img_sd15"], version_ok=False)   # takes no job
    assert template(generate()) == "txt2img_sdxl"
    publish_node(fleet_on, "b", ["comfy.txt2img_sd15"])
    assert _defaults(client, auth) == {"txt2img_sd15"} and template(generate()) == "txt2img_sd15"


def test_default_image_template_non_commercial_as_last_resort(client, auth, fleet_on, monkeypatch):
    import jarvis.worker as worker

    monkeypatch.setattr(worker, "enqueue", lambda job: "x")

    def used():
        job = client.post("/api/v1/images/generate", headers=auth, json={"prompt": "a cat"})
        assert job.status_code == 202, job.text
        with get_sessionmaker()() as db:
            return db.get(Job, job.json()["id"]).params["template"]

    publish_node(fleet_on, "a", ["comfy.qwen21", "comfy.qwen21_edit"])
    assert _defaults(client, auth) == {"qwen21"} and used() == "qwen21"
    assert _defaults(client, auth, "image_edit") == {"qwen21_edit"}
    publish_node(fleet_on, "b", ["comfy.txt2img_sdxl"])
    assert _defaults(client, auth) == {"txt2img_sdxl"} and used() == "txt2img_sdxl"


def test_default_image_template_commercial_only(client, auth, fleet_on, monkeypatch):
    import jarvis.worker as worker

    monkeypatch.setattr(get_settings(), "default_commercial_only", True)
    monkeypatch.setattr(worker, "enqueue", lambda job: "x")
    publish_node(fleet_on, "a", ["comfy.qwen21", "comfy.qwen21_edit"])
    assert _defaults(client, auth) == set() == _defaults(client, auth, "image_edit")
    refused = client.post("/api/v1/images/generate", headers=auth, json={"prompt": "a cat"})
    assert refused.status_code == 503
    assert "qwen21 (license: no commercial use)" in refused.json()["detail"] and len(refused.text) < 400
    edit = client.post("/api/v1/images/edit", headers=auth, data={"prompt": "x"},
                       files={"image": ("a.png", b"x", "image/png")})
    assert edit.status_code == 503 and "qwen21_edit (license" in edit.json()["detail"]
    named = client.post("/api/v1/images/generate", headers=auth, json={"prompt": "a cat", "template": "qwen21"})
    assert named.status_code == 202


def test_worker_rests_after_each_job_when_set(client, monkeypatch):
    from jarvis import worker

    slept = []
    monkeypatch.setattr(worker.time, "sleep", slept.append)
    monkeypatch.setitem(worker.HANDLERS, JobKind.audio_synthesize, lambda ctx, p: {"ok": True})
    monkeypatch.setattr(get_settings(), "fleet", True)
    monkeypatch.setattr(get_settings(), "celery_eager", False)
    monkeypatch.setattr(get_settings(), "rest_after_job_s", 180.0)
    job_id, token = make_job()
    assert worker.run_job.run(job_id, token) == "succeeded"
    assert slept == [180.0] and load(job_id).status == JobStatus.succeeded   # saved before the rest

    monkeypatch.setattr(get_settings(), "rest_after_job_s", 0.0)              # a laptop: none
    job_id, token = make_job()
    assert worker.run_job.run(job_id, token) == "succeeded" and slept == [180.0]


def limits_config(node, tmp_path, extra):
    path = tmp_path / "limits.toml"
    path.write_text(f'[node]\nname = "v"\nmode = "process"\nstate_dir = "{tmp_path.as_posix()}"\n'
                    f'repository = "{ROOT.as_posix()}"\n{extra}\n[capabilities]\nstt = 1\n')
    return node.Config(path)


def test_node_limits_from_the_config(node, tmp_path, monkeypatch):
    monkeypatch.delenv("JARVIS_CPU_PERCENT", raising=False)
    monkeypatch.setattr(node.os, "cpu_count", lambda: 4)
    config = limits_config(node, tmp_path, "cpu_cores = 1\nmemory_gb = 6\ngpu_memory_gb = 0\nrest_between_jobs_s = 180")
    assert node.cpu_percent(config) == 25 and config.rest_between_jobs_s == 180
    assert node.node_limits(config) == {"percent": 25, "memory": 6 * 1024 ** 3, "gpu_memory": 0}
    assert node.cpu_percent(limits_config(node, tmp_path, "cpu_cores = 4")) == 90    # never above 90 %
    plain = limits_config(node, tmp_path, "")
    assert node.node_limits(plain) == {"percent": 90, "memory": None, "gpu_memory": None}
    assert plain.rest_between_jobs_s == 0
    for bad in ("cpu_cores = 0", 'memory_gb = "lots"', "gpu_memory_gb = -1", "rest_between_jobs_s = -5"):
        with pytest.raises(ValueError):
            limits_config(node, tmp_path, bad)
    args = node.scope_command(25, ["x"], 6 * 1024 ** 3)
    assert "CPUQuota=100%" in args and f"MemoryMax={6 * 1024 ** 3}" in args and args[-1] == "x"
    assert not any(a.startswith("MemoryMax") for a in node.scope_command(25, ["x"]))


def test_workers_get_the_limits_and_the_rest(agent, node, tmp_path):
    agent.cpu = {"percent": 90, "cores": 4, "threads": 3, "hard": True, "how": "test"}
    env = agent.worker_env_base()
    assert "JARVIS_REST_AFTER_JOB_S" not in env and "JARVIS_OLLAMA_NUM_GPU" not in env
    before = agent.compute_env_hash()
    agent.config.rest_between_jobs_s = 180.0
    agent.config.gpu_memory_gb = 0.0
    env = agent.worker_env_base()
    assert env["JARVIS_REST_AFTER_JOB_S"] == "180"
    assert env["JARVIS_OLLAMA_NUM_GPU"] == "0" and env["JARVIS_WHISPER_DEVICE"] == "cpu"
    assert agent.compute_env_hash() != before       # running workers restart into them


def test_new_limits_move_the_agent_to_a_new_scope(node, agent, monkeypatch):
    if node.WINDOWS:
        pytest.skip("Linux")
    monkeypatch.setattr(node.sys, "platform", "linux")
    monkeypatch.setattr(node.os, "cpu_count", lambda: 4)
    monkeypatch.delenv("JARVIS_CPU_PERCENT", raising=False)
    monkeypatch.setattr(node.os, "nice", lambda n: 0)
    monkeypatch.setattr(node, "in_jarvis_slice", lambda: False)
    monkeypatch.setattr(node, "own_cgroup_percent", lambda: 90)
    monkeypatch.setattr(node, "own_cgroup_memory", lambda: None)
    monkeypatch.setenv("JARVIS_CPU_SCOPE", "90:None")
    got = agent.real_apply_cpu_ceiling(agent.config)                    # its scope already: kept
    assert got["hard"] and got["how"] == "systemd scope"

    agent.config.memory_gb = 6.0                                        # a RAM limit now: a new scope
    monkeypatch.setattr(node, "user_systemd_env", lambda: {"PATH": "/usr/bin"})
    monkeypatch.setattr(node, "run", lambda args, timeout=None, **kw: subprocess.CompletedProcess(args, 0, "", ""))
    execs = []

    def execvpe(file, args, env):
        execs.append((args, env))
        raise SystemExit

    monkeypatch.setattr(node.os, "execvpe", execvpe)
    with pytest.raises(SystemExit):
        agent.real_apply_cpu_ceiling(agent.config)
    (args, env), = execs
    assert f"MemoryMax={6 * 1024 ** 3}" in args and env["JARVIS_CPU_SCOPE"] == f"90:{6 * 1024 ** 3}"


@pytest.mark.skipif(not Path("/proc/self/cmdline").exists(), reason="Linux")
def test_a_worker_just_started_is_alive(node):
    """Its command line is empty for an instant: it must not be started a second time."""
    for _ in range(200):
        p = subprocess.Popen(["/bin/sleep", "20"])
        try:
            assert node.pid_alive(p.pid, "sleep 20")
        finally:
            p.kill()
        # Ended, not waited for: a zombie, empty command line too
        os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOWAIT)
        assert not node.pid_alive(p.pid, "sleep 20")
        p.wait()
