"""API keys: creation, hashing, and the FastAPI dependency checking them."""

import hashlib
import secrets

from fastapi import Depends, HTTPException, Security, status
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from jarvis.db import ApiKey, get_db, utcnow

KEY_PREFIX = "jv_"

_header = APIKeyHeader(name="X-API-Key", auto_error=False)
_bearer = HTTPBearer(auto_error=False)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def create_api_key(db: Session, name: str, is_admin: bool = False) -> tuple[ApiKey, str]:
    """Create a key; returns the row and the plain key (shown once)."""
    plain = KEY_PREFIX + secrets.token_urlsafe(32)
    row = ApiKey(name=name, key_hash=hash_key(plain), prefix=plain[:10], is_admin=is_admin)
    db.add(row)
    db.commit()
    return row, plain


def require_api_key(
    header_key: str | None = Security(_header),
    bearer: HTTPAuthorizationCredentials | None = Security(_bearer),
    db: Session = Depends(get_db),
) -> ApiKey:
    """Accepts `X-API-Key: <key>` or `Authorization: Bearer <key>`."""
    key = header_key or (bearer.credentials if bearer else None)
    if not key:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing API key (X-API-Key header)")
    row = db.scalar(select(ApiKey).where(ApiKey.key_hash == hash_key(key)))
    if row is None or row.revoked:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid API key")
    row.last_used_at = utcnow()
    db.commit()
    return row


def require_admin(key: ApiKey = Depends(require_api_key)) -> ApiKey:
    if not key.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admin key required")
    return key
