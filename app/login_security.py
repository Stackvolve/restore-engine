"""Dashboard password hashing and login throttling.

Kept free of FastAPI and config loading so the same logic can move into a
shared Stackvolve package later.

Password hashes use scrypt from the standard library, stored as::

    scrypt$<n>$<r>$<p>$<salt-b64>$<hash-b64>

Generate one with ``python scripts/hash-password.py``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
from collections import deque

_SCRYPT_N = 2**15
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
# scrypt needs 128 * r * n bytes; give it headroom above OpenSSL's 32 MiB default.
_SCRYPT_MAXMEM = 64 * 1024 * 1024


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str) -> str:
    """Return an scrypt hash string for ``password``."""
    if not password:
        raise ValueError("password must not be empty")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def is_password_hash(value: str) -> bool:
    """True when ``value`` parses as a hash made by :func:`hash_password`."""
    try:
        _parse(value)
    except ValueError:
        return False
    return True


def _parse(value: str) -> tuple[int, int, int, bytes, bytes]:
    parts = (value or "").strip().split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        raise ValueError("not an scrypt password hash")
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt, digest = _unb64(parts[4]), _unb64(parts[5])
    except (ValueError, TypeError) as exc:
        raise ValueError("malformed scrypt password hash") from exc
    if n < 2**14 or n > 2**20 or n & (n - 1) or not (1 <= r <= 32) or not (1 <= p <= 16):
        raise ValueError("unsupported scrypt parameters")
    if len(salt) < 16 or len(digest) < 16:
        raise ValueError("malformed scrypt password hash")
    return n, r, p, salt, digest


def verify_password(password: str, stored_hash: str) -> bool:
    """Check ``password`` against an scrypt hash in constant time."""
    try:
        n, r, p, salt, digest = _parse(stored_hash)
    except ValueError:
        return False
    candidate = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        maxmem=_SCRYPT_MAXMEM,
        dklen=len(digest),
    )
    return hmac.compare_digest(candidate, digest)


def check_dashboard_password(password: str, ui_cfg: dict) -> bool | None:
    """Verify a login attempt against ``ui.password_hash`` or ``ui.password``.

    Returns ``None`` when neither is configured (login disabled).
    The hash wins when both are set.
    """
    stored_hash = str(ui_cfg.get("password_hash") or "").strip()
    if stored_hash:
        return verify_password(password, stored_hash)
    expected = str(ui_cfg.get("password") or "")
    if not expected:
        return None
    return hmac.compare_digest(password.encode("utf-8"), expected.encode("utf-8"))


class LoginThrottle:
    """Refuse further login attempts from a client after repeated failures.

    In-memory and per process. ``max_failures`` failed attempts within
    ``window_sec`` block that client until the oldest failure ages out.
    A successful login clears the client's record.
    """

    def __init__(self, max_failures: int = 10, window_sec: float = 300.0) -> None:
        self.max_failures = max_failures
        self.window_sec = window_sec
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque[float]:
        q = self._failures.setdefault(key, deque())
        while q and now - q[0] >= self.window_sec:
            q.popleft()
        return q

    def retry_after(self, key: str, now: float | None = None) -> int:
        """Seconds until ``key`` may try again; 0 when it is not blocked."""
        now = time.monotonic() if now is None else now
        with self._lock:
            q = self._prune(key, now)
            if len(q) < self.max_failures:
                if not q:
                    self._failures.pop(key, None)
                return 0
            return max(1, int(self.window_sec - (now - q[0])) + 1)

    def record_failure(self, key: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            self._prune(key, now).append(now)
            # Bound memory if many distinct clients fail once.
            if len(self._failures) > 10_000:
                oldest = min(self._failures, key=lambda k: self._failures[k][-1] if self._failures[k] else 0)
                self._failures.pop(oldest, None)

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
