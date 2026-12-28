"""AI server fleet: which queue a job goes to, which servers offer it, and the hub's version.

Fleet mode (JARVIS_FLEET=true): one Celery queue per capability and model, so each model can live
on the servers that have it, and every server offering a queue shares its load:

    llm.<model>        chat on that Ollama model          (llm.qwen3_4b-instruct)
    comfy.<template>   images, edits, videos, storyboards (comfy.qwen21, comfy.txt2img_sd15)
    comfy.raw          raw ComfyUI workflows (admin keys), on the servers that allow it
    tts, stt           text to speech, speech to text
    tts.clone          voice cloning (Chatterbox) with a reference clip given or registered on the hub
    tts.clone.<voice>  voice cloning with a reference voice kept on a server (clone:<voice>)
    tts.studio.<pack>  studio voices, slow and of higher quality: pocket, qwen, voxcpm, ming

A jarvis-node agent on each AI server (fleet/jarvis_node.py) publishes what it offers
(jarvis:fleet:node:<name>, expiring) and starts the workers of its queues when jobs wait.
Without fleet mode: the three engine queues of compose.yaml (llm, comfy, audio), as before.
"""

import json
import re
import time
from functools import lru_cache
from pathlib import Path

from jarvis.config import get_settings
from jarvis.db import QUEUE_OF_KIND, JobKind

NODE_KEY = "jarvis:fleet:node:{name}"
HUB_KEY = "jarvis:fleet:hub"
BUSY_KEY = "jarvis:fleet:busy:{node}"
JOB_KEY = "jarvis:fleet:job:{id}"   # a job's card for the fleet node windows (job_card)
JOB_CARD_TTL = 24 * 3600
REPOSITORY = Path(__file__).resolve().parent.parent


def slug(name: str) -> str:
    """A model or template name as a queue name: qwen3:4b-instruct -> qwen3_4b-instruct."""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


def llm_queue(model: str) -> str:
    return f"llm.{slug(model)}"


def comfy_queue(template: str | None) -> str:
    return f"comfy.{slug(template)}" if template else "comfy.raw"


def clone_queue(params: dict) -> str | None:
    """A speech job in cloned voices: tts.clone when every reference travels with the job, else the
    queue of the one server-held voice it uses (the servers that keep it)."""
    clones = [v for v in requested_voices(params) if v and v.startswith("clone:")]
    if not clones:
        return None
    held = sorted({v for v in clones if v not in (params.get("references") or {})})
    return f"tts.clone.{slug(held[0][6:])}" if held else "tts.clone"


def studio_queue(params: dict) -> str | None:
    """A speech job in studio voices: the queue of their pack (one per job: the API checks it)."""
    from jarvis.engines import studio

    pack = next(filter(None, map(studio.pack_of, requested_voices(params))), None)
    return f"tts.studio.{pack}" if pack else None


def queue_for(kind: JobKind, params: dict) -> str:
    """The Celery queue of a job."""
    if not get_settings().fleet:
        return QUEUE_OF_KIND[kind]
    if kind == JobKind.chat:
        return llm_queue(params.get("model") or get_settings().ollama_default_model)
    if kind == JobKind.audio_synthesize:
        return clone_queue(params) or studio_queue(params) or "tts"
    if kind == JobKind.audio_transcribe:
        return "stt"
    return comfy_queue(None if params.get("workflow") else params.get("template"))


def _workers(queue: str) -> str:
    """The queues served by the same workers: "llm", "comfy", "tts", "tts.studio" (its four packs)..."""
    parts = queue.split(".")
    return ".".join(parts[:2]) if parts[0] == "tts" else parts[0]


def behind_running(db, job) -> bool:
    """Whether a queued job waits for a server busy with another one: a client can tell a long wait
    from a job nobody will take. A running job whose server is gone (no heartbeat) doesn't count."""
    from datetime import timedelta

    from sqlalchemy import func, select

    from jarvis.db import Job, JobStatus, utcnow

    alive = utcnow() - timedelta(seconds=get_settings().lease_timeout_s)
    running = db.execute(select(Job.kind, Job.params).where(
        Job.status == JobStatus.running, func.coalesce(Job.heartbeat_at, Job.started_at) > alive))
    mine = _workers(queue_for(job.kind, job.params or {}))
    return any(_workers(queue_for(kind, params or {})) == mine for kind, params in running)


