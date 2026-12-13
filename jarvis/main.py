"""JARVIS API gateway: the single entry point applications talk to."""

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from jarvis import __version__
from jarvis.api.routes import router
from jarvis.config import get_settings
from jarvis.db import init_db
from jarvis.fleet import publish_hub
from jarvis.leases import start_sweeper


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    stop = None
    if not get_settings().celery_eager:  # tests and inline runs: no background threads
        if get_settings().fleet:
            try:
                publish_hub()  # the agents' workers wait for the hub's version
            except Exception as e:
                logging.getLogger("jarvis").warning("Fleet: hub version not published yet: %s", e)
        stop = start_sweeper()
    yield
    if stop:
        stop.set()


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
