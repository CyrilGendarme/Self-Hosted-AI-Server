"""/api/v1 endpoints."""

import json
import random
import re
import time
import uuid
from pathlib import PurePosixPath

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import Response, StreamingResponse
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from jarvis.api.schemas import (
    SETTINGS_OF_ENGINE, ChatRequest, ChatResponse, FeedbackIn, FeedbackList, FeedbackOut, FeedbackSample,
    ImageGenerateRequest, JobList, JobOut, MusicGenerateRequest, ProfileCreate, ProfileList, ProfileOut, ProfileUpdate,
    ShortVideoRequest, StoryboardRequest, SynthesizeRequest, VideoGenerateRequest,
)
from jarvis import fleet
from jarvis.auth import require_api_key
from jarvis.config import get_settings
from jarvis.db import (
    ENGINE_OF_KIND, ApiKey, Feedback, Job, JobKind, JobStatus, Profile, ProfileEngine, get_db, utcnow,
)
from jarvis.engines import EngineError
from jarvis.engines.comfyui import ComfyUIClient, TemplateError, get_template, list_templates
from jarvis.engines.ollama import OllamaClient
from jarvis.storage import StorageError, get_storage, guess_type, safe_key

router = APIRouter(prefix="/api/v1")

IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/bmp"}


# ---------------------------------------------------------------- jobs plumbing


def feedback_url(job: Job) -> str | None:
    return f"/api/v1/feedback/{job.id}" if accepts_feedback(job) else None


def accepts_feedback(job: Job) -> bool:
    """Feedback is on for jobs run with a profile that was in training at the time."""
    return bool(((job.params or {}).get("profile") or {}).get("training"))


def job_out(job: Job) -> JobOut:
    fixed = {"behind_running", "status_url", "profile", "feedback", "feedback_url"}
    return JobOut.model_validate(
        {**{c: getattr(job, c) for c in JobOut.model_fields if c not in fixed},
         "status_url": f"/api/v1/jobs/{job.id}",
         "profile": ((job.params or {}).get("profile") or {}).get("name"),
         "feedback": job.feedback.ok if job.feedback else None,
         "feedback_url": feedback_url(job)}
    )


def new_job(key: ApiKey, kind: JobKind, params: dict, profile: Profile | None, job_id: str | None = None) -> Job:
    if profile is not None:  # snapshot: the job keeps it even if the profile changes or goes
        params = {**params, "profile": {"id": profile.id, "name": profile.name, "training": profile.training}}
    job = Job(kind=kind, params=params, api_key_id=key.id, profile_id=profile.id if profile else None)
    if job_id:
        job.id = job_id
    return job


def create_job(db: Session, key: ApiKey, kind: JobKind, params: dict, job_id: str | None = None,
               profile: Profile | None = None) -> Job:
    from jarvis.worker import enqueue

    job = new_job(key, kind, fleet.with_default_models(kind, params), profile, job_id)
    try:  # Fleet: refuse what no server offers, rather than a job waiting forever
        fleet.check_job(kind, job.params)
    except fleet.Unavailable as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(e)) from e
    job.lease_token, job.attempts = str(uuid.uuid4()), 1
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


# ---------------------------------------------------------------- profiles plumbing


def can_use(key: ApiKey, p: Profile) -> bool:
    return p.shared or key.is_admin or p.owner_key_id == key.id


def find_profile(db: Session, key: ApiKey, ref: str, engine: ProfileEngine | None = None) -> Profile:
    """A profile by id, or by name (within `engine` when given). 404 when the key cannot use it."""
    p = db.get(Profile, ref)
    if p is None:
        q = select(Profile).where(Profile.name == ref)
        if engine is not None:
            q = q.where(Profile.engine == engine)
        found = [x for x in db.scalars(q).all() if can_use(key, x)]
        if len(found) > 1:
            raise HTTPException(status.HTTP_409_CONFLICT,
                                f"Profile name {ref!r} exists for several engines: give 'engine' or the id")
        p = found[0] if found else None
    if p is None or not can_use(key, p):
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            f"Profile {ref!r} not found" + (f" for engine {engine.value}" if engine else ""))
    if engine is not None and p.engine != engine:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Profile {ref!r} is for {p.engine.value}, not {engine.value}")
    return p


def use_profile(db: Session, key: ApiKey, ref: str | None, kind: JobKind) -> tuple[Profile | None, dict]:
    """The profile a request names (or None) and its settings."""
    if not ref:
        return None, {}
    p = find_profile(db, key, ref, ENGINE_OF_KIND[kind])
    return p, dict(p.settings or {})


def profile_out(p: Profile, **extra) -> ProfileOut:
    from jarvis.storage import file_url

    refs = [{"name": r["name"], "url": file_url(r["key"]), **({"language": r["language"]} if r.get("language") else {})}
            for r in (p.references or [])]
    data = {c: getattr(p, c) for c in ProfileOut.model_fields if c not in ("references", "feedback")}
    return ProfileOut(**data, references=refs, **extra)


def _first(*values):
    return next((v for v in values if v is not None), None)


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
    """Conversation with the local LLM (Ollama). Synchronous; `"async": true` returns a job.

    Either way the answer has a task uid (`id`), for GET /api/v1/jobs/{id} and, with a training
    profile, POST /api/v1/feedback/{id}.
    """
    prof, ps = use_profile(db, key, req.profile, JobKind.chat)
    options = {**(ps.get("options") or {}), **(req.options or {})}
    params = {"messages": req.to_messages(), "model": req.model or (prof.model if prof else None),
              "options": options or None, "system": _first(req.system, ps.get("system")),
              "think": _first(req.think, ps.get("think"))}
    if req.run_async:
        return job_out(create_job(db, key, JobKind.chat, params, profile=prof))
    if get_settings().fleet:  # the model lives on a server of the fleet: its job, awaited
        return _chat_through_fleet(db, key, params, prof)

    # Synchronous: answered here, recorded as a finished job so it has a uid and can get feedback
    job = new_job(key, JobKind.chat, params, prof)
    job.status, job.started_at = JobStatus.running, utcnow()
    db.add(job)
    db.commit()
    try:
        out = OllamaClient().chat(**params)
    except EngineError as e:
        job.status, job.error, job.finished_at = JobStatus.failed, str(e), utcnow()
        db.commit()
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e
    job.status, job.result, job.progress, job.finished_at = JobStatus.succeeded, out, 1.0, utcnow()
    db.commit()
    return ChatResponse(**out, id=job.id, profile=prof.name if prof else None, feedback_url=feedback_url(job))


