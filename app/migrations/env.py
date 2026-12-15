"""Alembic environment. Run through app.db.upgrade(), which passes the connection."""

from __future__ import annotations

from alembic import context

from app.tables import metadata

config = context.config
connection = config.attributes.get("connection")
if connection is None:
    raise RuntimeError("Run migrations with: python -m app.db upgrade")

context.configure(
    connection=connection,
    target_metadata=metadata,
    render_as_batch=connection.dialect.name == "sqlite",
)
with context.begin_transaction():
    context.run_migrations()
