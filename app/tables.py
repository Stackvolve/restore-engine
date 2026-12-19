"""SQL tables (SQLAlchemy Core). Change them only together with a migration."""

from __future__ import annotations

from sqlalchemy import JSON, Column, ForeignKey, Index, Integer, MetaData, String, Table, Text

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


# Plans and their parts are stored as JSON documents, as they were in Redis;
# columns beside the document exist only for lookups and ordering.
def _document_table(name: str, *extra: Column) -> Table:
    return Table(
        name,
        metadata,
        Column("id", String(64), primary_key=True),
        *extra,
        Column("created_at", String(40), nullable=False),
        Column("updated_at", String(40), nullable=False),
        Column("data", JSON, nullable=False),
    )


plan_groups = _document_table("plan_groups")
plan_locations = _document_table("plan_locations")
plans = _document_table("plans")
plan_runs = _document_table(
    "plan_runs",
    Column("plan_id", String(64), nullable=False, index=True),
    Column("status", String(20), nullable=False, index=True),
    Column("started_at", String(40), nullable=False, index=True),
)
# Cleanup-by-batch progress; expires like the Redis hash did (worker.job_ttl_sec).
cleanups = _document_table(
    "cleanups",
    Column("plan_run_id", String(64), nullable=False),
    Column("expires_at", String(40), nullable=True, index=True),
)


# Restore jobs. Every field of the former Redis hash is a row in job_fields,
# so concurrent writers (worker progress, API cancel) never overwrite each
# other. The columns here mirror the fields that queries need.
jobs = Table(
    "jobs",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("state", String(20), nullable=False, index=True),
    Column("proxmox_node", String(200), nullable=False),
    Column("proxmox_vmid", String(20), nullable=False),
    Column("pve_cluster_id", String(64), nullable=False),
    Column("plan_run_id", String(64), nullable=False, index=True),
    Column("batch_id", String(64), nullable=False),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False, index=True),
    # Finished jobs expire after worker.job_ttl_sec (as the Redis keys did).
    Column("expires_at", String(40), nullable=True, index=True),
    # Claim: which worker runs the job and until when (renewed while alive).
    Column("worker_id", String(200), nullable=True, index=True),
    Column("lease_until", String(40), nullable=True),
)

job_fields = Table(
    "job_fields",
    metadata,
    Column("job_id", String(64), ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True),
    Column("name", String(64), primary_key=True),
    Column("value", Text, nullable=False),
)

job_logs = Table(
    "job_logs",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("job_id", String(64), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("entry", Text, nullable=False),
)

# Change contract: one row per idempotency key (Idempotency-Key / request_id),
# so a retried start returns the first result instead of starting again.
# A pending row is a start in progress; it lapses at expires_at if the
# process died before finishing it.
idempotency_keys = Table(
    "idempotency_keys",
    metadata,
    Column("key", String(64), primary_key=True),
    Column("endpoint", String(200), nullable=False),
    Column("change_ref", String(128), nullable=False),
    Column("state", String(20), nullable=False),
    Column("response", JSON, nullable=True),
    Column("created_at", String(40), nullable=False),
    Column("expires_at", String(40), nullable=False, index=True),
)

# Change contract: completion callbacks, one row per job or plan run that asked
# for one. The URL lives only here (the API shows host and status), and the
# table is the delivery queue: waiting -> pending -> sending -> delivered|failed.
# The row id is the delivery id the receiver sees on every attempt.
callbacks = Table(
    "callbacks",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("kind", String(20), nullable=False),
    Column("target_id", String(64), nullable=False),
    Column("url", Text, nullable=False),
    Column("status", String(20), nullable=False, index=True),
    Column("attempts", Integer, nullable=False),
    Column("next_attempt_at", String(40), nullable=True),
    Column("lease_until", String(40), nullable=True),
    Column("last_result", String(500), nullable=False),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
)

Index("ix_callbacks_target", callbacks.c.kind, callbacks.c.target_id, unique=True)
