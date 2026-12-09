"""Phase 5 Chunk C — client_brand_images (Brand Image Library).

Per-client library of uploaded brand images. Used as the fallback
render source when a Practice's `brand_image_url` is NULL but the
practice carries a BRAND_NAME element and the client has uploaded
an image for that brand.

Render priority (applied in `_cluster_payload_for_sub`):
  1. Practice.brand_image_url  — per-practice override (Nov-26)
  2. client_brand_images.image_url — library default (Phase 5)
  3. NULL                      — no image

Idempotent — `information_schema` guards wrap the create so the
migration is safe to re-run or apply on a staging DB that already
drifted.

Revision ID: e4r0y6w17b4c
Revises: d3q9x5v06a3b
"""
from alembic import op
import sqlalchemy as sa


revision = "e4r0y6w17b4c"
down_revision = "d3q9x5v06a3b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    exists = conn.execute(sa.text(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_name = 'client_brand_images'"
    )).first()
    if exists:
        return

    op.create_table(
        "client_brand_images",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "client_id", sa.String(36),
            sa.ForeignKey("clients.id", ondelete="CASCADE"),
            nullable=False,
        ),
        # String(200) matches brand_lookup_cache.trade_name_cosh_id.
        sa.Column("brand_cosh_id", sa.String(200), nullable=False),
        sa.Column("image_url", sa.Text, nullable=False),
        sa.Column(
            "uploaded_by", sa.String(36),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "uploaded_at", sa.DateTime(timezone=True),
            nullable=False, server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "client_id", "brand_cosh_id",
            name="uq_client_brand_image",
        ),
    )
    op.create_index(
        "ix_client_brand_images_client_id",
        "client_brand_images", ["client_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_client_brand_images_client_id",
        table_name="client_brand_images",
    )
    op.drop_table("client_brand_images")
