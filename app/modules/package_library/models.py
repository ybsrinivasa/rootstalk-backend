"""Package Advisory Library — SA-authored library of CCA Practices
organised by Category → (optional Sub-category → optional Sub-sub-category)
within a crop. Settled 2026-12-10 — replaces the previous global CCA
creation flow (Crop → Package → Timeline → Practices). See memory
`project_package_library_design_parked_2026_12_10.md`.

Lifecycle (added 2026-12-10 PM): practices carry a status DRAFT ↔
ACTIVE. New rows default to DRAFT. Only ACTIVE rows surface to the
client-portal picker. CM clicks a "Publish" button (CP-equivalent
visibility flip) + can "Unpublish" back to DRAFT. Edits apply in
place regardless of status (no DRAFT-copy-on-edit versioning in v1 —
matches how CHA advisory library behaves).

Division of labour:
  * SA role  — owns the Category taxonomy (CRUD on `sa_package_category`).
  * CM role  — owns the Practices themselves (CRUD on
               `sa_package_crop_practice`). Can also publish / unpublish.

Two tables:
  1. `sa_package_category`      — self-ref taxonomy, up to 3 levels.
     Depth cap enforced in app logic (no DB constraint — Postgres has
     no clean way to bound recursion depth via check).
  2. `sa_package_crop_practice` — the library rows. Crop-scoped;
     points at a category_id at any level (leaf or intermediate —
     in practice always leaf, but not enforced DB-side so a CM can
     file a practice under a "general" parent category if no leaf
     fits).

Intentional omissions vs `sa_specific_problem_practice`:
  * No `source_doc_id` — direct in-portal CRUD, not xlsx upload.
  * No `source_row` — same.
  * No `stage` / `timing` — library rows are timing-free; destination
    Timeline is picked at compose time.
  * No `or_group` / `and_group` — those are destination (Timeline-side)
    concerns, not library-side.
"""
from __future__ import annotations

import enum
import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    Boolean, DateTime, Enum as SAEnum, ForeignKey, Index, Integer, String, Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class PackagePracticeStatus(str, enum.Enum):
    """Lifecycle: new rows start DRAFT; CM publishes (→ ACTIVE) to
    surface them in the client-portal picker. Can unpublish (→ DRAFT)
    later to pull them back without deleting. Mirror of the
    PackageStatus / SPRecommendationStatus pattern used elsewhere in
    the codebase (ACTIVE as the visible state, not PUBLISHED, for
    name consistency — UI buttons still say Publish/Unpublish since
    that's the farmer-facing verb)."""
    DRAFT = "DRAFT"
    ACTIVE = "ACTIVE"


def _new_uuid() -> str:
    return str(uuid.uuid4())


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class PackageCategory(Base):
    """Taxonomy node. Self-referencing via `parent_id`. Depth capped
    at 3 levels in app logic (top / sub / sub-sub).

    Scope is GLOBAL (not per-crop) — "Irrigation" is one concept
    applied across any crop a CM wants to use it for. Uniqueness is
    per-parent (two siblings can't share a name), case-insensitive.

    Rename is free (practices FK by id, not name). Delete is gated
    in app logic: hard-block when category has child categories OR
    any practice points at it — mirror of the Variable-delete gate
    pattern (`project_subscriptions_dont_snapshot_signature_2026_11_03.md`,
    user call 2026-11-03).
    """
    __tablename__ = "sa_package_category"
    __table_args__ = (
        # Case-insensitive sibling uniqueness is enforced DB-side via
        # two partial unique indexes on lower(name) in the migration
        # (one scoped to parent_id, one for NULL-parent roots).
        # SQLAlchemy can't express those cleanly here, and the
        # service layer also validates. Only the plain lookup index
        # is declared on the model.
        Index("ix_spc_parent", "parent_id"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=_new_uuid,
    )
    parent_id: Mapped[Optional[str]] = mapped_column(
        String(36),
        ForeignKey("sa_package_category.id", ondelete="RESTRICT"),
        nullable=True,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    display_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0,
    )
    created_by: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow,
        nullable=False,
    )

    parent: Mapped[Optional["PackageCategory"]] = relationship(
        "PackageCategory", remote_side="PackageCategory.id",
        back_populates="children",
    )
    children: Mapped[list["PackageCategory"]] = relationship(
        "PackageCategory", back_populates="parent",
    )


