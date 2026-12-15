"""Job hygiene: retention of finished jobs, listing and purge helpers."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable

from app import jobstore
from app.jobstore import job_ttl_sec  # noqa: F401  (re-exported)
from app.states import RestoreState

TERMINAL = {
    RestoreState.COMPLETED.value,
    RestoreState.FAILED.value,
    RestoreState.CANCELLED.value,
}


def apply_job_ttl(r: Any, cfg: dict[str, Any], job_id: str, *, state: str) -> None:
    """Start the retention clock of a finished job (``state`` writes also do this)."""
    ttl = job_ttl_sec(cfg)
    if ttl <= 0 or state not in TERMINAL:
        return
    jobstore.set_expiry(cfg, job_id, ttl)


def purge_expired_scan(r: Any, cfg: dict[str, Any], *, max_scan: int = 500) -> int:
    """Delete finished jobs whose retention period has passed."""
    return jobstore.purge_expired(cfg)


def _job_sort_key(job: Any) -> str:
    """Newest-first key: prefer updated_at, else created_at."""
    if isinstance(job, dict):
        return str(job.get("updated_at") or job.get("created_at") or "")
    return str(getattr(job, "updated_at", None) or getattr(job, "created_at", None) or "")


def _job_field(job: Any, name: str, default: Any = "") -> Any:
    if isinstance(job, dict):
        return job.get(name, default)
    return getattr(job, name, default)


def job_matches_query(job: Any, query: str) -> bool:
    """True when ``query`` matches VM name or source/target VMID (substring, case-insensitive)."""
    needle = (query or "").strip().lower()
    if not needle:
        return True
    name = str(_job_field(job, "vm_name") or "").lower()
    if needle in name:
        return True
    for field in ("proxmox_vmid", "source_vmid"):
        if needle in str(_job_field(job, field) or "").lower():
            return True
    return False


def filter_jobs(jobs: list[Any], query: str | None) -> list[Any]:
    q = (query or "").strip()
    if not q:
        return jobs
    return [j for j in jobs if job_matches_query(j, q)]


def collect_jobs(
    r: Any,
    cfg: dict[str, Any],
    *,
    state: str | None = None,
    record_fn: Callable[[dict[str, str]], Any],
) -> list[Any]:
    out: list[Any] = []
    for data in jobstore.list_jobs(cfg, states=[state] if state is not None else None):
        if data:
            out.append(record_fn(data))
    # Newest first so the first page (UI default) shows recent restores.
    return sorted(out, key=_job_sort_key, reverse=True)


def paginate(items: list[Any], *, offset: int = 0, limit: int = 50) -> dict[str, Any]:
    offset = max(0, int(offset))
    limit = max(1, min(1000, int(limit)))
    total = len(items)
    slice_ = items[offset : offset + limit]
    return {
        "items": slice_,
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + limit < total,
    }


def purge_terminal_jobs(
    r: Any,
    cfg: dict[str, Any],
    *,
    older_than_sec: int | None = None,
    max_delete: int = 5000,
) -> dict[str, int]:
    """Delete finished jobs (and their logs). Active jobs are never removed.

    ``older_than_sec``: if set, only purge terminal jobs whose updated_at is older
    than this many seconds. ``None`` means purge all terminal jobs.
    """
    now = datetime.now(timezone.utc).timestamp()
    cutoff = None if older_than_sec is None else now - max(0, int(older_than_sec))
    finished = jobstore.list_jobs(cfg, states=TERMINAL)
    doomed: list[str] = []
    for data in finished:
        if cutoff is not None:
            updated = data.get("updated_at") or data.get("created_at") or ""
            try:
                ts = datetime.fromisoformat(updated.replace("Z", "+00:00")).timestamp()
            except (TypeError, ValueError, AttributeError):
                continue
            if ts > cutoff:
                continue
        job_id = data.get("job_id") or ""
        if job_id:
            doomed.append(job_id)
        if len(doomed) >= max_delete:
            break
    deleted = jobstore.delete_jobs(cfg, doomed)
    return {"scanned": len(finished), "deleted": deleted}
