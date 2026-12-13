"""SA-uploaded reference documents (xlsx uploads, per-doc-type).

v1 (2026-12-01) ships with doc_type=`CROP_HEALTH_ADVISORY` for the
Tomato + per-crop advisory library the SA team is building. The
table is intentionally generic so future document types (e.g.
Package Imports, Dealer Catalogues) can reuse the same storage +
versioning + reporting pipeline without a schema change.

Lifecycle per (doc_type, crop_cosh_id) bucket:
  1. SA uploads a file → row created with status=UPLOADED
  2. Normaliser runs → report_json + summary_json + normalised_s3_url
     populated (same row — one upload = one commit = one audit entry)
  3. SA uploads a newer file for the same (type, crop) → the old row
     flips to status=SUPERSEDED (per user call 2026-11-28:
     "immutable original, b-list history visible"); new row inserts
     at version+1 with status=UPLOADED

Pass-through columns in the xlsx (Conditional, HHP, Risk, Mode of
Action, Effective Against, Source, Notes) are preserved byte-for-byte
in the normalised file and ignored by the validator and the eventual
import. Preserves the SE's original intent for future features.
"""
import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import String, Integer, Numeric, Text, DateTime, ForeignKey, Index, JSON
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def _default_or_group() -> int:
    """SE convention: 0 means standalone (no OR relation)."""
    return 0


def _utcnow():
    return datetime.now(timezone.utc)


def _new_uuid():
    return str(uuid.uuid4())


# Known doc_type values. Open string on the column so new document
# types can ship without a schema change; this constant set is for
# static lookup + route-level validation.
DOC_TYPE_CROP_HEALTH_ADVISORY = "CROP_HEALTH_ADVISORY"
DOC_TYPE_LABEL_CLAIM_INSECTICIDE = "LABEL_CLAIM_INSECTICIDE"
DOC_TYPE_LABEL_CLAIM_FUNGICIDE = "LABEL_CLAIM_FUNGICIDE"
# Future: LABEL_CLAIM_HERBICIDE, LABEL_CLAIM_ACARICIDE. Add as the
# SA team starts uploading each chemistry-class file.
KNOWN_DOC_TYPES = frozenset({
    DOC_TYPE_CROP_HEALTH_ADVISORY,
    DOC_TYPE_LABEL_CLAIM_INSECTICIDE,
    DOC_TYPE_LABEL_CLAIM_FUNGICIDE,
})


# Chemistry-class tag for the Label Claim library table. Derived from
# doc_type on publish; a column on `cibrc_label_claim_practice` so the
# CP picker can filter by chemistry tab without joining back to the
# source document.
CHEMISTRY_CLASS_INSECTICIDE = "INSECTICIDE"
CHEMISTRY_CLASS_FUNGICIDE = "FUNGICIDE"
DOC_TYPE_TO_CHEMISTRY_CLASS = {
    DOC_TYPE_LABEL_CLAIM_INSECTICIDE: CHEMISTRY_CLASS_INSECTICIDE,
    DOC_TYPE_LABEL_CLAIM_FUNGICIDE: CHEMISTRY_CLASS_FUNGICIDE,
}

# Status enum. Only two values in v1 — UPLOADED (the live one) and
# SUPERSEDED (replaced by a newer upload). Soft-delete via a new
# status "DELETED" is deferred until the SA asks for it.
STATUS_UPLOADED = "UPLOADED"
STATUS_SUPERSEDED = "SUPERSEDED"


class UploadedDocument(Base):
    __tablename__ = "uploaded_documents"
    __table_args__ = (
        # Primary list query: "give me the latest doc per crop for
        # this doc_type". Hits (doc_type, crop_cosh_id, status) with
        # version as the sort key.
        Index("ix_ud_doctype_crop_status", "doc_type", "crop_cosh_id", "status"),
        # Supersede flip during upload: "find the current UPLOADED row
        # for this (doc_type, crop)". Same cols as above, partial would
        # be ideal but a regular index is fine at expected volume.
        Index("ix_ud_bucket_version", "doc_type", "crop_cosh_id", "version"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    # Open string so a future doc type ships without migrating.
    # Validated at the router against KNOWN_DOC_TYPES.
    doc_type: Mapped[str] = mapped_column(String(50), nullable=False)
    # Optional — CROP_HEALTH_ADVISORY needs a crop; future doc types
    # may be crop-agnostic (e.g. a global rulebook). NULL for those.
    crop_cosh_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    # Version is per (doc_type, crop_cosh_id) bucket, starting at 1,
    # incremented on each new upload. Assigned at upload time; never
    # mutated.
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=STATUS_UPLOADED,
    )

    # Audit: who uploaded + when.
    uploaded_by_user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    uploaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False,
    )

    # Storage. Originals are IMMUTABLE — once written to S3 we never
    # overwrite. Normalised file is written in the same upload txn
    # after the pipeline runs; nullable only to cover the edge case
    # where the normaliser fails hard (unparseable xlsx, zero rows).
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    original_s3_url: Mapped[str] = mapped_column(String(500), nullable=False)
    normalised_s3_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    # Report payload. Full nested shape per the 2026-12-01 design:
    # { summary, errors, warnings, cosh_match, auto_corrections }.
    # Stored inline so the list page renders the row without a second
    # S3 fetch. Rows won't exceed ~500KB at realistic sizes; JSONB is
    # fine.
    report_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Lightweight summary for the list view, denormalised from
    # report_json so the UI can render chips without parsing the full
    # report. Shape: {row_count, problem_count, error_count,
    # warning_count, auto_correction_count}.
    summary_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    # Publish-to-CP gate (Phase 2 Slice 1, 2026-12-02).
    # NULL = DRAFT (not yet pushed to Client Portal, or explicitly
    # un-published). A non-null published_at means SA has pushed this
    # specific version of the library into CP. The CP's current
    # library for a given (doc_type, crop_cosh_id) bucket is the most
    # recent row where published_at IS NOT NULL — so re-uploading
    # without re-publishing keeps the prior version serving CP (safe
    # default; SA has to opt-in each new version).
    published_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    published_by_user_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )


class SpecificProblemPractice(Base):
    """CP-visible library row — one per line of a published
    CROP_HEALTH_ADVISORY xlsx. Populated by `_rebuild_library_for_crop`
    on publish/unpublish; the CP reads directly from here (eventually)
    to render the per-crop, per-problem practice picker.

    The invariant: for a given `crop_cosh_id`, the rows in this table
    reflect the currently-serving published document (or the table has
    no rows for that crop if nothing is published). Re-publishing a
    newer version atomically swaps all rows. See `_rebuild_library_for_crop`.
    """
    __tablename__ = "sa_specific_problem_practice"
    __table_args__ = (
        Index("ix_sapp_crop_problem", "crop_cosh_id", "problem_name"),
        Index("ix_sapp_source_doc", "source_doc_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    source_doc_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("uploaded_documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_row: Mapped[int] = mapped_column(Integer, nullable=False)

    crop_cosh_id: Mapped[str] = mapped_column(String(36), nullable=False)
    problem_name: Mapped[str] = mapped_column(String(255), nullable=False)
    stage: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    timing: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)

    or_group: Mapped[int] = mapped_column(
        Integer, nullable=False, default=_default_or_group,
    )
    and_group: Mapped[int] = mapped_column(
        Integer, nullable=False, default=_default_or_group,
    )

    l0: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    l1: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    l2: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)

    common_name_of_input: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True,
    )
    ai_concentration: Mapped[Optional[str]] = mapped_column(
        String(50), nullable=True,
    )
    formulation_type: Mapped[Optional[str]] = mapped_column(
        String(50), nullable=True,
    )
    dosage_qty: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    dosage_unit: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    application_method: Mapped[Optional[str]] = mapped_column(
        String(100), nullable=True,
    )

    general_information: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    instructions: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    cosh_match_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False,
    )


class CibrcLabelClaimPractice(Base):
    """CP-visible Label Claim library row — one per Normalised xlsx
    data line from a published CIBRC Label Claim document. Populated
    by `_rebuild_library_for_label_claim` on publish/unpublish.

    Expansions (Cotton Bollworms → 4 variants, Chilli Thrips Mites →
    2, Pigeon Pea Pod Borer → 3, etc.) produce multiple library rows
    from a single source xlsx row — they share `source_row` and are
    disambiguated by `expansion_index`.

    Cosh resolution attempts at ingest. NULL fields for `crop_cosh_id`,
    `pest_cosh_id`, and `common_name_cosh_id` indicate the normaliser
    couldn't match the value against the Cosh catalog — the regulatory
    data still enters the library but the CP picker's pest/crop filter
    can only target resolved rows. `*_raw` string columns preserve the
    post-normaliser canonical form for audit + later lookup.
    """
    __tablename__ = "cibrc_label_claim_practice"
    __table_args__ = (
        Index("ix_clc_chem_crop_pest", "chemistry_class", "crop_cosh_id", "pest_cosh_id"),
        Index("ix_clc_chem_crop", "chemistry_class", "crop_cosh_id"),
        Index("ix_clc_source_doc", "source_doc_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    source_doc_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("uploaded_documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_row: Mapped[int] = mapped_column(Integer, nullable=False)
    expansion_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    chemistry_class: Mapped[str] = mapped_column(String(30), nullable=False)

    crop_cosh_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    crop_name_raw: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)

    pest_cosh_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    pest_name_raw: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    common_name_of_input: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    common_name_cosh_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    ai_concentration: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    formulation_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)

    ai_dosage: Mapped[Optional[float]] = mapped_column(Numeric(14, 4), nullable=True)
    ai_dosage_unit: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    formulation_dosage: Mapped[Optional[float]] = mapped_column(Numeric(14, 4), nullable=True)
    formulation_dosage_unit: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    application_method: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)

    waiting_period_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    volume_per_plant: Mapped[Optional[float]] = mapped_column(Numeric(14, 4), nullable=True)
    volume_per_plant_unit: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    dosage_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    cosh_match_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False,
    )
