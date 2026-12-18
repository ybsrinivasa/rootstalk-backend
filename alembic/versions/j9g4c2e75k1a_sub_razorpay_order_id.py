"""add razorpay_order_id to subscriptions

Revision ID: j9g4c2e75k1a
Revises: i8f3b1d64j0z
Create Date: 2026-12-18

Lets /payment/create-order persist the Razorpay order id on the sub
so /payment/reconcile can fetch Razorpay directly when the checkout
handler-callback drops. Safety-net column — nullable, no default,
read-path only touches it during reconcile.
"""
from alembic import op
import sqlalchemy as sa


revision = "j9g4c2e75k1a"
down_revision = "i8f3b1d64j0z"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "subscriptions",
        sa.Column("razorpay_order_id", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("subscriptions", "razorpay_order_id")
