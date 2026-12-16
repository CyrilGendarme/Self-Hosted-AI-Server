"""Storage of inputs and generated files: a local folder or an S3 bucket (R2-storage / Garage).

Keys look like `jobs/<job_id>/<filename>`. Clients fetch files through the gateway
(`GET /api/v1/files/<key>`), so the storage itself never has to be reachable from them.

AI servers of a fleet hold no S3 key ("presigned" backend): each dispatch of a job carries URLs
signed by the hub for that job only (read its inputs, write under jobs/<job_id>/), valid
JARVIS_S3_PRESIGN_TTL_S. A server that is removed, or whose files leak, can do nothing more.
"""

import contextvars
import mimetypes
import shutil
import time
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Iterator, Protocol
from urllib.parse import urlsplit, urlunsplit

from jarvis.config import get_settings


class StorageError(Exception):
    pass


def safe_key(key: str) -> str:
    """Normalize a key and refuse path traversal."""
    p = PurePosixPath(key.replace("\\", "/"))
    if p.is_absolute() or ".." in p.parts or not p.parts:
        raise StorageError(f"Invalid key: {key!r}")
    return str(p)


def guess_type(key: str) -> str:
    return mimetypes.guess_type(key)[0] or "application/octet-stream"


class Storage(Protocol):
    def put_bytes(self, key: str, data: bytes, content_type: str | None = None) -> str: ...
    def put_file(self, key: str, fileobj: BinaryIO, content_type: str | None = None) -> str: ...
    def get_bytes(self, key: str) -> bytes: ...
    def iter_chunks(self, key: str, chunk_size: int = 1024 * 1024) -> Iterator[bytes]: ...
    def exists(self, key: str) -> bool: ...
    def size(self, key: str) -> int: ...
    def delete(self, key: str) -> None: ...


class LocalStorage:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        return self.root / safe_key(key)

    def put_bytes(self, key, data, content_type=None):
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return safe_key(key)

    def put_file(self, key, fileobj, content_type=None):
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as out:
            shutil.copyfileobj(fileobj, out)
        return safe_key(key)

    def get_bytes(self, key):
        try:
            return self._path(key).read_bytes()
        except FileNotFoundError as e:
            raise StorageError(f"Not found: {key}") from e

    def iter_chunks(self, key, chunk_size=1024 * 1024):
        path = self._path(key)
        if not path.is_file():
            raise StorageError(f"Not found: {key}")
        with path.open("rb") as f:
            while chunk := f.read(chunk_size):
                yield chunk

    def exists(self, key):
        return self._path(key).is_file()

    def size(self, key):
        return self._path(key).stat().st_size

    def delete(self, key):
        self._path(key).unlink(missing_ok=True)


class S3Storage:
    """Any S3 API; defaults fit R2-storage (Garage: region `garage`, path-style URLs)."""

    def __init__(self, endpoint_url, region, bucket, access_key_id, secret_access_key):
        import boto3
        from botocore.config import Config

        self.bucket = bucket
        self.client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            region_name=region,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            config=Config(s3={"addressing_style": "path"}, signature_version="s3v4"),
        )

    def put_bytes(self, key, data, content_type=None):
        key = safe_key(key)
        self.client.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type or guess_type(key))
        return key

    def put_file(self, key, fileobj, content_type=None):
        key = safe_key(key)
        self.client.upload_fileobj(
            fileobj, self.bucket, key, ExtraArgs={"ContentType": content_type or guess_type(key)}
        )
        return key

    def get_bytes(self, key):
        try:
            return self.client.get_object(Bucket=self.bucket, Key=safe_key(key))["Body"].read()
        except self.client.exceptions.NoSuchKey as e:
            raise StorageError(f"Not found: {key}") from e

    def iter_chunks(self, key, chunk_size=1024 * 1024):
        try:
            body = self.client.get_object(Bucket=self.bucket, Key=safe_key(key))["Body"]
        except self.client.exceptions.NoSuchKey as e:
            raise StorageError(f"Not found: {key}") from e
        yield from body.iter_chunks(chunk_size)

    def exists(self, key):
        from botocore.exceptions import ClientError

        try:
            self.client.head_object(Bucket=self.bucket, Key=safe_key(key))
            return True
        except ClientError:
            return False

    def size(self, key):
        return self.client.head_object(Bucket=self.bucket, Key=safe_key(key))["ContentLength"]

    def delete(self, key):
        self.client.delete_object(Bucket=self.bucket, Key=safe_key(key))

    def presign_get(self, key: str, expires_s: int) -> str:
        return self.client.generate_presigned_url(
            "get_object", Params={"Bucket": self.bucket, "Key": safe_key(key)}, ExpiresIn=expires_s)

    def presign_post(self, prefix: str, expires_s: int, max_bytes: int) -> dict:
        """A form upload allowed for any key under prefix: {url, fields}."""
        prefix = safe_key(prefix).rstrip("/") + "/"
        post = self.client.generate_presigned_post(
            self.bucket, prefix + "${filename}", ExpiresIn=expires_s,
            Conditions=[["starts-with", "$key", prefix], ["starts-with", "$Content-Type", ""],
                        ["content-length-range", 0, max_bytes]])
        post["fields"]["bucket"] = self.bucket   # in the policy; Garage wants it in the form too
        return post


