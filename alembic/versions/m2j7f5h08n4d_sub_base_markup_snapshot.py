"""subscriptions: base_subscription_fee_paise + markup_paise

Revision ID: m2j7f5h08n4d
Revises: l1i6e4g97m3c
Create Date: 2026-12-19

Step 3 of the two-tier pricing rollout. Adds the split snapshot
columns onto Subscription so settlement reports can compute what
eywafarm owes each client without having to re-derive base from
historical platform_settings_history.

Both nullable — legacy rows written before step 3 ships carry NULL.
Settlement SUM queries filter NOT NULL to exclude the pre-two-tier
era (and ASSIGNED subs where markup is always 0 but we snapshot base
for reporting consistency going forward).
"""
from alembic import op
import sqlalchemy as sa


revision = "m2j7f5h08n4d"
down_revision = "l1i6e4g97m3c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "subscriptions",
        sa.Column("base_subscription_fee_paise", sa.Integer(), nullable=True),
    )
    op.add_column(
        "subscriptions",
        sa.Column("markup_paise", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("subscriptions", "markup_paise")
    op.drop_column("subscriptions", "base_subscription_fee_paise")
