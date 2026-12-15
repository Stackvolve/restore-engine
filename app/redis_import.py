"""Copy records that older versions kept in Redis into the SQL store, once.

Each kind is copied in one transaction together with its row in
``redis_imports``, so a kind is either fully imported or not at all, and is
never imported twice. The Redis keys are left in place.

Callers hold ``db._setup_lock`` so the API and workers never import at once.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import insert, select

from app import db
from app.tables import audit_events, redis_imports, reports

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


# Order matters once later kinds refer to earlier ones.
IMPORTERS: dict[str, Callable[[Any, dict[str, Any], Any], int]] = {
    "audit": _audit,
    "reports": _reports,
}


def imported(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    with db.engine(cfg).connect() as conn:
        return {row.kind: dict(row._mapping) for row in conn.execute(select(redis_imports))}


def import_all(r: Any, cfg: dict[str, Any]) -> dict[str, int]:
    """Import every kind not imported before. Returns {kind: records} for this run."""
    done = imported(cfg)
    result: dict[str, int] = {}
    for kind, importer in IMPORTERS.items():
        if kind in done:
            continue
        with db.begin(cfg) as conn:
            count = importer(r, cfg, conn)
            conn.execute(insert(redis_imports).values(kind=kind, imported_at=_now(), count=count))
        result[kind] = count
    return result