# ---------------------------------------------------------------- presigned (fleet servers)

# The grants of the job this worker runs: {"get": {key: url}, "post": {url, fields, prefix}, "expires": ts}
job_grants: contextvars.ContextVar[dict | None] = contextvars.ContextVar("job_grants", default=None)


def job_grants_for(job_id: str, input_keys: list[str]) -> dict | None:
    """What one job may do in the storage, signed here (the hub): None when the storage is not S3."""
    s = get_settings()
    storage = get_storage()
    if not isinstance(storage, S3Storage):
        return None
    ttl = s.s3_presign_ttl_s
    post = storage.presign_post(f"jobs/{job_id}", ttl, s.s3_presign_max_bytes)
    return {"get": {safe_key(k): storage.presign_get(k, ttl) for k in input_keys if k},
            "post": {**post, "prefix": f"jobs/{job_id}/"}, "expires": int(time.time()) + ttl}


class PresignedStorage:
    """A fleet server's storage: only the signed URLs of the job it runs (job_grants), sent to
    JARVIS_S3_ENDPOINT_URL when set (this server's end of the tunnel to the hub's S3) with the
    signed host kept in the Host header."""

    def __init__(self, endpoint_url: str | None):
        self.endpoint = urlsplit(endpoint_url) if endpoint_url else None

    def _grants(self) -> dict:
        grants = job_grants.get()
        if not grants:
            raise StorageError("No storage access for this job (dispatched without signed URLs)")
        if grants.get("expires") and time.time() > grants["expires"]:
            raise StorageError("The job's storage access expired (JARVIS_S3_PRESIGN_TTL_S): dispatch it again")
        return grants

    def _route(self, url: str) -> tuple[str, dict]:
        """(URL to call, headers): through this server's endpoint, signed for the hub's."""
        parts = urlsplit(url)
        if not self.endpoint or (parts.scheme, parts.netloc) == (self.endpoint.scheme, self.endpoint.netloc):
            return url, {}
        return urlunsplit((self.endpoint.scheme, self.endpoint.netloc, parts.path, parts.query, "")), {"Host": parts.netloc}

    def put_bytes(self, key, data, content_type=None):
        import httpx

        key = safe_key(key)
        post = self._grants().get("post") or {}
        if not post.get("prefix") or not key.startswith(post["prefix"]):
            raise StorageError(f"No write access to {key} for this job")
        ctype = content_type or guess_type(key)
        url, headers = self._route(post["url"])
        fields = {**post["fields"], "key": key, "Content-Type": ctype}
        response = httpx.post(url, data=fields, files={"file": (PurePosixPath(key).name, data, ctype)},
                              headers=headers, timeout=600)
        if response.status_code >= 300:
            raise StorageError(f"Upload of {key} refused ({response.status_code}): {response.text[:300]}")
        return key

    def put_file(self, key, fileobj, content_type=None):
        return self.put_bytes(key, fileobj.read(), content_type)

    def _get(self, key):
        import httpx

        signed = self._grants()["get"].get(safe_key(key))
        if not signed:
            raise StorageError(f"No read access to {key} for this job")
        url, headers = self._route(signed)
        response = httpx.get(url, headers=headers, timeout=600)
        if response.status_code == 404:
            raise StorageError(f"Not found: {key}")
        if response.status_code >= 300:
            raise StorageError(f"Download of {key} refused ({response.status_code}): {response.text[:300]}")
        return response.content

    def get_bytes(self, key):
        return self._get(key)

    def iter_chunks(self, key, chunk_size=1024 * 1024):
        data = self._get(key)
        for i in range(0, len(data), chunk_size):
            yield data[i:i + chunk_size]

    def exists(self, key):
        raise StorageError("A fleet server does not list the storage")

    size = exists

    def delete(self, key):
        raise StorageError("A fleet server does not delete from the storage")


@lru_cache
def get_storage() -> Storage:
    s = get_settings()
    if s.storage_backend == "s3":
        return S3Storage(s.s3_endpoint_url, s.s3_region, s.s3_bucket, s.s3_access_key_id, s.s3_secret_access_key)
    if s.storage_backend == "local":
        return LocalStorage(s.storage_local_root)
    if s.storage_backend == "presigned":
        return PresignedStorage(s.s3_endpoint_url or None)
    raise ValueError(f"Unknown JARVIS_STORAGE_BACKEND: {s.storage_backend!r} (local, s3 or presigned)")


def file_url(key: str) -> str:
    return f"{get_settings().public_base_url.rstrip('/')}/api/v1/files/{key}"
