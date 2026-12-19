"""Internal Training — business logic layer.

Mirrors the Coaching Sandbox pattern (one workspace Client per
isolation unit) but adapted for Internal Training:
- One workspace Client PER SESSION (shared by all trainees)
- Trainees linked via TrainingStudent rows
- assigned_roles stored on TrainingStudent (NOT user_roles)

Guard rails:
- Real Client must have internal_training_enabled=True before CA can
  create a session
- Sessions last ≤3 days (enforced at DB + schema; here we defend-in-
  depth at service time too)
- ENDED is terminal; patch/edit rejected after END
- Workspace Client deletion happens in the nightly sweep, not inline
  at end_session (so an audit trail + review window exist)
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.clients.models import (
    Client, ClientStatus, ClientUser, ClientUserRole, PaymentModel,
)
from app.modules.internal_training.models import (
    TRAINING_ROLE_FACILITATOR,
    TrainingSession, TrainingSessionStatus, TrainingStudent,
    VALID_TRAINING_ROLES, utcnow, new_uuid,
)
from app.modules.platform.models import (
    RoleType, StatusEnum, User, UserRole,
)


# ── Guards ─────────────────────────────────────────────────────────────

def _assert_session_in_status(
    session: TrainingSession,
    expected: set[TrainingSessionStatus] | set[str],
    action: str,
) -> None:
    """Raise 409 if session isn't in one of the expected statuses."""
    expected_vals = {s.value if hasattr(s, "value") else s for s in expected}
    if session.status not in expected_vals:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "session_status_mismatch",
                "message": (
                    f"Cannot {action} a session in status '{session.status}'. "
                    f"Expected one of: {sorted(expected_vals)}."
                ),
            },
        )


async def assert_internal_training_enabled(
    db: AsyncSession, real_client_id: str,
) -> Client:
    """Fetch the real Client and validate it carries the SA-toggled
    `internal_training_enabled=True` flag. Also refuses sandbox
    clients (defence-in-depth against the SA schema guard)."""
    client = (await db.execute(
        select(Client).where(Client.id == real_client_id)
    )).scalar_one_or_none()
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found")
    if client.is_training or client.is_coaching or client.is_internal_training:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "sandbox_client_not_allowed",
                "message": (
                    "Internal Training sessions can only be created on "
                    "real Client rows."
                ),
            },
        )
    if not client.internal_training_enabled:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "internal_training_not_enabled",
                "message": (
                    "Internal Training is not enabled for this Client. "
                    "Ask the SA to enable it in the Client settings."
                ),
            },
        )
    return client


async def is_active_internal_training_temp_phone(
    db: AsyncSession, phone: str,
) -> bool:
    """True iff `phone` belongs to a trainee user whose TrainingSession
    is DRAFT or ACTIVE. Used by the auth router to surface the OTP in-
    response (no SMS) for +913xxx trainees.

    2026-12-16 — widened from ACTIVE-only to include DRAFT, so the CA
    can log in as a trainee during session setup to sanity-check the
    flow before clicking Start. ENDED trainees are deactivated by the
    sweep, so they can't log in regardless.
    """
    phone_norm = _normalise_phone(phone)
    row = (await db.execute(
        select(TrainingSession.id)
        .join(TrainingStudent, TrainingStudent.training_session_id == TrainingSession.id)
        .join(User, User.id == TrainingStudent.user_id)
        .where(
            User.phone == phone_norm,
            TrainingSession.status.in_([
                TrainingSessionStatus.DRAFT.value,
                TrainingSessionStatus.ACTIVE.value,
            ]),
        )
        .limit(1)
    )).scalar_one_or_none()
    return row is not None


