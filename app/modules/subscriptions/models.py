import uuid
import enum
from datetime import datetime, timezone, date as date_type
from sqlalchemy import String, Text, Boolean, Integer, DateTime, ForeignKey, DECIMAL, UniqueConstraint, Date
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.database import Base


def utcnow():
    return datetime.now(timezone.utc)

def new_uuid():
    return str(uuid.uuid4())


class SubscriptionStatus(str, enum.Enum):
    WAITLISTED = "WAITLISTED"
    ACTIVE = "ACTIVE"
    LAPSED = "LAPSED"
    CANCELLED = "CANCELLED"
    SUSPENDED = "SUSPENDED"
    # 2026-06-22 — Voluntary unsubscribe by the farmer (vs CANCELLED
    # which now exclusively means promoter-rejected assignment / SA
    # cancel). Distinct so the My Subscriptions page can group them
    # in the right history bucket.
    UNSUBSCRIBED = "UNSUBSCRIBED"


class SubscriptionType(str, enum.Enum):
    SELF = "SELF"
    ASSIGNED = "ASSIGNED"


class PromoterType(str, enum.Enum):
    DEALER = "DEALER"
    FACILITATOR = "FACILITATOR"
    COMPANY_DESIGNATED = "COMPANY_DESIGNATED"


class AssignmentStatus(str, enum.Enum):
    PENDING_FARMER_APPROVAL = "PENDING_FARMER_APPROVAL"
    ACTIVE = "ACTIVE"
    REJECTED_BY_FARMER = "REJECTED_BY_FARMER"
    # F-P B2 (2026-05-29) — auto-expire after 72h of no farmer response.
    EXPIRED = "EXPIRED"
    # F-P B2 — F-P withdraws their own PENDING_FARMER_APPROVAL.
    CANCELLED_BY_PROMOTER = "CANCELLED_BY_PROMOTER"
    # 2026-11-14 — RM revoked / superseded the assignment via the
    # Farmer Support Follow-up Promoter mutation. Keeps the row for
    # audit continuity while flipping it out of the ACTIVE set so
    # queries that expect at most one ACTIVE per sub stay correct.
    # DB column is String(30), not PG enum, so adding this value
    # requires no schema migration.
    REVOKED_BY_RM = "REVOKED_BY_RM"
    # 2026-11-15 — Training Sandbox per-sub removal. Different from
    # CANCELLED_BY_PROMOTER (which is used for withdrawing a still-
    # PENDING_FARMER_APPROVAL assignment + refunding the kitty).
    # These two flag an assignment whose Subscription has been soft-
    # removed via the Training per-sub remove flow:
    #   REMOVED_BY_PROMOTER — promoter removed this training sub to
    #     clear the slot (typically to assign a real crop next).
    #   REMOVED_BY_FARMER — farmer removed this training sub via the
    #     widened Unsubscribe affordance.
    # Pair cleanly with Subscription.deleted_at + deleted_by_user_id
    # so audits can reconstruct the full who/why.
    REMOVED_BY_PROMOTER = "REMOVED_BY_PROMOTER"
    REMOVED_BY_FARMER = "REMOVED_BY_FARMER"
    # 2026-11-16 — Training Sandbox per-sub auto-expiry. The 12-day
    # clock moved from the Training session (Client.training_ends_at,
    # dropped in migration t2q7l5n18s4j) to per-crop
    # (Subscription.auto_remove_at, stamped at farmer acceptance).
    # When the hourly sweep soft-removes a training sub whose clock
    # has run out, the paired PromoterAssignment flips to this.
    AUTO_REMOVED = "AUTO_REMOVED"


