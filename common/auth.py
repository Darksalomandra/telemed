"""Подписанные короткоживущие токены для двух ролей комнаты."""

import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
import time

ROLES = ("doctor", "patient")
_ROOM = re.compile(r"[A-Za-z0-9_-]{16,64}\Z")
_PART = re.compile(r"[A-Za-z0-9_-]+\Z")


def _encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _decode(part: str) -> bytes:
    data = base64.b64decode(part + "=" * (-len(part) % 4), altchars=b"-_", validate=True)
    if _encode(data) != part:
        raise ValueError("Invalid token encoding")
    return data


_HEADER = _encode(b'{"alg":"HS256","typ":"JWT"}')


def issue_token(secret: str, room_id: str, role: str, exp: int) -> str:
    payload = json.dumps(
        {"room_id": room_id, "role": role, "exp": exp, "jti": secrets.token_urlsafe(16)},
        separators=(",", ":"),
    ).encode()
    message = f"{_HEADER}.{_encode(payload)}"
    signature = hmac.new(secret.encode(), message.encode(), hashlib.sha256).digest()
    return f"{message}.{_encode(signature)}"


def verify_token(secret: str, token: str, *, now: float | None = None) -> dict:
    if not isinstance(token, str) or len(token) > 1024:
        raise ValueError("Invalid token")
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != _HEADER or any(not _PART.fullmatch(part) for part in parts):
        raise ValueError("Invalid token")
    message = ".".join(parts[:2]).encode()
    signature = _encode(hmac.new(secret.encode(), message, hashlib.sha256).digest())
    if not hmac.compare_digest(signature, parts[2]):
        raise ValueError("Invalid token")
    try:
        claims = json.loads(_decode(parts[1]))
    except (ValueError, UnicodeError, binascii.Error, RecursionError):
        raise ValueError("Invalid token") from None
    if (
        not isinstance(claims, dict)
        or type(claims.get("exp")) is not int
        or not isinstance(claims.get("room_id"), str)
        or not _ROOM.fullmatch(claims["room_id"])
        or claims.get("role") not in ROLES
        or not isinstance(claims.get("jti"), str)
        or not _ROOM.fullmatch(claims["jti"])
    ):
        raise ValueError("Invalid claims")
    if claims["exp"] <= (time.time() if now is None else now):
        raise ValueError("Expired token")
    return claims


def bearer_token(header: str | None) -> str:
    scheme, _, token = (header or "").partition(" ")
    if scheme.lower() != "bearer" or not token or " " in token:
        raise ValueError("Invalid authorization")
    return token
