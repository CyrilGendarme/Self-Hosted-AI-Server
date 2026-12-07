# One image per role, from the same code:
#   api    FastAPI gateway + the llm / comfy workers (only HTTP clients to the engines)
#   audio  the audio worker: faster-whisper and Piper run inside it (CPU)
FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
RUN useradd --create-home --uid 1000 jarvis \
 && mkdir -p /data/outputs /models/whisper /models/piper /workflows \
 && chown -R jarvis /data /models /workflows
COPY pyproject.toml ./
COPY jarvis ./jarvis
RUN pip install .

FROM base AS api
USER jarvis
EXPOSE 8000
CMD ["uvicorn", "jarvis.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]

FROM base AS audio
RUN pip install ".[audio]"
USER jarvis
CMD ["celery", "-A", "jarvis.worker", "worker", "-Q", "audio", "-c", "1", "-n", "audio@%h", "--loglevel=INFO"]
