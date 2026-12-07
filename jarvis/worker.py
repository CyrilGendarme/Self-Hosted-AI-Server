"""Celery app and the job runner: one task, routed to the queue of the job's engine.

Queues (one worker pool each, see compose.yaml):
    llm    Ollama               (async chat)
    comfy  ComfyUI              (images, edits, video): concurrency 1, the GPU does one at a time
    audio  faster-whisper/Piper (runs in the worker itself, CPU)
"""

import logging
import mimetypes
import tempfile
from pathlib import Path, PurePosixPath

from celery import Celery
from celery.signals import worker_init

from jarvis.config import get_settings
from jarvis.db import QUEUE_OF_KIND, Job, JobKind, JobStatus, get_sessionmaker, init_db, utcnow
from jarvis.engines import EngineError
from jarvis.storage import file_url, get_storage

log = logging.getLogger("jarvis.worker")

settings = get_settings()
# No result backend: the jobs table is the source of truth for status and results
celery_app = Celery("jarvis", broker=settings.redis_url)
celery_app.conf.update(
    task_acks_late=True,               # a job whose worker dies is redelivered
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,      # long jobs: don't reserve more than one
    task_always_eager=settings.celery_eager,
    broker_connection_retry_on_startup=True,
    task_ignore_result=True,
)


def enqueue(job: Job) -> str:
    queue = QUEUE_OF_KIND[job.kind]
    res = run_job.apply_async(args=[job.id], queue=queue)
    return res.id


# ---------------------------------------------------------------- helpers


class JobContext:
    def __init__(self, job_id: str):
        self.job_id = job_id
        self.Session = get_sessionmaker()

    def load(self) -> Job | None:
        with self.Session() as db:
            return db.get(Job, self.job_id)

    def update(self, **fields) -> None:
        with self.Session() as db:
            job = db.get(Job, self.job_id)
            if job is None:
                return
            for k, v in fields.items():
                setattr(job, k, v)
            db.commit()

    def is_cancelled(self) -> bool:
        job = self.load()
        return job is None or job.status == JobStatus.cancelled

    def store(self, filename: str, data: bytes, content_type: str | None = None) -> dict:
        name = PurePosixPath(filename.replace("\\", "/")).name
        key = get_storage().put_bytes(f"jobs/{self.job_id}/{name}", data, content_type)
        return {
            "key": key,
            "url": file_url(key),
            "filename": name,
            "content_type": content_type or mimetypes.guess_type(name)[0] or "application/octet-stream",
            "size": len(data),
        }


# ---------------------------------------------------------------- handlers


def _chat(ctx: JobContext, p: dict) -> dict:
    from jarvis.engines.ollama import OllamaClient

    return OllamaClient().chat(p["messages"], model=p.get("model"), options=p.get("options"),
                               system=p.get("system"), think=p.get("think"))


def _comfy(ctx: JobContext, p: dict) -> dict:
    from jarvis.engines.comfyui import ComfyUIClient, build_from_template

    client = ComfyUIClient()
    params = dict(p.get("params") or {})
    if p.get("input_key"):  # image edit: send the stored input image to ComfyUI first
        data = get_storage().get_bytes(p["input_key"])
        params["input_image"] = client.upload_image(data, f"{ctx.job_id}_{PurePosixPath(p['input_key']).name}")

    workflow = p.get("workflow") or build_from_template(p["template"], params)

    def on_progress(position):
        ctx.update(progress=0.0 if position else None, result={"queue_position": position})

    outputs = client.run(workflow, on_progress=on_progress, is_cancelled=ctx.is_cancelled)
    files = [ctx.store(f"{i:02}_{name}", data) for i, (name, data) in enumerate(outputs)]
    return {"files": files, "template": p.get("template"), "seed": workflow_seed(workflow)}


def workflow_seed(workflow: dict):
    for node in workflow.values():
        if isinstance(node, dict) and "seed" in node.get("inputs", {}):
            return node["inputs"]["seed"]
    return None


def _transcribe(ctx: JobContext, p: dict) -> dict:
    from jarvis.engines import whisper

    data = get_storage().get_bytes(p["input_key"])
    suffix = Path(p["input_key"]).suffix or ".bin"
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"input{suffix}"
        path.write_bytes(data)
        out = whisper.transcribe(path, language=p.get("language"), model=p.get("model"),
                                 task=p.get("task", "transcribe"), word_timestamps=p.get("word_timestamps", False))
    out["files"] = [
        ctx.store("transcript.txt", out["text"].encode(), "text/plain; charset=utf-8"),
        ctx.store("transcript.srt", whisper.to_srt(out["segments"]).encode(), "application/x-subrip"),
    ]
    return out


def _synthesize(ctx: JobContext, p: dict) -> dict:
    from jarvis.engines import piper

    wav = piper.synthesize(p["text"], voice=p.get("voice"), length_scale=p.get("length_scale"),
                           speaker_id=p.get("speaker_id"))
    return {"files": [ctx.store("speech.wav", wav, "audio/wav")], "voice": p.get("voice") or settings.piper_default_voice}


HANDLERS = {
    JobKind.chat: _chat,
    JobKind.image_generate: _comfy,
    JobKind.image_edit: _comfy,
    JobKind.video_generate: _comfy,
    JobKind.audio_transcribe: _transcribe,
    JobKind.audio_synthesize: _synthesize,
}


@celery_app.task(name="jarvis.run_job", bind=True)
def run_job(self, job_id: str) -> str:
    ctx = JobContext(job_id)
    job = ctx.load()
    if job is None:
        log.warning("Job %s not found", job_id)
        return "missing"
    if job.status in (JobStatus.cancelled, JobStatus.succeeded):
        return job.status.value

    ctx.update(status=JobStatus.running, started_at=utcnow(), error=None)
    try:
        result = HANDLERS[job.kind](ctx, job.params or {})
    except EngineError as e:
        if ctx.is_cancelled():
            return "cancelled"
        ctx.update(status=JobStatus.failed, error=str(e), finished_at=utcnow())
        return "failed"
    except Exception as e:  # unexpected: keep the trace in the worker's log
        log.exception("Job %s crashed", job_id)
        ctx.update(status=JobStatus.failed, error=f"{type(e).__name__}: {e}", finished_at=utcnow())
        return "failed"

    if ctx.is_cancelled():
        return "cancelled"
    ctx.update(status=JobStatus.succeeded, result=result, progress=1.0, finished_at=utcnow())
    return "succeeded"


@worker_init.connect
def _setup(**kwargs):
    init_db()
