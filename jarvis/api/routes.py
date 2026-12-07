"""/api/v1 endpoints."""

import json
import time
import uuid
from pathlib import PurePosixPath

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from jarvis.api.schemas import (
    ChatRequest, ChatResponse, ImageGenerateRequest, JobList, JobOut, SynthesizeRequest, VideoGenerateRequest,
)
from jarvis.auth import require_api_key
from jarvis.config import get_settings
from jarvis.db import ApiKey, Job, JobKind, JobStatus, get_db, utcnow
from jarvis.engines import EngineError
from jarvis.engines.comfyui import ComfyUIClient, TemplateError, get_template, list_templates
from jarvis.engines.ollama import OllamaClient
from jarvis.storage import StorageError, get_storage, guess_type, safe_key

router = APIRouter(prefix="/api/v1")

IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/bmp"}


# ---------------------------------------------------------------- jobs plumbing


def job_out(job: Job) -> JobOut:
    return JobOut.model_validate(
        {**{c: getattr(job, c) for c in JobOut.model_fields if c != "status_url"},
         "status_url": f"/api/v1/jobs/{job.id}"}
    )


def create_job(db: Session, key: ApiKey, kind: JobKind, params: dict, job_id: str | None = None) -> Job:
    from jarvis.worker import enqueue

    job = Job(kind=kind, params=params, api_key_id=key.id)
    if job_id:
        job.id = job_id
    db.add(job)
    db.commit()
    try:
        job.celery_task_id = enqueue(job)
    except Exception as e:  # Redis down
        job.status, job.error, job.finished_at = JobStatus.failed, f"Queue unavailable: {e}", utcnow()
        db.commit()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Job queue unavailable (Redis)") from e
    db.commit()
    db.refresh(job)
    return job


def owned_job(db: Session, key: ApiKey, job_id: str) -> Job:
    job = db.get(Job, job_id)
    if job is None or (job.api_key_id != key.id and not key.is_admin):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found")
    return job


async def save_upload(upload: UploadFile, job_id: str, allowed_prefix: tuple[str, ...]) -> str:
    ctype = upload.content_type or guess_type(upload.filename or "")
    if not ctype.startswith(allowed_prefix):
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, f"Unsupported file type {ctype}")
    data = await upload.read()
    if len(data) > get_settings().max_upload_bytes:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "File too large")
    if not data:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Empty file")
    name = PurePosixPath((upload.filename or "input").replace("\\", "/")).name or "input"
    return get_storage().put_bytes(f"jobs/{job_id}/input/{name}", data, ctype)


def _check_template(name: str, kind: JobKind) -> None:
    try:
        tpl = get_template(name)
    except TemplateError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e
    tpl_kind = tpl["meta"].get("kind")
    if tpl_kind and tpl_kind != kind.value:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Template {name!r} is for {tpl_kind}, not {kind.value}")


# ---------------------------------------------------------------- LLM


@router.post("/chat", response_model=ChatResponse | JobOut, tags=["llm"])
def chat(req: ChatRequest, key: ApiKey = Depends(require_api_key), db: Session = Depends(get_db)):
    """Conversation with the local LLM (Ollama). Synchronous; `"async": true` returns a job."""
    params = {"messages": req.to_messages(), "model": req.model, "options": req.options,
              "system": req.system, "think": req.think}
    if req.run_async:
        return job_out(create_job(db, key, JobKind.chat, params))
    try:
        return OllamaClient().chat(**params)
    except EngineError as e:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e


@router.get("/llm/models", tags=["llm"])
def llm_models(key: ApiKey = Depends(require_api_key)):
    try:
        return {"models": OllamaClient().list_models(), "default": get_settings().ollama_default_model}
    except EngineError as e:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e


# ---------------------------------------------------------------- images / video (ComfyUI)


def _comfy_job(req: ImageGenerateRequest, kind: JobKind, key: ApiKey, db: Session) -> JobOut:
    if req.workflow is not None:
        if not key.is_admin:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Raw workflows need an admin key; use a template")
        return job_out(create_job(db, key, kind, {"workflow": req.workflow}))
    _check_template(req.template, kind)
    params = req.template_params()
    if "prompt" in get_template(req.template)["meta"].get("required", []) and not params.get("prompt"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "'prompt' is required")
    return job_out(create_job(db, key, kind, {"template": req.template, "params": params}))


