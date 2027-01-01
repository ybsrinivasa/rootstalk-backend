import uuid
import enum
from datetime import datetime, timezone
from typing import Optional
from sqlalchemy import (
    String, Text, Boolean, DateTime, ForeignKey, Index, Integer,
    Enum as SAEnum, JSON, UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.database import Base
from app.modules.platform.models import StatusEnum


def utcnow():
    return datetime.now(timezone.utc)


def new_uuid():
    return str(uuid.uuid4())


# ── Enums ──────────────────────────────────────────────────────────────────────

class ClientStatus(str, enum.Enum):
    PENDING_REVIEW = "PENDING_REVIEW"
    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"
    REJECTED = "REJECTED"


class ClientUserRole(str, enum.Enum):
    CA = "CA"
    SUBJECT_EXPERT = "SUBJECT_EXPERT"
    FIELD_MANAGER = "FIELD_MANAGER"
    # Legacy role kept for the SAEnum value list compatibility while
    # the Batch X migration backfills existing rows. New users can
    # no longer be created with this role; the equivalent permission
    # is now granted via ClientUserPrivilege(SEED_DATA) layered on
    # top of SUBJECT_EXPERT. Remove the value in a future batch once
    # we confirm zero usage across all environments.
    SEED_DATA_MANAGER = "SEED_DATA_MANAGER"
    REPORT_USER = "REPORT_USER"
    CLIENT_RM = "CLIENT_RM"
    PRODUCT_MANAGER = "PRODUCT_MANAGER"


class CMRights(str, enum.Enum):
    EDIT = "EDIT"
    VIEW = "VIEW"


class CMPrivilege(str, enum.Enum):
    CROP_HEALTH_CROPS = "CROP_HEALTH_CROPS"
    BRAND_HANDLING = "BRAND_HANDLING"
    VOLUME_CALCULATIONS = "VOLUME_CALCULATIONS"


class ClientUserPrivilege(str, enum.Enum):
    """Batch X (2026-05-19) — per-client single-holder privilege
    held by a Subject Expert. Mirrors the CM-side `CMPrivilege` shape
    but scoped to a single client (so each Seed Company can have its
    own SE holding the Seed Data privilege).

    Initial enum has just `SEED_DATA` — the SE who can manage Seed
    Varieties + CCA Packages for the company. Layered on top of the
    SUBJECT_EXPERT role: the privilege holder is always an SE first.
    """
    SEED_DATA = "SEED_DATA"


class PaymentModel(str, enum.Enum):
    """Per spec §11.1 — client-level subscription configuration.

    COMPANY_PAYS: farmers cannot self-subscribe; only Promoters assign
                  packages on behalf of the company. Pool required.

    FARMER_PAYS:  farmers can self-subscribe (paying directly), AND
                  the company can additionally assign via Promoters.
                  Pool required for the company-assignment side.

    The label "Farmer Pays" refers to availability of farmer self-
    subscription, not an exclusive model — under FARMER_PAYS the
    company still retains the option to assign via Promoters.
    """
    COMPANY_PAYS = "COMPANY_PAYS"
    FARMER_PAYS = "FARMER_PAYS"


# ── Tables ─────────────────────────────────────────────────────────────────────

class Client(Base):
    __tablename__ = "clients"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    full_name: Mapped[str] = mapped_column(String(500), nullable=False)
    short_name: Mapped[str] = mapped_column(String(12), unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), nullable=True)
    tagline: Mapped[str] = mapped_column(String(500), nullable=True)
    logo_url: Mapped[str] = mapped_column(Text, nullable=True)
    primary_colour: Mapped[str] = mapped_column(String(7), nullable=True)
    secondary_colour: Mapped[str] = mapped_column(String(7), nullable=True)
    gst_number: Mapped[str] = mapped_column(String(15), unique=True, nullable=True)
    pan_number: Mapped[str] = mapped_column(String(10), unique=True, nullable=True)
    hq_address: Mapped[str] = mapped_column(Text, nullable=True)
    website: Mapped[str] = mapped_column(Text, nullable=True)
    social_links: Mapped[dict] = mapped_column(JSON, nullable=True)
    support_phone: Mapped[str] = mapped_column(String(20), nullable=True)
    office_phone: Mapped[str] = mapped_column(String(20), nullable=True)
    is_manufacturer: Mapped[bool] = mapped_column(Boolean, default=False)
    # Phase 5 Phase 2 Chunk F (2026-12-09) — CA-settable per-client
    # toggle: when ON, Recommended-Brand auto-attach writes
    # `Practice.is_brand_locked=True` (farmer pinned); when OFF,
    # Recommended attach writes the Elements but leaves the practice
    # unlocked (farmer can browse alternatives via Brands picker).
    # Non-retroactive — flipping doesn't touch existing practices;
    # only affects future attaches. Own Brands ignore this toggle —
    # they always lock.
    lock_recommended_brands: Mapped[bool] = mapped_column(Boolean, default=False)
    payment_model: Mapped[PaymentModel] = mapped_column(
        SAEnum(PaymentModel), nullable=False,
    )
    # 2026-07-04 — SA-only "hide from farmer discovery" flag. When True,
    # the Client is excluded from `/farmer/discover/crops-and-companies`
    # (the Crops & Companies drawer surface). Enforced allowed only for
    # COMPANY_PAYS clients — FARMER_PAYS clients need to be discoverable
    # by definition. Used to hide internal/testing/demo clients (e.g.,
    # Testorg on prod) that were created for staff use but must not
    # appear on a farmer's district-scoped discovery list.
    hidden_from_discovery: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False,
    )
    # 2026-09-16 — Advisory-Only Mode v1. When True, farmers subscribed
    # to this client see recommended input details up front (no brand-
    # lock), get a Brands button per fertiliser/pesticide + a
    # Recommended Seed Varieties tile, and cannot place in-app orders.
    # Snapshot on Subscription at create so flipping this later doesn't
    # disturb existing subs. See docs/AdvisoryOnly_v1_scoping.md.
    advisory_only_mode: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False,
    )
    # Optional add-on to advisory_only_mode. When both True, farmer's
    # crop dashboard also shows a "Nearby Dealers" tile — read-only
    # list of 5 nearest onboarded dealers (Call + Map, no Orders).
    # Meaningful only when advisory_only_mode is True; SA-portal UI
    # greys this out otherwise.
    dealer_list_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False,
    )
    # Per-unit subscription fee override in paise. NULL → existing
    # bulk-discount pricing logic applies (traditional clients).
    # Non-null → flat `qty × subscription_fee_paise` on both
    # FARMER_PAYS and COMPANY_PAYS pool top-up flows; bulk-discount
    # table skipped. SA-portal defaults this to 9900 (₹99) when the
    # Advisory-only checkbox is ticked, but the SA can override per
    # client. Snapshot on Subscription at create.
    subscription_fee_paise: Mapped[int] = mapped_column(
        Integer, nullable=True,
    )
    # 2027-01-01 — SA-set per-client override of the GLOBAL two-tier base
    # fee (platform_settings.base_subscription_fee_paise). NULL → inherit
    # global base (default case; applies to most clients). Non-null →
    # replace base at subscription-create time for this client's subs
    # (both SELF and ASSIGNED). CA markup (client_crop_pricing) still
    # layers on top of the resolved base. Intended for test/demo orgs,
    # strategic/discount partners, NGO tie-ups. See
    # app/services/self_subscribe_pricing.py::resolve_self_subscribe_price.
    # Distinct from `subscription_fee_paise` above which is the
    # Advisory-Only-Mode per-unit flat fee (parallel concept, separate
    # code path).
    base_subscription_fee_paise_override: Mapped[int] = mapped_column(
        Integer, nullable=True,
    )
    # v1.13 (2026-09-18) — Advisory-Only Mode INPUT alerts fire N days
    # BEFORE the practice's authored window opens, so a farmer buying
    # inputs offline has travel/shop-hours lead time. NULL → code
    # default 2; explicit 0 → no pre-alert (fire on window-open day
    # only, matching Regular Mode). Meaningful only when
    # advisory_only_mode is True; the alerts engine ignores this
    # column for non-advisory-only subs. Snapshot on Subscription at
    # create so flipping the client-level value later doesn't shift
    # existing subs' alert cadence.
    input_alert_lead_days: Mapped[int] = mapped_column(
        Integer, nullable=True,
    )
    # 2026-11-20 — Per-client query-expiry SLA override. NULL means
    # fall back to the global default QUERY_EXPIRE_DAYS=2. Bounded
    # 1..14 at the API layer. Set via PUT /client/{cid}/settings/query-
    # expiry (CA / CM-EDIT / SA gated). Only affects NEW queries
    # created after the change — existing in-flight queries keep the
    # `expires_at` stamped at create time (no retroactive timer
    # changes, no surprise re-opening of expired queries). See
    # app/modules/farmpundit/router.py::_compute_query_expiry.
    query_expire_days: Mapped[int] = mapped_column(
        Integer, nullable=True,
    )
    # v2 (2026-09-22) — Checkbox 3 "Enable in-app ordering". When True
    # AND advisory_only_mode=True, farmers on this client get the Order
    # button + Orders tile back (Regular Mode-style order flow) while
    # retaining the show-inputs-upfront advisory-only experience.
    # Alerts and QR product-auth also switch to Regular Mode behaviour
    # for these subs. NULL / False on non-advisory-only clients is a
    # no-op (Regular flows always pass through). Snapshot on
    # Subscription at create so client-level flips don't shift existing
    # subs' order eligibility. See
    # project_rootstalk_advisory_only_v2_checkbox3_scoping.md.
    in_app_orders_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=True,
    )
    # 2026-07-24 — Training Sandbox. When True, this Client is a
    # shadow training child of `parent_client_id` — created by the CA
    # via POST /client/{cid}/training/start. 2026-11-16 — Session no
    # longer has an auto-close timer; the CA closes the session
    # explicitly via /training/end (hard cascade). Individual training
    # crops auto-remove 12d after the farmer accepts (see
    # Subscription.auto_remove_at + app/tasks/training_expiry.py).
    # Everything under a training client (Subscriptions, Orders,
    # Queries, PromoterAssignments) inherits the training marker via
    # `client_id` — no per-entity flag needed.
    is_training: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False,
    )
    parent_client_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("clients.id", ondelete="RESTRICT"),
        nullable=True,
    )
    training_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    # Optional session-scoped role assignments — only meaningful when
    # is_training=True. Cleared implicitly when the training-child row
    # is cascade-deleted on session end.
    training_expert_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    training_dealer_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    # 2026-09-01 — Coaching Sandbox v1. When True, this Client is an
    # isolated coaching workspace owned by a single student in a
    # CoachingSession. `parent_client_id` points at the session's
    # reference client (the real org the student is being groomed to
    # join); `parent_session_id` points at the session. Real-farmer /
    # real-CA read paths must filter `is_coaching = false` (or query
    # v_real_clients, which excludes both training + coaching). See
    # alembic e7b1c4a09d52_coaching_sandbox and
    # project_rootstalk_coaching_sandbox_2026_09_01.md.
    is_coaching: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False,
    )
    # 2026-10-15 — Soil Nutrient Management module (Decisions A-P in
    # project_soil_nutrient_module_design.md). When True, this Client's
    # CA/SE/CM see the module's authoring surfaces: Portal → Products,
    # Portal → Normal Ranges, Package → Override Normal Range tab, and
    # (future) the Mock facility. SA toggles this flag in the SA Portal.
    # Enforcement: cannot be enabled on is_coaching=True or
    # is_training=True Clients (coaching/training sandboxes don't carry
    # live nutrition personalisation). SA-portal UI greys the checkbox
    # out for sandbox clients.
    soil_nutrient_module_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False,
    )
    # 2026-10-15 — Soil Testing Lab capability (Decision K). When True,
    # this Client runs its own soil testing lab (typically a vertically-
    # integrated fertilizer manufacturer with a lab arm). Unlocks the
    # LAB_TECHNICIAN role within the Client's user hierarchy and the
    # lab-portal screens for same-Client farmer-subscription data
    # entry. Independent labs (no Client relationship) use the farmer-
    # captured-image path (Decisions I/J) instead. Flag is toggle-able
    # post-onboarding — a Client may acquire or divest a lab mid-tenure.
    # Enforcement: cannot be enabled on is_coaching=True Clients.
    has_soil_testing_lab: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False,
    )
    parent_session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("coaching_sessions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    # 2026-12-16 — Internal Training (spec v0.3). Two independent fields:
    # `internal_training_enabled` is the SA-toggled feature flag on a REAL
    # Client (gates whether the active CA can create training sessions).
    # `is_internal_training` identifies a per-session workspace Client
    # created at session start; `parent_training_session_id` points at the
    # owning TrainingSession. Workspace Clients are hidden from
    # v_real_clients so every real-client read path auto-isolates. See
    # alembic i8f3b1d64j0z_internal_training.
    internal_training_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False,
    )
    is_internal_training: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False,
    )
    parent_training_session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("training_sessions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    # 2026-07-05 — QR Product Authentication: the Cosh
    # `input_manufacturers` cosh_id this client corresponds to. Set
    # by the SA at approval or via the edit modal — deterministic
    # link, no fuzzy string matching. Only meaningful when
    # is_manufacturer=True (backend guard refuses otherwise).
    # Powers `/client/{id}/qr/portfolio/candidates`: walks the
    # `tradename_manufacturer` Cosh Connect to list this
    # manufacturer's brands for the CA's Brand Portfolio picker.
    # Seed varieties come from RootsTalk, not Cosh, so this field
    # is orthogonal to seed-flavour clients.
    cosh_manufacturer_id: Mapped[str] = mapped_column(
        String(200), nullable=True,
    )
    status: Mapped[ClientStatus] = mapped_column(SAEnum(ClientStatus), default=ClientStatus.PENDING_REVIEW)
    onboarding_link_token: Mapped[str] = mapped_column(Text, nullable=True)
    onboarding_link_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    rejection_reason: Mapped[str] = mapped_column(Text, nullable=True)
    # SA-side fields
    ca_name: Mapped[str] = mapped_column(String(255), nullable=False)
    ca_phone: Mapped[str] = mapped_column(String(15), nullable=False)
    ca_email: Mapped[str] = mapped_column(String(255), nullable=False)
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    organisation_types: Mapped[list["ClientOrganisationType"]] = relationship("ClientOrganisationType", back_populates="client")
    client_users: Mapped[list["ClientUser"]] = relationship("ClientUser", back_populates="client")
    locations: Mapped[list["ClientLocation"]] = relationship("ClientLocation", back_populates="client")
    crops: Mapped[list["ClientCrop"]] = relationship("ClientCrop", back_populates="client")


class ClientOrganisationType(Base):
    __tablename__ = "client_organisation_types"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    client_id: Mapped[str] = mapped_column(String(36), ForeignKey("clients.id"), nullable=False)
    org_type_cosh_id: Mapped[str] = mapped_column(String(100), nullable=False)

    client: Mapped["Client"] = relationship("Client", back_populates="organisation_types")


class ClientCoshManufacturer(Base):
    """2026-10-17 — Client's linked Cosh Manufacturers (M:N) for the Soil
    Nutrient module per Decision U.

    A Client can be identified with multiple Cosh Manufacturers (e.g., a
    group operating multiple brand entities under different Cosh
    manufacturer rows). This drives the Soil Nutrient module's product
    picker — the Client Portal product selector filters Cosh fertilizer
    products to those made by the Client's linked Manufacturers.

    Independent of `clients.cosh_manufacturer_id` (single value, added
    2026-07-05 for QR Product Authentication). The QR flow stays on the
    single column; the Soil Nutrient module uses this M:N table. The
    two can coexist indefinitely; a backfill at migration time populates
    this table with each Client's existing single-column value so
    nothing breaks.
    """
    __tablename__ = "client_cosh_manufacturers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    client_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("clients.id", ondelete="CASCADE"),
        nullable=False,
    )
    cosh_manufacturer_id: Mapped[str] = mapped_column(
        String(200), nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False,
    )
    created_by: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    __table_args__ = (
        UniqueConstraint(
            "client_id", "cosh_manufacturer_id",
            name="uq_client_cosh_manufacturer",
        ),
    )