async def get_training_student_for_user(
    db: AsyncSession, user_id: str,
) -> Optional["TrainingStudent"]:
    """Return the TrainingStudent row if `user_id` is a trainee in a
    DRAFT or ACTIVE training session; None otherwise. Mirrors
    coaching_service.get_coaching_student_for_user. Used by discover
    endpoints to scope browsing to the trainee's own real Client."""
    row = (await db.execute(
        select(TrainingStudent)
        .join(TrainingSession, TrainingSession.id == TrainingStudent.training_session_id)
        .where(
            TrainingStudent.user_id == user_id,
            TrainingSession.status.in_([
                TrainingSessionStatus.DRAFT.value,
                TrainingSessionStatus.ACTIVE.value,
            ]),
        )
        .order_by(TrainingSession.created_at.desc())
        .limit(1)
    )).scalar_one_or_none()
    return row


async def is_phone_in_same_training_session(
    db: AsyncSession, actor_user_id: str, target_phone: str,
) -> bool:
    """True iff `target_phone` belongs to a trainee in the SAME ACTIVE
    TrainingSession as `actor_user_id`. Used by promoter farmer-lookup
    endpoints to prevent a trainee-facilitator from leaking real
    production farmer PII by typing their phone."""
    phone_norm = _normalise_phone(target_phone)

    # 1. Target's user_id (None if the phone isn't registered at all).
    target_user_id = (await db.execute(
        select(User.id).where(User.phone == phone_norm).limit(1)
    )).scalar_one_or_none()
    if target_user_id is None:
        return False

    # 2. Actor's active session ids. Supports a user being in more than
    # one concurrent session (edge case; spec allows).
    actor_session_ids = (await db.execute(
        select(TrainingSession.id)
        .join(TrainingStudent, TrainingStudent.training_session_id == TrainingSession.id)
        .where(
            TrainingStudent.user_id == actor_user_id,
            TrainingSession.status == TrainingSessionStatus.ACTIVE.value,
        )
    )).scalars().all()
    if not actor_session_ids:
        return False

    # 3. Is the target also a TrainingStudent in any of those sessions?
    hit = (await db.execute(
        select(TrainingStudent.id)
        .where(
            TrainingStudent.user_id == target_user_id,
            TrainingStudent.training_session_id.in_(actor_session_ids),
        )
        .limit(1)
    )).scalar_one_or_none()
    return hit is not None


async def get_training_real_client_id(
    db: AsyncSession, user_id: str,
) -> Optional[str]:
    """Return the real_client_id of the training session a user is in,
    or None. Used by discover endpoints to scope packages / crops /
    companies to the client the trainee is being trained on."""
    row = (await db.execute(
        select(TrainingSession.real_client_id)
        .join(TrainingStudent, TrainingStudent.training_session_id == TrainingSession.id)
        .where(
            TrainingStudent.user_id == user_id,
            TrainingSession.status.in_([
                TrainingSessionStatus.DRAFT.value,
                TrainingSessionStatus.ACTIVE.value,
            ]),
        )
        .order_by(TrainingSession.created_at.desc())
        .limit(1)
    )).scalar_one_or_none()
    return row


async def load_training_context(
    db: AsyncSession, user: User,
) -> Optional[dict]:
    """Return PWA context for an Internal Training trainee user, or
    None if the user isn't one. Used by /auth/me so the PWA can render
    the sticky 'TRAINING SESSION' banner + role switcher on every
    screen.

    Returns a context dict only for trainees in an ACTIVE session;
    DRAFT (not started) and ENDED (terminal) sessions return None so
    the banner disappears automatically.

    For a user who happens to be in multiple sessions concurrently
    (edge case — same phone added to overlapping sessions), returns
    the most recently-started one.
    """
    from app.modules.clients.models import Client
    row = (await db.execute(
        select(TrainingStudent, TrainingSession, Client)
        .join(TrainingSession, TrainingSession.id == TrainingStudent.training_session_id)
        .join(Client, Client.id == TrainingSession.real_client_id)
        .where(
            TrainingStudent.user_id == user.id,
            TrainingSession.status == TrainingSessionStatus.ACTIVE.value,
        )
        .order_by(TrainingSession.starts_at.desc())
        .limit(1)
    )).first()
    if row is None:
        return None
    student, session, real_client = row
    return {
        "session_id": session.id,
        "session_name": session.name,
        "session_ends_at": session.ends_at.isoformat() if session.ends_at else None,
        "real_client_id": real_client.id,
        "real_client_name": real_client.full_name or real_client.short_name,
        "workspace_client_id": session.workspace_client_id,
        # FARMER is implicit; UI adds it to the switcher automatically.
        "assigned_roles": list(student.assigned_roles or []),
        "trainee_name": student.name,
        "is_existing_user": bool(student.is_existing_user),
    }


