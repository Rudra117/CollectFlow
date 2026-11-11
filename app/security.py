"""Password hashing, signed session cookies, rate limiting, and secure token helpers."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import defaultdict, deque
from threading import Lock

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

_PBKDF2_ITERATIONS = 310_000
_HASH_PREFIX = "pbkdf2_sha256"
SESSION_COOKIE_NAME = "collectflow_session"
SESSION_MAX_AGE_SECONDS = 7 * 24 * 60 * 60


def hash_password(password: str) -> str:
    """Hash a plaintext password using PBKDF2-HMAC-SHA256."""
    if not password:
        raise ValueError("Password must not be empty.")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        _PBKDF2_ITERATIONS,
    )
    return f"{_HASH_PREFIX}${_PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored PBKDF2-HMAC-SHA256 hash."""
    if not password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 4 or parts[0] != _HASH_PREFIX:
        return False
    try:
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
    except ValueError:
        return False
    candidate = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        iterations,
    )
    return hmac.compare_digest(candidate, expected)


def generate_mcp_token() -> str:
    """Generate a cryptographically random URL-safe MCP token (>= 32 chars)."""
    return secrets.token_urlsafe(32)


def generate_public_token() -> str:
    """Generate a cryptographically random URL-safe public payer page token."""
    return secrets.token_urlsafe(24)


def _serializer(secret: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(secret_key=secret, salt="collectflow-session-v1")


def sign_session_cookie(workspace_id: int, secret: str) -> str:
    """Sign a workspace session payload for an HttpOnly cookie."""
    return _serializer(secret).dumps({"ws_id": workspace_id})


def verify_session_cookie(token: str | None, secret: str) -> int | None:
    """Verify and decode workspace_id from a signed session cookie."""
    if not token:
        return None
    try:
        data = _serializer(secret).loads(token, max_age=SESSION_MAX_AGE_SECONDS)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(data, dict):
        return None
    ws_id = data.get("ws_id")
    return ws_id if isinstance(ws_id, int) and ws_id > 0 else None


class SlidingWindowRateLimiter:
    """Simple thread-safe sliding-window rate limiter keyed by client IP and bucket."""

    def __init__(self, max_requests: int, window_seconds: int) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = Lock()

    def allow(self, key: str) -> bool:
        """Record an attempt and return True if within rate limit, else False."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            q = self._hits[key]
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= self.max_requests:
                return False
            q.append(now)
            return True

    def reset(self) -> None:
        """Clear all tracked windows (useful in tests)."""
        with self._lock:
            self._hits.clear()
