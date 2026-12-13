"""JARVIS API gateway: the single entry point applications talk to."""

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from jarvis import __version__
from jarvis.api.routes import router
from jarvis.db import init_db


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="JARVIS AI Platform",
    version=__version__,
    description="Self-hosted AI gateway: LLM (Ollama), images and video (ComfyUI), "
    "speech recognition (faster-whisper), text-to-speech (Piper). "
    "Authenticate with the `X-API-Key` header.",
    lifespan=lifespan,
)
app.include_router(router)
app.mount("/ui", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="test-ui")


@app.get("/health", tags=["system"])
def health():
    """Liveness (no API key needed)."""
    return {"status": "online", "service": "jarvis-api", "version": __version__}