class MonthlySettlementStatus(str, enum.Enum):
    """2026-12-19 — Lifecycle of the per-(client, month) markup
    settlement. See project_two_tier_pricing_direction_2026_12_18.md.

    Transitions (one-way, append-only):
      PENDING          — row doesn't exist yet OR month still open.
      PAYMENT_INITIATED — SA marked transfer sent, filled in actual
                          amount + bank reference. Fires FCM+email to
                          CA to prompt acknowledgement.
      ACKNOWLEDGED      — CA confirmed receipt. Row locks — no further
                          edits from either side.
    """
    PENDING = "PENDING"
    PAYMENT_INITIATED = "PAYMENT_INITIATED"
    ACKNOWLEDGED = "ACKNOWLEDGED"


class AlertType(str, enum.Enum):
    START_DATE = "START_DATE"
    INPUT = "INPUT"


class AlertStatus(str, enum.Enum):
    SENT = "SENT"
    READ = "READ"


class Subscription(Base):
    """One row per farmer-PoP subscription. Central lifecycle entity."""
    __tablename__ = "subscriptions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    reference_number: Mapped[str] = mapped_column(String(20), unique=True, nullable=True)
    farmer_user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    client_id: Mapped[str] = mapped_column(String(36), ForeignKey("clients.id"), nullable=False)
    package_id: Mapped[str] = mapped_column(String(36), ForeignKey("packages.id"), nullable=False)
    promoter_user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=True)
    # 2026-11-17 — Immutable signup attribution. Snapshotted at
    # Subscription create (ASSIGNED subs → copied from promoter_user_id;
    # SELF subs → NULL). The RM's Follow-up Promoter mutation writes to
    # promoter_user_id (current effective); signup_promoter_user_id
    # stays as the audit anchor so "who signed this farmer up?" stays
    # answerable even after departures. See migration v4s9n7p30u6l +
    # note on Follow-up Promoter widened to ASSIGNED subs.
    signup_promoter_user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    subscription_type: Mapped[SubscriptionType] = mapped_column(String(20), nullable=False)
    status: Mapped[SubscriptionStatus] = mapped_column(String(20), default=SubscriptionStatus.WAITLISTED)
    # Area-wise crop context. Used by volume calcs that multiply
    # per-acre dosage by acreage. Set + locked via the
    # /farm-area + /farm-area/confirm endpoints. Stays NULL for
    # plant-wise crops.
    farm_area_acres: Mapped[float] = mapped_column(DECIMAL(10, 2), nullable=True)
    area_unit: Mapped[str] = mapped_column(String(20), nullable=True, default="acres")
    farm_area_confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    # Plant-wise crop context (2026-05-27). Mirrors farm_area_acres
    # + farm_area_confirmed_at for perennial / plant-wise crops where
    # per-plant dosage + total plant count drive the volume calc
    # instead of acreage. planting_year is just the integer year
    # (e.g. 2015) — perennial age is rounded to years. Stays NULL
    # for area-wise crops.
    number_of_plants: Mapped[int] = mapped_column(Integer, nullable=True)
    planting_year: Mapped[int] = mapped_column(Integer, nullable=True)
    plant_count_confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    crop_start_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    # Stamped on the FIRST PUT /start-date for this subscription.
    # Drives the 15-day edit window: farmer can change crop_start_date
    # within 15 calendar days of first-set; after that it locks.
    # NULL on legacy rows where the date was set pre-feature.
    crop_start_date_first_set_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    # Single optional extra alert recipient (replaces the old multi-row
    # FARMER+PROMOTER pattern in alert_recipients). Farmer always gets
    # push notifications regardless of this field. For ASSIGNED subs,
    # GET /alert-preferences falls back to the promoter's phone when
    # this is NULL and `alerts_extra_disabled` is False.
    #
    # `extra_alert_phone` + `extra_alert_name` are denormalised from the
    # resolved User row so the chip can render without an extra join.
    # `extra_alert_user_id` is the FK that drives delivery — the alerts
    # task uses that row's `phone` and `fcm_token` for SMS + FCM.
    extra_alert_phone: Mapped[str] = mapped_column(String(20), nullable=True)
    extra_alert_name: Mapped[str] = mapped_column(String(100), nullable=True)
    extra_alert_user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Alerts C (2026-05-29) — when TRUE, the farmer has explicitly
    # opted out of any extra recipient (including the auto-promoter
    # fallback for ASSIGNED subs). The resolver returns farmer-only.
    alerts_extra_disabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False,
    )
    # 2026-11-14 — RM-pinned Promoter-Pundit override. When set, the
    # BL-12a query-routing service prefers this user over the
    # Priority-2 "derived P-P" (the sub's promoter if they're a P-P).
    # Still ranks BELOW the farmer's explicit preference (P1) to keep
    # the farmer's choice authoritative. Set via the RM's Farmer
    # Support Nearby-Contacts panel; auto-NULLed if the referenced
    # user is deleted. Writes are audited in
    # `subscription_promoter_pundit_changes`.
    extra_promoter_pundit_user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    subscription_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    lapsed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    # 2026-09-16 — Advisory-Only Mode snapshot columns. Captured from
    # the Client's own flags at subscription create time; immutable
    # after. Flipping the Client flag later doesn't disturb existing
    # subs. Every UI touchpoint reads from THIS sub's snapshot — never
    # global. See docs/AdvisoryOnly_v1_scoping.md.
    advisory_only_mode: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False,
    )
    dealer_list_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False,
    )
    # Per-unit subscription fee in paise, snapshotted at create.
    # NULL = existing bulk-discount pricing logic was used (traditional
    # sub). Non-null = flat pricing was applied at subscribe / top-up
    # time. Read for reports + statement rendering; do NOT re-consult
    # the Client's value.
    subscription_fee_paise: Mapped[int] = mapped_column(
        Integer, nullable=True,
    )
    # v1.13 (2026-09-18) — snapshot of Client.input_alert_lead_days at
    # create. Only consulted by the alerts engine when
    # advisory_only_mode is True. NULL → code default 2; explicit 0 →
    # no pre-alert. Read by `_process_subscription` in app/tasks/alerts.py.
    input_alert_lead_days: Mapped[int] = mapped_column(
        Integer, nullable=True,
    )
    # v2 (2026-09-22) — snapshot of Client.in_app_orders_enabled at
    # create. Only consulted when advisory_only_mode is True (Regular
    # subs already have in-app orders). NULL / False = pure Advisory-
    # Only Mode (v1 behaviour, no orders); True = hybrid (Advisory-
    # Only + in-app orders like Regular).
    in_app_orders_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=True,
    )
    # 2026-12-18 — Razorpay order id for the Pay-Myself flow. Written at
    # /payment/create-order; read by /payment/reconcile to fetch Razorpay
    # directly when the checkout handler-callback drops (network blip,
    # browser close) so the sub can still activate silently. Required for
    # the resilience fix after the 2026-12-18 SMS GNF training incident
    # where 3 farmers lost their activation to handler-callback failure.
    razorpay_order_id: Mapped[str] = mapped_column(
        String(64), nullable=True,
    )
    # 2026-12-19 — Two-tier pricing snapshot. For SELF subs, these two
    # add up to `subscription_fee_paise`:
    #   base_subscription_fee_paise = platform_settings.base at create
    #   markup_paise = client_crop_pricing lookup for (client, crop) at
    #                  create; 0 when the CA hasn't set a markup
    # For ASSIGNED subs (promoter / pool / FTS / training-push) markup
    # is always 0; base captures the platform base at create time for
    # reporting consistency. Settlement reports filter on
    # subscription_type='SELF' to compute what we owe the client.
    # NULL on legacy rows (migrated before step 3 shipped) — treat
    # those as pre-two-tier-era and skip from settlement math.
    base_subscription_fee_paise: Mapped[int] = mapped_column(
        Integer, nullable=True,
    )
    markup_paise: Mapped[int] = mapped_column(
        Integer, nullable=True,
    )
    # CA Admin test-data cleanup (2026-06-28). NULL = active; non-NULL
    # = soft-deleted at that time. Read paths automatically filter
    # `deleted_at IS NULL` via the session-level event listener in
    # `app/modules/subscriptions/soft_delete.py`. Opt out with
    # `execution_options(include_deleted=True)` — only the admin
    # cleanup endpoint uses that. Cascade tables (orders, queries,
    # acks, snapshots, etc.) inherit the filter via subscription joins
    # where present; direct subscription_id queries need explicit
    # filtering at the call site.
    deleted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    deleted_by_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    # 2026-11-16 — Training Sandbox per-crop auto-expiry. NULL for every
    # non-training sub; for training subs, stamped at farmer acceptance
    # as PromoterAssignment.farmer_responded_at + 12 days. The hourly
    # `sweep_training_expiry` task soft-removes rows whose clock has
    # expired via `_soft_remove_training_sub(..., AUTO_REMOVED)`.
    auto_remove_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    alert_recipients: Mapped[list["AlertRecipient"]] = relationship("AlertRecipient", back_populates="subscription")
    promoter_assignments: Mapped[list["PromoterAssignment"]] = relationship("PromoterAssignment", back_populates="subscription")