def _chat_through_fleet(db: Session, key: ApiKey, params: dict, prof: Profile | None) -> ChatResponse:
    """Synchronous chat in fleet mode: a job on a server offering the model, waited for here."""
    job = create_job(db, key, JobKind.chat, params, profile=prof)
    deadline = time.monotonic() + get_settings().ollama_timeout
    while time.monotonic() < deadline:
        db.refresh(job)
        if job.status == JobStatus.succeeded:
            return ChatResponse(**job.result, id=job.id, profile=prof.name if prof else None,
                                feedback_url=feedback_url(job))
        if job.status in (JobStatus.failed, JobStatus.cancelled):
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, job.error or f"Job {job.status.value}")
        time.sleep(0.2)
    raise HTTPException(status.HTTP_504_GATEWAY_TIMEOUT, f"No answer yet: follow job {job.id} (GET /api/v1/jobs/{job.id})")


@router.get("/llm/models", tags=["llm"])
def llm_models(key: ApiKey = Depends(require_api_key)):
    if get_settings().fleet:  # the models the fleet's servers offer
        models = sorted({m for n in _fleet_nodes() if n.get("version_ok") is not False
                         for m in (n.get("capabilities", {}).get("llm") or [])})
        return {"models": models, "default": get_settings().ollama_default_model}
    try:
        return {"models": OllamaClient().list_models(), "default": get_settings().ollama_default_model}
    except EngineError as e:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e


# ---------------------------------------------------------------- images / video (ComfyUI)


DEFAULT_TEMPLATE = {
    JobKind.image_generate: "txt2img_sd15",
    JobKind.image_edit: "img2img_sd15",
    JobKind.video_generate: "animatediff_txt2vid",
    JobKind.storyboard: "qwen21",
    JobKind.music_generate: "ace15_music",
}
# A profile with references and no template of its own: the template that uses them
REFERENCE_TEMPLATE = {JobKind.video_generate: "wan22_5b"}
# Kinds whose default may be another template when no server of the fleet offers the usual one
FLEXIBLE_DEFAULT = (JobKind.image_generate, JobKind.image_edit)


def _default_template(kind: JobKind, offered: set[str] | None) -> str | None:
    """The template of a request naming none. offered: the fleet's queues now (None: no fleet, or its
    state unknown). For images, the usual one when a server has it, else one a server has whose
    meta says commercial_use: true, else (unless default_commercial_only) one that says false.
    None: only templates that must be asked for by name, those not saying included."""
    usual = DEFAULT_TEMPLATE.get(kind)
    if offered is None or kind not in FLEXIBLE_DEFAULT or fleet.comfy_queue(usual) in offered:
        return usual
    said = {name: tpl["meta"].get("commercial_use") for name, tpl in sorted(list_templates().items())
            if tpl["meta"].get("kind") == kind.value and fleet.comfy_queue(name) in offered}
    accepted = (True,) if get_settings().default_commercial_only else (True, False)
    return next((name for wanted in accepted for name, use in said.items() if use is wanted), None)


def _pick_template(kind: JobKind, checkpoint: str | None = None) -> str:
    """_default_template, or a 503 saying what can be asked for. A checkpoint given belongs to the
    usual template: no other one is picked for it."""
    if not get_settings().fleet or checkpoint:
        return DEFAULT_TEMPLATE[kind]
    try:
        offered = set(fleet.offered())
    except Exception as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"Fleet state unavailable (Redis): {e}") from e
    template = _default_template(kind, offered)
    if template:
        return template
    others = [name + (" (license: no commercial use)" if tpl["meta"].get("commercial_use") is False else "")
              for name, tpl in sorted(list_templates().items())
              if tpl["meta"].get("kind") == kind.value and fleet.comfy_queue(name) in offered]
    raise HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        f"No server of the fleet offers template {DEFAULT_TEMPLATE[kind]!r}, the default. "
        + (f"Offered, only when chosen by name: {', '.join(others)}" if others else "None is offered now"))


def _profile_params(prof: Profile | None, ps: dict) -> dict:
    """Template parameters from a profile: its params, and its model as the checkpoint."""
    return {**(ps.get("params") or {}), **({"checkpoint": prof.model} if prof and prof.model else {})}


def _styled(prompt: str | None, ps: dict) -> str | None:
    """The profile's prompt_template around the request's prompt ("{prompt}" marks the place)."""
    tpl = ps.get("prompt_template")
    if not tpl or prompt is None:
        return prompt
    return tpl.replace("{prompt}", prompt) if "{prompt}" in tpl else f"{prompt}. {tpl}"


def _reference_keys(prof: Profile | None, template: str, first: int = 1) -> dict:
    """The profile's reference images, for the template's reference_N inputs: {param: storage key}."""
    from jarvis.engines.comfyui import template_placeholders

    if prof is None or not prof.references:
        return {}
    slots = sorted((p for p in template_placeholders(get_template(template)["workflow"]) if re.fullmatch(r"reference_\d+", p)),
                   key=lambda p: int(p.rsplit("_", 1)[1]))
    return {slot: ref["key"] for slot, ref in zip(slots[first - 1:], prof.references)}


def _comfy_job(req: ImageGenerateRequest | MusicGenerateRequest, kind: JobKind, key: ApiKey, db: Session) -> JobOut:
    prof, ps = use_profile(db, key, req.profile, kind)
    if req.workflow is not None:
        if not key.is_admin:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Raw workflows need an admin key; use a template")
        return job_out(create_job(db, key, kind, {"workflow": req.workflow}, profile=prof))
    has_refs = bool(prof and prof.references)
    template = (req.template or ps.get("template") or (has_refs and REFERENCE_TEMPLATE.get(kind))
                or _pick_template(kind, req.template_params().get("checkpoint") or (prof and prof.model)))
    _check_template(template, kind)
    params = {**_profile_params(prof, ps), **req.template_params()}
    if "prompt" in get_template(template)["meta"].get("required", []) and not params.get("prompt"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "'prompt' is required")
    params["prompt"] = _styled(params.get("prompt"), ps)
    job = {"template": template, "params": params}
    refs = _reference_keys(prof, template)
    if has_refs and not refs and kind in (JobKind.video_generate, JobKind.music_generate):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Template {template!r} takes no reference: the profile's "
                                                         f"would be ignored (use {REFERENCE_TEMPLATE.get(kind, DEFAULT_TEMPLATE[kind])})")
    if refs:
        job["input_keys"] = refs
        if kind == JobKind.music_generate:
            params.setdefault("audio_codes", False)  # ComfyUI's advice for ACE-Step with a reference track
    return job_out(create_job(db, key, kind, job, profile=prof))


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
    template: str | None = Form(None, description="Default img2img_sd15, or the profile's edit_template"),
    params: str | None = Form(None, description="Extra template parameters, JSON object"),
    profile: str | None = Form(None, description="Image profile name or id"),
    key: ApiKey = Depends(require_api_key),
    db: Session = Depends(get_db),
):
    """Edit an image from a prompt (ComfyUI img2img or any image_edit template). Returns a job."""
    prof, ps = use_profile(db, key, profile, JobKind.image_edit)
    template = template or ps.get("edit_template") or _pick_template(
        JobKind.image_edit, checkpoint or (prof and prof.model))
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
    merged = {**_profile_params(prof, ps), **extra, **values}
    merged["prompt"] = _styled(merged.get("prompt"), ps)
    keys = {"input_image": input_key, **_reference_keys(prof, template)}
    return job_out(create_job(db, key, JobKind.image_edit,
                              {"template": template, "params": merged, "input_keys": keys}, job_id, prof))