class ClientBrandImage(Base):
    """Phase 5 Chunk C (2026-12-09) — per-client brand image library.

    One image per (client, brand_cosh_id). Uploaded by CA / SE through
    the Brand List → My Brands table. Used as the render-time fallback
    when a Practice carries a BRAND_NAME element but no per-practice
    `brand_image_url` override.

    Priority stack in `_cluster_payload_for_sub`:
      1. Practice.brand_image_url    (per-practice override, Nov-26)
      2. ClientBrandImage.image_url  (library default, Phase 5)
      3. NULL                        (no image rendered)

    DELETE of the row clears the fallback. S3 object is NOT removed —
    historic locked snapshots may still reference it (same convention
    as the Nov-26 Practice-level DELETE).
    """
    __tablename__ = "client_brand_images"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    client_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("clients.id", ondelete="CASCADE"),
        nullable=False,
    )
    brand_cosh_id: Mapped[str] = mapped_column(
        String(200), nullable=False,
    )
    image_url: Mapped[str] = mapped_column(Text, nullable=False)
    uploaded_by: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    uploaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False,
    )

    __table_args__ = (
        UniqueConstraint(
            "client_id", "brand_cosh_id",
            name="uq_client_brand_image",
        ),
    )


class ClientRecommendedBrand(Base):
    """Phase 5 Phase 2 Chunk F (2026-12-09) — CA-curated list of brands
    this client wants to recommend to farmers.

    Distinct from Own Brands: Own = derived from the Client's linked
    Cosh manufacturers (via `client_cosh_manufacturers`); Recommended =
    explicit per-brand picks the CA adds here. Both auto-attach to
    Input practices via the same `match_brands_for_practice` matcher
    with Own taking priority on overlap.

    Lock behaviour depends on `clients.lock_recommended_brands`:
      - ON  → attach sets `Practice.is_brand_locked=True` (farmer pinned)
      - OFF → attach writes Elements, leaves lock False (farmer may
              browse alternatives via the existing Brands picker)

    Hard DELETE on removal (no soft-delete) — existing already-attached
    practices keep their BRAND_NAME/MANUFACTURER elements until the CA
    manually resolves per practice.
    """
    __tablename__ = "client_recommended_brands"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    client_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("clients.id", ondelete="CASCADE"),
        nullable=False,
    )
    brand_cosh_id: Mapped[str] = mapped_column(
        String(200), nullable=False,
    )
    added_by: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    added_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False,
    )

    __table_args__ = (
        UniqueConstraint(
            "client_id", "brand_cosh_id",
            name="uq_client_recommended_brand",
        ),
    )


