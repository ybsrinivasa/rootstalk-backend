"""Phase 5 Phase 2 Chunk F — client_recommended_brands + clients.lock_recommended_brands.

Per-client curated list of brands the CA wants to recommend to farmers
(brands the client does NOT manufacture, but advocates). Auto-attached
to Input practices on compose + retro-attach, same matcher as Own
Brands, with a per-client Lock toggle to decide farmer-pinning.

Design decisions confirmed 2026-12-09:
  - Hard DELETE on removal (no soft-delete column).
  - Lock toggle flip is non-retroactive; only affects future attaches.
  - No PWA distinction between Own and Recommended on the farmer side.

Idempotent — information_schema guards wrap both the column add and
the create_table so the migration is safe to re-run.

Revision ID: f5s1z7x28c5d
Revises: e4r0y6w17b4c
"""
from alembic import op
import sqlalchemy as sa


revision = "f5s1z7x28c5d"
down_revision = "e4r0y6w17b4c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()

    # 1. clients.lock_recommended_brands column — idempotent.
    col_exists = conn.execute(sa.text(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'clients' AND column_name = 'lock_recommended_brands'"
    )).first()
    if not col_exists:
        op.add_column(
            "clients",
            sa.Column(
                "lock_recommended_brands", sa.Boolean,
                nullable=False, server_default=sa.false(),
            ),
        )
        # Drop the server_default so Python-side default governs new
        # inserts (matches how clients.is_manufacturer was added for
        # Soil Nutrient — no lingering DB-level default).
        op.alter_column(
            "clients", "lock_recommended_brands", server_default=None,
        )

    # 2. client_recommended_brands table — idempotent.
    tbl_exists = conn.execute(sa.text(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_name = 'client_recommended_brands'"
    )).first()
    if tbl_exists:
        return

    op.create_table(
        "client_recommended_brands",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "client_id", sa.String(36),
            sa.ForeignKey("clients.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("brand_cosh_id", sa.String(200), nullable=False),
        sa.Column(
            "added_by", sa.String(36),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "added_at", sa.DateTime(timezone=True),
            nullable=False, server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "client_id", "brand_cosh_id",
            name="uq_client_recommended_brand",
        ),
    )
    op.create_index(
        "ix_client_recommended_brands_client_id",
        "client_recommended_brands", ["client_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_client_recommended_brands_client_id",
        table_name="client_recommended_brands",
    )
    op.drop_table("client_recommended_brands")
    op.drop_column("clients", "lock_recommended_brands")
