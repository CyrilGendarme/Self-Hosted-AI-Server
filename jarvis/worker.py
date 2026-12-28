"""Celery app and the job runner: one task, routed to the queue of the job's engine.

Queues (one worker pool each, see compose.yaml):
    llm    Ollama               (async chat)
    comfy  ComfyUI              (images, edits, video): concurrency 1, the GPU does one at a time
    audio  faster-whisper/Piper/Kokoro (runs in the worker itself, CPU)
Fleet mode: one queue per model / workflow instead (jarvis/fleet.py), run by the servers' agents.

Each dispatch carries a lease token: a worker runs a job only by claiming it with that token, keeps
the lease alive (heartbeat) and writes only while the token is its own. A job whose server vanished
is dispatched again by the hub (jarvis/leases.py) with a new token: the former worker, if it comes
back, writes nothing.
"""

import logging
import math
import mimetypes
import socket
import tempfile
import threading
import time
import wave
from datetime import timezone
from io import BytesIO
from pathlib import Path, PurePosixPath

from celery import Celery
from celery.signals import worker_init

from jarvis.config import get_settings
from sqlalchemy import update
from sqlalchemy.orm import lazyload

from jarvis.db import Job, JobKind, JobStatus, get_sessionmaker, init_db, utcnow
from jarvis.engines import EngineError
from jarvis.storage import file_url, get_storage, job_grants, job_grants_for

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
    """Dispatch a committed job with its lease token (set and committed by the caller first: in
    eager mode the task runs inside this call)."""
    from jarvis.fleet import queue_for

    kwargs = {}
    if settings.fleet:  # the AI servers hold no S3 key: this job's own signed URLs (None: not S3)
        kwargs["grants"] = job_grants_for(job.id, input_keys(job.params or {}))
    queue = queue_for(job.kind, job.params or {})
    res = run_job.apply_async(args=[job.id, job.lease_token], kwargs=kwargs, queue=queue)
    if settings.fleet:
        try:
            from jarvis.fleet import job_card

            created = job.created_at or utcnow()
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            job_card(job.id, fresh=True, kind=job.kind.value, queue=queue, submitted=created.timestamp())
        except Exception:  # only the windows' view: never fails the job
            pass
    return res.id


def input_keys(p: dict) -> list[str]:
    """The stored files a job reads: the edited image or the audio, a profile's references, the
    reference clips of cloned voices; for a short video, its voice-over (written by another job) and its
    music's reference track."""
    keys = list((p.get("input_keys") or {}).values())
    keys += list(((p.get("music") or {}).get("input_keys") or {}).values())
    if isinstance(p.get("voice_over"), dict) and p["voice_over"].get("key"):
        keys.append(p["voice_over"]["key"])
    keys += [ref["key"] for ref in (p.get("references") or {}).values() if isinstance(ref, dict) and ref.get("key")]
    if p.get("input_key"):
        keys.append(p["input_key"])
    return sorted(set(keys))


def node_name() -> str:
    return settings.node_name or socket.gethostname()


# ---------------------------------------------------------------- helpers


