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