def with_default_models(kind: JobKind, params: dict) -> dict:
    """The parameters with the hub's defaults written in, for what the request leaves out (model,
    checkpoint, voice, Whisper size): every server runs exactly that, whatever its own defaults
    (it got the hub's when it joined; they may have changed since)."""
    from jarvis.engines import voices

    s = get_settings()
    if kind == JobKind.chat:
        return {**params, "model": params.get("model") or s.ollama_default_model}
    if kind == JobKind.audio_transcribe:
        return {**params, "model": params.get("model") or s.whisper_model}
    if kind == JobKind.audio_synthesize:
        if params.get("lines"):
            return {**params, "lines": [{**line, "voice": line.get("voice") or voices.server_default()}
                                        for line in params["lines"]]}
        return params if params.get("voices") else {**params, "voice": params.get("voice") or voices.server_default()}
    return _with_default_checkpoint(params)


def _with_default_checkpoint(params: dict) -> dict:
    """A ComfyUI job, and the other templates it uses (a short video's character and music)."""
    from jarvis.engines.comfyui import get_template, template_placeholders

    out = {k: _with_default_checkpoint(v) if k in ("character", "music") and isinstance(v, dict) else v
           for k, v in params.items()}
    if params.get("template") and not params.get("workflow"):
        template = get_template(params["template"])
        given = params.get("params") or {}
        if ("checkpoint" in template_placeholders(template["workflow"]) and not given.get("checkpoint")
                and not (template["meta"].get("defaults") or {}).get("checkpoint")):
            out["params"] = {**given, "checkpoint": get_settings().comfyui_default_checkpoint}
    return out


# ---------------------------------------------------------------- Redis


@lru_cache
def redis_client():
    import redis

    return redis.Redis.from_url(get_settings().redis_url, socket_timeout=3, socket_connect_timeout=3,
                                decode_responses=True)


def nodes() -> list[dict]:
    """The servers whose agent runs, as they published themselves."""
    r = redis_client()
    out = []
    for key in sorted(r.scan_iter(NODE_KEY.format(name="*"), count=100)):
        raw = r.get(key)
        if raw:
            try:
                out.append(json.loads(raw))
            except ValueError:
                pass
    return out


def offered() -> dict[str, list[str]]:
    """{queue: [servers offering it]}: servers whose version is the hub's only."""
    out: dict[str, list[str]] = {}
    for node in nodes():
        if node.get("version_ok") is False:
            continue
        for queue in node.get("queues") or []:
            out.setdefault(queue, []).append(node["name"])
    return out


def tts_voices() -> list[dict]:
    """The Piper voices of the servers offering tts (one per model or per speaker), each once, with the
    servers that have it."""
    out: dict[str, dict] = {}
    for node in nodes():
        queues = node.get("queues") or []
        if node.get("version_ok") is False:
            continue
        for voice in node.get("voices") or []:
            if not isinstance(voice, dict) or not voice.get("id"):
                continue
            clone = voice.get("engine") == "chatterbox"
            if (f"tts.clone.{slug(voice['id'][6:])}" in queues) if clone else ("tts" in queues):
                entry = out.setdefault(voice["id"], {**voice, "servers": []})
                entry["servers"].append(node["name"])
    return sorted(out.values(), key=lambda v: (v.get("model") or v["id"], v.get("speaker_id") or 0))


def studio_voices() -> list[dict]:
    """The studio voices of the packs offered, with the servers that offer them (every server has the
    same ones: jarvis/engines/studio.py)."""
    from jarvis.engines import studio

    queues = offered()
    servers = {pack: queues.get(f"tts.studio.{pack}") for pack in studio.PACKS}
    return [{**v, "servers": servers[v["engine"]]} for v in studio.voice_details() if servers[v["engine"]]]


