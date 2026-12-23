"""Pydantic schemas for the Package Advisory Library endpoints.

Covers only the taxonomy CRUD (chunk 2). Practice CRUD schemas
follow in chunk 3.
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


class CategoryCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    parent_id: Optional[str] = Field(
        None,
        description="Parent category id for nesting. NULL = top-level "
                    "(root) category. Depth capped at 3 levels: adding a "
                    "child under a category that would make the new node "
                    "depth-3 is rejected.",
    )
    display_order: int = Field(0, ge=0)


class CategoryPatchIn(BaseModel):
    """v1 allows rename + reorder. Reparenting (changing parent_id) is
    intentionally NOT supported — would require re-validating depth
    across all descendants + cycle detection. Easy to add later if a
    real need appears."""
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    display_order: Optional[int] = Field(None, ge=0)


class CategoryNodeOut(BaseModel):
    """One node in the tree response. `children` are nested nodes;
    `practice_count` is the count of practices pointing DIRECTLY at
    this node (not cumulative with descendants). The authoring UI
    can sum if it wants a cumulative view."""
    id: str
    name: str
    parent_id: Optional[str]
    display_order: int
    practice_count: int
    children: list["CategoryNodeOut"] = []
    created_at: datetime
    updated_at: datetime


CategoryNodeOut.model_rebuild()


class CategoryTreeOut(BaseModel):
    """Full taxonomy tree. Roots first, children recursively nested."""
    categories: list[CategoryNodeOut]


class CategoryReorderIn(BaseModel):
    """Batch reorder for categories sharing a parent (2026-12-23). The
    client sends the full ordered id list for one parent-scope; server
    persists `display_order = index + 1` per row. `parent_id = None`
    reorders top-level categories.

    No reparenting — a category's parent_id is unchanged. Unknown ids
    or ids that don't belong to the specified parent are silently
    skipped (stale-client safe)."""
    parent_id: Optional[str] = None
    category_ids: list[str]


class PracticeReorderIn(BaseModel):
    """Batch reorder for Package Library practices in one destination
    category (2026-12-23). Client sends the full ordered practice id
    list for the destination category; server persists:
      - `display_order = index + 1` for each practice in the body
      - `category_id = destination` for any practice currently in a
        different category (cross-category move).
    Source-category practices NOT in the body are left as-is. Their
    display_order gaps are harmless — list renders sort by display_order.
    Unknown practice ids are silently skipped."""
    category_id: str
    practice_ids: list[str]


# ── Practice schemas (Option A redo, 2026-12-10 PM) ──────────────────

class ElementIn(BaseModel):
    """One element as the existing PracticeFormModal emits it. Either
    `value` (free text / media URL / hyperlink) OR `cosh_ref` (Cosh
    option id) is populated per field, matching the modal's logic at
    save time (the modal picks one based on `elementInputVariant(source)`).
    """
    element_type: str = Field(..., min_length=1, max_length=50)
    value: Optional[str] = None
    cosh_ref: Optional[str] = None
    unit_cosh_id: Optional[str] = None


class PracticeCreateIn(BaseModel):
    """Create-practice body. Payload mirrors EXACTLY what the existing
    CCA `PracticeFormModal` sends — l0_type/l1_type/l2_type +
    elements list + flags — so the modal is reusable here as-is.

    `crop_cosh_id` and `category_id` are NOT in the body — the modal
    doesn't know about them. They're passed as query params on the
    create URL (see router.create_practice). This lets the modal stay
    untouched vs. the CCA/PG use case.

    Pydantic aliases accept `l0_type` externally but store as `l0`
    internally so our existing DB columns stay as-is.
    """
    model_config = {"populate_by_name": True}

    display_order: int = Field(0, ge=0)
    l0: str = Field(
        ..., min_length=1, max_length=50, alias="l0_type",
    )
    l1: str = Field(
        ..., min_length=1, max_length=100, alias="l1_type",
    )
    l2: str = Field(
        ..., min_length=1, max_length=100, alias="l2_type",
    )
    is_special_input: bool = False
    is_brand_locked: bool = False
    frequency_days: Optional[int] = Field(None, ge=0)

    elements: list[ElementIn] = Field(default_factory=list)


class PracticePatchIn(BaseModel):
    """Patch body — all fields optional. Same alias convention as
    PracticeCreateIn. When `elements` is provided, it REPLACES the
    stored elements wholesale (mirror of how the modal's save
    overwrites the full element list on update).

    crop_cosh_id + category_id are intentionally omitted here — the
    modal's edit flow can't re-file a practice under a new crop or
    category (it has no UI for either). If the SA/CM wants to move,
    they re-create under the new location and delete the original.
    """
    model_config = {"populate_by_name": True}

    display_order: Optional[int] = Field(None, ge=0)
    l0: Optional[str] = Field(
        None, min_length=1, max_length=50, alias="l0_type",
    )
    l1: Optional[str] = Field(
        None, min_length=1, max_length=100, alias="l1_type",
    )
    l2: Optional[str] = Field(
        None, min_length=1, max_length=100, alias="l2_type",
    )
    is_special_input: Optional[bool] = None
    is_brand_locked: Optional[bool] = None
    frequency_days: Optional[int] = Field(None, ge=0)

    elements: Optional[list[ElementIn]] = None

    # 2026-12-11 — SA/CM-authored curator note for the CA SE. Set
    # OUTSIDE the practice modal via an inline textarea on the SA
    # Portal list — the modal never sends this field, keeps its
    # shape clean across pipes. Nullable; ~500-char soft cap in UI.
    curator_note: Optional[str] = Field(None, max_length=2000)


class ElementOut(BaseModel):
    """One element in a practice read response. Same shape as the
    modal expects to receive when it loads an `existingPractice` for
    edit."""
    element_type: str
    value: Optional[str] = None
    cosh_ref: Optional[str] = None
    unit_cosh_id: Optional[str] = None


class PracticeOut(BaseModel):
    """Practice read shape. Uses `l0_type` / `l1_type` / `l2_type` so
    the modal can treat Package Library practices identically to its
    other pipes."""
    id: str
    crop_cosh_id: str
    category_id: str
    display_order: int
    status: str = "DRAFT"
    l0_type: Optional[str] = None
    l1_type: Optional[str] = None
    l2_type: Optional[str] = None
    is_special_input: bool = False
    is_brand_locked: bool = False
    frequency_days: Optional[int] = None

    # Derived flat fields — populated at save time from well-known
    # element keys. Useful for list views + CP picker display without
    # parsing the elements map client-side.
    common_name_of_input: Optional[str] = None
    ai_concentration: Optional[str] = None
    formulation_type: Optional[str] = None
    dosage_qty: Optional[str] = None
    dosage_unit: Optional[str] = None
    application_method: Optional[str] = None
    general_information: Optional[str] = None
    instructions: Optional[str] = None

    # 2026-12-11 — SA/CM → CA SE guidance; library-only. See model
    # docstring for rationale.
    curator_note: Optional[str] = None

    elements: list[ElementOut] = Field(default_factory=list)

    # 2026-12-20 — Humanised summary of the elements map, computed
    # server-side so Cosh unit refs are resolved to their English
    # names ("cm", "g/acre", etc.). Format: non-blank element values
    # joined by " · " (e.g. "60 · cm"). BLANK BOX sentinel entries
    # are skipped. Used by the SA Portal practices list + CA Portal
    # advisory library picker to show what a practice actually
    # contains when common_name_of_input + general_information are
    # both empty (non-input / spacing / sowing-method practices).
    # None (or empty string) when there's nothing meaningful to
    # summarise — renderer should skip the chip.
    values_summary: Optional[str] = None

    created_by: Optional[str] = None
    created_at: datetime
    updated_at: datetime
