"""sa_package_library — Category taxonomy + crop-scoped Practice rows.

Revision ID: b0y7t3v96a2r
Revises: f5s1z7x28c5d
Create Date: 2026-12-10

Creates two tables for the new SA Portal Package Advisory Library:

1. `sa_package_category` — self-referencing taxonomy node.
   SA-authored. Up to 3 levels of nesting (depth cap enforced in app
   logic, not DB). Global scope (not per-crop). Sibling uniqueness
   is case-insensitive, enforced via a `lower(name)` expression
   index on (parent_id, lower(name)).

2. `sa_package_crop_practice` — the library practices.
   CM-authored. Crop-scoped. Points at a category_id at any level.
   Same Practice-shape column set as `sa_specific_problem_practice`
   so downstream CP picker + composer helpers reuse cleanly.
   NO timing/stage axis — destination Timeline is picked at compose
   time, not stored on the library row.

Supersedes (eventually) the existing global CCA creation flow which
produced `Package` rows with `client_id IS NULL`. Verified safe on
prod 2026-12-10: 1 DRAFT global package, zero local pkgs referencing
globals via `parent_global_id`. Actual wipe of existing globals + UI
retirement happens in a later chunk — this migration only ADDS, so
rollback is clean if anything surprises us.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b0y7t3v96a2r"
down_revision: Union[str, Sequence[str], None] = "f5s1z7x28c5d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()

    cat_exists = bind.execute(sa.text("""
        SELECT 1 FROM information_schema.tables
        WHERE table_name = 'sa_package_category'
    """)).first()
    if not cat_exists:
        op.create_table(
            "sa_package_category",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "parent_id", sa.String(36),
                sa.ForeignKey("sa_package_category.id", ondelete="RESTRICT"),
                nullable=True,
            ),
            sa.Column("name", sa.String(100), nullable=False),
            sa.Column(
                "display_order", sa.Integer, nullable=False,
                server_default="0",
            ),
            sa.Column(
                "created_by", sa.String(36),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )
        op.create_index(
            "ix_spc_parent",
            "sa_package_category", ["parent_id"],
        )
        # Case-insensitive sibling uniqueness via lower(name).
        # Two NULL parent_ids compare as distinct in Postgres unique
        # indexes, so top-level categories need a separate partial
        # unique treating NULL parent as a shared bucket.
        op.execute(sa.text("""
            CREATE UNIQUE INDEX uq_spc_parent_name_lower_scoped
            ON sa_package_category (parent_id, lower(name))
            WHERE parent_id IS NOT NULL
        """))
        op.execute(sa.text("""
            CREATE UNIQUE INDEX uq_spc_root_name_lower
            ON sa_package_category (lower(name))
            WHERE parent_id IS NULL
        """))

    pr_exists = bind.execute(sa.text("""
        SELECT 1 FROM information_schema.tables
        WHERE table_name = 'sa_package_crop_practice'
    """)).first()
    if not pr_exists:
        op.create_table(
            "sa_package_crop_practice",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("crop_cosh_id", sa.String(36), nullable=False),
            sa.Column(
                "category_id", sa.String(36),
                sa.ForeignKey("sa_package_category.id", ondelete="RESTRICT"),
                nullable=False,
            ),
            sa.Column(
                "display_order", sa.Integer, nullable=False,
                server_default="0",
            ),
            sa.Column("l0", sa.String(50), nullable=True),
            sa.Column("l1", sa.String(100), nullable=True),
            sa.Column("l2", sa.String(100), nullable=True),
            sa.Column(
                "common_name_of_input", sa.String(255), nullable=True,
            ),
            sa.Column("ai_concentration", sa.String(50), nullable=True),
            sa.Column("formulation_type", sa.String(50), nullable=True),
            sa.Column("dosage_qty", sa.String(50), nullable=True),
            sa.Column("dosage_unit", sa.String(50), nullable=True),
            sa.Column(
                "application_method", sa.String(100), nullable=True,
            ),
            sa.Column("general_information", sa.Text(), nullable=True),
            sa.Column("instructions", sa.Text(), nullable=True),
            sa.Column(
                "created_by", sa.String(36),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )
        op.create_index(
            "ix_spcp_crop_category",
            "sa_package_crop_practice",
            ["crop_cosh_id", "category_id"],
        )
        op.create_index(
            "ix_spcp_category",
            "sa_package_crop_practice", ["category_id"],
        )


def downgrade() -> None:
    op.drop_index(
        "ix_spcp_category", table_name="sa_package_crop_practice",
    )
    op.drop_index(
        "ix_spcp_crop_category", table_name="sa_package_crop_practice",
    )
    op.drop_table("sa_package_crop_practice")
    op.execute(sa.text("DROP INDEX IF EXISTS uq_spc_root_name_lower"))
    op.execute(sa.text(
        "DROP INDEX IF EXISTS uq_spc_parent_name_lower_scoped",
    ))
    op.drop_index("ix_spc_parent", table_name="sa_package_category")
    op.drop_table("sa_package_category")