class SubscriptionWaitlist(Base):
    __tablename__ = "subscription_waitlist"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    subscription_id: Mapped[str] = mapped_column(String(36), ForeignKey("subscriptions.id"), unique=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SubscriptionPool(Base):
    """Company subscription units purchased by CA.

    Phase B (Razorpay, 2026-05-04): each row now carries a payment audit
    trail. New rows are written only after Razorpay verification.
    Pre-Phase-B rows have NULL payment columns (the free-purchase endpoint
    was removed in commit d5e7b1a93f28).
    """
    __tablename__ = "subscription_pools"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    client_id: Mapped[str] = mapped_column(String(36), ForeignKey("clients.id"), nullable=False)
    units_purchased: Mapped[int] = mapped_column(Integer, nullable=False)
    units_consumed: Mapped[int] = mapped_column(Integer, default=0)
    purchased_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    razorpay_order_id: Mapped[str] = mapped_column(String(64), nullable=True)
    razorpay_payment_id: Mapped[str] = mapped_column(String(64), nullable=True)
    amount_paid_paise: Mapped[int] = mapped_column(Integer, nullable=True)
    purchased_by_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    # EL module (2026-05-30) — invoice / PO reference for SA-grant
    # rows (clients paid us via invoice). Razorpay top-ups leave
    # this NULL; the SA pastes the invoice number / PO reference
    # here when adding pool units manually.
    note: Mapped[str] = mapped_column(Text, nullable=True)


class AlertRecipient(Base):
    __tablename__ = "alert_recipients"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    subscription_id: Mapped[str] = mapped_column(String(36), ForeignKey("subscriptions.id"), nullable=False)
    recipient_user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    recipient_type: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    subscription: Mapped["Subscription"] = relationship("Subscription", back_populates="alert_recipients")


class Alert(Base):
    __tablename__ = "alerts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    subscription_id: Mapped[str] = mapped_column(String(36), ForeignKey("subscriptions.id"), nullable=False)
    alert_type: Mapped[AlertType] = mapped_column(String(20), nullable=False)
    recipient_user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    practice_id: Mapped[str] = mapped_column(String(36), ForeignKey("practices.id"), nullable=True)
    status: Mapped[AlertStatus] = mapped_column(String(20), default=AlertStatus.SENT)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PromoterAssignment(Base):
    __tablename__ = "promoter_assignments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    subscription_id: Mapped[str] = mapped_column(String(36), ForeignKey("subscriptions.id"), nullable=False)
    promoter_user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    promoter_type: Mapped[PromoterType] = mapped_column(String(30), nullable=False)
    status: Mapped[AssignmentStatus] = mapped_column(String(30), default=AssignmentStatus.PENDING_FARMER_APPROVAL)
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    farmer_responded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)

    subscription: Mapped["Subscription"] = relationship("Subscription", back_populates="promoter_assignments")


