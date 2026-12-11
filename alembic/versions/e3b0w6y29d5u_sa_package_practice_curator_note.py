"""sa_package_crop_practice — curator_note column.

Revision ID: e3b0w6y29d5u
Revises: d2a9v5x18c4t
Create Date: 2026-12-11

User call 2026-12-11 PM: SA/CM wants a text field per library practice
to leave SE-to-SE guidance like "goes well for Shiraz" or "for
wine-making varieties". Library-only — NOT copied to composed Practice
rows at compose time. Nullable TEXT; ~500-char soft cap enforced in UI.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e3b0w6y29d5u"
down_revision: Union[str, Sequence[str], None] = "d2a9v5x18c4t"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _column_exists(bind, table: str, column: str) -> bool:
    return bind.execute(sa.text("""
        SELECT 1 FROM information_schema.columns
        WHERE table_name = :t AND column_name = :c
    """), {"t": table, "c": column}).first() is not None


def upgrade() -> None:
    bind = op.get_bind()
    if not _column_exists(bind, "sa_package_crop_practice", "curator_note"):
        op.add_column(
            "sa_package_crop_practice",
            sa.Column("curator_note", sa.Text(), nullable=True),
        )


def downgrade() -> None:
    op.drop_column("sa_package_crop_practice", "curator_note")
