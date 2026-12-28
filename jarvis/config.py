"""Settings, read from the environment (and a local .env file)."""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Empty values (JARVIS_X= in .env) mean "the default"
    model_config = SettingsConfigDict(env_file=".env", env_prefix="JARVIS_", extra="ignore", env_ignore_empty=True)

    # Database: the bundled Postgres ("db" service) by default; any Postgres URL works
    database_url: str = "postgresql+psycopg://jarvis:jarvis@db:5432/jarvis"

    # Redis: Celery broker + result backend
    redis_url: str = "redis://redis:6379/0"

    # When true, tasks run inline in the API process (tests, debugging without workers)
    celery_eager: bool = False

    # AI server fleet (docs/reference.md "Fleet"): one queue per model / workflow, run by the jarvis-node
    # agents of the servers offering it. False: the compose workers' engine queues (one machine).
    fleet: bool = False
    # Set by the agent on its workers: the server's name (jobs show where they ran)
    node_name: str | None = None
    # A running job's worker renews its lease every heartbeat; a job without one for
    # lease_timeout_s lost its server (asleep, cut off, dead): run again elsewhere, up to max_attempts
    heartbeat_s: float = 20.0
    lease_timeout_s: float = 180.0
    max_attempts: int = 2

    # Engines. host.docker.internal = the Windows/Linux host from inside the containers
    ollama_url: str = "http://host.docker.internal:11434"
    ollama_default_model: str = "qwen3:4b-instruct"
    ollama_timeout: float = 600.0  # seconds; thinking models on CPU can take minutes
    # CPU threads for generation when a request does not set options.num_thread. Empty = Ollama's
    # choice. On hybrid CPUs (performance + efficiency cores) fewer threads can be much faster.
    ollama_num_thread: int | None = None
    # The most threads a request may ask for (fleet nodes set it from their CPU ceiling, 90 % at most)
    ollama_max_thread: int | None = None
    # Layers Ollama puts on the GPU when a request does not say: 0 = CPU only (a node whose GPU is off)
    ollama_num_gpu: int | None = None
    # A fleet worker rests this long after each job before it takes the next (its result is already saved):
    # no CPU at 100 % for hours on a shared VPS. Set per server ([node] rest_between_jobs_s); 0: none.
    rest_after_job_s: float = 0.0

    # Images, in a fleet: a template whose license forbids commercial use (qwen21) is picked by itself
    # only when no other one is offered. True: never, it has to be asked for by name
    default_commercial_only: bool = False

    comfyui_url: str = "http://host.docker.internal:8188"
    comfyui_timeout: float = 1800.0
    comfyui_poll_interval: float = 1.0
    comfyui_default_checkpoint: str = "v1-5-pruned-emaonly-fp16.safetensors"
    # Extra / overriding workflow templates (JSON in ComfyUI API format)
    workflows_dir: Path | None = None

    whisper_model: str = "small"
    # Hugging Face revision of the model (versions.env pins the one of "small"); empty = latest
    whisper_revision: str | None = None
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"
    whisper_download_root: Path = Path("/models/whisper")

    piper_voices_dir: Path = Path("/models/piper")
    piper_default_voice: str = "en_US-kristin-medium"
    # Fleet: the speakers this server offers, set by its agent (capabilities.tts.voices), JSON:
    # {"fr_FR-mls-medium": ["1840", "3698"], ...}; a model not named offers all its speakers
    piper_speakers: str = ""

    # Voice cloning (Chatterbox Multilingual): the clone workers only
    chatterbox_dir: Path = Path("/models/chatterbox")
    chatterbox_voices_dir: Path = Path("/models/chatterbox-voices")  # this server's reference voices
    chatterbox_revision: str = "5bb1f6ee58e50c3b8d408bc82a6d3740c2db6e18"  # ResembleAI/chatterbox
    chatterbox_device: str = "auto"  # auto (cuda if there is one), cpu, cuda
    # Studio voices (Pocket TTS, Qwen3-TTS, VoxCPM2, Ming-3.0; jarvis/engines/studio.py): the studio workers only
    studio_dir: Path = Path("/models/studio")

    # Storage of generated files: "local" (a folder) or "s3" (R2-storage / Garage, any S3);
    # "presigned" on a fleet's AI servers (URLs signed by the hub for each job)
    storage_backend: str = "local"
    storage_local_root: Path = Path("/data/outputs")
    s3_endpoint_url: str = "http://r2s-garage:3900"
    s3_region: str = "garage"
    s3_bucket: str = "jarvis-outputs"
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    # Fleet: the AI servers get no S3 key, only URLs signed per job ("presigned" backend there)
    s3_presign_ttl_s: int = 7 * 24 * 3600   # a job may wait that long in its queue (S3's maximum)
    s3_presign_max_bytes: int = 5 * 1024 ** 3   # per file written by a job (S3's form upload maximum)

    # Limits
    max_upload_bytes: int = 200 * 1024 * 1024

    # Public base URL used to build file URLs returned to clients
    public_base_url: str = "http://localhost:18000"


@lru_cache
def get_settings() -> Settings:
    return Settings()
