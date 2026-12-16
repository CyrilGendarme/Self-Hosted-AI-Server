"""Fleet servers without the S3 key: URLs signed by the hub for each job (jarvis/storage.py)."""

import base64
import json
import os
import time
import uuid
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx

from jarvis import storage
from jarvis.storage import PresignedStorage, S3Storage, StorageError, job_grants, job_grants_for

HUB_S3 = "http://garage:3900"          # the hub's endpoint, as it signs
TUNNEL_S3 = "http://127.0.0.1:13900"   # the same storage from a fleet server (its tunnel)


@pytest.fixture
def hub_s3(monkeypatch):
    s3 = S3Storage(HUB_S3, "garage", "jarvis-outputs", "GKtest", "secret")
    monkeypatch.setattr(storage, "get_storage", lambda: s3)
    return s3


@pytest.fixture
def grants(hub_s3):
    return job_grants_for("job-1", ["jobs/job-1/input/photo.png", "profiles/p1/references/a.png"])


def test_hub_signs_reads_of_the_inputs_and_writes_under_the_job(grants):
    assert set(grants["get"]) == {"jobs/job-1/input/photo.png", "profiles/p1/references/a.png"}
    url = urlsplit(grants["get"]["jobs/job-1/input/photo.png"])
    assert (url.netloc, url.path) == ("garage:3900", "/jarvis-outputs/jobs/job-1/input/photo.png")
    assert parse_qs(url.query)["X-Amz-Expires"] == [str(7 * 24 * 3600)]
    post = grants["post"]
    assert post["url"] == f"{HUB_S3}/jarvis-outputs" and post["prefix"] == "jobs/job-1/"
    policy = json.loads(base64.b64decode(post["fields"]["policy"]))
    assert ["starts-with", "$key", "jobs/job-1/"] in policy["conditions"]
    assert ["content-length-range", 0, 5 * 1024 ** 3] in policy["conditions"]
    assert "secret" not in json.dumps(grants)
    assert grants["expires"] > time.time() + 6 * 24 * 3600


def test_no_grants_without_s3(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "get_storage", lambda: storage.LocalStorage(tmp_path))
    assert job_grants_for("job-1", ["jobs/job-1/input/a.png"]) is None


@respx.mock
def test_fleet_server_reads_and_writes_through_its_tunnel(grants):
    store = PresignedStorage(TUNNEL_S3)
    job_grants.set(grants)
    get = respx.get(url__startswith=f"{TUNNEL_S3}/jarvis-outputs/jobs/job-1/input/photo.png").mock(
        return_value=httpx.Response(200, content=b"png"))
    post = respx.post(f"{TUNNEL_S3}/jarvis-outputs").mock(return_value=httpx.Response(204))
    assert store.get_bytes("jobs/job-1/input/photo.png") == b"png"
    assert get.calls[0].request.headers["host"] == "garage:3900"   # the signed host
    assert store.put_bytes("jobs/job-1/00_out.png", b"out", "image/png") == "jobs/job-1/00_out.png"
    body = post.calls[0].request.content
    assert b'name="key"\r\n\r\njobs/job-1/00_out.png' in body and b'name="policy"' in body


def test_fleet_server_cannot_go_beyond_its_job(grants):
    store = PresignedStorage(TUNNEL_S3)
    job_grants.set(grants)
    with pytest.raises(StorageError, match="No write access"):
        store.put_bytes("jobs/job-2/x.png", b"x")
    with pytest.raises(StorageError, match="No read access"):
        store.get_bytes("jobs/job-2/input/x.png")
    job_grants.set({**grants, "expires": time.time() - 1})
    with pytest.raises(StorageError, match="expired"):
        store.get_bytes("jobs/job-1/input/photo.png")
    job_grants.set(None)
    with pytest.raises(StorageError, match="without signed URLs"):
        store.put_bytes("jobs/job-1/x.png", b"x")


def test_dispatch_carries_the_grants(grants, monkeypatch):
    """Each dispatch signs again (a job dispatched again after a lost server gets fresh URLs)."""
    from jarvis import worker
    from jarvis.config import get_settings
    from jarvis.db import Job, JobKind

    sent = []
    monkeypatch.setattr(get_settings(), "fleet", True)
    monkeypatch.setattr(worker.run_job, "apply_async",
                        lambda args, kwargs, queue: sent.append(kwargs) or type("R", (), {"id": "t"})())
    job = Job(id="job-1", kind=JobKind.image_edit, lease_token="tok",
              params={"template": "img2img_sd15", "input_keys": {"input_image": "jobs/job-1/input/photo.png"}})
    worker.enqueue(job)
    assert list(sent[0]["grants"]["get"]) == ["jobs/job-1/input/photo.png"]


GARAGE = os.environ.get("JARVIS_TEST_S3")   # endpoint,key id,secret,bucket of a real S3 (e.g. Garage)


@pytest.mark.skipif(not GARAGE, reason="JARVIS_TEST_S3 not set: no real S3 to try the signatures on")
def test_against_a_real_s3(monkeypatch):
    """The signatures as an S3 checks them, reached under another host (as through a tunnel)."""
    endpoint, key_id, secret, bucket = GARAGE.split(",")
    signed_as = endpoint.replace("127.0.0.1", "localhost")
    hub = S3Storage(signed_as, "garage", bucket, key_id, secret)
    direct = S3Storage(endpoint, "garage", bucket, key_id, secret)
    job = f"test-{uuid.uuid4().hex[:8]}"
    direct.put_bytes(f"jobs/{job}/input/in.txt", b"input", "text/plain")
    monkeypatch.setattr(storage, "get_storage", lambda: hub)
    job_grants.set(job_grants_for(job, [f"jobs/{job}/input/in.txt"]))
    server = PresignedStorage(endpoint)
    try:
        assert server.get_bytes(f"jobs/{job}/input/in.txt") == b"input"
        server.put_bytes(f"jobs/{job}/out.wav", b"RIFF", "audio/wav")
        assert direct.get_bytes(f"jobs/{job}/out.wav") == b"RIFF"
        assert direct.client.head_object(Bucket=bucket, Key=f"jobs/{job}/out.wav")["ContentType"] == "audio/wav"
        with pytest.raises(StorageError):   # the policy itself refuses another prefix
            post = job_grants.get()["post"]
            job_grants.set({**job_grants.get(), "post": {**post, "prefix": "jobs/"}})
            server.put_bytes("jobs/other/x.txt", b"x")
    finally:
        for k in (f"jobs/{job}/input/in.txt", f"jobs/{job}/out.wav", "jobs/other/x.txt"):
            direct.delete(k)
