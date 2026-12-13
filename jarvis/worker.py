"""Celery app and the job runner: one task, routed to the queue of the job's engine.

Queues (one worker pool each, see compose.yaml):
    llm    Ollama               (async chat)
    comfy  ComfyUI              (images, edits, video): concurrency 1, the GPU does one at a time
    audio  faster-whisper/Piper/Kokoro (runs in the worker itself, CPU)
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


def _upload_inputs(ctx: JobContext, client, p: dict) -> dict:
    """Stored images the workflow reads (the edited image, a profile's references) sent to ComfyUI:
    {template parameter: name in ComfyUI's input folder}."""
    keys = dict(p.get("input_keys") or {})
    if p.get("input_key"):  # jobs queued before input_keys
        keys.setdefault("input_image", p["input_key"])
    return {param: client.upload_image(get_storage().get_bytes(key), f"{ctx.job_id}_{param}_{PurePosixPath(key).name}")
            for param, key in keys.items()}


def _comfy(ctx: JobContext, p: dict) -> dict:
    from jarvis.engines.comfyui import ComfyUIClient, build_from_template

    client = ComfyUIClient()
    params = {**(p.get("params") or {}), **_upload_inputs(ctx, client, p)}
    workflow = p.get("workflow") or build_from_template(p["template"], params)

    def on_progress(position):
        ctx.update(progress=0.0 if position else None, result={"queue_position": position})

    outputs = client.run(workflow, on_progress=on_progress, is_cancelled=ctx.is_cancelled)
    files = [ctx.store(f"{i:02}_{name}", data) for i, (name, data) in enumerate(outputs)]
    return {"files": files, "template": p.get("template"), "seed": workflow_seed(workflow)}


def workflow_seed(workflow: dict):
    for node in workflow.values():
        inputs = node.get("inputs", {}) if isinstance(node, dict) else {}
        for k in ("seed", "noise_seed"):
            if k in inputs:
                return inputs[k]
    return None


def _storyboard(ctx: JobContext, p: dict) -> dict:
    """Every scene through the same template, style and references, then the scenes as one MP4."""
    from jarvis.engines.comfyui import ComfyUIClient, build_from_template, build_slideshow

    client = ComfyUIClient()
    base = {**(p.get("params") or {}), **_upload_inputs(ctx, client, p)}
    scenes, video = p["scenes"], p.get("video") or {}
    want_video = bool(video.get("enabled")) and client.has_node("VHS_VideoCombine")
    steps = len(scenes) + (1 if want_video else 0)
    files, out_scenes, frames, size = [], [], [], None
    for i, sc in enumerate(scenes, 1):
        ctx.update(progress=(i - 1) / steps, result={"scene": i, "of": len(scenes)})
        workflow = build_from_template(p["template"], {**base, "prompt": sc["prompt"], "seed": sc["seed"]})
        outputs = client.run(workflow, is_cancelled=ctx.is_cancelled)
        if not outputs:
            raise EngineError(f"Scene {i}: ComfyUI returned no image")
        name, data = outputs[0]
        f = ctx.store(f"scene_{i:02}{PurePosixPath(name).suffix or '.png'}", data)
        files.append(f)
        out_scenes.append({"index": i, "prompt": sc.get("request_prompt", sc["prompt"]), "seed": sc["seed"],
                           "seconds": sc["seconds"], "file": f["url"]})
        if want_video:
            frames.append((client.upload_image(data, f"{ctx.job_id}_scene_{i:02}.png"), sc["seconds"]))
            size = size or _png_size(data)
    result = {"scenes": out_scenes, "files": files, "template": p["template"]}
    if want_video:
        ctx.update(progress=len(scenes) / steps, result={"scene": "video"})
        w, h = size or (base.get("width", 1024), base.get("height", 1024))
        outputs = client.run(build_slideshow(frames, w, h, int(video.get("fps", 8)), video.get("background", "#ffffff")),
                             is_cancelled=ctx.is_cancelled)
        if outputs:
            name, data = outputs[-1]
            result["video"] = ctx.store(f"storyboard{PurePosixPath(name).suffix or '.mp4'}", data)
            files.append(result["video"])
    elif video.get("enabled"):
        result["video_skipped"] = "ComfyUI has no VideoHelperSuite nodes (install with --video)"
    return result


def _png_size(data: bytes) -> tuple[int, int] | None:
    """Width and height from a PNG header (no image library in the workers)."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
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


def _speak(text: str, voice: str | None, p: dict, strict: bool = True) -> tuple[bytes, str]:
    """One clip in one voice. speaker_id only exists for Piper: with several voices it is skipped for Kokoro."""
    if voice and voice.startswith("kokoro:"):
        if strict and p.get("speaker_id") is not None:
            raise EngineError("speaker_id is only supported by Piper voices")
        from jarvis.engines import kokoro

        wav = kokoro.synthesize(text, voice=voice.removeprefix("kokoro:"),
                                speed=1.0 / (p.get("length_scale") or 1.0))
        return wav, voice
    from jarvis.engines import piper

    wav = piper.synthesize(text, voice=voice, length_scale=p.get("length_scale"), speaker_id=p.get("speaker_id"))
    return wav, voice or settings.piper_default_voice


def _voice_file(voice: str) -> str:
    return "speech_" + "".join(c if c.isalnum() or c in "-_." else "_" for c in voice) + ".wav"


def _synthesize(ctx: JobContext, p: dict) -> dict:
    if p.get("lines"):  # dialogue: one voice per line, joined
        from jarvis.engines import wav as wavtools

        clips, lines = [], []
        for i, line in enumerate(p["lines"]):
            if ctx.is_cancelled():
                raise EngineError("Cancelled")
            ctx.update(progress=i / len(p["lines"]))
            clip, used = _speak(line["text"], line.get("voice"), p, strict=False)
            clips.append(clip)
            lines.append({"voice": used, "text": line["text"]})
        joined, spans = wavtools.join(clips, p.get("pause_ms", 300))
        for line, (start, end) in zip(lines, spans):
            line.update(start=start, end=end)
        return {"files": [ctx.store("speech.wav", joined, "audio/wav")], "lines": lines,
                "voices": sorted({line["voice"] for line in lines})}
    if p.get("voices"):  # the same text in each voice
        files, used_voices = [], []
        for i, voice in enumerate(p["voices"]):
            if ctx.is_cancelled():
                raise EngineError("Cancelled")
            ctx.update(progress=i / len(p["voices"]))
            clip, used = _speak(p["text"], voice, p, strict=False)
            files.append(ctx.store(_voice_file(used), clip, "audio/wav"))
            used_voices.append(used)
        return {"files": files, "voices": used_voices}
    wav, used_voice = _speak(p["text"], p.get("voice"), p)
    return {"files": [ctx.store("speech.wav", wav, "audio/wav")], "voice": used_voice}


HANDLERS = {
    JobKind.chat: _chat,
    JobKind.image_generate: _comfy,
    JobKind.image_edit: _comfy,
    JobKind.video_generate: _comfy,
    JobKind.audio_transcribe: _transcribe,
    JobKind.audio_synthesize: _synthesize,
    JobKind.storyboard: _storyboard,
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
