"""monthly_settlements

Revision ID: n3k8g6i19o5e
Revises: m2j7f5h08n4d
Create Date: 2026-12-19

Step 4 of the two-tier pricing rollout. One row per (client_id,
year, month) tracking the markup settlement lifecycle:
PENDING → PAYMENT_INITIATED → ACKNOWLEDGED.

No seed. Rows are lazily created by the SA at PAYMENT_INITIATED
time. Months with no row are implicitly PENDING + live-aggregated
for display.
"""
from alembic import op
import sqlalchemy as sa


revision = "n3k8g6i19o5e"
down_revision = "m2j7f5h08n4d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "monthly_settlements",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "client_id",
            sa.String(length=36),
            sa.ForeignKey("clients.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("year", sa.Integer(), nullable=False),
        sa.Column("month", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default="PENDING",
        ),
        sa.Column("sub_count_snapshot", sa.Integer(), nullable=True),
        sa.Column("gross_markup_paise_snapshot", sa.Integer(), nullable=True),
        sa.Column("amount_paid_paise", sa.Integer(), nullable=True),
        sa.Column("payment_method", sa.String(length=32), nullable=True),
        sa.Column("payment_reference", sa.String(length=128), nullable=True),
        sa.Column("payment_initiated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "payment_initiated_by_user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "acknowledged_by_user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("sa_notes", sa.Text(), nullable=True),
        sa.Column("ca_notes", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("client_id", "year", "month", name="uq_settlement_client_month"),
    )
    # Help the SA Portal's "settlements for month M" query.
    op.create_index(
        "ix_settlements_year_month",
        "monthly_settlements",
        ["year", "month"],
    )


def downgrade() -> None:
    op.drop_index("ix_settlements_year_month", table_name="monthly_settlements")
    op.drop_table("monthly_settlements")
