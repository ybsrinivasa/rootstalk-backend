"""Add `source` column to practices (Phase 4 Slice 3 Phase D).

Lets the SpRecommendation page + the composed-state endpoint show
"where did this practice come from" without reverse-matching Elements
against library tables. Values:
  - "ADVISORY_LIBRARY" — composed via sp_composer from SA-curated Crop
    Health Advisory picks
  - "LABEL_CLAIM"      — composed via label_claim_composer from CIBRC
    regulatory-approved picks
  - NULL              — manually created (pre-Phase D practices or
    hand-built via the SP edit modal), displayed as "Manual" in the
    UI

Backfill: nothing. Existing practices stay NULL; the UI treats NULL
as "Manual" source.

Revision ID: d3q9x5v06a3b
Revises: c2p8w4y95z2a
Create Date: 2026-12-07
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "d3q9x5v06a3b"
down_revision = "c2p8w4y95z2a"
branch_labels = None
depends_on = None


def _column_exists(table: str, column: str) -> bool:
    bind = op.get_bind()
    row = bind.execute(sa.text(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = current_schema() "
        "AND table_name = :t AND column_name = :c"
    ), {"t": table, "c": column}).first()
    return row is not None


def upgrade() -> None:
    if not _column_exists("practices", "source"):
        op.add_column(
            "practices",
            sa.Column("source", sa.String(30), nullable=True),
        )


def downgrade() -> None:
    if _column_exists("practices", "source"):
        op.drop_column("practices", "source")