class JobContext:
    def __init__(self, job_id: str, token: str | None = None):
        self.job_id = job_id
        self.token = token  # None: a message queued before leases (runs as before)
        self.Session = get_sessionmaker()
        self.lost = False
        self.progress = None   # the last one written: the heartbeat copies it to the job's card

    def load(self) -> Job | None:
        with self.Session() as db:
            # Not its feedback (never read here): fleet workers' database role reads the jobs table only
            return db.get(Job, self.job_id, options=[lazyload(Job.feedback)])

    def _mine(self):
        """The rows this worker may write: its job, while the lease is its own."""
        cond = [Job.id == self.job_id]
        if self.token:
            cond.append(Job.lease_token == self.token)
        return cond

    def update(self, **fields) -> None:
        if self.lost:
            return
        if fields.get("progress") is not None:
            self.progress = fields["progress"]
        with self.Session() as db:
            done = db.execute(update(Job).where(*self._mine()).values(**fields))
            db.commit()
        if self.token and done.rowcount == 0:
            self.lost = True  # dispatched again elsewhere: write nothing more

    def claim(self) -> bool:
        """Start the job if this dispatch is still the current one and nobody started it."""
        if not self.token:
            self.update(status=JobStatus.running, started_at=utcnow(), error=None, node=node_name())
            return True
        with self.Session() as db:
            done = db.execute(update(Job).where(*self._mine(), Job.status == JobStatus.queued).values(
                status=JobStatus.running, started_at=utcnow(), heartbeat_at=utcnow(), error=None,
                node=node_name()))
            db.commit()
        if done.rowcount == 1 and settings.fleet:
            try:
                from jarvis.fleet import job_card, mark_busy

                if settings.node_name:  # seen as running from now on, not from its first heartbeat
                    mark_busy(settings.node_name, self.job_id, ttl=settings.heartbeat_s * 4)
                job_card(self.job_id, started=time.time(), node=node_name())
            except Exception:  # only the windows' view
                pass
        return done.rowcount == 1

    def heartbeat(self) -> bool:
        """Renew the lease; False once it is lost (cancelled, or dispatched again elsewhere)."""
        with self.Session() as db:
            done = db.execute(update(Job).where(*self._mine(), Job.status == JobStatus.running)
                              .values(heartbeat_at=utcnow()))
            db.commit()
        if done.rowcount == 0:
            self.lost = True
        elif settings.node_name:
            try:
                from jarvis.fleet import job_card, mark_busy

                mark_busy(settings.node_name, self.job_id, ttl=settings.heartbeat_s * 4)
                job_card(self.job_id, node=settings.node_name, beat=time.time(), progress=self.progress)
            except Exception:  # Redis hiccup: the next beat tries again
                pass
        return not self.lost

    def is_cancelled(self) -> bool:
        if self.lost:
            return True
        job = self.load()
        lost = job is not None and self.token is not None and job.lease_token != self.token
        return job is None or job.status == JobStatus.cancelled or lost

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
    """Stored files the workflow reads (the edited image, a profile's reference images or track) sent to ComfyUI:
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


def _await_job(ctx: JobContext, job_id: str, what: str, timeout: float = 3600) -> Job:
    """Wait for another job (the voice-over of a short video) to succeed."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if ctx.is_cancelled():
            raise EngineError("Cancelled")
        with ctx.Session() as db:
            other = db.get(Job, job_id, options=[lazyload(Job.feedback)])
        if other is None:
            raise EngineError(f"{what}: job {job_id} not found")
        if other.status == JobStatus.succeeded:
            return other
        if other.status in (JobStatus.failed, JobStatus.cancelled):
            raise EngineError(f"{what} {other.status.value}: {other.error or 'no detail'} (job {job_id})")
        time.sleep(3)
    raise EngineError(f"{what}: job {job_id} not finished after {timeout / 60:.0f} min")


def _wav_seconds(data: bytes) -> float:
    with wave.open(BytesIO(data), "rb") as w:
        return w.getnframes() / w.getframerate()


SHORT_MAX_SECONDS = 300


