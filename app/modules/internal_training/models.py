"""Internal Training — SQLAlchemy models.

Spec: `~/Desktop/internal_training_spec_v0.3_2026-12-16.md` + alembic
migration `i8f3b1d64j0z_internal_training`.

Two tables:
- TrainingSession — bounded time envelope (≤3 days), one per training
  event. On START, a workspace Client is created; on END (manual or
  auto-close sweep), the workspace Client is deleted and the session
  row is preserved for audit.
- TrainingStudent — link between User and TrainingSession with
  session-scoped role assignments (assigned_roles text[]). FARMER role
  is ALWAYS implicit — never in assigned_roles.

Data isolation: enforced via Client-level workspace tagging; see the
migration's `v_real_clients` view extension. No per-row session_id
stamp anywhere.
"""
from __future__ import annotations

import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    ARRAY, Boolean, CheckConstraint, DateTime,
    ForeignKey, String, Text, UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_uuid() -> str:
    return str(uuid.uuid4())


class TrainingSessionStatus(str, enum.Enum):
    """Lifecycle: DRAFT → ACTIVE → ENDED. ENDED is terminal; sessions
    cannot be re-opened (confirmed with YB 2026-12-16)."""
    DRAFT = "DRAFT"
    ACTIVE = "ACTIVE"
    ENDED = "ENDED"


# Session-scoped role values stored in TrainingStudent.assigned_roles.
# FARMER is implicit — not stored. Kept as plain strings (text[] in DB)
# so handlers can validate without a round-trip to SQLAlchemy's enum
# machinery; the valid set is small and stable.
TRAINING_ROLE_FACILITATOR = "FACILITATOR"
TRAINING_ROLE_DEALER = "DEALER"
TRAINING_ROLE_FARM_PUNDIT = "FARM_PUNDIT"
VALID_TRAINING_ROLES: frozenset[str] = frozenset({
    TRAINING_ROLE_FACILITATOR,
    TRAINING_ROLE_DEALER,
    TRAINING_ROLE_FARM_PUNDIT,
})


class TrainingSession(Base):
    """One per training event. Lives under a real Client and spawns a
    workspace Client at START. Status shape invariants are enforced at
    the DB via CHECK constraints (see migration)."""
    __tablename__ = "training_sessions"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_uuid,
    )
    # The real Client this training is for. RESTRICT: can't delete a
    # real Client while it has any training sessions (would lose audit
    # history). Real-client deletion is rare and goes through SA.
    real_client_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("clients.id", ondelete="RESTRICT"),
        nullable=False,
    )
    # Set at START (ACTIVE), NULLed again when the sweep deletes the
    # workspace Client. SET NULL on FK: deleting the workspace Client
    # doesn't break the audit row.
    workspace_client_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("clients.id", ondelete="SET NULL"),
        nullable=True,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    crop_cosh_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True,
    )
    starts_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
    )
    ends_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
    )
    status: Mapped[TrainingSessionStatus] = mapped_column(
        # Use a String column to match the migration (DB enum values
        # are 'DRAFT'/'ACTIVE'/'ENDED'); SQLAlchemy SAEnum here would
        # try to create a PG enum type we didn't migrate.
        String(20), nullable=False, default=TrainingSessionStatus.DRAFT.value,
    )
    created_by_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False,
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    students: Mapped[list["TrainingStudent"]] = relationship(
        "TrainingStudent",
        back_populates="session",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('DRAFT', 'ACTIVE', 'ENDED')",
            name="chk_training_session_status",
        ),
        CheckConstraint(
            "ends_at <= starts_at + interval '3 days'",
            name="chk_training_session_max_3_days",
        ),
        CheckConstraint(
            "(status = 'DRAFT' AND workspace_client_id IS NULL) "
            "OR status IN ('ACTIVE', 'ENDED')",
            name="chk_training_session_status_shape",
        ),
        CheckConstraint(
            "starts_at < ends_at",
            name="chk_training_session_starts_before_ends",
        ),
    )


class TrainingStudent(Base):
    """One per trainee per session. Same user can be in multiple
    sessions over time (confirmed with YB 2026-12-16) — the unique
    constraint is on (session_id, user_id) not on user_id alone."""
    __tablename__ = "training_students"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_uuid,
    )
    training_session_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("training_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    # Trainee display name. Required per YB — the CA uses it to track
    # attendance during in-person training (phone-only is not enough).
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Postgres text array. Subset of VALID_TRAINING_ROLES. Empty array
    # means the trainee is a pure farmer (FARMER is always implicit;
    # never stored here).
    assigned_roles: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default="{}",
    )
    # True when the user existed BEFORE being added to this session
    # (facilitator-as-trainee case). The auto-close sweep uses this to
    # decide whether to deactivate the user — only +913xxx trainees
    # (is_existing_user=false) get deactivated at session end.
    is_existing_user: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false",
    )
    joined_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False,
    )

    session: Mapped["TrainingSession"] = relationship(
        "TrainingSession", back_populates="students",
    )

    __table_args__ = (
        UniqueConstraint(
            "training_session_id", "user_id",
            name="uq_training_students_session_user",
        ),
    )
