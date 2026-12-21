"""Crop Story — Pydantic schemas (Phase 1)."""
from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel


# ── CCA-Critical Problems CRUD ────────────────────────────────────────

class CcaCriticalProblemIn(BaseModel):
    problem_name: str
    stage_hint: Optional[str] = None
    severity_note: Optional[str] = None


class CcaCriticalProblemOut(BaseModel):
    id: str
    crop_cosh_id: str
    problem_name: str
    stage_hint: Optional[str] = None
    severity_note: Optional[str] = None
    display_order: int
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


# ── Crop Story versions ───────────────────────────────────────────────

# Model picker — the UI validates against these two values.
CropStoryModel = Literal["claude-sonnet-4-6", "claude-opus-4-7"]


class CropStoryGenerateIn(BaseModel):
    model: CropStoryModel = "claude-sonnet-4-6"


class CropStoryGenerateOut(BaseModel):
    """202 Accepted response. Frontend uses `active` to show the
    blocking spinner + poll the versions endpoint for completion."""
    version_id: str
    version: int
    celery_task_id: Optional[str] = None


class CropStoryVersionOut(BaseModel):
    id: str
    crop_cosh_id: str
    version: int
    status: str  # PENDING | GENERATING | READY | FAILED
    generated_by_user_id: Optional[str] = None
    generated_by_name: Optional[str] = None
    model_version: str
    prompt_version: str
    library_snapshot_hash: Optional[str] = None
    is_library_current: Optional[bool] = None  # computed server-side
    s3_url: Optional[str] = None
    error_message: Optional[str] = None
    input_token_count: Optional[int] = None
    output_token_count: Optional[int] = None
    created_at: datetime
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None


class CropStoryActiveOut(BaseModel):
    """Lightweight check — the UI polls this to know whether to show
    the "Generation in progress" spinner + disable the button."""
    active: bool
    version_id: Optional[str] = None
    status: Optional[str] = None
    started_at: Optional[datetime] = None
