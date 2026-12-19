"""Idempotency keys for the change contract (docs/CHANGE_CONTRACT.md).

A caller sends ``Idempotency-Key`` (or ``request_id`` in the body) with a
start. The first start claims the key; a retry with the same key gets the
first result back instead of a second restore.

Rows live in the ``idempotency_keys`` table:

- ``pending`` while the start runs. If the process dies before it finishes,
  the row lapses after ``PENDING_LAPSE`` and the key can be used again.
- ``done`` with the stored response, kept for
  ``change_contract.idempotency_retain_days`` (default 30).

A start that fails (a 4xx check, Proxmox refusing) releases its key, so the
caller can fix the request and retry with the same key.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException, Request
from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import IntegrityError

from app import db
from app.tables import idempotency_keys

KEY_HEADER = "Idempotency-Key"
KEY_MAX = 64
DEFAULT_RETAIN_DAYS = 30
PENDING_LAPSE = timedelta(minutes=15)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(when: datetime) -> str:
    return when.isoformat(timespec="microseconds")


def _bad_key(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail={"errors": {"request_id": message}})


def validate_key(value: Any) -> str:
    """Return the key, or '' when none was sent. 400 when it is malformed."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _bad_key("request_id must be a string.")
    key = value.strip()
    if not key:
        return ""
    if len(key) > KEY_MAX:
        raise _bad_key(f"request_id must be at most {KEY_MAX} characters.")
    if any(not (0x21 <= ord(ch) <= 0x7E) for ch in key):
        raise _bad_key("request_id may only contain visible ASCII characters, no spaces.")
    return key


def key_from(request: Request, body_value: Any) -> str:
    """The ``Idempotency-Key`` header if it is set, else ``request_id`` from the body."""
    header = request.headers.get(KEY_HEADER)
    if header is not None and header.strip():
        return validate_key(header)
    return validate_key(body_value)


def retain_days(cfg: dict[str, Any]) -> int:
    raw = ((cfg or {}).get("change_contract") or {}).get("idempotency_retain_days")
    try:
        days = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_RETAIN_DAYS
    return max(1, days)


def lookup(cfg: dict[str, Any], key: str) -> dict[str, Any] | None:
    """The live record for ``key`` (expired ones count as absent)."""
    query = select(idempotency_keys).where(
        idempotency_keys.c.key == key,
        idempotency_keys.c.expires_at > _iso(_now()),
    )
    with db.engine(cfg).connect() as conn:
        row = conn.execute(query).mappings().first()
    return dict(row) if row else None


def claim(cfg: dict[str, Any], key: str, *, endpoint: str, change_ref: str) -> bool:
    """Mark ``key`` as in progress. False when another start already holds it."""
    now = _now()
    with db.begin(cfg) as conn:
        # Lapsed and expired keys (this one included) are free again.
        conn.execute(delete(idempotency_keys).where(idempotency_keys.c.expires_at <= _iso(now)))
    try:
        with db.begin(cfg) as conn:
            conn.execute(
                insert(idempotency_keys).values(
                    key=key,
                    endpoint=endpoint,
                    change_ref=change_ref or "",
                    state="pending",
                    response=None,
                    created_at=_iso(now),
                    expires_at=_iso(now + PENDING_LAPSE),
                )
            )
    except IntegrityError:
        return False
    return True


def complete(cfg: dict[str, Any], key: str, response: dict[str, Any]) -> None:
    expires = _now() + timedelta(days=retain_days(cfg))
    with db.begin(cfg) as conn:
        conn.execute(
            update(idempotency_keys)
            .where(idempotency_keys.c.key == key)
            .values(state="done", response=response, expires_at=_iso(expires))
        )


def release(cfg: dict[str, Any], key: str) -> None:
    """Free a key whose start failed, so the caller can retry with it."""
    with db.begin(cfg) as conn:
        conn.execute(
            delete(idempotency_keys).where(
                idempotency_keys.c.key == key, idempotency_keys.c.state == "pending"
            )
        )


def check_record(record: dict[str, Any], *, endpoint: str, change_ref: str) -> None:
    """409 when a retry does not match the first start, or that start is still running."""
    if record["endpoint"] != endpoint:
        msg = "request_id was already used for a different request."
        raise HTTPException(status_code=409, detail={"errors": {"request_id": msg}})
    if change_ref and change_ref != (record.get("change_ref") or ""):
        msg = "request_id was already used with a different change_ref."
        raise HTTPException(status_code=409, detail={"errors": {"change_ref": msg}})
    if record["state"] != "done":
        msg = "A start with this request_id is still in progress; retry shortly."
        raise HTTPException(status_code=409, detail={"errors": {"request_id": msg}})
