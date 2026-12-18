"""Restore jobs in the SQL store.

A job is a set of string fields, as the Redis hash was: ``update`` sets some
fields and leaves the others, and two writers touching different fields
(worker progress, an API cancel request) never overwrite each other.

Slots: a worker *claims* a job before running it (``claim``) and renews the
claim while it is alive (``renew``). The number of live claims on unfinished
jobs is the number of busy restore slots; a finished job frees its slot by
itself, and a dead worker's claims lapse after the lease. ``expired_claims``
lists jobs whose worker went away, for app.worker's restart handling.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from sqlalchemy import and_, delete, func, insert, or_, select, text, update

from app import db, docstore
from app.states import RestoreState
from app.tables import job_fields, job_logs, jobs

ACTIVE_STATES = (RestoreState.PENDING.value, RestoreState.RESTORING.value)
TERMINAL_STATES = (
    RestoreState.COMPLETED.value,
    RestoreState.FAILED.value,
    RestoreState.CANCELLED.value,
)

# Job fields that are also columns of the jobs table.
_COLUMNS = (
    "state",
    "proxmox_node",
    "proxmox_vmid",
    "pve_cluster_id",
    "plan_run_id",
    "batch_id",
    "created_at",
    "updated_at",
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _iso_in(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def _str(value: Any) -> str:
    return "" if value is None else str(value)


def job_ttl_sec(cfg: dict[str, Any]) -> int:
    """Seconds to keep finished jobs (0 = never expire). Default 14 days."""
    try:
        return max(0, int((cfg.get("worker") or {}).get("job_ttl_sec", 14 * 86400) or 0))
    except (TypeError, ValueError):
        return 14 * 86400


def _not_expired(now: str) -> Any:
    return or_(jobs.c.expires_at.is_(None), jobs.c.expires_at > now)


# --- fields --------------------------------------------------------------------


def _write_fields(conn: Any, cfg: dict[str, Any], job_id: str, fields: dict[str, Any]) -> None:
    values = {str(k): _str(v) for k, v in fields.items()}
    cols: dict[str, Any] = {c: values[c] for c in _COLUMNS if c in values}
    if "state" in values:
        # A finished job is kept for worker.job_ttl_sec; an active one never expires.
        ttl = job_ttl_sec(cfg)
        cols["expires_at"] = _iso_in(ttl) if values["state"] in TERMINAL_STATES and ttl > 0 else None
    exists = conn.execute(select(jobs.c.id).where(jobs.c.id == job_id)).first()
    if not exists:
        stamp = values.get("updated_at") or values.get("created_at") or now_iso()
        row = {c: "" for c in _COLUMNS}
        row.update(cols)
        row["created_at"] = values.get("created_at") or stamp
        row["updated_at"] = values.get("updated_at") or stamp
        conn.execute(insert(jobs).values(id=job_id, **row))
    elif cols:
        conn.execute(update(jobs).where(jobs.c.id == job_id).values(**cols))
    for name, value in values.items():
        docstore.upsert(conn, job_fields, {"job_id": job_id, "name": name, "value": value})


def create(cfg: dict[str, Any], job_id: str, fields: dict[str, Any]) -> None:
    with db.begin(cfg) as conn:
        _write_fields(conn, cfg, str(job_id), fields)


def update_fields(cfg: dict[str, Any], job_id: str, fields: dict[str, Any]) -> None:
    """Set some fields of a job (creating it if missing, as HSET did)."""
    if not fields:
        return
    with db.begin(cfg) as conn:
        _write_fields(conn, cfg, str(job_id), fields)


def update_unless_finished(cfg: dict[str, Any], job_id: str, fields: dict[str, Any]) -> bool:
    """Like ``update_fields``, but never moves a finished job to another state.

    Returns False, writing nothing, when the job is already COMPLETED, FAILED or
    CANCELLED and ``fields`` would give it a different state. A late thread (for
    example one that lost its claim) then cannot overwrite the real outcome.
    """
    if not fields:
        return True
    new_state = fields.get("state")
    with db.begin(cfg) as conn:
        _lock_jobs(conn)
        row = conn.execute(select(jobs.c.state).where(jobs.c.id == str(job_id))).first()
        if row is not None and row.state in TERMINAL_STATES and new_state is not None and str(new_state) != row.state:
            return False
        _write_fields(conn, cfg, str(job_id), fields)
    return True


def _fields_of(conn: Any, ids: list[str]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {i: {} for i in ids}
    # Chunk to stay under parameter limits on large lists.
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        rows = conn.execute(
            select(job_fields.c.job_id, job_fields.c.name, job_fields.c.value).where(job_fields.c.job_id.in_(chunk))
        )
        for row in rows:
            out[row.job_id][row.name] = row.value
    for job_id, fields in out.items():
        if fields:
            fields.setdefault("job_id", job_id)
    return out


def get(cfg: dict[str, Any], job_id: str) -> dict[str, str]:
    """All fields of a job; {} when it does not exist or has expired (as HGETALL)."""
    job_id = str(job_id)
    with db.engine(cfg).connect() as conn:
        live = conn.execute(select(jobs.c.id).where(jobs.c.id == job_id, _not_expired(now_iso()))).first()
        if not live:
            return {}
        return _fields_of(conn, [job_id])[job_id]


def get_field(cfg: dict[str, Any], job_id: str, name: str) -> str | None:
    with db.engine(cfg).connect() as conn:
        row = conn.execute(
            select(job_fields.c.value)
            .join(jobs, jobs.c.id == job_fields.c.job_id)
            .where(job_fields.c.job_id == str(job_id), job_fields.c.name == name, _not_expired(now_iso()))
        ).first()
    return row.value if row else None


def get_many(cfg: dict[str, Any], job_ids: Iterable[str]) -> dict[str, dict[str, str]]:
    """Fields of each existing job; missing or expired ids are left out."""
    want = [str(i) for i in job_ids if str(i or "").strip()]
    if not want:
        return {}
    with db.engine(cfg).connect() as conn:
        live = set(
            conn.execute(select(jobs.c.id).where(jobs.c.id.in_(want), _not_expired(now_iso()))).scalars()
        )
        found = _fields_of(conn, [i for i in want if i in live])
    return {i: found[i] for i in want if i in found}


def list_jobs(cfg: dict[str, Any], *, states: Iterable[str] | None = None, **equals: str) -> list[dict[str, str]]:
    """Fields of every live job, optionally filtered by state and by indexed columns."""
    where = [_not_expired(now_iso())]
    if states is not None:
        where.append(jobs.c.state.in_(list(states)))
    for name, value in equals.items():
        where.append(jobs.c[name] == _str(value))
    with db.engine(cfg).connect() as conn:
        ids = [str(v) for v in conn.execute(select(jobs.c.id).where(*where).order_by(jobs.c.id)).scalars()]
        found = _fields_of(conn, ids)
    return [found[i] for i in ids]


def count_by_state(cfg: dict[str, Any]) -> dict[str, int]:
    with db.engine(cfg).connect() as conn:
        rows = conn.execute(
            select(jobs.c.state, func.count()).where(_not_expired(now_iso())).group_by(jobs.c.state)
        )
        return {str(state): int(n) for state, n in rows}


def delete_jobs(cfg: dict[str, Any], job_ids: Iterable[str]) -> int:
    ids = [str(i) for i in job_ids]
    if not ids:
        return 0
    deleted = 0
    with db.begin(cfg) as conn:
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            # Explicit deletes: not every SQLite build enforces ON DELETE CASCADE.
            conn.execute(delete(job_logs).where(job_logs.c.job_id.in_(chunk)))
            conn.execute(delete(job_fields).where(job_fields.c.job_id.in_(chunk)))
            deleted += int(conn.execute(delete(jobs).where(jobs.c.id.in_(chunk))).rowcount or 0)
    return deleted


# --- expiry --------------------------------------------------------------------


def set_expiry(cfg: dict[str, Any], job_id: str, ttl_sec: int) -> None:
    with db.begin(cfg) as conn:
        conn.execute(update(jobs).where(jobs.c.id == str(job_id)).values(expires_at=_iso_in(ttl_sec)))


def purge_expired(cfg: dict[str, Any]) -> int:
    with db.engine(cfg).connect() as conn:
        ids = list(conn.execute(select(jobs.c.id).where(jobs.c.expires_at <= now_iso())).scalars())
    return delete_jobs(cfg, ids)


# --- logs ----------------------------------------------------------------------


def append_log(cfg: dict[str, Any], job_id: str, entry: dict[str, Any]) -> None:
    with db.begin(cfg) as conn:
        if not conn.execute(select(jobs.c.id).where(jobs.c.id == str(job_id))).first():
            _write_fields(conn, cfg, str(job_id), {})
        conn.execute(insert(job_logs).values(job_id=str(job_id), entry=json.dumps(entry)))


def read_log(cfg: dict[str, Any], job_id: str, *, limit: int = 200) -> list[str]:
    """The newest ``limit`` log entries (JSON strings), oldest first."""
    with db.engine(cfg).connect() as conn:
        rows = conn.execute(
            select(job_logs.c.entry)
            .where(job_logs.c.job_id == str(job_id))
            .order_by(job_logs.c.id.desc())
            .limit(max(1, int(limit)))
        ).scalars()
        return list(reversed(list(rows)))


# --- claims and slots ----------------------------------------------------------


def _held_slot() -> Any:
    # A lapsed claim still holds its slot: its Proxmox task may be running,
    # and restart recovery decides (resume, requeue or fail) before it frees.
    return and_(jobs.c.worker_id.is_not(None), jobs.c.state.in_(ACTIVE_STATES))


def _lock_jobs(conn: Any) -> None:
    """Serialize claims and guarded state changes on the jobs table."""
    if conn.dialect.name == "postgresql":
        conn.execute(text("SELECT pg_advisory_xact_lock(727002)"))
    else:
        # pysqlite begins the transaction at the first write; this no-op
        # write takes SQLite's write lock before anything is read.
        conn.execute(text("UPDATE jobs SET worker_id = worker_id WHERE 1 = 0"))


def busy_slots(cfg: dict[str, Any]) -> int:
    """Unfinished jobs claimed by a worker, including claims that lapsed and
    still wait for restart recovery."""
    with db.engine(cfg).connect() as conn:
        return int(conn.execute(select(func.count()).select_from(jobs).where(_held_slot())).scalar_one())


def claim(cfg: dict[str, Any], job_id: str, worker_id: str, *, lease_sec: float, limit: int | None = None) -> str:
    """Claim a job for this worker.

    Returns ``claimed``; ``full`` when ``limit`` slots are already held (lapsed
    claims count until restart recovery handles them);
    ``gone`` when the job is missing, finished, or held by another live worker.
    """
    now = now_iso()
    with db.begin(cfg) as conn:
        # Serialize claims so two workers cannot both take the last slot.
        _lock_jobs(conn)
        row = conn.execute(select(jobs.c.state, jobs.c.worker_id, jobs.c.lease_until).where(jobs.c.id == str(job_id))).first()
        if row is None or row.state not in ACTIVE_STATES:
            return "gone"
        held = row.worker_id and row.lease_until and row.lease_until > now and row.worker_id != worker_id
        if held:
            return "gone"
        if limit is not None and row.worker_id != worker_id:
            busy = conn.execute(select(func.count()).select_from(jobs).where(_held_slot())).scalar_one()
            if int(busy) >= max(1, int(limit)):
                return "full"
        conn.execute(
            update(jobs).where(jobs.c.id == str(job_id)).values(worker_id=worker_id, lease_until=_iso_in(lease_sec))
        )
    return "claimed"


def renew(cfg: dict[str, Any], worker_id: str, *, lease_sec: float) -> int:
    """Extend this worker's claims on unfinished jobs. Returns how many."""
    with db.begin(cfg) as conn:
        result = conn.execute(
            update(jobs)
            .where(jobs.c.worker_id == worker_id, jobs.c.state.in_(ACTIVE_STATES))
            .values(lease_until=_iso_in(lease_sec))
        )
        return int(result.rowcount or 0)


