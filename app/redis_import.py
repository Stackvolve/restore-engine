"""Copy records that older versions kept in Redis into the SQL store, once.

Each kind is copied in one transaction together with its row in
``redis_imports``, so a kind is either fully imported or not at all, and is
never imported twice. The Redis keys are left in place.

Redis also remembers what was imported (hash ``redis.import_marker_key``,
default ``restore:redis-import``). A new, empty database (for example after
moving from SQLite to Postgres) then does not get the old records a second
time, which would also run jobs that were waiting back then. ``force``
imports them anyway.

Callers hold ``db._setup_lock`` so the API and workers never import at once.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import insert, select

from app import db
from app.tables import (
    audit_events,
    cleanups,
    plan_groups,
    plan_locations,
    plan_runs,
    plans,
    redis_imports,
    reports,
)

log = logging.getLogger("restore-db")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _loads(raw: Any) -> dict[str, Any] | None:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _audit(r: Any, cfg: dict[str, Any], conn: Any) -> int:
    from app.audit import _audit_retain

    key = str((cfg.get("redis") or {}).get("audit_key") or "restore:audit")
    # LPUSH kept the newest first; insert oldest first.
    rows = []
    for raw in reversed(r.lrange(key, 0, -1) or []):
        entry = _loads(raw)
        if not entry:
            continue
        rows.append(
            {
                "ts": str(entry.get("ts") or _now()),
                "action": str(entry.get("action") or "unknown")[:200],
                "actor": str(entry.get("actor") or "ui")[:200],
                "detail": entry.get("detail") if isinstance(entry.get("detail"), dict) else {},
            }
        )
    rows = rows[-_audit_retain(cfg):]
    if rows:
        conn.execute(insert(audit_events), rows)
    return len(rows)


def _reports(r: Any, cfg: dict[str, Any], conn: Any) -> int:
    from app.reports import report_key, reports_index

    index = reports_index(cfg)
    kind = r.type(index)
    if kind == "zset":
        ids = list(r.zrange(index, 0, -1) or [])
    elif kind == "set":
        ids = sorted(r.smembers(index) or [])
    else:
        ids = []
    existing = set(conn.execute(select(reports.c.id)).scalars())
    rows = []
    for rid in ids:
        data = _loads(r.get(report_key(cfg, rid)))
        if not data or str(data.get("id") or rid) in existing:
            continue
        rows.append(
            {
                "id": str(data.get("id") or rid),
                "kind": str(data.get("kind") or ""),
                "plan_id": str(data.get("plan_id") or ""),
                "plan_name": str(data.get("plan_name") or ""),
                "title": str(data.get("title") or ""),
                "created_at": str(data.get("created_at") or _now()),
                "markdown": str(data.get("markdown") or ""),
                "html": str(data.get("html") or ""),
                "meta": data.get("meta") if isinstance(data.get("meta"), dict) else {},
            }
        )
    if rows:
        conn.execute(insert(reports), rows)
    return len(rows)


def _existing(conn: Any, table: Any) -> set[str]:
    return {str(v) for v in conn.execute(select(table.c.id)).scalars()}


def _documents(r: Any, index: str, key_fn: Callable[[str], str]) -> list[dict[str, Any]]:
    """JSON documents listed in a Redis set index, as app.plans stored them."""
    out = []
    for doc_id in sorted(r.smembers(index) or []):
        data = _loads(r.get(key_fn(doc_id)))
        if data:
            out.append({**data, "id": str(data.get("id") or doc_id)})
    return out


def _document_row(data: dict[str, Any], **columns: Any) -> dict[str, Any]:
    updated = str(data.get("updated_at") or data.get("created_at") or _now())
    return {
        "id": data["id"],
        "created_at": str(data.get("created_at") or updated),
        "updated_at": updated,
        "data": data,
        **columns,
    }


def _plan_documents(kind: str, table: Any) -> Callable[[Any, dict[str, Any], Any], int]:
    def run(r: Any, cfg: dict[str, Any], conn: Any) -> int:
        from app import plans as p

        index_fn, key_fn = {
            "groups": (p.groups_index, p.group_key),
            "locations": (p.locations_index, p.location_key),
            "plans": (p.plans_index, p.plan_key),
        }[kind]
        have = _existing(conn, table)
        rows = [
            _document_row(doc)
            for doc in _documents(r, index_fn(cfg), lambda i: key_fn(cfg, i))
            if doc["id"] not in have
        ]
        if rows:
            conn.execute(insert(table), rows)
        return len(rows)

    return run


def _plan_runs(r: Any, cfg: dict[str, Any], conn: Any) -> int:
    from app import plans as p

    have = _existing(conn, plan_runs)
    rows = []
    for run in _documents(r, p.plan_runs_index(cfg), lambda i: p.plan_run_key(cfg, i)):
        if run["id"] in have:
            continue
        rows.append(
            _document_row(
                {**run, "created_at": run.get("created_at") or run.get("started_at") or run.get("updated_at") or _now()},
                plan_id=str(run.get("plan_id") or ""),
                status=str(run.get("status") or ""),
                started_at=str(run.get("started_at") or ""),
            )
        )
    if rows:
        conn.execute(insert(plan_runs), rows)
    return len(rows)


def _cleanups(r: Any, cfg: dict[str, Any], conn: Any) -> int:
    """Cleanup progress hashes, keeping the time they had left before expiring."""
    from datetime import timedelta

    from app import plans as p
    from app.pve_client import normalize_batch_id

    prefix = p.cleanup_key_prefix(cfg)
    have = _existing(conn, cleanups)
    now = datetime.now(timezone.utc)
    rows = []
    for key in sorted(r.scan_iter(f"{prefix}*", count=200)):
        raw = r.hgetall(key) or {}
        try:
            # The id the app looks cleanups up by (lower-case hex).
            batch_id = normalize_batch_id(str(raw.get("batch_id") or str(key)[len(prefix):]))
        except ValueError:
            continue
        if not raw or batch_id in have:
            continue
        results = _loads_list(raw.get("results"))
        data = {
            "batch_id": batch_id,
            "batch_tag": str(raw.get("batch_tag") or ""),
            "status": str(raw.get("status") or ""),
            "pve_cluster_id": str(raw.get("pve_cluster_id") or ""),
            "plan_run_id": str(raw.get("plan_run_id") or ""),
            "results": results,
            "error": str(raw.get("error") or ""),
            "started_at": str(raw.get("started_at") or ""),
            "finished_at": str(raw.get("finished_at") or ""),
            "updated_at": str(raw.get("updated_at") or _now()),
        }
        ttl = r.ttl(key)
        expires_at = (now + timedelta(seconds=int(ttl))).isoformat() if ttl and int(ttl) > 0 else None
        rows.append(
            {
                "id": batch_id,
                "plan_run_id": data["plan_run_id"],
                "expires_at": expires_at,
                "created_at": data["started_at"] or data["updated_at"],
                "updated_at": data["updated_at"],
                "data": data,
            }
        )
        have.add(batch_id)
    if rows:
        conn.execute(insert(cleanups), rows)
    return len(rows)


IMPORT_WORKER_ID = "redis-import"


def _job_phase(raw: dict[str, str]) -> str:
    """Where a 0.4 job stood, for restart recovery (0.4 did not record it)."""
    if not (raw.get("pve_upid") or "").strip():
        return "submit"
    # 0.4 set managed_marked right after the Proxmox restore task finished.
    return "post_restore" if raw.get("managed_marked") else "restore_task"


def _jobs(r: Any, cfg: dict[str, Any], conn: Any) -> int:
    """Job hashes and their logs.

    Finished jobs keep the time they had left before expiring. Unfinished jobs
    were interrupted by the upgrade: they get a claim that has already lapsed,
    so the worker's restart recovery queues, resumes or fails them.
    """
    from datetime import timedelta

    from app import jobstore
    from app.tables import job_fields, job_logs, jobs

    redis_cfg = cfg.get("redis") or {}
    prefix = str(redis_cfg.get("job_key_prefix") or "restore:job:")
    suffix = str(redis_cfg.get("job_log_suffix") or ":log")
    have = _existing(conn, jobs)
    now = datetime.now(timezone.utc)
    ttl_default = jobstore.job_ttl_sec(cfg)
    count = 0
    for key in sorted(r.scan_iter(f"{prefix}*", count=200)):
        key = str(key)
        if key.endswith(suffix):
            continue
        try:
            raw = {str(k): str(v) for k, v in (r.hgetall(key) or {}).items()}
        except Exception:
            continue  # not a job hash
        job_id = (raw.get("job_id") or key[len(prefix):]).strip()
        if not raw or not job_id or job_id in have:
            continue
        raw.setdefault("job_id", job_id)
        state = raw.get("state") or "PENDING"
        row: dict[str, Any] = {
            "id": job_id,
            "state": state,
            "proxmox_node": raw.get("proxmox_node", ""),
            "proxmox_vmid": raw.get("proxmox_vmid", ""),
            "pve_cluster_id": raw.get("pve_cluster_id", ""),
            "plan_run_id": raw.get("plan_run_id", ""),
            "batch_id": raw.get("batch_id", ""),
            "created_at": raw.get("created_at") or raw.get("updated_at") or _now(),
            "updated_at": raw.get("updated_at") or raw.get("created_at") or _now(),
            "expires_at": None,
            "worker_id": None,
            "lease_until": None,
        }
        if state in jobstore.TERMINAL_STATES:
            ttl = r.ttl(key)
            if ttl and int(ttl) > 0:
                row["expires_at"] = (now + timedelta(seconds=int(ttl))).isoformat()
            elif ttl_default > 0:
                row["expires_at"] = (now + timedelta(seconds=ttl_default)).isoformat()
        elif state in jobstore.ACTIVE_STATES:
            row["worker_id"] = IMPORT_WORKER_ID
            row["lease_until"] = now.isoformat()
            if state == "RESTORING":
                raw.setdefault("phase", _job_phase(raw))
        conn.execute(insert(jobs).values(**row))
        conn.execute(insert(job_fields), [{"job_id": job_id, "name": k, "value": v} for k, v in raw.items()])
        entries = [str(e) for e in (r.lrange(f"{key}{suffix}", 0, -1) or [])]
        if entries:
            conn.execute(insert(job_logs), [{"job_id": job_id, "entry": e} for e in entries])
        have.add(job_id)
        count += 1
    return count


def _loads_list(raw: Any) -> list[Any]:
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


# Order matters once later kinds refer to earlier ones.
IMPORTERS: dict[str, Callable[[Any, dict[str, Any], Any], int]] = {
    "audit": _audit,
    "reports": _reports,
    "groups": _plan_documents("groups", plan_groups),
    "locations": _plan_documents("locations", plan_locations),
    "plans": _plan_documents("plans", plans),
    "plan_runs": _plan_runs,
    "cleanups": _cleanups,
    "jobs": _jobs,
}


def imported(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    with db.engine(cfg).connect() as conn:
        return {row.kind: dict(row._mapping) for row in conn.execute(select(redis_imports))}


def marker_key(cfg: dict[str, Any]) -> str:
    return str((cfg.get("redis") or {}).get("import_marker_key") or "restore:redis-import")


def imported_elsewhere(r: Any, cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Kinds Redis says were imported before, into any database: {kind: details}."""
    out: dict[str, dict[str, Any]] = {}
    for kind, raw in (r.hgetall(marker_key(cfg)) or {}).items():
        details = _loads(raw)
        out[str(kind)] = details if details is not None else {}
    return out