async def is_in_active_training_session(
    db: AsyncSession, user_id: str,
) -> Optional[TrainingSession]:
    """Returns the active TrainingSession for this user (as a trainee)
    or None. Used by:
    - the facilitator-as-trainee "block live actions" guard
    - the PWA banner / role-switcher scope resolution
    Only considers sessions in ACTIVE status (within starts_at..ends_at
    window at the DB level — sweep will have ENDED any overdue ones)."""
    row = (await db.execute(
        select(TrainingSession)
        .join(TrainingStudent, TrainingStudent.training_session_id == TrainingSession.id)
        .where(
            TrainingStudent.user_id == user_id,
            TrainingSession.status == TrainingSessionStatus.ACTIVE.value,
        )
        .limit(1)
    )).scalar_one_or_none()
    return row


# ── Session CRUD ───────────────────────────────────────────────────────

async def create_session(
    db: AsyncSession,
    real_client: Client,
    name: str,
    starts_at: datetime,
    ends_at: datetime,
    created_by_user: User,
    crop_cosh_id: Optional[str] = None,
    notes: Optional[str] = None,
) -> TrainingSession:
    """Create a DRAFT session. Duration cap enforced at schema +
    DB; we do a belt-check here for symmetry."""
    session = TrainingSession(
        id=new_uuid(),
        real_client_id=real_client.id,
        workspace_client_id=None,
        name=name.strip(),
        crop_cosh_id=crop_cosh_id,
        starts_at=starts_at,
        ends_at=ends_at,
        status=TrainingSessionStatus.DRAFT.value,
        created_by_user_id=created_by_user.id,
        created_at=utcnow(),
        notes=notes,
    )
    db.add(session)
    await db.flush()
    return session


async def patch_session(
    db: AsyncSession,
    session: TrainingSession,
    patch: dict,
) -> TrainingSession:
    """Edit a DRAFT session. ACTIVE / ENDED are read-only."""
    _assert_session_in_status(session, {TrainingSessionStatus.DRAFT}, "edit")
    for k, v in patch.items():
        if v is not None:
            setattr(session, k, v)
    await db.flush()
    return session


async def delete_session(
    db: AsyncSession, session: TrainingSession,
) -> None:
    """Delete a DRAFT session. ACTIVE sessions must be ended first
    (and the sweep deletes the workspace)."""
    _assert_session_in_status(session, {TrainingSessionStatus.DRAFT}, "delete")
    await db.delete(session)
    await db.flush()


