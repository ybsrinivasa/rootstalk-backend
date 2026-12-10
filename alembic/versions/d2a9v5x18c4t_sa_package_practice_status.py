"""sa_package_crop_practice — DRAFT/ACTIVE lifecycle column.

Revision ID: d2a9v5x18c4t
Revises: c1z8u4w07b3s
Create Date: 2026-12-10

User call 2026-12-10 PM: add a Publish gate so CMs can author DRAFTs
without them becoming client-visible immediately. Mirrors the
PackageStatus pattern (DRAFT ↔ ACTIVE) used elsewhere.

Adds a `status` enum column + a native-enum type `packagepracticestatus`
with values DRAFT and ACTIVE. All existing rows get DRAFT via the
server_default (prudent default — CM explicitly publishes).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d2a9v5x18c4t"
down_revision: Union[str, Sequence[str], None] = "c1z8u4w07b3s"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _column_exists(bind, table: str, column: str) -> bool:
    return bind.execute(sa.text("""
        SELECT 1 FROM information_schema.columns
        WHERE table_name = :t AND column_name = :c
    """), {"t": table, "c": column}).first() is not None


def _enum_exists(bind, name: str) -> bool:
    return bind.execute(sa.text("""
        SELECT 1 FROM pg_type WHERE typname = :n
    """), {"n": name}).first() is not None


def upgrade() -> None:
    bind = op.get_bind()
    if not _enum_exists(bind, "packagepracticestatus"):
        op.execute(sa.text(
            "CREATE TYPE packagepracticestatus AS ENUM ('DRAFT', 'ACTIVE')"
        ))
    if not _column_exists(bind, "sa_package_crop_practice", "status"):
        op.execute(sa.text(
            "ALTER TABLE sa_package_crop_practice "
            "ADD COLUMN status packagepracticestatus NOT NULL "
            "DEFAULT 'DRAFT'"
        ))


def downgrade() -> None:
    op.drop_column("sa_package_crop_practice", "status")
    op.execute(sa.text("DROP TYPE IF EXISTS packagepracticestatus"))
