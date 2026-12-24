"""phone_otp failed_attempts column — brute-force defense.

Revision ID: d6n3p8q05m7s
Revises: c5h2k8m94l3n
Create Date: 2026-12-24

Adds a `failed_attempts` counter to `phone_otps`. Verify-otp handler
increments on wrong-code attempts; after 5, marks the OTP as `used`
so further guesses against it fail instantly. Forces the attacker to
re-request a fresh OTP (which is itself rate-limited by slowapi +
per-phone cooldown), raising the cost of a brute-force attack.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d6n3p8q05m7s"
down_revision: Union[str, Sequence[str], None] = "c5h2k8m94l3n"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "phone_otps",
        sa.Column(
            "failed_attempts",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )


def downgrade() -> None:
    op.drop_column("phone_otps", "failed_attempts")
