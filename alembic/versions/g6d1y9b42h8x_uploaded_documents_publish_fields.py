"""uploaded_documents: add publish-to-CP fields

2026-12-02 — SA "Publish to Client Portal" gate (Slice 1 of Phase 2).
Adds a nullable timestamp + nullable actor FK on uploaded_documents
to mark when an uploaded CROP_HEALTH_ADVISORY row was explicitly
published for Client Portal consumption. NULL = DRAFT (not yet
published, or explicitly un-published). The CP's current library
for a given (doc_type, crop_cosh_id) bucket is the most recent
row where published_at IS NOT NULL.

Idempotent + safe to re-run.
"""
from alembic import op
import sqlalchemy as sa


revision = "g6d1y9b42h8x"
down_revision = "f5c9x7z30e6v"
branch_labels = None
depends_on = None


def _col_exists(conn, table: str, col: str) -> bool:
    return bool(conn.execute(
        sa.text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = :t AND column_name = :c"
        ),
        {"t": table, "c": col},
    ).scalar())


def upgrade() -> None:
    conn = op.get_bind()

    if not _col_exists(conn, "uploaded_documents", "published_at"):
        op.add_column(
            "uploaded_documents",
            sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index(
            "ix_ud_published_at",
            "uploaded_documents",
            ["doc_type", "crop_cosh_id", "published_at"],
        )

    if not _col_exists(conn, "uploaded_documents", "published_by_user_id"):
        op.add_column(
            "uploaded_documents",
            sa.Column("published_by_user_id", sa.String(length=36), nullable=True),
        )
        op.create_foreign_key(
            "fk_uploaded_documents_published_by",
            "uploaded_documents", "users",
            ["published_by_user_id"], ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    op.drop_constraint(
        "fk_uploaded_documents_published_by",
        "uploaded_documents", type_="foreignkey",
    )
    op.drop_column("uploaded_documents", "published_by_user_id")
    op.drop_index("ix_ud_published_at", table_name="uploaded_documents")
    op.drop_column("uploaded_documents", "published_at")
