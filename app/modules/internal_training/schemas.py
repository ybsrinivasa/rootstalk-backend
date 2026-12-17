"""Internal Training — Pydantic request + response schemas."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.modules.internal_training.models import (
    TrainingSessionStatus, VALID_TRAINING_ROLES,
)


# ── Request: create session ────────────────────────────────────────────

class TrainingSessionCreate(BaseModel):
    """CA creates a session (DRAFT). ends_at is clamped to ≤3 days from
    starts_at at the schema level; the DB CHECK is the second line of
    defence."""
    name: str = Field(..., min_length=1, max_length=255)
    crop_cosh_id: str | None = Field(None, max_length=36)
    starts_at: datetime
    ends_at: datetime
    notes: str | None = None

    @model_validator(mode="after")
    def _check_duration(self) -> "TrainingSessionCreate":
        if self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at")
        if self.ends_at - self.starts_at > timedelta(days=3):
            raise ValueError(
                "Training session duration cannot exceed 3 days "
                "(hard cap per spec)."
            )
        return self


class TrainingSessionPatch(BaseModel):
    """CA edits a DRAFT session. Non-DRAFT edits return 409 at the
    handler layer."""
    name: str | None = Field(None, min_length=1, max_length=255)
    crop_cosh_id: str | None = Field(None, max_length=36)
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    notes: str | None = None


# ── Response: session summary + detail ─────────────────────────────────

class TrainingStudentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: str
    name: str
    phone: str | None = None  # populated by handler from User.phone
    assigned_roles: list[str]
    is_existing_user: bool
    joined_at: datetime
    # 2026-12-17 — Trainee location. Required at add-time (CA sets it
    # so the PWA advisory / cluster lookup works from the first tap).
    # Stored on users.state_cosh_id / users.district_cosh_id — same
    # columns a real farmer uses. Names are resolved by the session
    # detail handler via resolve_names_by_cosh_id.
    state_cosh_id: str | None = None
    district_cosh_id: str | None = None
    state_name: str | None = None
    district_name: str | None = None


class TrainingSessionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    real_client_id: str
    workspace_client_id: str | None
    name: str
    crop_cosh_id: str | None
    starts_at: datetime
    ends_at: datetime
    status: str  # DRAFT / ACTIVE / ENDED
    created_by_user_id: str
    created_at: datetime
    notes: str | None
    student_count: int = 0


class TrainingSessionDetail(TrainingSessionOut):
    students: list[TrainingStudentOut] = []


# ── Request: add trainee ───────────────────────────────────────────────

class TrainingStudentCreate(BaseModel):
    """Add a trainee to a session. `phone` is optional — if omitted,
    the handler auto-generates a +913XXXXXXXXX spare-range phone. If
    provided + matches an existing user, that user is linked with
    `is_existing_user=true` (facilitator-as-trainee case).

    `state_cosh_id` + `district_cosh_id` are REQUIRED — CA sets the
    trainee's location at add-time so PWA advisory works out of the
    box (no profile-setup detour on the trainee's device)."""
    name: str = Field(..., min_length=1, max_length=255)
    phone: str | None = Field(None, min_length=10, max_length=15)
    assigned_roles: list[str] = Field(default_factory=list)
    state_cosh_id: str = Field(..., min_length=1, max_length=100)
    district_cosh_id: str = Field(..., min_length=1, max_length=100)

    @field_validator("assigned_roles")
    @classmethod
    def _check_roles(cls, v: list[str]) -> list[str]:
        dedup = list(dict.fromkeys(v))  # preserve order, drop dupes
        bad = [r for r in dedup if r not in VALID_TRAINING_ROLES]
        if bad:
            raise ValueError(
                f"Invalid training role(s): {bad}. "
                f"Allowed: {sorted(VALID_TRAINING_ROLES)}. "
                f"(FARMER is implicit — never specify it.)"
            )
        return dedup


class TrainingStudentPatch(BaseModel):
    """CA edits trainee name or roles. User swap not permitted."""
    name: str | None = Field(None, min_length=1, max_length=255)
    assigned_roles: list[str] | None = None

    @field_validator("assigned_roles")
    @classmethod
    def _check_roles(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        dedup = list(dict.fromkeys(v))
        bad = [r for r in dedup if r not in VALID_TRAINING_ROLES]
        if bad:
            raise ValueError(
                f"Invalid training role(s): {bad}. "
                f"Allowed: {sorted(VALID_TRAINING_ROLES)}."
            )
        return dedup


# ── Request: SA Client toggle ──────────────────────────────────────────

class InternalTrainingEnablePatch(BaseModel):
    """SA flips the feature on/off for a real Client."""
    internal_training_enabled: bool


# ── Request: trainee-facilitator push-assign ───────────────────────────

class TrainingPushAssignIn(BaseModel):
    """Trainee-facilitator push-assigns a published package to a
    trainee-farmer in the same session. Free subscription (no Razorpay)."""
    trainee_user_id: str = Field(..., min_length=10, max_length=36)
    package_id: str = Field(..., min_length=10, max_length=36)


class TrainingPushAssignOut(BaseModel):
    """Compact response after a successful push-assign."""
    model_config = ConfigDict(from_attributes=True)

    subscription_id: str
    farmer_user_id: str
    package_id: str
    status: str
    client_id: str


# ── Response: SA cross-client oversight row ────────────────────────────

class TrainingSessionSAOut(BaseModel):
    """One row on the SA Portal cross-client oversight page."""
    model_config = ConfigDict(from_attributes=True)

    id: str
    real_client_id: str
    real_client_name: str
    name: str
    status: str
    starts_at: datetime
    ends_at: datetime
    student_count: int
    created_by_user_id: str
