"""sa_specific_problem_practice — CP-visible library rows

2026-12-02 — Phase 2 Slice 2. New queryable surface the Client
Portal reads from. One row per line of the published
CROP_HEALTH_ADVISORY xlsx. Populated/wiped by the SA Publish and
Unpublish actions via `_rebuild_library_for_crop`:
  - On publish: wipe rows for (crop_cosh_id), re-parse the newly-
    live doc's normalised xlsx from S3, insert.
  - On unpublish: wipe rows for (crop_cosh_id), then re-populate
    from whichever prior version still has published_at set (if
    any) — so unpublishing a version falls back to the previously-
    live one automatically.

ON DELETE CASCADE on source_doc_id so administrative deletion of
a document (future feature) also cleans up any library rows that
came from it.

Idempotent + safe to re-run.
"""
from alembic import op
import sqlalchemy as sa


revision = "h7e2a0c53i9y"
down_revision = "g6d1y9b42h8x"
branch_labels = None
depends_on = None


def _table_exists(conn, table: str) -> bool:
    return bool(conn.execute(
        sa.text(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_name = :t"
        ),
        {"t": table},
    ).scalar())


def upgrade() -> None:
    conn = op.get_bind()

    if _table_exists(conn, "sa_specific_problem_practice"):
        return

    op.create_table(
        "sa_specific_problem_practice",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("source_doc_id", sa.String(length=36), nullable=False),
        # The Excel-sheet row number (1-indexed; header is row 1,
        # first data row is 2). For debugging + report cross-ref.
        sa.Column("source_row", sa.Integer(), nullable=False),
        # Grouping keys — CP queries by (crop, problem) primarily.
        sa.Column("crop_cosh_id", sa.String(length=36), nullable=False),
        sa.Column("problem_name", sa.String(length=255), nullable=False),
        sa.Column("stage", sa.String(length=30), nullable=True),
        sa.Column("timing", sa.String(length=50), nullable=True),
        # Relation markers (0 means "standalone, no group"; per the
        # SE convention confirmed 2026-12-01).
        sa.Column("or_group", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("and_group", sa.Integer(), nullable=False, server_default="0"),
        # L0 bucket + sub-category. Open strings so we don't fight
        # vocabulary drift (validator already runs at upload time).
        sa.Column("l0", sa.String(length=50), nullable=True),
        sa.Column("l1", sa.String(length=100), nullable=True),
        sa.Column("l2", sa.String(length=100), nullable=True),
        # Substance columns. All nullable because L0 determines
        # which get filled: Input + Non-Input use common_name;
        # General Information leaves them blank.
        sa.Column("common_name_of_input", sa.String(length=255), nullable=True),
        # ai_concentration intentionally String — supports premix
        # format like "8 + 64".
        sa.Column("ai_concentration", sa.String(length=50), nullable=True),
        sa.Column("formulation_type", sa.String(length=50), nullable=True),
        # dosage_qty intentionally String — upstream xlsx has
        # both numeric cells and occasional "100-150" ranges.
        sa.Column("dosage_qty", sa.String(length=50), nullable=True),
        sa.Column("dosage_unit", sa.String(length=50), nullable=True),
        sa.Column("application_method", sa.String(length=100), nullable=True),
        # Free-text — General Information carries the whole prose
        # blurb for L0=General Information rows; Instructions is
        # optional per-practice guidance.
        sa.Column("general_information", sa.Text(), nullable=True),
        sa.Column("instructions", sa.Text(), nullable=True),
        # Cosh match notes string the normaliser already attaches
        # as its 25th column (e.g. "unmatched (suggestions: ...)").
        # Surfaced here so CP can show a soft warning for curated
        # values that don't resolve against Cosh.
        sa.Column("cosh_match_notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["source_doc_id"], ["uploaded_documents.id"],
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "ix_sapp_crop_problem",
        "sa_specific_problem_practice",
        ["crop_cosh_id", "problem_name"],
    )
    op.create_index(
        "ix_sapp_source_doc",
        "sa_specific_problem_practice",
        ["source_doc_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_sapp_source_doc", table_name="sa_specific_problem_practice")
    op.drop_index("ix_sapp_crop_problem", table_name="sa_specific_problem_practice")
    op.drop_table("sa_specific_problem_practice")
