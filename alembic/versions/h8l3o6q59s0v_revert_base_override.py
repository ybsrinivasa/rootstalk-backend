"""revert client_base_override — unify onto Client.subscription_fee_paise

Revision ID: h8l3o6q59s0v
Revises: g7k2n5p48r9u
Create Date: 2027-01-01

Drops `clients.base_subscription_fee_paise_override` + the
`client_base_override_history` table added earlier today in
g7k2n5p48r9u. The self-subscribe resolver now reads the pre-existing
`clients.subscription_fee_paise` (set via Companies → Edit →
Subscription fee per crop) as the per-client base override. Both
columns are empty at this point (g7k2n5p48r9u was live for under an
hour; no SA saves landed because the accompanying UI 500'd on
Client.name), so the drop is lossless.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "h8l3o6q59s0v"
down_revision: Union[str, Sequence[str], None] = "g7k2n5p48r9u"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_index(
        "ix_cboh_client_changed",
        table_name="client_base_override_history",
    )
    op.drop_table("client_base_override_history")
    op.drop_column("clients", "base_subscription_fee_paise_override")


def downgrade() -> None:
    op.add_column(
        "clients",
        sa.Column(
            "base_subscription_fee_paise_override",
            sa.Integer(),
            nullable=True,
        ),
    )
    op.create_table(
        "client_base_override_history",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("client_id", sa.String(length=36), nullable=False),
        sa.Column(
            "base_subscription_fee_paise_override",
            sa.Integer(),
            nullable=True,
        ),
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
        "ix_cboh_client_changed",
        "client_base_override_history",
        ["client_id", "changed_at"],
    )
