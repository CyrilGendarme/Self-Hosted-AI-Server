"""Storage of inputs and generated files: a local folder or an S3 bucket (R2-storage / Garage).

Keys look like `jobs/<job_id>/<filename>`. Clients fetch files through the gateway
(`GET /api/v1/files/<key>`), so the storage itself never has to be reachable from them.
"""

import mimetypes
import shutil
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Iterator, Protocol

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


@lru_cache
def get_storage() -> Storage:
    s = get_settings()
    if s.storage_backend == "s3":
        return S3Storage(s.s3_endpoint_url, s.s3_region, s.s3_bucket, s.s3_access_key_id, s.s3_secret_access_key)
    if s.storage_backend == "local":
        return LocalStorage(s.storage_local_root)
    raise ValueError(f"Unknown JARVIS_STORAGE_BACKEND: {s.storage_backend!r} (local or s3)")


def file_url(key: str) -> str:
    return f"{get_settings().public_base_url.rstrip('/')}/api/v1/files/{key}"