@router.post("/videos/generate", response_model=JobOut, status_code=202, tags=["videos"])
def videos_generate(req: VideoGenerateRequest, key: ApiKey = Depends(require_api_key), db: Session = Depends(get_db)):
    """Text to short video (ComfyUI + AnimateDiff). Returns a job; can take many minutes."""
    return _comfy_job(req, JobKind.video_generate, key, db)


# ---------------------------------------------------------------- short videos (Wan 2.2 + voice + music)

SHORT_MUSIC_PROMPT = "calm instrumental background music, soft, warm, steady"
SHORT_CHARACTER_TEMPLATE = "qwen21"


@router.post("/videos/short", response_model=JobOut, status_code=202, tags=["videos"])
def videos_short(req: ShortVideoRequest, key: ApiKey = Depends(require_api_key), db: Session = Depends(get_db)):
    """A vertical short (1080x1920 MP4 by default): 2-second clips chained from the profile's character, a
    voice-over of the script, background music. Returns one job; the voice-over is a speech job of its own
    (result.voice_job). Takes minutes per clip: about 5 min per 2 s on an Intel Arc iGPU."""
    from jarvis.engines.comfyui import template_placeholders

    prof, ps = use_profile(db, key, req.profile, JobKind.short_video)
    def chains(name):  # clips are chained by their last frame: the template must start from an image
        return "reference_1" in template_placeholders(get_template(name)["workflow"])

    template = req.template or ps.get("template") or REFERENCE_TEMPLATE[JobKind.video_generate]
    _check_template(template, JobKind.video_generate)
    if not req.template and not chains(template):  # the profile's template is for plain videos (AnimateDiff)
        template = REFERENCE_TEMPLATE[JobKind.video_generate]
    if not chains(template):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Template {template!r} cannot start from an image: clips "
                                                         "are chained by their last frame (use wan22_5b)")
    base = {**_profile_params(prof, ps), **req.params}
    base.update({k: v for k, v in {"width": req.width, "height": req.height, "steps": req.steps}.items() if v is not None})
    base.setdefault("width", 480)
    base.setdefault("height", 832)
    base["seed"] = req.seed if req.seed not in (None, -1) else random.randint(0, 2**31 - 1)
    def look(prompt):  # the request's style, then the profile's prompt_template
        return _styled(f"{prompt}, {req.style}" if req.style else prompt, ps)

    job = {"template": template, "params": base, "scenes": [look(s) for s in (req.scenes or [req.prompt])],
           "seconds": req.seconds, "output": [req.output_width, req.output_height], "music_db": req.music_db,
           "shot_clips": req.shot_clips}
    refs = {f"shot_{i}": r["key"] for i, r in enumerate((prof.references or []) if prof else [], 1)}
    if refs:  # the profile's images, in order: each shot starts from the next one
        job["input_keys"] = refs
    elif req.character:  # drawn at the generation size's shape, in Qwen-Image's resolution
        w, h = base["width"], base["height"]
        scale = 1280 / max(w, h)
        job["character"] = {"template": SHORT_CHARACTER_TEMPLATE, "params": {
            "prompt": look(f"full body {req.character}, centered, facing the camera, space around, plain simple background"),
            "width": round(w * scale / 32) * 32, "height": round(h * scale / 32) * 32}}
    try:  # before the voice-over job: nothing left behind when no server can make the video
        fleet.check_job(JobKind.short_video, job)
    except fleet.Unavailable as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(e)) from e
    if req.music:
        mprof, mps = use_profile(db, key, req.music_profile, JobKind.music_generate)
        mtemplate = mps.get("template") or DEFAULT_TEMPLATE[JobKind.music_generate]
        mparams = {**_profile_params(mprof, mps), "prompt": _styled(req.music_prompt or SHORT_MUSIC_PROMPT, mps)}
        mrefs = _reference_keys(mprof, mtemplate)
        job["music"] = {"template": mtemplate, "params": mparams}
        if mrefs:
            mparams.setdefault("audio_codes", False)
            job["music"]["input_keys"] = mrefs
    if req.script:
        speech = SynthesizeRequest(text=req.script, voice=req.voice, language=req.language, profile=req.voice_profile)
        params, vprof = _synthesize_params(speech, key, db)
        voice_job = create_job(db, key, JobKind.audio_synthesize, params, profile=vprof)
        job["voice_over"] = {"job": voice_job.id, "key": f"jobs/{voice_job.id}/speech.wav"}
    return job_out(create_job(db, key, JobKind.short_video, job, profile=prof))


# ---------------------------------------------------------------- music (ComfyUI + ACE-Step)


@router.post("/music/generate", response_model=JobOut, status_code=202, tags=["music"])
def music_generate(req: MusicGenerateRequest, key: ApiKey = Depends(require_api_key), db: Session = Depends(get_db)):
    """Music from a style description (ComfyUI + ACE-Step 1.5): instrumental background music by default, a song
    with lyrics. Returns a job (an MP3); a minute of music takes seconds on a GPU, minutes on a CPU."""
    return _comfy_job(req, JobKind.music_generate, key, db)