class FarmerSubscriptionHistory(Base):
    """Crop history for QR code and History tab (BL-15, BL-16)."""
    __tablename__ = "farmer_subscriptions_history"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    subscription_id: Mapped[str] = mapped_column(String(36), ForeignKey("subscriptions.id"), unique=True, nullable=False)
    parameter_variable_summary: Mapped[str] = mapped_column(Text, nullable=True)
    qr_payload: Mapped[dict] = mapped_column(String(2000), nullable=True)


class SubscriptionPaymentRequest(Base):
    """Farmer asks someone to pay Rs. 199 — two flavours:

      DELEGATE   — specific user (Dealer/Facilitator); pays via the
                   PWA's Razorpay checkout. `requested_from_user_id`
                   is set; `razorpay_payment_link_id` is None.
      SHARE_LINK — anyone with the Razorpay Payment Link / QR
                   (e.g., farmer's son in a city). Payer is not a
                   registered RootsTalk user; `requested_from_user_id`
                   is None; `razorpay_payment_link_id` +
                   `payment_link_short_url` are set; webhook
                   activates the subscription.
    """
    __tablename__ = "subscription_payment_requests"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    subscription_id: Mapped[str] = mapped_column(String(36), ForeignKey("subscriptions.id"), nullable=False)
    farmer_user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    # Nullable post-2026-05-29 migration 7e2270ba25aa: SHARE_LINK
    # rows have no designated payer.
    requested_from_user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=True)
    amount: Mapped[float] = mapped_column(DECIMAL(10, 2), default=199.00)
    status: Mapped[str] = mapped_column(String(20), default="PENDING")
    # 'DELEGATE' | 'SHARE_LINK'.
    method: Mapped[str] = mapped_column(String(20), default="DELEGATE", nullable=False)
    razorpay_payment_id: Mapped[str] = mapped_column(String(200), nullable=True)
    # SHARE_LINK fields — set when method='SHARE_LINK'.
    razorpay_payment_link_id: Mapped[str] = mapped_column(String(50), nullable=True)
    payment_link_short_url: Mapped[str] = mapped_column(String(500), nullable=True)
    # Masked UPI VPA of whoever paid (from Razorpay webhook payload).
    # Surfaces in the farmer's "paid by" line on the receipt.
    paid_by_vpa: Mapped[str] = mapped_column(String(100), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ConditionalAnswer(Base):
    """BL-02: Farmer's YES/NO answer to a conditional question for today."""
    __tablename__ = "conditional_answers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    subscription_id: Mapped[str] = mapped_column(String(36), ForeignKey("subscriptions.id"), nullable=False)
    question_id: Mapped[str] = mapped_column(String(36), ForeignKey("conditional_questions.id"), nullable=False)
    answer_date: Mapped[date_type] = mapped_column(Date(), nullable=False)
    answer: Mapped[str] = mapped_column(String(10), nullable=False)  # YES | NO | BLANK
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (UniqueConstraint("subscription_id", "question_id", "answer_date",
                                       name="uq_conditional_answer_per_day"),)


class TriggeredCHAEntry(Base):
    """Advisory entries triggered into a farmer's plan by a Pundit
    response or self-diagnosis. Despite the historical name (CHA-
    flavoured), this row hosts entries from BOTH advisory pipes that
    flow through a query response per UCAT — CHA and Q&A. The
    `recommendation_type` field discriminates: 'PG' / 'SP' for CHA,
    'QA' for the Q&A library.

    `problem_cosh_id` is nullable post-2026-05-09 — Q&A entries are
    rooted in a question rather than a Cosh-side problem identifier,
    so the column has no meaningful value for them. CHA paths
    continue to populate it.
    """
    __tablename__ = "triggered_cha_entries"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    subscription_id: Mapped[str] = mapped_column(String(36), ForeignKey("subscriptions.id"), nullable=False)
    farmer_user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    client_id: Mapped[str] = mapped_column(String(36), ForeignKey("clients.id"), nullable=False)
    problem_cosh_id: Mapped[str] = mapped_column(String(200), nullable=True)
    recommendation_type: Mapped[str] = mapped_column(String(5), nullable=False)  # SP | PG | QA
    recommendation_id: Mapped[str] = mapped_column(String(36), nullable=False)
    triggered_by: Mapped[str] = mapped_column(String(20), nullable=False)        # DIAGNOSIS | QUERY | DIRECT
    triggered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    status: Mapped[str] = mapped_column(String(20), default="ACTIVE")
    problem_name: Mapped[str] = mapped_column(String(500), nullable=True)    # display name; CHA: problem; QA: question text
    parent_pg_cosh_id: Mapped[str] = mapped_column(String(200), nullable=True)  # resolved parent PG (CHA only)
    # Per-event count of damaged plants captured at diagnosis-acceptance for
    # plant-wise crops. PG/SP: mandatory PWA prompt populates this. QA: stays
    # NULL — pundit doesn't know, farmer isn't in the loop at trigger time.
    # Drives `Count` in BL-06's volume formula; NULL → no volume estimate,
    # dealer enters manually after checking with farmer.
    affected_plants_count: Mapped[int] = mapped_column(Integer, nullable=True)


class EnterpriseLicense(Base):
    """EL module (2026-05-30) — SA-granted flat-fee bulk arrangement
    for clients that prefer enterprise licensing over per-farmer
    subscription purchase (govt depts, NGOs, large co-ops).

    Lifecycle:
      ACTIVE   — today's date is within [from_date, to_date]. Bypasses
                 the per-promoter kitty machinery entirely: F-Ps and
                 Dealers can assign without consuming an allocation
                 unit, the company's pool reads as "unlimited", and
                 the CA's allocate-to-promoter step is suppressed.
      EXPIRED  — daily Celery sweep flipped on the to_date; the
                 linked Client's status flipped to INACTIVE in the
                 same transaction. New subscriptions blocked; existing
                 farmer subscriptions continue to their natural close.
      REVOKED  — SA killed the licence early (renewal didn't come
                 through, etc.). Same INACTIVE flip as EXPIRED.

    Pool units purchased by Razorpay or SA-grant before/during the
    licence window carry through after expiry — pool consumption is
    paused, not cleared, while the licence is active.
    """
    __tablename__ = "enterprise_licenses"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    client_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("clients.id", ondelete="CASCADE"), nullable=False,
    )
    from_date: Mapped[date_type] = mapped_column(Date, nullable=False)
    to_date: Mapped[date_type] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="ACTIVE")
    granted_by_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    note: Mapped[str] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow,
    )


