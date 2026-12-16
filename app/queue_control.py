"""Queue pause/resume/stop and job aggregate stats."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import redis

from app import jobstore
from app.states import RestoreState


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def queue_paused_key(cfg: dict[str, Any]) -> str:
    redis_cfg = cfg.get("redis") or {}
    explicit = str(redis_cfg.get("queue_paused_key") or "").strip()
    if explicit:
        return explicit
    queue_key = str(redis_cfg.get("queue_key") or "restore:queue").strip()
    return f"{queue_key}:paused"


def is_queue_paused(r: redis.Redis, cfg: dict[str, Any]) -> bool:
    return (r.get(queue_paused_key(cfg)) or "") == "1"


def set_queue_paused(r: redis.Redis, cfg: dict[str, Any], paused: bool) -> None:
    key = queue_paused_key(cfg)
    if paused:
        r.set(key, "1")
    else:
        r.delete(key)


def collect_job_stats(r: redis.Redis, cfg: dict[str, Any], *, max_concurrent: int) -> dict[str, Any]:
    """State counts and aggregate in-flight metrics of all jobs."""
    by_state = jobstore.count_by_state(cfg)
    speed_sum = 0.0
    eta_values: list[int] = []
    for data in jobstore.list_jobs(cfg, states=[RestoreState.RESTORING.value]):
        try:
            speed_sum += float(data.get("speed_bps") or 0)
        except (TypeError, ValueError):
            pass
        try:
            eta = int(data.get("eta_sec") or 0)
            if eta > 0:
                eta_values.append(eta)
        except (TypeError, ValueError):
            pass

    queue_len = int(r.llen(cfg["redis"]["queue_key"]) or 0)
    worst_eta = max(eta_values) if eta_values else None
    median_eta = None
    if eta_values:
        ordered = sorted(eta_values)
        median_eta = ordered[len(ordered) // 2]

    return {
        "active": by_state.get(RestoreState.RESTORING.value, 0),
        "pending": by_state.get(RestoreState.PENDING.value, 0),
        "completed": by_state.get(RestoreState.COMPLETED.value, 0),
        "failed": by_state.get(RestoreState.FAILED.value, 0),
        "cancelled": by_state.get(RestoreState.CANCELLED.value, 0),
        "queue_length": queue_len,
        "max_concurrent": max(1, int(max_concurrent)),
        "paused": is_queue_paused(r, cfg),
        "aggregate_speed_bps": int(speed_sum) if speed_sum > 0 else 0,
        "worst_eta_sec": worst_eta,
        "median_eta_sec": median_eta,
    }


_DRAINED = {
    "state": RestoreState.CANCELLED.value,
    "error": "Cancelled by queue stop (pending drain)",
    "eta_sec": "",
    "speed_bps": "",
}


def drain_pending_jobs(r: redis.Redis, cfg: dict[str, Any]) -> dict[str, Any]:
    """Pause queue and cancel all PENDING jobs (in-flight untouched).

    Returns counts of cancelled job ids.
    """
    set_queue_paused(r, cfg, True)
    queue_key = cfg["redis"]["queue_key"]
    cancelled_ids: list[str] = []

    # Empty the list first.
    while True:
        job_id = r.lpop(queue_key)
        if not job_id:
            break
        job_id = str(job_id).strip()
        if not job_id:
            continue
        data = jobstore.get(cfg, job_id)
        state = data.get("state") or RestoreState.PENDING.value
        if state == RestoreState.PENDING.value:
            jobstore.update_fields(cfg, job_id, {**_DRAINED, "updated_at": utc_now_iso()})
            cancelled_ids.append(job_id)

    # Sweep PENDING jobs not on the list (claimed but not started, or lost from the queue).
    for data in jobstore.list_jobs(cfg, states=[RestoreState.PENDING.value]):
        job_id = str(data.get("job_id") or "")
        if not job_id:
            continue
        jobstore.update_fields(cfg, job_id, {**_DRAINED, "updated_at": utc_now_iso()})
        if job_id not in cancelled_ids:
            cancelled_ids.append(job_id)

    return {"cancelled": len(cancelled_ids), "cancelled_job_ids": cancelled_ids}
