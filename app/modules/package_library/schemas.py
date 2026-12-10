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
    """Create-practice body. Payload mirrors what the existing CCA
    `PracticeFormModal` sends — l0_type/l1_type/l2_type + elements
    list + flags — so the modal is reusable here with only URL
    overrides on the frontend side.

    Pydantic aliases accept `l0_type` externally but store as `l0`
    internally so our existing DB columns stay as-is.
    """
    model_config = {"populate_by_name": True}

    crop_cosh_id: str = Field(..., min_length=1, max_length=36)
    category_id: str = Field(..., min_length=1, max_length=36)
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
    overwrites the full element list on update)."""
    model_config = {"populate_by_name": True}

    crop_cosh_id: Optional[str] = Field(None, min_length=1, max_length=36)
    category_id: Optional[str] = Field(None, min_length=1, max_length=36)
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

    elements: list[ElementOut] = Field(default_factory=list)

    created_by: Optional[str] = None
    created_at: datetime
    updated_at: datetime
