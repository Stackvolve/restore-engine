"""SQL tables (SQLAlchemy Core). Change them only together with a migration."""

from __future__ import annotations

from sqlalchemy import JSON, Column, Index, Integer, MetaData, String, Table, Text

metadata = MetaData()

# Operator actions, newest first by (ts, id). Times are ISO 8601 UTC strings,
# as the API has always returned them.
audit_events = Table(
    "audit_events",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("ts", String(40), nullable=False, index=True),
    Column("action", String(200), nullable=False),
    Column("actor", String(200), nullable=False),
    Column("detail", JSON, nullable=False),
)

# Readiness-check and plan-run reports, newest first by (created_at, seq).
reports = Table(
    "reports",
    metadata,
    Column("seq", Integer, primary_key=True, autoincrement=True),
    Column("id", String(64), nullable=False),
    Column("kind", String(20), nullable=False),
    Column("plan_id", String(64), nullable=False, index=True),
    Column("plan_name", String(500), nullable=False),
    Column("title", String(500), nullable=False),
    Column("created_at", String(40), nullable=False, index=True),
    Column("markdown", Text, nullable=False),
    Column("html", Text, nullable=False),
    Column("meta", JSON, nullable=False),
)

Index("ix_reports_id", reports.c.id, unique=True)

# One row per kind of record copied from Redis, so each is imported once.
redis_imports = Table(
    "redis_imports",
    metadata,
    Column("kind", String(40), primary_key=True),
    Column("imported_at", String(40), nullable=False),
    Column("count", Integer, nullable=False),
)