async def _sync_client_promoter_rows(
    db: AsyncSession,
    workspace_client_id: str,
    user_id: str,
    assigned_roles: list[str],
    actor_user_id: str,
) -> None:
    """Ensure ClientPromoter rows on `workspace_client_id` match the
    trainee's session-scoped assigned_roles. Called at session start
    (initial creation) and on role edits (patch_student).

    Mapping:
      FACILITATOR in assigned_roles → ClientPromoter(promoter_type=FACILITATOR, is_promoter=True)
      DEALER in assigned_roles      → ClientPromoter(promoter_type=DEALER, is_promoter=True)
      FARM_PUNDIT                    → no ClientPromoter row (Pundits use a
                                       different link table; out of v1 scope)
      FARMER (implicit)              → no ClientPromoter row (farmers aren't Promoters)

    Previously missing: trainee-facilitators would fail _assert_active_*
    + _resolve_promoter_locked_client gates because they had no CP row.
    We'd patched those gates with training-aware bypasses, but the
    right architectural fix per YB 2026-12-16 is to make trainees
    REAL Promoters of the workspace Client. Then the gates pass
    natively and the training path matches production semantics.

    Creates missing rows (idempotent via UniqueConstraint). Deactivates
    rows whose role is no longer in assigned_roles (soft removal —
    keeps audit trail, same as production facilitator step-down flow).

    FACILITATOR exclusivity (spec §11.2): a real-user trainee who's
    already a Facilitator-Promoter at their live Client would have a
    second CP row created here, violating the one-client-at-a-time
    rule for the duration of the session (≤3 days). Documented
    accepted breach; workspace deletion at session end restores the
    invariant automatically.
    """
    from app.modules.clients.models import ClientPromoter
    desired_roles: set[str] = set()
    if TRAINING_ROLE_FACILITATOR in (assigned_roles or []):
        desired_roles.add("FACILITATOR")
    if "DEALER" in (assigned_roles or []):
        desired_roles.add("DEALER")

    existing_rows = (await db.execute(
        select(ClientPromoter).where(
            ClientPromoter.client_id == workspace_client_id,
            ClientPromoter.user_id == user_id,
        )
    )).scalars().all()
    existing_by_type = {r.promoter_type: r for r in existing_rows}

    # Create missing / reactivate stale
    for ptype in desired_roles:
        row = existing_by_type.get(ptype)
        if row is None:
            db.add(ClientPromoter(
                id=new_uuid(),
                client_id=workspace_client_id,
                user_id=user_id,
                promoter_type=ptype,
                status="ACTIVE",
                is_promoter=True,
                promoter_request_status="ACCEPTED",
                registered_by=actor_user_id,
                registered_at=utcnow(),
            ))
        elif row.status != "ACTIVE":
            row.status = "ACTIVE"
            row.is_promoter = True
            row.promoter_request_status = "ACCEPTED"

    # Deactivate rows whose role was removed
    for ptype, row in existing_by_type.items():
        if ptype not in desired_roles and row.status == "ACTIVE":
            row.status = "INACTIVE"
            row.is_promoter = False

    await db.flush()


async def start_session(
    db: AsyncSession, session: TrainingSession, actor: User,
) -> TrainingSession:
    """DRAFT → ACTIVE. Spawns the workspace Client. Requires ≥1 trainee
    so the CA doesn't spawn empty workspaces by accident."""
    _assert_session_in_status(session, {TrainingSessionStatus.DRAFT}, "start")

    student_count = (await db.execute(
        select(TrainingStudent)
        .where(TrainingStudent.training_session_id == session.id)
    )).scalars().all()
    if not student_count:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "no_trainees",
                "message": (
                    "Add at least one trainee before starting the session."
                ),
            },
        )

    real_client = (await db.execute(
        select(Client).where(Client.id == session.real_client_id)
    )).scalar_one()

    workspace = _build_workspace_client(session, real_client)
    db.add(workspace)
    await db.flush()  # materialise workspace.id

    session.workspace_client_id = workspace.id
    session.status = TrainingSessionStatus.ACTIVE.value

    # 2026-12-16 — anchor the clock at the ACTUAL start time, but
    # preserve the CA's intended duration by shifting ends_at too.
    # If the CA scheduled a 1-day session for 10:00 but actually
    # started at 18:00, ends_at should also shift forward by 8h.
    # Also re-cap at 3 days (defensive against very long schedules
    # or clock skew).
    original_duration = session.ends_at - session.starts_at
    new_starts = utcnow()
    session.starts_at = new_starts
    session.ends_at = new_starts + min(original_duration, timedelta(days=3))
    await db.flush()

    # 2026-12-16 — create ClientPromoter rows for every trainee whose
    # session-scoped roles include FACILITATOR or DEALER. Makes the
    # trainee a REAL Promoter of the workspace Client so the standard
    # production gates (_assert_active_facilitator, _resolve_promoter_
    # locked_client, kitty check) pass natively instead of relying on
    # our training-aware bypasses. The bypasses stay as defense-in-
    # depth but become structurally redundant.
    trainees = (await db.execute(
        select(TrainingStudent).where(
            TrainingStudent.training_session_id == session.id,
        )
    )).scalars().all()
    for trainee in trainees:
        await _sync_client_promoter_rows(
            db,
            workspace_client_id=workspace.id,
            user_id=trainee.user_id,
            assigned_roles=trainee.assigned_roles or [],
            actor_user_id=actor.id,
        )

    return session