@router.post("/images/generate", response_model=JobOut, status_code=202, tags=["images"])
def images_generate(req: ImageGenerateRequest, key: ApiKey = Depends(require_api_key), db: Session = Depends(get_db)):
    """Text to image (ComfyUI). Returns a job: poll GET /api/v1/jobs/{id}."""
    return _comfy_job(req, JobKind.image_generate, key, db)


@router.post("/images/edit", response_model=JobOut, status_code=202, tags=["images"])
async def images_edit(
    image: UploadFile = File(..., description="PNG / JPEG / WebP"),
    prompt: str = Form(...),
    negative_prompt: str | None = Form(None),
    denoise: float | None = Form(None, ge=0, le=1, description="0 = unchanged, 1 = new image"),
    steps: int | None = Form(None, ge=1, le=150),
    cfg: float | None = Form(None),
    seed: int | None = Form(None),
    checkpoint: str | None = Form(None),
    template: str = Form("img2img_sd15"),
    params: str | None = Form(None, description="Extra template parameters, JSON object"),
    key: ApiKey = Depends(require_api_key),
    db: Session = Depends(get_db),
):
    """Edit an image from a prompt (ComfyUI img2img or any image_edit template). Returns a job."""
    _check_template(template, JobKind.image_edit)
    if image.content_type not in IMAGE_TYPES:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, f"Image type {image.content_type} not supported")
    try:
        extra = json.loads(params) if params else {}
        assert isinstance(extra, dict)
    except (ValueError, AssertionError) as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "'params' must be a JSON object") from e
    values = {k: v for k, v in dict(prompt=prompt, negative_prompt=negative_prompt, denoise=denoise, steps=steps,
                                     cfg=cfg, seed=seed, checkpoint=checkpoint).items() if v is not None}
    job_id = str(uuid.uuid4())
    input_key = await save_upload(image, job_id, ("image/",))
    return job_out(create_job(db, key, JobKind.image_edit,
                              {"template": template, "params": {**extra, **values}, "input_key": input_key}, job_id))


@router.post("/videos/generate", response_model=JobOut, status_code=202, tags=["videos"])
def videos_generate(req: VideoGenerateRequest, key: ApiKey = Depends(require_api_key), db: Session = Depends(get_db)):
    """Text to short video (ComfyUI + AnimateDiff). Returns a job; can take many minutes."""
    return _comfy_job(req, JobKind.video_generate, key, db)


@router.get("/workflows", tags=["images"])
def workflows(key: ApiKey = Depends(require_api_key)):
    """Available ComfyUI workflow templates and their parameters."""
    from jarvis.engines.comfyui import template_placeholders

    return {
        name: {**tpl["meta"], "parameters": sorted(template_placeholders(tpl["workflow"]))}
        for name, tpl in list_templates().items()
    }


# ---------------------------------------------------------------- audio (Whisper / Piper)


@router.post("/audio/transcribe", response_model=JobOut, status_code=202, tags=["audio"])
async def audio_transcribe(
    file: UploadFile = File(..., description="Audio or video file (wav, mp3, m4a, ogg, mp4...)"),
    language: str | None = Form(None, description="ISO code (en, fr...); empty = detect"),
    task: str = Form("transcribe", pattern="^(transcribe|translate)$"),
    model: str | None = Form(None, description="Whisper size: tiny, base, small, medium..."),
    word_timestamps: bool = Form(False),
    key: ApiKey = Depends(require_api_key),
    db: Session = Depends(get_db),
):
    """Speech to text (faster-whisper). Returns a job; its result has text, segments, .txt and .srt files."""
    job_id = str(uuid.uuid4())
    input_key = await save_upload(file, job_id, ("audio/", "video/", "application/octet-stream"))
    params = {"input_key": input_key, "language": language, "task": task, "model": model,
              "word_timestamps": word_timestamps}
    return job_out(create_job(db, key, JobKind.audio_transcribe, params, job_id))