def release(cfg: dict[str, Any], job_id: str, worker_id: str) -> None:
    """Drop this worker's claim (the job finished, or was handed back)."""
    with db.begin(cfg) as conn:
        conn.execute(
            update(jobs)
            .where(jobs.c.id == str(job_id), jobs.c.worker_id == worker_id)
            .values(worker_id=None, lease_until=None)
        )


def expired_claims(cfg: dict[str, Any]) -> list[str]:
    """Unfinished jobs whose worker stopped renewing its claim."""
    now = now_iso()
    with db.engine(cfg).connect() as conn:
        return [
            str(v)
            for v in conn.execute(
                select(jobs.c.id)
                .where(jobs.c.state.in_(ACTIVE_STATES), jobs.c.worker_id.is_not(None), jobs.c.lease_until <= now)
                .order_by(jobs.c.created_at)
            ).scalars()
        ]


def unclaimed_pending(cfg: dict[str, Any], *, older_than_sec: float) -> list[str]:
    """PENDING jobs no worker holds, created more than ``older_than_sec`` ago."""
    cutoff = _iso_in(-older_than_sec)
    with db.engine(cfg).connect() as conn:
        return [
            str(v)
            for v in conn.execute(
                select(jobs.c.id)
                .where(jobs.c.state == RestoreState.PENDING.value, jobs.c.worker_id.is_(None), jobs.c.created_at < cutoff)
                .order_by(jobs.c.created_at)
            ).scalars()
        ]
