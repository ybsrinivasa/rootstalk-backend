"""client_crop_pricing + history

Revision ID: l1i6e4g97m3c
Revises: k0h5d3f86l2b
Create Date: 2026-12-19

Step 2 of the two-tier pricing rollout. Creates:
  - client_crop_pricing: one row per (client, crop) with markup_paise.
    Unique index on (client_id, crop_cosh_id). Default 0 — CAs
    adding a crop before setting markup see no price change until
    they explicitly set a non-zero value.
  - client_crop_pricing_history: append-only audit.

No seed. CAs opt-in per crop on their Setup → Crops surface (wired
in step 3 of the rollout).
"""
from alembic import op
import sqlalchemy as sa


revision = "l1i6e4g97m3c"
down_revision = "k0h5d3f86l2b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "client_crop_pricing",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "client_id",
            sa.String(length=36),
            sa.ForeignKey("clients.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("crop_cosh_id", sa.String(length=36), nullable=False),
        sa.Column(
            "markup_paise",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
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
        sa.UniqueConstraint("client_id", "crop_cosh_id", name="uq_ccp_client_crop"),
    )

    op.create_table(
        "client_crop_pricing_history",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("client_id", sa.String(length=36), nullable=False),
        sa.Column("crop_cosh_id", sa.String(length=36), nullable=False),
        sa.Column("markup_paise", sa.Integer(), nullable=False),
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
        "ix_ccp_history_client_crop_changed",
        "client_crop_pricing_history",
        ["client_id", "crop_cosh_id", "changed_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_ccp_history_client_crop_changed", table_name="client_crop_pricing_history")
    op.drop_table("client_crop_pricing_history")
    op.drop_table("client_crop_pricing")