@router.get("/workflows", tags=["images"])
def workflows(key: ApiKey = Depends(require_api_key)):
    """Available ComfyUI workflow templates and their parameters; default: the one of its kind used
    when a request names none (images, in a fleet: one a server offers now, or none at all)."""
    from jarvis.engines.comfyui import template_placeholders

    offered = None
    if get_settings().fleet:
        try:
            offered = set(fleet.offered())
        except Exception:  # Redis down: the usual defaults
            offered = None
    defaults = {_default_template(kind, offered) for kind in DEFAULT_TEMPLATE if kind != JobKind.storyboard}
    return {
        name: {**tpl["meta"], "parameters": sorted(template_placeholders(tpl["workflow"])),
               "default": name in defaults}
        for name, tpl in list_templates().items()
    }


# ---------------------------------------------------------------- audio (Whisper / Piper / Kokoro)


@router.post("/audio/transcribe", response_model=JobOut, status_code=202, tags=["audio"])
async def audio_transcribe(
    file: UploadFile = File(..., description="Audio or video file (wav, mp3, m4a, ogg, mp4...)"),
    language: str | None = Form(None, description="ISO code (en, fr...); empty = detect"),
    task: str | None = Form(None, pattern="^(transcribe|translate)$", description="Default transcribe"),
    model: str | None = Form(None, description="Whisper size: tiny, base, small, medium, large-v3..."),
    word_timestamps: bool | None = Form(None, description="Default false"),
    profile: str | None = Form(None, description="Speech-to-text (stt) profile name or id"),
    key: ApiKey = Depends(require_api_key),
    db: Session = Depends(get_db),
):
    """Speech to text (faster-whisper). Returns a job; its result has text, segments, .txt and .srt files."""
    prof, ps = use_profile(db, key, profile, JobKind.audio_transcribe)
    job_id = str(uuid.uuid4())
    input_key = await save_upload(file, job_id, ("audio/", "video/", "application/octet-stream"))
    params = {"input_key": input_key, "language": language or ps.get("language"),
              "task": task or ps.get("task") or "transcribe", "model": model or (prof.model if prof else None),
              "word_timestamps": bool(_first(word_timestamps, ps.get("word_timestamps"), False))}
    return job_out(create_job(db, key, JobKind.audio_transcribe, params, job_id, prof))


@router.post("/audio/synthesize", response_model=JobOut, status_code=202, tags=["audio"])
def audio_synthesize(req: SynthesizeRequest, key: ApiKey = Depends(require_api_key), db: Session = Depends(get_db)):
    """Text to speech (Piper, Kokoro or studio voices). Returns a job; its result has the WAV files.

    Studio voices (pocket:, qwen:, voxcpm:, ming:) sound better and are slower: 1 to 7 times the length of
    the audio on a fast processor. The job's progress moves with each sentence or two.

    One voice: speech.wav. Several voices: the same text once per voice. Lines: a dialogue, one voice
    per line, joined into speech.wav."""
    params, prof = _synthesize_params(req, key, db)
    return job_out(create_job(db, key, JobKind.audio_synthesize, params, profile=prof))


def _synthesize_params(req: SynthesizeRequest, key: ApiKey, db: Session) -> tuple[dict, Profile | None]:
    """A speech job's parameters (and its profile): its voices, the profile's characters, cloned voices."""
    prof, ps = use_profile(db, key, req.profile, JobKind.audio_synthesize)
    # A profile's reference voices (its characters): clone:<name>; the first is its voice
    profile_voices = {f"clone:{r['name']}": {"key": r["key"], "language": r.get("language")}
                      for r in ((prof.references or []) if prof else [])}
    voice = req.voice or next(iter(profile_voices), None) or (prof.model if prof else None)
    language = req.language or ps.get("language")
    if not voice and language and not req.voices:
        from jarvis.engines import voices

        voice = voices.default_voice(language)
        if not voice:
            raise HTTPException(422, f"No voice for language {language!r} (GET /api/v1/audio/voices)")
    params = {"text": req.text, "voice": voice,
              "length_scale": _first(req.length_scale, ps.get("length_scale")),
              "speaker_id": _first(req.speaker_id, ps.get("speaker_id"))}
    if req.voices:
        params["voices"] = req.voices
    if req.lines:
        params["lines"] = [{"text": line.text, "voice": line.voice or voice} for line in req.lines]
        params["pause_ms"] = req.pause_ms
    _check_studio_voices(params)
    clones = [v for v in fleet.requested_voices(params) if v and v.startswith("clone:")]
    if clones:
        _clone_params(key, params, clones, language, req.exaggeration, req.cfg_weight, profile_voices)
    return params, prof


def _check_studio_voices(params: dict) -> None:
    """Studio voices (qwen:fr-serena...): they exist, all of one pack (a job runs on one model)."""
    from jarvis.engines import studio

    asked = fleet.requested_voices(params)
    packs = {studio.pack_of(v) for v in asked}
    if packs == {None} or not packs:
        return
    if len(packs) > 1:
        raise HTTPException(422, "Voices of a studio pack (pocket:, qwen:, voxcpm:, ming:) cannot be mixed with "
                                 "other voices in one request")
    unknown = sorted({v for v in asked if v not in studio.VOICES})
    if unknown:
        raise HTTPException(422, f"No such voice: {', '.join(unknown)} (GET /api/v1/audio/voices)")
    if params.get("speaker_id") is not None or params.get("length_scale") is not None:
        raise HTTPException(422, "speaker_id and length_scale are for Piper voices, not studio ones")


def _clone_params(key: ApiKey, params: dict, clones: list[str], language: str | None,
                  exaggeration: float | None, cfg_weight: float | None, profile_voices: dict | None = None) -> None:
    """Cloned voices: the profile's and the caller's registered ones travel with the job (any clone server
    can speak them); the others are kept by servers (one per request: the job goes to the servers that have it)."""
    from jarvis.engines import chatterbox

    if len(clones) != len(fleet.requested_voices(params)):
        raise HTTPException(422, "Cloned voices (clone:...) cannot be mixed with other voices in one request")
    if params.get("speaker_id") is not None or params.get("length_scale") is not None:
        raise HTTPException(422, "speaker_id and length_scale are for Piper voices, not cloned ones")
    registered = {v["name"]: v for v in _clone_index(key)}
    references, held = {}, set()
    for voice in set(clones):
        name = voice[6:]
        if voice in (profile_voices or {}):
            references[voice] = profile_voices[voice]
        elif name in registered:
            references[voice] = {"key": _clone_key(key, name, "wav"), "language": registered[name].get("language")}
        else:
            held.add(name)
    if len(held) > 1:
        raise HTTPException(422, "Several cloned voices kept on servers in one request: one at a time "
                                 f"({', '.join(sorted(held))})")
    lang = chatterbox.language_of(language) if language else None
    if language and not lang:
        raise HTTPException(422, f"Voice cloning speaks {', '.join(sorted(chatterbox.LANGUAGES))}; not {language!r}")
    params.update(references=references, language=lang, exaggeration=exaggeration, cfg_weight=cfg_weight)


