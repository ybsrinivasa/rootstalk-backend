"""Crop Story — Phase 1 ORM.

SA Portal → Package Library → Practices → Crop page → "Generate Crop
Story" produces a Claude-written .docx PoP for that crop.

Two tables, both SA/CM-authored:

- `CcaCriticalProblem` — the curated list of "problems that are certain
  + significant enough to address preventively in the CCA for this
  crop." Fed into the Claude prompt so the AI knows which problems to
  weave preventive practices around. Independent of the per-client CHA
  library (which lives in advisory/models.py).

- `CropStoryVersion` — one row per .docx generation, append-only.
  1-based version per crop (`UNIQUE(crop_cosh_id, version)`). A new
  generation cannot start while any prior row for the same crop is in
  status PENDING or GENERATING — partial index enforces fast lookup.

Lifecycle for `CropStoryVersion.status`:
    PENDING   — row inserted by the endpoint, Celery task enqueued
    GENERATING — task picked up, started_at stamped
    READY     — .docx uploaded to S3, s3_url populated
    FAILED    — error_message populated; farmer can retry via a new
                generate call which writes a fresh row (never retries
                the failed row).
"""
from __future__ import annotations

import enum
import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def _new_uuid() -> str:
    return str(uuid.uuid4())


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class CropStoryStatus(str, enum.Enum):
    """Stored as plain string in the DB (not a PG enum) so we can
    extend without an ALTER TYPE. Values are the authoritative source
    — don't reorder; readers compare by string."""
    PENDING = "PENDING"
    GENERATING = "GENERATING"
    READY = "READY"
    FAILED = "FAILED"


class CcaCriticalProblem(Base):
    __tablename__ = "sa_crop_cca_critical_problems"
    __table_args__ = (
        Index("ix_sa_crop_ccacp_crop", "crop_cosh_id", "display_order"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=_new_uuid,
    )
    crop_cosh_id: Mapped[str] = mapped_column(String(36), nullable=False)
    problem_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Free-text optional hints — the AI uses these to decide WHEN in
    # the stage sequence to place a preventive practice. Loose format
    # (e.g. "Vegetative", "20-35 DAS", "Pre-flowering") so curators
    # aren't forced into a stage taxonomy.
    stage_hint: Mapped[Optional[str]] = mapped_column(
        String(100), nullable=True,
    )
    severity_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    display_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0",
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


class CropStoryVersion(Base):
    __tablename__ = "crop_story_versions"
    __table_args__ = (
        UniqueConstraint(
            "crop_cosh_id", "version", name="uq_crop_story_crop_version",
        ),
        Index("ix_crop_story_crop_version", "crop_cosh_id", "version"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=_new_uuid,
    )
    crop_cosh_id: Mapped[str] = mapped_column(String(36), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)

    generated_by_user_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    model_version: Mapped[str] = mapped_column(String(50), nullable=False)
    prompt_version: Mapped[str] = mapped_column(
        String(20), nullable=False, default="v1", server_default="v1",
    )
    # sha256 hex of the serialised input payload (library snapshot +
    # label claim + critical problems). Lets the UI tell curators
    # "library has changed since this version — regenerate?".
    library_snapshot_hash: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True,
    )
    s3_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    s3_key: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    input_token_count: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True,
    )
    output_token_count: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True,
    )
    celery_task_id: Mapped[Optional[str]] = mapped_column(
        String(100), nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False,
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
