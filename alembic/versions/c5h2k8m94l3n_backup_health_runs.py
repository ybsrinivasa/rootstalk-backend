"""backup_health_runs — append-only log of pg_dump cron attempts.

Revision ID: c5h2k8m94l3n
Revises: b4h9p1k05r2m
Create Date: 2026-12-23

One row per backup attempt. Shell script on prod inserts a STARTED
row at launch; updates to SUCCESS or FAILED at completion. A Celery
beat monitor runs 30 min after the backup window, checks the latest
row per `source`, and alerts (FCM + email, reusing the OTP monitor
fan-out) if the row is missing / stuck / failed / older than 25 h.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c5h2k8m94l3n"
down_revision: Union[str, Sequence[str], None] = "b4h9p1k05r2m"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    exists = bind.execute(sa.text("""
        SELECT 1 FROM information_schema.tables
        WHERE table_name = 'backup_health_runs'
    """)).first()
    if exists:
        return
    op.create_table(
        "backup_health_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        # Logical name for the backup source — e.g. 'prod_pg_dump_daily'.
        # The monitor queries latest row per source, so multiple
        # independent backup pipelines can co-exist in this one table.
        sa.Column("source", sa.String(50), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        # NULL until the script completes. Monitor treats a row with
        # started_at > 30 min ago and completed_at IS NULL as "stuck"
        # (script died mid-flight) and alerts.
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        # STARTED | SUCCESS | FAILED. Started rows get updated in place
        # to one of the terminal states when the script finishes.
        sa.Column("status", sa.String(20), nullable=False),
        # Audit — what was written and where. Both nullable so the row
        # can be inserted at script start before the dump runs.
        sa.Column("file_name", sa.Text(), nullable=True),
        sa.Column("file_size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("duration_seconds", sa.Integer(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_backup_health_source_started",
        "backup_health_runs", ["source", "started_at"],
        postgresql_using="btree",
    )
    # The monitor's hot query is "latest row for source X" — satisfied
    # by the ix_backup_health_source_started index via index-scan DESC.


def downgrade() -> None:
    op.drop_index(
        "ix_backup_health_source_started",
        table_name="backup_health_runs",
    )
    op.drop_table("backup_health_runs")
