"""Append-only audit log of operator actions, kept in the SQL store."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, func, insert, select

from app import db
from app.tables import audit_events


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _audit_retain(cfg: dict[str, Any]) -> int:
    try:
        return max(100, int((cfg.get("worker") or {}).get("audit_retain", 2000) or 2000))
    except (TypeError, ValueError):
        return 2000


def _newest_first() -> tuple[Any, Any]:
    return audit_events.c.ts.desc(), audit_events.c.id.desc()


def append_audit(
    cfg: dict[str, Any],
    *,
    action: str,
    actor: str = "ui",
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entry = {
        "ts": utc_now_iso(),
        "action": str(action or "").strip() or "unknown",
        "actor": str(actor or "ui").strip() or "ui",
        "detail": detail or {},
    }
    with db.begin(cfg) as conn:
        conn.execute(insert(audit_events).values(**entry))
        _trim(conn, _audit_retain(cfg))
    # Add-on audit sinks (e.g. SIEM export) see each stored entry.
    from app.extensions import registry

    registry.emit_audit(entry)
    return entry


def _trim(conn: Any, keep: int) -> None:
    total = conn.execute(select(func.count()).select_from(audit_events)).scalar_one()
    if total <= keep:
        return
    cutoff = select(audit_events.c.id).order_by(*_newest_first()).offset(keep)
    conn.execute(delete(audit_events).where(audit_events.c.id.in_(cutoff.scalar_subquery())))


def list_audit(
    cfg: dict[str, Any],
    *,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    limit = max(1, min(500, int(limit)))
    offset = max(0, int(offset))
    query = (
        select(audit_events.c.ts, audit_events.c.action, audit_events.c.actor, audit_events.c.detail)
        .order_by(*_newest_first())
        .limit(limit)
        .offset(offset)
    )
    with db.engine(cfg).connect() as conn:
        return [
            {"ts": row.ts, "action": row.action, "actor": row.actor, "detail": row.detail or {}}
            for row in conn.execute(query)
        ]