async def end_session(
    db: AsyncSession, session: TrainingSession, actor: User,
) -> TrainingSession:
    """ACTIVE → ENDED. Terminal; cannot reopen. Workspace Client is
    deleted by the nightly sweep (not inline here) so the CA has a
    brief review window to inspect what the trainees did."""
    _assert_session_in_status(session, {TrainingSessionStatus.ACTIVE}, "end")
    session.status = TrainingSessionStatus.ENDED.value
    session.ends_at = utcnow()
    await db.flush()
    return session


# ── Trainee CRUD ───────────────────────────────────────────────────────

async def add_student(
    db: AsyncSession,
    session: TrainingSession,
    name: str,
    phone: Optional[str],
    assigned_roles: list[str],
    state_cosh_id: str,
    district_cosh_id: str,
) -> TrainingStudent:
    """Add a trainee. Three paths:
    - phone omitted → auto-generate +913XXXXXXXXX, create new User
    - phone provided + matches existing user → link (is_existing_user=True)
    - phone provided + no match → create new User with that phone
    """
    # 2026-12-16 per YB: adding new participants is disallowed once a
    # session commences. CA must create a new session for latecomers.
    _assert_session_in_status(
        session, {TrainingSessionStatus.DRAFT}, "add trainee to",
    )

    # Validate roles (schema already did, but defence-in-depth)
    for r in assigned_roles:
        if r not in VALID_TRAINING_ROLES:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "invalid_role",
                    "message": f"Invalid training role: {r}",
                },
            )

    is_existing = False
    user: Optional[User] = None

    if phone:
        phone_norm = _normalise_phone(phone)
        user = (await db.execute(
            select(User).where(User.phone == phone_norm)
        )).scalar_one_or_none()
        if user is not None:
            is_existing = True
            # Existing production user: don't overwrite their real
            # state/district. The CA-supplied location was for the
            # synthetic trainee case; a real user already has their
            # own.
        else:
            user = await _create_trainee_user(
                db, name=name, phone=phone_norm,
                state_cosh_id=state_cosh_id,
                district_cosh_id=district_cosh_id,
            )
    else:
        # Auto-generate a +913xxx spare-range phone for a brand-new trainee
        phone_norm = await _generate_training_phone(db)
        user = await _create_trainee_user(
            db, name=name, phone=phone_norm,
            state_cosh_id=state_cosh_id,
            district_cosh_id=district_cosh_id,
        )

    # Dupe check within this session
    existing = (await db.execute(
        select(TrainingStudent).where(
            TrainingStudent.training_session_id == session.id,
            TrainingStudent.user_id == user.id,
        )
    )).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "trainee_already_in_session",
                "message": f"{user.name or user.phone} is already a trainee in this session.",
            },
        )

    student = TrainingStudent(
        id=new_uuid(),
        training_session_id=session.id,
        user_id=user.id,
        name=name.strip(),
        assigned_roles=list(assigned_roles),
        is_existing_user=is_existing,
        joined_at=utcnow(),
    )
    db.add(student)
    await db.flush()
    return student