class ClientUser(Base):
    __tablename__ = "client_users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    client_id: Mapped[str] = mapped_column(String(36), ForeignKey("clients.id"), nullable=False)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    role: Mapped[ClientUserRole] = mapped_column(SAEnum(ClientUserRole), nullable=False)
    status: Mapped[StatusEnum] = mapped_column(
        SAEnum(StatusEnum, native_enum=False, length=20),
        default=StatusEnum.ACTIVE,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # 2026-07-07 — stamped when a row flips ACTIVE→INACTIVE (SA
    # rotates the CA to someone else, or explicitly deactivates
    # from the per-client CA table). Cleared on reactivation. Used
    # by the CA-history list for chronological ordering.
    deactivated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )

    client: Mapped["Client"] = relationship("Client", back_populates="client_users")

    __table_args__ = (UniqueConstraint("client_id", "user_id", "role"),)


class ClientLocation(Base):
    __tablename__ = "client_locations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    client_id: Mapped[str] = mapped_column(String(36), ForeignKey("clients.id"), nullable=False)
    state_cosh_id: Mapped[str] = mapped_column(String(100), nullable=False)
    district_cosh_id: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[StatusEnum] = mapped_column(
        SAEnum(StatusEnum, native_enum=False, length=20),
        default=StatusEnum.ACTIVE,
    )
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    client: Mapped["Client"] = relationship("Client", back_populates="locations")