def _short_video(ctx: JobContext, p: dict) -> dict:
    """A vertical short: the voice-over (another job) awaited first, as its length sets the video's; then
    clips of the video template, each starting from the last frame of the one before (the first from the
    profile's character, or from the text), scaled to the output size; the music; all joined in one MP4.

    Shots: chained clips drift (colours, details) a little more at each step, so every `shot_clips` clips,
    and at each new scene, a shot starts again from the anchor: the character image, or the first frame of
    the first clip. shot_clips 0: one continuous shot."""
    from jarvis.engines.comfyui import (ComfyUIClient, build_from_template, build_short_assembly, chain_clip,
                                        get_template)

    client = ComfyUIClient()
    tag = ctx.job_id[:8]
    seconds, voice_seconds, voice_name = float(p["seconds"]), None, None
    if p.get("voice_over"):
        ctx.update(progress=0.0, result={"step": "voice-over"})
        done = _await_job(ctx, p["voice_over"]["job"], "Voice-over")
        files = (done.result or {}).get("files") or []
        key = next((f["key"] for f in files if f.get("key") == p["voice_over"]["key"]), None) or (files[0]["key"] if files else None)
        if not key:
            raise EngineError(f"Voice-over job {p['voice_over']['job']} has no audio file")
        data = get_storage().get_bytes(key)
        voice_seconds = _wav_seconds(data)
        seconds = max(seconds, voice_seconds + p.get("voice_delay", 0.5) + 0.7)
        if seconds > SHORT_MAX_SECONDS:
            raise EngineError(f"The voice-over lasts {voice_seconds:.0f} s: a short video is at most "
                              f"{SHORT_MAX_SECONDS} s (shorten the script)")
        voice_name = client.upload_image(data, f"{tag}_voice.wav")

    template, base = p["template"], dict(p.get("params") or {})
    defaults = get_template(template)["meta"].get("defaults", {})
    frames, fps = int(base.get("frames") or defaults.get("frames", 49)), float(base.get("fps") or defaults.get("fps", 24))
    if frames < 5:
        raise EngineError("A clip needs at least 5 frames")
    # Clips as if all chained (each adds frames - 1); a new shot keeps its first frame: one more
    clips = 1 + max(0, math.ceil((math.ceil(seconds * fps) - frames) / (frames - 1)))
    scenes, seed = p["scenes"], int(base.get("seed") or 0)
    shot_clips = int(p.get("shot_clips", 2))
    scene_of = [i * len(scenes) // clips for i in range(clips)]
    new_shots, shot = [], 0
    for i in range(clips):
        new = i == 0 or scene_of[i] != scene_of[i - 1] or bool(shot_clips and i - shot >= shot_clips)
        shot = i if new else shot
        new_shots.append(new)
    total = sum(frames if new else frames - 1 for new in new_shots) / fps
    out_w, out_h = p.get("output") or (1080, 1920)
    steps = clips + (1 if p.get("music") else 0) + 1
    uploaded = _upload_inputs(ctx, client, p)
    bank = [uploaded[k] for k in sorted((k for k in uploaded if k.startswith("shot_")), key=lambda k: int(k[5:]))]
    bank = bank or ([uploaded["reference_1"]] if uploaded.get("reference_1") else [])   # jobs queued before banks
    anchor = bank[0] if bank else None
    result = {}
    if anchor is None and p.get("character"):  # no character image: drawn first (a clean start frame)
        c = p["character"]
        ctx.update(progress=0.0, result={"step": "character"})
        try:
            outputs = client.run(build_from_template(c["template"], {**c.get("params", {}), "seed": seed}),
                                 is_cancelled=ctx.is_cancelled)
            name, data = next((n, d) for n, d in outputs if n.lower().endswith((".png", ".jpg", ".webp")))
            result["character"] = ctx.store(f"character{PurePosixPath(name).suffix}", data)
            anchor = client.upload_image(data, f"{tag}_character{PurePosixPath(name).suffix}")
            bank = [anchor]
        except (EngineError, StopIteration) as e:
            if ctx.is_cancelled():
                raise EngineError("Cancelled") from e
            result["character_skipped"] = str(e) or "ComfyUI returned no image"
    start, names, used, shot_no = anchor, [], [], -1
    for i, new_shot in enumerate(new_shots):
        ctx.update(progress=i / steps, result={"step": "clip", "clip": i + 1, "of": clips})
        if new_shot:  # from the next image of the bank (the character's poses, scenes), in turn
            shot_no += 1
            start = bank[shot_no % len(bank)] if bank else anchor
        prompt = scenes[scene_of[i]]
        wf = build_from_template(template, {**base, "prompt": prompt, "seed": seed + i, "frames": frames,
                                            "reference_1": start})
        outputs = client.run(chain_clip(wf, frames, out_w, out_h, drop_first=not new_shot, prefix=f"jarvis/short_{tag}",
                                        save_first=anchor is None),
                             is_cancelled=ctx.is_cancelled)
        video = next((d for n, d in outputs if n.lower().endswith((".mp4", ".webm", ".mov"))), None)
        last = next((d for n, d in outputs if n.lower().endswith(".png") and "_first" not in n), None)
        first = next((d for n, d in outputs if n.lower().endswith(".png") and "_first" in n), None)
        if video is None or last is None:
            raise EngineError(f"Clip {i + 1}: ComfyUI returned no video or no last frame")
        names.append(client.upload_image(video, f"{tag}_clip_{i:03}.mp4"))
        start = client.upload_image(last, f"{tag}_last_{i:03}.png")
        if anchor is None and first is not None:
            anchor = client.upload_image(first, f"{tag}_anchor.png")
        used.append({"clip": i + 1, "prompt": prompt, "seed": seed + i, "new_shot": new_shot})

    result.update(template=template, seconds=round(total, 2), clips=clips, size=[out_w, out_h], seed=seed, scenes=used)
    music_name = None
    if p.get("music"):
        ctx.update(progress=clips / steps, result={"step": "music"})
        m = p["music"]
        try:
            refs = {param: client.upload_image(get_storage().get_bytes(k), f"{tag}_music_{param}_{PurePosixPath(k).name}")
                    for param, k in (m.get("input_keys") or {}).items()}
            outputs = client.run(build_from_template(m["template"], {**m.get("params", {}), **refs,
                                                                     "duration": math.ceil(total) + 1}),
                                 is_cancelled=ctx.is_cancelled)
            name, data = next((n, d) for n, d in outputs if n.lower().endswith((".mp3", ".flac", ".wav", ".opus", ".ogg")))
            music_name = client.upload_image(data, f"{tag}_music{PurePosixPath(name).suffix}")
        except (EngineError, StopIteration) as e:
            if ctx.is_cancelled():
                raise EngineError("Cancelled") from e
            result["music_skipped"] = str(e) or "ComfyUI returned no audio"
    ctx.update(progress=(steps - 1) / steps, result={"step": "assembly"})
    outputs = client.run(build_short_assembly(names, total, voice_name, music_name, p.get("music_db", -14),
                                              p.get("voice_delay", 0.5), prefix=f"jarvis/short_{tag}"),
                         is_cancelled=ctx.is_cancelled)
    name, data = outputs[-1]
    result["video"] = ctx.store(f"short{PurePosixPath(name).suffix or '.mp4'}", data, "video/mp4")
    result["files"] = [result["video"]] + ([result["character"]] if result.get("character") else [])
    result["music"] = music_name is not None
    if p.get("voice_over"):
        result.update(voice_job=p["voice_over"]["job"], voice_seconds=round(voice_seconds, 2))
    return result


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


def _clone(text: str, voice: str, p: dict) -> bytes:
    """A cloned voice: its reference travels with the job (a stored file) or is kept on this server."""
    from jarvis.engines import chatterbox

    ref = (p.get("references") or {}).get(voice)
    language = p.get("language") or (ref or {}).get("language")
    with tempfile.TemporaryDirectory() as tmp:
        if ref:
            path = Path(tmp) / "reference.wav"
            path.write_bytes(get_storage().get_bytes(ref["key"]))
        else:
            path = chatterbox.local_reference(voice.removeprefix("clone:"))
            language = language or next((v["language"] for v in chatterbox.local_voices()
                                         if v["id"] == voice), None)
        if not language:
            raise EngineError(f"{voice}: say which language to speak (language: fr, en...)")
        return chatterbox.synthesize(text, language, path, exaggeration=p.get("exaggeration") or 0.5,
                                     cfg_weight=0.5 if p.get("cfg_weight") is None else p["cfg_weight"])


def _speak(text: str, voice: str | None, p: dict, strict: bool = True, progress=None) -> tuple[bytes, str]:
    """One clip in one voice. speaker_id only exists for Piper: with several voices it is skipped for Kokoro.
    progress(0 to 1): called along the way by the studio voices, which can take hours."""
    from jarvis.engines import studio, voices

    voice = voice or voices.server_default()
    if studio.pack_of(voice):
        return studio.synthesize(text, voice, progress=progress), voice
    if voice.startswith("clone:"):
        return _clone(text, voice, p), voice
    if voice.startswith("kokoro:"):
        if strict and p.get("speaker_id") is not None:
            raise EngineError("speaker_id is only supported by Piper voices")
        from jarvis.engines import kokoro

        wav = kokoro.synthesize(text, voice=voice.removeprefix("kokoro:"),
                                speed=1.0 / (p.get("length_scale") or 1.0))
        return wav, voice
    from jarvis.engines import piper

    wav = piper.synthesize(text, voice=voice, length_scale=p.get("length_scale"), speaker_id=p.get("speaker_id"))
    return wav, voice


def _voice_file(voice: str) -> str:
    return "speech_" + "".join(c if c.isalnum() or c in "-_." else "_" for c in voice) + ".wav"


def _part_progress(ctx: JobContext, part: int, parts: int):
    """The progress(0 to 1) of one part among several, written on the job; stops a cancelled job."""
    def progress(done: float) -> None:
        if ctx.is_cancelled():
            raise EngineError("Cancelled")
        ctx.update(progress=(part + done) / parts)
    return progress


def _synthesize(ctx: JobContext, p: dict) -> dict:
    if p.get("lines"):  # dialogue: one voice per line, joined
        from jarvis.engines import wav as wavtools

        clips, lines = [], []
        for i, line in enumerate(p["lines"]):
            if ctx.is_cancelled():
                raise EngineError("Cancelled")
            ctx.update(progress=i / len(p["lines"]))
            clip, used = _speak(line["text"], line.get("voice"), p, strict=False,
                                progress=_part_progress(ctx, i, len(p["lines"])))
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
            clip, used = _speak(p["text"], voice, p, strict=False,
                                progress=_part_progress(ctx, i, len(p["voices"])))
            files.append(ctx.store(_voice_file(used), clip, "audio/wav"))
            used_voices.append(used)
        return {"files": files, "voices": used_voices}
    wav, used_voice = _speak(p["text"], p.get("voice"), p, progress=_part_progress(ctx, 0, 1))
    return {"files": [ctx.store("speech.wav", wav, "audio/wav")], "voice": used_voice}


HANDLERS = {
    JobKind.chat: _chat,
    JobKind.image_generate: _comfy,
    JobKind.image_edit: _comfy,
    JobKind.video_generate: _comfy,
    JobKind.audio_transcribe: _transcribe,
    JobKind.audio_synthesize: _synthesize,
    JobKind.storyboard: _storyboard,
    JobKind.music_generate: _comfy,
    JobKind.short_video: _short_video,
}


class _Heartbeat(threading.Thread):
    """Renews the job's lease every heartbeat_s while the handler runs."""

    def __init__(self, ctx: JobContext):
        super().__init__(daemon=True, name=f"heartbeat-{ctx.job_id[:8]}")
        self.ctx, self.done = ctx, threading.Event()

    def run(self):
        while not self.done.wait(settings.heartbeat_s):
            try:
                if not self.ctx.heartbeat():
                    log.warning("Job %s: lease lost (cancelled or dispatched again): stopping", self.ctx.job_id)
                    return
            except Exception as e:  # database unreachable for a moment: next beat
                log.warning("Job %s: heartbeat failed: %s", self.ctx.job_id, e)


@celery_app.task(name="jarvis.run_job", bind=True)
def run_job(self, job_id: str, token: str | None = None, grants: dict | None = None) -> str:
    job_grants.set(grants)  # a fleet server's access to the storage for this job (storage.py)
    ctx = JobContext(job_id, token)
    try:
        job = ctx.load()
        if job is None:
            log.warning("Job %s not found", job_id)
            return "missing"
        if job.status in (JobStatus.cancelled, JobStatus.succeeded):
            return job.status.value
        claimed = ctx.claim()
    except Exception as e:  # database unreachable before the job started: the message again, later
        log.warning("Job %s: not started (%s): retried in 15 s", job_id, e)
        raise self.retry(exc=e, countdown=15, max_retries=20)
    if not claimed:
        # A redelivered or outdated dispatch: another one owns the job
        log.info("Job %s: not claimed (dispatch %s is not the current one, or it already runs)", job_id, token)
        return "skipped"

    beat = _Heartbeat(ctx) if token else None
    if beat:
        beat.start()
    try:
        return _run(ctx, job)
    finally:
        if beat:
            beat.done.set()
        if settings.node_name:
            try:
                from jarvis.fleet import unmark_busy

                unmark_busy(settings.node_name, job_id)
            except Exception:
                pass
        rest_after_job()


def rest_after_job() -> None:
    """A fleet server set to rest between jobs: the result is saved, the next job waits (this task is not
    over, and the worker reserves nothing more: acks late, prefetch 1)."""
    rest = settings.rest_after_job_s
    if rest > 0 and settings.fleet and not settings.celery_eager:
        log.info("Resting %.0f s before the next job (rest_between_jobs_s)", rest)
        time.sleep(rest)


def _run(ctx: JobContext, job: Job) -> str:
    job_id = job.id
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
    # The hub owns the schema: fleet workers (restricted database role) don't touch it
    if not settings.node_name:
        init_db()
