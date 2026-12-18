from datetime import datetime, timedelta, timezone
from typing import Any

import bcrypt
import jwt

from app.core.config import get_settings

ALGORITHM = "HS256"


class InvalidTokenError(Exception):
    """The bearer token cannot be trusted."""


def _clip(plain: str) -> bytes:
    return plain.encode("utf-8")[:72]  # bcrypt's input limit


def hash_password(plain: str) -> str:
    return bcrypt.hashpw(_clip(plain), bcrypt.gensalt(rounds=10)).decode("ascii")


def verify_password(plain: str, hashed: str) -> bool:
    if not hashed:
        return False
    try:
        return bcrypt.checkpw(_clip(plain), hashed.encode("ascii"))
    except (ValueError, TypeError):
        return False


def create_access_token(subject: str, ttl_minutes: int | None = None) -> str:
    s = get_settings()
    now = datetime.now(timezone.utc)
    claims = {"sub": subject, "iat": now, "exp": now + timedelta(minutes=ttl_minutes or s.access_token_ttl_minutes)}
    return jwt.encode(claims, s.jwt_secret, algorithm=ALGORITHM)


def safe_decode(token: str) -> dict[str, Any]:
    try:
        return jwt.decode(token, get_settings().jwt_secret, algorithms=[ALGORITHM])
    except jwt.PyJWTError as e:
        raise InvalidTokenError(str(e)) from e