class ClientCrop(Base):
    __tablename__ = "client_crops"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    client_id: Mapped[str] = mapped_column(String(36), ForeignKey("clients.id"), nullable=False)
    crop_cosh_id: Mapped[str] = mapped_column(String(100), nullable=False)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    removed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)

    crop_name_en: Mapped[str] = mapped_column(Text, nullable=True)
    crop_scientific_name: Mapped[str] = mapped_column(Text, nullable=True)
    crop_area_or_plant: Mapped[str] = mapped_column(String(20), nullable=True)

    client: Mapped["Client"] = relationship("Client", back_populates="crops")

    __table_args__ = (UniqueConstraint("client_id", "crop_cosh_id"),)


class CropExpertAssignment(Base):
    __tablename__ = "crop_expert_assignments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    client_id: Mapped[str] = mapped_column(String(36), ForeignKey("clients.id"), nullable=False)
    crop_cosh_id: Mapped[str] = mapped_column(String(100), nullable=False)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CMClientAssignment(Base):
    __tablename__ = "cm_client_assignments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    cm_user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    client_id: Mapped[str] = mapped_column(String(36), ForeignKey("clients.id"), nullable=False)
    rights: Mapped[CMRights] = mapped_column(SAEnum(CMRights), default=CMRights.EDIT)
    status: Mapped[StatusEnum] = mapped_column(
        SAEnum(StatusEnum, native_enum=False, length=20),
        default=StatusEnum.ACTIVE,
    )
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (UniqueConstraint("cm_user_id", "client_id"),)