class PackageCropPractice(Base):
    """A single library practice, scoped to one crop and one category.

    Same Practice-shape field set as `sa_specific_problem_practice`
    (L0/L1/L2 + input fields + prose fields) so the CP-side picker
    + compose path can reuse the existing library-row helpers.

    Published / Draft lifecycle is deferred to v2 if needed. v1
    rows are directly visible once saved (same immediacy as the
    CM-authored global package timeline practices they replace).
    """
    __tablename__ = "sa_package_crop_practice"
    __table_args__ = (
        Index(
            "ix_spcp_crop_category",
            "crop_cosh_id", "category_id",
        ),
        Index("ix_spcp_category", "category_id"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=_new_uuid,
    )
    crop_cosh_id: Mapped[str] = mapped_column(String(36), nullable=False)
    category_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("sa_package_category.id", ondelete="RESTRICT"),
        nullable=False,
    )
    display_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0,
    )

    # Practice taxonomy (same shape as sa_specific_problem_practice).
    l0: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    l1: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    l2: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)

    # Input fields — populated for pesticide / fertilizer-style rows,
    # empty for General Information / ITK.
    common_name_of_input: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True,
    )
    ai_concentration: Mapped[Optional[str]] = mapped_column(
        String(50), nullable=True,
    )
    formulation_type: Mapped[Optional[str]] = mapped_column(
        String(50), nullable=True,
    )
    dosage_qty: Mapped[Optional[str]] = mapped_column(
        String(50), nullable=True,
    )
    dosage_unit: Mapped[Optional[str]] = mapped_column(
        String(50), nullable=True,
    )
    application_method: Mapped[Optional[str]] = mapped_column(
        String(100), nullable=True,
    )

    # Prose fields.
    general_information: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True,
    )
    instructions: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True,
    )

    # 2026-12-10 PM redo (Option A): preserve the full Element-list
    # shape authored via the Cosh-cascade modal. The flat columns
    # above stay populated as derived convenience fields (COMMON_NAME
    # value → common_name_of_input etc.) so legacy readers keep
    # working, but the canonical state is `elements` JSONB.
    # Shape: `{element_type: {value: str|None, cosh_ref: str|None,
    # unit_cosh_id: str|None}, ...}` — matches exactly what the
    # existing `PracticeFormModal` emits.
    elements: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}",
    )
    # Practice-level flags that mirror the modal's output. Preserved
    # at compose time onto the destination Timeline Practice row.
    is_special_input: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false",
    )
    is_brand_locked: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false",
    )
    frequency_days: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True,
    )
    # 2026-12-11 — curator-to-SE guidance note. SA/CM writes it on the
    # library row so the CA SE browsing the Package Library (CA Portal
    # `/advisory-library` + in-Timeline `Add from Package Library`
    # modal) sees contextual hints like "goes well for Shiraz" or
    # "for wine-making varieties". Library-only — NOT copied to the
    # composed Practice at compose time; stays on the library row so
    # edits propagate to future compose ops.
    curator_note: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True,
    )

    # 2026-12-10 PM — Draft/Active lifecycle. New rows default DRAFT.
    # CP picker filters to ACTIVE only via the cp_router.
    status: Mapped[PackagePracticeStatus] = mapped_column(
        SAEnum(
            PackagePracticeStatus,
            name="packagepracticestatus",
            native_enum=True,
        ),
        nullable=False, default=PackagePracticeStatus.DRAFT,
        server_default=PackagePracticeStatus.DRAFT.value,
    )

    created_by: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow,
        nullable=False,
    )

    category: Mapped["PackageCategory"] = relationship(
        "PackageCategory",
    )
