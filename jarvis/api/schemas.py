"""Request / response models of the public API (the stable contract for applications)."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from jarvis.db import JobKind, JobStatus


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str
    images: list[str] | None = Field(None, description="Base64 images, for multimodal models")


class ChatRequest(BaseModel):
    prompt: str | None = Field(None, description="Shortcut for a single user message")
    messages: list[ChatMessage] | None = None
    system: str | None = None
    model: str | None = Field(None, description="Ollama model; default JARVIS_OLLAMA_DEFAULT_MODEL")
    options: dict[str, Any] | None = Field(None, description="Ollama options: temperature, num_ctx, ...")
    think: bool | None = Field(None, description="Thinking models (qwen3...): enable/disable reasoning")
    run_async: bool = Field(False, alias="async", description="Queue as a job instead of answering now")

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def _one_input(self):
        if not self.prompt and not self.messages:
            raise ValueError("Give 'prompt' or 'messages'")
        return self

    def to_messages(self) -> list[dict]:
        msgs = [m.model_dump(exclude_none=True) for m in self.messages or []]
        if self.prompt:
            msgs.append({"role": "user", "content": self.prompt})
        return msgs


class ChatResponse(BaseModel):
    model: str
    content: str
    thinking: str | None = None
    done_reason: str | None = None
    usage: dict[str, Any] = {}


class ImageGenerateRequest(BaseModel):
    prompt: str | None = None
    negative_prompt: str | None = None
    width: int | None = Field(None, ge=64, le=2048)
    height: int | None = Field(None, ge=64, le=2048)
    steps: int | None = Field(None, ge=1, le=150)
    cfg: float | None = Field(None, ge=0, le=30)
    seed: int | None = Field(None, description="-1 or empty: random")
    sampler: str | None = None
    scheduler: str | None = None
    batch_size: int | None = Field(None, ge=1, le=8)
    checkpoint: str | None = Field(None, description="File in ComfyUI models/checkpoints")
    template: str = Field("txt2img_sd15", description="Workflow template (GET /api/v1/workflows)")
    params: dict[str, Any] = Field(default_factory=dict, description="Extra template parameters")
    workflow: dict[str, Any] | None = Field(None, description="Raw ComfyUI API workflow (admin keys only)")

    def template_params(self) -> dict:
        fixed = self.model_dump(exclude={"template", "params", "workflow"}, exclude_none=True)
        return {**self.params, **fixed}


class VideoGenerateRequest(ImageGenerateRequest):
    template: str = "animatediff_txt2vid"
    frames: int | None = Field(None, ge=2, le=128)
    fps: int | None = Field(None, ge=1, le=60)
    width: int | None = Field(None, ge=64, le=1024)
    height: int | None = Field(None, ge=64, le=1024)


class SynthesizeRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=20000)
    voice: str | None = Field(None, description="Piper voice (GET /api/v1/audio/voices)")
    length_scale: float | None = Field(None, gt=0.1, lt=5, description=">1 slower, <1 faster")
    speaker_id: int | None = None


class JobOut(BaseModel):
    id: str
    kind: JobKind
    status: JobStatus
    progress: float | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    status_url: str

    model_config = {"from_attributes": True}


class JobList(BaseModel):
    items: list[JobOut]
    total: int