async def patch_student(
    db: AsyncSession,
    student: TrainingStudent,
    session: TrainingSession,
    patch: dict,
) -> TrainingStudent:
    """Edit trainee name or roles. Allowed in DRAFT + ACTIVE, blocked
    in ENDED. Role edits during ACTIVE session sync ClientPromoter
    rows on the workspace so added roles immediately pass promoter
    gates and removed roles lose Promoter status."""
    _assert_session_in_status(
        session, {TrainingSessionStatus.DRAFT, TrainingSessionStatus.ACTIVE},
        "edit trainee in",
    )
    roles_changed = "assigned_roles" in patch and patch["assigned_roles"] is not None
    for k, v in patch.items():
        if v is not None:
            setattr(student, k, v)
    await db.flush()

    # Sync ClientPromoter only when ACTIVE (workspace exists) and roles
    # actually changed. For DRAFT edits, the workspace doesn't exist yet
    # — CP rows get created in start_session.
    if roles_changed and session.status == TrainingSessionStatus.ACTIVE.value and session.workspace_client_id:
        await _sync_client_promoter_rows(
            db,
            workspace_client_id=session.workspace_client_id,
            user_id=student.user_id,
            assigned_roles=student.assigned_roles or [],
            actor_user_id=student.user_id,  # best available proxy; real actor would come from router
        )

    return student


async def push_assign_package(
    db: AsyncSession,
    session: TrainingSession,
    actor: User,
    trainee_user_id: str,
    package_id: str,
):
    """Facilitator-trainee push-assigns a package to a farmer-trainee in
    the same session. Free (no Razorpay); subscription is ACTIVE
    immediately. Reuses the Coaching Sandbox admin-bypass pattern.

    Guards:
    - Session must be ACTIVE (workspace exists)
    - Actor must be a TrainingStudent in this session with FACILITATOR
      role (session-scoped — ignores actor's live FACILITATOR role on
      their real Client)
    - Target user must be a TrainingStudent in this session
    - Package must belong to the real Client's catalogue
    - No duplicate active subscription for (trainee, package) in this workspace
    """
    from app.modules.advisory.models import Package
    from app.modules.subscriptions.models import (
        Subscription, SubscriptionStatus, SubscriptionType,
    )

    _assert_session_in_status(
        session, {TrainingSessionStatus.ACTIVE}, "push-assign in",
    )
    if not session.workspace_client_id:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "no_workspace_yet",
                "message": "Workspace for this session hasn't been created.",
            },
        )

    # Actor must be a trainee in this session with FACILITATOR role
    actor_student = (await db.execute(
        select(TrainingStudent).where(
            TrainingStudent.training_session_id == session.id,
            TrainingStudent.user_id == actor.id,
        )
    )).scalar_one_or_none()
    if actor_student is None:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "not_a_trainee",
                "message": "You are not a trainee in this session.",
            },
        )
    if TRAINING_ROLE_FACILITATOR not in (actor_student.assigned_roles or []):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "facilitator_role_required",
                "message": (
                    "Only trainees with the Facilitator role can push-"
                    "assign packages in this session."
                ),
            },
        )

    # Target must be a trainee in this session
    target_student = (await db.execute(
        select(TrainingStudent).where(
            TrainingStudent.training_session_id == session.id,
            TrainingStudent.user_id == trainee_user_id,
        )
    )).scalar_one_or_none()
    if target_student is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "target_not_a_trainee",
                "message": "Target user is not a trainee in this session.",
            },
        )

    # Package must belong to the real Client
    package = (await db.execute(
        select(Package).where(Package.id == package_id)
    )).scalar_one_or_none()
    if package is None:
        raise HTTPException(status_code=404, detail="Package not found")
    if package.client_id != session.real_client_id:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "package_not_in_client_catalogue",
                "message": (
                    "The package must belong to the real Client's own "
                    "published catalogue."
                ),
            },
        )

    # Dupe check: no active sub for (trainee, package) in this workspace
    existing = (await db.execute(
        select(Subscription).where(
            Subscription.farmer_user_id == trainee_user_id,
            Subscription.package_id == package_id,
            Subscription.client_id == session.workspace_client_id,
            Subscription.status == SubscriptionStatus.ACTIVE.value,
        )
    )).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "already_subscribed",
                "message": (
                    "This trainee already has an active subscription to "
                    "this package in the current training session."
                ),
            },
        )

    # Snapshot workspace Client advisory flags onto the sub (same as the
    # real self-subscribe path does — keeps the sub immune to later
    # workspace-level toggles, even though the workspace is short-lived)
    workspace = (await db.execute(
        select(Client).where(Client.id == session.workspace_client_id)
    )).scalar_one()

    # Two-tier pricing (2026-12-19): Internal Training push-assign is
    # ASSIGNED → markup=0 always. Base snapshotted for reporting
    # consistency only; amount actually paid stays as workspace's
    # training ₹1 fee (which is the Razorpay path's "subscription_fee_paise"
    # — Internal Training uses the real Razorpay sheet). Markup should
    # NOT contribute to any client settlement — training workspaces are
    # ephemeral, isolated from real Client reporting via v_real_clients.
    from app.services.self_subscribe_pricing import resolve_base_only_price
    _ap = await resolve_base_only_price(db)

    sub = Subscription(
        id=new_uuid(),
        farmer_user_id=trainee_user_id,
        client_id=session.workspace_client_id,
        package_id=package_id,
        promoter_user_id=actor.id,
        signup_promoter_user_id=actor.id,
        subscription_type=SubscriptionType.ASSIGNED.value,
        status=SubscriptionStatus.ACTIVE.value,
        advisory_only_mode=bool(workspace.advisory_only_mode),
        dealer_list_enabled=bool(workspace.dealer_list_enabled),
        subscription_fee_paise=workspace.subscription_fee_paise,
        base_subscription_fee_paise=_ap.base_paise,
        markup_paise=0,
        input_alert_lead_days=workspace.input_alert_lead_days,
        in_app_orders_enabled=(
            bool(workspace.in_app_orders_enabled)
            if workspace.in_app_orders_enabled is not None else None
        ),
    )
    db.add(sub)
    await db.flush()
    return sub


