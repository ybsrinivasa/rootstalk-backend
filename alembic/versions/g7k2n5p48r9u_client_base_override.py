"""client_base_override — SA per-client override of the global base fee.

Revision ID: g7k2n5p48r9u
Revises: z8w5r1t74y0p
Create Date: 2027-01-01

Adds `clients.base_subscription_fee_paise_override` (nullable int). NULL
means "inherit the global platform_settings.base_subscription_fee_paise".
When set, this value REPLACES the global base at subscription-create
time for both SELF and ASSIGNED subs of this client.

CA markup (client_crop_pricing.markup_paise) still layers on top of the
resolved base as before — the override only affects the base leg.

Also creates `client_base_override_history` as the append-only audit
trail (mirrors platform_settings_history shape).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "g7k2n5p48r9u"
down_revision: Union[str, Sequence[str], None] = "z8w5r1t74y0p"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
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


def downgrade() -> None:
    op.drop_index("ix_cboh_client_changed", table_name="client_base_override_history")
    op.drop_table("client_base_override_history")
    op.drop_column("clients", "base_subscription_fee_paise_override")
