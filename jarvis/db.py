"""Database: SQLAlchemy models (jobs, API keys, profiles, feedback) and sessions."""

import enum
import uuid
from datetime import datetime, timezone
from functools import lru_cache

from sqlalchemy import JSON, DateTime, Enum, ForeignKey, String, Text, UniqueConstraint, create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

from jarvis.config import get_settings


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class JobStatus(str, enum.Enum):
    queued = "queued"
    running = "running"
    succeeded = "succeeded"
    failed = "failed"
    cancelled = "cancelled"


class JobKind(str, enum.Enum):
    chat = "chat"
    image_generate = "image_generate"
    image_edit = "image_edit"
    video_generate = "video_generate"
    audio_transcribe = "audio_transcribe"
    audio_synthesize = "audio_synthesize"
    storyboard = "storyboard"
    music_generate = "music_generate"
    short_video = "short_video"


# Celery queue of each kind: one worker pool per engine family
QUEUE_OF_KIND = {
    JobKind.chat: "llm",
    JobKind.image_generate: "comfy",
    JobKind.image_edit: "comfy",
    JobKind.video_generate: "comfy",
    JobKind.audio_transcribe: "audio",
    JobKind.audio_synthesize: "audio",
    JobKind.storyboard: "comfy",
    JobKind.music_generate: "comfy",
    JobKind.short_video: "comfy",
}


class ProfileEngine(str, enum.Enum):
    llm = "llm"        # chat (Ollama)
    image = "image"    # image_generate, image_edit (ComfyUI)
    video = "video"    # video_generate, short_video (ComfyUI)
    music = "music"    # music_generate (ComfyUI, ACE-Step)
    tts = "tts"        # audio_synthesize (Piper)
    stt = "stt"        # audio_transcribe (faster-whisper)


ENGINE_OF_KIND = {
    JobKind.chat: ProfileEngine.llm,
    JobKind.image_generate: ProfileEngine.image,
    JobKind.image_edit: ProfileEngine.image,
    JobKind.video_generate: ProfileEngine.video,
    JobKind.audio_synthesize: ProfileEngine.tts,
    JobKind.audio_transcribe: ProfileEngine.stt,
    JobKind.storyboard: ProfileEngine.image,
    JobKind.music_generate: ProfileEngine.music,
    JobKind.short_video: ProfileEngine.video,
}


class ApiKey(Base):
    __tablename__ = "jarvis_api_keys"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    name: Mapped[str] = mapped_column(String(100), unique=True)
    # sha256 of the key: the key itself is shown once, at creation
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    prefix: Mapped[str] = mapped_column(String(16))
    is_admin: Mapped[bool] = mapped_column(default=False)
    revoked: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Job(Base):
    __tablename__ = "jarvis_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    api_key_id: Mapped[str | None] = mapped_column(ForeignKey("jarvis_api_keys.id"), index=True, nullable=True)
    kind: Mapped[JobKind] = mapped_column(Enum(JobKind, native_enum=False, length=32))
    status: Mapped[JobStatus] = mapped_column(
        Enum(JobStatus, native_enum=False, length=16), default=JobStatus.queued, index=True
    )
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    # Engine output: text, transcript, the stored files ({"files": [{"key", "url", ...}]})
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    progress: Mapped[float | None] = mapped_column(nullable=True)
    celery_task_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Profile used, if any. No foreign key: the job and its feedback outlive a deleted profile
    profile_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    # Lease: a worker runs a job only by claiming it with the token of its dispatch, keeps it alive
    # (heartbeat_at) and writes only while the token is still its own. Fleet: no job runs twice.
    lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int | None] = mapped_column(nullable=True)
    # Where it ran (the server's name in the fleet, or the worker's host)
    node: Mapped[str | None] = mapped_column(String(200), nullable=True, index=True)

    feedback: Mapped["Feedback | None"] = relationship(back_populates="job", uselist=False, lazy="selectin")


class Profile(Base):
    """A named preset for one engine and model: model + settings (system prompt, options, template...)."""

    __tablename__ = "jarvis_profiles"
    __table_args__ = (UniqueConstraint("engine", "name", name="uq_jarvis_profiles_engine_name"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    name: Mapped[str] = mapped_column(String(100))
    engine: Mapped[ProfileEngine] = mapped_column(Enum(ProfileEngine, native_enum=False, length=16), index=True)
    # Ollama model, ComfyUI checkpoint, Piper voice or Whisper size; empty = server default
    model: Mapped[str | None] = mapped_column(String(200), nullable=True, index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    settings: Mapped[dict] = mapped_column(JSON, default=dict)
    # Reference images (image profiles: the character, object or style to keep): [{"name", "key"}],
    # files in the storage under profiles/<id>/references/
    references: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Training: the jobs run with this profile accept ok/nok feedback
    training: Mapped[bool] = mapped_column(default=False)
    # Shared: every key can use it; otherwise only its owner (and admins)
    shared: Mapped[bool] = mapped_column(default=False)
    owner_key_id: Mapped[str | None] = mapped_column(ForeignKey("jarvis_api_keys.id"), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Feedback(Base):
    """ok/nok on one job, sent with the answer or any time later. One per job: the last one wins."""

    __tablename__ = "jarvis_feedback"

    job_id: Mapped[str] = mapped_column(ForeignKey("jarvis_jobs.id", ondelete="CASCADE"), primary_key=True)
    ok: Mapped[bool] = mapped_column()
    api_key_id: Mapped[str | None] = mapped_column(ForeignKey("jarvis_api_keys.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    job: Mapped[Job] = relationship(back_populates="feedback")


@lru_cache
def get_engine():
    url = get_settings().database_url
    kwargs = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs = {"connect_args": {"check_same_thread": False}}
    return create_engine(url, **kwargs)


@lru_cache
def get_sessionmaker() -> sessionmaker:
    return sessionmaker(bind=get_engine(), expire_on_commit=False)


# Columns added after a table first shipped: create_all does not add columns to existing tables
_ADDED_COLUMNS = {
    "jarvis_jobs": {"profile_id": "VARCHAR(36)", "lease_token": "CHAR(36)", "heartbeat_at": "TIMESTAMP WITH TIME ZONE",
                    "attempts": "INTEGER", "node": "VARCHAR(200)"},
    "jarvis_profiles": {"references": "JSON"},
}


def init_db() -> None:
    """Create the tables and add missing columns (idempotent)."""
    engine = get_engine()
    Base.metadata.create_all(engine)
    insp = inspect(engine)
    quote = engine.dialect.identifier_preparer.quote  # "references" is reserved in Postgres
    with engine.begin() as conn:
        for table, columns in _ADDED_COLUMNS.items():
            have = {c["name"] for c in insp.get_columns(table)}
            for name, ddl in columns.items():
                if name not in have:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {quote(name)} {ddl}"))
                    if ddl.startswith("VARCHAR"):
                        conn.execute(text(
                            f"CREATE INDEX IF NOT EXISTS ix_{table}_{name} ON {table} ({quote(name)})"))


def get_db():
    """FastAPI dependency."""
    session = get_sessionmaker()()
    try:
        yield session
    finally:
        session.close()
