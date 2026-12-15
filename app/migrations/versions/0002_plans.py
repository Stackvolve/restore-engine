"""Plans, groups, locations, plan runs and cleanup progress.

Revision ID: 0002
Revises: 0001
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def _document_columns(*extra: sa.Column) -> list[sa.Column]:
    return [
        sa.Column("id", sa.String(64), primary_key=True),
        *extra,
        sa.Column("created_at", sa.String(40), nullable=False),
        sa.Column("updated_at", sa.String(40), nullable=False),
        sa.Column("data", sa.JSON, nullable=False),
    ]


def upgrade() -> None:
    op.create_table("plan_groups", *_document_columns())
    op.create_table("plan_locations", *_document_columns())
    op.create_table("plans", *_document_columns())
    op.create_table(
        "plan_runs",
        *_document_columns(
            sa.Column("plan_id", sa.String(64), nullable=False),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("started_at", sa.String(40), nullable=False),
        ),
    )
    op.create_index("ix_plan_runs_plan_id", "plan_runs", ["plan_id"])
    op.create_index("ix_plan_runs_status", "plan_runs", ["status"])
    op.create_index("ix_plan_runs_started_at", "plan_runs", ["started_at"])
    op.create_table(
        "cleanups",
        *_document_columns(
            sa.Column("plan_run_id", sa.String(64), nullable=False),
            sa.Column("expires_at", sa.String(40), nullable=True),
        ),
    )
    op.create_index("ix_cleanups_expires_at", "cleanups", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_cleanups_expires_at", "cleanups")
    op.drop_table("cleanups")
    for name in ("ix_plan_runs_started_at", "ix_plan_runs_status", "ix_plan_runs_plan_id"):
        op.drop_index(name, "plan_runs")
    op.drop_table("plan_runs")
    op.drop_table("plans")
    op.drop_table("plan_locations")
    op.drop_table("plan_groups")