@router.post("/audio/synthesize/clone", response_model=JobOut, status_code=202, tags=["audio"])
async def audio_synthesize_clone(
    file: UploadFile = File(..., description="WAV, 3 to 30 seconds of the voice to clone, one person speaking"),
    text: str = Form(..., min_length=1, max_length=20000),
    language: str = Form(..., description="fr, en, de... (Chatterbox Multilingual: 23 languages)"),
    exaggeration: float | None = Form(None, ge=0.25, le=2.0, description="Expressiveness, default 0.5"),
    cfg_weight: float | None = Form(None, ge=0.0, le=1.0, description="Default 0.5"),
    consent: bool = Form(..., description="true: you have the speaker's permission to clone this voice"),
    key: ApiKey = Depends(require_api_key),
    db: Session = Depends(get_db),
):
    """Text spoken in the voice of the clip sent along (voice cloning, Chatterbox). Returns a job."""
    from jarvis.engines import chatterbox

    if not consent:
        raise HTTPException(422, "Voice cloning needs the speaker's permission: send consent=true")
    lang = chatterbox.language_of(language)
    if not lang:
        raise HTTPException(422, f"Voice cloning speaks {', '.join(sorted(chatterbox.LANGUAGES))}; not {language!r}")
    data = await file.read()
    try:
        chatterbox.check_reference(data)
    except EngineError as e:
        raise HTTPException(422, str(e)) from e
    job_id = str(uuid.uuid4())
    ref = get_storage().put_bytes(f"jobs/{job_id}/input/reference.wav", data, "audio/wav")
    params = {"text": text, "voice": "clone:reference", "language": lang, "exaggeration": exaggeration,
              "cfg_weight": cfg_weight, "references": {"clone:reference": {"key": ref}}}
    return job_out(create_job(db, key, JobKind.audio_synthesize, params, job_id))


# Reference voices registered for one API key: clone-voices/<key id>/<name>.wav, and index.json
def _clone_key(key: ApiKey, name: str, ext: str) -> str:
    return f"clone-voices/{key.id}/{name}.{ext}"


def _clone_index(key: ApiKey) -> list[dict]:
    storage = get_storage()
    index = f"clone-voices/{key.id}/index.json"
    if not storage.exists(index):
        return []
    try:
        return json.loads(storage.get_bytes(index))
    except ValueError:
        return []


def _save_clone_index(key: ApiKey, voices: list[dict]) -> None:
    get_storage().put_bytes(f"clone-voices/{key.id}/index.json",
                            json.dumps(sorted(voices, key=lambda v: v["name"])).encode(), "application/json")


@router.post("/audio/clone-voices", status_code=201, tags=["audio"])
async def add_clone_voice(
    name: str = Form(..., description="Letters, digits, _ . - ; same name = replaced. Used as clone:<name>"),
    file: UploadFile = File(..., description="WAV, 3 to 30 seconds of one person speaking"),
    language: str | None = Form(None, description="The clip's language (fr, en...): the default when speaking"),
    consent: bool = Form(..., description="true: you have the speaker's permission to clone this voice"),
    key: ApiKey = Depends(require_api_key),
):
    """Registers a reference voice for this API key: then any request can speak with voice clone:<name>."""
    from jarvis.engines import chatterbox

    if not consent:
        raise HTTPException(422, "Voice cloning needs the speaker's permission: send consent=true")
    if not chatterbox.NAME.match(name):
        raise HTTPException(422, "name: letters, digits, '_', '.', '-' (up to 64)")
    lang = chatterbox.language_of(language) if language else None
    if language and not lang:
        raise HTTPException(422, f"Voice cloning speaks {', '.join(sorted(chatterbox.LANGUAGES))}; not {language!r}")
    data = await file.read()
    try:
        seconds = chatterbox.check_reference(data)
    except EngineError as e:
        raise HTTPException(422, str(e)) from e
    get_storage().put_bytes(_clone_key(key, name, "wav"), data, "audio/wav")
    entry = {"name": name, "voice": f"clone:{name}", "language": lang, "seconds": round(seconds, 1),
             "created_at": utcnow().isoformat()}
    _save_clone_index(key, [v for v in _clone_index(key) if v["name"] != name] + [entry])
    return entry


@router.get("/audio/clone-voices", tags=["audio"])
def list_clone_voices(key: ApiKey = Depends(require_api_key)):
    """This API key's reference voices, and the ones kept on the servers (anyone can use those)."""
    from jarvis.engines import voices

    return {"registered": _clone_index(key),
            "servers": [v for v in voices.clone_voices() if not v.get("registered")]}


@router.get("/audio/clone-voices/{name}", tags=["audio"])
def get_clone_voice(name: str, key: ApiKey = Depends(require_api_key)):
    """The reference clip (WAV)."""
    if name not in {v["name"] for v in _clone_index(key)}:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Reference voice not found")
    return Response(get_storage().get_bytes(_clone_key(key, name, "wav")), media_type="audio/wav")


@router.delete("/audio/clone-voices/{name}", status_code=204, tags=["audio"])
def delete_clone_voice(name: str, key: ApiKey = Depends(require_api_key)):
    index = _clone_index(key)
    if name not in {v["name"] for v in index}:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Reference voice not found")
    get_storage().delete(_clone_key(key, name, "wav"))
    _save_clone_index(key, [v for v in index if v["name"] != name])
    return Response(status_code=204)


@router.get("/audio/voices", tags=["audio"])
def audio_voices(language: str | None = Query(None, description="Only this language: fr, en-GB..."),
                 key: ApiKey = Depends(require_api_key)):
    """Installed Piper voices, supported Kokoro voices, studio and cloned voices (clone:<name>), with their
    language; every language in languages."""
    from jarvis.engines import voices

    found = voices.all_voices(language, _clone_index(key))
    return {
        "voices": [v["id"] for v in found],
        "details": found,
        "languages": voices.languages(),
        "default": voices.default_voice(language) if language else get_settings().piper_default_voice,
    }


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
    out = job_out(job)
    if job.status == JobStatus.queued:
        out.behind_running = fleet.behind_running(db, job)
    return out


