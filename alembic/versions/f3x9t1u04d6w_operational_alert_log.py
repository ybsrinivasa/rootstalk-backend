"""operational_alert_log — debounce table for operational alerts.

Revision ID: f3x9t1u04d6w
Revises: e3b0w6y29d5u
Create Date: 2026-12-14

Single-purpose infra table. One row per alert type we track (e.g.
`otp_conversion_low`); each row's `last_fired_at` is the debounce
anchor for the Celery monitor tasks. Tiny, upsert-style — kept
separate from domain tables so it doesn't clutter per-feature models.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f3x9t1u04d6w"
down_revision: Union[str, Sequence[str], None] = "e3b0w6y29d5u"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    exists = bind.execute(sa.text("""
        SELECT 1 FROM information_schema.tables
         WHERE table_schema='public' AND table_name='operational_alert_log'
    """)).scalar()
    if exists:
        return
    op.create_table(
        "operational_alert_log",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("alert_key", sa.String(100), nullable=False, unique=True),
        sa.Column(
            "last_fired_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
    )


def downgrade() -> None:
    op.drop_table("operational_alert_log")