class NpkDosagePurchase(Base):
    """Per-brand purchase record for an NPK Dosage practice (2026-10-30).

    Advisory-Only Mode NPK Dosage practices invite multiple product
    purchases per practice (Mixed + Straights for the gap). This
    sibling to the single-brand `purchased_brand_cosh_id` ack holds
    one row per brand the farmer has confirmed buying for a given
    practice. Service layer computes "apply ~X kg of [brand] for
    your N acres" by combining this row + subscription area +
    Cosh concentration for the common_name.
    """
    __tablename__ = "npk_dosage_purchases"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    subscription_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("subscriptions.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    practice_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("practices.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    farmer_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id"), nullable=False,
    )
    # 2026-10-30 — free-text brand entry (farmer types a brand not in
    # Cosh): common_name / trade_name cosh_ids are null; the typed
    # name lives in trade_name_display; source='FARMER_ENTERED';
    # photo_url carries the uploaded bag label.
    common_name_cosh_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    trade_name_cosh_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    trade_name_display: Mapped[str] = mapped_column(String(200), nullable=False)
    # 'MIXED' | 'STRAIGHT_N' | 'STRAIGHT_P' | 'STRAIGHT_K'
    product_role: Mapped[str] = mapped_column(String(20), nullable=False)
    # 'N' | 'P' | 'K' — only for MIXED rows; mirrors rank_mixed's match_target.
    match_target: Mapped[str] = mapped_column(String(4), nullable=True)
    # 'COSH' (catalogued brand picked from the Brands drilldown) |
    # 'FARMER_ENTERED' (free-text, no Cosh refs, no apply_kg).
    source: Mapped[str] = mapped_column(
        String(20), nullable=False, default="COSH", server_default="COSH",
    )
    # S3 URL of a bag-label photo, when the farmer uploaded one.
    photo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow,
    )

    __table_args__ = (
        UniqueConstraint(
            "practice_id", "farmer_user_id", "trade_name_cosh_id",
            name="uq_npk_dosage_purchase_brand_per_practice",
        ),
    )