class CMPrivilegeModel(Base):
    __tablename__ = "cm_privileges"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    cm_user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    privilege: Mapped[CMPrivilege] = mapped_column(SAEnum(CMPrivilege), nullable=False)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        UniqueConstraint("cm_user_id", "privilege"),
        # Batch U (2026-05-18): single-holder invariant — at most one
        # CM holds each privilege at any time. Belt-and-braces with
        # the application-level demote-before-grant logic in
        # PUT /admin/cm-privileges/{privilege}.
        Index("uq_cm_privilege_single_holder", "privilege", unique=True),
    )


class ClientUserPrivilegeModel(Base):
    """Batch X (2026-05-19) — per-client single-holder privilege held
    by a Subject Expert. Mirrors CMPrivilegeModel but scoped to a
    single client (each Seed Company can have its own SE holding the
    Seed Data privilege).
    """
    __tablename__ = "client_user_privileges"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    client_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("clients.id"), nullable=False,
    )
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id"), nullable=False,
    )
    privilege: Mapped[ClientUserPrivilege] = mapped_column(
        SAEnum(
            ClientUserPrivilege,
            native_enum=False, length=30,
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
    )
    granted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow,
    )

    __table_args__ = (
        UniqueConstraint("client_id", "user_id", "privilege"),
        # Single-holder invariant per (client, privilege): at most one
        # user inside a client holds each privilege at any time.
        # Belt-and-braces with the demote-before-grant logic in the
        # PUT /client/{cid}/privileges/{privilege} endpoint.
        Index(
            "uq_client_user_privilege_single_holder",
            "client_id", "privilege", unique=True,
        ),
    )