def requested_voices(params: dict) -> list[str]:
    """The voices a text-to-speech job asks for (None: the default voice)."""
    if params.get("lines"):
        return [line.get("voice") for line in params["lines"]]
    if params.get("voices"):
        return list(params["voices"])
    return [params.get("voice")]


def check_voices(params: dict) -> None:
    """Fleet: refuse a Piper voice no server offers (servers publish theirs; older agents publish none,
    and then nothing is checked)."""
    published = {v["id"] for v in tts_voices()}
    if not published:
        return
    from jarvis.engines import voices

    for voice in requested_voices(params):
        voice = voice or voices.server_default()
        if voice.startswith(("kokoro:", "clone:")):
            continue
        if voice not in published:
            raise Unavailable(f"No server of the fleet offers the voice {voice!r}; see GET /api/v1/audio/voices")


class Unavailable(Exception):
    """No server of the fleet offers this queue."""


def check_job(kind: JobKind, params: dict) -> None:
    """Fleet mode: refuse a job no server can run (its queue, and for speech its voices)."""
    queue = queue_for(kind, params)
    check_offered(queue)
    if get_settings().fleet and kind == JobKind.audio_synthesize and queue == "tts":
        try:
            check_voices(params)
        except Unavailable:
            raise
        except Exception as e:
            raise Unavailable(f"Fleet state unavailable (Redis): {e}") from e


def check_offered(queue: str) -> None:
    """Fleet mode: refuse a job no server can run (else it would wait forever)."""
    if not get_settings().fleet:
        return
    try:
        servers = offered().get(queue)
    except Exception as e:  # Redis down: create_job reports it when enqueueing
        raise Unavailable(f"Fleet state unavailable (Redis): {e}") from e
    if not servers:
        what = (f"model {queue[4:]!r}" if queue.startswith("llm.") else
                "voice cloning" if queue == "tts.clone" else
                f"the cloned voice {queue[10:]!r}" if queue.startswith("tts.clone.") else
                f"the voices of the pack {queue[11:]!r}" if queue.startswith("tts.studio.") else
                "raw workflows" if queue == "comfy.raw" else
                f"template {queue[6:]!r}" if queue.startswith("comfy.") else queue)
        raise Unavailable(f"No server of the fleet offers {what} (queue {queue}); see GET /api/v1/fleet")


def pending(queue: str) -> int:
    """Jobs waiting in a queue (Celery's Redis list)."""
    return int(redis_client().llen(queue) or 0)


def publish_hub(version: str | None = None) -> str:
    """The hub's code version, which the agents' workers must run (refreshed every minute)."""
    from jarvis.code_version import code_version

    version = version or code_version(REPOSITORY, get_settings().workflows_dir)
    redis_client().set(HUB_KEY, json.dumps({"version": version, "updated_at": time.time()}), ex=600)
    return version


def mark_busy(node: str, job_id: str, ttl: float = 90) -> None:
    """A worker runs this job (the agent never stops a busy worker); kept up by the heartbeat."""
    r = redis_client()
    key = BUSY_KEY.format(node=node)
    r.zadd(key, {job_id: time.time() + ttl})
    r.expire(key, int(ttl) + 60)


def unmark_busy(node: str, job_id: str) -> None:
    r = redis_client()
    r.zrem(BUSY_KEY.format(node=node), job_id)
    r.delete(JOB_KEY.format(id=job_id))   # done: off the windows' lists


def job_card(job_id: str, fresh: bool = False, **fields) -> None:
    """What a fleet node's window shows of a job: its kind, queue, times, worker and progress. Never
    its content (prompt, files, client) nor its lease token: any server of the fleet can read it.
    fresh: a new card (a job queued again); else the fields given (not None) are merged in."""
    r = redis_client()
    key = JOB_KEY.format(id=job_id)
    card = {} if fresh else json.loads(r.get(key) or "{}")
    card.update({k: v for k, v in fields.items() if v is not None})
    r.set(key, json.dumps(card), ex=JOB_CARD_TTL)