@router.post("/audio/synthesize", response_model=JobOut, status_code=202, tags=["audio"])
def audio_synthesize(req: SynthesizeRequest, key: ApiKey = Depends(require_api_key), db: Session = Depends(get_db)):
    """Text to speech (Piper). Returns a job; its result has a WAV file."""
    return job_out(create_job(db, key, JobKind.audio_synthesize, req.model_dump()))


@router.get("/audio/voices", tags=["audio"])
def audio_voices(key: ApiKey = Depends(require_api_key)):
    """Piper voices installed (the models/piper folder, shared with the audio worker)."""
    from jarvis.engines.piper import list_voices

    return {"voices": list_voices(), "default": get_settings().piper_default_voice}


# ---------------------------------------------------------------- jobs


@router.get("/jobs/{job_id}", response_model=JobOut, tags=["jobs"])
def get_job(
    job_id: str,
    wait: float = Query(0, ge=0, le=60, description="Long-poll: wait up to N seconds for the job to finish"),
    key: ApiKey = Depends(require_api_key),
    db: Session = Depends(get_db),
):
    job = owned_job(db, key, job_id)
    deadline = time.monotonic() + wait
    while job.status in (JobStatus.queued, JobStatus.running) and time.monotonic() < deadline:
        time.sleep(0.5)
        db.refresh(job)
    return job_out(job)


@router.get("/jobs", response_model=JobList, tags=["jobs"])
def list_jobs(
    status_: JobStatus | None = Query(None, alias="status"),
    kind: JobKind | None = None,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    key: ApiKey = Depends(require_api_key),
    db: Session = Depends(get_db),
):
    q = select(Job)
    if not key.is_admin:
        q = q.where(Job.api_key_id == key.id)
    if status_:
        q = q.where(Job.status == status_)
    if kind:
        q = q.where(Job.kind == kind)
    total = db.scalar(select(func.count()).select_from(q.subquery()))
    rows = db.scalars(q.order_by(Job.created_at.desc()).limit(limit).offset(offset)).all()
    return JobList(items=[job_out(j) for j in rows], total=total or 0)


@router.delete("/jobs/{job_id}", response_model=JobOut, tags=["jobs"])
def cancel_job(job_id: str, key: ApiKey = Depends(require_api_key), db: Session = Depends(get_db)):
    """Cancel a queued or running job (a running ComfyUI prompt is interrupted)."""
    job = owned_job(db, key, job_id)
    if job.status in (JobStatus.queued, JobStatus.running):
        job.status, job.finished_at = JobStatus.cancelled, utcnow()
        db.commit()
        if job.celery_task_id:
            from jarvis.worker import celery_app

            try:
                celery_app.control.revoke(job.celery_task_id)  # queued: dropped; running: sees the flag
            except Exception:
                pass
    return job_out(job)


# ---------------------------------------------------------------- files


@router.get("/files/{key:path}", tags=["storage"])
def get_file(key: str, request: Request, api_key: ApiKey = Depends(require_api_key), db: Session = Depends(get_db)):
    """Download a stored file (job outputs and inputs). Only the job's key (or an admin) can."""
    try:
        key = safe_key(key)
    except StorageError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e
    parts = key.split("/")
    if len(parts) < 3 or parts[0] != "jobs":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    owned_job(db, api_key, parts[1])
    storage = get_storage()
    if not storage.exists(key):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    headers = {"Content-Length": str(storage.size(key)),
               "Content-Disposition": f'inline; filename="{parts[-1]}"'}
    return StreamingResponse(storage.iter_chunks(key), media_type=guess_type(key), headers=headers)


# ---------------------------------------------------------------- engines health


@router.get("/engines", tags=["system"])
def engines(key: ApiKey = Depends(require_api_key)):
    """Which engines answer right now."""
    from jarvis.worker import celery_app

    s = get_settings()
    workers: dict = {}
    try:
        workers = celery_app.control.inspect(timeout=1.0).active_queues() or {}
        queues = sorted({q["name"] for qs in workers.values() for q in qs})
    except Exception:
        queues = []
    return {
        "ollama": {"url": s.ollama_url, "online": OllamaClient().health()},
        "comfyui": {"url": s.comfyui_url, "online": ComfyUIClient().health()},
        "workers": {"queues": queues, "count": len(workers)},
        "storage": s.storage_backend,
    }