class ClientCropPricing(Base):
    """CA-controlled per-crop markup over the SA-set platform base fee.

    2026-12-19 — Step 2 of two-tier pricing. The Subscription fee a
    farmer pays at self-subscribe time is:

      base (platform_settings.base_subscription_fee_paise)
        + markup (this.markup_paise for the sub's (client_id, crop_cosh_id))

    Scope limitation (critical): markup applies to SELF-subscription
    only. ASSIGNED subs (promoter push-assigned, pool-funded, FTS
    invite-farmer, training push-assign) read base only and never
    consult this table.

    Non-retroactive: CA edits here never mutate existing subs' fees —
    the subscribe handler snapshots base + markup onto the sub row at
    create time (snapshotting pattern established 2026-09-16 for
    Advisory-Only Mode fields).

    Lifecycle: one row per (client_id, crop_cosh_id), upserted by the
    CA. Row survives ClientCrop soft-delete + re-add (markup intent
    persists across the CA toggling the crop on and off the belt).

    Audit trail: every write appends to ClientCropPricingHistory so
    finance can reconstruct the markup on any past date (farmer
    dispute resolution, reconciliation statements).
    """
    __tablename__ = "client_crop_pricing"
    __table_args__ = (
        UniqueConstraint("client_id", "crop_cosh_id", name="uq_ccp_client_crop"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    client_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("clients.id", ondelete="CASCADE"), nullable=False,
    )
    crop_cosh_id: Mapped[str] = mapped_column(String(36), nullable=False)
    markup_paise: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0", default=0,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False,
    )
    updated_by_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )


class ClientCropPricingHistory(Base):
    """Append-only audit of every ClientCropPricing change. Mirrors
    PlatformSettingHistory shape for symmetry."""
    __tablename__ = "client_crop_pricing_history"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    client_id: Mapped[str] = mapped_column(String(36), nullable=False)
    crop_cosh_id: Mapped[str] = mapped_column(String(36), nullable=False)
    markup_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False,
    )
    changed_by_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )


class ClientBaseOverrideHistory(Base):
    """Append-only audit of every `Client.base_subscription_fee_paise_
    override` change. Mirrors ClientCropPricingHistory shape. One row
    per SA write (set OR clear). `base_subscription_fee_paise_override`
    is nullable — NULL rows record "SA cleared the override, this
    client reverted to global"."""
    __tablename__ = "client_base_override_history"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    client_id: Mapped[str] = mapped_column(String(36), nullable=False)
    base_subscription_fee_paise_override: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True,
    )
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False,
    )
    changed_by_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )


class ClientPromoter(Base):
    """Links a Dealer or Facilitator user to a client.

    Architectural note (Option C, 2026-05-08): the table name is
    historical. A row in this table is the **company-onboarding link**
    for a Dealer or Facilitator — that is, the act of a Field Manager
    recognising the user as a member of this company's Dealer or
    Facilitator ecosystem. Per the user's described model, a row
    here doesn't automatically make the user a *Promoter* (someone
    who can assign packages to farmers). The `is_promoter` flag on
    top of the link is what designates them as a Promoter.

    Pre-Option-C semantics conflated the two — every row was treated
    as a Promoter. The Alembic migration backfills existing rows to
    `is_promoter=True` to preserve current behaviour. New rows
    created by the existing CA-portal flow also default to True
    until the V1.1 redesign separates the onboarding step from the
    Promoter-designation step in the UI.

    Eligibility rules:
      Plain Facilitator (is_promoter=False) — multi-company OK.
      Facilitator-Promoter (FACILITATOR + is_promoter=True) — exclusive
        per spec §11.2 ("one company at a time"). Enforced in
        register_promoter and in any future `mark_as_promoter` toggle.
      Dealer / Dealer-Promoter — multi-company always.
    """
    __tablename__ = "client_promoters"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    client_id: Mapped[str] = mapped_column(String(36), ForeignKey("clients.id"), nullable=False)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    promoter_type: Mapped[str] = mapped_column(String(20), nullable=False)  # DEALER / FACILITATOR
    status: Mapped[str] = mapped_column(String(20), default="ACTIVE")
    is_promoter: Mapped[bool] = mapped_column(default=False, nullable=False)
    # R9 (2026-05-29): Promoter-invitation lifecycle on the same row.
    # NONE → PENDING → (ACCEPTED | DECLINED). NONE again after either
    # side revokes / steps down. See migration bf27c207ed07 for the
    # full transition table.
    promoter_request_status: Mapped[str] = mapped_column(
        String(20), default="NONE", nullable=False,
    )
    promoter_request_sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    promoter_request_responded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    territory_notes: Mapped[str] = mapped_column(Text, nullable=True)
    registered_by: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=True)
    registered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # 2026-05-31 — Promoter-as-Pundit (P-P) designation. Mirrors the
    # historical `ClientFarmPundit.is_promoter_pundit` flag so a
    # Promoter (Facilitator or Dealer) can answer farmer queries
    # without first having to register as a FarmPundit. Toggled by
    # the Field Manager on their Promoter list. Mutually exclusive
    # with `ClientFarmPundit.is_promoter_pundit` per (user, client)
    # for V1 — write-time guard refuses if the same user is already
    # a P-P via the FarmPundit path on this client.
    is_promoter_pundit: Mapped[bool] = mapped_column(
        default=False, nullable=False,
    )

    __table_args__ = (UniqueConstraint("client_id", "user_id", "promoter_type"),)


# ── Farmer Call Log (2026-11-10) ──────────────────────────────────────────────
#
# Per-farmer phone-contact record, manually logged by the CLIENT_RM from the
# Farmer Support 360° view. Design: Farmer Support doc §5.
#
# Decided design (and locked):
#   - Permanent. No edit, no delete. The whole point is a reliable contact
#     history across RM handoffs — mutability would undermine that.
#   - Fields: call_type (OUTBOUND / INBOUND), call_at (date + time), the
#     RM who logged (auto-filled). Nothing else — no notes, no duration,
#     no outcome, no category. User's framing: "keep it so lightweight it
#     actually gets used."
#   - An RM may log a call on a colleague's behalf; the logger is ALWAYS
#     the logged-in RM, no delegation field. Teams that need that
#     distinction negotiate it in their own notes.
#   - Scoped per-farmer. No company-wide call log view in v1.