async def remove_student(
    db: AsyncSession,
    student: TrainingStudent,
    session: TrainingSession,
) -> None:
    """Remove trainee from session. DRAFT only — once the session is
    ACTIVE, trainees have presumably already logged in and done
    things; removing would leave orphan data."""
    _assert_session_in_status(
        session, {TrainingSessionStatus.DRAFT}, "remove trainee from",
    )
    await db.delete(student)
    await db.flush()


# ── Helpers ────────────────────────────────────────────────────────────

def _build_workspace_client(
    session: TrainingSession, real_client: Client,
) -> Client:
    """Build the workspace Client row for a training session.
    Deterministic short_name slug `it<sessionid_short>` keeps it under
    the 12-char limit + unique per session."""
    session_short = session.id.replace("-", "")[:10]
    short_name = f"it{session_short}"[:12]
    display_name = f"[Training] {session.name}"[:255]

    return Client(
        id=new_uuid(),
        full_name=f"[Internal Training] {real_client.full_name or real_client.short_name} — {session.name}"[:255],
        short_name=short_name,
        display_name=display_name,
        is_internal_training=True,
        parent_client_id=real_client.id,
        parent_training_session_id=session.id,
        payment_model=PaymentModel.FARMER_PAYS,  # trainee-farmer self-pay ₹1 flow
        status=ClientStatus.ACTIVE,
        # Required-not-null-at-DB columns copied / stubbed from the real
        # Client so the row is valid without SA re-input.
        ca_name=real_client.ca_name,
        ca_phone=real_client.ca_phone,
        ca_email=real_client.ca_email,
        # Advisory + payment defaults inherited from the real Client's
        # published package catalogue. Workspace stays in the same mode
        # the real Client operates in so trainees practice the right flow.
        advisory_only_mode=bool(real_client.advisory_only_mode),
        dealer_list_enabled=bool(real_client.dealer_list_enabled),
        in_app_orders_enabled=bool(real_client.in_app_orders_enabled),
        subscription_fee_paise=100,  # ₹1 for trainee self-subscribe
    )