@router.get("/jobs", response_model=JobList, tags=["jobs"])
def list_jobs(
    status_: JobStatus | None = Query(None, alias="status"),
    kind: JobKind | None = None,
    profile_id: str | None = None,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    key: ApiKey = Depends(require_api_key),
    db: Session = Depends(get_db),
):
    q = select(Job)
    if not key.is_admin:
        q = q.where(Job.api_key_id == key.id)
    if profile_id:
        q = q.where(Job.profile_id == profile_id)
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


# ---------------------------------------------------------------- profiles


def _settings(engine: ProfileEngine, settings: dict) -> dict:
    try:
        return SETTINGS_OF_ENGINE[engine].model_validate(settings).model_dump(exclude_none=True)
    except ValidationError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"Invalid settings for a {engine.value} profile: {e.errors(include_url=False)}") from e


def _check_profile_templates(engine: ProfileEngine, settings: dict) -> None:
    kinds = {"template": {ProfileEngine.image: JobKind.image_generate, ProfileEngine.video: JobKind.video_generate,
                          ProfileEngine.music: JobKind.music_generate},
             "edit_template": {ProfileEngine.image: JobKind.image_edit}}
    for field, by_engine in kinds.items():
        if settings.get(field) and engine in by_engine:
            _check_template(settings[field], by_engine[engine])


def _editable(db: Session, key: ApiKey, ref: str, engine: ProfileEngine | None) -> Profile:
    p = find_profile(db, key, ref, engine)
    if not (key.is_admin or p.owner_key_id == key.id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the profile's owner or an admin key can change it")
    return p


def _save_profile(db: Session, p: Profile) -> None:
    try:
        db.commit()
    except IntegrityError as e:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"A {p.engine.value} profile named {p.name!r} already exists") from e
    db.refresh(p)


def _feedback_counts(db: Session, profile_id: str) -> dict[str, int]:
    rows = db.execute(select(Feedback.ok, func.count()).join(Job).where(Job.profile_id == profile_id)
                      .group_by(Feedback.ok)).all()
    counts = {bool(ok): n for ok, n in rows}
    return {"ok": counts.get(True, 0), "nok": counts.get(False, 0)}


@router.post("/profiles", response_model=ProfileOut, status_code=201, tags=["profiles"])
def create_profile(req: ProfileCreate, key: ApiKey = Depends(require_api_key), db: Session = Depends(get_db)):
    """A named preset for one engine and model. Use it with `"profile": "<name>"` in a request."""
    if req.shared and not key.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only admin keys create shared profiles")
    settings = _settings(req.engine, req.settings)
    _check_profile_templates(req.engine, settings)
    p = Profile(name=req.name, engine=req.engine, model=req.model or None, description=req.description,
                settings=settings, training=req.training, shared=req.shared, owner_key_id=key.id)
    db.add(p)
    _save_profile(db, p)
    return profile_out(p)


@router.get("/profiles", response_model=ProfileList, tags=["profiles"])
def list_profiles(
    engine: ProfileEngine | None = None,
    model: str | None = Query(None, description="Only the profiles of this model"),
    training: bool | None = None,
    key: ApiKey = Depends(require_api_key),
    db: Session = Depends(get_db),
):
    """Profiles this key can use: its own, the shared ones (all of them for an admin key)."""
    q = select(Profile)
    if engine:
        q = q.where(Profile.engine == engine)
    if model is not None:
        q = q.where(Profile.model == model)
    if training is not None:
        q = q.where(Profile.training == training)
    rows = [p for p in db.scalars(q.order_by(Profile.engine, Profile.name)).all() if can_use(key, p)]
    return ProfileList(items=[profile_out(p) for p in rows], total=len(rows))


@router.get("/profiles/{ref}", response_model=ProfileOut, tags=["profiles"])
def get_profile(ref: str, engine: ProfileEngine | None = None, key: ApiKey = Depends(require_api_key),
                db: Session = Depends(get_db)):
    """One profile, by id or name, with its ok / nok feedback counts."""
    p = find_profile(db, key, ref, engine)
    return profile_out(p).model_copy(update={"feedback": _feedback_counts(db, p.id)})


@router.patch("/profiles/{ref}", response_model=ProfileOut, tags=["profiles"])
def update_profile(ref: str, req: ProfileUpdate, engine: ProfileEngine | None = None,
                   key: ApiKey = Depends(require_api_key), db: Session = Depends(get_db)):
    """Change a profile (owner or admin). Jobs already run keep the training state they had."""
    p = _editable(db, key, ref, engine)
    changes = req.model_dump(exclude_unset=True)
    if changes.get("shared") and not key.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only admin keys share profiles")
    if "settings" in changes:
        changes["settings"] = _settings(p.engine, changes["settings"] or {})
        _check_profile_templates(p.engine, changes["settings"])
    for field in ("name", "training", "shared"):
        if field in changes and changes[field] is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"'{field}' cannot be null")
    if "model" in changes:
        changes["model"] = changes["model"] or None
    for field, value in changes.items():
        setattr(p, field, value)
    _save_profile(db, p)
    return profile_out(p)


@router.delete("/profiles/{ref}", status_code=204, tags=["profiles"])
def delete_profile(ref: str, engine: ProfileEngine | None = None, key: ApiKey = Depends(require_api_key),
                   db: Session = Depends(get_db)):
    """Delete a profile (owner or admin). Its jobs and their feedback stay, with the profile id."""
    db.delete(_editable(db, key, ref, engine))
    db.commit()
    return Response(status_code=204)


# ---------------------------------------------------------------- profile references

REF_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MAX_REFERENCES = 4  # what the qwen21 templates take
AUDIO_TYPES = {"audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav",
               "audio/flac": "flac", "audio/x-flac": "flac", "audio/ogg": "ogg"}
IMAGE_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/bmp": "bmp"}
# What each kind of profile keeps: (file kind, how many). image: the characters, objects or style its
# images keep; video: the character or scene its videos start from; music: a track whose sound its music
# takes; tts: voices of characters, spoken by cloning (Chatterbox), one clip each
REFERENCES_OF_ENGINE = {
    ProfileEngine.image: ("image", MAX_REFERENCES),
    ProfileEngine.video: ("image", 8),   # the first: the character; all: start frames of a short video's shots
    ProfileEngine.music: ("audio", 1),
    ProfileEngine.tts: ("voice", 8),
}


