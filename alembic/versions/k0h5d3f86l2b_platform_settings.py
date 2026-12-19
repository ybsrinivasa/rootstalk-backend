"""platform_settings + history + seed base=9900

Revision ID: k0h5d3f86l2b
Revises: j9g4c2e75k1a
Create Date: 2026-12-19

First brick of the two-tier pricing rollout. Creates:
  - platform_settings (singleton via CHECK on id='singleton')
  - platform_settings_history (append-only audit)
  - Seed row with base_subscription_fee_paise = 9900 (₹99 — matches
    the status-quo Advisory-Only default so no sub pricing changes
    at the moment this ships).
"""
from alembic import op
import sqlalchemy as sa


revision = "k0h5d3f86l2b"
down_revision = "j9g4c2e75k1a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "platform_settings",
        sa.Column("id", sa.String(length=16), primary_key=True),
        sa.Column("base_subscription_fee_paise", sa.Integer(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_by_user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.CheckConstraint("id = 'singleton'", name="chk_platform_settings_singleton"),
    )

    op.create_table(
        "platform_settings_history",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("base_subscription_fee_paise", sa.Integer(), nullable=False),
        sa.Column(
            "changed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "changed_by_user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_platform_settings_history_changed_at",
        "platform_settings_history",
        ["changed_at"],
    )

    # Seed the singleton. ₹99 = 9900 paise — the Advisory-Only Mode
    # default today. Status-quo preserved at deploy.
    op.execute(
        "INSERT INTO platform_settings (id, base_subscription_fee_paise) "
        "VALUES ('singleton', 9900)"
    )
    op.execute(
        "INSERT INTO platform_settings_history (id, base_subscription_fee_paise) "
        "VALUES (gen_random_uuid()::text, 9900)"
    )


def downgrade() -> None:
    op.drop_index("ix_platform_settings_history_changed_at", table_name="platform_settings_history")
    op.drop_table("platform_settings_history")
    op.drop_table("platform_settings")
