"""JSON documents in SQL tables, keyed by id (see app.tables._document_table).

Writes replace the whole document, as SET did in Redis (last write wins).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import Table, delete, select
from sqlalchemy.dialects import postgresql, sqlite

from app import db


def upsert(conn: Any, table: Table, values: dict[str, Any]) -> None:
    """Insert or replace one row by primary key, atomically, on SQLite or Postgres."""
    dialect = conn.dialect.name
    if dialect == "postgresql":
        stmt = postgresql.insert(table).values(**values)
    elif dialect == "sqlite":
        stmt = sqlite.insert(table).values(**values)
    else:
        raise RuntimeError(f"Unsupported database: {dialect}")
    keys = [c.name for c in table.primary_key.columns]
    changes = {k: stmt.excluded[k] for k in values if k not in keys}
    conn.execute(stmt.on_conflict_do_update(index_elements=keys, set_=changes))


def put(cfg: dict[str, Any], table: Table, data: dict[str, Any], **columns: Any) -> dict[str, Any]:
    """Store ``data`` (which carries id, created_at, updated_at) plus lookup columns."""
    values = {
        "id": str(data["id"]),
        "created_at": str(data.get("created_at") or data.get("updated_at") or ""),
        "updated_at": str(data.get("updated_at") or ""),
        "data": data,
        **columns,
    }
    with db.begin(cfg) as conn:
        upsert(conn, table, values)
    return data


def get(cfg: dict[str, Any], table: Table, doc_id: str) -> dict[str, Any] | None:
    with db.engine(cfg).connect() as conn:
        row = conn.execute(select(table.c.data).where(table.c.id == str(doc_id))).first()
    return dict(row.data) if row else None


def list_all(cfg: dict[str, Any], table: Table, *where: Any, order_by: Any = None) -> list[dict[str, Any]]:
    """Documents, by id unless ``order_by`` is given (Redis listed sorted set members)."""
    query = select(table.c.data).where(*where).order_by(order_by if order_by is not None else table.c.id)
    with db.engine(cfg).connect() as conn:
        return [dict(row.data) for row in conn.execute(query)]


def ids(cfg: dict[str, Any], table: Table, *where: Any) -> list[str]:
    with db.engine(cfg).connect() as conn:
        return [str(v) for v in conn.execute(select(table.c.id).where(*where).order_by(table.c.id)).scalars()]


def remove(cfg: dict[str, Any], table: Table, doc_id: str) -> bool:
    with db.begin(cfg) as conn:
        return bool(conn.execute(delete(table).where(table.c.id == str(doc_id))).rowcount)
