"""Restore concurrency limit and the worker heartbeat.

Slots are claims on jobs in the SQL store (``app.jobstore.claim``), shared by
every worker process; the heartbeat stays in Redis for the Compose healthcheck.
"""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any

import redis

log = logging.getLogger("restore-concurrency")


def _heartbeat_key(cfg: dict[str, Any]) -> str:
    return str((cfg.get("redis") or {}).get("worker_heartbeat_key") or "restore:worker:heartbeat")


def max_concurrent(cfg: dict[str, Any]) -> int:
    return max(1, int((cfg.get("worker") or {}).get("max_concurrent_restores", 2) or 2))


def active_slots(r: Any, cfg: dict[str, Any]) -> int:
    """Restore slots in use: unfinished jobs held by a live worker claim (app.jobstore)."""
    from app import jobstore

    return jobstore.busy_slots(cfg)


def touch_worker_heartbeat(r: redis.Redis, cfg: dict[str, Any], *, ttl_sec: int = 60) -> str:
    """Write a short-lived heartbeat so Compose healthcheck can detect a live worker."""
    token = f"{uuid.uuid4().hex}:{int(time.time())}"
    key = _heartbeat_key(cfg)
    try:
        r.set(key, token, ex=max(15, int(ttl_sec)))
    except Exception:
        log.exception("Failed to write worker heartbeat")
    return token


def worker_heartbeat_ok(r: redis.Redis, cfg: dict[str, Any]) -> bool:
    try:
        return bool(r.get(_heartbeat_key(cfg)))
    except Exception:
        return False
