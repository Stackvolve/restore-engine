"""Restore jobs, their fields and logs.

Revision ID: 0003
Revises: 0002
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "jobs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("proxmox_node", sa.String(200), nullable=False),
        sa.Column("proxmox_vmid", sa.String(20), nullable=False),
        sa.Column("pve_cluster_id", sa.String(64), nullable=False),
        sa.Column("plan_run_id", sa.String(64), nullable=False),
        sa.Column("batch_id", sa.String(64), nullable=False),
        sa.Column("created_at", sa.String(40), nullable=False),
        sa.Column("updated_at", sa.String(40), nullable=False),
        sa.Column("expires_at", sa.String(40), nullable=True),
        sa.Column("worker_id", sa.String(200), nullable=True),
        sa.Column("lease_until", sa.String(40), nullable=True),
    )
    for col in ("state", "plan_run_id", "updated_at", "expires_at", "worker_id"):
        op.create_index(f"ix_jobs_{col}", "jobs", [col])
    op.create_table(
        "job_fields",
        sa.Column("job_id", sa.String(64), sa.ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("name", sa.String(64), primary_key=True),
        sa.Column("value", sa.Text, nullable=False),
    )
    op.create_table(
        "job_logs",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("job_id", sa.String(64), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("entry", sa.Text, nullable=False),
    )
    op.create_index("ix_job_logs_job_id", "job_logs", ["job_id"])


def downgrade() -> None:
    op.drop_index("ix_job_logs_job_id", "job_logs")
    op.drop_table("job_logs")
    op.drop_table("job_fields")
    for col in ("worker_id", "expires_at", "updated_at", "plan_run_id", "state"):
        op.drop_index(f"ix_jobs_{col}", "jobs")
    op.drop_table("jobs")
