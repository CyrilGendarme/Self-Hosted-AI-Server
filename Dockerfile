# One image per role, from the same code:
#   api    FastAPI gateway + the llm / comfy workers (only HTTP clients to the engines)
#   audio  the audio worker: faster-whisper, Piper, and Kokoro run inside it (CPU)
#   clone  the voice-cloning worker (Chatterbox Multilingual): an environment of its own (clone.lock)
#   studio the studio voices worker (Pocket TTS, Qwen3-TTS, VoxCPM2, Ming-3.0): its own too (studio.lock)
# Reproducible: base image pinned by digest, Python packages installed from hash-locked files
# (requirements/*.lock; regenerate with scripts/update-pins.sh).
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app
WORKDIR /app
RUN useradd --create-home --uid 1000 jarvis \
 && mkdir -p /data/outputs /models/whisper /models/piper /models/kokoro /workflows \
 && chown -R jarvis /data /models /workflows
COPY requirements/api.lock requirements/
RUN pip install --require-hashes -r requirements/api.lock

FROM base AS api
COPY jarvis ./jarvis
USER jarvis
EXPOSE 8000
CMD ["uvicorn", "jarvis.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]

FROM base AS audio
RUN apt-get update \
 && apt-get install -y --no-install-recommends espeak-ng \
 && rm -rf /var/lib/apt/lists/*
COPY requirements/audio.lock requirements/
RUN pip install --require-hashes -r requirements/audio.lock
COPY jarvis ./jarvis
USER jarvis
CMD ["celery", "-A", "jarvis.worker", "worker", "-Q", "audio", "-c", "1", "-n", "audio@%h", "--loglevel=INFO"]

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS clone
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app
WORKDIR /app
RUN useradd --create-home --uid 1000 jarvis \
 && mkdir -p /data/outputs /models/chatterbox /models/chatterbox-voices /workflows \
 && chown -R jarvis /data /models /workflows
COPY requirements/clone.lock requirements/
# --no-deps: the lock is complete, but leaves out what chatterbox-tts declares and never needs (gradio)
RUN pip install --require-hashes --no-deps -r requirements/clone.lock
COPY jarvis ./jarvis
USER jarvis
CMD ["celery", "-A", "jarvis.worker", "worker", "-Q", "tts.clone", "-c", "1", "-n", "clone@%h", "--loglevel=INFO"]

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS studio
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app
WORKDIR /app
RUN useradd --create-home --uid 1000 jarvis \
 && mkdir -p /data/outputs /models/studio /workflows \
 && chown -R jarvis /data /models /workflows
COPY requirements/studio.lock requirements/
# --no-deps: the lock is complete, but leaves out what these packages declare and never need to speak
RUN pip install --require-hashes --no-deps -r requirements/studio.lock
COPY jarvis ./jarvis
USER jarvis
CMD ["celery", "-A", "jarvis.worker", "worker", "-Q", "tts.studio.pocket,tts.studio.qwen,tts.studio.voxcpm,tts.studio.ming", "-c", "1", "-n", "studio@%h", "--loglevel=INFO"]