class MonthlySettlement(Base):
    """2026-12-19 — Step 4 of the two-tier pricing rollout. One row per
    (client, year, month) representing the markup eywafarm owes the
    client for farmer self-subscriptions that activated during that
    month. See project_two_tier_pricing_direction_2026_12_18.md.

    Row lifecycle: a row doesn't exist until the SA initiates payment
    (lazy creation). CA Portal reads a live aggregation off the
    Subscriptions table for months with no row — "here's what you'll
    be paid when we settle." SA Portal sees the same live aggregation
    pre-settlement + the row shape once it's filed.

    Attribution rule: subscription_date (when payment was captured by
    Razorpay) falls in the (year, month) bucket; subscription_type =
    'SELF'; status IN (ACTIVE) — WAITLISTED never counts (no money
    captured). Soft-deleted subs excluded via the usual listener. We
    EXPLICITLY do NOT retroactively adjust past settled months when a
    farmer later UNSUBSCRIBES — a farmer paying in November and
    cancelling in January is Nov's income, not reversed Jan income.

    Scope exclusions (hardcoded on the aggregate query, not the row):
    - Coaching workspace subs (Client.is_coaching = True)
    - Internal Training workspace subs (Client.is_internal_training = True)
    - Legacy training child subs (Client.is_training = True)

    Snapshot philosophy: sub_count + gross_markup_paise are captured
    at PAYMENT_INITIATED time, never re-queried live. This freezes the
    row against post-close subscription activity (e.g., a Dec-dated
    sub snapshotting into Nov's bucket somehow, a soft-delete race).
    """
    __tablename__ = "monthly_settlements"
    __table_args__ = (
        UniqueConstraint("client_id", "year", "month", name="uq_settlement_client_month"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    client_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("clients.id", ondelete="CASCADE"), nullable=False,
    )
    # Calendar year + month (1..12), IST. Simpler than a date column
    # and lets us avoid timezone-at-query-time surprises.
    year: Mapped[int] = mapped_column(Integer, nullable=False)
    month: Mapped[int] = mapped_column(Integer, nullable=False)

    status: Mapped[str] = mapped_column(
        String(24), nullable=False,
        default=MonthlySettlementStatus.PENDING.value,
        server_default=MonthlySettlementStatus.PENDING.value,
    )

    # Frozen at PAYMENT_INITIATED. Source of truth for what we paid;
    # live aggregates for display pre-settlement are computed separately.
    sub_count_snapshot: Mapped[int] = mapped_column(Integer, nullable=True)
    gross_markup_paise_snapshot: Mapped[int] = mapped_column(Integer, nullable=True)

    # Actual amount transferred (post-tax / platform cut / bank
    # charges). SA-entered at PAYMENT_INITIATED time; lower than
    # gross_markup_paise_snapshot by design.
    amount_paid_paise: Mapped[int] = mapped_column(Integer, nullable=True)
    # Freeform: NEFT / RTGS / UPI / IMPS / "cheque no. 00123" — SA's
    # own reference convention.
    payment_method: Mapped[str] = mapped_column(String(32), nullable=True)
    # Bank transaction ID / UPI reference / cheque number — whatever
    # the client needs to match the credit in their bank statement.
    payment_reference: Mapped[str] = mapped_column(String(128), nullable=True)

    payment_initiated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    payment_initiated_by_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    acknowledged_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    acknowledged_by_user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )

    sa_notes: Mapped[str] = mapped_column(Text, nullable=True)
    ca_notes: Mapped[str] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow,
    )