def _mark(r: Any, cfg: dict[str, Any], kind: str, imported_at: str, count: int) -> None:
    details = {"database": db.safe_url(db.database_url(cfg)), "imported_at": imported_at, "count": count}
    r.hset(marker_key(cfg), kind, json.dumps(details))


def import_all(r: Any, cfg: dict[str, Any], *, force: bool = False) -> dict[str, int]:
    """Import every kind not imported before. Returns {kind: records} for this run.

    A kind that Redis marks as imported into another database is skipped
    (see ``skipped_kinds``) unless ``force`` is set.
    """
    done = imported(cfg)
    marked = imported_elsewhere(r, cfg)
    # Databases imported before the marker existed: record what they hold.
    for kind, row in done.items():
        if kind not in marked:
            _mark(r, cfg, kind, str(row.get("imported_at") or ""), int(row.get("count") or 0))
    result: dict[str, int] = {}
    for kind, importer in IMPORTERS.items():
        if kind in done or (kind in marked and not force):
            continue
        stamp = _now()
        with db.begin(cfg) as conn:
            count = importer(r, cfg, conn)
            conn.execute(insert(redis_imports).values(kind=kind, imported_at=stamp, count=count))
        _mark(r, cfg, kind, stamp, count)
        result[kind] = count
    return result


def skipped_kinds(r: Any, cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Kinds not in this database because Redis marks them imported elsewhere."""
    done = imported(cfg)
    return {kind: details for kind, details in imported_elsewhere(r, cfg).items() if kind not in done and kind in IMPORTERS}
