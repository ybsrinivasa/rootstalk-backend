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


# ── Practice schemas (chunk 3) ───────────────────────────────────────

class PracticeCreateIn(BaseModel):
    """Create-practice body. All Practice-shape fields are optional
    except crop_cosh_id + category_id + L0/L1/L2 — the frontend
    enforces further requireds via the L2 spec (e.g. Chemical
    Pesticides needs common_name + ai + formulation + method +
    dosage). Backend validates the structural invariants only:
    category exists, L0 is one of the known buckets, (L1, L2) pair
    is in the whitelist."""
    crop_cosh_id: str = Field(..., min_length=1, max_length=36)
    category_id: str = Field(..., min_length=1, max_length=36)
    display_order: int = Field(0, ge=0)
    l0: str = Field(..., min_length=1, max_length=50)
    l1: str = Field(..., min_length=1, max_length=100)
    l2: str = Field(..., min_length=1, max_length=100)

    common_name_of_input: Optional[str] = Field(None, max_length=255)
    ai_concentration: Optional[str] = Field(None, max_length=50)
    formulation_type: Optional[str] = Field(None, max_length=50)
    dosage_qty: Optional[str] = Field(None, max_length=50)
    dosage_unit: Optional[str] = Field(None, max_length=50)
    application_method: Optional[str] = Field(None, max_length=100)

    general_information: Optional[str] = None
    instructions: Optional[str] = None


class PracticePatchIn(BaseModel):
    """Patch body — all fields optional. Changing crop_cosh_id is
    allowed (CM realises they filed under the wrong crop). Changing
    category_id is allowed (CM moves a practice to a better bucket).
    Patch does the same structural validation on any field it
    changes."""
    crop_cosh_id: Optional[str] = Field(None, min_length=1, max_length=36)
    category_id: Optional[str] = Field(None, min_length=1, max_length=36)
    display_order: Optional[int] = Field(None, ge=0)
    l0: Optional[str] = Field(None, min_length=1, max_length=50)
    l1: Optional[str] = Field(None, min_length=1, max_length=100)
    l2: Optional[str] = Field(None, min_length=1, max_length=100)

    common_name_of_input: Optional[str] = Field(None, max_length=255)
    ai_concentration: Optional[str] = Field(None, max_length=50)
    formulation_type: Optional[str] = Field(None, max_length=50)
    dosage_qty: Optional[str] = Field(None, max_length=50)
    dosage_unit: Optional[str] = Field(None, max_length=50)
    application_method: Optional[str] = Field(None, max_length=100)

    general_information: Optional[str] = None
    instructions: Optional[str] = None


class PracticeOut(BaseModel):
    id: str
    crop_cosh_id: str
    category_id: str
    display_order: int
    l0: Optional[str]
    l1: Optional[str]
    l2: Optional[str]
    common_name_of_input: Optional[str]
    ai_concentration: Optional[str]
    formulation_type: Optional[str]
    dosage_qty: Optional[str]
    dosage_unit: Optional[str]
    application_method: Optional[str]
    general_information: Optional[str]
    instructions: Optional[str]
    created_by: Optional[str]
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True