class CallType(str, enum.Enum):
    OUTBOUND = "OUTBOUND"
    INBOUND = "INBOUND"


class FarmerCallLog(Base):
    __tablename__ = "farmer_call_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    client_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("clients.id", ondelete="CASCADE"), nullable=False,
    )
    farmer_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False,
    )
    call_type: Mapped[CallType] = mapped_column(
        SAEnum(CallType, name="call_type_enum"), nullable=False,
    )
    # Combined date + time of the call. Defaults to utcnow() at write time
    # when the RM doesn't override; override is allowed for retrospective
    # entries (per spec §5.3 — "RM can change if logging a call
    # retrospectively").
    call_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
    )
    logged_by_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False,
    )
    # 2026-11-16 (Bundle B) — Per-sub attribution. NULL for calls
    # logged pre-Bundle-B (farmer-level only) and for calls the RM
    # explicitly logged without picking a sub. The sub-detail page's
    # "Log a call" button stamps this with the sub being viewed; the
    # per-farmer call log UI continues to show every row regardless.
    subscription_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("subscriptions.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False,
    )

    __table_args__ = (
        # Reads are always (client, farmer) filtered + ordered by call_at
        # desc for the 360° panel.
        Index("ix_farmer_call_logs_client_farmer_call_at",
              "client_id", "farmer_user_id", "call_at"),
    )


class SubscriptionAlertReceiverChange(Base):
    """Permanent audit trail for every RM-initiated change to a
    subscription's alert receiver. Mirrors the farmer_call_logs
    design — append-only, no edit, no delete. Powers the "who
    changed the alert routing and when" question that the farmer,
    the SA, or a successor RM might ask weeks later.
    """
    __tablename__ = "subscription_alert_receiver_changes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    subscription_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("subscriptions.id", ondelete="CASCADE"),
        nullable=False,
    )
    # NULL = at write time the fallback chain was resolving to a
    # default (sub's promoter, PromoterAssignment-resolved). NOT a
    # soft-delete marker — a cleared NULL is a real value.
    old_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    new_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    changed_by_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False,
    )
    # Leaves room for future paths (mobile RM, bulk ops) without a
    # column migration.
    source: Mapped[str] = mapped_column(
        String(40), default="FARMER_SUPPORT_RM", nullable=False,
    )

    __table_args__ = (
        Index("ix_sarc_sub_changed_at",
              "subscription_id", "changed_at"),
    )


class SubscriptionPromoterPunditChange(Base):
    """Permanent audit trail for every change to a subscription's
    RM-pinned Promoter-Pundit. Append-only (no edit, no delete) —
    mirrors SubscriptionAlertReceiverChange + farmer_call_logs.

    Writes fire from both the RM-side endpoint (source =
    FARMER_SUPPORT_RM) and should one day fire from any farmer-side
    path too — currently the farmer cannot pin a P-P directly, so
    all rows are FARMER_SUPPORT_RM.
    """
    __tablename__ = "subscription_promoter_pundit_changes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    subscription_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("subscriptions.id", ondelete="CASCADE"),
        nullable=False,
    )
    old_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    new_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    changed_by_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False,
    )
    source: Mapped[str] = mapped_column(
        String(40), default="FARMER_SUPPORT_RM", nullable=False,
    )

    __table_args__ = (
        Index("ix_sppc_sub_changed_at",
              "subscription_id", "changed_at"),
    )


class SubscriptionFollowupPromoterChange(Base):
    """Permanent audit trail for every RM-initiated change to a
    SELF-subscribed subscription's Follow-up Promoter. Append-only
    — same shape as SubscriptionAlertReceiverChange and
    SubscriptionPromoterPunditChange. source always
    'FARMER_SUPPORT_RM' for now (no farmer-side path for this
    assignment — farmer can self-subscribe but cannot delegate to
    a facilitator; that's the RM's prerogative).
    """
    __tablename__ = "subscription_followup_promoter_changes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    subscription_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("subscriptions.id", ondelete="CASCADE"),
        nullable=False,
    )
    old_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    new_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    changed_by_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False,
    )
    source: Mapped[str] = mapped_column(
        String(40), default="FARMER_SUPPORT_RM", nullable=False,
    )

    __table_args__ = (
        Index("ix_sfpc_sub_changed_at",
              "subscription_id", "changed_at"),
    )