def _reference_type(kind: str, ctype: str | None, data: bytes) -> str:
    """The stored file's extension, or a refusal: images, audio tracks, voice clips (WAV, 3 to 30 s)."""
    ctype = (ctype or "").split(";")[0].strip().lower()
    if kind == "image":
        if ctype not in IMAGE_EXT:
            raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, f"Image type {ctype} not supported")
        return IMAGE_EXT[ctype]
    if kind == "audio":
        if ctype not in AUDIO_TYPES:
            raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, f"Audio type {ctype} not supported (MP3, WAV, FLAC, OGG)")
        return AUDIO_TYPES[ctype]
    from jarvis.engines import chatterbox

    try:
        chatterbox.check_reference(data)
    except EngineError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e)) from e
    return "wav"


@router.post("/profiles/{ref}/references", response_model=ProfileOut, status_code=201, tags=["profiles"])
async def add_reference(
    ref: str,
    name: str = Form(..., description="Name of the reference (letters, digits, _ . -); same name = replaced. "
                                      "Voices: the name a request gives as voice clone:<name>"),
    file: UploadFile | None = File(None, description="Image (PNG / JPEG / WebP; transparency is kept) for image and "
                                                     "video profiles; MP3 / WAV / FLAC / OGG for music; WAV of 3 to 30 s "
                                                     "of one person speaking for speech (tts)"),
    from_file: str | None = Form(None, description="Or a stored file of one of your jobs: its key (jobs/<id>/...) "
                                                   "or URL, e.g. the character or the track you liked"),
    language: str | None = Form(None, description="Voices: the language the voice speaks (fr, en...)"),
    consent: bool | None = Form(None, description="Voices: true, you have the speaker's permission to clone this voice"),
    engine: ProfileEngine | None = None,
    key: ApiKey = Depends(require_api_key),
    db: Session = Depends(get_db),
):
    """Add a reference to a profile: what every generation with the profile keeps. Image profiles: up to 4
    images (characters, objects, style), passed to the model in order. Video: one image, the first frame
    the video animates (Wan 2.2). Music: one track whose sound the music takes. Speech (tts): up to 8
    voices, each spoken by cloning; the first is the profile's voice, the others are clone:<name>."""
    p = _editable(db, key, ref, engine)
    if p.engine not in REFERENCES_OF_ENGINE:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"A {p.engine.value} profile takes no references")
    kind, limit = REFERENCES_OF_ENGINE[p.engine]
    if not REF_NAME.match(name):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Invalid reference name")
    if (file is None) == (from_file is None):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Give 'file' or 'from_file'")
    entry = {"name": name}
    if kind == "voice":
        from jarvis.engines import chatterbox

        if not consent:
            raise HTTPException(422, "Voice cloning needs the speaker's permission: send consent=true")
        lang = chatterbox.language_of(language)
        if not lang:
            raise HTTPException(422, f"language: one of {', '.join(sorted(chatterbox.LANGUAGES))}")
        entry["language"] = lang
    storage = get_storage()
    if file is not None:
        data, ctype = await file.read(), file.content_type
        if not data or len(data) > get_settings().max_upload_bytes:
            raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Empty or too large")
    else:
        src = from_file.split("/api/v1/files/", 1)[-1]
        try:
            src = safe_key(src)
        except StorageError as e:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e
        parts = src.split("/")
        if len(parts) < 3 or parts[0] != "jobs" or not storage.exists(src):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
        owned_job(db, key, parts[1])
        ctype, data = guess_type(src), storage.get_bytes(src)
    ext = _reference_type(kind, ctype, data)
    refs = [r for r in (p.references or []) if r["name"] != name]
    if len(refs) >= limit:
        raise HTTPException(status.HTTP_409_CONFLICT, f"A {p.engine.value} profile holds up to {limit} reference"
                                                      f"{'s' if limit > 1 else ''}")
    old = [r["key"] for r in (p.references or []) if r["name"] == name and not r["key"].endswith(f".{ext}")]
    stored = storage.put_bytes(f"profiles/{p.id}/references/{name}.{ext}", data, guess_type(f"x.{ext}"))
    p.references = [*refs, {**entry, "key": stored}]
    db.commit()
    for k in old:  # same name, another file type: the previous file goes
        try:
            storage.delete(k)
        except Exception:
            pass
    db.refresh(p)
    return profile_out(p)


@router.delete("/profiles/{ref}/references/{name}", response_model=ProfileOut, tags=["profiles"])
def delete_reference(ref: str, name: str, engine: ProfileEngine | None = None,
                     key: ApiKey = Depends(require_api_key), db: Session = Depends(get_db)):
    p = _editable(db, key, ref, engine)
    gone = [r for r in (p.references or []) if r["name"] == name]
    if not gone:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such reference")
    p.references = [r for r in p.references if r["name"] != name]
    db.commit()
    for r in gone:
        try:
            get_storage().delete(r["key"])
        except Exception:
            pass
    db.refresh(p)
    return profile_out(p)


# ---------------------------------------------------------------- storyboards


@router.post("/storyboards", response_model=JobOut, status_code=202, tags=["images"])
def storyboard(req: StoryboardRequest, key: ApiKey = Depends(require_api_key), db: Session = Depends(get_db)):
    """A sequence of scenes with the same style and characters, one image each, and an MP4 of them in order.

    The profile gives the model and template, the style (prompt_template) and the reference images of
    the characters. Returns one job: its result has every scene image (transparent when asked for in
    the style) and the video. Each scene is also kept in result.scenes with its prompt and seed.
    """
    prof, ps = use_profile(db, key, req.profile, JobKind.storyboard)
    template = req.template or ps.get("template") or DEFAULT_TEMPLATE[JobKind.storyboard]
    _check_template(template, JobKind.image_generate)
    base = {**_profile_params(prof, ps), **req.params,
            **{k: v for k, v in {"width": req.width, "height": req.height}.items() if v is not None}}
    seed = req.seed if req.seed not in (None, -1) else random.randint(0, 2**32 - 1)
    scenes = [{"prompt": _styled(s.prompt, ps), "request_prompt": s.prompt,
               "seconds": s.seconds or req.seconds_per_scene, "seed": s.seed if s.seed is not None else seed}
              for s in req.scene_list()]
    job = {"template": template, "params": base, "scenes": scenes,
           "video": {"enabled": req.video, "fps": req.fps, "background": req.background}}
    refs = _reference_keys(prof, template)
    if refs:
        job["input_keys"] = refs
    return job_out(create_job(db, key, JobKind.storyboard, job, profile=prof))


