import os
import tempfile
from pathlib import Path

_tmp = Path(tempfile.mkdtemp(prefix="jarvis-tests-"))
os.environ.update({
    "JARVIS_DATABASE_URL": f"sqlite:///{(_tmp / 'test.db').as_posix()}",
    "JARVIS_CELERY_EAGER": "true",
    "JARVIS_REDIS_URL": "memory://",
    "JARVIS_STORAGE_BACKEND": "local",
    "JARVIS_STORAGE_LOCAL_ROOT": str(_tmp / "outputs"),
    "JARVIS_OLLAMA_URL": "http://ollama.test",
    "JARVIS_COMFYUI_URL": "http://comfy.test",
    "JARVIS_COMFYUI_POLL_INTERVAL": "0.01",
    "JARVIS_PIPER_VOICES_DIR": str(_tmp / "voices"),
})

from jarvis.config import Settings, get_settings  # noqa: E402

Settings.model_config["env_file"] = None  # keep this machine's .env out of the tests
get_settings.cache_clear()

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from jarvis.auth import create_api_key  # noqa: E402
from jarvis.db import get_sessionmaker, init_db  # noqa: E402
from jarvis.main import app  # noqa: E402


@pytest.fixture(scope="session")
def client():
    init_db()
    with TestClient(app) as c:
        yield c


def _key(name, admin=False):
    init_db()
    with get_sessionmaker()() as db:
        _, plain = create_api_key(db, name, admin)
    return {"X-API-Key": plain}


@pytest.fixture(scope="session")
def auth():
    return _key("tests")


@pytest.fixture(scope="session")
def admin_auth():
    return _key("tests-admin", admin=True)


@pytest.fixture(scope="session")
def other_auth():
    return _key("tests-other")
