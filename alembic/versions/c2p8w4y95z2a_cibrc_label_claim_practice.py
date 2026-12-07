"""Add cibrc_label_claim_practice table (Phase 4 Slice 2).

Populated on publish-to-CP of a CIBRC Label Claim document
(LABEL_CLAIM_INSECTICIDE for now; FUNGICIDE/HERBICIDE/etc. when the
SA team starts uploading each chemistry-class file). One row per
Normalised xlsx data line; row expansions (Cotton Bollworms → 4,
Chilli Thrips Mites → 2, Pigeon Pea Pod Borer → 3) yield multiple
library rows from a single source row — `expansion_index` disambiguates.

Cosh resolution attempts at ingest time:
  crop_cosh_id, pest_cosh_id, common_name_cosh_id are set to Cosh IDs
  when the normaliser's canonical form matches a Cosh entry (via the
  same `_match_tokens` tolerance used in the match report). NULL where
  the match report shows unmatched — the regulatory data still enters
  the library, but the CP picker's pest/crop filter can only target
  resolved rows. SE sees unmatched entries on the Crop-level view
  (or in a dedicated "regulatory residue" panel if we add one later).

Revision ID: c2p8w4y95z2a
Revises: h7e2a0c53i9y

Previous attempt (now renamed) picked the revision ID a9x6s2u85z1q
which collided with an existing Messaging migration. Also it keyed off
z8w5r1t74y0p which is a middle-of-chain revision, not the current
head. Correct parent is h7e2a0c53i9y (sa_specific_problem_practice,
the latest Phase 2-3 Advisory Library migration).

Create Date: 2026-12-07
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "c2p8w4y95z2a"
down_revision = "h7e2a0c53i9y"
branch_labels = None
depends_on = None


def _table_exists(table_name: str) -> bool:
    bind = op.get_bind()
    row = bind.execute(sa.text(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema = current_schema() AND table_name = :t"
    ), {"t": table_name}).first()
    return row is not None


def upgrade() -> None:
    if _table_exists("cibrc_label_claim_practice"):
        return

    op.create_table(
        "cibrc_label_claim_practice",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "source_doc_id", sa.String(36),
            sa.ForeignKey("uploaded_documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source_row", sa.Integer, nullable=False),
        sa.Column("expansion_index", sa.Integer, nullable=False, server_default="0"),

        # Chemistry class — drives which Label Claim tab a row surfaces
        # under in the CP picker. "INSECTICIDE" for Phase 4 Slice 2;
        # FUNGICIDE/HERBICIDE/ACARICIDE etc. as later uploads add them.
        sa.Column("chemistry_class", sa.String(30), nullable=False),

        # Crop resolution — Cosh biological_name classified as "Crop".
        # NULL if normaliser couldn't resolve against Cosh (e.g. an
        # uncatalogued CIBRC crop name). `crop_name_raw` preserves the
        # original CIBRC string for audit / later resolution.
        sa.Column("crop_cosh_id", sa.String(36), nullable=True),
        sa.Column("crop_name_raw", sa.String(100), nullable=True),

        # Pest resolution — Cosh biological_name (any classification).
        # NULL if unresolved. `pest_name_raw` preserves the post-
        # normaliser pest string (after all substring + alias rewrites).
        sa.Column("pest_cosh_id", sa.String(36), nullable=True),
        sa.Column("pest_name_raw", sa.String(255), nullable=True),

        # Chemistry — Common Name of Input (the molecule, decorated
        # with AI% + formulation for combos). common_name_cosh_id is
        # the Cosh common_names_of_inputs row; NULL if unresolved.
        sa.Column("common_name_of_input", sa.String(255), nullable=True),
        sa.Column("common_name_cosh_id", sa.String(36), nullable=True),
        sa.Column("ai_concentration", sa.String(50), nullable=True),
        sa.Column("formulation_type", sa.String(50), nullable=True),

        # Dosage + application.
        sa.Column("ai_dosage", sa.Numeric(14, 4), nullable=True),
        sa.Column("ai_dosage_unit", sa.String(50), nullable=True),
        sa.Column("formulation_dosage", sa.Numeric(14, 4), nullable=True),
        sa.Column("formulation_dosage_unit", sa.String(50), nullable=True),
        sa.Column("application_method", sa.String(100), nullable=True),

        # Regulatory metadata.
        sa.Column("waiting_period_days", sa.Integer, nullable=True),
        sa.Column("volume_per_plant", sa.Numeric(14, 4), nullable=True),
        sa.Column("volume_per_plant_unit", sa.String(50), nullable=True),
        sa.Column("dosage_note", sa.Text, nullable=True),

        # Audit — per-column match state from the normaliser's Cosh
        # match report; carries over the "crop: matched | pest:
        # unmatched" style notes so downstream readers can see why
        # a NULL resolved_id is NULL.
        sa.Column("cosh_match_notes", sa.Text, nullable=True),

        sa.Column(
            "created_at", sa.DateTime(timezone=True),
            server_default=sa.text("now()"), nullable=False,
        ),
    )

    # Primary list path: Pest-level view for the CP picker.
    op.create_index(
        "ix_clc_chem_crop_pest",
        "cibrc_label_claim_practice",
        ["chemistry_class", "crop_cosh_id", "pest_cosh_id"],
    )
    # Crop-level view (fallback, when SE wants to see all molecules
    # approved for the crop regardless of pest).
    op.create_index(
        "ix_clc_chem_crop",
        "cibrc_label_claim_practice",
        ["chemistry_class", "crop_cosh_id"],
    )
    # Rebuild-on-publish: fast cascade-delete-by-source-doc.
    op.create_index(
        "ix_clc_source_doc",
        "cibrc_label_claim_practice",
        ["source_doc_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_clc_source_doc", table_name="cibrc_label_claim_practice")
    op.drop_index("ix_clc_chem_crop", table_name="cibrc_label_claim_practice")
    op.drop_index("ix_clc_chem_crop_pest", table_name="cibrc_label_claim_practice")
    op.drop_table("cibrc_label_claim_practice")
