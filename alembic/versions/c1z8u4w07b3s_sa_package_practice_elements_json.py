"""sa_package_crop_practice — JSONB elements + practice-level flags.

Revision ID: c1z8u4w07b3s
Revises: b0y7t3v96a2r
Create Date: 2026-12-10

Option A redo (2026-12-10 PM, see memory
project_package_library_design_parked_2026_12_10.md). Adds the
columns needed to preserve the full Cosh-cascade modal output on
Package Library practices:

* `elements` JSONB — the full `{element_type: {value, cosh_ref,
  unit_cosh_id}}` map as the modal emits. Canonical state. The
  pre-existing flat columns (common_name_of_input, ai_concentration,
  formulation_type, dosage_qty, dosage_unit, application_method,
  general_information, instructions) stay populated as derived
  convenience fields so legacy readers (CP picker display, filters)
  don't break.
* `is_special_input` BOOLEAN — practice-level flag the modal sets.
* `is_brand_locked` BOOLEAN — practice-level flag.
* `frequency_days` INTEGER NULL — for frequency-based L2s (irrigation
  intervals etc.).

Idempotent information_schema guards per prod pattern.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c1z8u4w07b3s"
down_revision: Union[str, Sequence[str], None] = "b0y7t3v96a2r"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _column_exists(bind, table: str, column: str) -> bool:
    row = bind.execute(sa.text("""
        SELECT 1 FROM information_schema.columns
        WHERE table_name = :t AND column_name = :c
    """), {"t": table, "c": column}).first()
    return row is not None


def upgrade() -> None:
    bind = op.get_bind()
    table = "sa_package_crop_practice"

    if not _column_exists(bind, table, "elements"):
        op.add_column(
            table,
            sa.Column(
                "elements", sa.dialects.postgresql.JSONB(),
                nullable=False, server_default="{}",
            ),
        )
    if not _column_exists(bind, table, "is_special_input"):
        op.add_column(
            table,
            sa.Column(
                "is_special_input", sa.Boolean(),
                nullable=False, server_default="false",
            ),
        )
    if not _column_exists(bind, table, "is_brand_locked"):
        op.add_column(
            table,
            sa.Column(
                "is_brand_locked", sa.Boolean(),
                nullable=False, server_default="false",
            ),
        )
    if not _column_exists(bind, table, "frequency_days"):
        op.add_column(
            table,
            sa.Column("frequency_days", sa.Integer(), nullable=True),
        )


def downgrade() -> None:
    op.drop_column("sa_package_crop_practice", "frequency_days")
    op.drop_column("sa_package_crop_practice", "is_brand_locked")
    op.drop_column("sa_package_crop_practice", "is_special_input")
    op.drop_column("sa_package_crop_practice", "elements")
