import uuid
import enum
from datetime import datetime, timezone
from decimal import Decimal
from sqlalchemy import (
    String, Text, Boolean, DateTime, ForeignKey,
    Enum as SAEnum, DECIMAL, UniqueConstraint, Integer
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.database import Base


def utcnow():
    return datetime.now(timezone.utc)


def new_uuid():
    return str(uuid.uuid4())


# ── Enums ──────────────────────────────────────────────────────────────────────

class RoleType(str, enum.Enum):
    FARMER = "FARMER"
    DEALER = "DEALER"
    FACILITATOR = "FACILITATOR"
    FARM_PUNDIT = "FARM_PUNDIT"
    CONTENT_MANAGER = "CONTENT_MANAGER"
    RELATIONSHIP_MANAGER = "RELATIONSHIP_MANAGER"
    BUSINESS_MANAGER = "BUSINESS_MANAGER"
    # 2026-09-01 — Coaching Sandbox role. Grants ability to create
    # CoachingSessions in the SA portal. Non-exclusive with any other
    # role. SA is implicit coach (no explicit grant needed); every
    # other user needs SA to grant this role.
    COACH = "COACH"


class StatusEnum(str, enum.Enum):
    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"


# ── Tables ─────────────────────────────────────────────────────────────────────

class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    phone: Mapped[str] = mapped_column(String(15), unique=True, nullable=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=True)
    name: Mapped[str] = mapped_column(String(255), nullable=True)
    password_hash: Mapped[str] = mapped_column(Text, nullable=True)
    photo_url: Mapped[str] = mapped_column(Text, nullable=True)
    # Author bio (Batch D, 2026-05-18). Captured at User-Management
    # time for Subject Experts; surfaced on the farmer PWA alongside
    # the author's name on advisory practice cards. Was previously
    # per-PackageAuthor; moved here because the same SE on multiple
    # packages always has the same designation + profile.
    designation: Mapped[str] = mapped_column(String(255), nullable=True)
    professional_profile: Mapped[str] = mapped_column(Text, nullable=True)
    language_code: Mapped[str] = mapped_column(String(10), default="en")
    gps_lat: Mapped[Decimal] = mapped_column(DECIMAL(10, 7), nullable=True)
    gps_lng: Mapped[Decimal] = mapped_column(DECIMAL(10, 7), nullable=True)
    address_line: Mapped[str] = mapped_column(Text, nullable=True)
    locality: Mapped[str] = mapped_column(String(255), nullable=True)
    town: Mapped[str] = mapped_column(String(255), nullable=True)
    pin_code: Mapped[str] = mapped_column(String(10), nullable=True)
    state_cosh_id: Mapped[str] = mapped_column(String(100), nullable=True)
    district_cosh_id: Mapped[str] = mapped_column(String(100), nullable=True)
    sub_district_cosh_id: Mapped[str] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    # Session management — JWT jti is compared against this for single-device enforcement
    current_session_id: Mapped[str] = mapped_column(String(36), nullable=True)
    # 30-day grace deletion — set on confirm-delete, anonymised by daily Celery task
    deleted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    # FCM push-notification token. Updated by the PWA via
    # POST /platform/fcm-token when the device registers.
    # Single-device for V1; multi-device support deferred to V2.
    fcm_token: Mapped[str] = mapped_column(Text, nullable=True)
    # Set when the user confirms the facilitator declaration on
    # /facilitator/profile. Drives the PWA gate: /facilitator/home
    # refuses to load until this is non-null. Self-claiming the
    # FACILITATOR UserRole (via /auth/me/claim-role) grants access to
    # /facilitator/profile but not /facilitator/home — completing
    # the declaration is the second, intentional step.
    facilitator_declared_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    # Set once, in the OTP verify-and-login flow, the first time
    # this user proves ownership of their phone. Never cleared by
    # logout. Distinguishes PWA-self-registered users from rows
    # created by other flows (e.g. dealer's ledger manual entry).
    self_registered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    # Farmer-controlled: when True, dealers viewing this farmer's
    # ledger see anonymised "Purchased From Another Dealer" rows
    # (brand + manufacturer + qty only). Default False — farmer
    # must opt in via their PWA profile. Read by the ledger detail
    # endpoint; toggled via PUT /auth/me/profile.
    share_cross_dealer_purchases: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default="false",
    )

    roles: Mapped[list["UserRole"]] = relationship("UserRole", back_populates="user")


class UserRole(Base):
    __tablename__ = "user_roles"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    role_type: Mapped[RoleType] = mapped_column(SAEnum(RoleType), nullable=False)
    status: Mapped[StatusEnum] = mapped_column(SAEnum(StatusEnum), default=StatusEnum.ACTIVE)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped["User"] = relationship("User", back_populates="roles")

    __table_args__ = (UniqueConstraint("user_id", "role_type"),)


class Session(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    token_hash: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PlatformSetting(Base):
    """SA-controlled global configuration.

    2026-12-19 — Introduced for the two-tier subscription pricing roll-
    out: `base_subscription_fee_paise` is the SA-set floor applied to
    every farmer self-subscription across every client. CA-level
    per-crop markup (client_crop_pricing table) stacks on top.

    Singleton table: enforced by a BOOLEAN CHECK on id='singleton' (one
    row ever). Keeps the SA Portal UX trivial — no row picker, just
    "edit the one setting."

    Snapshotting rule (same as Client.subscription_fee_paise today):
    changes here affect NEW subs only. Existing subs carry the value
    frozen at their own create time on
    `subscriptions.base_subscription_fee_paise`.
    """
    __tablename__ = "platform_settings"

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    base_subscription_fee_paise: Mapped[int] = mapped_column(
        Integer, nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow,
    )
    updated_by_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )


class PlatformSettingHistory(Base):
    """Audit trail for every PlatformSetting change. Written on every
    PATCH so finance / support can reconstruct "what was the base price
    on 2027-03-15?" if a farmer disputes an amount. Append-only."""
    __tablename__ = "platform_settings_history"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    base_subscription_fee_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False,
    )
    changed_by_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )


class EnabledLanguage(Base):
    __tablename__ = "enabled_languages"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    language_code: Mapped[str] = mapped_column(String(10), unique=True, nullable=False)
    language_name_en: Mapped[str] = mapped_column(String(100), nullable=False)
    language_name_native: Mapped[str] = mapped_column(String(100), nullable=False)
    script_direction: Mapped[str] = mapped_column(String(3), default="LTR")
    status: Mapped[StatusEnum] = mapped_column(SAEnum(StatusEnum), default=StatusEnum.INACTIVE)
    enabled_by: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=True)
    enabled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