# ---------------------------------------------------------------- feedback


def _feedback_out(fb: Feedback) -> FeedbackOut:
    return FeedbackOut(job_id=fb.job_id, ok=fb.ok, profile_id=fb.job.profile_id,
                       created_at=fb.created_at, updated_at=fb.updated_at)


@router.post("/feedback/{job_id}", response_model=FeedbackOut, tags=["feedback"])
def send_feedback(job_id: str, req: FeedbackIn, key: ApiKey = Depends(require_api_key),
                  db: Session = Depends(get_db)):
    """ok / nok on a task, by its uid: right after the answer or any time later. Sending again replaces it.

    Only for tasks run with a profile that was in training (`"training": true`) at the time.
    """
    job = owned_job(db, key, job_id)
    if not accepts_feedback(job):
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "This task was not run with a training profile: it does not take feedback")
    if job.status != JobStatus.succeeded:
        raise HTTPException(status.HTTP_409_CONFLICT, f"The task is {job.status.value}: feedback needs a result")
    fb = job.feedback
    if fb is None:
        fb = Feedback(job_id=job.id, ok=req.ok, api_key_id=key.id)
        db.add(fb)
    else:
        fb.ok, fb.api_key_id = req.ok, key.id
    db.commit()
    db.refresh(fb)
    return _feedback_out(fb)


@router.get("/feedback/{job_id}", response_model=FeedbackOut, tags=["feedback"])
def get_feedback(job_id: str, key: ApiKey = Depends(require_api_key), db: Session = Depends(get_db)):
    job = owned_job(db, key, job_id)
    if job.feedback is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No feedback for this task")
    return _feedback_out(job.feedback)


@router.delete("/feedback/{job_id}", status_code=204, tags=["feedback"])
def delete_feedback(job_id: str, key: ApiKey = Depends(require_api_key), db: Session = Depends(get_db)):
    job = owned_job(db, key, job_id)
    if job.feedback is not None:
        db.delete(job.feedback)
        db.commit()
    return Response(status_code=204)


def _sample(job: Job) -> FeedbackSample:
    params = dict(job.params or {})
    snap = params.pop("profile", None) or {}
    return FeedbackSample(job_id=job.id, kind=job.kind, profile_id=job.profile_id, profile=snap.get("name"),
                          ok=job.feedback.ok, input=params, output=job.result, created_at=job.created_at,
                          feedback_at=job.feedback.updated_at)


@router.get("/feedback", response_model=FeedbackList, tags=["feedback"])
def export_feedback(
    profile: str | None = Query(None, description="Profile id or name; a deleted profile's id works too"),
    engine: ProfileEngine | None = Query(None, description="To tell apart profiles with the same name"),
    ok: bool | None = Query(None, description="Only ok (true) or nok (false)"),
    format: str = Query("json", pattern="^(json|jsonl)$", description="jsonl: one sample per line, no paging"),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    key: ApiKey = Depends(require_api_key),
    db: Session = Depends(get_db),
):
    """Training samples: input, output and ok/nok of the tasks that got feedback."""
    q = select(Job).join(Feedback)
    if not key.is_admin:
        q = q.where(Job.api_key_id == key.id)
    if profile:
        p = db.get(Profile, profile)
        if p is None and (engine or db.scalar(select(Profile.id).where(Profile.name == profile).limit(1))):
            p = find_profile(db, key, profile, engine)
        q = q.where(Job.profile_id == (p.id if p else profile))
    if ok is not None:
        q = q.where(Feedback.ok == ok)
    q = q.order_by(Job.created_at)
    if format == "jsonl":
        rows = db.scalars(q).all()
        body = "".join(_sample(j).model_dump_json() + "\n" for j in rows)
        return Response(body, media_type="application/x-ndjson",
                        headers={"Content-Disposition": 'attachment; filename="feedback.jsonl"'})
    total = db.scalar(select(func.count()).select_from(q.subquery()))
    rows = db.scalars(q.limit(limit).offset(offset)).all()
    return FeedbackList(items=[_sample(j) for j in rows], total=total or 0)


# ---------------------------------------------------------------- files


@router.get("/files/{key:path}", tags=["storage"])
def get_file(key: str, request: Request, api_key: ApiKey = Depends(require_api_key), db: Session = Depends(get_db)):
    """Download a stored file (job outputs and inputs). Only the job's key (or an admin) can."""
    try:
        key = safe_key(key)
    except StorageError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e
    parts = key.split("/")
    if len(parts) < 3 or parts[0] not in ("jobs", "profiles"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    if parts[0] == "jobs":
        owned_job(db, api_key, parts[1])
    else:  # a profile's reference image: whoever can use the profile
        p = db.get(Profile, parts[1])
        if p is None or not can_use(api_key, p):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    storage = get_storage()
    if not storage.exists(key):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    headers = {"Content-Length": str(storage.size(key)),
               "Content-Disposition": f'inline; filename="{parts[-1]}"'}
    return StreamingResponse(storage.iter_chunks(key), media_type=guess_type(key), headers=headers)


# ---------------------------------------------------------------- engines health


def _fleet_nodes() -> list[dict]:
    try:
        return fleet.nodes()
    except Exception as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"Fleet state unavailable (Redis): {e}") from e


@router.get("/fleet", tags=["system"])
def fleet_status(key: ApiKey = Depends(require_api_key)):
    """The AI servers of the fleet: what each offers (models, templates), its workers, and the
    queues with the jobs waiting in them. Without fleet mode: empty."""
    s = get_settings()
    if not s.fleet:
        return {"fleet": False, "nodes": [], "queues": {}}
    nodes = _fleet_nodes()
    hub = None
    try:
        hub = json.loads(fleet.redis_client().get(fleet.HUB_KEY) or "null")
    except Exception:
        pass
    queues = {}
    for queue in sorted({q for n in nodes for q in n.get("queues") or []}):
        queues[queue] = {"servers": [n["name"] for n in nodes if queue in (n.get("queues") or [])
                                     and n.get("version_ok") is not False],
                         "pending": fleet.pending(queue)}
    if not key.is_admin:  # standard keys: what is offered, not the servers' details
        return {"fleet": True, "queues": {q: {"available": bool(v["servers"])} for q, v in queues.items()}}
    return {"fleet": True, "hub_version": hub and hub.get("version"), "nodes": nodes, "queues": queues}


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
