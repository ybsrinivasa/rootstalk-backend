"""uploaded_documents: SA reference-doc uploads

2026-12-01 — New table for the SA Portal "Upload Documents"
surface. v1 ships with doc_type=CROP_HEALTH_ADVISORY (per-crop
xlsx uploads for the Specific Problems advisory library). Table is
intentionally generic so future doc types reuse the same storage +
versioning + reporting pipeline without a schema change.

Idempotent + safe to re-run.
"""
from alembic import op
import sqlalchemy as sa


revision = "f5c9x7z30e6v"
down_revision = "e4b8w6y29d5u"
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

    if _table_exists(conn, "uploaded_documents"):
        return

    op.create_table(
        "uploaded_documents",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("doc_type", sa.String(length=50), nullable=False),
        sa.Column("crop_cosh_id", sa.String(length=36), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="UPLOADED"),
        sa.Column(
            "uploaded_by_user_id", sa.String(length=36), nullable=True,
        ),
        sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("original_filename", sa.String(length=255), nullable=False),
        sa.Column("original_s3_url", sa.String(length=500), nullable=False),
        sa.Column("normalised_s3_url", sa.String(length=500), nullable=True),
        sa.Column("report_json", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("summary_json", sa.JSON(), nullable=False, server_default="{}"),
        sa.ForeignKeyConstraint(
            ["uploaded_by_user_id"], ["users.id"], ondelete="SET NULL",
        ),
    )
    op.create_index(
        "ix_ud_doctype_crop_status",
        "uploaded_documents",
        ["doc_type", "crop_cosh_id", "status"],
    )
    op.create_index(
        "ix_ud_bucket_version",
        "uploaded_documents",
        ["doc_type", "crop_cosh_id", "version"],
    )


def downgrade() -> None:
    op.drop_index("ix_ud_bucket_version", table_name="uploaded_documents")
    op.drop_index("ix_ud_doctype_crop_status", table_name="uploaded_documents")
    op.drop_table("uploaded_documents")