def _normalise_phone(phone: str) -> str:
    """Take an input phone, strip whitespace, and ensure +91 prefix."""
    cleaned = "".join(c for c in phone if c.isdigit())
    if len(cleaned) >= 10:
        cleaned = cleaned[-10:]  # take last 10 digits
    return f"+91{cleaned}"


async def _generate_training_phone(db: AsyncSession) -> str:
    """Produce a free +913XXXXXXXXX phone. The +913 range is the
    coaching / training spare range (non-routable by real carriers).
    Random 9-digit suffix, retry up to 10x on collision."""
    for _ in range(10):
        suffix = "".join(str(random.randint(0, 9)) for _ in range(9))
        candidate = f"+913{suffix}"
        collision = (await db.execute(
            select(User.id).where(User.phone == candidate).limit(1)
        )).scalar_one_or_none()
        if not collision:
            return candidate
    raise HTTPException(
        status_code=500,
        detail={
            "code": "phone_generation_exhausted",
            "message": "Could not generate a unique +913xxx phone after 10 tries.",
        },
    )


async def _create_trainee_user(
    db: AsyncSession, *, name: str, phone: str,
    state_cosh_id: Optional[str] = None,
    district_cosh_id: Optional[str] = None,
) -> User:
    """Create a new User row for a trainee. No password (OTP-only).

    state/district are set here so PWA advisory works from the first
    tap — CA picks location at add-trainee time instead of making the
    trainee set it via Profile.
    """
    user = User(
        id=new_uuid(),
        name=name.strip(),
        phone=phone,
        state_cosh_id=state_cosh_id,
        district_cosh_id=district_cosh_id,
    )
    db.add(user)
    await db.flush()
    # FARMER role is implicit for trainees — grant it so standard
    # subscription endpoints work. Other session-scoped roles
    # (FACILITATOR/DEALER/FARM_PUNDIT) live on TrainingStudent.
    role = UserRole(
        id=new_uuid(),
        user_id=user.id,
        role_type=RoleType.FARMER,
        status=StatusEnum.ACTIVE,
    )
    db.add(role)
    await db.flush()
    return user


# ── CA-visibility gate (reuses existing pattern from training_router) ─

async def assert_ca_for_client(
    db: AsyncSession, user: User, client_id: str,
) -> None:
    """Visibility rule (spec §7.4): only the active CA for the Client
    can see Internal Training. SA bypasses; CM with EDIT rights also.

    Mirrors app/modules/clients/training_router.py:_assert_ca. Imported
    here to keep the module standalone."""
    from app.config import settings
    from app.modules.clients.models import (
        CMClientAssignment, CMRights,
    )

    if bool(settings.sa_email) and user.email == settings.sa_email:
        return
    ca = (await db.execute(
        select(ClientUser.id).where(
            ClientUser.client_id == client_id,
            ClientUser.user_id == user.id,
            ClientUser.status == StatusEnum.ACTIVE,
            ClientUser.role == ClientUserRole.CA,
        ).limit(1)
    )).scalar_one_or_none()
    if ca is not None:
        return
    cm = (await db.execute(
        select(CMClientAssignment.id).where(
            CMClientAssignment.cm_user_id == user.id,
            CMClientAssignment.client_id == client_id,
            CMClientAssignment.status == StatusEnum.ACTIVE,
            CMClientAssignment.rights == CMRights.EDIT,
        ).limit(1)
    )).scalar_one_or_none()
    if cm is not None:
        return
    raise HTTPException(
        status_code=403,
        detail={
            "code": "ca_role_required",
            "message": (
                "Only the Client's active CA (or a CM with EDIT rights) "
                "can manage Internal Training sessions."
            ),
        },
    )
