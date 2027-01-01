import re
from datetime import datetime, timedelta, timezone, date
from math import radians, cos, sin, asin, sqrt
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from app.database import get_db
from app.dependencies import get_current_user
from app.modules.platform.models import User
from app.modules.subscriptions.models import (
    Subscription, SubscriptionWaitlist, SubscriptionPool,
    AlertRecipient, PromoterAssignment,
    SubscriptionStatus, SubscriptionType, PromoterType, AssignmentStatus,
    SubscriptionPaymentRequest, FarmerSubscriptionHistory,
    ConditionalAnswer, TriggeredCHAEntry,
)
from app.modules.advisory.models import (
    Package, Parameter, Variable, PackageVariable, Timeline, Practice, Element,
    ConditionalQuestion, PracticeConditional,
)
from app.modules.clients.models import Client, ClientPromoter
from app.modules.advisory.models import PGRecommendation, SPRecommendation, Timeline
from app.modules.platform.models import UserRole, RoleType
from app.modules.orders.models import DealerProfile, OrderItem, OrderItemStatus
from app.modules.clients.models import Client, ClientLocation, ClientStatus
from app.services.i18n_cosh import pick_translation, resolve_names_by_cosh_id
from app.services.bl11_subscription_state import (
    DEALER as BL11_DEALER, FARMER as BL11_FARMER,
    is_self_unsubscribable, validate_transition as validate_sub_transition,
)
from app.services.bl15_reference import (
    client_code_from_short_name, format_reference, parse_sequence,
    reference_prefix, two_digit_year,
)

router = APIRouter(tags=["Subscriptions"])

WAITLIST_EXPIRY_DAYS = 3
PAYMENT_REQUEST_EXPIRY_HOURS = 24   # 2026-05-29: tightened from 72h per the cancel-and-route spec


def _raise_sub_transition(res, status_code: int = 400) -> None:
    """Convert a TransitionResult.allowed=False into an HTTPException
    carrying the stable error_code in the detail payload."""
    raise HTTPException(
        status_code=status_code,
        detail={"error_code": res.error_code, "message": res.message},
    )


def _apply_merge_group(
    *,
    anchor_dt,
    member_dts: dict,
    mg,
) -> list:
    """Phase 2C — rewrite an anchor TL's visible practices to reflect
    the merged shape from a MergeGroup.

    Returns a NEW practices list where:
      - Practices unrelated to the anchor's merged relation are copied
        through unchanged (other relations on the same TL, standalones,
        NON_INPUT rows, etc.).
      - Practices in the anchor's merged relation are REBUILT with new
        relation_role coords that encode the merged Options structure.
      - Members' non-shared residual practices are LIFTED into the
        anchor's relation with adjusted coords. Their `id` remains
        stable so orders + acks reference the original practice row.

    Merged shape produced (part indexing 1-based):
      Part 1  = OR head — one Option per shared identity + one compound
                fallback Option (concatenated non-shared residuals).
      Part 2+ = one Part per shared singleton (outer AND alongside OR).
    """
    from app.services.bl03_deduplication import PracticeStub

    # Build a lookup across anchor + members so we can find any lifted
    # practice by its id.
    all_practices_by_id = {p.id: p for p in anchor_dt.visible_practices}
    for mdt in member_dts.values():
        for p in mdt.visible_practices:
            all_practices_by_id[p.id] = p

    # Identify the anchor's relation id — the one being merged.
    anchor_rid = mg.anchor_relation_id

    # 1. Copy through everything NOT in the merged relation.
    out: list = [
        p for p in anchor_dt.visible_practices
        if p.relation_id != anchor_rid
    ]

    # 2. Rebuild Part 1: OR options.
    options = mg.build_merged_options()
    # If there's only one Option (e.g., every identity shared, no
    # residuals), fall back to a degenerate AND — the "OR" of one
    # option means "just apply it." relation_type still says OR for
    # backward compat with the PWA's OR renderer.
    outer_relation_type = "OR" if len(options) > 1 else "AND"
    for opt_idx, opt_pids in enumerate(options, start=1):
        for pos_idx, pid in enumerate(opt_pids, start=1):
            base = all_practices_by_id.get(pid)
            if not base:
                continue
            out.append(PracticeStub(
                id=base.id, l0_type=base.l0_type,
                l1_type=base.l1_type, l2_type=base.l2_type,
                display_order=base.display_order,
                is_special_input=base.is_special_input,
                relation_id=anchor_rid,
                relation_role=f"PART_1__OPT_{opt_idx}__POS_{pos_idx}",
                relation_type=outer_relation_type,
                elements=base.elements,
                frequency_days=base.frequency_days,
            ))

    # 3. Rebuild Part 2+: shared singletons — each singleton becomes
    #    its own Part.
    next_part = 2
    for pid in mg.shared_singleton_practice_ids:
        base = all_practices_by_id.get(pid)
        if not base:
            continue
        out.append(PracticeStub(
            id=base.id, l0_type=base.l0_type,
            l1_type=base.l1_type, l2_type=base.l2_type,
            display_order=base.display_order,
            is_special_input=base.is_special_input,
            relation_id=anchor_rid,
            relation_role=f"PART_{next_part}__OPT_1__POS_1",
            # The presence of a singleton Part alongside an OR Part
            # makes the outer relation an AND-of-OR-and-singleton
            # shape. Report AND at the top-level so the PWA's
            # multi-Part renderer takes over.
            relation_type="AND",
            elements=base.elements,
            frequency_days=base.frequency_days,
        ))
        next_part += 1
    # When singletons exist, the outer relation type should be AND
    # (Part-level joiner). Retag the head-Part practices we just
    # emitted.
    if mg.shared_singleton_practice_ids:
        for p in out:
            if p.relation_id == anchor_rid and p.relation_role and p.relation_role.startswith("PART_1__"):
                p.relation_type = "AND"

    return out


def _is_frequency_due_today(frequency_days, timeline_from_date, today_date) -> bool:
    """Frequency-based practice display filter.

    For a frequency-based practice, returns True only on prescribed application
    days within the timeline window. Day numbering is 1-based from timeline start.
    With frequency_days = 2, the practice appears on Days 1, 3, 5, ... (offset 0).
    Formula: (day_in_timeline - 1) % frequency_days == 0.

    Returns True for non-frequency practices (treat as always-due if in window),
    so this can be used as a uniform post-BL-04 filter.
    """
    if not frequency_days or frequency_days < 1:
        return True
    if timeline_from_date is None:
        return True
    day_in_timeline = (today_date - timeline_from_date).days + 1  # 1-based
    if day_in_timeline < 1:
        return False
    return (day_in_timeline - 1) % frequency_days == 0


# ── Subscription Pool (CA) ─────────────────────────────────────────────────────

class PoolPurchase(BaseModel):
    units: int


# NOTE: the free POST /client/{id}/subscription-pool/purchase endpoint
# was removed in Phase B (2026-05-04 commit d5e7b1a93f28). Pool top-ups
# now flow exclusively through Razorpay — see /payment/create-order and
# /payment/verify below. The PoolPurchase model is retained because
# legacy pytest fixtures may still import it; it is no longer used by
# any route handler.


@router.get("/client/{client_id}/subscription-pool/balance")
async def get_pool_balance(
    client_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.services.promoter_pool import is_enterprise_licensed
    from app.modules.subscriptions.models import EnterpriseLicense

    balance = await _get_pool_balance(db, client_id)
    el_active = await is_enterprise_licensed(db, client_id)
    enterprise_to_date = None
    if el_active:
        lic = (await db.execute(
            select(EnterpriseLicense).where(
                EnterpriseLicense.client_id == client_id,
                EnterpriseLicense.status == "ACTIVE",
            )
        )).scalar_one_or_none()
        if lic is not None:
            enterprise_to_date = lic.to_date
    return {
        "client_id": client_id,
        "available_units": balance,
        # `balance` alias kept for the historical Client Portal shape;
        # the page reads `r.data.balance`. Both keys now mean the same
        # raw on-pool number (purchased - consumed), unaffected by the
        # EL flag. The frontend should branch on `unlimited` for what
        # to display.
        "balance": balance,
        "unlimited": el_active,
        "enterprise_to_date": enterprise_to_date,
    }


@router.get("/client/{client_id}/subscription-pool/summary")
async def get_pool_summary(
    client_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Lifetime rollup for the CA Subscriptions page — three headline
    numbers that stay uniform whether units came in via Razorpay top-up
    or an SA grant. `purchased_total` sums every SubscriptionPool row.
    `consumed_total` is *net* — gross assignments (consumed) minus
    refunds — so it reconciles cleanly with the pool math the CA sees:
        purchased − currently-allocated − consumed = available.
    Without this net-out, the same 2-unit refund shows up twice on
    screen (once in the promoter's rebounded balance, once as a
    stubborn "consumed" figure) and the arithmetic looks broken.
    `active_subscriptions` counts live Subscription rows (soft-delete
    already filtered by the session listener)."""
    from app.modules.subscriptions.promoter_allocation_models import PromoterAllocation

    purchased_total = (await db.execute(
        select(func.coalesce(func.sum(SubscriptionPool.units_purchased), 0))
        .where(SubscriptionPool.client_id == client_id)
    )).scalar() or 0

    consumed_gross = (await db.execute(
        select(func.coalesce(func.sum(PromoterAllocation.consumed_total), 0))
        .where(PromoterAllocation.client_id == client_id)
    )).scalar() or 0

    refunded_total = (await db.execute(
        select(func.coalesce(func.sum(PromoterAllocation.refunded_total), 0))
        .where(PromoterAllocation.client_id == client_id)
    )).scalar() or 0

    active_subscriptions = (await db.execute(
        select(func.count(Subscription.id))
        .where(
            Subscription.client_id == client_id,
            Subscription.status == SubscriptionStatus.ACTIVE,
        )
    )).scalar() or 0

    return {
        "client_id": client_id,
        "purchased_total": int(purchased_total),
        "consumed_total": int(consumed_gross) - int(refunded_total),
        "consumed_gross": int(consumed_gross),
        "refunded_total": int(refunded_total),
        "active_subscriptions": int(active_subscriptions),
    }


@router.get("/client/{client_id}/subscription-pool/history")
async def get_pool_history(
    client_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Date-wise ledger of every units-in event for the CA subscriptions
    page. Includes both Razorpay top-ups (razorpay_* columns populated)
    and SA-side grants (razorpay_* NULL, `note` carries the invoice /
    PO reference). Per user 2026-07-14: don't distinguish source here —
    it's just a purchase history."""
    rows = (await db.execute(
        select(SubscriptionPool)
        .where(SubscriptionPool.client_id == client_id)
        .order_by(SubscriptionPool.purchased_at.desc())
    )).scalars().all()
    return [
        {
            "id": r.id,
            "purchased_at": r.purchased_at,
            "units_purchased": int(r.units_purchased),
            "amount_paid_paise": r.amount_paid_paise,
            "note": r.note,
        }
        for r in rows
    ]


@router.get("/client/{client_id}/subscription-pool/can-assign")
async def get_pool_can_assign(
    client_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Phase C — proactive guard for the promoter PWA flow.

    Returns whether the *current_user as promoter* is allowed to start
    a new assignment for this client. Gates on the promoter's personal
    allocation balance (Phase C model), not the company-wide pool. The
    PWA uses this on company-select so promoters don't waste a full
    BL-01 walk only to be rejected at the final step.
    """
    from app.services.promoter_pool import get_promoter_balance
    balance = await get_promoter_balance(db, client_id, current_user.id)
    return {
        "client_id": client_id,
        "available_units": balance,   # promoter's own balance, not company's
        "can_assign": balance > 0,
    }


@router.get("/client/{client_id}/subscription-pool/quote")
async def get_pool_quote(
    client_id: str,
    units: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Phase A.1 — preview pricing for a pool top-up.

    Returns gross / discount / total in paise (integers, never float).
    Formula: Total = [N × 199] − [0.5 × N^1.4887593].

    The Client Portal calls this on every change of the unit count to
    show a live "you save ₹X / total ₹Y" preview before the CA confirms
    the purchase. No DB writes; safe to call repeatedly.
    """
    from app.services.subscription_pricing import (
        MAX_UNITS, MIN_UNITS, quote_for,
    )
    from app.config import settings as _s
    # Advisory-Only Mode (2026-09-16): when the client has a flat-fee
    # override set, skip the volume-discount formula. See scoping §10.
    client_row = await db.get(Client, client_id)
    fee_override = client_row.subscription_fee_paise if client_row else None
    per_unit_paise = fee_override if fee_override is not None else _s.subscription_amount_paise
    try:
        q = quote_for(units, per_unit_paise_override=fee_override)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    return {
        "client_id": client_id,
        "units": q.units,
        "per_unit_gross_paise": per_unit_paise,
        "gross_paise": q.gross_paise,
        "discount_paise": q.discount_paise,
        "total_paise": q.total_paise,
        "per_unit_effective_paise": q.per_unit_effective_paise,
        "min_units": MIN_UNITS,
        "max_units": MAX_UNITS,
        # Convenience strings for direct display (rupees with 2 decimals).
        "gross_rupees": f"{q.gross_paise / 100:.2f}",
        "discount_rupees": f"{q.discount_paise / 100:.2f}",
        "total_rupees": f"{q.total_paise / 100:.2f}",
        # Flag for the CA-portal preview UI to render "No bulk discount —
        # flat pricing" instead of the discount tier breakdown.
        "flat_pricing": fee_override is not None,
    }


# ── Phase C: Per-promoter allocations ──────────────────────────────────────────

class PromoterAllocateRequest(BaseModel):
    units: int


@router.get("/client/{client_id}/promoter-allocations")
async def list_promoter_allocations(
    client_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """CA-side — list every promoter who has an allocation row for
    this company along with their current balance and audit totals."""
    from app.modules.subscriptions.promoter_allocation_models import PromoterAllocation
    from app.modules.subscriptions.models import EnterpriseLicense
    from app.services.promoter_pool import (
        get_company_unallocated_balance, is_enterprise_licensed,
    )

    # 2026-07-14: filter to promoters who are still marked is_promoter=True
    # on their ClientPromoter row. Before `revoke_promoter` learned to
    # auto-reclaim (also today), a revoked promoter could leave a
    # non-zero units_balance stranded on their PromoterAllocation row —
    # the row would keep depressing the company unallocated balance
    # while the promoter could no longer assign. The revoke path now
    # reclaims first, and this EXISTS is the belt.
    #
    # EXISTS (not JOIN) because ClientPromoter is unique on
    # (client_id, user_id, promoter_type), so a user who is both
    # Dealer and Facilitator for the same client has two rows.
    # A JOIN duplicates the PromoterAllocation output row; EXISTS
    # returns each PromoterAllocation exactly once regardless of
    # how many active promoter_types the user holds.
    cp_active_subq = (
        select(ClientPromoter.id).where(
            ClientPromoter.user_id == PromoterAllocation.promoter_user_id,
            ClientPromoter.client_id == PromoterAllocation.client_id,
            ClientPromoter.is_promoter == True,  # noqa: E712
        )
    ).exists()
    rows = (await db.execute(
        select(PromoterAllocation, User)
        .join(User, User.id == PromoterAllocation.promoter_user_id)
        .where(
            PromoterAllocation.client_id == client_id,
            cp_active_subq,
        )
        .order_by(User.name)
    )).all()

    company_unallocated = await get_company_unallocated_balance(db, client_id)
    el_active = await is_enterprise_licensed(db, client_id)
    enterprise_to_date = None
    if el_active:
        lic = (await db.execute(
            select(EnterpriseLicense).where(
                EnterpriseLicense.client_id == client_id,
                EnterpriseLicense.status == "ACTIVE",
            )
        )).scalar_one_or_none()
        if lic is not None:
            enterprise_to_date = lic.to_date

    return {
        "client_id": client_id,
        "company_unallocated_balance": company_unallocated,
        "unlimited": el_active,
        "enterprise_to_date": enterprise_to_date,
        "promoters": [
            {
                "promoter_user_id": user.id,
                "promoter_name": user.name,
                "promoter_phone": user.phone,
                "units_balance": int(alloc.units_balance),
                "allocated_total": int(alloc.allocated_total),
                "reclaimed_total": int(alloc.reclaimed_total),
                "consumed_total": int(alloc.consumed_total),
                "refunded_total": int(alloc.refunded_total or 0),
            }
            for alloc, user in rows
        ],
    }


@router.post(
    "/client/{client_id}/promoter-allocations/{promoter_user_id}/allocate",
    status_code=201,
)
async def allocate_to_promoter_endpoint(
    client_id: str,
    promoter_user_id: str,
    request: PromoterAllocateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """CA action — give `units` to a specific promoter, drawn from the
    company's unallocated balance. Lazy-creates the allocation row on
    first call. Returns 422 if the company doesn't have enough
    unallocated units."""
    from app.services.promoter_pool import (
        allocate_to_promoter, get_promoter_balance,
    )
    try:
        row = await allocate_to_promoter(
            db, client_id=client_id,
            promoter_user_id=promoter_user_id,
            units=request.units,
        )
        await db.commit()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    return {
        "promoter_user_id": promoter_user_id,
        "units_balance": int(row.units_balance),
        "allocated_total": int(row.allocated_total),
    }


@router.post(
    "/client/{client_id}/promoter-allocations/{promoter_user_id}/reclaim",
    status_code=200,
)
async def reclaim_from_promoter_endpoint(
    client_id: str,
    promoter_user_id: str,
    request: PromoterAllocateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """CA action — pull `units` back from a promoter into the company
    unallocated balance. Cannot exceed the promoter's current balance
    (already-consumed units are not reclaimable)."""
    from app.services.promoter_pool import reclaim_from_promoter
    try:
        row = await reclaim_from_promoter(
            db, client_id=client_id,
            promoter_user_id=promoter_user_id,
            units=request.units,
        )
        await db.commit()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    return {
        "promoter_user_id": promoter_user_id,
        "units_balance": int(row.units_balance),
        "reclaimed_total": int(row.reclaimed_total),
    }


@router.get("/promoter/me/allocations")
async def my_promoter_allocations(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Promoter-side — current_user sees their own allocation rows
    across all companies that have allocated to them.

    EL surfacing (2026-05-30): also includes clients where the
    current user has an ACTIVE Dealer/Facilitator binding AND the
    client has an active Enterprise Licence — even if no
    PromoterAllocation row exists. Such rows return
    `unlimited: true`, `enterprise_to_date: <date>`, and a sentinel
    units_balance (`ENTERPRISE_UNLIMITED_BALANCE`) so the existing
    Dealer picker's `units_balance > 0` filter naturally includes
    them.
    """
    from app.modules.subscriptions.promoter_allocation_models import PromoterAllocation
    from app.modules.subscriptions.models import EnterpriseLicense
    from app.modules.clients.models import Client, ClientPromoter
    from app.services.promoter_pool import ENTERPRISE_UNLIMITED_BALANCE
    from datetime import date as _date

    today = _date.today()

    alloc_rows = (await db.execute(
        select(PromoterAllocation, Client)
        .join(Client, Client.id == PromoterAllocation.client_id)
        .where(PromoterAllocation.promoter_user_id == current_user.id)
        .order_by(Client.display_name)
    )).all()

    # Also pull EL clients the user is bound to but has no allocation
    # row for. We union by client_id to avoid double-counting.
    seen_client_ids = {client.id for _, client in alloc_rows}
    el_rows = (await db.execute(
        select(EnterpriseLicense, Client)
        .join(Client, Client.id == EnterpriseLicense.client_id)
        .join(ClientPromoter, ClientPromoter.client_id == Client.id)
        .where(
            EnterpriseLicense.status == "ACTIVE",
            EnterpriseLicense.from_date <= today,
            EnterpriseLicense.to_date >= today,
            ClientPromoter.user_id == current_user.id,
            ClientPromoter.status == "ACTIVE",
        )
        .order_by(Client.display_name)
    )).all()
    el_by_client = {client.id: lic for lic, client in el_rows}

    out = []
    for alloc, client in alloc_rows:
        lic = el_by_client.get(client.id)
        if lic is not None:
            out.append({
                "client_id": client.id,
                "client_name": client.display_name or client.full_name,
                "units_balance": ENTERPRISE_UNLIMITED_BALANCE,
                "allocated_total": int(alloc.allocated_total),
                "reclaimed_total": int(alloc.reclaimed_total),
                "consumed_total": int(alloc.consumed_total),
                "unlimited": True,
                "enterprise_to_date": lic.to_date,
            })
        else:
            out.append({
                "client_id": client.id,
                "client_name": client.display_name or client.full_name,
                "units_balance": int(alloc.units_balance),
                "allocated_total": int(alloc.allocated_total),
                "reclaimed_total": int(alloc.reclaimed_total),
                "consumed_total": int(alloc.consumed_total),
                "unlimited": False,
                "enterprise_to_date": None,
            })

    for lic, client in el_rows:
        if client.id in seen_client_ids:
            continue   # already merged above
        out.append({
            "client_id": client.id,
            "client_name": client.display_name or client.full_name,
            "units_balance": ENTERPRISE_UNLIMITED_BALANCE,
            "allocated_total": 0,
            "reclaimed_total": 0,
            "consumed_total": 0,
            "unlimited": True,
            "enterprise_to_date": lic.to_date,
        })

    out.sort(key=lambda r: (r["client_name"] or "").lower())
    return out


# ── F-P Assign-Package-to-Farmer: B1 read-side ────────────────────────────────
# 2026-05-29. Powers the PWA flow where a Facilitator-Promoter locked to one
# Client assigns a Package to a farmer from their kitty. Design lock in
# memory/project_rootstalk_fp_assign_package_design.md.

async def _resolve_promoter_locked_client(db: AsyncSession, user: User) -> Client:
    """Resolve the F-P's unique ACTIVE Facilitator-Promoter binding.

    A Facilitator with `is_promoter=True` is exclusive per spec §11.2 —
    one Client at a time. This helper enforces that invariant on every
    F-P-side read so the rest of the flow can derive `client_id`
    server-side instead of trusting the frontend.

    2026-12-16 — Internal Training short-circuit: when the caller is
    a trainee in an ACTIVE session, the training workspace Client IS
    the locked Client. Returns it early so every promoter-facing
    endpoint (kitty, farmers, crops, packages, initiate) treats the
    workspace as the F-P binding without real ClientPromoter rows.
    """
    from app.modules.internal_training.service import is_in_active_training_session
    training_sess = await is_in_active_training_session(db, user.id)
    if training_sess is not None and training_sess.workspace_client_id:
        workspace = (await db.execute(
            select(Client).where(Client.id == training_sess.workspace_client_id)
        )).scalar_one()
        return workspace

    from app.modules.clients.models import ClientPromoter, ClientStatus
    rows = (await db.execute(
        select(ClientPromoter, Client)
        .join(Client, Client.id == ClientPromoter.client_id)
        .where(
            ClientPromoter.user_id == user.id,
            ClientPromoter.promoter_type == "FACILITATOR",
            ClientPromoter.is_promoter.is_(True),
            ClientPromoter.status == "ACTIVE",
            Client.status == ClientStatus.ACTIVE,
        )
    )).all()
    if not rows:
        raise HTTPException(status_code=403, detail={
            "code": "not_a_promoter",
            "message": "You are not currently a Promoter for any company.",
        })
    if len(rows) > 1:
        raise HTTPException(status_code=500, detail={
            "code": "multiple_promoter_links",
            "message": "Data integrity: more than one ACTIVE Facilitator-Promoter link.",
        })
    return rows[0][1]


async def _resolve_promoter_at_client(
    db: AsyncSession, user: User, client_id: str,
) -> Client:
    """Dealer parity helper (2026-05-30). Verify the user has an ACTIVE
    ClientPromoter binding (any role) at the supplied client_id and
    the client itself is ACTIVE; return the Client.

    Dealer-Promoters are multi-client by design — they can carry kitties
    at several companies simultaneously, so the F-P §11.2 exclusivity
    check doesn't apply. F-Ps trying to use a client_id other than
    their locked binding naturally fail this check (no ACTIVE
    ClientPromoter at the wrong client), so the same endpoint can
    safely serve both roles when client_id is supplied.

    2026-12-17 — Internal Training short-circuit. A trainee-facilitator
    reaches the legacy Promoter Training flow (via
    /promoter/training/available-clients, bridged at
    training_router.py:499) with `client_id = session.real_client_id`.
    Their ClientPromoter row lives on the workspace Client, not on the
    real parent, so the strict query above 403s. Treat the trainee's
    workspace binding as the effective binding at the real parent;
    return the workspace Client so downstream `resolve_package_client_id`
    maps back to the parent for actual Package reads.
    """
    from app.modules.clients.models import ClientPromoter, ClientStatus
    from app.modules.internal_training.service import (
        is_in_active_training_session,
    )
    training_sess = await is_in_active_training_session(db, user.id)
    if (
        training_sess is not None
        and training_sess.real_client_id == client_id
        and training_sess.workspace_client_id
    ):
        workspace = (await db.execute(
            select(Client).where(Client.id == training_sess.workspace_client_id)
        )).scalar_one_or_none()
        if workspace is not None:
            return workspace

    row = (await db.execute(
        select(ClientPromoter, Client)
        .join(Client, Client.id == ClientPromoter.client_id)
        .where(
            ClientPromoter.user_id == user.id,
            ClientPromoter.client_id == client_id,
            ClientPromoter.status == "ACTIVE",
            Client.status == ClientStatus.ACTIVE,
        )
    )).first()
    if row is None:
        raise HTTPException(status_code=403, detail={
            "code": "not_a_promoter_at_client",
            "message": "You don't have an active Promoter binding at this company.",
        })
    return row[1]


@router.get("/promoter/me/kitty")
async def my_kitty(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """F-P assignment-flow gate. Returns the F-P's locked Client +
    available `units_balance`. The PWA calls this on tap-into-flow and
    after every assignment; balance=0 is the signal to show the
    'no subscriptions available' empty state and block phone entry.

    EL flag (2026-05-30): when the locked Client has an active
    Enterprise Licence, `unlimited` is True and `enterprise_to_date`
    carries the closure date so the PWA can render "Unlimited ·
    closes 15 Jan" instead of a number."""
    from app.services.promoter_pool import (
        ENTERPRISE_UNLIMITED_BALANCE, get_promoter_balance, is_enterprise_licensed,
    )
    from app.modules.subscriptions.models import EnterpriseLicense
    client = await _resolve_promoter_locked_client(db, current_user)

    # 2026-12-16 — Internal Training workspaces get unlimited kitty.
    # The workspace Client has no real PromoterAllocation rows; the
    # training push-assign path bypasses quota consumption anyway.
    # Showing unlimited here unblocks the PWA's "assign advisory"
    # flow so the trainee-facilitator can proceed past the kitty gate.
    if client.is_internal_training:
        return {
            "client_id": client.id,
            "client_short_name": client.short_name,
            "client_display_name": client.display_name or client.full_name,
            "units_balance": ENTERPRISE_UNLIMITED_BALANCE,
            "unlimited": True,
            "enterprise_to_date": None,
        }

    balance = await get_promoter_balance(db, client.id, current_user.id)
    unlimited = balance == ENTERPRISE_UNLIMITED_BALANCE and await is_enterprise_licensed(db, client.id)
    enterprise_to_date = None
    if unlimited:
        lic = (await db.execute(
            select(EnterpriseLicense).where(
                EnterpriseLicense.client_id == client.id,
                EnterpriseLicense.status == "ACTIVE",
            )
        )).scalar_one_or_none()
        if lic:
            enterprise_to_date = lic.to_date
    return {
        "client_id": client.id,
        "client_short_name": client.short_name,
        "client_display_name": client.display_name or client.full_name,
        "units_balance": balance,
        "unlimited": unlimited,
        "enterprise_to_date": enterprise_to_date,
    }


@router.get("/promoter/me/pending-assignments")
async def my_pending_assignments(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """F-P B4 (2026-05-29) — list this promoter's own PENDING sends.

    Powers the Pending-sent list in the PWA. Each row is decorated with
    farmer name + phone + crop + package name + assigned_at +
    hours_remaining_for_farmer (72h from assigned_at, per the B3
    auto-expire window). Cancel happens via
    DELETE /promoter/assignments/{id}; the PWA refreshes this list
    afterwards.

    Returns only PENDING_FARMER_APPROVAL rows for the current user —
    not gated on the F-P binding (a Dealer-Promoter or a former F-P
    can still see what they have outstanding)."""
    from app.tasks.assignment_expiry import EXPIRY_HOURS

    rows = (await db.execute(
        select(PromoterAssignment, Subscription, Package)
        .join(Subscription, Subscription.id == PromoterAssignment.subscription_id)
        .join(Package, Package.id == Subscription.package_id)
        .where(
            PromoterAssignment.promoter_user_id == current_user.id,
            PromoterAssignment.status == AssignmentStatus.PENDING_FARMER_APPROVAL,
        )
        .order_by(PromoterAssignment.assigned_at.desc())
    )).all()

    if not rows:
        return []

    farmer_ids = {sub.farmer_user_id for _, sub, _ in rows}
    farmers_by_id = {
        u.id: u for u in (await db.execute(
            select(User).where(User.id.in_(farmer_ids))
        )).scalars().all()
    }

    now = datetime.now(timezone.utc)
    out = []
    for assignment, sub, pkg in rows:
        farmer = farmers_by_id.get(sub.farmer_user_id)
        # `assigned_at` is timezone-aware on insert; defensive .replace
        # keeps the math safe if a legacy row lacks tzinfo.
        aa = assignment.assigned_at
        if aa.tzinfo is None:
            aa = aa.replace(tzinfo=timezone.utc)
        hours_elapsed = (now - aa).total_seconds() / 3600.0
        hours_remaining = max(0.0, EXPIRY_HOURS - hours_elapsed)
        out.append({
            "assignment_id": assignment.id,
            "subscription_id": sub.id,
            "client_id": sub.client_id,
            "package_id": pkg.id,
            "package_name": pkg.name,
            "crop_cosh_id": pkg.crop_cosh_id,
            "farmer_user_id": sub.farmer_user_id,
            "farmer_name": farmer.name if farmer else None,
            "farmer_phone": farmer.phone if farmer else None,
            "assigned_at": assignment.assigned_at,
            "hours_remaining": round(hours_remaining, 1),
        })
    return out


@router.get("/promoter/farmers/{phone}/locations")
async def promoter_farmer_locations(
    phone: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List a farmer's locations for an F-P about to assign a package.

    V1: each User has one primary location (state + district +
    sub_district on the User row); returned as a one-element list so
    the PWA can treat the response uniformly when real multi-location
    support lands. Refuses if the farmer hasn't registered."""
    await _resolve_promoter_locked_client(db, current_user)  # gate
    from app.modules.auth.service import get_user_by_phone
    from app.modules.coaching.service import (
        get_coaching_student_for_user, normalise_phone,
    )
    from app.modules.internal_training.service import (
        is_in_active_training_session, is_phone_in_same_training_session,
    )

    # 2026-12-16 — Internal Training: scope farmer lookup to trainees
    # in the same session. Blocks accidental PII leak if the trainee-
    # facilitator types a real farmer's phone. Self-lookup passes
    # because the trainee IS a session member.
    training_sess = await is_in_active_training_session(db, current_user.id)
    if training_sess is not None:
        if not await is_phone_in_same_training_session(db, current_user.id, phone):
            raise HTTPException(
                status_code=404,
                detail="Farmer not registered. Ask them to install the RootsTalk app first.",
            )

    # Coaching Sandbox — silence non-self lookups (see
    # /promoter/farmer-lookup for rationale).
    coaching_student = await get_coaching_student_for_user(db, current_user.id)
    if coaching_student is not None:
        if normalise_phone(phone) != normalise_phone(coaching_student.approved_phone):
            raise HTTPException(
                status_code=404,
                detail="Farmer not registered. Ask them to install the RootsTalk app first.",
            )

    farmer = await get_user_by_phone(db, phone)
    if not farmer:
        raise HTTPException(
            status_code=404,
            detail="Farmer not registered. Ask them to install the RootsTalk app first.",
        )
    return [{
        "label": "primary",
        "state_cosh_id": farmer.state_cosh_id,
        "district_cosh_id": farmer.district_cosh_id,
        "sub_district_cosh_id": farmer.sub_district_cosh_id,
    }]


@router.get("/promoter/crops")
async def promoter_crops(
    district_cosh_id: str,
    client_id: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Crops served by the promoter's Client in the given District.

    F-P (no `client_id`): server-derived from the locked binding.
    Dealer (with `client_id`): caller chooses among the companies they
    have an ACTIVE ClientPromoter binding at. Either way, no
    `payment_model` filter — promoter assignment works for both
    FARMER_PAYS and COMPANY_PAYS clients (only farmer-side discovery
    hides COMPANY_PAYS).
    """
    from app.modules.advisory.models import PackageLocation, PackageStatus
    from app.modules.sync.models import CoshCoreItem
    from app.services.cosh_crop_view import get_measure_for_biological_name
    from app.services.training import resolve_package_client_id
    if client_id is None:
        client = await _resolve_promoter_locked_client(db, current_user)
    else:
        client = await _resolve_promoter_at_client(db, current_user, client_id)
    # Training children don't own Packages — practise against the
    # parent's real content. resolve_package_client_id returns the
    # input for real clients (passthrough) and parent_client_id
    # for training children.
    pkg_client_id = await resolve_package_client_id(db, client.id)
    result = await db.execute(
        select(Package.crop_cosh_id)
        .join(PackageLocation, PackageLocation.package_id == Package.id)
        .where(
            Package.client_id == pkg_client_id,
            Package.status == PackageStatus.ACTIVE,
            PackageLocation.district_cosh_id == district_cosh_id,
        )
        .distinct()
    )
    crop_ids = list(result.scalars().all())
    if not crop_ids:
        return []
    lang = current_user.language_code or "en"
    name_rows = (await db.execute(
        select(CoshCoreItem.cosh_id, CoshCoreItem.translations)
        .where(CoshCoreItem.cosh_id.in_(crop_ids))
    )).all()
    name_by_id: dict[str, str | None] = {}
    for cosh_id, translations in name_rows:
        if isinstance(translations, dict):
            name_by_id[cosh_id] = pick_translation(translations, lang, "")
        else:
            name_by_id[cosh_id] = None
    # 2026-05-30 — surface the per-crop AREA_WISE / PLANT_WISE measure
    # so the Promoter PWA can render the right input (acres vs plants
    # + planting year) automatically instead of asking the Promoter
    # to choose. The measure is intrinsic to the crop in Cosh.
    measure_by_id: dict[str, str | None] = {}
    for cid in crop_ids:
        measure_by_id[cid] = await get_measure_for_biological_name(db, cid)
    return [
        {
            "crop_cosh_id": c,
            "name": name_by_id.get(c),
            "measure": measure_by_id.get(c),
        }
        for c in crop_ids
    ]


@router.get("/promoter/packages/guided-step")
async def promoter_guided_step(
    crop_cosh_id: str,
    district_cosh_id: str,
    answers: str = "",
    client_id: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Promoter-side P-V resolver. Delegates to the same BL-01
    elimination engine as `/farmer/packages/guided-step`. F-P (no
    `client_id`): derived from the locked binding. Dealer (with
    `client_id`): caller supplies and the ACTIVE-binding gate
    enforces they're a promoter at that company."""
    if client_id is None:
        client = await _resolve_promoter_locked_client(db, current_user)
    else:
        client = await _resolve_promoter_at_client(db, current_user, client_id)
    return await guided_elimination_step(
        crop_cosh_id=crop_cosh_id,
        district_cosh_id=district_cosh_id,
        client_id=client.id,
        answers=answers,
        db=db,
        current_user=current_user,
    )


# ── Phase B: Razorpay-backed pool top-up ───────────────────────────────────────

class PoolPaymentCreateOrder(BaseModel):
    units: int


class PoolPaymentVerify(BaseModel):
    units: int
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


@router.post("/client/{client_id}/subscription-pool/payment/create-order")
async def create_pool_payment_order(
    client_id: str,
    request: PoolPaymentCreateOrder,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Phase B.2 — start a Razorpay checkout for a pool top-up.

    Server computes the quote (never trust client-side amount), creates
    a Razorpay order at that amount, returns the bits the Razorpay JS
    SDK needs. NO SubscriptionPool row is written here — that happens
    only after `/payment/verify` confirms the signature.
    """
    from app.services.payment_service import create_pool_topup_order
    from app.services.subscription_pricing import quote_for

    # Coaching Sandbox — coaching workspaces are pre-seeded with a
    # starter pool at approval time and can't top up more. This is
    # deliberate: the sandbox is for practice, not billing. Real
    # clients unaffected.
    from app.modules.coaching.service import get_coaching_student_for_workspace
    if await get_coaching_student_for_workspace(db, client_id) is not None:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "coaching_pool_topup_disabled",
                "message": (
                    "Purchasing new subscription units is disabled in a "
                    "coaching workspace. Your workspace was pre-loaded "
                    "with practice units."
                ),
            },
        )

    # Advisory-Only Mode flat-fee override (2026-09-16). Same logic as
    # the quote endpoint above.
    _client_row = await db.get(Client, client_id)
    _fee_override = _client_row.subscription_fee_paise if _client_row else None
    try:
        q = quote_for(request.units, per_unit_paise_override=_fee_override)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    # Receipt: short, unique-ish, traceable. Razorpay caps at 40 chars.
    receipt = f"pool-{client_id[:8]}-{request.units}"[:40]
    return create_pool_topup_order(
        receipt=receipt,
        amount_paise=q.total_paise,
        units=q.units,
        client_id=client_id,
    )


@router.post("/client/{client_id}/subscription-pool/payment/verify")
async def verify_pool_payment(
    client_id: str,
    request: PoolPaymentVerify,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Phase B.2 — verify Razorpay signature and add units to the pool.

    Defence-in-depth checks:
      1. Razorpay signature matches the secret-keyed HMAC.
      2. Server re-computes the quote for `units` and asserts it equals
         the original Razorpay order amount (rejects tampering between
         create-order and verify).
      3. Idempotency: refuse to write a second pool row for the same
         razorpay_order_id (partial unique index also enforces this at
         the DB level).
    """
    from app.services.payment_service import (
        fetch_order_amount_paise, verify_payment_signature,
    )
    from app.services.subscription_pricing import quote_for

    # Coaching Sandbox — defence-in-depth. create-order refuses for
    # coaching workspaces so verify shouldn't be reachable, but if a
    # stale Razorpay callback lands here, refuse the credit rather
    # than adding units to a coaching pool via a live-payment path.
    from app.modules.coaching.service import get_coaching_student_for_workspace
    if await get_coaching_student_for_workspace(db, client_id) is not None:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "coaching_pool_topup_disabled",
                "message": (
                    "Coaching workspace pools are seeded at approval "
                    "time and cannot receive Razorpay top-ups."
                ),
            },
        )

    if not verify_payment_signature(
        request.razorpay_order_id,
        request.razorpay_payment_id,
        request.razorpay_signature,
    ):
        raise HTTPException(
            status_code=400,
            detail="Payment verification failed — invalid signature",
        )

    # Advisory-Only Mode flat-fee override (2026-09-16). Re-computed
    # here from the current Client value; must match whatever was used
    # at create-order time. If the SA flipped the flag between order
    # and verify (edge case), the amount-mismatch check below catches
    # it and refuses the credit — safe fail-closed.
    _client_row = await db.get(Client, client_id)
    _fee_override = _client_row.subscription_fee_paise if _client_row else None
    try:
        q = quote_for(request.units, per_unit_paise_override=_fee_override)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    # Cross-check against the actual Razorpay order amount.
    razorpay_amount = fetch_order_amount_paise(request.razorpay_order_id)
    if razorpay_amount != q.total_paise:
        raise HTTPException(
            status_code=400,
            detail=(
                "Amount mismatch — Razorpay order amount does not match "
                "the recomputed quote. Refusing to credit pool."
            ),
        )

    # Idempotency — a second verify call for the same Razorpay order
    # (e.g. a duplicate webhook) must not double-credit the pool.
    existing = (await db.execute(
        select(SubscriptionPool).where(
            SubscriptionPool.razorpay_order_id == request.razorpay_order_id,
        )
    )).scalar_one_or_none()
    if existing is not None:
        balance = await _get_pool_balance(db, client_id)
        return {
            "detail": "Order already credited.",
            "balance": balance,
            "units_added": existing.units_purchased,
        }

    pool = SubscriptionPool(
        client_id=client_id,
        units_purchased=q.units,
        units_consumed=0,
        razorpay_order_id=request.razorpay_order_id,
        razorpay_payment_id=request.razorpay_payment_id,
        amount_paid_paise=q.total_paise,
        purchased_by_user_id=current_user.id,
    )
    db.add(pool)
    await db.commit()

    balance = await _get_pool_balance(db, client_id)
    return {
        "detail": f"{q.units} units added to pool.",
        "balance": balance,
        "units_added": q.units,
        "amount_paid_paise": q.total_paise,
    }


# ── PoP Guided Elimination (BL-01) ─────────────────────────────────────────────

@router.get("/farmer/packages")
async def get_available_packages(
    crop_cosh_id: str,
    district_cosh_id: str,
    client_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Returns all ACTIVE packages for a crop+district+client."""
    from app.modules.advisory.models import PackageLocation, PackageStatus
    from app.services.translation_reader import resolve_translations_batch
    from app.services.training import resolve_package_client_id
    from app.modules.translations.models import EntityType
    # See training/C rationale: training children practise against
    # the real parent's Package catalogue.
    pkg_client_id = await resolve_package_client_id(db, client_id)
    result = await db.execute(
        select(Package)
        .join(PackageLocation, PackageLocation.package_id == Package.id)
        .where(
            Package.client_id == pkg_client_id,
            Package.crop_cosh_id == crop_cosh_id,
            Package.status == PackageStatus.ACTIVE,
            PackageLocation.district_cosh_id == district_cosh_id,
        )
    )
    packages = result.scalars().all()
    # 2026-07-11 — Localise Package.description for the subscribe
    # flow. Same batch resolver as /farmer/advisory/today. Pre-fix
    # this shipped raw English inside an otherwise-Hindi/Tamil/
    # Kannada review card. Read-path parity with T-4.
    lang = current_user.language_code or "en"
    tr_map = await resolve_translations_batch(
        db, lang,
        [(EntityType.PACKAGE_DESCRIPTION, p.id) for p in packages if p.description],
    )
    return [
        {
            "id": p.id,
            "name": p.name,
            "description": (
                tr_map.get((EntityType.PACKAGE_DESCRIPTION, p.id)) or p.description
            ),
            "package_type": p.package_type,
        }
        for p in packages
    ]


@router.get("/farmer/packages/guided-step")
async def guided_elimination_step(
    crop_cosh_id: str,
    district_cosh_id: str,
    client_id: str,
    answers: str = "",  # "param_id:var_id,param_id:var_id" previous answers
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    BL-01: PoP Guided Elimination.

    Loads the candidate pool + parameter/variable metadata, then delegates
    to the pure-function service `run_elimination` (single source of truth
    for the algorithm). Returns the next parameter question with only valid
    variables, the final package if one remains, or a config-error marker.

    Reset semantics: pass `answers=''` (or omit) to start over from
    Parameter 1 — the algorithm naturally returns the first parameter
    question on an empty answer set. The PWA "decline confirmation"
    flow uses this.
    """
    from app.modules.advisory.models import PackageLocation, PackageStatus
    from app.services.bl01_guided_elimination import (
        run_elimination,
        PackageStub as ServicePackageStub,
        ParameterOption as ServiceParameterOption,
    )
    from app.services.training import resolve_package_client_id

    # ── Parse caller-supplied previous answers ───────────────────────────
    parsed_answers: dict[str, str] = {}
    if answers:
        for pair in answers.split(","):
            if ":" in pair:
                param_id, var_id = pair.split(":", 1)
                parsed_answers[param_id] = var_id

    # ── Load the candidate pool ───────────────────────────────────────────
    # See training/C: training children practise against the parent's
    # Package catalogue; passthrough for real clients.
    pkg_client_id = await resolve_package_client_id(db, client_id)
    pkg_rows = (await db.execute(
        select(Package)
        .join(PackageLocation, PackageLocation.package_id == Package.id)
        .where(
            Package.client_id == pkg_client_id,
            Package.crop_cosh_id == crop_cosh_id,
            Package.status == PackageStatus.ACTIVE,
            PackageLocation.district_cosh_id == district_cosh_id,
        )
    )).scalars().all()

    # Note: do NOT early-return on empty pkg_rows — let the algorithm
    # produce the DATA_CONFIG_ERROR so the audit-row write at the bottom
    # runs uniformly for every error path (no candidates, or candidates
    # but ambiguous fingerprints).

    pkg_ids = [p.id for p in pkg_rows]

    # ── Load the variable map for every candidate package ────────────────
    pvs = (await db.execute(
        select(PackageVariable).where(PackageVariable.package_id.in_(pkg_ids))
    )).scalars().all()
    variable_map_by_pkg: dict[str, dict[str, str]] = {pid: {} for pid in pkg_ids}
    for pv in pvs:
        variable_map_by_pkg[pv.package_id][pv.parameter_id] = pv.variable_id

    pool: list[ServicePackageStub] = [
        ServicePackageStub(
            id=p.id, name=p.name, description=p.description,
            variable_map=variable_map_by_pkg.get(p.id, {}),
        )
        for p in pkg_rows
    ]

    # ── Load the parameters in display_order ─────────────────────────────
    param_ids_in_pool = {pid for vm in variable_map_by_pkg.values() for pid in vm}
    param_rows = (await db.execute(
        select(Parameter)
        .where(Parameter.id.in_(param_ids_in_pool))
        .order_by(Parameter.display_order.asc())
    )).scalars().all() if param_ids_in_pool else []

    # ── Load Kannada / Hindi / etc. parameter+variable names via Cosh ────
    # Parameter and Variable rows mirror Cosh entities; their Kannada
    # names live on `cosh_core_items.translations` keyed by `cosh_id`.
    # Custom (non-Cosh, cosh_id IS NULL) rows have their translations in
    # the legacy per-domain tables (`parameter_translations` /
    # `variable_translations`), written by the Claude auto-translate
    # task (`tasks/translate_pv.py`) on Custom P/V create/regenerate.
    # Fallback chain: Cosh → legacy per-domain → English `.name`.
    from app.modules.sync.models import CoshCoreItem
    from app.modules.advisory.models import (
        ParameterTranslation, VariableTranslation, TranslationStatus,
    )
    from app.services.i18n_cosh import pick_translation
    lang = current_user.language_code or "en"
    pv_cosh_ids = {pr.cosh_id for pr in param_rows if pr.cosh_id}
    cosh_translations: dict[str, dict] = {}
    if pv_cosh_ids:
        rows = (await db.execute(
            select(CoshCoreItem.cosh_id, CoshCoreItem.translations)
            .where(CoshCoreItem.cosh_id.in_(pv_cosh_ids))
        )).all()
        for cid, tr in rows:
            cosh_translations[cid] = tr or {}

    # Legacy per-domain translations for Custom parameters only.
    param_custom_ids = {pr.id for pr in param_rows if not pr.cosh_id}
    param_legacy: dict[str, str] = {}
    if param_custom_ids and lang != "en":
        rows = (await db.execute(
            select(ParameterTranslation.parameter_id, ParameterTranslation.name)
            .where(
                ParameterTranslation.parameter_id.in_(param_custom_ids),
                ParameterTranslation.language_code == lang,
                ParameterTranslation.translation_status == TranslationStatus.APPROVED,
            )
        )).all()
        for pid, name in rows:
            if name:
                param_legacy[pid] = name

    def _localised_name(local_name: str, cosh_id: str | None) -> str:
        if cosh_id and cosh_id in cosh_translations:
            return pick_translation(cosh_translations[cosh_id], lang, local_name)
        return local_name

    parameters: list[ServiceParameterOption] = [
        ServiceParameterOption(
            id=pr.id,
            name=param_legacy.get(pr.id) or _localised_name(pr.name, pr.cosh_id),
            display_order=int(pr.display_order or 0),
        )
        for pr in param_rows
    ]

    # ── Load variable display names for the variables actually used ──────
    var_ids_in_pool = {
        vid for vm in variable_map_by_pkg.values() for vid in vm.values()
    }
    var_rows = (await db.execute(
        select(Variable).where(Variable.id.in_(var_ids_in_pool))
    )).scalars().all() if var_ids_in_pool else []
    var_cosh_ids = {v.cosh_id for v in var_rows if v.cosh_id}
    if var_cosh_ids:
        rows = (await db.execute(
            select(CoshCoreItem.cosh_id, CoshCoreItem.translations)
            .where(CoshCoreItem.cosh_id.in_(var_cosh_ids))
        )).all()
        for cid, tr in rows:
            cosh_translations[cid] = tr or {}

    # Legacy per-domain translations for Custom variables only. Covers
    # both pure-custom variables (parent parameter is CUSTOM) and the
    # Batch CC case: Cosh parameter with a per-client custom variable
    # (variable.cosh_id NULL even though parameter.cosh_id SET).
    var_custom_ids = {v.id for v in var_rows if not v.cosh_id}
    var_legacy: dict[str, str] = {}
    if var_custom_ids and lang != "en":
        rows = (await db.execute(
            select(VariableTranslation.variable_id, VariableTranslation.name)
            .where(
                VariableTranslation.variable_id.in_(var_custom_ids),
                VariableTranslation.language_code == lang,
                VariableTranslation.translation_status == TranslationStatus.APPROVED,
            )
        )).all()
        for vid, name in rows:
            if name:
                var_legacy[vid] = name

    variable_names: dict[str, str] = {
        v.id: var_legacy.get(v.id) or _localised_name(v.name, v.cosh_id)
        for v in var_rows
    }

    # ── Run the algorithm ────────────────────────────────────────────────
    step = run_elimination(pool, parameters, parsed_answers, variable_names)

    # ── Translate EliminationStep → JSON response ────────────────────────
    if step.error:
        # Spec: pool=0 (or pool>1 with no remaining parameters) is a
        # Content-Manager-alertable configuration error. We log AND
        # persist to data_config_errors so SA can review via
        # GET /admin/bl01/config-errors.
        import logging as _logging
        from app.modules.subscriptions.config_error_models import DataConfigError
        _logging.getLogger(__name__).error(
            "BL-01 DATA_CONFIG_ERROR client=%s crop=%s district=%s answers=%s",
            client_id, crop_cosh_id, district_cosh_id, answers,
        )
        try:
            db.add(DataConfigError(
                algorithm="BL-01",
                client_id=client_id,
                crop_cosh_id=crop_cosh_id,
                district_cosh_id=district_cosh_id,
                answers_state=answers or None,
                observed_by_user_id=current_user.id,
                details=step.error,
            ))
            await db.commit()
        except Exception as _audit_exc:  # noqa: BLE001 — never let logging fail the request
            _logging.getLogger(__name__).warning(
                "BL-01 audit row insert failed: %r", _audit_exc,
            )
            await db.rollback()
        return {"done": False, "error": step.error}

    if step.done and step.package is not None:
        # 2026-07-11 — Localise the resolved package's description
        # for the subscribe-flow review card. Same one-entry batch
        # pattern as the other T-4 read paths.
        from app.services.translation_reader import resolve_translations_batch
        from app.modules.translations.models import EntityType
        localised_description = step.package.description
        if step.package.description:
            tr_map = await resolve_translations_batch(
                db, lang,
                [(EntityType.PACKAGE_DESCRIPTION, step.package.id)],
            )
            localised_description = (
                tr_map.get((EntityType.PACKAGE_DESCRIPTION, step.package.id))
                or step.package.description
            )
        # 2026-10-11 — Full P/V signature of the resolved Package.
        # BL-01 only surfaces the discriminating parameters as
        # questions; it stops asking the moment the pool narrows to
        # one package. But the SE assigned every P/V on that Package
        # for a reason, and the farmer/promoter should see the
        # complete characterisation before accepting. Two buckets:
        #   - "answered" = parameter_id was in the inbound `answers`
        #     query string (promoter actively picked it)
        #   - "inherited" = parameter is on the resolved package's
        #     fingerprint but was NOT asked (covers both BL-01
        #     auto-selection on single-option parameters AND
        #     parameters that would have been asked next had the
        #     pool not already narrowed to this one package)
        # Sorted by Parameter.display_order so UI renders in the
        # natural crop-signature order the SE arranged.
        answered_param_ids = set(parsed_answers.keys())
        all_parameters = []
        param_order_by_id = {pr.id: int(pr.display_order or 0) for pr in param_rows}
        param_name_by_id = {
            pr.id: param_legacy.get(pr.id) or _localised_name(pr.name, pr.cosh_id)
            for pr in param_rows
        }
        for pid, vid in step.package.variable_map.items():
            all_parameters.append({
                "parameter_name": param_name_by_id.get(pid, pid),
                "variable_name": variable_names.get(vid, vid),
                "source": "answered" if pid in answered_param_ids else "inherited",
                "display_order": param_order_by_id.get(pid, 0),
            })
        all_parameters.sort(key=lambda x: (x["display_order"], x["parameter_name"]))
        return {
            "done": True,
            "package": {
                "id": step.package.id,
                "name": step.package.name,
                "description": localised_description,
            },
            "summary": step.summary,        # plain-language variable names
            "auto_selected": step.auto_selected,
            "all_parameters": all_parameters,
        }

    # Question step
    return {
        "done": False,
        "parameter": {"id": step.parameter.id, "name": step.parameter.name},
        "variables": [{"id": v.id, "name": v.name} for v in step.variables],
        "remaining_count": step.remaining_count,
        "auto_selected": step.auto_selected,
    }


# ── Discovery Endpoints ────────────────────────────────────────────────────────

@router.get("/farmer/discover/crops")
async def discover_crops(
    district_cosh_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """All crops that have at least one ACTIVE package in the given
    district, scoped to FARMER_PAYS clients only. Returns the crop's
    English display name alongside the cosh_id so the PWA can render
    "Paddy" instead of a UUID (Cosh crop ids are real UUIDs, not the
    older `crop_paddy` slug form, so a frontend de-slug helper isn't
    enough).

    COMPANY_PAYS clients are excluded from direct-subscription
    discovery — their crops never appear here even if a package
    matches the district. They onboard farmers via promoters."""
    from app.modules.advisory.models import PackageLocation, PackageStatus
    from app.modules.clients.models import Client, PaymentModel
    from app.modules.coaching.service import get_coaching_student_for_user
    from app.modules.internal_training.service import get_training_real_client_id
    from app.modules.sync.models import CoshCoreItem
    from sqlalchemy import and_

    # 2026-12-16 — Internal Training trainees see only their training
    # session's real Client in discovery. Scopes crops/packages to that
    # one Client's catalogue. Checked BEFORE coaching since a user
    # can't realistically be both (but training wins if somehow).
    training_real_client_id = await get_training_real_client_id(db, current_user.id)

    # Coaching Sandbox — crop LIST is restricted to the student's
    # OWN workspace crops (the ones they've authored). Reference
    # client's crops don't appear here, so the student can't cross
    # into a real company's advisory via the crop path. Reference
    # is still reachable via the Companies picker's "Explore
    # advisory" button. Real users get None → normal filter chain
    # unchanged.
    coaching_student = await get_coaching_student_for_user(db, current_user.id)
    if training_real_client_id is not None:
        client_filter = Client.id == training_real_client_id
    elif coaching_student is not None:
        client_filter = Client.id == coaching_student.workspace_client_id
    else:
        client_filter = and_(
            Client.payment_model == PaymentModel.FARMER_PAYS,
            Client.is_training.is_(False),
            Client.is_coaching.is_(False),
            Client.is_internal_training.is_(False),
        )

    result = await db.execute(
        select(Package.crop_cosh_id)
        .join(PackageLocation, PackageLocation.package_id == Package.id)
        .join(Client, Client.id == Package.client_id)
        .where(
            Package.client_id != None,  # noqa
            Package.status == PackageStatus.ACTIVE,
            PackageLocation.district_cosh_id == district_cosh_id,
            client_filter,
        )
        .distinct()
    )
    crop_ids = list(result.scalars().all())
    if not crop_ids:
        return []
    # Resolve names from cosh_core_items (Cosh stores crop labels
    # under the `biological_names` core_type). Translations is a
    # JSON map keyed by language code; prefer the farmer's language,
    # fall back to English.
    lang = current_user.language_code or "en"
    name_rows = (await db.execute(
        select(CoshCoreItem.cosh_id, CoshCoreItem.translations)
        .where(CoshCoreItem.cosh_id.in_(crop_ids))
    )).all()
    name_by_id: dict[str, str | None] = {}
    for cosh_id, translations in name_rows:
        if isinstance(translations, dict):
            name_by_id[cosh_id] = pick_translation(translations, lang, "")
        else:
            name_by_id[cosh_id] = None
    return [{"crop_cosh_id": c, "name": name_by_id.get(c)} for c in crop_ids]


@router.get("/farmer/discover/crops-and-companies")
async def discover_crops_and_companies(
    district_cosh_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Discovery view for the Crops & Companies page. One call returns:

      - every crop with ≥1 ACTIVE Package whose PackageLocation
        covers this district (with the client_ids that publish it)
      - every company with ≥1 such Package (with the crop_cosh_ids
        they cover)

    The mappings let the PWA cross-filter locally on tap — no extra
    round-trip per filter change. Also returns the district's
    friendly name so the page can show "Crops & Companies in
    Bengaluru Urban" without a second lookup.
    """
    from app.modules.advisory.models import PackageLocation, PackageStatus
    from app.modules.clients.models import Client, ClientStatus, PaymentModel
    from app.modules.sync.models import CoshCoreItem

    # One query gets every (crop, client) pair active in the district.
    # 2026-06-22 — COMPANY_PAYS clients now SHOW here too, with a
    # different CTA label on the PWA ("The company should assign
    # advisories" vs FARMER_PAYS "Farmers can subscribe to
    # advisories"). User wants the farmer to know which advisory
    # programmes operate in their district, regardless of whether
    # they can self-subscribe. The /farmer/discover/crops and
    # /farmer/discover/companies endpoints (which feed the subscribe
    # flow) keep the FARMER_PAYS filter.
    # Coaching Sandbox — split filter model:
    #   - CROPS list = student's own workspace crops ONLY (prevents
    #     the student from cross-navigating into a real company's
    #     advisory via a crop the reference client also publishes).
    #   - COMPANIES list = {workspace, reference} (reference stays
    #     reachable as a card so student can "Explore advisory"
    #     directly).
    # Real users get None on both helpers → normal filter chain
    # runs unchanged.
    from app.modules.coaching.service import (
        get_coaching_student_for_user, get_coaching_visible_client_ids,
    )
    from app.modules.internal_training.service import get_training_real_client_id
    from sqlalchemy import and_
    coaching_student = await get_coaching_student_for_user(db, current_user.id)
    coaching_visible_ids = await get_coaching_visible_client_ids(db, current_user.id)
    # 2026-12-16 — Internal Training trainees see only their real Client
    # in both crops and companies lists. No cross-client browsing.
    training_real_client_id = await get_training_real_client_id(db, current_user.id)

    if training_real_client_id is not None:
        single = Client.id == training_real_client_id
        crops_client_filter = single
        companies_client_filter = single
    elif coaching_student is not None:
        crops_client_filter = Client.id == coaching_student.workspace_client_id
        companies_client_filter = Client.id.in_(coaching_visible_ids)
    else:
        real_filter = and_(
            Client.status == ClientStatus.ACTIVE,
            Client.hidden_from_discovery.is_(False),
            Client.is_training.is_(False),
            Client.is_coaching.is_(False),
            Client.is_internal_training.is_(False),
        )
        crops_client_filter = real_filter
        companies_client_filter = real_filter

    # CROP-side query — only rows that count toward the crop LIST.
    crop_pkg_rows = (await db.execute(
        select(Package.crop_cosh_id, Package.client_id)
        .join(PackageLocation, PackageLocation.package_id == Package.id)
        .join(Client, Client.id == Package.client_id)
        .where(
            Package.status == PackageStatus.ACTIVE,
            PackageLocation.district_cosh_id == district_cosh_id,
            crops_client_filter,
        )
        .distinct()
    )).all()

    # COMPANY-side query — rows that count toward the companies list.
    # For real users this is the same as crop_pkg_rows (same filter);
    # for coaching students it's a superset (workspace + reference).
    if coaching_student is not None:
        company_pkg_rows = (await db.execute(
            select(Package.crop_cosh_id, Package.client_id)
            .join(PackageLocation, PackageLocation.package_id == Package.id)
            .join(Client, Client.id == Package.client_id)
            .where(
                Package.status == PackageStatus.ACTIVE,
                PackageLocation.district_cosh_id == district_cosh_id,
                companies_client_filter,
            )
            .distinct()
        )).all()
    else:
        company_pkg_rows = crop_pkg_rows

    # crop_to_clients only lists clients that publish crops in the
    # crops LIST — for coaching, that means workspace at minimum
    # (reference client may also appear if it publishes the same
    # workspace-crop, which is fine).
    workspace_crop_ids = {crop_id for crop_id, _ in crop_pkg_rows if crop_id}
    crop_to_clients: dict[str, set[str]] = {}
    client_to_crops: dict[str, set[str]] = {}
    for crop_id, client_id in company_pkg_rows:
        if not crop_id or not client_id:
            continue
        # Only surface (crop → client) mappings for crops that appear
        # in the crops list. Reference-client's non-shared crops are
        # excluded — student reaches them via the company card, not
        # the crop-cross-filter.
        if crop_id in workspace_crop_ids:
            crop_to_clients.setdefault(crop_id, set()).add(client_id)
        client_to_crops.setdefault(client_id, set()).add(crop_id)
    # Ensure workspace crops with no rows in company_pkg_rows (edge
    # case: workspace has a crop that only appears in crop_pkg_rows
    # if filters diverge — for real users this never happens since
    # both queries are identical; belt-and-braces).
    for c in workspace_crop_ids:
        crop_to_clients.setdefault(c, set())

    # Resolve crop names from Cosh, preferring the farmer's language.
    lang = current_user.language_code or "en"
    crop_ids = list(crop_to_clients.keys())
    crop_name_by_id: dict[str, str] = {}
    if crop_ids:
        name_rows = (await db.execute(
            select(CoshCoreItem.cosh_id, CoshCoreItem.translations)
            .where(CoshCoreItem.cosh_id.in_(crop_ids))
        )).all()
        for cosh_id, translations in name_rows:
            if isinstance(translations, dict):
                crop_name_by_id[cosh_id] = pick_translation(translations, lang, cosh_id)

    # Resolve client details.
    client_ids = list(client_to_crops.keys())
    clients_by_id: dict[str, Client] = {}
    if client_ids:
        for c in (await db.execute(
            select(Client).where(Client.id.in_(client_ids))
        )).scalars().all():
            clients_by_id[c.id] = c

    # District display name — single core lookup, same locale preference.
    district_name: str | None = None
    dist_core = (await db.execute(
        select(CoshCoreItem).where(
            CoshCoreItem.cosh_id == district_cosh_id,
            CoshCoreItem.core_type == "district_list",
        )
    )).scalar_one_or_none()
    if dist_core and isinstance(dist_core.translations, dict):
        district_name = pick_translation(dist_core.translations, lang, "") or None

    crops = sorted(
        [
            {
                "crop_cosh_id": cid,
                "name": crop_name_by_id.get(cid) or cid,
                "client_ids": sorted(crop_to_clients[cid]),
            }
            for cid in crop_ids
        ],
        key=lambda x: x["name"].casefold(),
    )
    companies = sorted(
        [
            {
                "id": c.id,
                "display_name": c.display_name,
                "tagline": c.tagline,
                "logo_url": c.logo_url,
                "primary_colour": c.primary_colour,
                "crop_cosh_ids": sorted(client_to_crops.get(c.id, set())),
                # 2026-06-22 — payment_model drives the PWA's
                # subscription-mode label; support_phone + website
                # drive the inline call + globe buttons. support_phone
                # falls back to office_phone so we surface SOME
                # number when only one is set.
                "payment_model": (
                    c.payment_model.value
                    if hasattr(c.payment_model, "value") else c.payment_model
                ),
                "support_phone": c.support_phone or c.office_phone,
                "website": c.website,
            }
            for c in clients_by_id.values()
        ],
        key=lambda x: (x["display_name"] or "").casefold(),
    )

    return {
        "district_cosh_id": district_cosh_id,
        "district_name": district_name,
        "crops": crops,
        "companies": companies,
    }


@router.get("/farmer/discover/companies")
async def discover_companies(
    crop_cosh_id: str,
    district_cosh_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """All companies (clients) with at least one ACTIVE package for
    this crop+district, scoped to FARMER_PAYS clients only.

    COMPANY_PAYS clients are intentionally invisible to direct
    subscription flows — farmers reach those companies only through
    a promoter (dealer/facilitator) onboarding."""
    from app.modules.advisory.models import PackageLocation, PackageStatus
    from app.modules.clients.models import Client, ClientStatus, PaymentModel
    from app.modules.coaching.service import get_coaching_student_for_user
    from app.modules.internal_training.service import get_training_real_client_id
    from sqlalchemy import and_

    training_real_client_id = await get_training_real_client_id(db, current_user.id)

    # Coaching Sandbox — since /discover/crops returns only
    # workspace crops, this endpoint (companies-per-crop) is
    # naturally called with a workspace crop. Restrict to workspace
    # only — even if the reference client incidentally publishes
    # the same crop, don't surface it here (the reference client
    # is browsable via the Companies picker card, not the crop
    # path). Real users see the normal filter chain unchanged.
    coaching_student = await get_coaching_student_for_user(db, current_user.id)
    if training_real_client_id is not None:
        # Internal Training trainee — show only the real Client.
        pkg_client_filter = Client.id == training_real_client_id
        detail_client_filter = Client.id == training_real_client_id
    elif coaching_student is not None:
        pkg_client_filter = Client.id == coaching_student.workspace_client_id
        detail_client_filter = Client.id == coaching_student.workspace_client_id
    else:
        pkg_client_filter = and_(
            Client.payment_model == PaymentModel.FARMER_PAYS,
            Client.is_training.is_(False),
            Client.is_coaching.is_(False),
            Client.is_internal_training.is_(False),
        )
        detail_client_filter = and_(
            Client.is_training.is_(False),
            Client.is_coaching.is_(False),
            Client.is_internal_training.is_(False),
        )

    result = await db.execute(
        select(Package.client_id)
        .join(PackageLocation, PackageLocation.package_id == Package.id)
        .join(Client, Client.id == Package.client_id)
        .where(
            Package.client_id != None,  # noqa
            Package.crop_cosh_id == crop_cosh_id,
            Package.status == PackageStatus.ACTIVE,
            PackageLocation.district_cosh_id == district_cosh_id,
            pkg_client_filter,
        )
        .distinct()
    )
    client_ids = result.scalars().all()

    companies = []
    for client_id in client_ids:
        client = (await db.execute(
            select(Client).where(
                Client.id == client_id,
                Client.status == ClientStatus.ACTIVE,
                detail_client_filter,
            )
        )).scalar_one_or_none()
        if client:
            companies.append({
                "id": client.id,
                "display_name": client.display_name,
                "tagline": client.tagline,
                "logo_url": client.logo_url,
                "primary_colour": client.primary_colour,
                # 2026-09-16 — Advisory-Only Mode. Farmer PWA client
                # picker uses these to render the "Advisory Only" chip
                # + flat pricing preview at the payment step.
                "advisory_only_mode": bool(client.advisory_only_mode),
                "dealer_list_enabled": bool(client.dealer_list_enabled),
                # 2026-11-09 — needed by the PWA subscribe payment
                # picker to decide whether "Ask a facilitator" renders
                # alongside "Ask a dealer" on Advisory-Only subs.
                "in_app_orders_enabled": bool(client.in_app_orders_enabled),
                "subscription_fee_paise": client.subscription_fee_paise,
            })
    return companies


# ── Self-Subscription ─────────────────────────────────────────────────────────

@router.get("/farmer/subscribe-price")
async def preview_self_subscribe_price(
    client_id: str,
    crop_cosh_id: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Preview the exact fee a farmer will pay for a self-subscription
    on (client, crop). Mirrors the resolution the subscribe handler
    does at create time:
      - base from platform_settings
      - markup from client_crop_pricing for (client, crop)
      - workspace overrides: Internal Training → ₹1; Coaching → ₹0
      - workspace swap: if trainee requests real client, use workspace
    So the UI can show the same number that will land on Razorpay.

    Returns:
      {
        "base_paise": <int>,
        "markup_paise": <int>,
        "total_paise": <int>,
        "total_rupees": <int>   # for i18n templates that interpolate ₹{amount}
      }

    Open to any authenticated farmer. Used by the PWA subscribe flow
    at the Confirm + Payment screens and by the My Subscriptions
    resume path.
    """
    from app.services.self_subscribe_pricing import resolve_self_subscribe_price
    from app.modules.internal_training.service import is_in_active_training_session
    from app.modules.coaching.service import get_coaching_student_for_user

    # Mirror the subscribe handler's workspace-swap (trainee browsing
    # the real Client's catalogue actually subscribes to the workspace).
    effective_client_id = client_id
    training_session = await is_in_active_training_session(db, current_user.id)
    if (
        training_session is not None
        and training_session.workspace_client_id
        and client_id == training_session.real_client_id
    ):
        effective_client_id = training_session.workspace_client_id

    client = (await db.execute(
        select(Client).where(Client.id == effective_client_id)
    )).scalar_one_or_none()
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found")

    coaching_student = await get_coaching_student_for_user(db, current_user.id)
    is_own_coaching_workspace = (
        coaching_student is not None
        and coaching_student.workspace_client_id == client.id
    )

    price = await resolve_self_subscribe_price(db, effective_client_id, crop_cosh_id)
    base_paise = price.base_paise
    markup_paise = price.markup_paise

    # Workspace overrides (mirror /farmer/subscriptions logic exactly).
    if client.is_internal_training:
        base_paise = 100  # ₹1 training override
        markup_paise = 0
    elif is_own_coaching_workspace:
        base_paise = 0
        markup_paise = 0

    total_paise = base_paise + markup_paise
    return {
        "base_paise": base_paise,
        "markup_paise": markup_paise,
        "total_paise": total_paise,
        # Rounded int rupees for the i18n `{amount}` templates that
        # don't expect decimals; callers who need fractional precision
        # should format total_paise themselves.
        "total_rupees": total_paise // 100,
    }


class SubscribeRequest(BaseModel):
    package_id: str
    client_id: str
    subscription_type: str = "SELF"
    promoter_user_id: Optional[str] = None


@router.post("/farmer/subscriptions", status_code=201)
async def create_subscription(
    request: SubscribeRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create a self-subscribed Subscription in WAITLISTED state.

    Phase C clarification (2026-05-04): self-subscribe is entirely
    independent of the company subscription pool. The farmer pays
    ₹199 directly to RootsTalk; nothing on any company's pool is
    touched here. Status moves to ACTIVE only after Razorpay
    `/payment/verify` confirms payment. The 3-day SubscriptionWaitlist
    expiry row that used to gate "company tops up" is no longer
    written — there's nothing to wait for.

    Per spec §11.1, only clients with payment_model=FARMER_PAYS allow
    farmer self-subscription. Clients in COMPANY_PAYS mode reject this
    endpoint with 422 — farmers must instead be assigned via Promoter.
    """
    from app.modules.clients.models import PaymentModel as _PaymentModel
    from app.modules.coaching.service import get_coaching_student_for_user

    # 2026-12-17 — Internal Training swap. /farmer/discover/companies
    # surfaces the REAL Client for trainees (so they see familiar
    # branding), but the real Client may be COMPANY_PAYS (Test Org is).
    # Redirect the subscription to the workspace Client, which is
    # FARMER_PAYS + ₹1 fee + hidden from v_real_clients. Mirrors the
    # "workspace Client is the fake Client" rule from internal
    # training spec. Trainee walks the real production flow; only the
    # row's client_id lands on the workspace so Test Org's real farmer
    # lists stay clean.
    from app.modules.internal_training.service import (
        is_in_active_training_session,
    )
    training_session = await is_in_active_training_session(
        db, current_user.id,
    )
    if (
        training_session is not None
        and training_session.workspace_client_id
        and request.client_id == training_session.real_client_id
    ):
        request.client_id = training_session.workspace_client_id

    client = (await db.execute(
        select(Client).where(Client.id == request.client_id)
    )).scalar_one_or_none()
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found")

    # Coaching Sandbox — a coaching student may ONLY subscribe to
    # their own workspace. Reference client (visible in the picker
    # for BROWSING) is refused here — subscribing would pollute
    # the real client's farmer base with coaching-context orders
    # and queries, which would entangle real business flow with
    # practice flow. Every other real client is also refused (they
    # shouldn't even appear in the picker after the coaching-scoped
    # discovery filter, but this is defence-in-depth).
    coaching_student = await get_coaching_student_for_user(db, current_user.id)
    is_own_coaching_workspace = (
        coaching_student is not None
        and coaching_student.workspace_client_id == client.id
    )
    if coaching_student is not None and not is_own_coaching_workspace:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "coaching_subscribe_own_workspace_only",
                "message": (
                    "In a coaching session you can only subscribe to "
                    "packages in your own workspace. Real companies "
                    "and the reference client are browse-only."
                ),
            },
        )

    if client.is_training and not is_own_coaching_workspace:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "training_client_no_self_subscribe",
                "message": (
                    "This is a training sandbox — farmers can join only "
                    "via a Promoter invitation."
                ),
            },
        )
    if (
        client.payment_model == _PaymentModel.COMPANY_PAYS
        and not is_own_coaching_workspace
    ):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "self_subscribe_not_allowed",
                "message": (
                    "This company is configured for Company Pays — only "
                    "company-designated promoters can assign packages to "
                    "farmers. Self-subscription is not available."
                ),
                "client_payment_model": client.payment_model.value,
            },
        )

    # Coaching sandbox skips the WAITLISTED / pay-to-activate gate —
    # there's no Razorpay path for is_coaching workspaces (memory
    # note: coaching payment feature is out of scope for v1). Real
    # farmer subscriptions still land WAITLISTED as before.
    initial_status = (
        SubscriptionStatus.ACTIVE if is_own_coaching_workspace
        else SubscriptionStatus.WAITLISTED
    )

    # Advisory-Only Mode snapshot (2026-09-16): capture the Client's
    # current flags at subscribe time so the sub is immune to later
    # Client-side toggles. See docs/AdvisoryOnly_v1_scoping.md.
    _client_for_snapshot = await db.get(Client, request.client_id)

    # Two-tier pricing (2026-12-19). SELF subs resolve the fee as
    # `platform_settings.base + client_crop_pricing[client, crop].markup`.
    # Subscription row captures (base, markup) separately AND their
    # sum in subscription_fee_paise — downstream payment code (create-
    # order, verify, webhook, reconcile) reads subscription_fee_paise
    # unchanged. Settlement reports read base + markup separately.
    #
    # Workspace overrides stack ON TOP: Internal Training workspaces
    # force ₹1 (trainee walks real Razorpay with minimal exposure);
    # Coaching workspaces are free (no payment path exists). These
    # overrides blank markup — a training / coaching workspace sub
    # must never contribute to a client's monthly markup settlement.
    from app.services.self_subscribe_pricing import resolve_self_subscribe_price
    pkg_for_pricing = await db.get(Package, request.package_id)
    pkg_crop_cosh_id = pkg_for_pricing.crop_cosh_id if pkg_for_pricing else None
    _price = await resolve_self_subscribe_price(
        db, request.client_id, pkg_crop_cosh_id,
    )
    base_paise = _price.base_paise
    markup_paise = _price.markup_paise
    if _client_for_snapshot and _client_for_snapshot.is_internal_training:
        base_paise = 100  # ₹1 training override
        markup_paise = 0
    elif is_own_coaching_workspace:
        base_paise = 0  # Coaching is free — no Razorpay path
        markup_paise = 0

    sub = Subscription(
        farmer_user_id=current_user.id,
        client_id=request.client_id,
        package_id=request.package_id,
        promoter_user_id=request.promoter_user_id,
        subscription_type=request.subscription_type,
        status=initial_status,
        advisory_only_mode=bool(_client_for_snapshot and _client_for_snapshot.advisory_only_mode),
        dealer_list_enabled=bool(_client_for_snapshot and _client_for_snapshot.dealer_list_enabled),
        subscription_fee_paise=base_paise + markup_paise,
        base_subscription_fee_paise=base_paise,
        markup_paise=markup_paise,
        input_alert_lead_days=(_client_for_snapshot.input_alert_lead_days if _client_for_snapshot else None),
        in_app_orders_enabled=(bool(_client_for_snapshot.in_app_orders_enabled) if (_client_for_snapshot and _client_for_snapshot.in_app_orders_enabled is not None) else None),
    )
    db.add(sub)
    await db.flush()

    await db.commit()
    await db.refresh(sub)
    return {
        "id": sub.id,
        "status": sub.status,
        "reference_number": sub.reference_number,
        "message": (
            "Subscription active (coaching sandbox — no payment needed)."
            if is_own_coaching_workspace else
            "Subscription created — please complete payment to activate."
        ),
    }


@router.get("/farmer/subscriptions")
async def list_farmer_subscriptions(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(Subscription).where(Subscription.farmer_user_id == current_user.id)
        .order_by(Subscription.created_at.desc())
    )
    subs = result.scalars().all()
    return [{"id": s.id, "package_id": s.package_id, "client_id": s.client_id,
             "status": s.status, "reference_number": s.reference_number,
             "crop_start_date": s.crop_start_date, "subscription_date": s.subscription_date} for s in subs]


@router.put("/farmer/subscriptions/{subscription_id}/start-date")
async def set_start_date(
    subscription_id: str,
    data: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """BL-05b: Set or update crop start date — shifts all timeline dates, respects locks."""
    from app.services.bl05_lock_detection import compute_date_shifts, TimelineDateRange, OrderItemStub
    from app.modules.orders.models import Order, OrderItem
    from datetime import date as dt_date

    sub = await _get_subscription(db, subscription_id, current_user.id)
    new_start_raw = data.get("crop_start_date")

    # Crop start date can be set or updated, but never cleared.
    if not new_start_raw:
        raise HTTPException(
            status_code=422,
            detail="Crop start date cannot be empty. You can update it but not remove it.",
        )

    # Parse new_start_raw → datetime ONCE so we can write a real datetime
    # to the DB (asyncpg rejects bare strings on TIMESTAMP columns).
    from datetime import datetime
    if isinstance(new_start_raw, str):
        new_start_dt = datetime.fromisoformat(new_start_raw.replace("Z", "+00:00"))
    elif isinstance(new_start_raw, datetime):
        new_start_dt = new_start_raw
    else:
        raise HTTPException(
            status_code=422,
            detail="crop_start_date must be an ISO datetime string",
        )

    # First ever start date — just set it and stamp first_set_at
    # so the 15-day edit window starts ticking from now.
    if not sub.crop_start_date:
        from datetime import datetime as _dt, timezone as _tz
        sub.crop_start_date = new_start_dt
        sub.crop_start_date_first_set_at = _dt.now(_tz.utc)
        # Flip every SENT START_DATE alert for this sub to READ —
        # the farmer has done what those alerts were asking for, so
        # they should vanish from any recipient's incoming list
        # (Promoter / Facilitator / farmer-added LOCAL_PERSON).
        # Without this, the alerts stay SENT forever and the
        # Promoter keeps seeing them on /promoter/me/incoming-alerts.
        from app.modules.subscriptions.models import (
            Alert, AlertStatus, AlertType,
        )
        from sqlalchemy import update as sa_update
        await db.execute(
            sa_update(Alert)
            .where(
                Alert.subscription_id == sub.id,
                Alert.alert_type == AlertType.START_DATE,
                Alert.status == AlertStatus.SENT,
            )
            .values(status=AlertStatus.READ)
        )
        # 2026-08-21 — fire the INPUT alert synchronously if any
        # practice window opens on day 0. Without this, a farmer
        # who sets the start date after 11:30 IST would see no
        # nudge until the following day even though today has
        # inputs due.
        try:
            from app.tasks.alerts import send_alerts_now_for_subscription
            await send_alerts_now_for_subscription(db, sub.id)
        except Exception as _e:
            import logging as _logging
            _logging.getLogger(__name__).warning(
                f"Synchronous INPUT alert on start-date-set failed for sub {sub.id}: {_e}"
            )
        await db.commit()
        return {"detail": "Start date set", "crop_start_date": sub.crop_start_date}

    # 15-day edit window. Farmer set this on day 0; can change up to
    # and including day 15; locks on day 16. Legacy rows with NULL
    # first_set_at are grandfathered as editable (no retro-locking).
    if sub.crop_start_date_first_set_at is not None:
        from datetime import timezone as _tz
        first_set_d = sub.crop_start_date_first_set_at.astimezone(_tz.utc).date()
        days_since_first_set = (dt_date.today() - first_set_d).days
        if days_since_first_set > 15:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Crop start date is locked. You can only change it "
                    "within 15 days of first setting it."
                ),
            )

    # Parse old and new dates for date-shift math
    old_start = sub.crop_start_date.date() if hasattr(sub.crop_start_date, 'date') else sub.crop_start_date
    new_start = new_start_dt.date()

    today = dt_date.today()

    # Get active order items for lock detection
    order_result = await db.execute(
        select(Order).where(Order.subscription_id == sub.id)
    )
    orders = order_result.scalars().all()
    active_items: list[OrderItemStub] = []
    for order in orders:
        items_result = await db.execute(select(OrderItem).where(OrderItem.order_id == order.id))
        for item in items_result.scalars().all():
            active_items.append(OrderItemStub(
                timeline_id=item.timeline_id,
                order_from_date=order.date_from.date() if hasattr(order.date_from, 'date') else order.date_from,
                order_to_date=order.date_to.date() if hasattr(order.date_to, 'date') else order.date_to,
                status=item.status,
            ))

    # Load all timelines for this subscription's package
    tl_result = await db.execute(
        select(Timeline).where(Timeline.package_id == sub.package_id)
    )
    timelines = tl_result.scalars().all()

    # Build timeline date ranges (compute dates relative to old start)
    from datetime import timedelta
    tl_ranges: list[TimelineDateRange] = []
    # 2026-09-28 — track CCA TL lineage_ids so we can shift only
    # CCA-anchored acks below (CHA acks are triggered_at-anchored
    # and must not move on crop_start change).
    cca_lineage_ids: set[str] = set()
    for tl in timelines:
        if tl.from_type.value == "DAS":
            from_d = old_start + timedelta(days=tl.from_value)
            to_d = old_start + timedelta(days=tl.to_value)
        elif tl.from_type.value == "DBS":
            # BL-17: DBS to=0 closes day BEFORE sowing — clamp upper bound.
            from_d = old_start - timedelta(days=tl.from_value)
            to_d = old_start - timedelta(days=max(tl.to_value, 1))
        else:
            continue
        tl_ranges.append(TimelineDateRange(
            id=tl.id, from_date=from_d, to_date=to_d,
            lineage_id=tl.lineage_id,
        ))
        if tl.lineage_id:
            cca_lineage_ids.add(tl.lineage_id)

    # ── Also include triggered CHA timelines (PG/SP) for lock detection ─────────
    # Per spec §6.6: "Both conditions apply equally to CCA and CHA timelines."
    # CHA timelines are anchored to triggered_at (the date the farmer confirmed
    # the diagnosis), NOT to crop_start_date. They must be checked for VIEWED +
    # PO locks but their dates do NOT shift when crop_start_date changes
    # (is_cha=True signals this to compute_date_shifts).
    cha_entries = (await db.execute(
        select(TriggeredCHAEntry).where(
            TriggeredCHAEntry.subscription_id == sub.id,
            TriggeredCHAEntry.status == "ACTIVE",
        )
    )).scalars().all()
    # Batch 39O (2026-05-16) unified the timelines table — every Timeline
    # row has a globally-unique id regardless of which parent FK is set.
    # Earlier code used synthetic prefixes like f"sp_{id}" / f"pg_{id}" /
    # f"qa_{id}" here, which made `detect_lock` unable to match
    # OrderItem.timeline_id (which stores the raw id). With the unified
    # table, the prefix is both unnecessary and harmful — use the raw id.
    for cha in cha_entries:
        triggered_d = cha.triggered_at.date() if hasattr(cha.triggered_at, 'date') else cha.triggered_at
        if cha.recommendation_type == "SP":
            sp_timelines = (await db.execute(
                select(Timeline).where(Timeline.sp_recommendation_id == cha.recommendation_id)
            )).scalars().all()
            for sp_tl in sp_timelines:
                from_d = triggered_d + timedelta(days=sp_tl.from_value)
                to_d = triggered_d + timedelta(days=sp_tl.to_value)
                tl_ranges.append(TimelineDateRange(
                    id=sp_tl.id, from_date=from_d, to_date=to_d, is_cha=True,
                    lineage_id=sp_tl.lineage_id,
                ))
        elif cha.recommendation_type == "PG":
            pg_timelines = (await db.execute(
                select(Timeline).where(Timeline.pg_recommendation_id == cha.recommendation_id)
            )).scalars().all()
            for pg_tl in pg_timelines:
                from_d = triggered_d + timedelta(days=pg_tl.from_value)
                to_d = triggered_d + timedelta(days=pg_tl.to_value)
                tl_ranges.append(TimelineDateRange(
                    id=pg_tl.id, from_date=from_d, to_date=to_d, is_cha=True,
                    lineage_id=pg_tl.lineage_id,
                ))
        elif cha.recommendation_type == "QA":
            # UCAT pipe-3: Q&A timelines live in pg_timelines too,
            # discriminated by standard_response_id. Anchor and lock
            # behaviour mirror PG/SP — they're CHA-flavoured for
            # date-shift purposes (don't move on crop_start change).
            qa_timelines = (await db.execute(
                select(Timeline).where(Timeline.standard_response_id == cha.recommendation_id)
            )).scalars().all()
            for qa_tl in qa_timelines:
                from_d = triggered_d + timedelta(days=qa_tl.from_value)
                to_d = triggered_d + timedelta(days=qa_tl.to_value)
                tl_ranges.append(TimelineDateRange(
                    id=qa_tl.id, from_date=from_d, to_date=to_d, is_cha=True,
                    lineage_id=qa_tl.lineage_id,
                ))

    # 2026-09-28 — MANUAL_ACK lock signal. Advisory-Only Mode
    # farmers record offline purchases via
    # PracticeAcknowledgement.purchased_at (no OrderItem created).
    # Feed the set of TL lineage_ids carrying any purchased_at row
    # into compute_date_shifts so those TLs get their content
    # frozen through the shift — matches the PO-lock behaviour for
    # in-app orders. Only Advisory-Only subs write purchased_at;
    # Regular Mode never does, so this query yields an empty set
    # there and the guard is a no-op.
    from app.modules.advisory.models import PracticeAcknowledgement
    manual_ack_lineage_rows = (await db.execute(
        select(PracticeAcknowledgement.timeline_lineage_id).where(
            PracticeAcknowledgement.subscription_id == sub.id,
            PracticeAcknowledgement.purchased_at.is_not(None),
        ).distinct()
    )).scalars().all()
    manual_ack_lineage_ids = {lid for lid in manual_ack_lineage_rows if lid}

    # Compute shifts
    shifts, delta_days = compute_date_shifts(
        tl_ranges, old_start, new_start, today, active_items,
        manual_ack_lineage_ids=manual_ack_lineage_ids,
    )

    # Update start date (use the parsed datetime, not the raw string)
    sub.crop_start_date = new_start_dt

    # Shift active orders by delta (BL-05b step 6: order.date_from /
    # date_to shift universally so they remain consistent with the new
    # timeline windows).
    for order in orders:
        if hasattr(order.date_from, 'date'):
            order.date_from = order.date_from + timedelta(days=delta_days)
            order.date_to = order.date_to + timedelta(days=delta_days)

    # DBS V1 sync-close: when the new start_date is today or in the
    # past, BL-04a step 5 says all DBS practices are removed at
    # midnight UTC of crop_start_date. The hourly timeline-archive
    # sweep catches this naturally, but the farmer expects the order
    # to "end immediately" on a start-date advance — so we mirror
    # the archive synchronously here. See memory
    # `project_rootstalk_dbs_v1.md`.
    if new_start <= today:
        from app.services.order_events import record_event as _record_event
        dbs_tl_ids = {
            tl.id for tl in timelines
            if (tl.from_type.value if hasattr(tl.from_type, 'value') else str(tl.from_type)) == "DBS"
        }
        if dbs_tl_ids and orders:
            close_statuses = [
                OrderItemStatus.PENDING,
                OrderItemStatus.POSTPONED,
                OrderItemStatus.NOT_AVAILABLE,
            ]
            dbs_items = (await db.execute(
                select(OrderItem).where(
                    OrderItem.order_id.in_([o.id for o in orders]),
                    OrderItem.timeline_id.in_(dbs_tl_ids),
                    OrderItem.archived_at.is_(None),
                    OrderItem.status.in_(close_statuses),
                )
            )).scalars().all()
            from datetime import datetime as _dt2, timezone as _tz2
            now_ts = _dt2.now(_tz2.utc)
            for item in dbs_items:
                item.archived_at = now_ts
                prev = item.status.value if hasattr(item.status, "value") else item.status
                await _record_event(
                    db,
                    lineage_id=item.lineage_id,
                    event_type="TIMELINE_EXPIRED",
                    actor_role="SYSTEM",
                    order_id=item.order_id,
                    order_item_id=item.id,
                    prev_status=prev,
                    new_status=None,
                    metadata={"reason": "dbs_start_date_advanced"},
                )

    # 2026-09-28 — shift PracticeAcknowledgement.occurrence_date on
    # CCA acks by delta_days so they stay attached to the same TL
    # after the calendar slide. Ack rows key on (sub, lineage_id,
    # practice_id, occurrence_date); without this shift, the ack's
    # occurrence_date would no longer match the newly-computed
    # rendering date and the farmer would see previously-recorded
    # purchases disappear. Skip CHA-anchored acks — CHA TLs are
    # triggered_at-anchored and don't move on crop_start change,
    # so their acks must not move either. Also skip when delta_days
    # is zero.
    if delta_days != 0 and cca_lineage_ids:
        cca_ack_rows = (await db.execute(
            select(PracticeAcknowledgement).where(
                PracticeAcknowledgement.subscription_id == sub.id,
                PracticeAcknowledgement.timeline_lineage_id.in_(cca_lineage_ids),
            )
        )).scalars().all()
        for ack in cca_ack_rows:
            if ack.occurrence_date is not None:
                ack.occurrence_date = ack.occurrence_date + timedelta(days=delta_days)

    # BL-05b step 7: for dealer-postponed items whose timeline shifted,
    # the dealer's `postponed_until` must also shift by `delta_days`.
    # CHA / SP / PG / QA timelines are anchored to triggered_at and do
    # NOT shift on crop_start_date change — so only CCA timelines on
    # this package qualify. OrderItem.timeline_id points at the
    # package's `timelines` table directly; that's the right filter.
    if delta_days != 0:
        package_tl_ids = {tl.id for tl in timelines}
        if package_tl_ids:
            postponed_items = (await db.execute(
                select(OrderItem).where(
                    OrderItem.order_id.in_([o.id for o in orders]),
                    OrderItem.status == OrderItemStatus.POSTPONED,
                    OrderItem.postponed_until.isnot(None),
                    OrderItem.timeline_id.in_(package_tl_ids),
                )
            )).scalars().all()
            for item in postponed_items:
                item.postponed_until = item.postponed_until + timedelta(days=delta_days)

    # Defensive: also clear any lingering SENT START_DATE alerts on
    # the update path. Should be a no-op (first-set already flipped
    # them) but covers test scenarios + races where an old SENT row
    # exists from before the flip-on-set was added (2026-05-31).
    from app.modules.subscriptions.models import (
        Alert, AlertStatus, AlertType,
    )
    from sqlalchemy import update as sa_update
    await db.execute(
        sa_update(Alert)
        .where(
            Alert.subscription_id == sub.id,
            Alert.alert_type == AlertType.START_DATE,
            Alert.status == AlertStatus.SENT,
        )
        .values(status=AlertStatus.READ)
    )

    await db.commit()
    return {
        "detail": "Start date updated",
        "crop_start_date": sub.crop_start_date,
        "delta_days": delta_days,
        "timelines_shifted": len(shifts),
        "locked_timelines": sum(1 for s in shifts if s.was_locked),
    }


@router.get("/farmer/subscriptions/{subscription_id}/advisory/next-date")
async def get_next_advisory_date(
    subscription_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return the date of the next upcoming DAS practice for this subscription."""
    from datetime import date as dt_date

    sub = await _get_subscription(db, subscription_id, current_user.id)
    if not sub.crop_start_date:
        return {"next_date": None, "reason": "no_start_date"}

    start = sub.crop_start_date.date() if hasattr(sub.crop_start_date, 'date') else sub.crop_start_date
    today = dt_date.today()
    day_offset = (today - start).days

    timelines = (await db.execute(
        select(Timeline).where(Timeline.package_id == sub.package_id)
    )).scalars().all()

    upcoming = [
        tl for tl in timelines
        if (tl.from_type.value if hasattr(tl.from_type, 'value') else str(tl.from_type)) == "DAS"
        and int(tl.from_value) > day_offset
    ]
    if not upcoming:
        return {"next_date": None, "reason": "no_more_practices"}

    next_tl = min(upcoming, key=lambda t: int(t.from_value))
    next_date = start + timedelta(days=int(next_tl.from_value))
    return {
        "next_date": next_date.isoformat(),
        "timeline_name": next_tl.name,
        "days_until": int(next_tl.from_value) - day_offset,
    }


# ── Promoter Assignment Flow ───────────────────────────────────────────────────

class PromoterAssignRequest(BaseModel):
    farmer_phone: str
    package_id: str
    promoter_type: str = "DEALER"
    # `client_id` is required for Dealer-Promoters (multi-client), and
    # optional-or-absent for Facilitator-Promoters where the server
    # derives it from the F-P's locked binding (spec §11.2). When sent
    # by an F-P, the value must match the locked binding — mismatch is
    # a 403, not silent overwrite.
    client_id: Optional[str] = None
    # F-P B2 (2026-05-29) — P-V answers captured on the F-P side and
    # persisted on the new Subscription so the volume calc has the
    # measure context immediately, not on a later farmer touch. Exactly
    # one branch must be supplied:
    #   AREA_WISE  → farm_area_acres
    #   PLANT_WISE → number_of_plants + planting_year
    farm_area_acres: Optional[float] = None
    number_of_plants: Optional[int] = None
    planting_year: Optional[int] = None


@router.post("/promoter/assignments/initiate", status_code=201)
async def initiate_assignment(
    request: PromoterAssignRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Promoter assigns advisory to farmer. Farmer must approve.

    Policy (Phase C, 2026-05-04): the gate is the **promoter's personal
    allocation balance** for this company, not the company-wide pool.
    A promoter who has exhausted their share is blocked from assigning
    further until the CA reallocates. The unit is consumed atomically
    at initiate time. Farmer self-subscribe is unchanged and remains
    independent of the company pool.

    F-P B2 (2026-05-29):
      • For `promoter_type=FACILITATOR`, `client_id` is derived
        server-side from the F-P's locked binding (spec §11.2 — one
        Client at a time). If the request also carries client_id, it
        must match — mismatch is a 403 to prevent silent overwrite.
      • P-V answers are persisted on the new Subscription: exactly one
        of {farm_area_acres} or {number_of_plants + planting_year}
        must be supplied. The corresponding *_confirmed_at column is
        stamped now since the F-P explicitly answered.
      • Rejection no longer leaves the unit consumed — the
        farmer-respond path calls `refund_to_promoter` (see B2 wiring).
    """
    from app.modules.auth.service import get_user_by_phone
    from app.modules.coaching.service import (
        guard_coaching_workspace_onboarding,
        guard_coaching_assignment_target,
    )
    from app.modules.internal_training.service import (
        is_in_active_training_session,
    )
    from app.services.promoter_pool import (
        consume_for_assignment, get_promoter_balance,
    )

    # 2026-12-16 — Internal Training: when the actor is a trainee in an
    # ACTIVE session, the quota check (promoter_balance + consume) is
    # bypassed, but the rest of the flow (Subscription + PromoterAssignment
    # at PENDING_FARMER_APPROVAL + FCM to farmer + alerts) runs normally
    # so trainees experience the full assignment → farmer-accepts → appears
    # in My Farmers cycle. effective_client_id = workspace (from
    # _resolve_promoter_locked_client short-circuit on this helper).
    training_sess = await is_in_active_training_session(db, current_user.id)
    is_training_assign = (
        training_sess is not None and training_sess.workspace_client_id is not None
    )

    # ── Resolve client_id (server-derived for F-P, request-supplied
    #    for Dealer-Promoters). ─────────────────────────────────────
    if request.promoter_type == "FACILITATOR":
        locked = await _resolve_promoter_locked_client(db, current_user)
        if request.client_id and request.client_id != locked.id:
            raise HTTPException(status_code=403, detail={
                "code": "client_id_mismatch",
                "message": (
                    "Facilitator-Promoter cannot assign for a Client other "
                    "than their locked binding."
                ),
            })
        effective_client_id = locked.id
    else:
        if not request.client_id:
            raise HTTPException(status_code=422, detail={
                "code": "client_id_required",
                "message": "client_id is required for Dealer-Promoter assignments.",
            })
        effective_client_id = request.client_id

    # Coaching Sandbox — inside an is_coaching workspace, the student
    # (acting as facilitator/dealer promoter) may only assign advisory
    # to their own approved phone. Blocks leaking real strangers'
    # phones into the practice workspace. No-op for real clients.
    await guard_coaching_workspace_onboarding(
        db, effective_client_id, target_phone=request.farmer_phone,
    )

    # Coaching Sandbox — INBOUND direction (2026-10-14). The guard
    # above blocks a coaching student's workspace from onboarding
    # strangers; this one blocks a real external promoter from
    # reaching a coaching student. Resolve the target by phone first;
    # no-op when the phone maps to no user yet (new farmer) or to a
    # real (non-coaching) user. See `guard_coaching_assignment_target`
    # for the full rationale.
    _target_user = await get_user_by_phone(db, request.farmer_phone)
    if _target_user is not None:
        await guard_coaching_assignment_target(
            db,
            farmer_user_id=_target_user.id,
            promoter_user_id=current_user.id,
        )

    # 2026-08-10 — stepdown-request block. Once a promoter requests to
    # step down, they can't take on NEW farmers even before the CA
    # approves — the whole point of the request is "I'm winding down."
    # In-flight work (order routing, existing farmer relationships)
    # is unaffected; only new assignments are refused here.
    from app.modules.clients.models import ClientPromoter
    cp_check = (await db.execute(
        select(ClientPromoter).where(
            ClientPromoter.user_id == current_user.id,
            ClientPromoter.client_id == effective_client_id,
            ClientPromoter.promoter_type == request.promoter_type,
            ClientPromoter.status == "ACTIVE",
        )
    )).scalar_one_or_none()
    if cp_check is not None and cp_check.promoter_request_status == "STEPDOWN_REQUESTED":
        raise HTTPException(status_code=409, detail={
            "code": "stepdown_requested",
            "message": (
                "You've requested to step down from the Promoter role at this "
                "company — no new farmer assignments can be initiated until "
                "the company reviews your request."
            ),
        })

    # ── Validate optional measure inputs. ─────────────────────────
    # User direction 2026-05-30: the Promoter no longer enters the
    # farmer's farm area / plant count at assign time. Both are the
    # farmer's data — they set + confirm them on the Crop Dashboard
    # post-accept via `/farmer/subscriptions/{sid}/farm-area` (or
    # `/plant-count`). The PWA Promoter flow drops the measure stage
    # entirely. The backend still ACCEPTS the fields if supplied
    # (legacy / direct API callers) but no longer requires them.
    # XOR + partial-plant-wise validation stays — if someone DOES
    # supply, they have to supply consistently.
    area_given = request.farm_area_acres is not None
    plant_n_given = request.number_of_plants is not None
    plant_y_given = request.planting_year is not None
    plant_given = plant_n_given or plant_y_given
    if area_given and plant_given:
        raise HTTPException(status_code=422, detail={
            "code": "measure_conflict",
            "message": (
                "Supply at most one of {farm_area_acres} OR "
                "{number_of_plants + planting_year}, not both."
            ),
        })
    if plant_given and not (plant_n_given and plant_y_given):
        raise HTTPException(status_code=422, detail={
            "code": "plant_wise_incomplete",
            "message": "Plant-wise assignments need both number_of_plants and planting_year.",
        })

    farmer = await get_user_by_phone(db, request.farmer_phone)
    if not farmer:
        raise HTTPException(status_code=404, detail="Farmer not found. They must be registered in the PWA first.")

    # 2026-12-16 — Skip quota flow entirely for training. Trainees
    # can push-assign unlimited packages; the workspace Client has no
    # PromoterAllocation rows anyway.
    if not is_training_assign:
        promoter_balance = await get_promoter_balance(
            db, effective_client_id, current_user.id,
        )
        if promoter_balance <= 0:
            raise HTTPException(
                status_code=422,
                detail=(
                    "You have no subscriptions allocated for this company. "
                    "Ask the company admin to allocate units to you before assigning advisories to farmers."
                ),
            )

        # Atomically consume one unit from the promoter's allocation. The
        # SELECT FOR UPDATE inside `consume_for_assignment` serialises
        # concurrent initiate calls against the same promoter so we never
        # over-spend their balance.
        try:
            await consume_for_assignment(
                db, client_id=effective_client_id, promoter_user_id=current_user.id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

    now = datetime.now(timezone.utc)
    # 2026-05-30 — Promoter-assigned subs go straight to ACTIVE on
    # initiate. The kitty check above + `consume_for_assignment`
    # mean the unit is already paid for, so a separate WAITLISTED
    # state was misleading (it conflated "awaiting payment" with
    # "awaiting farmer's nod"). Per user direction: drop WAITLISTED
    # from the Promoter path; the "awaiting farmer approval" state
    # lives only on the PromoterAssignment row.
    # Advisory-Only Mode snapshot (see farmer subscribe path above).
    _client_for_snapshot = await db.get(Client, effective_client_id)
    # Two-tier pricing (2026-12-19): ASSIGNED subs snapshot the base
    # from platform_settings for settlement-report consistency, but
    # markup is always 0 — markup is a SELF-sub-only concept. The
    # amount actually consumed from the Client's pool stays on
    # subscription_fee_paise via Client.subscription_fee_paise (as
    # today), not on base+markup.
    from app.services.self_subscribe_pricing import resolve_base_only_price
    _ap = await resolve_base_only_price(db, effective_client_id)
    sub = Subscription(
        farmer_user_id=farmer.id,
        client_id=effective_client_id,
        package_id=request.package_id,
        promoter_user_id=current_user.id,
        # 2026-11-17 — Immutable signup attribution for ASSIGNED subs.
        # Copies promoter_user_id at create time; stays as the audit
        # anchor even if the Follow-up Promoter mutation later
        # rewrites promoter_user_id (e.g. when the original leaves).
        signup_promoter_user_id=current_user.id,
        subscription_type=SubscriptionType.ASSIGNED,
        status=SubscriptionStatus.ACTIVE,
        subscription_date=now,
        advisory_only_mode=bool(_client_for_snapshot and _client_for_snapshot.advisory_only_mode),
        dealer_list_enabled=bool(_client_for_snapshot and _client_for_snapshot.dealer_list_enabled),
        subscription_fee_paise=(_client_for_snapshot.subscription_fee_paise if _client_for_snapshot else None),
        base_subscription_fee_paise=_ap.base_paise,
        markup_paise=0,
        input_alert_lead_days=(_client_for_snapshot.input_alert_lead_days if _client_for_snapshot else None),
        in_app_orders_enabled=(bool(_client_for_snapshot.in_app_orders_enabled) if (_client_for_snapshot and _client_for_snapshot.in_app_orders_enabled is not None) else None),
    )
    # Only persist + stamp _confirmed_at when the caller actually
    # provided the measure. Neither branch is the new default — the
    # farmer fills them in on the Crop Dashboard after accept.
    if area_given:
        sub.farm_area_acres = request.farm_area_acres
        sub.farm_area_confirmed_at = now
    elif plant_n_given and plant_y_given:
        sub.number_of_plants = request.number_of_plants
        sub.planting_year = request.planting_year
        sub.plant_count_confirmed_at = now
    db.add(sub)
    await db.flush()
    sub.reference_number = await _generate_reference_for_sub(db, sub.client_id)

    assignment = PromoterAssignment(
        subscription_id=sub.id,
        promoter_user_id=current_user.id,
        promoter_type=request.promoter_type,
        status=AssignmentStatus.PENDING_FARMER_APPROVAL,
    )
    db.add(assignment)
    await db.commit()

    # 2026-08-21 — fire the START_DATE alert to farmer + promoter
    # right now, so the assigning promoter (and the farmer) hear
    # about the sub inside the same evening. The daily-alerts task
    # skips PENDING_FARMER_APPROVAL subs entirely, so without this
    # nothing would land until the farmer accepts and the next
    # 11:30 IST batch runs. Best-effort — alert failures must not
    # roll back the assignment.
    try:
        from app.tasks.alerts import send_alerts_now_for_subscription
        await send_alerts_now_for_subscription(db, sub.id)
        await db.commit()
    except Exception as _e:
        import logging as _logging
        _logging.getLogger(__name__).warning(
            f"Synchronous alert on assignment failed for sub {sub.id}: {_e}"
        )

    # 2026-05-31 — notify the farmer that a Promoter has assigned a
    # package and is awaiting their approval. Without this, the
    # farmer only finds out by chance the next time they open the
    # PWA Home. Silently best-effort — a missing FCM token or
    # network blip mustn't fail the assignment itself.
    if farmer.fcm_token:
        try:
            from app.services.fcm_service import send_fcm
            promoter_label = (
                "Dealer" if request.promoter_type == "DEALER" else "Facilitator"
            )
            await send_fcm(
                token=farmer.fcm_token,
                title="Advisory assignment request",
                body=(
                    f"{promoter_label} {current_user.name or 'a promoter'} "
                    f"has sent you an advisory subscription. Open the app to "
                    f"approve or decline."
                ),
                data={
                    "type": "PROMOTER_ASSIGNMENT_RECEIVED",
                    "subscription_id": sub.id,
                    "assignment_id": assignment.id,
                    "click_action": f"/assignment/{sub.id}",
                },
            )
        except Exception:
            pass

    return {"subscription_id": sub.id, "assignment_id": assignment.id, "status": "Awaiting farmer approval"}


# Alerts E (2026-05-29) — F-P dashboard of subscriptions where they
# are the effective alert recipient. Covers both the explicit override
# (`extra_alert_user_id == current_user.id`) and the auto-promoter
# default for ASSIGNED subs (`promoter_user_id == current_user.id`
# AND no override AND not opted out).

@router.get("/promoter/me/alert-subscriptions")
async def my_alert_subscriptions(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Subscriptions where the current user is the effective extra
    alert recipient — covers both explicit overrides (the farmer typed
    your number) and auto-promoter defaults (ASSIGNED sub, you're the
    assigning promoter, farmer hasn't customised).

    Returns one row per subscription with the farmer + crop + package
    info the PWA needs to render the list, plus `source` so the F-P
    can see which path made them the recipient."""
    from app.modules.subscriptions.models import SubscriptionType

    explicit = (await db.execute(
        select(Subscription, Package, User)
        .join(Package, Package.id == Subscription.package_id)
        .join(User, User.id == Subscription.farmer_user_id)
        .where(
            Subscription.extra_alert_user_id == current_user.id,
            Subscription.alerts_extra_disabled.is_(False),
            Subscription.status == SubscriptionStatus.ACTIVE,
        )
    )).all()

    auto = (await db.execute(
        select(Subscription, Package, User)
        .join(Package, Package.id == Subscription.package_id)
        .join(User, User.id == Subscription.farmer_user_id)
        .where(
            Subscription.promoter_user_id == current_user.id,
            Subscription.subscription_type == SubscriptionType.ASSIGNED,
            Subscription.extra_alert_user_id.is_(None),
            Subscription.alerts_extra_disabled.is_(False),
            Subscription.status == SubscriptionStatus.ACTIVE,
        )
    )).all()

    seen: set[str] = set()
    out: list[dict] = []
    for sub, pkg, farmer in explicit:
        seen.add(sub.id)
        out.append({
            "subscription_id": sub.id,
            "client_id": sub.client_id,
            "package_id": pkg.id,
            "package_name": pkg.name,
            "crop_cosh_id": pkg.crop_cosh_id,
            "farmer_user_id": farmer.id,
            "farmer_name": farmer.name,
            "farmer_phone": farmer.phone,
            "reference_number": sub.reference_number,
            "source": "override",
        })
    for sub, pkg, farmer in auto:
        if sub.id in seen:
            continue   # explicit beats auto if data drift gave us both
        out.append({
            "subscription_id": sub.id,
            "client_id": sub.client_id,
            "package_id": pkg.id,
            "package_name": pkg.name,
            "crop_cosh_id": pkg.crop_cosh_id,
            "farmer_user_id": farmer.id,
            "farmer_name": farmer.name,
            "farmer_phone": farmer.phone,
            "reference_number": sub.reference_number,
            "source": "auto_promoter",
        })
    out.sort(key=lambda r: (r["source"] != "override", (r["farmer_name"] or "").lower()))
    return out


@router.get("/promoter/me/incoming-alerts")
async def my_incoming_alerts(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Actual unread alerts addressed to this promoter.

    Returns one row per Alert with status=SENT (i.e. the farmer
    hasn't marked it read yet — once the farmer reads it, it
    disappears from the promoter's list, matching the spec rule
    "alerts vanish once the task is over from the farmer's end").

    Decorated with farmer identity + photo, the subscription's
    reference number, the company display name, the crop's English
    name from Cosh, plot discriminators (measure, acres / plants,
    start date / planting year), and the alert type so the PWA
    can render a rich card for each alert.

    No package_name in the response — the promoter doesn't need it.
    """
    from app.modules.subscriptions.models import (
        Alert, AlertStatus, AlertType,
    )
    from app.modules.sync.models import CoshCoreItem
    from app.modules.clients.models import Client
    from app.services.cosh_crop_view import get_measure_for_biological_name

    rows = (await db.execute(
        select(Alert, Subscription, Package, User)
        .join(Subscription, Subscription.id == Alert.subscription_id)
        .join(Package, Package.id == Subscription.package_id)
        .join(User, User.id == Subscription.farmer_user_id)
        .where(
            Alert.recipient_user_id == current_user.id,
            Alert.status == AlertStatus.SENT,
            Subscription.status == SubscriptionStatus.ACTIVE,
            # 2026-09-18 bug fix — the farmer's own Alert row is
            # written for internal audit + supersede tracking, not for
            # promoter/dealer/facilitator consumption. Excluding it
            # here means a user who wears BOTH the farmer AND the
            # dealer/facilitator hat (like 9901399939) doesn't see
            # his own SELF-sub alerts on the dealer alerts-incoming
            # feed. The FARMER always receives SMS + FCM via the
            # notification channels — that's the "farmer receiving
            # an alert" contract.
            Alert.recipient_user_id != Subscription.farmer_user_id,
        )
        .order_by(Alert.sent_at.desc())
    )).all()

    if not rows:
        return []

    # Resolve crop names in one batch, preferring the recipient's language.
    lang = current_user.language_code or "en"
    crop_ids = {pkg.crop_cosh_id for _, _, pkg, _ in rows if pkg.crop_cosh_id}
    crop_name_by_id: dict[str, str | None] = {}
    if crop_ids:
        for r in (await db.execute(
            select(CoshCoreItem.cosh_id, CoshCoreItem.translations)
            .where(CoshCoreItem.cosh_id.in_(crop_ids))
        )).all():
            tr = r.translations or {}
            if isinstance(tr, dict):
                crop_name_by_id[r.cosh_id] = pick_translation(tr, lang, "") or None
            else:
                crop_name_by_id[r.cosh_id] = None

    # Per-crop AREA_WISE / PLANT_WISE measure from Cosh — drives the
    # acres-vs-plants discriminator on the card. Same single-source
    # helper used by /farmer/my-subscriptions.
    measure_by_crop: dict[str, str] = {}
    for cid in crop_ids:
        measure = await get_measure_for_biological_name(db, cid)
        measure_by_crop[cid] = measure or "AREA_WISE"

    # Resolve client display name in one batch — so the alert card
    # can say "RT-26-000123 · ABC Agritech" without a per-row hop.
    client_ids = {sub.client_id for _, sub, _, _ in rows}
    client_display_by_id: dict[str, str | None] = {}
    if client_ids:
        for cid, display, full in (await db.execute(
            select(Client.id, Client.display_name, Client.full_name)
            .where(Client.id.in_(client_ids))
        )).all():
            client_display_by_id[cid] = display or full

    # 2026-11-28 — advisory_visible per alert row. True when the
    # viewing user has an ACTIVE PromoterAssignment on the alert's
    # subscription — i.e. they're a Promoter (or Follow-up Promoter)
    # on that sub in addition to being the alert recipient. Lets
    # the PWA offer a tap-through from the alert to the farmer's
    # advisory ("I see Suresh has input due — let me open his
    # advisory to see what"). Pure read-only; auth on
    # /promoter/assignments/{sid}/today is unchanged (still enforces
    # ACTIVE assignment at the endpoint).
    sub_ids = {sub.id for _, sub, _, _ in rows}
    advisory_visible_sub_ids: set[str] = set()
    if sub_ids:
        rows_vis = (await db.execute(
            select(PromoterAssignment.subscription_id).where(
                PromoterAssignment.subscription_id.in_(sub_ids),
                PromoterAssignment.promoter_user_id == current_user.id,
                PromoterAssignment.status == AssignmentStatus.ACTIVE,
            )
        )).scalars().all()
        advisory_visible_sub_ids = set(rows_vis)

    out = []
    for alert, sub, pkg, farmer in rows:
        measure = measure_by_crop.get(pkg.crop_cosh_id, "AREA_WISE") if pkg.crop_cosh_id else "AREA_WISE"
        out.append({
            "alert_id": alert.id,
            "alert_type": (
                alert.alert_type.value
                if hasattr(alert.alert_type, "value")
                else alert.alert_type
            ),
            "sent_at": alert.sent_at,
            "subscription_id": sub.id,
            "subscription_reference_number": sub.reference_number,
            "client_id": sub.client_id,
            "client_display_name": client_display_by_id.get(sub.client_id),
            "farmer_user_id": farmer.id,
            "farmer_name": farmer.name,
            "farmer_phone": farmer.phone,
            "farmer_photo_url": farmer.photo_url,
            "crop_cosh_id": pkg.crop_cosh_id,
            "crop_name": crop_name_by_id.get(pkg.crop_cosh_id) if pkg.crop_cosh_id else None,
            "crop_measure": measure,
            # Plot discriminators. The PWA renders only the segments
            # whose backing field is set; for START_DATE alerts the
            # start_date / planting_year are intentionally suppressed
            # on the card (showing them would mock the very alert
            # asking the farmer to set them).
            "crop_start_date": sub.crop_start_date,
            "farm_area_acres": float(sub.farm_area_acres) if sub.farm_area_acres is not None else None,
            "area_unit": sub.area_unit,
            "number_of_plants": sub.number_of_plants,
            "planting_year": sub.planting_year,
            "advisory_visible": sub.id in advisory_visible_sub_ids,
        })
    return out


# F-P View Packages (2026-05-29) — F-P-side read-only advisory view.

@router.get("/promoter/assignments/{subscription_id}/today")
async def promoter_assignment_today(
    subscription_id: str,
    for_date: Optional[date] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """F-P read-only view of a farmer's assigned advisory.

    Mirrors `/farmer/advisory/today` but scoped to ONE subscription
    that the F-P assigned and is still ACTIVE. Strips conditional-
    question fields (`has_pending_question`, `pending_conditional_question`,
    `blank_path_questions`) before returning — those are the farmer's
    interactive prompts and the F-P shouldn't see / answer them.

    Auth: PromoterAssignment.promoter_user_id == current_user.id AND
    status == ACTIVE. 404 if the assignment doesn't exist or isn't
    owned by this user; 409 if the assignment isn't ACTIVE yet.
    Returns a single AdvisoryDay dict (the farmer endpoint's list
    element shape), or 404 if the sub has no crop_start_date /
    is not yet renderable.

    2026-11-28 — Added `for_date` query param (same shape as
    /farmer/advisory/today) so the promoter PWA can offer
    Previous / Today / Next day navigation. Default is today when
    omitted."""
    # 2026-11-27 — Filter by ACTIVE. After the 2026-11-17 Follow-up
    # Promoter widening, a sub that's been reassigned has TWO rows:
    # the old assignment flipped to REVOKED_BY_RM + the new ACTIVE
    # for the follow-up user. Without the status filter,
    # scalar_one_or_none() raises MultipleResultsFound → 500 → the
    # follow-up promoter can't see any advisory. Filtering to ACTIVE
    # returns the one current row. The 409 "assignment_not_active"
    # branch below is now defensive-only since no non-ACTIVE row can
    # match this query — kept intact so a future status change
    # still fails loudly.
    assignment = (await db.execute(
        select(PromoterAssignment).where(
            PromoterAssignment.subscription_id == subscription_id,
            PromoterAssignment.status == AssignmentStatus.ACTIVE,
        )
    )).scalar_one_or_none()
    if assignment is None or assignment.promoter_user_id != current_user.id:
        # Conflate not-found and not-owner to avoid leaking
        # subscription_ids to a wrong-promoter probe.
        raise HTTPException(status_code=404, detail="Assignment not found.")
    if assignment.status != AssignmentStatus.ACTIVE:
        raise HTTPException(status_code=409, detail={
            "code": "assignment_not_active",
            "message": (
                f"Assignment is {assignment.status} — read-only advisory "
                "only renders for ACTIVE assignments."
            ),
        })

    sub = (await db.execute(
        select(Subscription).where(Subscription.id == subscription_id)
    )).scalar_one_or_none()
    if sub is None:
        raise HTTPException(status_code=404, detail="Subscription not found.")

    days = await _today_advisory_for_user(
        db,
        farmer_user_id=sub.farmer_user_id,
        only_subscription_id=subscription_id,
        lang=current_user.language_code or "en",
        for_date=for_date,
    )
    if not days:
        # Active assignment but no rendered window yet (e.g. farmer
        # hasn't set crop_start_date). Surface a 404 so the PWA can
        # render an "Awaiting farmer to set the start date" empty
        # state rather than a half-empty advisory.
        raise HTTPException(status_code=404, detail={
            "code": "no_advisory_yet",
            "message": (
                "The farmer hasn't started the crop yet — advisory will "
                "appear once they set the start date."
            ),
        })

    day = days[0]
    # 2026-06-23 — Per user direction, the F-P sees the same advisory
    # state the farmer sees so the two stay aligned in phone calls.
    # Previously this stripped pending_conditional_question /
    # blank_path_questions / has_pending_question because the F-P
    # shouldn't ACT on them; the PWA now renders them read-only
    # (no Yes/No buttons) so the F-P knows what the farmer is being
    # asked. Same shape, no stripping.
    return day


@router.get("/promoter/assignments/{subscription_id}/cluster")
async def promoter_assignment_cluster(
    subscription_id: str,
    offset: int = 0,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Promoter read-only mirror of /farmer/advisory/cluster.

    2026-11-28 — Added for exact parity with the farmer's cluster
    navigation. When the sub is Advisory-Only Mode, the farmer walks
    chapters (overlapping-timeline clusters) via Prev/Today/Next.
    The promoter should see the same thing — same chapter boundaries,
    same position chip, same date range — so phone conversations stay
    aligned. See `_cluster_payload_for_sub` for the shared body.

    Auth: PromoterAssignment.promoter_user_id == current_user.id AND
    status == ACTIVE on this sub. Same gate as the sibling
    /promoter/assignments/{sid}/today endpoint; mirrors its
    2026-11-27 ACTIVE-filter fix for the Multi-Results trap.

    Regular-Mode subs have no cluster concept — the farmer sees only
    today. This endpoint will still return the cluster payload
    (useful for debugging / parity check) but the PWA shouldn't call
    it on non-advisory-only subs.
    """
    assignment = (await db.execute(
        select(PromoterAssignment).where(
            PromoterAssignment.subscription_id == subscription_id,
            PromoterAssignment.status == AssignmentStatus.ACTIVE,
        )
    )).scalar_one_or_none()
    if assignment is None or assignment.promoter_user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Assignment not found.")

    sub = await db.get(Subscription, subscription_id)
    if sub is None:
        raise HTTPException(status_code=404, detail="Subscription not found.")
    if sub.status != SubscriptionStatus.ACTIVE:
        raise HTTPException(status_code=400, detail={"code": "sub_not_active"})
    if sub.crop_start_date is None:
        raise HTTPException(status_code=400, detail={"code": "no_crop_start"})
    pkg = (await db.execute(
        select(Package).where(Package.id == sub.package_id, Package.status == "ACTIVE"),
    )).scalar_one_or_none()
    if pkg is None:
        raise HTTPException(status_code=404, detail={"code": "no_package"})

    return await _cluster_payload_for_sub(
        db, sub=sub, pkg=pkg, offset=offset,
        lang=current_user.language_code or "en",
        # Always render from the FARMER'S perspective — the sub's
        # farmer, not the viewing promoter. The promoter is read-only
        # here; they see what the farmer sees.
        farmer_user_id=sub.farmer_user_id,
    )


# F-P B3 (2026-05-29) — F-P self-cancel of a pending assignment.
WITHDRAW_FCM_TITLE = "Subscription offer withdrawn"
WITHDRAW_FCM_BODY = (
    "Your subscription offer was withdrawn before you responded. "
    "Reach out to the person who sent it if you'd like a new one."
)


@router.delete("/promoter/assignments/{assignment_id}", status_code=200)
async def promoter_cancel_assignment(
    assignment_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """F-P withdraws a pending assignment before the farmer responds.

    Refunds 1 unit to the kitty, cancels the linked Subscription,
    sets the Assignment to CANCELLED_BY_PROMOTER, and notifies the
    farmer (FCM PROMOTER_ASSIGNMENT_WITHDRAWN).

    Auth: only the F-P who created the row can withdraw it.
    State: only PENDING_FARMER_APPROVAL — already-ACTIVE / rejected /
    expired / withdrawn rows refuse with 409 to keep the refund
    naturally idempotent."""
    from app.services.promoter_pool import refund_to_promoter

    assignment = (await db.execute(
        select(PromoterAssignment).where(PromoterAssignment.id == assignment_id)
    )).scalar_one_or_none()
    if assignment is None:
        raise HTTPException(status_code=404, detail="Assignment not found.")
    if assignment.promoter_user_id != current_user.id:
        raise HTTPException(status_code=403, detail={
            "code": "not_assignment_owner",
            "message": "Only the promoter who created this assignment can cancel it.",
        })
    if assignment.status != AssignmentStatus.PENDING_FARMER_APPROVAL:
        raise HTTPException(status_code=409, detail={
            "code": "assignment_not_pending",
            "message": f"Cannot cancel an assignment in status {assignment.status}.",
        })

    sub = (await db.execute(
        select(Subscription).where(Subscription.id == assignment.subscription_id)
    )).scalar_one_or_none()
    if sub is None:
        raise HTTPException(status_code=500, detail={
            "code": "orphan_assignment",
            "message": "Assignment has no linked subscription.",
        })

    now = datetime.now(timezone.utc)
    assignment.status = AssignmentStatus.CANCELLED_BY_PROMOTER
    assignment.farmer_responded_at = now
    sub.status = SubscriptionStatus.CANCELLED
    try:
        await refund_to_promoter(
            db,
            client_id=sub.client_id,
            promoter_user_id=current_user.id,
        )
    except ValueError:
        # No allocation row — surface in logs but proceed; the
        # status flips are still correct.
        pass

    await db.commit()

    # FCM to the farmer.
    farmer = (await db.execute(
        select(User).where(User.id == sub.farmer_user_id)
    )).scalar_one_or_none()
    if farmer and farmer.fcm_token:
        from app.services.fcm_service import send_fcm
        try:
            await send_fcm(
                token=farmer.fcm_token,
                title=WITHDRAW_FCM_TITLE,
                body=WITHDRAW_FCM_BODY,
                data={
                    "type": "PROMOTER_ASSIGNMENT_WITHDRAWN",
                    "assignment_id": assignment.id,
                    "subscription_id": sub.id,
                    "click_action": "/home",
                },
            )
        except Exception:
            # Graceful degrade — DB state already correct.
            pass

    return {
        "assignment_id": assignment.id,
        "subscription_id": sub.id,
        "status": "Cancelled by promoter; unit refunded to your kitty.",
    }


@router.get("/promoter/farmer-lookup")
async def promoter_farmer_lookup(
    phone: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Check if farmer is registered and return their basic info for promoter assignment."""
    from app.modules.auth.service import get_user_by_phone
    from app.modules.coaching.service import (
        get_coaching_student_for_user, normalise_phone,
    )
    from app.modules.internal_training.service import (
        is_in_active_training_session, is_phone_in_same_training_session,
    )

    # 2026-12-16 — Internal Training: scope farmer lookup to trainees
    # in the same session (prevents real-farmer PII leakage).
    # Self-lookup passes because the trainee IS a session member.
    # Parallel sessions within the same Client are supported — gate
    # matches against actor's ACTIVE sessions only.
    training_sess = await is_in_active_training_session(db, current_user.id)
    if training_sess is not None:
        if not await is_phone_in_same_training_session(db, current_user.id, phone):
            raise HTTPException(
                status_code=404,
                detail="No farmer found with this phone number. They must register in the RootsTalk app first.",
            )

    # Coaching Sandbox — OUTBOUND. A coaching student wearing the
    # Facilitator-Promoter hat may only look up their own approved
    # phone. Prevents real farmer identities (name, id, state,
    # district) leaking into the coaching PWA. Self-lookup falls
    # through so the student can practise assigning packages to
    # themselves.
    coaching_student = await get_coaching_student_for_user(db, current_user.id)
    if coaching_student is not None:
        if normalise_phone(phone) != normalise_phone(coaching_student.approved_phone):
            raise HTTPException(
                status_code=404,
                detail="No farmer found with this phone number. They must register in the RootsTalk app first.",
            )

    farmer = await get_user_by_phone(db, phone)
    if not farmer:
        raise HTTPException(status_code=404, detail="No farmer found with this phone number. They must register in the RootsTalk app first.")

    # Coaching Sandbox — INBOUND (2026-10-14 audit). A real external
    # promoter cannot look up a coaching student's name/state/district
    # by typing the student's phone. Return the same 404 the "no such
    # user" branch returns so the real promoter can't even distinguish
    # "phone unregistered" from "phone belongs to coaching student".
    # Self-lookup already passed the outbound branch above and reached
    # the `farmer` object — the check below is a no-op for that path
    # because farmer.id == current_user.id when the student types their
    # own phone.
    farmer_student = await get_coaching_student_for_user(db, farmer.id)
    if farmer_student is not None and farmer.id != current_user.id:
        raise HTTPException(
            status_code=404,
            detail="No farmer found with this phone number. They must register in the RootsTalk app first.",
        )

    return {
        "id": farmer.id,
        "name": farmer.name,
        "phone": farmer.phone,
        "state_cosh_id": farmer.state_cosh_id,
        "district_cosh_id": farmer.district_cosh_id,
    }


@router.get("/dealer/district-advisories")
async def dealer_district_advisories(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Returns active packages in the dealer's registered district — helps dealer understand what farmers are being advised to buy."""
    from app.modules.advisory.models import PackageLocation, PackageStatus
    from app.modules.orders.router import _assert_active_dealer

    await _assert_active_dealer(db, current_user.id)
    if not current_user.district_cosh_id:
        return []

    result = await db.execute(
        select(Package, Client)
        .join(PackageLocation, PackageLocation.package_id == Package.id)
        .join(Client, Client.id == Package.client_id)
        .where(
            Package.client_id != None,  # noqa
            Package.status == PackageStatus.ACTIVE,
            PackageLocation.district_cosh_id == current_user.district_cosh_id,
            Client.status == ClientStatus.ACTIVE,
        )
        .order_by(Package.crop_cosh_id)
    )
    rows = result.all()
    return [
        {
            "package_id": pkg.id,
            "package_name": pkg.name,
            "crop_cosh_id": pkg.crop_cosh_id,
            "client_id": client.id,
            "client_name": client.display_name,
            "client_colour": client.primary_colour,
        }
        for pkg, client in rows
    ]


@router.get("/farmer/assignments/pending")
async def farmer_pending_assignments(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Returns subscriptions assigned by a Promoter that are awaiting farmer approval."""
    result = await db.execute(
        select(Subscription, PromoterAssignment)
        .join(PromoterAssignment, PromoterAssignment.subscription_id == Subscription.id)
        .where(
            Subscription.farmer_user_id == current_user.id,
            Subscription.subscription_type == SubscriptionType.ASSIGNED,
            PromoterAssignment.status == AssignmentStatus.PENDING_FARMER_APPROVAL,
        )
    )
    rows = result.all()
    promoter_ids = [assignment.promoter_user_id for _, assignment in rows]
    promoters = {}
    for pid in set(promoter_ids):
        p = (await db.execute(select(User).where(User.id == pid))).scalar_one_or_none()
        if p:
            promoters[pid] = {"name": p.name, "phone": p.phone}

    return [
        {
            "subscription_id": sub.id,
            "client_id": sub.client_id,
            "package_id": sub.package_id,
            "promoter": promoters.get(assignment.promoter_user_id, {}),
            "promoter_type": assignment.promoter_type,
            # PromoterAssignment uses `assigned_at`, not `created_at`.
            # The previous line crashed the endpoint with
            # AttributeError → 500 → PWA load() swallowed it → farmer
            # never saw the pending-approval card.
            "created_at": assignment.assigned_at,
        }
        for sub, assignment in rows
    ]


@router.get("/farmer/assignments/{subscription_id}/details")
async def get_assignment_details(
    subscription_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Returns full details of a pending assignment for farmer review."""
    from app.config import settings
    sub = await _get_subscription(db, subscription_id, current_user.id)

    # 2026-11-27 — Filter by PENDING_FARMER_APPROVAL. This endpoint
    # powers the farmer-review screen for a pending assignment. After
    # the 2026-11-17 Follow-up Promoter widening, a sub that's been
    # reassigned carries both the original REVOKED_BY_RM row and the
    # new ACTIVE follow-up row — an unfiltered query would hit
    # MultipleResultsFound. Filter to the farmer-actionable PENDING
    # row so the review screen loads deterministically.
    assignment = (await db.execute(
        select(PromoterAssignment).where(
            PromoterAssignment.subscription_id == subscription_id,
            PromoterAssignment.status == AssignmentStatus.PENDING_FARMER_APPROVAL,
        )
    )).scalar_one_or_none()
    if not assignment:
        raise HTTPException(status_code=404, detail="Not an assignment")

    package = (await db.execute(
        select(Package).where(Package.id == sub.package_id)
    )).scalar_one_or_none()
    client = (await db.execute(
        select(Client).where(Client.id == sub.client_id)
    )).scalar_one_or_none()

    # Parameter-variable selections for this package (plain-language summary)
    # 2026-09-10 — Three-tier localisation, precedence:
    #   1. Cosh-synced P/V → `cosh_core_items.translations[lang]` (Cosh path,
    #      same source the promoter's guided-step reads from).
    #   2. Custom (SE-authored) P/V → `parameter_translations` /
    #      `variable_translations` with translation_status=APPROVED.
    #   3. Fall back to the English base name.
    # Splitting these was necessary because Cosh-synced rows never populate
    # the RootsTalk translation tables — a `parameter_translations`-only join
    # left every Cosh P/V rendering English on the farmer's review screen
    # while the promoter (Cosh path) already showed Kannada for the same row.
    from sqlalchemy import and_ as _and_pv
    from app.modules.advisory.models import (
        ParameterTranslation, VariableTranslation, TranslationStatus,
    )
    from app.modules.sync.models import CoshCoreItem
    _lang = current_user.language_code or "en"
    pvs = (await db.execute(
        select(
            PackageVariable, Parameter, Variable,
            ParameterTranslation.name.label("param_loc"),
            VariableTranslation.name.label("var_loc"),
        )
        .join(Parameter, Parameter.id == PackageVariable.parameter_id)
        .join(Variable, Variable.id == PackageVariable.variable_id)
        .outerjoin(
            ParameterTranslation,
            _and_pv(
                ParameterTranslation.parameter_id == Parameter.id,
                ParameterTranslation.language_code == _lang,
                ParameterTranslation.translation_status == TranslationStatus.APPROVED,
            ),
        )
        .outerjoin(
            VariableTranslation,
            _and_pv(
                VariableTranslation.variable_id == Variable.id,
                VariableTranslation.language_code == _lang,
                VariableTranslation.translation_status == TranslationStatus.APPROVED,
            ),
        )
        .where(PackageVariable.package_id == sub.package_id)
    )).all()

    # Batch-load Cosh translations for every cosh_id referenced by this
    # package's P/V so we can layer them ahead of the SE-authored fallback.
    _cosh_ids = {
        cid
        for _, p, v, _, _ in pvs
        for cid in (p.cosh_id, v.cosh_id)
        if cid
    }
    _cosh_map: dict[str, dict] = {}
    if _cosh_ids:
        _rows = (await db.execute(
            select(CoshCoreItem.cosh_id, CoshCoreItem.translations)
            .where(CoshCoreItem.cosh_id.in_(_cosh_ids))
        )).all()
        for _cid, _tr in _rows:
            _cosh_map[_cid] = _tr or {}

    def _pv_localise(base: str, cosh_id: str | None, loc: str | None) -> str:
        if cosh_id and cosh_id in _cosh_map:
            picked = pick_translation(_cosh_map[cosh_id], _lang, base)
            if picked and picked != base:
                return picked
        return loc or base

    pv_summary = [
        {
            "parameter": _pv_localise(p.name, p.cosh_id, param_loc),
            "variable": _pv_localise(v.name, v.cosh_id, var_loc),
        }
        for _, p, v, param_loc, var_loc in pvs
    ]

    promoter = (await db.execute(
        select(User).where(User.id == assignment.promoter_user_id)
    )).scalar_one_or_none()

    # Resolve the crop's display name from Cosh — prefer the farmer's
    # language, fall back to English. Falls back to None if the crop
    # isn't in `cosh_core_items` yet.
    crop_name: str | None = None
    if package and package.crop_cosh_id:
        from app.modules.sync.models import CoshCoreItem
        lang = current_user.language_code or "en"
        row = (await db.execute(
            select(CoshCoreItem.translations).where(
                CoshCoreItem.cosh_id == package.crop_cosh_id,
            )
        )).scalar_one_or_none()
        if isinstance(row, dict):
            crop_name = pick_translation(row, lang, "") or None

    # Phase T-4: SE-authored package description surfaced in the
    # farmer's language when a translation exists; falls through to
    # the English source otherwise.
    localised_pkg_description = package.description if package else None
    if package and package.description:
        from app.services.translation_reader import resolve_translations_batch
        from app.modules.translations.models import EntityType
        translation_map = await resolve_translations_batch(
            db, current_user.language_code or "en",
            [(EntityType.PACKAGE_DESCRIPTION, package.id)],
        )
        localised_pkg_description = (
            translation_map.get((EntityType.PACKAGE_DESCRIPTION, package.id))
            or package.description
        )

    return {
        "subscription_id": sub.id,
        "company": {
            "id": client.id,
            "name": client.display_name,
            "logo_url": client.logo_url,
            "primary_colour": client.primary_colour,
            "tagline": client.tagline,
            # 2026-07-24 — Training Sandbox marker so the farmer's
            # assignment-accept screen can render the practice banner
            # and copy explaining that acceptance won't affect any
            # real subscriptions.
            "is_training": bool(client.is_training),
        } if client else None,
        "crop_cosh_id": package.crop_cosh_id if package else None,
        "crop_name": crop_name,
        "package_name": package.name if package else None,
        "package_description": localised_pkg_description,
        "duration_days": package.duration_days if package else None,
        "package_type": package.package_type.value if package and package.package_type else None,
        "parameter_variables": pv_summary,
        "promoter": {"name": promoter.name, "phone": promoter.phone} if promoter else None,
        "promoter_type": assignment.promoter_type.value if hasattr(assignment.promoter_type, "value") else assignment.promoter_type,
        "subscription_price": settings.subscription_amount_paise // 100,
        "paid_by_company": True,
    }


@router.put("/farmer/assignments/{subscription_id}/respond")
async def respond_to_assignment(
    subscription_id: str,
    data: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Farmer approves or rejects Promoter assignment.

    Option A (2026-05-30): the Sub is created ACTIVE at initiate
    time — kitty unit already paid for, no WAITLISTED intermediate.
    Approve here is a no-op on the Sub (it's already ACTIVE);
    the work is on the PromoterAssignment row, which flips from
    PENDING_FARMER_APPROVAL → ACTIVE and unblocks advisory delivery
    (the daily-alerts task filters out subs whose Assignment is
    still PENDING). Reject transitions the Sub ACTIVE → CANCELLED
    (BL11_FARMER allows this) and refunds the unit to the promoter.

    Idempotency is anchored on assignment.status — second-call on
    an already-resolved assignment 404s, so neither
    `farmer_responded_at` nor the refund fires twice.
    """
    sub = await _get_subscription(db, subscription_id, current_user.id)
    approved = data.get("approved", False)

    # 2026-11-27 — Filter by PENDING_FARMER_APPROVAL. Same rationale
    # as get_assignment_details above: without the status filter,
    # follow-up-reassigned subs trip MultipleResultsFound. The
    # already_resolved branch below stays as defence-in-depth so a
    # future status-set mismatch still fails loudly.
    assignment_result = await db.execute(
        select(PromoterAssignment).where(
            PromoterAssignment.subscription_id == subscription_id,
            PromoterAssignment.status == AssignmentStatus.PENDING_FARMER_APPROVAL,
        )
    )
    assignment = assignment_result.scalar_one_or_none()
    if assignment is None:
        raise HTTPException(status_code=404, detail="Assignment not found")
    if assignment.status != AssignmentStatus.PENDING_FARMER_APPROVAL:
        # Already responded — second call is a no-op refusal.
        raise HTTPException(
            status_code=422,
            detail={
                "code": "assignment_already_resolved",
                "message": (
                    f"This assignment is already "
                    f"{assignment.status.value if hasattr(assignment.status, 'value') else assignment.status}."
                ),
            },
        )

    now = datetime.now(timezone.utc)
    assignment.status = AssignmentStatus.ACTIVE if approved else AssignmentStatus.REJECTED_BY_FARMER
    assignment.farmer_responded_at = now

    if approved:
        # No Subscription transition — it's already ACTIVE since
        # initiate. Just unblocking advisory delivery via the
        # assignment flip above. subscription_date + reference_number
        # were stamped at initiate time, so nothing to do here.
        # 2026-11-16 — If the sub is under a Training sandbox, stamp
        # the per-crop auto-remove clock (12d from acceptance). The
        # hourly `sweep_training_expiry` task soft-removes it when
        # the clock expires, unless the farmer or promoter removes
        # it earlier via the explicit Remove buttons.
        from app.modules.clients.models import Client as _Client
        _is_training = (await db.execute(
            select(_Client.is_training).where(_Client.id == sub.client_id)
        )).scalar()
        if bool(_is_training):
            from datetime import timedelta as _td
            sub.auto_remove_at = now + _td(days=12)
    else:
        # Reject — transition Sub ACTIVE → CANCELLED via BL11. The
        # transition table allows this for the FARMER role.
        res = validate_sub_transition(
            sub.status, SubscriptionStatus.CANCELLED.value, BL11_FARMER,
        )
        if not res.allowed:
            _raise_sub_transition(res)
        sub.status = SubscriptionStatus.CANCELLED
        # F-P B2 — refund the unit back to the promoter's kitty.
        # The assignment-already-resolved gate above means this can
        # only run once per assignment, so refunds are naturally
        # idempotent.
        from app.services.promoter_pool import refund_to_promoter
        try:
            await refund_to_promoter(
                db,
                client_id=sub.client_id,
                promoter_user_id=assignment.promoter_user_id,
            )
        except ValueError:
            # No allocation row to refund into — leave consumed_total
            # and skip. CA can investigate via the audit totals.
            pass

    await db.commit()
    # 2026-09-18 — On accept, sync-fire alerts so the promoter (who
    # was suppressed on the /promoter/assignments/initiate sync-fire
    # while assignment was PENDING_FARMER_APPROVAL) receives their
    # START_DATE alert immediately, not tomorrow at 11:30 IST.
    # Per-recipient idempotency in `_process_subscription` ensures
    # the farmer's earlier same-day row is not re-written. Best-
    # effort — alert failure must not roll back the acceptance.
    if approved:
        try:
            from app.tasks.alerts import send_alerts_now_for_subscription
            await send_alerts_now_for_subscription(db, subscription_id)
            await db.commit()
        except Exception as _e:
            import logging as _logging
            _logging.getLogger(__name__).warning(
                f"Post-acceptance alert fire failed for sub {subscription_id}: {_e}"
            )
    # 2026-07-16 — Push the promoter so they know how the farmer
    # decided (accept unblocks advisory, reject refunds the unit).
    # Fire-and-forget; skipped silently if promoter hasn't registered
    # a token yet.
    from app.services.fcm_service import send_fcm
    promoter = (await db.execute(
        select(User).where(User.id == assignment.promoter_user_id)
    )).scalar_one_or_none()
    if promoter and promoter.fcm_token:
        if approved:
            title = "Farmer accepted your assignment"
            body = "The farmer accepted the subscription you offered. They can now receive advisory."
        else:
            title = "Farmer declined your assignment"
            body = "The farmer declined the subscription. The unit is back in your allocation."
        # 2026-10-03 — Pre-existing click_action pointed at /promoter/farmers
        # which is NOT a real PWA route (only /dealer/promoted-farmers/
        # and /facilitator/promoted-farmers/ exist). Caused a 404 post-tap
        # on the acceptance confirmation toast. assignment.promoter_type is
        # already on the row — branch on it to pick the right role-specific
        # subscription detail route.
        if assignment.promoter_type == "FACILITATOR":
            click_action = f"/facilitator/promoted-farmers/{subscription_id}"
        else:
            click_action = f"/dealer/promoted-farmers/{subscription_id}"
        try:
            await send_fcm(
                token=promoter.fcm_token,
                title=title, body=body,
                data={
                    "type": "ASSIGNMENT_ACCEPTED" if approved else "ASSIGNMENT_REJECTED",
                    "subscription_id": subscription_id,
                    "click_action": click_action,
                },
            )
        except Exception:
            pass
    return {"status": sub.status, "reference_number": sub.reference_number}


# ── Payment Delegation ────────────────────────────────────────────────────────

class PaymentDelegateRequest(BaseModel):
    requested_from_user_id: Optional[str] = None
    delegate_phone: Optional[str] = None  # phone-based lookup (e.g. "+919876543210")
    role: Optional[str] = None  # DEALER or FACILITATOR (informational)


@router.get("/farmer/delegate-lookup")
async def delegate_lookup(
    phone: str,
    role: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Two-step delegate-payment helper (2026-05-30).

    Returns the resolved user's name, roles, and the companies that
    have onboarded them as a Facilitator / Dealer. The PWA calls this
    when the farmer hits "Check" on the phone-entry screen, then
    renders a confirmation card before letting them submit.

    Mirrors the validation rules in `delegate_payment`:
      - 404 `phone_not_registered` — no user with this phone
      - 422 `delegate_is_self`     — looked-up user is the caller
      - 422 `target_not_facilitator_or_dealer` — user exists but has
        no ACTIVE FACILITATOR/DEALER ClientPromoter row anywhere

    2026-11-09 — optional `role=DEALER|FACILITATOR` filter. When the
    PWA opens the picker from the "Ask a dealer" option it passes
    `role=DEALER` so facilitator-only lookups bounce; from the "Ask a
    facilitator" option it passes `role=FACILITATOR`. Regular Mode's
    unified picker omits the param and gets both roles as before.
    Added for the Advisory-Only Mode opening (dealer_list_enabled →
    dealer-only; in_app_orders_enabled → both) so a dealer-only sub
    can't resolve a facilitator via a direct API call.

    Side-effect-free; safe to call repeatedly as the farmer types.
    """
    from app.modules.auth.service import get_user_by_phone
    from app.modules.clients.models import Client, ClientPromoter
    from app.modules.coaching.service import (
        get_coaching_student_for_user, normalise_phone,
    )

    target = await get_user_by_phone(db, phone)
    if target is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "phone_not_registered",
                "message": "No user found with this phone number.",
            },
        )

    # Coaching Sandbox — a coaching student may only look up their
    # OWN approved phone. Prevents probing real users' identity +
    # org associations. Also allows self-lookup (skipping the normal
    # delegate_is_self block) so cross-role practice works.
    # No-op for real users — get_coaching_student_for_user returns
    # None and the normal delegate_is_self check runs.
    coaching_student = await get_coaching_student_for_user(db, current_user.id)
    if coaching_student is not None:
        if normalise_phone(phone) != normalise_phone(coaching_student.approved_phone):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "coaching_external_onboarding_forbidden",
                    "message": (
                        "In a coaching workspace, only your own registered "
                        "phone can be looked up as a payment delegate."
                    ),
                },
            )
    elif target.id == current_user.id:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "delegate_is_self",
                "message": "You cannot ask yourself to pay. Choose someone else.",
            },
        )

    # Join across ClientPromoter + Client so we can surface the
    # company names alongside the role badges. One row per
    # (client, promoter_type) so the farmer can see e.g. "Facilitator
    # at Acme; Dealer at Beta".
    # 2026-11-09 — honour the `role` filter when passed so a
    # dealer-only picker (Advisory-Only + dealer_list_enabled) won't
    # resolve a facilitator-only user.
    role_filter = (role or "").strip().upper() or None
    if role_filter and role_filter not in ("DEALER", "FACILITATOR"):
        raise HTTPException(
            status_code=422,
            detail="role must be DEALER or FACILITATOR when provided.",
        )
    allowed_types = (role_filter,) if role_filter else ("FACILITATOR", "DEALER")
    rows = (await db.execute(
        select(ClientPromoter, Client)
        .join(Client, Client.id == ClientPromoter.client_id)
        .where(
            ClientPromoter.user_id == target.id,
            ClientPromoter.promoter_type.in_(allowed_types),
            ClientPromoter.status == "ACTIVE",
        )
    )).all()
    if not rows:
        role_word = (
            "Dealer" if role_filter == "DEALER"
            else "Facilitator" if role_filter == "FACILITATOR"
            else "Facilitator or Dealer"
        )
        raise HTTPException(
            status_code=422,
            detail={
                "code": "target_not_facilitator_or_dealer",
                "message": (
                    f"This person isn't registered as a {role_word} "
                    "with any company. Ask them to register via "
                    f"'Become a {role_word.split(' ')[0]}' "
                    "in their app, then try again."
                ),
            },
        )

    affiliations = [
        {
            "role": cp.promoter_type,                          # FACILITATOR / DEALER
            "company_name": client.display_name or client.full_name,
            "client_id": client.id,
        }
        for cp, client in rows
    ]
    roles = sorted({a["role"] for a in affiliations})

    return {
        "user_id": target.id,
        "name": target.name,
        "phone": target.phone,
        "roles": roles,                                        # ["FACILITATOR"], ["DEALER"], or both
        "affiliations": affiliations,
    }


@router.post("/farmer/subscriptions/{subscription_id}/delegate-payment")
async def delegate_payment(
    subscription_id: str,
    request: PaymentDelegateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    sub = await _get_subscription(db, subscription_id, current_user.id)

    # Advisory-Only Mode gating (2026-09-16, selectively lifted
    # 2026-11-09):
    #   - advisory_only_mode=false → delegate payment always allowed
    #     (Regular Mode).
    #   - advisory_only_mode=true  AND in_app_orders_enabled=true →
    #     allow BOTH DEALER and FACILITATOR delegates.
    #   - advisory_only_mode=true  AND dealer_list_enabled=true →
    #     allow DEALER delegate only. FACILITATOR 403s.
    #   - advisory_only_mode=true  AND neither sub-mode → 403, as
    #     before. The PWA hides the picker entirely in this case;
    #     the guard is defense-in-depth against a direct API call.
    # The target's actual role is checked further down; we stash it
    # from the `has_role` query and apply the Advisory-Only
    # restriction after it's known.

    # Resolve delegate user — either by explicit ID or by phone number
    resolved_user_id = request.requested_from_user_id
    if not resolved_user_id and request.delegate_phone:
        from app.modules.auth.service import get_user_by_phone
        delegate_user = await get_user_by_phone(db, request.delegate_phone)
        if not delegate_user:
            raise HTTPException(status_code=404, detail="No registered user found with that phone number.")
        resolved_user_id = delegate_user.id
    if not resolved_user_id:
        raise HTTPException(status_code=422, detail="Provide either requested_from_user_id or delegate_phone.")

    # Coaching Sandbox — a coaching student may only delegate to
    # THEMSELVES (their own facilitator/dealer persona). Any other
    # target user is refused. The normal delegate_is_self block is
    # inverted for coaching students — self is the ONLY allowed
    # target so cross-role practice works. No-op for real users.
    from app.modules.coaching.service import get_coaching_student_for_user
    coaching_student = await get_coaching_student_for_user(db, current_user.id)
    if coaching_student is not None:
        if resolved_user_id != current_user.id:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "coaching_external_onboarding_forbidden",
                    "message": (
                        "In a coaching workspace, payment requests can "
                        "only be sent to your own facilitator/dealer self."
                    ),
                },
            )
    elif resolved_user_id == current_user.id:
        # Self-delegation shouldn't be possible from the PWA — frontend
        # blocks it before submit — but guard the backend too so a
        # direct API call can't create a self-targeted row.
        raise HTTPException(
            status_code=422,
            detail={
                "code": "delegate_is_self",
                "message": "You cannot ask yourself to pay. Choose someone else.",
            },
        )

    # 2026-05-30 — refuse at create time when the target isn't an
    # ACTIVE Facilitator or Dealer at any company. Without this guard
    # the row gets created silently and the target user, when they
    # open their PWA Payments tab, hits the role gate on the GET
    # endpoint and never sees the request — the farmer thinks the
    # request was delivered. Per user 2026-05-30: a Facilitator
    # onboarding at any company is sufficient (Promoter designation
    # NOT required); same for Dealer.
    #
    # 2026-11-09 — capture the DISTINCT role types here so the
    # Advisory-Only sub-mode check below can refuse FACILITATOR
    # targets on a dealer-only sub.
    from app.modules.clients.models import ClientPromoter
    role_rows = (await db.execute(
        select(ClientPromoter.promoter_type).where(
            ClientPromoter.user_id == resolved_user_id,
            ClientPromoter.promoter_type.in_(("FACILITATOR", "DEALER")),
            ClientPromoter.status == "ACTIVE",
        )
    )).scalars().all()
    target_roles = set(role_rows)
    if not target_roles:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "target_not_facilitator_or_dealer",
                "message": (
                    "This person isn't registered as a Facilitator or "
                    "Dealer with any company. Ask them to register "
                    "via 'Become a Facilitator' or 'Become a Dealer' "
                    "in their app, then try again."
                ),
            },
        )

    # Advisory-Only sub-mode gate (selective, see comment above).
    if sub.advisory_only_mode:
        if sub.in_app_orders_enabled:
            # Both DEALER and FACILITATOR delegates allowed — no extra
            # filter beyond the role presence check above.
            pass
        elif sub.dealer_list_enabled:
            if "DEALER" not in target_roles:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "advisory_only_dealer_only",
                        "message": (
                            "In this advisory-only subscription, only a "
                            "Dealer can be asked to pay. The person you "
                            "picked isn't registered as a Dealer."
                        ),
                    },
                )
        else:
            # Plain advisory-only — no delegate channel. Same 403 as
            # before the 2026-11-09 selective lift; the picker is
            # hidden in the PWA and this guards against direct calls.
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "advisory_only_no_delegate_payment",
                    "message": (
                        "This subscription's client is in advisory-only mode. "
                        "Please pay directly for your subscription — the "
                        "dealer/facilitator payment channel is disabled."
                    ),
                },
            )

    # Guard: only one PENDING request per subscription at a time. If
    # the farmer already has one outstanding, they must cancel it
    # first (per the 2026-05-29 cancel-and-route rule).
    existing_pending = (await db.execute(
        select(SubscriptionPaymentRequest).where(
            SubscriptionPaymentRequest.subscription_id == subscription_id,
            SubscriptionPaymentRequest.status == "PENDING",
        )
    )).scalar_one_or_none()
    if existing_pending:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "payment_request_already_pending",
                "message": "A payment request is already pending for this subscription. Cancel it first to send a new one.",
            },
        )

    expires_at = datetime.now(timezone.utc) + timedelta(hours=PAYMENT_REQUEST_EXPIRY_HOURS)
    pr = SubscriptionPaymentRequest(
        subscription_id=subscription_id,
        farmer_user_id=current_user.id,
        requested_from_user_id=resolved_user_id,
        expires_at=expires_at,
    )
    db.add(pr)
    await db.commit()

    # Look up the delegate. Needed for the FCM body AND for the
    # success-screen copy on the farmer's PWA — surface the name and
    # phone so the "Payment request sent" screen can be specific
    # ("Sent to Ravi · +91 99004 00099") instead of a generic green
    # tick.
    from app.modules.platform.models import User as PlatformUser
    from app.services.fcm_service import send_fcm
    delegate = (await db.execute(
        select(PlatformUser).where(PlatformUser.id == resolved_user_id)
    )).scalar_one_or_none()
    if delegate and delegate.fcm_token:
        try:
            await send_fcm(
                token=delegate.fcm_token,
                title="Payment request received",
                body=f"{current_user.name or 'A farmer'} has asked you to pay ₹{int(pr.amount)} for their subscription. You have 24 hours to complete the payment.",
                data={
                    "type": "PAYMENT_REQUEST_RECEIVED",
                    "payment_request_id": pr.id,
                    "subscription_id": subscription_id,
                    "click_action": "/",
                },
            )
        except Exception:
            pass

    return {
        "detail": "Payment request sent",
        "expires_at": expires_at,
        "requested_from_name": delegate.name if delegate else None,
        "requested_from_phone": delegate.phone if delegate else None,
    }


# ── V1.1 share-payment-link (2026-05-29) ─────────────────────────────────────

@router.get("/farmer/payment-requests/{request_id}")
async def get_my_payment_request(
    request_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Fetch a payment request the caller owns (any state). Used by
    the PWA's `/share-link/[id]` page to render the QR + short URL.
    Auth gate: `farmer_user_id == current_user.id`.

    Returns subscription context (package/crop names) too so the
    share page can confirm "for your Tomato · Demo Pack subscription"
    without a second hop."""
    from app.modules.advisory.models import Package
    from app.modules.sync.models import CoshCoreItem

    pr = (await db.execute(
        select(SubscriptionPaymentRequest).where(
            SubscriptionPaymentRequest.id == request_id,
            SubscriptionPaymentRequest.farmer_user_id == current_user.id,
        )
    )).scalar_one_or_none()
    if not pr:
        raise HTTPException(status_code=404, detail="Payment request not found")

    sub = (await db.execute(
        select(Subscription).where(Subscription.id == pr.subscription_id)
    )).scalar_one_or_none()
    pkg = (await db.execute(
        select(Package).where(Package.id == sub.package_id)
    )).scalar_one_or_none() if sub else None

    crop_name = None
    if pkg and pkg.crop_cosh_id:
        item = (await db.execute(
            select(CoshCoreItem).where(CoshCoreItem.cosh_id == pkg.crop_cosh_id)
        )).scalar_one_or_none()
        if item:
            tr = item.translations or {}
            lang = current_user.language_code or "en"
            crop_name = pick_translation(tr, lang, pkg.crop_cosh_id)

    now_utc = datetime.now(timezone.utc)
    hours_remaining = max(0, int((pr.expires_at - now_utc).total_seconds() // 3600))

    return {
        "id": pr.id,
        "subscription_id": pr.subscription_id,
        "method": pr.method,
        "status": pr.status,
        "amount": float(pr.amount),
        "short_url": pr.payment_link_short_url,
        "razorpay_payment_link_id": pr.razorpay_payment_link_id,
        "expires_at": pr.expires_at,
        "hours_remaining": hours_remaining,
        "paid_by_vpa": pr.paid_by_vpa,
        "package_name": pkg.name if pkg else None,
        "crop_name": crop_name,
    }


@router.post("/farmer/subscriptions/{subscription_id}/payment-link")
async def create_payment_share_link(
    subscription_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Generate a Razorpay Payment Link / QR the farmer can share
    with anyone (relatives, friends, etc.). The link is fixed at
    ₹199, single-payment, and `expire_by` is aligned with the
    SubscriptionPaymentRequest's `expires_at` so both sides time
    out together.

    Same single-PENDING guard as `delegate_payment`: the farmer
    must cancel an existing PENDING request before generating a
    new payment link.

    On success, returns the short URL the PWA renders as a QR.
    Recipient pays via any UPI app; Razorpay webhook reconciles
    via `notes.payment_request_id`.
    """
    from app.services.payment_service import create_subscription_payment_link
    from app.config import settings

    sub = await _get_subscription(db, subscription_id, current_user.id)

    # 2026-11-09 — share-link payments are now allowed on Advisory-Only
    # subs. The earlier blanket block (2026-09-16) was lifted after the
    # user confirmed: share-link is self-contained (no dealer /
    # facilitator record needed, just a Razorpay payment link URL),
    # which maps cleanly onto Advisory-Only Mode's "farmer pays, maybe
    # with help from someone else" intent.

    existing_pending = (await db.execute(
        select(SubscriptionPaymentRequest).where(
            SubscriptionPaymentRequest.subscription_id == subscription_id,
            SubscriptionPaymentRequest.status == "PENDING",
        )
    )).scalar_one_or_none()
    if existing_pending:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "payment_request_already_pending",
                "message": "A payment request is already pending for this subscription. Cancel it first to generate a new link.",
            },
        )

    # Effective amount per Advisory-Only Mode: when the sub carries
    # a per-sub subscription_fee_paise (SMS Grow's ₹99, etc.), that
    # overrides the platform default (₹199). Before 2026-11-24 the
    # SHARE_LINK path ignored this and always charged ₹199 — real
    # farmers were overcharged (Mohammad Assim on SM-26-000005 paid
    # ₹199 via plink_U3xIxDZlWOThe6 before this patch landed).
    amount_paise = sub.subscription_fee_paise or settings.subscription_amount_paise
    amount_rupees = amount_paise / 100

    expires_at = datetime.now(timezone.utc) + timedelta(hours=PAYMENT_REQUEST_EXPIRY_HOURS)
    pr = SubscriptionPaymentRequest(
        subscription_id=subscription_id,
        farmer_user_id=current_user.id,
        requested_from_user_id=None,
        method="SHARE_LINK",
        amount=amount_rupees,
        expires_at=expires_at,
    )
    db.add(pr)
    await db.flush()   # need pr.id for the Razorpay notes

    # 2026-12-16 — Internal Training (spec v0.3): if the subscription
    # is on an internal-training workspace Client, tag the Razorpay
    # payment with training_session_id so the Client's accountant can
    # filter training transactions out of real revenue in the Razorpay
    # dashboard (where our v_real_clients view doesn't reach).
    extra_notes: dict | None = None
    _sub_client = await db.get(Client, sub.client_id)
    if _sub_client and _sub_client.is_internal_training:
        extra_notes = {
            "purpose": "RootsTalk Training",
            "training_session_id": _sub_client.parent_training_session_id or "",
        }

    try:
        link = create_subscription_payment_link(
            payment_request_id=pr.id,
            farmer_name=current_user.name,
            expire_in_seconds=PAYMENT_REQUEST_EXPIRY_HOURS * 3600,
            amount_paise_override=amount_paise,
            extra_notes=extra_notes,
        )
    except Exception as e:
        await db.rollback()
        raise HTTPException(
            status_code=502,
            detail={
                "code": "payment_link_create_failed",
                "message": "Could not generate the payment link. Please try again.",
                "upstream": str(e),
            },
        )

    pr.razorpay_payment_link_id = link["razorpay_payment_link_id"]
    pr.payment_link_short_url = link["short_url"]
    await db.commit()
    await db.refresh(pr)

    return {
        "payment_request_id": pr.id,
        "short_url": pr.payment_link_short_url,
        "expires_at": pr.expires_at,
        "amount": float(pr.amount),
    }


@router.delete("/farmer/subscriptions/{subscription_id}/delegate-payment")
async def cancel_delegation(
    subscription_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Farmer cancels a pending payment delegation. They can then
    choose someone else or pay themselves. The current delegate is
    notified via FCM so they don't continue waiting (or worse, try
    to pay after the request is cancelled)."""
    from app.modules.platform.models import User as PlatformUser
    from app.services.fcm_service import send_fcm

    from app.services.payment_service import cancel_payment_link

    sub = await _get_subscription(db, subscription_id, current_user.id)
    pending = (await db.execute(
        select(SubscriptionPaymentRequest).where(
            SubscriptionPaymentRequest.subscription_id == sub.id,
            SubscriptionPaymentRequest.status == "PENDING",
        )
    )).scalars().all()
    notified_user_ids: set[str] = set()
    for pr in pending:
        pr.status = "CANCELLED"
        # SHARE_LINK rows: also revoke the Razorpay link so the URL
        # / QR stop accepting payment immediately. Best-effort —
        # network or already-cancelled errors don't fail our cancel.
        if pr.method == "SHARE_LINK" and pr.razorpay_payment_link_id:
            cancel_payment_link(pr.razorpay_payment_link_id)
        # SHARE_LINK rows have no requested_from_user_id, so skip
        # FCM-to-delegate for those.
        if pr.requested_from_user_id:
            notified_user_ids.add(pr.requested_from_user_id)
    await db.commit()

    if notified_user_ids:
        delegates = (await db.execute(
            select(PlatformUser).where(PlatformUser.id.in_(notified_user_ids))
        )).scalars().all()
        for d in delegates:
            if not d.fcm_token:
                continue
            try:
                await send_fcm(
                    token=d.fcm_token,
                    title="Payment request cancelled",
                    body=f"{current_user.name or 'The farmer'} cancelled their payment request. No action needed.",
                    data={
                        "type": "PAYMENT_REQUEST_CANCELLED_BY_FARMER",
                        "subscription_id": sub.id,
                        "click_action": "/",
                    },
                )
            except Exception:
                pass

    return {"detail": f"{len(pending)} pending request(s) cancelled"}


@router.get("/dealer/payment-requests")
async def list_payment_requests(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List pending payment requests for this Dealer.

    Decorated 2026-05-30 to match `/facilitator/payment-requests`:
    farmer name + phone (tap-to-call), package + crop name, exact
    amount, and `hours_remaining` (computed from `expires_at`) so the
    UI can show a countdown. Only PENDING rows; PAID / DECLINED /
    CANCELLED rows are historical and drop off the active list.

    Active-dealer gate: must be onboarded as a Dealer at ≥1 client.
    """
    from app.modules.advisory.models import Package
    from app.modules.platform.models import User as PlatformUser
    from app.modules.sync.models import CoshCoreItem
    from app.modules.orders.router import _assert_active_dealer

    await _assert_active_dealer(db, current_user.id)
    rows = (await db.execute(
        select(SubscriptionPaymentRequest, Subscription, Package, PlatformUser)
        .join(Subscription, Subscription.id == SubscriptionPaymentRequest.subscription_id)
        .join(Package, Package.id == Subscription.package_id)
        .join(PlatformUser, PlatformUser.id == SubscriptionPaymentRequest.farmer_user_id)
        .where(
            SubscriptionPaymentRequest.requested_from_user_id == current_user.id,
            SubscriptionPaymentRequest.status == "PENDING",
        )
        .order_by(SubscriptionPaymentRequest.created_at.desc())
    )).all()

    lang = current_user.language_code or "en"
    crop_ids = {pkg.crop_cosh_id for _, _, pkg, _ in rows if pkg.crop_cosh_id}
    crop_name_by_id: dict[str, str] = {}
    if crop_ids:
        for r in (await db.execute(
            select(CoshCoreItem).where(CoshCoreItem.cosh_id.in_(crop_ids))
        )).scalars().all():
            tr = r.translations or {}
            crop_name_by_id[r.cosh_id] = pick_translation(tr, lang, r.cosh_id)

    now = datetime.now(timezone.utc)
    out = []
    for req, _sub, pkg, farmer in rows:
        delta = req.expires_at - now
        hours_remaining = max(0, int(delta.total_seconds() // 3600))
        out.append({
            "id": req.id,
            "subscription_id": req.subscription_id,
            "farmer_user_id": req.farmer_user_id,
            "farmer_name": farmer.name,
            "farmer_phone": farmer.phone,
            "package_id": pkg.id,
            "package_name": pkg.name,
            "crop_cosh_id": pkg.crop_cosh_id,
            "crop_name": crop_name_by_id.get(pkg.crop_cosh_id) if pkg.crop_cosh_id else None,
            "amount": float(req.amount),
            "status": req.status,
            "expires_at": req.expires_at,
            "hours_remaining": hours_remaining,
            "created_at": req.created_at,
        })
    return out


@router.put("/dealer/payment-requests/{request_id}/pay")
async def pay_subscription(
    request_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Dealer/facilitator pays — becomes Promoter for this subscription.

    BL-11 audit (2026-05-06): added a transition guard up front so a
    duplicate hit (network retry, double-tap, replay) on an already-
    ACTIVE sub doesn't silently consume a second unit from the
    promoter's allocation and reset subscription_date. The state-
    machine table only allows WAITLISTED → ACTIVE; anything else
    raises NO_OP_TRANSITION or ILLEGAL_TRANSITION before we touch
    the allocation.

    Lifecycle audit follow-up (2026-05-30): added ownership +
    PENDING-only gate to the lookup, mirroring what the sibling
    endpoints (create-order, verify) already do. Pre-fix, any user
    with an allocation at the request's client could pay someone
    else's payment request — silent privilege misuse + the wrong
    promoter_user_id stamped on the resulting Subscription.
    """
    result = await db.execute(
        select(SubscriptionPaymentRequest).where(
            SubscriptionPaymentRequest.id == request_id,
            SubscriptionPaymentRequest.requested_from_user_id == current_user.id,
            SubscriptionPaymentRequest.status == "PENDING",
        )
    )
    pr = result.scalar_one_or_none()
    if not pr:
        raise HTTPException(status_code=404, detail="Payment request not found or no longer pending")

    sub = (await db.execute(select(Subscription).where(Subscription.id == pr.subscription_id))).scalar_one()

    res = validate_sub_transition(
        sub.status, SubscriptionStatus.ACTIVE.value, BL11_DEALER,
    )
    if not res.allowed:
        _raise_sub_transition(res)

    # Phase C: the dealer/facilitator paying on the farmer's behalf
    # becomes the promoter for this subscription. They must have
    # allocation in this company's pool; if not, the payment cannot
    # complete (company hasn't given them units).
    from app.services.promoter_pool import (
        consume_for_assignment, get_promoter_balance,
    )
    promoter_balance = await get_promoter_balance(
        db, sub.client_id, current_user.id,
    )
    if promoter_balance <= 0:
        raise HTTPException(
            status_code=422,
            detail=(
                "You have no subscriptions allocated for this company. "
                "Ask the company admin to allocate units to you before paying for farmer subscriptions."
            ),
        )

    pr.status = "PAID"
    sub.promoter_user_id = current_user.id
    try:
        await consume_for_assignment(
            db, client_id=sub.client_id, promoter_user_id=current_user.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    sub.status = SubscriptionStatus.ACTIVE
    sub.subscription_date = datetime.now(timezone.utc)
    sub.reference_number = await _generate_reference_for_sub(db, sub.client_id)

    await db.commit()
    return {"status": sub.status, "reference_number": sub.reference_number}


@router.put("/dealer/payment-requests/{request_id}/decline")
async def decline_payment(
    request_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Dealer declines a payment request at the outset.

    Brought to parity with `/facilitator/payment-requests/{id}/decline`
    on 2026-05-30. Three gates added:
      - active-dealer (onboarded by ≥1 client),
      - ownership (the request is addressed to *this* dealer),
      - PENDING-only (replay on a terminal row 404s instead of
        silently re-flipping status).
    Plus an FCM notify to the farmer so they know the request was
    declined without waiting out the 24-hour expiry.
    """
    from app.modules.platform.models import User as PlatformUser
    from app.modules.orders.router import _assert_active_dealer
    from app.services.fcm_service import send_fcm

    await _assert_active_dealer(db, current_user.id)
    pr = (await db.execute(
        select(SubscriptionPaymentRequest).where(
            SubscriptionPaymentRequest.id == request_id,
            SubscriptionPaymentRequest.requested_from_user_id == current_user.id,
            SubscriptionPaymentRequest.status == "PENDING",
        )
    )).scalar_one_or_none()
    if not pr:
        raise HTTPException(status_code=404, detail="Payment request not found or no longer pending")
    pr.status = "DECLINED"
    await db.commit()

    farmer = (await db.execute(
        select(PlatformUser).where(PlatformUser.id == pr.farmer_user_id)
    )).scalar_one_or_none()
    if farmer and farmer.fcm_token:
        try:
            await send_fcm(
                token=farmer.fcm_token,
                title="Payment request declined",
                body=f"{current_user.name or 'Your contact'} declined to pay for your subscription. You can choose someone else or pay yourself.",
                data={
                    "type": "PAYMENT_REQUEST_DECLINED",
                    "subscription_id": pr.subscription_id,
                    "payment_request_id": pr.id,
                    "click_action": "/home",
                },
            )
        except Exception:
            pass   # FCM failure must not break the API response.

    return {"id": request_id, "status": "DECLINED"}


# ── Helpers ────────────────────────────────────────────────────────────────────

async def _get_pool_balance(db: AsyncSession, client_id: str) -> int:
    """Company unallocated balance — what the CA can still spend on new
    promoter allocations. 2026-07-14: rewired to delegate to the Phase-C
    canonical helper. Before this, the old body computed
    `SUM(units_purchased) - SUM(units_consumed)` on SubscriptionPool
    directly; `units_consumed` is a legacy Phase-B counter that is no
    longer incremented (all Phase-C consumption flows through
    `PromoterAllocation.consumed_total`), so the number silently drifted
    into "everything ever purchased" — misleading on the CA Subscription
    page's headline "Available Units" tile. Every remaining caller of
    this helper — the `/subscription-pool/balance` endpoint AND the
    balance echo in the Razorpay verify response — now reads the same
    unallocated figure the Promoter Allocations header already shows,
    so the two views on that page reconcile."""
    from app.services.promoter_pool import get_company_unallocated_balance
    return await get_company_unallocated_balance(db, client_id)


async def _consume_pool_unit(db: AsyncSession, client_id: str):
    result = await db.execute(
        select(SubscriptionPool)
        .where(SubscriptionPool.client_id == client_id, SubscriptionPool.units_consumed < SubscriptionPool.units_purchased)
        .order_by(SubscriptionPool.purchased_at)
        .limit(1)
    )
    pool = result.scalar_one_or_none()
    if pool:
        pool.units_consumed += 1


async def _get_subscription(db: AsyncSession, subscription_id: str, farmer_user_id: str) -> Subscription:
    result = await db.execute(
        select(Subscription).where(
            Subscription.id == subscription_id,
            Subscription.farmer_user_id == farmer_user_id,
        )
    )
    sub = result.scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")
    return sub


async def _generate_reference_for_sub(db: AsyncSession, client_id: str) -> str:
    """BL-15 V1 (Option B, audit 2026-05-06): generate a sequential
    reference number scoped to (client_code, year_two_digit).

    Format: `{client_code}-{YY}-{NNNNNN}` like `PA-26-000147`.
    `client_code` is the first 2 chars of `client.short_name` upper-
    cased, with `RT` as the fallback for too-short short_names.

    Sequential allocation: SELECT the lexicographically-highest
    existing reference matching the (client_code, year) prefix, parse
    its 6-digit suffix, return prefix + (suffix + 1). Lexicographic
    order matches numeric order at fixed 6-digit zero-padding, so this
    walks correctly without a separate counter table.

    Concurrency note: under concurrent activations on the same
    (client, year) bucket, two transactions may compute the same next
    number and one will fail with the unique constraint at commit
    time. The route returns 500 and the frontend retries — a rare
    failure mode given the per-(client, year) activation rate. V2
    will tighten this with a SELECT FOR UPDATE counter row (see
    project_rootstalk_v2_ideas.md). Pre-V1 the format used a 4-digit
    random suffix with ~50% birthday-collision rate at 118 references
    per (client, year), so V1 sequential is a strict improvement.

    Legacy references (V0 format `PADMASHALI26-3847` etc.) are
    invisible to the LIKE pattern `PA-26-%` and don't poison the
    max+1 query. They stay on the row as-is per the BL-15 spec
    rule "Never updated".
    """
    client = (await db.execute(
        select(Client).where(Client.id == client_id)
    )).scalar_one_or_none()
    short_name = client.short_name if client else ""
    code = client_code_from_short_name(short_name)
    year = two_digit_year()
    prefix = reference_prefix(code, year)

    # 2026-12-17 — include_deleted=True so soft-deleted subs are still
    # considered when picking the next sequence. Without this, the
    # generator thinks the number is free, then the INSERT collides
    # with the DB-level unique constraint on subscriptions.reference_number
    # (which doesn't filter on deleted_at). Hit in training re-invite:
    # Raghu removed farmer, re-invited, reference generator returned
    # TR-26-000001 again because the soft-deleted sub was hidden from
    # the listener-filtered SELECT. Reference numbers must not be
    # reused for audit integrity even after soft-delete anyway.
    last = (await db.execute(
        select(Subscription.reference_number)
        .where(Subscription.reference_number.like(f"{prefix}%"))
        .order_by(Subscription.reference_number.desc())
        .limit(1)
        .execution_options(include_deleted=True)
    )).scalar_one_or_none()
    if last:
        prev_seq = parse_sequence(last)
        next_seq = prev_seq + 1 if prev_seq >= 0 else 1
    else:
        next_seq = 1
    return format_reference(code, year, next_seq)


# ── Farmer: Subscription Payment (RazorPay Rs. 199) ──────────────────────────

@router.post("/farmer/subscriptions/{subscription_id}/payment/create-order")
async def create_payment_order(
    subscription_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create a RazorPay order so the farmer can pay to activate their
    subscription. Amount is the snapshotted `sub.subscription_fee_paise`
    when set (Advisory-Only Mode clients — flat ₹99); else falls back
    to the global default (₹199 in prod, ₹1 in test).

    2026-12-17 — Internal Training: real Razorpay path, forced to ₹1
    (100 paise) so trainees experience the full checkout UX end-to-end
    with minimal real-money exposure. Per YB: trainees must NOT be
    allowed to skip the payment step — they walk the production flow.
    """
    from app.services.payment_service import create_subscription_order
    sub = await _get_subscription(db, subscription_id, current_user.id)
    if sub.status == SubscriptionStatus.ACTIVE:
        raise HTTPException(status_code=400, detail="Subscription is already active")

    from app.modules.clients.models import Client as _Client
    client = (await db.execute(
        select(_Client).where(_Client.id == sub.client_id)
    )).scalar_one_or_none()
    amount_override = sub.subscription_fee_paise
    if client is not None and client.is_internal_training:
        amount_override = 100  # ₹1 in paise

    order = create_subscription_order(
        receipt=subscription_id[:20],
        amount_paise_override=amount_override,
    )
    # 2026-12-18 — Persist order_id so /payment/reconcile can later
    # look up Razorpay without the PWA having to remember it. Covers
    # the "Razorpay checkout handler callback never fires" failure
    # mode that stuck 3 farmers in the SMS GNF training today.
    sub.razorpay_order_id = order["razorpay_order_id"]
    await db.commit()
    return order


@router.post("/farmer/subscriptions/{subscription_id}/payment/verify")
async def verify_payment(
    subscription_id: str,
    data: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Verify RazorPay signature and activate the subscription.

    BL-11 audit (2026-05-06): added a transition guard so a replayed
    verify payload (signatures stay valid until Razorpay invalidates
    the order) can't bounce a sub back to ACTIVE and reset
    subscription_date. Mirrors the existing dealer_verify_payment
    pattern. Returns NO_OP_TRANSITION on duplicate hits, which the
    PWA can treat as success-ish.
    """
    from app.services.payment_service import verify_payment_signature
    sub = await _get_subscription(db, subscription_id, current_user.id)
    res = validate_sub_transition(
        sub.status, SubscriptionStatus.ACTIVE.value, BL11_FARMER,
    )
    if not res.allowed:
        _raise_sub_transition(res)
    valid = verify_payment_signature(
        data["razorpay_order_id"],
        data["razorpay_payment_id"],
        data["razorpay_signature"],
    )
    if not valid:
        raise HTTPException(status_code=400, detail="Payment verification failed — invalid signature")

    sub.status = SubscriptionStatus.ACTIVE
    sub.subscription_date = datetime.now(timezone.utc)
    if not sub.reference_number:
        sub.reference_number = await _generate_reference_for_sub(db, sub.client_id)
    await db.commit()
    return {"status": sub.status, "reference_number": sub.reference_number}


@router.post("/farmer/subscriptions/{subscription_id}/payment/reconcile")
async def reconcile_payment(
    subscription_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Client-triggered reconciliation for a WAITLISTED sub that may
    have already been paid on Razorpay's side.

    Why it exists (2026-12-18): Razorpay's checkout handler callback
    and its server-to-server webhook can both fail silently for
    reasons outside our control (farmer closed the sheet before
    handler fired, network blip, webhook secret drift). Prior to
    this endpoint, those failures left farmers stuck with their
    ₹1/₹99/₹199 captured by Razorpay and the PWA unhelpfully
    re-showing the Payment screen. Three SMS GNF trainees hit this
    on 2026-12-18.

    Two Razorpay sources this endpoint checks:
      1. The Order (Pay Myself): stored on `sub.razorpay_order_id`
         at /payment/create-order time. If any attached payment is
         `captured` with matching amount → activate.
      2. PENDING SubscriptionPaymentRequest(s) (Share QR): fetch each
         `plink_...` — if `status=paid` + `amount_paid` matches →
         update the payment-request row + activate sub.

    Idempotent: already-ACTIVE subs return their current state
    unchanged. No side-effect when Razorpay has nothing captured —
    the PWA keeps showing the Payment screen so the farmer can try
    a different option.

    Returns:
      { "status": "ACTIVE"|"WAITLISTED",
        "reference_number": str|None,
        "via": "already_active"|"pay_myself_order"|"share_qr_plink"|"no_payment_found"
      }
    """
    from app.services.payment_service import _client as _rp_client
    sub = await _get_subscription(db, subscription_id, current_user.id)
    if sub.status == SubscriptionStatus.ACTIVE:
        return {
            "status": sub.status.value if hasattr(sub.status, "value") else sub.status,
            "reference_number": sub.reference_number,
            "via": "already_active",
        }

    # Amount source: snapshotted fee on the sub, else global default.
    from app.config import settings as _s
    expected_amount = sub.subscription_fee_paise or _s.subscription_amount_paise

    activated_via: str | None = None
    rp = _rp_client()

    # ── Path 1: Pay-Myself Order reconciliation ────────────────────
    if sub.razorpay_order_id:
        try:
            order = rp.order.fetch(sub.razorpay_order_id)
            payments = rp.order.payments(sub.razorpay_order_id)
            for p in (payments or {}).get("items", []) or []:
                if (
                    p.get("status") == "captured"
                    and int(p.get("amount", 0)) == int(expected_amount)
                ):
                    sub.razorpay_payment_id = p.get("id")
                    activated_via = "pay_myself_order"
                    break
        except Exception as e:
            # Don't fail the reconcile on a transient Razorpay error —
            # fall through to Share-QR check. Log for observability.
            import logging as _logging
            _logging.getLogger(__name__).warning(
                f"reconcile: Razorpay order fetch failed for sub {sub.id} "
                f"order {sub.razorpay_order_id}: {e}"
            )

    # ── Path 2: Share-QR Payment-Link reconciliation ───────────────
    if activated_via is None:
        pending_prs = (await db.execute(
            select(SubscriptionPaymentRequest).where(
                SubscriptionPaymentRequest.subscription_id == sub.id,
                SubscriptionPaymentRequest.status == "PENDING",
                SubscriptionPaymentRequest.razorpay_payment_link_id.is_not(None),
            )
        )).scalars().all()
        for pr in pending_prs:
            try:
                plink = rp.payment_link.fetch(pr.razorpay_payment_link_id)
                if (
                    plink.get("status") == "paid"
                    and int(plink.get("amount_paid", 0)) == int(expected_amount)
                ):
                    pr.status = "PAID"
                    payments = plink.get("payments") or []
                    if payments:
                        first_payment = payments[0]
                        pr.razorpay_payment_id = first_payment.get("payment_id")
                        pr.paid_by_vpa = first_payment.get("vpa") or first_payment.get("method_details", {}).get("vpa")
                    activated_via = "share_qr_plink"
                    break
            except Exception as e:
                import logging as _logging
                _logging.getLogger(__name__).warning(
                    f"reconcile: Razorpay payment_link fetch failed for sub {sub.id} "
                    f"plink {pr.razorpay_payment_link_id}: {e}"
                )

    if activated_via is None:
        # No payment captured yet — PWA shows Payment screen unchanged.
        return {
            "status": sub.status.value if hasattr(sub.status, "value") else sub.status,
            "reference_number": sub.reference_number,
            "via": "no_payment_found",
        }

    # ── Activation (mirrors /payment/verify + webhook side-effects) ──
    res = validate_sub_transition(
        sub.status, SubscriptionStatus.ACTIVE.value, BL11_FARMER,
    )
    if not res.allowed:
        # Should never fire for WAITLISTED → ACTIVE, but be defensive.
        _raise_sub_transition(res)
    sub.status = SubscriptionStatus.ACTIVE
    sub.subscription_date = datetime.now(timezone.utc)
    if not sub.reference_number:
        sub.reference_number = await _generate_reference_for_sub(db, sub.client_id)
    await db.commit()

    # Mirror webhook's farmer FCM so the farmer gets the same "Subscription
    # active" nudge they'd have gotten on the happy path.
    try:
        from app.services.fcm_service import send_fcm
        if current_user.fcm_token:
            await send_fcm(
                token=current_user.fcm_token,
                title="Subscription active",
                body="Your payment went through. Open the app to see your crop advisory.",
                data={
                    "type": "SUBSCRIPTION_ACTIVATED",
                    "subscription_id": sub.id,
                    "reference_number": sub.reference_number or "",
                    "click_action": f"/advisory/{sub.id}",
                },
            )
    except Exception:
        pass

    return {
        "status": sub.status.value if hasattr(sub.status, "value") else sub.status,
        "reference_number": sub.reference_number,
        "via": activated_via,
    }


# ── Staging-only: skip-Razorpay activation ────────────────────────────────────

@router.post("/farmer/subscriptions/{subscription_id}/payment/staging-bypass")
async def staging_bypass_activation(
    subscription_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Activate a subscription without going through Razorpay.

    Why: Razorpay TEST mode rejects real UPI handles ("Payment could
    not be processed") because it isn't on NPCI rails. Demos and
    end-to-end testing of the post-payment flow need a way to flip a
    WAITLISTED sub to ACTIVE without typing `success@razorpay` into
    the checkout sheet every time.

    Hard-gated to non-production environments — refuses with 403 if
    `settings.environment == 'production'`. Mirrors the activation
    side-effects of `/payment/verify` exactly (status, BL-11 guard,
    subscription_date, BL-15 reference number) so the resulting sub
    is indistinguishable from a real one.
    """
    from app.config import settings
    if settings.environment == "production":
        raise HTTPException(
            status_code=403,
            detail="Bypass disabled in production. Use /payment/verify.",
        )
    sub = await _get_subscription(db, subscription_id, current_user.id)
    res = validate_sub_transition(
        sub.status, SubscriptionStatus.ACTIVE.value, BL11_FARMER,
    )
    if not res.allowed:
        _raise_sub_transition(res)
    sub.status = SubscriptionStatus.ACTIVE
    sub.subscription_date = datetime.now(timezone.utc)
    if not sub.reference_number:
        sub.reference_number = await _generate_reference_for_sub(db, sub.client_id)
    await db.commit()
    return {
        "status": sub.status,
        "reference_number": sub.reference_number,
        "bypass": True,
    }


# ── Farmer: Alert preferences ─────────────────────────────────────────────────

@router.post("/farmer/subscriptions/{subscription_id}/alert-preferences")
async def set_alert_preferences(
    subscription_id: str,
    data: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Save the farmer's alert recipient choice.

    Schema (Alerts A+B+C, 2026-05-29):
      { extra_phone: str | null, disabled: bool | null }

    Three intents:
      - `disabled=true` → opt out of every extra recipient (even the
        auto-promoter fallback). The farmer still gets all alerts on
        their own push channel. Returns 200 with the cleared state.
      - `extra_phone` provided → look the phone up in `users`; refuse
        with 422 if no User exists, or if the User isn't a registered
        Dealer / Facilitator. Otherwise store user_id + the resolved
        User row's denormalised phone/name.
      - `extra_phone` empty/None and `disabled` falsy → clear the
        override and the opt-out flag. Defaults take over (auto-
        promoter for ASSIGNED, no extra for SELF).

    The 'extra_name' field that earlier schemas accepted is ignored —
    the name is taken from the resolved User row so the chip always
    reflects the truth (no stale name lingering after the recipient
    changed theirs).
    """
    from app.modules.platform.models import UserRole, RoleType, StatusEnum
    from app.tasks.alerts import supersede_alerts_for_removed_recipients
    from app.modules.clients.models import SubscriptionAlertReceiverChange

    sub = await _get_subscription(db, subscription_id, current_user.id)
    disabled = bool(data.get("disabled"))
    phone_raw = (data.get("extra_phone") or "").strip()

    # 2026-11-14 pt5 — audit-trail parity. The RM-side endpoint
    # already writes SubscriptionAlertReceiverChange rows for every
    # change; close the gap on the farmer's path too so the history
    # is complete across both actors. source='FARMER_PWA' lets later
    # readers distinguish RM-initiated changes from farmer-initiated
    # ones. No row written when the value doesn't actually change.
    old_user_id = sub.extra_alert_user_id

    def _audit_if_changed(new_user_id: Optional[str]) -> None:
        if old_user_id == new_user_id:
            return
        db.add(SubscriptionAlertReceiverChange(
            subscription_id=sub.id,
            old_user_id=old_user_id,
            new_user_id=new_user_id,
            changed_by_user_id=current_user.id,
            source="FARMER_PWA",
        ))

    if disabled:
        sub.alerts_extra_disabled = True
        sub.extra_alert_user_id = None
        sub.extra_alert_phone = None
        sub.extra_alert_name = None
        _audit_if_changed(None)
        await db.commit()
        # 2026-09-18 — self-heal stale SENT alerts for recipients no
        # longer in the resolved set (promoter fallback, previous
        # extra) so they vanish from those users' alerts-incoming
        # feeds immediately, not on the next daily beat.
        await supersede_alerts_for_removed_recipients(db, sub.id)
        await db.commit()
        return {"detail": "Alert preferences updated"}

    sub.alerts_extra_disabled = False

    if not phone_raw:
        sub.extra_alert_user_id = None
        sub.extra_alert_phone = None
        sub.extra_alert_name = None
        _audit_if_changed(None)
        await db.commit()
        await supersede_alerts_for_removed_recipients(db, sub.id)
        await db.commit()
        return {"detail": "Alert preferences updated"}

    # Look up the typed phone. Normalise to `+91XXXXXXXXXX` the same
    # way /platform/lookup-user-by-phone does — historical data has
    # some rows stored bare and some stored with the +91 prefix, and
    # the farmer's PhoneVerify chip resolves against the normalised
    # form. Without normalising here the two endpoints can pick
    # different User rows for the same typed phone (anchor 2026-08-23
    # prod: phone 9014883240 had two rows — Facilitator+Farmer on
    # +91-prefix, Content Manager on bare — Save rejected while the
    # verify chip said "Facilitator"). Also gate on the 30-day
    # deleted-user grace via the shared helper.
    from app.modules.auth.service import get_user_by_phone
    digits = ''.join(ch for ch in phone_raw if ch.isdigit())
    normalised = '+91' + digits[-10:] if len(digits) >= 10 else phone_raw
    target = await get_user_by_phone(db, normalised)
    if target is None:
        raise HTTPException(status_code=422, detail={
            "code": "user_not_found",
            "message": (
                "No RootsTalk user is registered with this number. "
                "Ask them to register first."
            ),
        })

    has_role = (await db.execute(
        select(UserRole).where(
            UserRole.user_id == target.id,
            UserRole.role_type.in_((RoleType.DEALER, RoleType.FACILITATOR)),
            UserRole.status == StatusEnum.ACTIVE,
        )
    )).scalar_one_or_none() is not None
    if not has_role:
        raise HTTPException(status_code=422, detail={
            "code": "not_a_dealer_or_facilitator",
            "message": (
                "This person isn't registered as a Dealer or Facilitator "
                "on RootsTalk. Pick a number that belongs to one."
            ),
        })

    sub.extra_alert_user_id = target.id
    sub.extra_alert_phone = target.phone
    sub.extra_alert_name = target.name
    _audit_if_changed(target.id)
    await db.commit()
    await supersede_alerts_for_removed_recipients(db, sub.id)
    await db.commit()
    return {"detail": "Alert preferences updated"}


@router.get("/farmer/subscriptions/{subscription_id}/alert-preferences")
async def get_alert_preferences(
    subscription_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return the farmer's effective extra alert recipient.

    Response: { extra_phone, extra_name, source, disabled }

    `source` values:
      - 'disabled'      — farmer explicitly opted out of any extra
                          recipient (alerts_extra_disabled is True).
      - 'override'      — farmer typed a number that resolved to a
                          Dealer / Facilitator User.
      - 'auto_promoter' — ASSIGNED sub, no override, no opt-out;
                          promoter is the default extra recipient.
      - 'none'          — SELF sub with no override, OR ASSIGNED with
                          no reachable promoter.
    """
    sub = await _get_subscription(db, subscription_id, current_user.id)

    if sub.alerts_extra_disabled:
        return {
            "extra_phone": None,
            "extra_name": None,
            "source": "disabled",
            "disabled": True,
        }

    # 2026-11-16 — Prefer the authoritative `extra_alert_user_id` over
    # the denormalised phone/name snapshot. Both the RM's Farmer
    # Support mutation (`clients/router.py::set_subscription_alert_receiver`,
    # 2026-11-14) and the farmer's own POST write `extra_alert_user_id`;
    # only the farmer-side POST additionally stamps the denorm fields.
    # Reading from the user_id side keeps the PWA chip in sync across
    # both actors. Deleted-user grace falls back to the stale denorm
    # snapshot so the farmer at least sees *something* until they pick
    # again.
    if sub.extra_alert_user_id:
        recipient = (await db.execute(
            select(User).where(User.id == sub.extra_alert_user_id)
        )).scalar_one_or_none()
        if recipient and recipient.phone:
            return {
                "extra_phone": recipient.phone,
                "extra_name": recipient.name,
                "source": "override",
                "disabled": False,
            }
        # User row is gone (deleted-user grace) — fall through to the
        # denorm snapshot, then to auto_promoter / none below.

    if sub.extra_alert_phone:
        return {
            "extra_phone": sub.extra_alert_phone,
            "extra_name": sub.extra_alert_name,
            "source": "override",
            "disabled": False,
        }

    is_assigned = (
        sub.subscription_type.value
        if hasattr(sub.subscription_type, "value")
        else str(sub.subscription_type)
    ) == "ASSIGNED"
    if is_assigned and sub.promoter_user_id:
        promoter = (await db.execute(
            select(User).where(User.id == sub.promoter_user_id)
        )).scalar_one_or_none()
        if promoter and promoter.phone:
            return {
                "extra_phone": promoter.phone,
                "extra_name": promoter.name,
                "source": "auto_promoter",
                "disabled": False,
            }

    return {
        "extra_phone": None, "extra_name": None,
        "source": "none", "disabled": False,
    }


# ── Dealer/Facilitator: Payment on behalf of farmer ───────────────────────────

@router.post("/dealer/payment-requests/{request_id}/create-order")
async def dealer_create_payment_order(
    request_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Dealer/Facilitator creates a RazorPay order to pay for a farmer.

    Amount is ₹199 (platform default) unless the farmer's subscription
    carries a per-sub `subscription_fee_paise` override (Advisory-Only
    Mode clients like SMS Grow charge ₹99). Before 2026-11-24 the
    override was missed on this path — dealers would have been
    overcharged if they ever paid for an Advisory-Only farmer.
    """
    from app.services.payment_service import create_subscription_order
    pr = (await db.execute(
        select(SubscriptionPaymentRequest).where(
            SubscriptionPaymentRequest.id == request_id,
            SubscriptionPaymentRequest.requested_from_user_id == current_user.id,
            SubscriptionPaymentRequest.status == "PENDING",
        )
    )).scalar_one_or_none()
    if not pr:
        raise HTTPException(status_code=404, detail="Payment request not found or already handled")
    sub = (await db.execute(
        select(Subscription).where(Subscription.id == pr.subscription_id)
    )).scalar_one()
    order = create_subscription_order(
        receipt=request_id[:20],
        amount_paise_override=sub.subscription_fee_paise,
    )
    return order


@router.post("/dealer/payment-requests/{request_id}/verify")
async def dealer_verify_payment(
    request_id: str,
    data: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Dealer/Facilitator verifies payment and activates farmer's subscription."""
    from app.services.payment_service import verify_payment_signature
    pr = (await db.execute(
        select(SubscriptionPaymentRequest).where(
            SubscriptionPaymentRequest.id == request_id,
            SubscriptionPaymentRequest.requested_from_user_id == current_user.id,
        )
    )).scalar_one_or_none()
    if not pr:
        raise HTTPException(status_code=404, detail="Payment request not found")

    valid = verify_payment_signature(
        data["razorpay_order_id"],
        data["razorpay_payment_id"],
        data["razorpay_signature"],
    )
    if not valid:
        raise HTTPException(status_code=400, detail="Payment verification failed")

    pr.status = "PAID"
    pr.razorpay_payment_id = data["razorpay_payment_id"]

    # Activate the farmer's subscription. BL-11 audit (2026-05-06):
    # swapped the inline `if WAITLISTED` for validate_transition so a
    # replayed verify on an already-ACTIVE sub returns the standard
    # NO_OP_TRANSITION error_code — matches the farmer-side
    # verify_payment behaviour and the dealer-side pay_subscription.
    sub = (await db.execute(
        select(Subscription).where(Subscription.id == pr.subscription_id)
    )).scalar_one_or_none()
    if sub:
        res = validate_sub_transition(
            sub.status, SubscriptionStatus.ACTIVE.value, BL11_DEALER,
        )
        if not res.allowed:
            _raise_sub_transition(res)
        sub.status = SubscriptionStatus.ACTIVE
        sub.subscription_date = datetime.now(timezone.utc)
        if not sub.reference_number:
            sub.reference_number = await _generate_reference_for_sub(db, sub.client_id)

    await db.commit()

    # Notify the farmer that their subscription is now active.
    from app.modules.platform.models import User as PlatformUser
    from app.services.fcm_service import send_fcm
    farmer = (await db.execute(
        select(PlatformUser).where(PlatformUser.id == pr.farmer_user_id)
    )).scalar_one_or_none()
    if farmer and farmer.fcm_token:
        try:
            await send_fcm(
                token=farmer.fcm_token,
                title="Subscription active",
                body=f"{current_user.name or 'Your contact'} paid for your subscription. Open the app to see your crop advisory.",
                data={
                    "type": "SUBSCRIPTION_ACTIVATED",
                    "subscription_id": pr.subscription_id,
                    "reference_number": sub.reference_number if sub else "",
                    "click_action": f"/advisory/{pr.subscription_id}",
                },
            )
        except Exception:
            pass

    return {
        "status": "PAID",
        "subscription_status": sub.status if sub else None,
        "reference_number": sub.reference_number if sub else None,
    }


# ── Razorpay webhook handler — V1.1 share-payment-link (2026-05-29) ──────────

@router.post("/payment/webhook")
async def razorpay_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Razorpay server-to-server webhook for SHARE_LINK payments.

    Authentication: HMAC-SHA256 of the raw request body using the
    configured `razorpay_active_webhook_secret`, compared against
    the `X-Razorpay-Signature` header in constant time. No user
    session is involved — anyone can hit this URL but only Razorpay
    can produce a valid signature.

    Events handled (Razorpay event ID conventions):
      • `payment_link.paid`      — flip PENDING → PAID + activate
                                    subscription + FCM the farmer.
      • `payment_link.cancelled` — flip PENDING → CANCELLED.
      • `payment_link.expired`   — flip PENDING → CANCELLED.
      • anything else            — 200 ack with no state change
                                    (Razorpay's retry policy
                                    expects 2xx; a 4xx would
                                    cause it to keep firing).

    Reconciliation: each Payment Link carries our row id in
    `notes.payment_request_id`, so the lookup is one-shot. We also
    sanity-check the embedded amount matches
    `settings.subscription_amount_paise` and fail (with 400 to skip
    activation) on mismatch — defends against signed payloads that
    don't match our pricing.
    """
    from app.services.payment_service import verify_webhook_signature
    from app.config import settings as _s
    from app.modules.platform.models import User as PlatformUser
    from app.services.fcm_service import send_fcm

    body_bytes = await request.body()
    signature = request.headers.get("x-razorpay-signature", "")
    if not verify_webhook_signature(body_bytes, signature):
        raise HTTPException(status_code=400, detail="Invalid signature")

    import json
    try:
        payload = json.loads(body_bytes)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    event = payload.get("event")
    entity = (
        payload.get("payload", {}).get("payment_link", {}).get("entity", {})
    )
    payment_request_id = (entity.get("notes") or {}).get("payment_request_id")
    if not payment_request_id:
        # Not one of ours; ack and ignore so Razorpay doesn't retry.
        return {"ok": True, "ignored": "no payment_request_id in notes"}

    pr = (await db.execute(
        select(SubscriptionPaymentRequest).where(
            SubscriptionPaymentRequest.id == payment_request_id,
        )
    )).scalar_one_or_none()
    if not pr:
        return {"ok": True, "ignored": "payment_request_id not found"}

    # Idempotency: if we've already moved on from PENDING, ack and
    # bail. A duplicate payment_link.paid (Razorpay retries on 5xx)
    # mustn't double-activate or fire a second FCM.
    if pr.status != "PENDING":
        return {"ok": True, "ignored": f"already {pr.status}"}

    if event == "payment_link.paid":
        # Defence: amount sanity check against the Subscription's
        # snapshotted `subscription_fee_paise` (Advisory-Only ₹99,
        # training ₹1, etc.), with fallback to the global default
        # (₹199) only when the sub carries no override. Prior code
        # hard-coded the global default, which 400'd every
        # non-standard Share-QR webhook (SMS Grow ₹99, internal
        # training ₹1) — a hidden second bug stacked behind the
        # 2026-12-15 webhook-secret drift. Mirrors the create-side
        # logic at line 4169.
        sub = (await db.execute(
            select(Subscription).where(Subscription.id == pr.subscription_id)
        )).scalar_one_or_none()
        link_amount = int(entity.get("amount", 0))
        expected = (
            sub.subscription_fee_paise
            if (sub and sub.subscription_fee_paise)
            else _s.subscription_amount_paise
        )
        if link_amount != expected:
            raise HTTPException(
                status_code=400,
                detail=f"Amount mismatch: expected {expected}, got {link_amount}",
            )

        payment_entity = (
            payload.get("payload", {}).get("payment", {}).get("entity", {})
        )
        pr.status = "PAID"
        pr.razorpay_payment_id = payment_entity.get("id")
        # Razorpay's UPI payments carry the payer's VPA in `vpa`.
        # Cards / netbanking won't have it; leave NULL in that case.
        pr.paid_by_vpa = payment_entity.get("vpa")

        if sub:
            res = validate_sub_transition(
                sub.status, SubscriptionStatus.ACTIVE.value, BL11_DEALER,
            )
            if res.allowed:
                sub.status = SubscriptionStatus.ACTIVE
                sub.subscription_date = datetime.now(timezone.utc)
                if not sub.reference_number:
                    sub.reference_number = await _generate_reference_for_sub(db, sub.client_id)
        await db.commit()

        # Notify farmer.
        farmer = (await db.execute(
            select(PlatformUser).where(PlatformUser.id == pr.farmer_user_id)
        )).scalar_one_or_none()
        if farmer and farmer.fcm_token:
            try:
                payer = pr.paid_by_vpa or "Your contact"
                await send_fcm(
                    token=farmer.fcm_token,
                    title="Subscription active",
                    body=f"{payer} paid for your subscription. Open the app to see your crop advisory.",
                    data={
                        "type": "SUBSCRIPTION_ACTIVATED",
                        "subscription_id": pr.subscription_id,
                        "reference_number": sub.reference_number if sub else "",
                        "click_action": f"/advisory/{pr.subscription_id}",
                    },
                )
            except Exception:
                pass

        return {"ok": True, "status": "PAID"}

    if event in ("payment_link.cancelled", "payment_link.expired"):
        pr.status = "CANCELLED"
        await db.commit()

        farmer = (await db.execute(
            select(PlatformUser).where(PlatformUser.id == pr.farmer_user_id)
        )).scalar_one_or_none()
        if farmer and farmer.fcm_token:
            try:
                await send_fcm(
                    token=farmer.fcm_token,
                    title="Payment link expired",
                    body="Your payment link has expired or been cancelled. Generate a new one or pay yourself.",
                    data={
                        "type": "PAYMENT_REQUEST_AUTO_EXPIRED",
                        "subscription_id": pr.subscription_id,
                        "payment_request_id": pr.id,
                        "click_action": "/home",
                    },
                )
            except Exception:
                pass

        return {"ok": True, "status": "CANCELLED", "reason": event}

    # Unknown event — ack so Razorpay doesn't retry.
    return {"ok": True, "ignored": f"unhandled event: {event}"}


# ── Farmer: My subscriptions alias (used by PWA home page) ────────────────────

@router.get("/farmer/my-subscriptions")
async def my_subscriptions(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Farmer's subscriptions, decorated with:

    • package_name + crop_cosh_id + crop_name — so the PWA can
      render "Chilli · DEMO 2" labels on the Home pending-payment
      card without a second-hop lookup per row.
    • pending_payment_from — for WAITLISTED subs only, who owes
      the payment: null = the farmer himself (self-pay or
      abandoned), or {user_id, name, role, expires_at} when the
      farmer has delegated payment to a dealer/facilitator. Drives
      the Home card's CTA shape:
        - self-pending → "Complete payment" + "Cancel"
        - delegated → "Waiting for <Name> (<Role>) to pay" with
          "Pay myself instead" + "Cancel request"
    """
    from app.modules.advisory.models import Package
    from app.modules.sync.models import CoshCoreItem
    from app.modules.platform.models import User as UserModel, UserRole, RoleType
    from app.modules.clients.models import ClientPromoter
    from sqlalchemy import or_

    result = await db.execute(
        select(Subscription)
        .where(Subscription.farmer_user_id == current_user.id)
        .order_by(Subscription.created_at.desc())
    )
    subs = result.scalars().all()
    if not subs:
        return []

    # ── Package + crop name resolution (single round-trip each). ────
    pkg_ids = list({s.package_id for s in subs})
    pkg_rows = (await db.execute(
        select(Package.id, Package.name, Package.crop_cosh_id)
        .where(Package.id.in_(pkg_ids))
    )).all()
    pkg_by_id: dict[str, tuple[str, str]] = {
        pid: (name, crop) for pid, name, crop in pkg_rows
    }

    lang = current_user.language_code or "en"
    crop_ids = {crop for _, crop in pkg_by_id.values() if crop}
    crop_name_by_id: dict[str, str | None] = {}
    # 2026-10-03 — Also carry the English crop name alongside the
    # localised one. The Google Images "see photos" affordance on the
    # diagnose screens searches better with English terms (specialised
    # agri databases index primarily in English); the farmer sees the
    # localised crop name on-screen but the search URL uses English.
    crop_name_en_by_id: dict[str, str | None] = {}
    if crop_ids:
        name_rows = (await db.execute(
            select(CoshCoreItem.cosh_id, CoshCoreItem.translations)
            .where(CoshCoreItem.cosh_id.in_(crop_ids))
        )).all()
        for cosh_id, translations in name_rows:
            if isinstance(translations, dict):
                crop_name_by_id[cosh_id] = pick_translation(translations, lang, "")
                crop_name_en_by_id[cosh_id] = pick_translation(translations, "en", "")
            else:
                crop_name_by_id[cosh_id] = None
                crop_name_en_by_id[cosh_id] = None

    # ── Client identity per subscription. Surfaced so inside
    # screens (advisory, diagnose, ask-expert, …) can render a
    # consistent "you're in COMPANY · CROP" chip without each
    # page making a separate /client/{id}/info round-trip.
    from app.modules.clients.models import Client
    client_ids = list({s.client_id for s in subs})
    client_info_by_id: dict[str, dict] = {}
    if client_ids:
        client_rows = (await db.execute(
            select(
                Client.id, Client.display_name, Client.full_name,
                Client.logo_url, Client.primary_colour, Client.short_name,
                Client.is_training,
            ).where(Client.id.in_(client_ids))
        )).all()
        for cid, display, full, logo, colour, short, is_training in client_rows:
            client_info_by_id[cid] = {
                "client_display_name": display or full,
                "client_logo_url": logo,
                "client_primary_colour": colour,
                "client_short_name": short,
                # 2026-07-24 — Training Sandbox marker. Farmer PWA
                # reads this to render the yellow "TRAINING" ribbon
                # on the company/crop tiles and the training banner
                # on the assignment-accept + crop-detail screens.
                "client_is_training": bool(is_training),
            }

    # ── Pending-delegation resolution for WAITLISTED rows. ──────────
    waitlisted_ids = [s.id for s in subs if str(s.status) == "WAITLISTED"]
    pending_delegate_by_sub_id: dict[str, dict] = {}
    if waitlisted_ids:
        # Find the most recent pending payment request per
        # subscription. There should normally be only one PENDING
        # row per sub, but order-by-created_at picks the newest if
        # the farmer cycled through dealers/facilitators.
        pending_rows = (await db.execute(
            select(SubscriptionPaymentRequest)
            .where(
                SubscriptionPaymentRequest.subscription_id.in_(waitlisted_ids),
                SubscriptionPaymentRequest.status == "PENDING",
            )
            .order_by(SubscriptionPaymentRequest.created_at.desc())
        )).scalars().all()
        # Keep only the newest per sub.
        seen: set[str] = set()
        latest: list[SubscriptionPaymentRequest] = []
        for pr in pending_rows:
            if pr.subscription_id in seen:
                continue
            seen.add(pr.subscription_id)
            latest.append(pr)
        if latest:
            # SHARE_LINK rows have requested_from_user_id=None — drop
            # those before the IN-query so we don't ask Postgres for
            # a user with id=NULL.
            delegate_ids = list({
                pr.requested_from_user_id for pr in latest
                if pr.requested_from_user_id
            })
            name_by_user_id: dict[str, str | None] = {}
            phone_by_user_id: dict[str, str | None] = {}
            role_by_user_id: dict[str, str] = {}
            if delegate_ids:
                user_rows = (await db.execute(
                    select(UserModel.id, UserModel.name, UserModel.phone)
                    .where(UserModel.id.in_(delegate_ids))
                )).all()
                name_by_user_id = {uid: n for uid, n, _ in user_rows}
                phone_by_user_id = {uid: p for uid, _, p in user_rows}
                # Resolve role — prefer ClientPromoter (most specific
                # for delegation context); fall back to UserRole. If
                # both exist, ClientPromoter wins.
                promoter_rows = (await db.execute(
                    select(ClientPromoter.user_id, ClientPromoter.promoter_type)
                    .where(
                        ClientPromoter.user_id.in_(delegate_ids),
                        ClientPromoter.status == "ACTIVE",
                    )
                )).all()
                for uid, ptype in promoter_rows:
                    role_by_user_id[uid] = str(ptype).upper()
                # Fallback to UserRole for any not covered.
                missing = [uid for uid in delegate_ids if uid not in role_by_user_id]
                if missing:
                    ur_rows = (await db.execute(
                        select(UserRole.user_id, UserRole.role_type).where(
                            UserRole.user_id.in_(missing),
                            UserRole.role_type.in_([RoleType.DEALER, RoleType.FACILITATOR]),
                        )
                    )).all()
                    for uid, rt in ur_rows:
                        role_by_user_id.setdefault(
                            uid, rt.value if hasattr(rt, "value") else str(rt),
                        )
            now_utc = datetime.now(timezone.utc)
            for pr in latest:
                delta = pr.expires_at - now_utc
                hours_remaining = max(0, int(delta.total_seconds() // 3600))
                pending_delegate_by_sub_id[pr.subscription_id] = {
                    "payment_request_id": pr.id,
                    # 2026-05-29 share-link: 'DELEGATE' | 'SHARE_LINK'
                    # so the home card can render the right variant.
                    "method": pr.method,
                    "user_id": pr.requested_from_user_id,
                    "name": name_by_user_id.get(pr.requested_from_user_id),
                    "phone": phone_by_user_id.get(pr.requested_from_user_id),
                    "role": role_by_user_id.get(pr.requested_from_user_id, "OTHER"),
                    "short_url": pr.payment_link_short_url,
                    "expires_at": pr.expires_at,
                    "hours_remaining": hours_remaining,
                }

    # ── Compose response. ─────────────────────────────────────────
    out = []
    # Per-crop AREA_WISE / PLANT_WISE measure from Cosh. Drives the
    # Crop Dashboard's conditional fields. Untyped crops default to
    # AREA_WISE so legacy data renders correctly.
    from app.services.cosh_crop_view import get_measure_for_biological_name
    measure_by_crop: dict[str, str] = {}
    for cid in crop_ids:
        if cid:
            measure = await get_measure_for_biological_name(db, cid)
            measure_by_crop[cid] = measure or "AREA_WISE"

    # Per-client: does the client have at least one ACTIVE PRIMARY
    # FarmPundit? Drives the "Ask Expert" gate on the PWA. Without
    # a Primary, the routing chain (preference → Promoter-Pundit →
    # round-robin Primary) has nowhere to land and the query would
    # be orphaned. One batch query covers every client referenced
    # by the farmer's subscriptions.
    #
    # 2026-07-25 — Training-aware. Training children don't onboard
    # their own pundits; they inherit the parent's roster (same
    # "practise on real content" rationale as Commit C's Package
    # inheritance). Resolve each sub's client_id to its authoring
    # client (parent for training, self otherwise) before checking,
    # then map the True back onto the original training id so the
    # PWA gate reads correctly on the training crop dashboard.
    from app.modules.farmpundit.models import (
        ClientFarmPundit, PunditRole,
    )
    from app.services.training import resolve_package_client_id
    sub_client_ids = list({s.client_id for s in subs})
    # child id → authoring (parent for training) id
    authoring_by_child: dict[str, str] = {}
    for cid in sub_client_ids:
        authoring_by_child[cid] = await resolve_package_client_id(db, cid)
    authoring_ids = list(set(authoring_by_child.values()))
    has_primary_by_client: dict[str, bool] = {cid: False for cid in sub_client_ids}
    if authoring_ids:
        primary_rows = (await db.execute(
            select(ClientFarmPundit.client_id).where(
                ClientFarmPundit.client_id.in_(authoring_ids),
                ClientFarmPundit.role == PunditRole.PRIMARY,
                ClientFarmPundit.status == "ACTIVE",
            )
        )).scalars().all()
        has_primary_authoring = set(primary_rows)
        for child_id, auth_id in authoring_by_child.items():
            if auth_id in has_primary_authoring:
                has_primary_by_client[child_id] = True

    # 2026-05-31 — Promoter-assigned subs awaiting the farmer's
    # explicit approval are OMITTED from /farmer/my-subscriptions
    # entirely. The farmer interacts with them only via the
    # pending-approval card from /farmer/assignments/pending. Once
    # they accept, the assignment flips to ACTIVE and the sub
    # appears in this list as a normal active subscription. Without
    # this filter, a Promoter-assigned sub was visible to the farmer
    # as an active crop tile from the moment the Promoter initiated —
    # effectively treating it as approved without the farmer's nod.
    pending_approval_sub_ids: set[str] = set()
    sub_ids_assigned = [s.id for s in subs if s.subscription_type == SubscriptionType.ASSIGNED]
    if sub_ids_assigned:
        rows = (await db.execute(
            select(PromoterAssignment.subscription_id).where(
                PromoterAssignment.subscription_id.in_(sub_ids_assigned),
                PromoterAssignment.status == AssignmentStatus.PENDING_FARMER_APPROVAL,
            )
        )).scalars().all()
        pending_approval_sub_ids = set(rows)
    subs = [s for s in subs if s.id not in pending_approval_sub_ids]
    if not subs:
        return []

    # 2026-06-06 — Resolve farmer's district name once via Cosh
    # core_items so every History card can show "Crop · Company ·
    # District" context without a per-card lookup.
    farmer_district_name: str | None = None
    if current_user.district_cosh_id:
        d_row = (await db.execute(
            select(CoshCoreItem.translations).where(
                CoshCoreItem.cosh_id == current_user.district_cosh_id
            )
        )).scalar_one_or_none()
        if isinstance(d_row, dict):
            farmer_district_name = pick_translation(d_row, lang, "") or None

    for s in subs:
        pkg_name, crop_cosh_id = pkg_by_id.get(s.package_id, (None, None))
        client = client_info_by_id.get(s.client_id, {})
        measure = measure_by_crop.get(crop_cosh_id, "AREA_WISE") if crop_cosh_id else "AREA_WISE"
        out.append({
            "id": s.id, "client_id": s.client_id, "package_id": s.package_id,
            "status": s.status, "crop_start_date": s.crop_start_date,
            "crop_start_date_first_set_at": s.crop_start_date_first_set_at,
            "reference_number": s.reference_number, "subscription_type": s.subscription_type,
            # Area-wise context
            "farm_area_acres": float(s.farm_area_acres) if s.farm_area_acres is not None else None,
            "area_unit": s.area_unit,
            "farm_area_confirmed_at": s.farm_area_confirmed_at,
            # Plant-wise context (2026-05-27)
            "number_of_plants": s.number_of_plants,
            "planting_year": s.planting_year,
            "plant_count_confirmed_at": s.plant_count_confirmed_at,
            # Crop typing — area-wise vs plant-wise. PWA renders the
            # right input set per this value.
            "crop_measure": measure,
            "crop_age": _compute_crop_age(s, measure),
            "package_name": pkg_name,
            "crop_cosh_id": crop_cosh_id,
            "crop_name": crop_name_by_id.get(crop_cosh_id) if crop_cosh_id else None,
            # 2026-10-03 — English name for the diagnose Google Images
            # search affordance; see crop_name_en_by_id above.
            "crop_name_en": crop_name_en_by_id.get(crop_cosh_id) if crop_cosh_id else None,
            "client_display_name": client.get("client_display_name"),
            "client_logo_url": client.get("client_logo_url"),
            "client_primary_colour": client.get("client_primary_colour"),
            "client_short_name": client.get("client_short_name"),
            "client_is_training": client.get("client_is_training", False),
            # 2026-11-16 — Per-training-crop auto-remove clock. NULL on
            # non-training subs; set on training subs at farmer-accept
            # time (farmer_responded_at + 12d). PWA renders a
            # "Training crop auto-removes in N days" countdown on
            # training rows whose clock is still in the future.
            "auto_remove_at": s.auto_remove_at,
            # Drives the Ask Expert button + Diagnose-IDK gateway gate
            # on the PWA. False → no PRIMARY pundit is available to
            # receive a query at this client.
            "client_has_primary_expert": has_primary_by_client.get(s.client_id, False),
            "pending_payment_from": pending_delegate_by_sub_id.get(s.id),
            # 2026-06-06 — Farmer's district for the History card
            # context line. Same value across all rows of one
            # response; surfaced per-row so the PWA doesn't need a
            # separate /profile fetch.
            "farmer_district_name": farmer_district_name,
            # 2026-06-22 — Lifecycle end timestamps for the My
            # Subscriptions page's Unsubscribed + Completed sections.
            # `lapsed_at` is set by the end-of-cycle sweep (LAPSED);
            # for UNSUBSCRIBED rows we read `updated_at` (the status
            # flip is the row's last touch). ACTIVE rows leave both
            # the way they already were.
            "lapsed_at": s.lapsed_at,
            "updated_at": s.updated_at,
            # 2026-09-16 — Advisory-Only Mode snapshot. Drives the
            # "Advisory Only" chip on subscription cards + gates all
            # order/payment UI. Snapshot at subscribe time; safe to
            # read live for this render.
            "advisory_only_mode": bool(s.advisory_only_mode),
            "dealer_list_enabled": bool(s.dealer_list_enabled),
            # v2 (2026-09-22 Checkbox 3) — hybrid mode flag.
            "in_app_orders_enabled": bool(s.in_app_orders_enabled) if s.in_app_orders_enabled is not None else False,
        })
    return out


PLANTING_YEAR_FLOOR = 1970   # earliest year exposed in the dropdown


def _compute_crop_age(sub: Subscription, measure: str) -> dict | None:
    """Single-source crop-age calc for the Crop Dashboard.

    - AREA_WISE: days since crop_start_date.
    - PLANT_WISE: years since planting_year.
      * If planting_year < PLANTING_YEAR_FLOOR (i.e. the farmer
        selected "Beyond 1970" — stored as the sentinel 1969 — or
        any legacy value), the envelope returns the age as
        `current_year - PLANTING_YEAR_FLOOR` and sets
        `is_minimum: true`. PWA renders this as "> 56 years"
        (or whatever the current difference is).

    Returns `{value, unit, source, is_minimum}` or None when the
    source field is missing.
    """
    from datetime import date as _date
    if measure == "PLANT_WISE":
        if sub.planting_year is None:
            return None
        current_year = _date.today().year
        py = int(sub.planting_year)
        if py < PLANTING_YEAR_FLOOR:
            return {
                "value": current_year - PLANTING_YEAR_FLOOR,
                "unit": "years",
                "source": "PLANTING_YEAR",
                "is_minimum": True,
            }
        age_years = current_year - py
        if age_years < 0:
            return None
        return {
            "value": age_years, "unit": "years",
            "source": "PLANTING_YEAR", "is_minimum": False,
        }
    # AREA_WISE (default)
    if sub.crop_start_date is None:
        return None
    start = sub.crop_start_date.date() if hasattr(sub.crop_start_date, "date") else sub.crop_start_date
    age_days = (_date.today() - start).days
    if age_days < 0:
        return None
    return {
        "value": age_days, "unit": "days",
        "source": "START_DATE", "is_minimum": False,
    }


# ── CHA: Dismiss and history ──────────────────────────────────────────────────

@router.put("/farmer/cha/{entry_id}/dismiss")
async def dismiss_cha(
    entry_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Farmer dismisses a CHA entry (problem resolved or not relevant)."""
    entry = (await db.execute(
        select(TriggeredCHAEntry).where(
            TriggeredCHAEntry.id == entry_id,
            TriggeredCHAEntry.farmer_user_id == current_user.id,
        )
    )).scalar_one_or_none()
    if not entry:
        raise HTTPException(status_code=404, detail="CHA entry not found")
    entry.status = "DISMISSED"
    await db.commit()
    return {"status": "DISMISSED"}


@router.get("/farmer/cha-history")
async def get_cha_history(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """All triggered CHA entries for this farmer — active and dismissed."""
    result = await db.execute(
        select(TriggeredCHAEntry).where(
            TriggeredCHAEntry.farmer_user_id == current_user.id
        ).order_by(TriggeredCHAEntry.triggered_at.desc())
    )
    entries = result.scalars().all()
    return [
        {
            "id": e.id,
            "problem_cosh_id": e.problem_cosh_id,
            "problem_name": e.problem_name,
            "recommendation_type": e.recommendation_type,
            "triggered_by": e.triggered_by,
            "triggered_at": e.triggered_at,
            "status": e.status,
        }
        for e in entries
    ]


# ── BL-02: Conditional question answer ────────────────────────────────────────

class ConditionalAnswerRequest(BaseModel):
    subscription_id: str
    question_id: str
    answer: str  # "YES" | "NO" | "BLANK"


@router.post("/farmer/advisory/conditional-answer", status_code=201)
async def submit_conditional_answer(
    request: ConditionalAnswerRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """BL-02: Store farmer's YES/NO/BLANK answer to a conditional question
    for today. Idempotent: replaces today's answer if one already exists.

    Subscription ownership is verified — a farmer can only submit answers
    against their own subscriptions. Returns 404 (subscription not found
    OR not owned by caller) instead of leaking the distinction.
    """
    from datetime import date
    if request.answer not in ("YES", "NO", "BLANK"):
        raise HTTPException(status_code=422, detail="answer must be YES, NO, or BLANK")

    # Ownership gate — `_get_subscription` already does the join + 404 path.
    await _get_subscription(db, request.subscription_id, current_user.id)

    today = date.today()

    # Upsert: replace today's answer if already exists
    existing = (await db.execute(
        select(ConditionalAnswer).where(
            ConditionalAnswer.subscription_id == request.subscription_id,
            ConditionalAnswer.question_id == request.question_id,
            ConditionalAnswer.answer_date == today,
        )
    )).scalar_one_or_none()

    if existing:
        existing.answer = request.answer
    else:
        db.add(ConditionalAnswer(
            subscription_id=request.subscription_id,
            question_id=request.question_id,
            answer_date=today,
            answer=request.answer,
        ))

    await db.commit()
    return {"detail": "Answer recorded", "answer": request.answer}


# ── Farmer: Daily advisory (BL-02 + BL-03 + BL-04 + triggered CHA) ────────────

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def _is_uuid(s: str | None) -> bool:
    return bool(s and _UUID_RE.match(s))


@router.get("/farmer/advisory/today")
async def get_today_advisory(
    for_date: Optional[date] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return today's active practices for all the farmer's ACTIVE
    subscriptions. Applies BL-04 (DAS/DBS window) + BL-02 (conditional
    filtering) + BL-03 (deduplication across CCA + triggered CHA
    timelines).

    Optional `for_date=YYYY-MM-DD` query param renders the view AS IF
    the given date were today — powers the date picker on the advisory
    screen for Advisory-Only Mode farmers (2026-09-16). Defaults to
    today when omitted; traditional behaviour unchanged.
    """
    return await _today_advisory_for_user(
        db, farmer_user_id=current_user.id, only_subscription_id=None,
        lang=current_user.language_code or "en",
        for_date=for_date,
    )


# ── Cluster navigation for Advisory-Only Mode (2026-09-16, v1.6) ─────────────
# Instead of a single-day walker, the farmer navigates through non-overlapping
# clusters of active timelines. A cluster = a set of fixed-window timelines
# (DAS/DBS/CALENDAR) whose date ranges transitively overlap. Frequency /
# event-triggered timelines don't participate — they go into an "ongoing"
# panel. Farmer taps Prev/Today/Next to step chapter-by-chapter through the
# crop lifecycle without seeing the same practice twice.
@router.get("/farmer/advisory/cluster")
async def get_advisory_cluster(
    subscription_id: str,
    offset: int = 0,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return the advisory for one *cluster* of overlapping timelines.

    `offset=0` = the cluster containing today (or the most recent past
    cluster if today falls in a gap). `offset=+N` steps N clusters
    forward; `offset=-N` steps N backward. 404 if the requested offset
    lies past either end of the crop.

    Response shape:
      {
        subscription_id, client_id, package_id, package_name, ...
        cluster: {
          offset, position ('past'|'current'|'future'),
          day_from, day_to,       # 0-indexed day-of-crop
          date_from, date_to,     # calendar ISO
          has_prev, has_next,     # navigation affordances
          index, total, current_index,
        },
        timelines: [ TimelineItem, ... ],       # cluster's timelines
        ongoing_timelines: [ TimelineItem, ... ] # frequency + event-triggered
      }
    """
    # 2026-11-28 — Body extracted to `_cluster_payload_for_sub` so the
    # promoter mirror (/promoter/assignments/{sid}/cluster) can reuse
    # the exact same cluster math, chapter boundaries and dedup pass
    # without duplicating 400 lines. The farmer endpoint does its own
    # auth + sub/pkg resolution here, then calls the helper with its
    # resolved context.
    sub = await db.get(Subscription, subscription_id)
    if sub is None or sub.farmer_user_id != current_user.id:
        raise HTTPException(status_code=403, detail={"code": "forbidden"})
    if sub.status != SubscriptionStatus.ACTIVE:
        raise HTTPException(status_code=400, detail={"code": "sub_not_active"})
    if sub.crop_start_date is None:
        raise HTTPException(status_code=400, detail={"code": "no_crop_start"})
    pkg = (await db.execute(
        select(Package).where(Package.id == sub.package_id, Package.status == "ACTIVE"),
    )).scalar_one_or_none()
    if pkg is None:
        raise HTTPException(status_code=404, detail={"code": "no_package"})
    return await _cluster_payload_for_sub(
        db, sub=sub, pkg=pkg, offset=offset,
        lang=current_user.language_code or "en",
        farmer_user_id=current_user.id,
    )


async def _cluster_payload_for_sub(
    db: AsyncSession, *,
    sub: Subscription,
    pkg: Package,
    offset: int,
    lang: str,
    farmer_user_id: str,
):
    """Shared cluster-advisory builder.

    Produces the same cluster payload whether called by the farmer's
    own advisory endpoint or the promoter's read-only mirror. Takes
    already-resolved `sub` + `pkg` and the `farmer_user_id` whose data
    to render (always the sub's farmer — not necessarily the caller).

    Auth is the caller's responsibility; this helper only builds the
    payload. See both call sites for the gating logic.
    """
    from app.services.snapshot_render import (
        metadata_from_master_cca, cca_calendar_dates,
    )
    from app.modules.advisory.models import TimelineStatus

    crop_start = (sub.crop_start_date.date()
                  if hasattr(sub.crop_start_date, 'date')
                  else sub.crop_start_date)
    today = date.today()

    # Load all ACTIVE timelines for the package, separate ongoing from fixed.
    tls = (await db.execute(
        select(Timeline).where(
            Timeline.package_id == pkg.id,
            Timeline.status == TimelineStatus.ACTIVE,
        )
    )).scalars().all()

    ONGOING_FROM_TYPES = {"DAYS_AFTER_DETECTION", "DAYS_AFTER_RESPONSE"}
    ongoing_tl_ids: set = set()
    fixed_ranges: list[tuple[str, date, date]] = []
    for tl in tls:
        ft = tl.from_type.value if hasattr(tl.from_type, 'value') else str(tl.from_type)
        if ft in ONGOING_FROM_TYPES:
            ongoing_tl_ids.add(tl.id)
            continue
        meta = metadata_from_master_cca(tl)
        fd, td = cca_calendar_dates(meta, crop_start, today)
        fixed_ranges.append((tl.id, fd, td))

    # Sort by from_date; cluster by transitive overlap (a timeline joins the
    # current cluster if its from_date is STRICTLY BEFORE the cluster's
    # running max to_date).
    # 2026-09-25 — half-open windows: `to_date` is exclusive, so
    # adjacent-touching timelines (TL1's to_date == TL2's from_date)
    # do NOT cluster. Strict `<` is required.
    fixed_ranges.sort(key=lambda x: x[1])
    clusters: list[dict] = []
    for tl_id, fd, td in fixed_ranges:
        if clusters and fd < clusters[-1]['to']:
            clusters[-1]['tl_ids'].add(tl_id)
            if td > clusters[-1]['to']:
                clusters[-1]['to'] = td
        else:
            clusters.append({'tl_ids': {tl_id}, 'from': fd, 'to': td})

    # Load ongoing practices (call today's advisory once, filter to ongoing).
    ongoing_day = await _today_advisory_for_user(
        db, farmer_user_id=farmer_user_id,
        only_subscription_id=sub.id, lang=lang, for_date=today,
    )
    ongoing_timelines_out: list[dict] = []
    if ongoing_day and ongoing_day[0].get('timelines'):
        for tl in ongoing_day[0]['timelines']:
            if tl.get('id') in ongoing_tl_ids:
                ongoing_timelines_out.append(tl)

    def _base_payload() -> dict:
        return {
            "subscription_id": sub.id,
            "client_id": sub.client_id,
            "package_id": sub.package_id,
            "package_name": pkg.name,
            "crop_cosh_id": pkg.crop_cosh_id,
            "crop_start_date": sub.crop_start_date,
            # 2026-09-16 (v1.6 fix): the daily endpoint carries a
            # `day_offset` field that the header card renders as
            # 'Today · Day N'. Cluster response needs it too; without
            # it the card reads 'Day undefined'.
            "day_offset": (today - crop_start).days,
            "reference_number": sub.reference_number,
            "advisory_only_mode": bool(sub.advisory_only_mode),
            "dealer_list_enabled": bool(sub.dealer_list_enabled),
            "in_app_orders_enabled": bool(sub.in_app_orders_enabled) if sub.in_app_orders_enabled is not None else False,
        }

    # 2026-10-05 — Advisory-Only Mode farmers who diagnose a problem
    # get a TriggeredCHAEntry created by /commit-to-advisory, which
    # _today_advisory_for_user surfaces as a `cha-{src}-{tl_id}`
    # timeline. These are triggered_at-anchored (not in `fixed_ranges`,
    # not in any CCA cluster's `tl_ids`) so the cluster response used
    # to drop them silently. Collect today's active CHA TLs once and
    # include them in every return path below.
    cha_tls_active_today: list[dict] = []
    today_data = await _today_advisory_for_user(
        db, farmer_user_id=farmer_user_id,
        only_subscription_id=sub.id, lang=lang, for_date=today,
    )
    if today_data and today_data[0].get('timelines'):
        cha_tls_active_today = [
            tl for tl in today_data[0]['timelines']
            if isinstance(tl.get('id'), str) and tl['id'].startswith('cha-')
        ]

    if not clusters:
        # Degenerate: no fixed-window CCA timelines at all. Any active
        # CHA still gets surfaced so the farmer sees their diagnosed
        # treatment recommendations.
        return {
            **_base_payload(),
            "cluster": None,
            "timelines": cha_tls_active_today,
            "ongoing_timelines": ongoing_timelines_out,
        }

    # Find the cluster containing today. Half-open: today is in a
    # cluster iff c['from'] <= today < c['to'] (matches the per-TL
    # past_window logic exactly, so cluster "current" and TL
    # "past_window" can't disagree).
    current_idx: Optional[int] = None
    for i, c in enumerate(clusters):
        if c['from'] <= today < c['to']:
            current_idx = i
            break
    # 2026-09-27 — when no cluster covers today, distinguish three
    # shapes so the empty-state UX matches farmer intent:
    #   - gap between past and future clusters → show most-recent
    #     past so the farmer sees what they last worked on;
    #   - today is BEFORE every cluster (pre-sowing, no DBS TL) →
    #     empty state, current_idx = -1;
    #   - today is AFTER every cluster (crop cycle concluded) →
    #     empty state, current_idx = len(clusters).
    # Both empty-state sentinels return the empty payload at
    # offset=0; forward/backward nav still reaches the actual
    # clusters.
    if current_idx is None:
        past_indices = [i for i, c in enumerate(clusters) if c['to'] <= today]
        future_indices = [i for i, c in enumerate(clusters) if today < c['from']]
        if past_indices and future_indices:
            current_idx = past_indices[-1]
        elif future_indices and not past_indices:
            current_idx = -1
        elif past_indices and not future_indices:
            current_idx = len(clusters)
        else:
            current_idx = -1

    target_idx = current_idx + offset

    def _empty_cluster_payload(position: str) -> dict:
        return {
            **_base_payload(),
            "cluster": {
                "offset": 0,
                "position": position,
                "day_from": None,
                "day_to": None,
                "date_from": None,
                "date_to": None,
                "has_prev": len(clusters) > 0 and position == "after_end",
                "has_next": len(clusters) > 0 and position == "before_start",
                "index": -1,
                "total": len(clusters),
                "current_index": current_idx,
            },
            # Pre-sowing / post-crop empty state still surfaces active
            # CHA so a diagnosed problem is visible when today falls
            # in a cluster gap.
            "timelines": list(cha_tls_active_today),
            "ongoing_timelines": ongoing_timelines_out,
        }

    if current_idx == -1 and target_idx == -1:
        return _empty_cluster_payload("before_start")
    if current_idx == len(clusters) and target_idx == len(clusters):
        return _empty_cluster_payload("after_end")
    if target_idx < 0 or target_idx >= len(clusters):
        raise HTTPException(
            status_code=404,
            detail={"code": "cluster_out_of_range"},
        )
    target = clusters[target_idx]

    # Aggregate practices for the target cluster by walking each day and
    # merging by practice id. Reuses _today_advisory_for_user so BL-02/03/04,
    # snapshots, ack-marks, and conditional-question flow all behave
    # identically to the daily view.
    merged: dict = {}  # tl_id -> {tl_meta_from_first_hit, practices: {pid: p}}
    day = target['from']
    while day <= target['to']:
        day_data = await _today_advisory_for_user(
            db, farmer_user_id=farmer_user_id,
            only_subscription_id=sub.id, lang=lang, for_date=day,
        )
        if day_data and day_data[0].get('timelines'):
            for tl in day_data[0]['timelines']:
                tl_id = tl.get('id')
                # 2026-10-05 — CHA TLs are triggered_at-anchored, not
                # in `fixed_ranges`, so they're never in `target['tl_ids']`.
                # Pass them through: `_today_advisory_for_user` already
                # pre-filtered them to "active on `day`" so if they
                # come through, they belong in the response.
                is_cha_tl = isinstance(tl_id, str) and tl_id.startswith('cha-')
                if tl_id not in target['tl_ids'] and not is_cha_tl:
                    continue
                bucket = merged.setdefault(tl_id, {**tl, 'practices': {}})
                for p in tl.get('practices', []):
                    # Dedupe by practice id — a practice recurring across
                    # days of the cluster surfaces once. Its occurrence_date
                    # stays first-seen so the farmer knows when it starts.
                    bucket['practices'].setdefault(p['id'], p)
        day += timedelta(days=1)

    # 2026-09-29 — Cluster-level BL-03 dedup pass.
    # The day-by-day walk above calls _today_advisory_for_user
    # per-day, and BL-03 dedup runs inside each call using only the
    # TLs that are "active on that day." When two TLs in the cluster
    # share an identity but never both have today-in-window on the
    # same day (e.g., TL_A covers Days 0-9, TL_B covers Days 5-19 —
    # dedup on Day 0 sees only TL_A; dedup on Day 5 sees both but
    # setdefault has already frozen Day 0's un-suppressed
    # standalone), the standalone A stays in the merged output next
    # to TL_B's AND(A+B). Farmer sees a redundant recommendation.
    # Fix: run one more BL-03 pass on the CLUSTER-aggregated set
    # (each TL's actual full window is used, so all overlapping
    # pairs are considered together). Use `visible_practices` as
    # the survivor set and drop everything else from `merged`.
    # CHA TLs are triggered_at-anchored (not in fixed_ranges); they
    # skip this pass and rely on the per-day dedup that already
    # handles them.
    from app.services.bl03_deduplication import (
        deduplicate_advisory as _cluster_dedup,
        TimelineWindow as _CTLW,
        PracticeStub as _CPStub,
        PracticeElement as _CPEl,
    )
    from app.services.order_bundle import IN_FLIGHT_ITEM_STATUSES as _IF
    from app.modules.orders.models import Order

    cluster_committed_items = (await db.execute(
        select(OrderItem).join(Order, Order.id == OrderItem.order_id).where(
            Order.subscription_id == sub.id,
            OrderItem.status.in_(_IF),
        )
    )).scalars().all()
    cluster_committed_ids = {it.practice_id for it in cluster_committed_items}

    _ranges_by_id = {tid: (fd, td) for tid, fd, td in fixed_ranges}

    def _to_cluster_stub(p: dict) -> _CPStub:
        return _CPStub(
            id=p.get('id'),
            l0_type=p.get('l0_type') or '',
            l1_type=p.get('l1_type'),
            l2_type=p.get('l2_type'),
            display_order=int(p.get('display_order') or 0),
            is_special_input=bool(p.get('is_special_input')),
            relation_id=p.get('relation_id'),
            relation_role=p.get('relation_role'),
            relation_type=p.get('relation_type'),
            frequency_days=p.get('frequency_days'),
            is_brand_locked=bool(p.get('is_brand_locked')),
            elements=[
                _CPEl(
                    element_type=e.get('element_type'),
                    cosh_ref=e.get('cosh_ref'),
                    value=e.get('value'),
                    unit_cosh_id=e.get('unit_cosh_id'),
                )
                for e in (p.get('elements') or [])
            ],
        )

    _cluster_tls_for_dedup: list[_CTLW] = []
    for tl_id, tl_data in merged.items():
        fd_td = _ranges_by_id.get(tl_id)
        if fd_td is None:
            # 2026-10-07 — CHA/QA TLs are not in `fixed_ranges` because
            # they're triggered_at-anchored, not package-attached. The
            # original (2026-09-29) cluster-dedup pass skipped them with
            # the comment "per-day dedup already covered its interactions."
            # That assumption breaks on the boundary day when CCA's
            # half-open window just closed and the CHA is still alive —
            # the per-day call for that day has no CCA governor, so BL-03
            # can't suppress the CHA practice, the CHA TL leaks into
            # `merged` with its (duplicated) practices, and the farmer
            # sees input A recommended twice (once in CCA, once in CHA)
            # across the cluster.
            # Fix: include CHA/QA TLs in the cluster-level pass too,
            # using their OWN window dates from the TL dict (not from
            # fixed_ranges). BL-03 then sees CCA + CHA in the same pass
            # with their full windows and correctly suppresses the
            # overlap. Repro: DE-26-000443 (Beet Root, Leaf Hopper SP
            # recommendation sharing Acephate + Blue sticky traps with
            # the package's Timeline 1).
            from_s = tl_data.get('from_date')
            to_s = tl_data.get('to_date')
            if not from_s or not to_s:
                continue
            try:
                fd = date.fromisoformat(from_s) if isinstance(from_s, str) else from_s
                td = date.fromisoformat(to_s) if isinstance(to_s, str) else to_s
            except ValueError:
                continue
        else:
            fd, td = fd_td
        _cluster_tls_for_dedup.append(_CTLW(
            id=tl_id,
            name=tl_data.get('name') or '',
            from_date=fd,
            to_date=td,
            created_at=fd,  # tie-break; consistent within this call.
            practices=[_to_cluster_stub(p) for p in (tl_data.get('practices') or {}).values()],
            source=tl_data.get('source') or 'CCA',
            lineage_id=tl_data.get('lineage_id'),
        ))

    if _cluster_tls_for_dedup:
        _cluster_dedup_results = _cluster_dedup(
            _cluster_tls_for_dedup,
            committed_practice_ids=cluster_committed_ids,
        )
        for _dr in _cluster_dedup_results:
            _surviving = {p.id for p in _dr.visible_practices}
            _bucket = merged.get(_dr.timeline.id, {}).get('practices')
            if not _bucket:
                continue
            for _pid in list(_bucket.keys()):
                if _pid not in _surviving:
                    _bucket.pop(_pid, None)

    cluster_timelines_out: list[dict] = []
    for t in merged.values():
        practices_list = list(t['practices'].values())
        practices_list.sort(
            key=lambda p: (p.get('occurrence_date') or '', p.get('display_order') or 0),
        )
        cluster_timelines_out.append({**t, 'practices': practices_list})
    # 2026-09-18 bug fix — sort visible timelines by earliest calendar
    # from_date so overlapping timelines within a cluster surface in
    # the sequence the farmer's field intuition expects (earliest
    # starting on top). Prior default was SE-authored display_order,
    # which surfaced a Sep-19-starting timeline above a Sep-18-starting
    # one when both fell inside the same cluster window. `from_date`
    # is an ISO string here; lexicographic sort == calendar sort for
    # YYYY-MM-DD. `id` as deterministic tie-break for reproducibility.
    cluster_timelines_out.sort(
        key=lambda t: (t.get('from_date') or '', t.get('id') or ''),
    )

    return {
        **_base_payload(),
        "cluster": {
            "offset": offset,
            "position": (
                "past" if target_idx < current_idx
                else "future" if target_idx > current_idx
                else "current"
            ),
            "day_from": (target['from'] - crop_start).days,
            "day_to": (target['to'] - crop_start).days,
            "date_from": target['from'].isoformat(),
            "date_to": target['to'].isoformat(),
            "has_prev": target_idx > 0,
            "has_next": target_idx < len(clusters) - 1,
            "index": target_idx,
            "total": len(clusters),
            "current_index": current_idx,
        },
        "timelines": cluster_timelines_out,
        "ongoing_timelines": ongoing_timelines_out,
    }


# ── Practice acknowledgement: "I've done this" tick ───────────────────────────
# Three actions, all upserts on the same composite key.
#   mark   — green tick. Counts off the badge. Reveals "Delete" button.
#   unmark — grey tick again. Re-counts toward badge. Delete button vanishes.
#   hide   — only allowed after mark. Practice disappears from the farmer's
#            UI; the row stays so re-publishes / re-renders don't resurrect
#            it. No undo from the PWA.
class _PracticeAckBody(BaseModel):
    subscription_id: str
    timeline_lineage_id: str
    practice_id: str
    occurrence_date: date
    # v2 Checkbox 3 follow-up (2026-09-22) — brand + photo captured on
    # purchase acks. Ignored by non-purchase actions. Only one of
    # `purchased_brand_cosh_id` (Cosh-catalog pick) or
    # `purchased_brand_text` (Other typing) should be set; the free-
    # text path also writes a MissingBrandReport for SA follow-up.
    purchased_brand_cosh_id: Optional[str] = None
    purchased_brand_text: Optional[str] = None
    purchased_photo_url: Optional[str] = None


async def _upsert_practice_ack(
    db: AsyncSession,
    farmer_user_id: str,
    body: _PracticeAckBody,
    action: str,
):
    from app.modules.advisory.models import PracticeAcknowledgement
    from app.modules.subscriptions.models import Subscription

    # Auth: the subscription must belong to this farmer.
    sub = (await db.execute(
        select(Subscription).where(
            Subscription.id == body.subscription_id,
            Subscription.farmer_user_id == farmer_user_id,
        )
    )).scalar_one_or_none()
    if sub is None:
        raise HTTPException(status_code=404, detail="Subscription not found")

    # Past-window guard (2026-09-27) — mutating acks are rejected once
    # the TL's half-open window has closed. today >= to_date (exclusive)
    # means the last inclusive day has elapsed. `hide` still allowed:
    # that's a UI cleanup gesture on an already-marked practice, not a
    # new purchase claim.
    if action in ("mark", "unmark", "purchase", "unpurchase", "photo"):
        from app.modules.subscriptions.snapshot_models import LockedTimelineSnapshot
        from app.services.snapshot_render import (
            cca_calendar_dates, metadata_from_content,
        )

        meta = None
        snap = (await db.execute(
            select(LockedTimelineSnapshot).where(
                LockedTimelineSnapshot.subscription_id == body.subscription_id,
                LockedTimelineSnapshot.lineage_id == body.timeline_lineage_id,
                LockedTimelineSnapshot.source == "CCA",
            )
        )).scalars().first()
        if snap is not None:
            meta = metadata_from_content(snap.content)
        else:
            tl_row = (await db.execute(
                select(Timeline).where(
                    Timeline.lineage_id == body.timeline_lineage_id,
                )
            )).scalars().first()
            if tl_row is not None:
                meta = metadata_from_content({"timeline": {
                    "from_type": tl_row.from_type,
                    "from_value": int(tl_row.from_value),
                    "to_value": int(tl_row.to_value),
                }})
        if meta is not None and sub.crop_start_date is not None:
            today_d = date.today()
            # 2026-09-28 — normalise crop_start_date to `date` before
            # feeding cca_calendar_dates. Some subs store it as a
            # `datetime`; the helper propagates the input type, and
            # comparing a `date` against a `datetime` further down
            # raises TypeError → 500 on every mutating ack. Cluster
            # endpoint does the same `.date()` conversion.
            crop_start = (
                sub.crop_start_date.date()
                if hasattr(sub.crop_start_date, 'date')
                else sub.crop_start_date
            )
            _, to_d = cca_calendar_dates(meta, crop_start, today_d)
            if today_d >= to_d:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error_code": "past_window_locked",
                        "message": (
                            "This timeline's window has closed. "
                            "Past windows are read-only."
                        ),
                    },
                )

    ack = (await db.execute(
        select(PracticeAcknowledgement).where(
            PracticeAcknowledgement.subscription_id == body.subscription_id,
            PracticeAcknowledgement.timeline_lineage_id == body.timeline_lineage_id,
            PracticeAcknowledgement.practice_id == body.practice_id,
            PracticeAcknowledgement.occurrence_date == body.occurrence_date,
        )
    )).scalar_one_or_none()

    # 2026-11-26 — Resolve practice_lineage_id so the ack survives a
    # package-version swap (incident SM-26-000004). Writes on both the
    # create AND update branches below so acks born before the lineage
    # column existed get stamped on next touch too. Falls back to NULL
    # (and the read-side fallback) if the practice row has somehow been
    # deleted between PWA tap and backend arrival.
    practice_lineage_id = (await db.execute(
        select(Practice.lineage_id).where(Practice.id == body.practice_id)
    )).scalar_one_or_none()

    now = datetime.now(timezone.utc)
    if ack is None:
        ack = PracticeAcknowledgement(
            farmer_user_id=farmer_user_id,
            subscription_id=body.subscription_id,
            timeline_lineage_id=body.timeline_lineage_id,
            practice_id=body.practice_id,
            practice_lineage_id=practice_lineage_id,
            occurrence_date=body.occurrence_date,
        )
        db.add(ack)
    elif practice_lineage_id and not ack.practice_lineage_id:
        ack.practice_lineage_id = practice_lineage_id

    if action == "mark":
        ack.marked_at = now
        ack.hidden_at = None
    elif action == "unmark":
        ack.marked_at = None
        ack.hidden_at = None
    elif action == "hide":
        # User decision (2026-06-19): hide is only allowed after mark.
        # If the farmer somehow hits this without marking first (stale
        # PWA), reject so the state machine stays clean.
        if ack.marked_at is None:
            raise HTTPException(
                status_code=400,
                detail="Cannot hide a practice that hasn't been marked done",
            )
        ack.hidden_at = now
    # 2026-09-17 (v1.8) — Advisory-Only two-stage ack.
    elif action == "purchase":
        ack.purchased_at = now
        # v2 Checkbox 3 follow-up (2026-09-22) — capture the brand
        # (and optional photo) the farmer actually bought. Only one
        # of cosh_id / text should be set; endpoint enforces this.
        ack.purchased_brand_cosh_id = body.purchased_brand_cosh_id
        ack.purchased_brand_text = body.purchased_brand_text
        # 2026-09-25: photo capture moved OUT of the Brands screen
        # and into the practice-card inline affordance (unified with
        # the auto-lock case for consistency). This action now
        # preserves an existing purchased_photo_url when the body
        # doesn't include one — so a brand-only edit from the Brands
        # screen doesn't clobber a photo captured inline. Explicit
        # unpurchase still clears the photo (below); that path is
        # the "start over" gesture.
        if body.purchased_photo_url is not None:
            ack.purchased_photo_url = body.purchased_photo_url
    elif action == "unpurchase":
        ack.purchased_at = None
        # Un-marking purchase also un-marks done — you can't be "done"
        # with an input you no longer say you bought. Keeps the state
        # machine coherent.
        ack.marked_at = None
        # v2 (2026-09-22) — clear the captured brand + photo so a fresh
        # purchase re-opens the picker (matches the farmer's mental
        # model: un-tick = start over on this practice).
        ack.purchased_brand_cosh_id = None
        ack.purchased_brand_text = None
        ack.purchased_photo_url = None
    elif action == "photo":
        # 2026-09-25: photo-only update for the auto-lock case
        # (purchase_locked_by_order = true — practice was received
        # via an in-app order). The Brands screen is disabled in
        # this case (brand is truth-of-record from the dealer's
        # AVAILABLE pick), but the farmer may still want to attach
        # a verification photo of the received product. Sets ONLY
        # purchased_photo_url — doesn't touch purchased_at, marked_
        # at, or the brand fields. Null clears the existing photo.
        ack.purchased_photo_url = body.purchased_photo_url
    else:
        raise HTTPException(status_code=400, detail=f"Unknown action: {action}")

    # 2026-11-25 — AOM content-versioning: purchase/unpurchase drive
    # PURCHASE_ACK snapshot lifecycle. The snapshot freezes the practice
    # content the farmer committed to; force-push by CM/CA never
    # overwrites PURCHASE_ACK snapshots (farmer financial commitment is
    # sacrosanct). Un-purchase deletes the snapshot — farmer falls back
    # to the live Timeline (or to a VIEWED snapshot if today ∈ window).
    # Gated on Pure-AOM only (advisory_only_mode=True AND NOT in_app_
    # orders_enabled); Regular + Hybrid modes have their own
    # PURCHASE_ORDER path via the order-create flow.
    if action in ("purchase", "unpurchase") and bool(getattr(sub, "advisory_only_mode", False)) and not bool(getattr(sub, "in_app_orders_enabled", False)):
        try:
            from app.modules.subscriptions.snapshot_models import (
                LockedTimelineSnapshot as _LTS,
            )
            from sqlalchemy import delete as _sa_delete

            if action == "purchase":
                # Resolve the ACTIVE Timeline for this lineage under
                # the farmer's package so take_snapshot serialises the
                # content the farmer actually sees. take_snapshot is
                # a no-op if a snapshot already exists for this
                # (sub, lineage, CCA) key.
                tl_row = (await db.execute(
                    select(Timeline).where(
                        Timeline.package_id == sub.package_id,
                        Timeline.lineage_id == body.timeline_lineage_id,
                    ).limit(1)
                )).scalars().first()
                if tl_row is not None:
                    from app.services.snapshot import take_snapshot as _take
                    await _take(
                        db, body.subscription_id, tl_row.id,
                        "PURCHASE_ACK", source="CCA",
                    )
            else:  # unpurchase
                await db.execute(
                    _sa_delete(_LTS).where(
                        _LTS.subscription_id == body.subscription_id,
                        _LTS.lineage_id == body.timeline_lineage_id,
                        _LTS.source == "CCA",
                        _LTS.lock_trigger == "PURCHASE_ACK",
                    )
                )
        except Exception as _e:
            import logging as _logging
            _logging.getLogger(__name__).warning(
                f"PURCHASE_ACK snapshot {action} failed for sub "
                f"{body.subscription_id} lineage {body.timeline_lineage_id}: {_e}"
            )

    await db.commit()
    return {
        "subscription_id": ack.subscription_id,
        "timeline_lineage_id": ack.timeline_lineage_id,
        "practice_id": ack.practice_id,
        "occurrence_date": ack.occurrence_date.isoformat(),
        "ack_status": (
            "HIDDEN" if ack.hidden_at else "MARKED" if ack.marked_at else "ACTIVE"
        ),
        "purchased_at": ack.purchased_at.isoformat() if ack.purchased_at else None,
    }


@router.post("/farmer/practice-ack/mark")
async def mark_practice(
    body: _PracticeAckBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await _upsert_practice_ack(db, current_user.id, body, "mark")


@router.post("/farmer/practice-ack/unmark")
async def unmark_practice(
    body: _PracticeAckBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await _upsert_practice_ack(db, current_user.id, body, "unmark")


@router.post("/farmer/practice-ack/hide")
async def hide_practice(
    body: _PracticeAckBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await _upsert_practice_ack(db, current_user.id, body, "hide")


@router.post("/farmer/practice-ack/purchase")
async def purchase_practice(
    body: _PracticeAckBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Advisory-Only Mode (v1.8) — farmer marks 'I've purchased this'
    for an INPUT practice. Ungated by date (farmer can pre-buy for a
    future recommendation).

    v1.13 (2026-09-18) — vanish-on-ack. After the purchase is
    recorded, calls `clear_input_alerts_if_no_due_remaining` (which
    branches on advisory_only_mode and consults purchased_at as the
    "already handled" signal for advisory-only subs). Mirrors the
    order-create → alert-clear path in Regular Mode. Best-effort — a
    failure to clear the alert must never roll back the ack.

    v2 Checkbox 3 follow-up (2026-09-22) — brand + optional photo
    captured on purchase. Enforces one-of (cosh_id / text) so the
    payload has a single source of truth. Free-text 'Other' path
    also writes a MissingBrandReport (source=FARMER) so SA can close
    the catalog gap.
    """
    # Invariant: exactly zero-or-one of the two brand fields.
    if body.purchased_brand_cosh_id and body.purchased_brand_text:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "brand_ambiguous",
                "message": (
                    "Pick either a catalog brand OR type an Other brand — "
                    "not both."
                ),
            },
        )
    result = await _upsert_practice_ack(db, current_user.id, body, "purchase")

    # Free-text brand path → open a MissingBrandReport so SA can add
    # the brand to Cosh (or link it to an existing catalog row). Same
    # table used by the dealer-side brand-form flow (2026-07-04);
    # source='FARMER' distinguishes the origin.
    if body.purchased_brand_text and (body.purchased_brand_text or "").strip():
        try:
            from app.modules.orders.models import MissingBrandReport
            report = MissingBrandReport(
                dealer_user_id=current_user.id,
                brand_name_reported=body.purchased_brand_text.strip(),
                photos=[body.purchased_photo_url] if body.purchased_photo_url else [],
                source="FARMER",
            )
            db.add(report)
            await db.commit()
        except Exception as _e:
            import logging as _logging
            _logging.getLogger(__name__).warning(
                f"MissingBrandReport (farmer) write failed: {_e}"
            )

    try:
        from app.tasks.alerts import clear_input_alerts_if_no_due_remaining
        cleared = await clear_input_alerts_if_no_due_remaining(db, body.subscription_id)
        if cleared:
            await db.commit()
    except Exception as _e:
        import logging as _logging
        _logging.getLogger(__name__).warning(
            f"Vanish-on-ack failed for sub {body.subscription_id}: {_e}"
        )
    return result


@router.post("/farmer/practice-ack/unpurchase")
async def unpurchase_practice(
    body: _PracticeAckBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Advisory-Only Mode (v1.8) — farmer un-marks purchase. Also
    un-marks 'done' since you can't have applied what you haven't
    bought.

    v2 (2026-09-22 Checkbox 3) — if the practice has an APPROVED
    OrderItem on a received PackingList (`farmer_received_at` set),
    refuse the unpurchase. Once the input is physically in the
    farmer's hands via the in-app order flow, the "I've purchased
    this" state is a hard truth — cannot be flipped off. The PWA
    disables the checkbox for these practices, so this backend
    guard is defence-in-depth for stale clients / direct API
    calls.
    """
    # Check if the practice is locked by a received in-app order
    # before letting the ack change.
    from app.modules.orders.models import Order, OrderItem, PackingList
    from sqlalchemy import and_ as sa_and, func as sa_func
    received_row = (await db.execute(
        select(OrderItem.id)
        .join(Order, Order.id == OrderItem.order_id)
        .outerjoin(
            PackingList,
            sa_and(
                PackingList.order_id == Order.id,
                sa_func.coalesce(PackingList.approval_round, 1)
                    == sa_func.coalesce(OrderItem.approval_round, 1),
            ),
        )
        .where(
            Order.subscription_id == body.subscription_id,
            OrderItem.practice_id == body.practice_id,
            OrderItem.status == "APPROVED",
            PackingList.farmer_received_at.is_not(None),
        )
    )).first()
    if received_row is not None:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "unpurchase_locked_by_order",
                "message": (
                    "This input was received via an in-app order and "
                    "cannot be marked un-purchased."
                ),
            },
        )
    result = await _upsert_practice_ack(db, current_user.id, body, "unpurchase")

    # 2026-11-26 — Mirror of purchase_practice's vanish-on-ack. If
    # this unpurchase leaves at least one INPUT practice outstanding,
    # flip today's READ INPUT alerts back to SENT so the promoter
    # sees the alert again on their incoming-alerts feed. Without
    # this the promoter would stay blind until the next daily beat.
    # Best-effort — a revive failure must never roll back the ack.
    try:
        from app.tasks.alerts import revive_input_alerts_if_now_due
        revived = await revive_input_alerts_if_now_due(db, body.subscription_id)
        if revived:
            await db.commit()
    except Exception as _e:
        import logging as _logging
        _logging.getLogger(__name__).warning(
            f"Revive-on-unpurchase failed for sub {body.subscription_id}: {_e}"
        )
    return result


@router.post("/farmer/practice-ack/photo")
async def photo_practice(
    body: _PracticeAckBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """2026-09-25: attach (or clear) a photo on a practice ack without
    changing any other state.

    Used when the practice was auto-locked by an in-app order receipt
    (`purchase_locked_by_order = true`) — the Brands screen is
    disabled in that case since the brand is truth-of-record from
    the dealer, but the farmer may still want to attach a verification
    photo of the received product. Pass `purchased_photo_url = null`
    to clear an existing photo.
    """
    return await _upsert_practice_ack(db, current_user.id, body, "photo")


# ── Dashboard attention counts ────────────────────────────────────────────────
@router.get("/farmer/dashboard/attention")
async def get_dashboard_attention(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Aggregate "things needing the farmer's action" across every
    active subscription. Feeds three dashboards: Crop (single-sub
    drill), Company (per-client_id rollup), Farmer Main (grand total).

    Counts by bucket:
      - advisory_unmarked: practices visible today that aren't marked
        and aren't hidden (the unified advisory signal — replaces
        new/viewed/acted-on tracking via the ack table).
      - orders_awaiting_approval: OrderItem.status = SENT_FOR_APPROVAL.
      - orders_returned: OrderItem.status = NOT_AVAILABLE (farmer
        must reroute) — only on direct-to-dealer orders (facilitator-
        held NOT_AVAILABLE belongs to the facilitator's queue).
      - orders_pickup_ready: PackingList.shared, not yet received.
      - seeds_*: equivalents on SeedOrderFull (SENT_FOR_APPROVAL,
        NOT_AVAILABLE, READY_FOR_PICKUP).
      - queries_responded: Query.status = RESPONDED. Persists while
        status is RESPONDED — no viewed_at on Query yet.

    Subscription payment-pending (WAITLISTED tile flow on /home) is
    handled by its own first-class surface on the Main dashboard;
    intentionally not counted in this aggregator.

    Hero-strip + per-tile badge sources. PWA computes its own total
    (sum of buckets) so we don't impose a tile model from here.
    """
    from app.modules.advisory.models import Practice
    from app.modules.farmpundit.models import Query as PunditQuery, QueryStatus
    from app.modules.orders.models import (
        Order, OrderItem, OrderItemStatus, OrderStatus, PackingList,
    )
    from app.modules.seed_mgmt.models import SeedOrderFull, SeedOrderStatus
    from app.modules.subscriptions.models import Subscription, SubscriptionStatus

    # Items on terminal-status orders are un-actionable and would
    # inflate the farmer's attention badge if counted.
    # 2026-08-11 (v1): added COMPLETED here to stop a completed order's
    # NOT_AVAILABLE items from inflating orders_returned. But COMPLETED
    # only means "approval work done" — the farmer may still need to
    # pick items up. Excluding COMPLETED entirely also drops legitimate
    # orders_pickup_ready counts, and the Manage-tab Pickup pill (which
    # shares this filter shape) started to miss pickup-pending items.
    # (v2): keep only truly-dead statuses here; per-count gates below
    # skip the returned/awaiting counters for COMPLETED so its NA items
    # don't leak into the badge, while pickup_ready still counts.
    # REJECTED/REROUTED live on OrderItemStatus, not OrderStatus, so
    # they don't belong here (referencing them AttributeError'd the
    # whole /farmer/dashboard/attention endpoint into a 500).
    _TERMINAL_ORDER_STATUSES = {
        OrderStatus.CANCELLED,
        OrderStatus.EXPIRED,
    }
    from datetime import date as _date_cls

    subs = (await db.execute(
        select(Subscription).where(
            Subscription.farmer_user_id == current_user.id,
            Subscription.status == SubscriptionStatus.ACTIVE,
        )
    )).scalars().all()

    today_date = _date_cls.today()

    # 2026-06-20 — RESPONDED-and-unviewed queries per sub. viewed_at
    # gets stamped on the per-sub /farmer/queries fetch (the natural
    # "I'm reading" moment), so the badge clears as soon as the farmer
    # opens the queries page. Without this filter the badge persisted
    # forever — the user noted "it loses its charm otherwise."
    sub_ids = [s.id for s in subs]
    responded_by_sub: dict[str, int] = {}
    if sub_ids:
        from sqlalchemy import func as sa_func
        rows = (await db.execute(
            select(PunditQuery.subscription_id, sa_func.count())
            .where(
                PunditQuery.subscription_id.in_(sub_ids),
                PunditQuery.status == QueryStatus.RESPONDED.value,
                PunditQuery.viewed_at.is_(None),
            )
            .group_by(PunditQuery.subscription_id)
        )).all()
        for sid, n in rows:
            responded_by_sub[sid] = n

    by_sub: dict[str, dict] = {}
    by_company: dict[str, dict] = {}

    # Pre-compute advisory_unmarked by running the today-advisory and
    # counting ACTIVE-state practices. Re-using the existing kernel
    # keeps the badge math identical to what the farmer sees.
    advisory = await _today_advisory_for_user(
        db, farmer_user_id=current_user.id, only_subscription_id=None,
        lang=current_user.language_code or "en",
    )
    advisory_by_sub: dict[str, int] = {}
    # 2026-06-20 — Per-sub urgency tier derived from the timelines
    # the farmer is actually seeing today.
    #   RED    — at least one timeline with ≥1 ACTIVE practice ends
    #            today (today is the LAST INCLUSIVE day of the window).
    #   YELLOW — penultimate day.
    #   null   — neither.
    # 2026-09-25 — half-open windows: `to_date` is the FIRST day PAST
    # the window (exclusive). Last inclusive day = to_date - 1. So
    # RED fires when `tl_to == today + 1` (today is last-inclusive),
    # YELLOW when `tl_to == today + 2` (today is penultimate).
    day_after_today = today_date + timedelta(days=1)
    day_after_tomorrow = today_date + timedelta(days=2)
    urgency_by_sub: dict[str, str] = {}
    for day in advisory:
        sub_id = day.get("subscription_id")
        if not sub_id:
            continue
        count = 0
        has_red = False
        has_yellow = False
        for tl in day.get("timelines") or []:
            tl_practices = tl.get("practices") or []
            tl_has_active = False
            # 2026-06-26 — OR groups collapse to ONE card on the
            # farmer's advisory page (OR is a dealer-side substitution
            # path, not a farming choice), so the attention count must
            # treat the whole OR group as a single action item. AND
            # groups stay per-practice — the farmer has N items to
            # receive / use even when they show under one "Apply
            # together" card. Standalones unchanged.
            or_groups_active: set[str] = set()
            for p in tl_practices:
                # 2026-06-20 — Count every unmarked + non-hidden practice
                # visible today, INCLUDING INPUTs that haven't been
                # purchased yet. Per user direction (2026-06-20): the
                # not-yet-purchased input is the most important nudge
                # for the company — losing it would hide the most
                # commercially-relevant signal. Tick still only appears
                # post-purchase on the advisory card; pre-purchase
                # inputs count toward the badge but can only be cleared
                # by ordering + completing the purchase flow.
                if p.get("ack_status") != "ACTIVE":
                    continue
                tl_has_active = True
                rel_id = p.get("relation_id")
                rel_type = p.get("relation_type")
                if rel_id and rel_type == "OR":
                    # Dedup: each OR relation contributes 1, regardless
                    # of how many siblings are still ACTIVE.
                    if rel_id in or_groups_active:
                        continue
                    or_groups_active.add(rel_id)
                count += 1
            if not tl_has_active:
                continue
            tl_to_str = tl.get("to_date")
            if not tl_to_str:
                continue
            try:
                tl_to = date.fromisoformat(tl_to_str)
            except (TypeError, ValueError):
                continue
            if tl_to == day_after_today:
                has_red = True
            elif tl_to == day_after_tomorrow:
                has_yellow = True
        advisory_by_sub[sub_id] = count
        if has_red:
            urgency_by_sub[sub_id] = "RED"
        elif has_yellow:
            urgency_by_sub[sub_id] = "YELLOW"

    for sub in subs:
        bucket = {
            "subscription_id": sub.id,
            "client_id": sub.client_id,
            "advisory_unmarked": advisory_by_sub.get(sub.id, 0),
            "orders_awaiting_approval": 0,
            "orders_returned": 0,
            "orders_pickup_ready": 0,
            "seeds_awaiting_approval": 0,
            "seeds_returned": 0,
            "seeds_pickup_ready": 0,
            # 2026-06-20 — RESPONDED-only count per user direction.
            "queries_responded": responded_by_sub.get(sub.id, 0),
            # 2026-06-20 — Time-sensitive urgency tier for the badge.
            # RED  = last day to act (timeline.to_date == today).
            # YELLOW = penultimate day (timeline.to_date == today + 1).
            # null = no urgency. Sourced from advisory windows for now;
            # extending to orders/seeds expiry would happen here too.
            "urgency": urgency_by_sub.get(sub.id),
        }

        order_rows = (await db.execute(
            select(Order).where(
                Order.subscription_id == sub.id,
                Order.farmer_user_id == current_user.id,
                Order.status.notin_(_TERMINAL_ORDER_STATUSES),
            )
        )).scalars().all()
        for o in order_rows:
            # 2026-08-11 — Cancel-migrate DRAFT (Model B). The DRAFT
            # itself is the returned batch — count it as one attention
            # item regardless of how many child OrderItems it holds
            # (whole-batch action: forward or discard).
            if (
                o.status == OrderStatus.DRAFT
                and getattr(o, "is_returned_to_farmer", False)
            ):
                bucket["orders_returned"] += 1
                continue
            items = (await db.execute(
                select(OrderItem).where(
                    OrderItem.order_id == o.id,
                    OrderItem.archived_at.is_(None),
                )
            )).scalars().all()
            # 2026-08-11 — Approval + returned counters skip COMPLETED
            # orders: approval work is done and any leftover NA items
            # are historical (frontend Returned pill also excludes
            # COMPLETED). Pickup counter below still runs — a completed
            # order can still be pickup-pending until packing_received.
            if o.status != OrderStatus.COMPLETED:
                bucket["orders_awaiting_approval"] += sum(
                    1 for i in items if i.status == OrderItemStatus.SENT_FOR_APPROVAL
                )
            # 2026-08-13 — U-turn: orders_returned counts only when the
            # order is quiescent (no PENDING / AVAILABLE / POSTPONED /
            # SFA items still open with the dealer). Otherwise the N/A
            # items are held in the wrapper and shouldn't show as
            # attention for the farmer. Mirrors the Returned-pill gate
            # on the frontend.
            active_with_dealer = sum(
                1 for i in items if i.status in (
                    OrderItemStatus.PENDING,
                    OrderItemStatus.AVAILABLE,
                    OrderItemStatus.POSTPONED,
                    OrderItemStatus.SENT_FOR_APPROVAL,
                )
            )
            # Returned items only belong to the farmer when the order
            # is direct-to-dealer; facilitator-held NOT_AVAILABLE is
            # the facilitator's queue.
            if not o.facilitator_user_id and active_with_dealer == 0:
                bucket["orders_returned"] += sum(
                    1 for i in items if i.status in (
                        OrderItemStatus.NOT_AVAILABLE,
                        OrderItemStatus.REJECTED,
                    )
                )
            # 2026-08-17 (per-batch rework): multiple PL rows per order.
            # Pickup ready = ANY batch has a shared PL that isn't
            # received yet AND that batch has APPROVED + Final Confirmed
            # items. Count of one per order (existence check, not sum).
            pl_rows = (await db.execute(
                select(PackingList).where(PackingList.order_id == o.id)
            )).scalars().all()
            approved_final_rounds = {
                (i.approval_round or 1) for i in items
                if i.status == OrderItemStatus.APPROVED and i.final_confirmed_at is not None
            }
            any_batch_ready = any(
                pl.first_shared_at is not None
                and pl.farmer_received_at is None
                and pl.dealer_removed_at is None
                and (pl.approval_round or 1) in approved_final_rounds
                for pl in pl_rows
            )
            if any_batch_ready:
                bucket["orders_pickup_ready"] += 1

        # Seed orders' attention items.
        seed_rows = (await db.execute(
            select(SeedOrderFull).where(
                SeedOrderFull.subscription_id == sub.id,
                SeedOrderFull.farmer_user_id == current_user.id,
            )
        )).scalars().all()
        for so in seed_rows:
            if so.status == SeedOrderStatus.SENT_FOR_APPROVAL.value:
                bucket["seeds_awaiting_approval"] += 1
            elif so.status == SeedOrderStatus.NOT_AVAILABLE.value:
                bucket["seeds_returned"] += 1
            elif so.status == SeedOrderStatus.READY_FOR_PICKUP.value:
                bucket["seeds_pickup_ready"] += 1
            elif (
                so.status == SeedOrderStatus.DRAFT.value
                and getattr(so, "is_returned_to_farmer", False)
            ):
                # 2026-08-11 — Cancel-migrate seed DRAFT (Model B).
                bucket["seeds_returned"] += 1

        bucket["total"] = (
            bucket["advisory_unmarked"]
            + bucket["orders_awaiting_approval"]
            + bucket["orders_returned"]
            + bucket["orders_pickup_ready"]
            + bucket["seeds_awaiting_approval"]
            + bucket["seeds_returned"]
            + bucket["seeds_pickup_ready"]
            + bucket["queries_responded"]
        )
        by_sub[sub.id] = bucket
        cid = sub.client_id
        co = by_company.setdefault(cid, {
            "client_id": cid, "total": 0, "subscription_ids": [],
            "urgency": None,
        })
        co["total"] += bucket["total"]
        co["subscription_ids"].append(sub.id)
        # 2026-06-20 — Bubble highest urgency from subs up to company.
        # RED > YELLOW > null. Sticky in that order.
        sub_urgency = bucket["urgency"]
        if sub_urgency == "RED":
            co["urgency"] = "RED"
        elif sub_urgency == "YELLOW" and co["urgency"] != "RED":
            co["urgency"] = "YELLOW"

    grand_total = sum(b["total"] for b in by_sub.values())
    return {
        "by_subscription": by_sub,
        "by_company": list(by_company.values()),
        "grand_total": grand_total,
    }


async def _l2_name_loc_map(db: AsyncSession, lang: str) -> dict[str, str]:
    """Returns `{L2_enum: localised_name}` for every L2 we have a Cosh
    UUID mapping for. Reads `cosh_core_items.translations` once per
    request and picks the user's locale via `pick_translation`.
    Missing translations fall through silently so the PWA can humanize
    the enum as a last resort.
    """
    from app.modules.sync.models import CoshCoreItem
    from app.services.cosh_constants import PYTHON_L2_TO_COSH_UUID
    cosh_ids = list(PYTHON_L2_TO_COSH_UUID.values())
    if not cosh_ids:
        return {}
    rows = (await db.execute(
        select(CoshCoreItem.cosh_id, CoshCoreItem.translations)
        .where(CoshCoreItem.cosh_id.in_(cosh_ids))
    )).all()
    rev = {v: k for k, v in PYTHON_L2_TO_COSH_UUID.items()}
    out: dict[str, str] = {}
    for cid, tr in rows:
        if not isinstance(tr, dict):
            continue
        enum = rev.get(cid)
        if enum is None:
            continue
        name = pick_translation(tr, lang, "")
        if name:
            out[enum] = name
    return out


async def _today_advisory_for_user(
    db: AsyncSession,
    *,
    farmer_user_id: str,
    only_subscription_id: Optional[str] = None,
    lang: str = "en",
    for_date: Optional[date] = None,
):
    """Shared kernel for the today-advisory view.

    Extracted (F-P View Packages, 2026-05-29) so the F-P read-only
    viewer can render the same BL-02/03/04 + snapshot machinery for
    one assigned subscription without duplicating the 400-line body.
    When `only_subscription_id` is set, the query narrows to that
    single sub (still gated on farmer_user_id + ACTIVE + crop_start)
    and the result is the one-element list — caller is expected to
    pick out [0] and handle the empty case.

    `for_date` (Advisory-Only Mode, 2026-09-16): renders the view AS
    IF the given date were today. Enables the date picker on the
    advisory screen so farmers on advisory-only subs can look ahead
    (plan input purchases) or back. Defaults to date.today() —
    traditional behaviour unchanged.
    """
    l2_name_loc = await _l2_name_loc_map(db, lang)
    today = for_date if for_date is not None else date.today()

    # All ACTIVE subscriptions with a crop_start_date — narrowed if
    # the caller asked for one specific assignment.
    q = select(Subscription).where(
        Subscription.farmer_user_id == farmer_user_id,
        Subscription.status == SubscriptionStatus.ACTIVE,
        Subscription.crop_start_date != None,  # noqa: E711
    )
    if only_subscription_id is not None:
        q = q.where(Subscription.id == only_subscription_id)
    subs_result = await db.execute(q)
    subs = subs_result.scalars().all()
    if not subs:
        return []

    out = []
    for sub in subs:
        # Get the active package
        pkg_result = await db.execute(
            select(Package).where(Package.id == sub.package_id, Package.status == "ACTIVE")
        )
        pkg = pkg_result.scalar_one_or_none()
        if not pkg:
            continue

        crop_start = sub.crop_start_date.date() if hasattr(sub.crop_start_date, 'date') else sub.crop_start_date
        day_offset = (today - crop_start).days  # positive = days after sowing

        # Perennial gates (rules confirmed 2026-06-18):
        #   (1) 365-day window from crop_start drives the package
        #       duration. Perennial packages have duration_days forced
        #       to 365 by the CCA author flow; this gate makes the
        #       advisory honor the same lifespan at read time.
        #   (2) No advisory pre-start. CALENDAR timelines never fire
        #       before crop_start_date even when today's day-of-year
        #       happens to fall inside one of their authored windows.
        # Annual packages keep their existing DBS/DAS behaviour (DBS
        # practices DO show pre-start by design — seed treatment etc.).
        from datetime import timedelta as _td
        pkg_type_str = pkg.package_type.value if hasattr(pkg.package_type, "value") else str(pkg.package_type)
        perennial_out_of_window = False
        if pkg_type_str == "PERENNIAL":
            perennial_end = crop_start + _td(days=365)
            if today < crop_start or today > perennial_end:
                perennial_out_of_window = True

        # Load all timelines for this package
        if perennial_out_of_window:
            timelines: list = []
        else:
            tl_result = await db.execute(
                select(Timeline).where(Timeline.package_id == pkg.id).order_by(Timeline.display_order)
            )
            timelines = tl_result.scalars().all()

        # ── Phase 3: load existing snapshots for this subscription ────────────
        # If a snapshot exists for a timeline, its frozen window drives BL-04
        # (Rule 3) and its frozen content drives rendering (Rules 1 & 2).
        from app.modules.subscriptions.snapshot_models import LockedTimelineSnapshot
        from app.services.snapshot_render import (
            cca_calendar_dates, cca_window_active,
            cha_calendar_dates,
            metadata_from_content, metadata_from_master_cca,
            render_cca_from_content, render_cha_from_content,
            resolve_cca_content, resolve_cha_content,
        )

        existing_cca_snaps = (await db.execute(
            select(LockedTimelineSnapshot).where(
                LockedTimelineSnapshot.subscription_id == sub.id,
                LockedTimelineSnapshot.source == "CCA",
            )
        )).scalars().all()

        # 2026-06-19 — Per-occurrence practice acks for this sub.
        # Key shape: (timeline_lineage_id, practice_id, occurrence_date).
        # Filter out hidden practices later; surface marked state on the
        # rest so the PWA can render the green tick.
        from app.modules.advisory.models import PracticeAcknowledgement
        ack_rows = (await db.execute(
            select(PracticeAcknowledgement).where(
                PracticeAcknowledgement.subscription_id == sub.id,
            )
        )).scalars().all()
        ack_by_key: dict[tuple[str, str, date], PracticeAcknowledgement] = {
            (a.timeline_lineage_id, a.practice_id, a.occurrence_date): a
            for a in ack_rows
        }
        # 2026-06-19 — Key by lineage_id, not timeline_id. After a
        # publish, the sub's package has new Timeline rows with new
        # ids but the SAME lineage_id as their pre-publish ancestors.
        # Looking up by lineage_id finds the snapshot stored from the
        # ancestor view (BL-13 step 4: locked timelines stay frozen
        # across publishes).
        cca_snap_by_lineage: dict = {s.lineage_id: s for s in existing_cca_snaps}

        active_timelines = []
        for tl in timelines:
            existing_snap = cca_snap_by_lineage.get(tl.lineage_id)
            meta = (
                metadata_from_content(existing_snap.content)
                if existing_snap is not None
                else metadata_from_master_cca(tl)
            )
            # 2026-06-03 — pass today_date so CALENDAR (Perennial)
            # timelines can compute day-of-year. Without it CALENDAR
            # silently returned False and perennial farmers saw
            # nothing on /farmer/advisory/today regardless of which
            # day-of-year their authored window covers.
            if cca_window_active(meta, day_offset, today_date=today):
                active_timelines.append((tl, day_offset, meta))

        from app.services.bl03_deduplication import (
            deduplicate_advisory, TimelineWindow as TLWindow,
            PracticeStub as PStub, PracticeElement as PEl,
        )
        from app.modules.orders.models import Order, OrderItem
        from datetime import timedelta

        # NOTE: do NOT early-return when active_timelines is empty — a farmer
        # may still have an ACTIVE TriggeredCHAEntry (diagnosis-driven
        # advisory) whose window includes today even when no CCA timeline is
        # in window right now. The downstream loops below all handle empty
        # CCA correctly (no-op iteration), and the CHA branches will still
        # populate tl_windows.

        # ── Load effective conditional answers for this subscription ──────────
        # 2026-08-22 — question stickiness: once the farmer answers YES/NO
        # the answer stands for the rest of the timeline's lifecycle. Only
        # BLANK re-prompts each day. See services/conditional_answers.py.
        from app.services.conditional_answers import resolve_effective_answers
        today_answers: dict[str, str] = await resolve_effective_answers(
            db, sub.id, today,
        )

        # ── Build CCA timeline stubs from snapshot content (Rules 1-3) ──────
        tl_windows: list[TLWindow] = []
        tl_date_map: dict = {}   # id → (from_date, to_date, day_num)
        pending_questions_by_tl: dict = {}   # tl.id → {question info}
        blank_paths_by_tl: dict = {}         # tl.id → list of {question_id, question_text, farmer_answer}

        for tl, day_num, meta in active_timelines:
            # Snapshot is the source of truth for content. If missing,
            # resolve_cca_content takes one synchronously (lock-on-view) so
            # downstream rendering always reads frozen data.
            content, _locked, force_pushed_at = await resolve_cca_content(db, sub.id, tl.id)
            rendered = render_cca_from_content(content, today_answers)

            if rendered.pending_question:
                pending_questions_by_tl[tl.id] = rendered.pending_question
            if rendered.blank_paths:
                blank_paths_by_tl[tl.id] = rendered.blank_paths

            from_d, to_d = cca_calendar_dates(meta, crop_start, today)

            tl_window = TLWindow(
                id=tl.id,
                name=(content.get("timeline") or {}).get("name") or tl.name,
                from_date=from_d, to_date=to_d,
                created_at=tl.created_at.date() if hasattr(tl.created_at, 'date') else today,
                practices=rendered.practice_stubs, source="CCA",
                lineage_id=tl.lineage_id,
                force_pushed_at=force_pushed_at,
            )
            tl_windows.append(tl_window)
            tl_date_map[tl.id] = (from_d, to_d, day_num)

        # ── Load triggered CHA timelines (from diagnosis or FarmPundit queries) ─
        # Perennial out-of-window subs surface NO advisory at all —
        # CHA recommendations are gated on the same window as CCA.
        if perennial_out_of_window:
            cha_entries: list = []
        else:
            cha_entries = (await db.execute(
                select(TriggeredCHAEntry).where(
                    TriggeredCHAEntry.subscription_id == sub.id,
                    TriggeredCHAEntry.status == "ACTIVE",
                )
            )).scalars().all()

        # 2026-10-06 — Dedupe CHA entries by (recommendation_type,
        # recommendation_id) BEFORE the TLWindow loop. A farmer who
        # re-diagnoses the same problem creates a second
        # TriggeredCHAEntry pointing to the same recommendation; both
        # would emit TLWindows with identical ids (cha-{src}-{tl.id}
        # is derived from the Timeline, not the entry). BL-03 dedup
        # then (a) suppresses the "later" practice as a duplicate
        # of the "earlier" one, (b) finds the later TL has zero
        # visible practices + a single-governor suppression →
        # `absorbed_into` the earlier TL. But because both TLs
        # share the same id, `absorbed_skip.add(absorbed_id)` adds
        # the common id — and the response filter at line 7471
        # (`if tl.id in absorbed_skip: continue`) drops BOTH the
        # absorbing AND absorbed TLs. Net effect: the diagnosed
        # advisory VANISHES even though two ACTIVE CHA entries
        # exist in the DB.
        #
        # Keep the most recent triggered_at per (type, rec_id) so
        # the window anchors to the latest diagnosis (farmer's
        # fresh timestamp). Earlier entries stay ACTIVE in the DB
        # (not touched) — a future commit-endpoint-side change
        # should supersede them to inactive but that's a separate
        # cleanup. For now the read-path dedup is sufficient to
        # restore the farmer's visible advisory.
        if cha_entries:
            _seen_rec_keys: set[tuple[str, str]] = set()
            _cha_latest_first = sorted(
                cha_entries,
                key=lambda c: c.triggered_at,
                reverse=True,
            )
            _dedup: list = []
            for _c in _cha_latest_first:
                _key = (_c.recommendation_type, _c.recommendation_id)
                if _key in _seen_rec_keys:
                    continue
                _seen_rec_keys.add(_key)
                _dedup.append(_c)
            cha_entries = _dedup

        # Localise CHA problem labels on the read path. The stored
        # `cha.problem_name` is a snapshot — diagnosis used to write
        # the English string (cha_hierarchy.py:81 hardcoded `.get("en")`
        # before the 2026-06-18 fix), and existing rows still carry
        # the English snapshot. Resolve each `problem_cosh_id` against
        # the current farmer's locale via `pick_translation`, falling
        # back to the snapshot so QA rows keep their label.
        cha_problem_loc: dict[str, str] = await resolve_names_by_cosh_id(
            db,
            {c.problem_cosh_id for c in cha_entries if c.problem_cosh_id},
            lang,
        ) if cha_entries else {}

        # 2026-07-11 — QA-source labels ALSO need localising. Pre-fix,
        # QA rows carried the SR question_text as an English snapshot
        # in `cha.problem_name` (set at `_trigger_qa_for_query` time).
        # The QA branch below picked it up unchanged, so the advisory
        # timeline label rendered as "Q&A — <English question>: <tl>"
        # on Hindi/Tamil/Kannada farmers. Now that we have the SR
        # question in `content_translations`, resolve here so the
        # farmer sees the label in their own language.
        qa_cha_entries = [c for c in cha_entries if c.recommendation_type == "QA"]
        qa_sr_ids = {c.recommendation_id for c in qa_cha_entries if c.recommendation_id}
        cha_qa_question_loc: dict[str, str] = {}
        if qa_sr_ids:
            from app.services.translation_reader import resolve_translations_batch
            from app.modules.translations.models import EntityType
            qa_tr_map = await resolve_translations_batch(
                db, lang,
                [(EntityType.STANDARD_RESPONSE_QUESTION, sr_id) for sr_id in qa_sr_ids],
            )
            for sr_id in qa_sr_ids:
                localised = qa_tr_map.get(
                    (EntityType.STANDARD_RESPONSE_QUESTION, sr_id)
                )
                if localised:
                    cha_qa_question_loc[sr_id] = localised

        # Per-timeline CHA/QA metadata for the response composer.
        # Keyed by the synthetic `cha_tl_id` we build below so it
        # survives BL-03's dedup pass (which keeps the same `tl.id`).
        cha_meta_by_tl_id: dict[str, dict] = {}

        # 2026-06-19 — Raw CHA timeline IDs the active loop adds to
        # tl_windows (under synthetic ids `cha-{src}-{raw}`). The
        # BL-03 context-only pass excludes these so the same CHA
        # timeline isn't also added as a context-only entry — that
        # would (a) double-include the timeline, and (b) make the
        # context-only path wrongly anchor CHA offsets to
        # crop_start_date instead of triggered_at. See the same-day
        # fix in services/order_bundle.py for the order-side mirror.
        active_cha_raw_tl_ids: set[str] = set()

        for cha in cha_entries:
            if cha.recommendation_type == "SP":
                sp_timelines = (await db.execute(
                    select(Timeline).where(Timeline.sp_recommendation_id == cha.recommendation_id)
                )).scalars().all()
                for sp_tl in sp_timelines:
                    # CHA window check uses snapshot's frozen offsets if a
                    # snapshot exists, else master. Lookup by
                    # lineage_id so snapshots survive publish clones
                    # (2026-06-19).
                    sp_snap = (await db.execute(
                        select(LockedTimelineSnapshot).where(
                            LockedTimelineSnapshot.subscription_id == sub.id,
                            LockedTimelineSnapshot.lineage_id == sp_tl.lineage_id,
                            LockedTimelineSnapshot.source == "SP",
                        )
                    )).scalar_one_or_none()
                    if sp_snap is not None:
                        meta = metadata_from_content(sp_snap.content)
                    else:
                        meta = metadata_from_content({"timeline": {
                            "from_type": "DAS",
                            "from_value": int(sp_tl.from_value),
                            "to_value": int(sp_tl.to_value),
                        }})
                    from_d, to_d = cha_calendar_dates(meta, cha.triggered_at.date())
                    if not (from_d <= today <= to_d):
                        continue  # Not active today
                    content, _locked = await resolve_cha_content(db, sub.id, sp_tl.id, "SP")
                    stubs = render_cha_from_content(content)
                    cha_tl_id = f"cha-sp-{sp_tl.id}"
                    problem_label = (
                        cha_problem_loc.get(cha.problem_cosh_id)
                        or cha.problem_name
                        or cha.problem_cosh_id
                    )
                    tl_windows.append(TLWindow(
                        id=cha_tl_id, name=f"CHA — {problem_label}: {sp_tl.name}",
                        from_date=from_d, to_date=to_d,
                        created_at=cha.triggered_at.date() if hasattr(cha.triggered_at, 'date') else today,
                        practices=stubs, source="CHA",
                        lineage_id=f"cha-sp-{sp_tl.lineage_id}",
                    ))
                    tl_date_map[cha_tl_id] = (from_d, to_d, 0)
                    cha_meta_by_tl_id[cha_tl_id] = {
                        "problem_name": problem_label,
                        "triggered_at": cha.triggered_at.isoformat()
                            if hasattr(cha.triggered_at, "isoformat") else None,
                    }
                    active_cha_raw_tl_ids.add(sp_tl.id)
            elif cha.recommendation_type == "PG":
                pg_timelines = (await db.execute(
                    select(Timeline).where(Timeline.pg_recommendation_id == cha.recommendation_id)
                )).scalars().all()
                for pg_tl in pg_timelines:
                    pg_snap = (await db.execute(
                        select(LockedTimelineSnapshot).where(
                            LockedTimelineSnapshot.subscription_id == sub.id,
                            LockedTimelineSnapshot.lineage_id == pg_tl.lineage_id,
                            LockedTimelineSnapshot.source == "PG",
                        )
                    )).scalar_one_or_none()
                    if pg_snap is not None:
                        meta = metadata_from_content(pg_snap.content)
                    else:
                        meta = metadata_from_content({"timeline": {
                            "from_type": "DAS",
                            "from_value": int(pg_tl.from_value),
                            "to_value": int(pg_tl.to_value),
                        }})
                    from_d, to_d = cha_calendar_dates(meta, cha.triggered_at.date())
                    if not (from_d <= today <= to_d):
                        continue
                    content, _locked = await resolve_cha_content(db, sub.id, pg_tl.id, "PG")
                    stubs = render_cha_from_content(content)
                    cha_tl_id = f"cha-pg-{pg_tl.id}"
                    problem_label = (
                        cha_problem_loc.get(cha.problem_cosh_id)
                        or cha.problem_name
                        or cha.problem_cosh_id
                    )
                    tl_windows.append(TLWindow(
                        id=cha_tl_id, name=f"CHA — {problem_label}: {pg_tl.name}",
                        from_date=from_d, to_date=to_d,
                        created_at=cha.triggered_at.date() if hasattr(cha.triggered_at, 'date') else today,
                        practices=stubs, source="CHA",
                        lineage_id=f"cha-pg-{pg_tl.lineage_id}",
                    ))
                    tl_date_map[cha_tl_id] = (from_d, to_d, 0)
                    cha_meta_by_tl_id[cha_tl_id] = {
                        "problem_name": problem_label,
                        "triggered_at": cha.triggered_at.isoformat()
                            if hasattr(cha.triggered_at, "isoformat") else None,
                    }
                    active_cha_raw_tl_ids.add(pg_tl.id)
            elif cha.recommendation_type == "QA":
                # UCAT pipe-3: Q&A timelines live in pg_timelines via
                # standard_response_id. Mirror PG branch but keyed
                # off the polymorphic FK and labelled with the
                # question text (cha.problem_name set by
                # _trigger_qa_for_query). source="QA" so the PWA
                # can render the Pundit-origin icon.
                qa_timelines = (await db.execute(
                    select(Timeline).where(Timeline.standard_response_id == cha.recommendation_id)
                )).scalars().all()
                for qa_tl in qa_timelines:
                    qa_snap = (await db.execute(
                        select(LockedTimelineSnapshot).where(
                            LockedTimelineSnapshot.subscription_id == sub.id,
                            LockedTimelineSnapshot.lineage_id == qa_tl.lineage_id,
                            LockedTimelineSnapshot.source == "QA",
                        )
                    )).scalar_one_or_none()
                    if qa_snap is not None:
                        meta = metadata_from_content(qa_snap.content)
                    else:
                        meta = metadata_from_content({"timeline": {
                            "from_type": "DAS",
                            "from_value": int(qa_tl.from_value),
                            "to_value": int(qa_tl.to_value),
                        }})
                    from_d, to_d = cha_calendar_dates(meta, cha.triggered_at.date())
                    if not (from_d <= today <= to_d):
                        continue
                    content, _locked = await resolve_cha_content(db, sub.id, qa_tl.id, "QA")
                    stubs = render_cha_from_content(content)
                    cha_tl_id = f"cha-qa-{qa_tl.id}"
                    # 2026-07-11 — Prefer the locale-resolved SR question
                    # over the English snapshot in cha.problem_name.
                    question_label = (
                        cha_qa_question_loc.get(cha.recommendation_id)
                        or cha.problem_name
                        or "Pundit response"
                    )
                    tl_windows.append(TLWindow(
                        id=cha_tl_id, name=f"Q&A — {question_label}: {qa_tl.name}",
                        from_date=from_d, to_date=to_d,
                        created_at=cha.triggered_at.date() if hasattr(cha.triggered_at, 'date') else today,
                        practices=stubs, source="QA",
                        lineage_id=f"cha-qa-{qa_tl.lineage_id}",
                    ))
                    tl_date_map[cha_tl_id] = (from_d, to_d, 0)
                    cha_meta_by_tl_id[cha_tl_id] = {
                        "problem_name": question_label,
                        "triggered_at": cha.triggered_at.isoformat()
                            if hasattr(cha.triggered_at, "isoformat") else None,
                    }
                    active_cha_raw_tl_ids.add(qa_tl.id)

        # ── BL-03 deduplication across CCA + CHA timelines ───────────────────
        # Includes a "context-only" pass: timelines referenced by APPROVED
        # order items that are NOT currently in window. The purchased rule
        # (BL-03) requires the closed governing timeline to be present in
        # dedup input — otherwise a farmer who bought Mancozeb in week 1
        # gets told to buy it again in week 4 when a later timeline also
        # recommends it.
        # 2026-06-29 — Broadened from APPROVED-only to in-flight set.
        # Any practice the farmer has a live order on (PENDING /
        # AVAILABLE / SENT_FOR_APPROVAL / POSTPONED / APPROVED)
        # gains BL-03's in-flight precedence — it suppresses
        # matching recommendations in overlapping CCA / CHA
        # timelines so the farmer doesn't see a re-recommendation
        # while the order is still moving. NOT_AVAILABLE,
        # REJECTED, NOT_NEEDED, SKIPPED, REMOVED, REROUTED are
        # deliberately excluded — they represent items the farmer
        # is NOT going to receive via this order, so the
        # recommendation should re-surface so the farmer can act.
        from app.services.order_bundle import IN_FLIGHT_ITEM_STATUSES
        committed_items_q = await db.execute(
            select(OrderItem)
            .join(Order, Order.id == OrderItem.order_id)
            .where(
                Order.subscription_id == sub.id,
                OrderItem.status.in_(IN_FLIGHT_ITEM_STATUSES),
            )
        )
        committed_items = committed_items_q.scalars().all()
        committed_ids: set[str] = {it.practice_id for it in committed_items}
        # `approved_ids` is the narrower set used to drive the
        # PWA's `is_purchased` flag on each practice card — that
        # flag means "farmer has actually committed to receiving
        # this brand from the dealer," which only happens at
        # APPROVED. The broader committed_ids drives BL-03's
        # in-flight precedence rule + context_tl_ids; these two
        # consumers want different thresholds.
        approved_ids: set[str] = {
            it.practice_id for it in committed_items
            if (it.status.value if hasattr(it.status, "value") else it.status) == "APPROVED"
        }

        # 2026-08-14 — OR-branch collapse for the advisory. When a
        # dealer picks a leg of an OR-relation, the sibling Options
        # on the same Part get NOT_NEEDED at the OrderItem level
        # (see mark_item_available's OR-cascade), but the advisory
        # endpoint had no signal to filter the losing Options' PRACTICES
        # out of the response. Farmer's advisory kept showing the
        # unpicked branch with an "Order both together" CTA — a
        # phantom that misleads the farmer into thinking they can
        # still procure it.
        # Fix: build a set of (relation_id, part) tuples where SOME
        # option has been chosen (any in-flight OrderItem). For each
        # practice we're about to include, if its (relation_id, part)
        # has a chosen sibling in a DIFFERENT Option, drop it — the
        # OR resolved elsewhere.
        from app.services.relations import decode_role as _decode_role_adv
        chosen_option_by_relation_part: dict[tuple[str, int], int] = {}
        for it in committed_items:
            if not (it.relation_id and it.relation_role):
                continue
            try:
                coords = _decode_role_adv(it.relation_role)
            except ValueError:
                continue
            key = (it.relation_id, coords.part)
            # If multiple options end up committed on the same Part
            # (should only happen mid-transition), the first-committed
            # wins for the filter; the second would collapse naturally.
            if key not in chosen_option_by_relation_part:
                chosen_option_by_relation_part[key] = coords.option

        def _is_or_loser(p) -> bool:
            """True if practice p is in the LOSING Option of a resolved OR."""
            if not (p.relation_id and p.relation_role):
                return False
            try:
                coords = _decode_role_adv(p.relation_role)
            except ValueError:
                return False
            chosen = chosen_option_by_relation_part.get((p.relation_id, coords.part))
            return chosen is not None and chosen != coords.option

        # ── Orders V2 Batch 11: tappable per-practice fulfilment ──
        # For each practice the farmer sees on the advisory, surface
        # the latest live OrderItem status so the card can render a
        # status badge ("Returned — tap to send elsewhere",
        # "Postponed 3 days", "Ready for approval", etc.). We pick
        # the most recently-touched non-terminal item per practice;
        # REROUTED / REMOVED / archived rows are ignored — they're
        # off the active surface by design.
        # 2026-06-06 — Outer-join PackingList so the fulfilment payload
        # can surface farmer_received_at and the order's packing_code.
        # The advisory then nudges the farmer to confirm pickup at the
        # exact moment they're reading dosage instructions for that
        # item (highest-intent moment for confirmation).
        from app.modules.orders.models import PackingList, BrandLookupCache
        from sqlalchemy import and_ as sa_and, func as sa_func
        # 2026-08-17 (per-batch rework): PackingList is 1:N with Order,
        # keyed on approval_round. Join on the item's own round so each
        # OrderItem gets its OWN batch's PL row (not the arbitrary first
        # one). COALESCE handles legacy items with NULL approval_round —
        # those map to round 1 per the backfill migration.
        active_items_q = await db.execute(
            select(OrderItem, Order, PackingList)
            .join(Order, Order.id == OrderItem.order_id)
            .outerjoin(
                PackingList,
                sa_and(
                    PackingList.order_id == Order.id,
                    sa_func.coalesce(PackingList.approval_round, 1)
                        == sa_func.coalesce(OrderItem.approval_round, 1),
                ),
            )
            .where(
                Order.subscription_id == sub.id,
                Order.status.notin_(["CANCELLED", "EXPIRED"]),
                # 2026-08-18 — Exclude only items the farmer is truly
                # done with on this order: REROUTED (cloned to a new
                # order), REMOVED (farmer removed pre-approval),
                # NOT_NEEDED (OR-alternative not chosen), SKIPPED
                # (farmer discarded via /discard).
                #
                # NOT_AVAILABLE and REJECTED are KEPT — those items are
                # sitting with the farmer awaiting Send-to-Another-Dealer
                # or Discard. Their fulfilment attach lets the advisory
                # chip render "Returned" (via fulfilmentToPill on PWA)
                # instead of falling through to the green "Order" button.
                # Once the farmer acts (Send → REROUTED, Discard →
                # SKIPPED), the item drops out of this query naturally.
                OrderItem.status.notin_([
                    "REROUTED", "REMOVED", "NOT_NEEDED", "SKIPPED",
                ]),
                OrderItem.archived_at.is_(None),
            )
            .order_by(OrderItem.updated_at.desc())
        )
        active_items_rows = active_items_q.all()
        # v2 (2026-09-22 Checkbox 3) — "purchase locked by order" set.
        # A practice is `purchase_locked_by_order` when it has at least
        # one APPROVED OrderItem whose PackingList row carries a non-
        # NULL `farmer_received_at`. Same predicate every report uses
        # for "sale marker." Once received, the "I've purchased this"
        # checkbox on the advisory-only + hybrid PWA auto-ticks and
        # locks (farmer cannot untick). Derived from the same rows we
        # already loaded — no extra query. Applies to Regular Mode
        # subs too but the PWA only reads the flag in advisory-only
        # (in Regular Mode the checkbox itself isn't rendered).
        purchase_locked_practice_ids: set[str] = set()
        # 2026-09-25: also capture the OrderItem's brand for each
        # auto-received practice so the advisory card can render
        # "Purchased: {brand}" without the farmer having to re-enter
        # it via the Brands screen. Applies to any in-app order (both
        # direct-dealer and facilitator-routed) once the packing list
        # is picked up. Manual ack brand still takes precedence when
        # set — farmer's own record wins over the dealer's mediated
        # brand, so a farmer who bought offline + ack'd manually keeps
        # what they recorded even if a later in-app receipt covers
        # the same practice.
        received_brand_by_practice_id: dict[str, str] = {}
        for _it, _ord, _pl in active_items_rows:
            if not _it.practice_id:
                continue
            _status_str = (
                _it.status.value if hasattr(_it.status, "value") else _it.status
            )
            if _status_str != "APPROVED":
                continue
            if _pl is not None and _pl.farmer_received_at is not None:
                purchase_locked_practice_ids.add(_it.practice_id)
                if _it.brand_cosh_id and _it.practice_id not in received_brand_by_practice_id:
                    received_brand_by_practice_id[_it.practice_id] = _it.brand_cosh_id

        # 2026-06-06 — Manufacturer lookup batched for the advisory
        # render so APPROVED practice cards can display "Brand · by
        # Manufacturer" without per-practice round-trips. Source =
        # BrandLookupCache.trade_name_cosh_id → manufacturer_name
        # (same path the order review + Packing card already use).
        approved_brand_ids = {
            it.brand_cosh_id for it, _, _ in active_items_rows
            if it.brand_cosh_id and (
                it.status.value if hasattr(it.status, "value") else it.status
            ) == "APPROVED"
        }
        manufacturer_by_brand: dict[str, str | None] = {}
        brand_loc: dict[str, str | None] = {}
        if approved_brand_ids:
            mfr_rows = (await db.execute(
                select(
                    BrandLookupCache.trade_name_cosh_id,
                    BrandLookupCache.trade_name,
                    BrandLookupCache.trade_name_translations,
                    BrandLookupCache.manufacturer_name,
                    BrandLookupCache.manufacturer_translations,
                ).where(BrandLookupCache.trade_name_cosh_id.in_(approved_brand_ids))
            )).all()
            for tn_id, tn_en, tn_tr, mfr_en, mfr_tr in mfr_rows:
                if tn_id not in manufacturer_by_brand and mfr_en:
                    manufacturer_by_brand[tn_id] = pick_translation(
                        mfr_tr or {}, lang, mfr_en,
                    )
                if tn_id not in brand_loc and tn_en:
                    brand_loc[tn_id] = pick_translation(
                        tn_tr or {}, lang, tn_en,
                    )
        # 2026-07-13 — NPK auto-AND sibling index. Chemical NPK /
        # Fertigation NPK practices produce N OrderItems (Mixed +
        # Straights) that share `practice_id` + `relation_id` +
        # `relation_type='AND'`, stamped at `npk_select` time
        # (spec §3.2 — "AND Relation by Default"). The primary
        # fulfilment loop below picks one of them as the practice's
        # fulfilment, so we build this index first and attach the
        # remaining APPROVED siblings to the primary's payload as
        # `siblings[]`. The PWA renders all of them in the
        # PurchasedSummary "Apply together" block.
        # Only APPROVED siblings are exposed; brand identity is gated
        # on APPROVED across the whole surface for dealer-mediation
        # reasons.
        # 2026-07-13 — Fertigation NPK per-application volume. On a
        # Fertigation NPK item, `given_volume` is the total (per-app ×
        # N applications across the timeline) — what the dealer sold —
        # and `estimated_volume` is the per-application dose that the
        # farmer applies on each scheduled day (spec §5.3
        # "Apply 2 kg today"). We expose the per-app value only when
        # the practice is FERTIGATION_NPK_DOSAGES so the PWA can
        # render per-day rather than the misleading total. Non-
        # fertigation items keep their estimated_volume off the wire —
        # it has different semantics elsewhere (BL-06 auto-estimate,
        # not per-application) and would confuse the PWA.
        item_practice_ids = {
            it_s.practice_id for it_s, _, _ in active_items_rows if it_s.practice_id
        }
        practice_l2_by_id: dict[str, str] = {}
        if item_practice_ids:
            l2_rows = (await db.execute(
                select(Practice.id, Practice.l2_type).where(
                    Practice.id.in_(item_practice_ids),
                )
            )).all()
            practice_l2_by_id = {pid: l2 for pid, l2 in l2_rows}

        def _per_app_kg(it_x: OrderItem) -> float | None:
            l2 = practice_l2_by_id.get(it_x.practice_id)
            if l2 != "FERTIGATION_NPK_DOSAGES":
                return None
            if it_x.estimated_volume is None:
                return None
            return float(it_x.estimated_volume)

        siblings_by_relation: dict[str, list[dict]] = {}
        for it_s, _, _ in active_items_rows:
            rid_s = getattr(it_s, "relation_id", None)
            rtype_s = getattr(it_s, "relation_type", None)
            if not rid_s or (rtype_s or "").upper() != "AND":
                continue
            stat_s = it_s.status.value if hasattr(it_s.status, "value") else it_s.status
            if stat_s != "APPROVED" or not it_s.brand_cosh_id:
                continue
            siblings_by_relation.setdefault(rid_s, []).append({
                "order_item_id": it_s.id,
                "relation_role": it_s.relation_role,
                "brand_name": (
                    brand_loc.get(it_s.brand_cosh_id) or it_s.brand_name
                ),
                "manufacturer_name": manufacturer_by_brand.get(it_s.brand_cosh_id),
                "given_volume": float(it_s.given_volume) if it_s.given_volume else None,
                "per_application_volume": _per_app_kg(it_s),
                "volume_unit": it_s.volume_unit,
            })

        # 2026-08-18 — Per-batch Final-Confirmation rollup so the
        # advisory chip can gate "Ready for pickup" on the WHOLE batch
        # being FC'd, not just the individual item. Matches the
        # Manage → Ready-for-pickup pill contract: pickup is per-
        # batch (one packing list, one trip) so a batch with 1 FC'd
        # + 3 awaiting-FC should NOT show any item as pickup-ready.
        # Keyed on (order_id, approval_round). True iff every APPROVED
        # item in that batch has final_confirmed_at set.
        _batch_fc_map: dict[tuple[str, int], list[bool]] = {}
        for it_b, ord_b, _pl_b in active_items_rows:
            st_b = it_b.status.value if hasattr(it_b.status, "value") else it_b.status
            if st_b != "APPROVED":
                continue
            _key_b = (ord_b.id, it_b.approval_round or 1)
            _batch_fc_map.setdefault(_key_b, []).append(it_b.final_confirmed_at is not None)
        batch_all_fc: dict[tuple[str, int], bool] = {
            k: all(v) and len(v) > 0 for k, v in _batch_fc_map.items()
        }

        # Take the first (most recent) row per practice_id.
        fulfilment_by_practice: dict[str, dict] = {}
        for it, ord_row, pl in active_items_rows:
            if it.practice_id in fulfilment_by_practice:
                continue
            status_str = it.status.value if hasattr(it.status, "value") else it.status
            # Brand/volume/price stay hidden until APPROVED — same
            # rule as the farmer order detail; surfacing them
            # earlier would break the dealer-mediation invariant.
            show_money = status_str == "APPROVED"
            days_remaining = None
            if it.postponed_until:
                from datetime import datetime as _dt, timezone as _tz
                delta = it.postponed_until - _dt.now(_tz.utc)
                days_remaining = max(0, delta.days)
            fulfilment_by_practice[it.practice_id] = {
                "status": status_str,
                "order_id": ord_row.id,
                "order_item_id": it.id,
                "order_status": ord_row.status.value if hasattr(ord_row.status, "value") else ord_row.status,
                "dealer_user_id": ord_row.dealer_user_id,
                "facilitator_user_id": ord_row.facilitator_user_id,
                # 2026-08-12 — Returned-to-farmer marker: when the item's
                # parent Order is a returned-to-farmer DRAFT (farmer
                # cancel or dealer/facilitator decline), the advisory
                # chip should read "Returned" — not "Routed" (which
                # implies a dealer is actively working on it).
                "is_returned_to_farmer": bool(getattr(ord_row, "is_returned_to_farmer", False)),
                # 2026-08-14 (Phase 2 rework): Final Confirmation
                # timestamp so the advisory chip can distinguish
                # APPROVED-awaiting-Final-Confirm (chips Routed) from
                # APPROVED-and-Final-Confirmed (chips Pickup).
                "final_confirmed_at": (
                    it.final_confirmed_at.isoformat() if it.final_confirmed_at else None
                ),
                # 2026-08-18 — Per-batch Final-Confirmation rollup so
                # the advisory chip can gate on the WHOLE batch being
                # FC'd (matches the Manage Pickup-pill contract:
                # per-batch, one packing list, one farmer trip). Frontend
                # fulfilmentToPill returns 'pickup' iff this is true.
                "batch_all_final_confirmed": batch_all_fc.get(
                    (ord_row.id, it.approval_round or 1), False,
                ),
                "brand_name": (
                    brand_loc.get(it.brand_cosh_id) or it.brand_name
                    if show_money else None
                ),
                "manufacturer_name": (
                    manufacturer_by_brand.get(it.brand_cosh_id)
                    if (show_money and it.brand_cosh_id) else None
                ),
                "given_volume": float(it.given_volume) if (show_money and it.given_volume) else None,
                "per_application_volume": _per_app_kg(it) if show_money else None,
                "volume_unit": it.volume_unit if show_money else None,
                "price": float(it.price) if (show_money and it.price) else None,
                "postponed_until": it.postponed_until.isoformat() if it.postponed_until else None,
                "postpone_days_remaining": days_remaining,
                # 2026-06-06 — Packing receipt state. The PWA reads
                # farmer_received_at to decide whether to show the
                # "📦 Tap to confirm pickup" hint on this practice row.
                # 2026-06-22 — Tightened: only propagate
                # farmer_received_at when THIS item was actually on the
                # packing list (status APPROVED). PackingList.farmer_received_at
                # refers to the items on the list — siblings that were
                # POSTPONED / PENDING / NOT_AVAILABLE never made it
                # onto the list and so weren't received. Pre-fix, a
                # POSTPONED item on an order whose APPROVED siblings
                # were picked up rendered as "received" → "I've done
                # this" tick appeared on practices the farmer never
                # actually received (user report 2026-06-22 on
                # DE-26-000002 Microbial pesticide).
                "packing_code": pl.packing_code if pl else None,
                "farmer_received_at": (
                    pl.farmer_received_at.isoformat()
                    if pl and pl.farmer_received_at and status_str == "APPROVED"
                    else None
                ),
            }

            # NPK auto-AND sibling attach (spec §3.2).
            rid = getattr(it, "relation_id", None)
            rtype = getattr(it, "relation_type", None)
            if show_money and rid and (rtype or "").upper() == "AND":
                siblings_payload = [
                    s for s in siblings_by_relation.get(rid, [])
                    if s["order_item_id"] != it.id
                ]
                if siblings_payload:
                    fulfilment_by_practice[it.practice_id]["siblings"] = siblings_payload

        active_tl_ids = {tl.id for tl, _, _ in active_timelines}
        # Combine active CCA + active CHA raw IDs so neither flavour gets
        # re-added by the context-only pass below.
        all_active_raw_tl_ids = active_tl_ids | active_cha_raw_tl_ids
        # 2026-06-29 — Broadened context-TL collection: include any
        # timeline that owns an in-flight item, not just APPROVED.
        # Mirrors the `IN_FLIGHT_ITEM_STATUSES` widening above so
        # BL-03's in-flight precedence rule has the right context
        # TLs to work with.
        context_tl_ids: set[str] = {
            it.timeline_id for it in committed_items
            if it.timeline_id and it.timeline_id not in all_active_raw_tl_ids
        }
        context_render_ids: set[str] = set()  # mark for response-build skip

        if context_tl_ids:
            context_tl_rows = (await db.execute(
                select(Timeline).where(Timeline.id.in_(context_tl_ids))
            )).scalars().all()

            # 2026-06-19 — discriminate CCA vs CHA in the context-only
            # pass. Pre-fix this loop assumed every row was CCA and
            # computed dates against crop_start_date — wrong for any
            # CHA timeline whose offsets anchor to triggered_at. The
            # bug made BL-03 step 12 (purchased rule) misfire for
            # approved CHA-recommended inputs. Pre-load triggered_at
            # for the CHA-flavoured rows; the most recent
            # TriggeredCHAEntry on each recommendation wins (matches
            # how the active loop iterates entries with most-recent
            # last).
            cha_recs_needed = {
                rec_id for ctx_tl in context_tl_rows
                for rec_id in (
                    ctx_tl.sp_recommendation_id,
                    ctx_tl.pg_recommendation_id,
                    ctx_tl.standard_response_id,
                )
                if rec_id
            }
            cha_triggered_at_by_rec: dict = {}
            if cha_recs_needed:
                ctx_cha_entries = (await db.execute(
                    select(TriggeredCHAEntry).where(
                        TriggeredCHAEntry.subscription_id == sub.id,
                        TriggeredCHAEntry.recommendation_id.in_(cha_recs_needed),
                    ).order_by(TriggeredCHAEntry.triggered_at.desc())
                )).scalars().all()
                for cce in ctx_cha_entries:
                    if cce.recommendation_id not in cha_triggered_at_by_rec:
                        cha_triggered_at_by_rec[cce.recommendation_id] = (
                            cce.triggered_at.date()
                            if hasattr(cce.triggered_at, "date")
                            else cce.triggered_at
                        )

            for ctx_tl in context_tl_rows:
                if ctx_tl.package_id:
                    # CCA path — existing behaviour.
                    ctx_meta = metadata_from_master_cca(ctx_tl)
                    # Context-only path: timeline is out of window but
                    # referenced by APPROVED items, so the snapshot capture
                    # is PO-driven, not VIEWED. The label is
                    # observability-only; render behaviour is identical.
                    ctx_content, _, _ = await resolve_cca_content(
                        db, sub.id, ctx_tl.id, lock_trigger="PURCHASE_ORDER",
                    )
                    ctx_rendered = render_cca_from_content(ctx_content, today_answers)
                    ctx_from_d, ctx_to_d = cca_calendar_dates(ctx_meta, crop_start, today)
                    tl_windows.append(TLWindow(
                        id=ctx_tl.id,
                        name=(ctx_content.get("timeline") or {}).get("name") or ctx_tl.name,
                        from_date=ctx_from_d, to_date=ctx_to_d,
                        created_at=(
                            ctx_tl.created_at.date()
                            if hasattr(ctx_tl.created_at, "date") else today
                        ),
                        practices=ctx_rendered.practice_stubs, source="CCA",
                        lineage_id=ctx_tl.lineage_id,
                    ))
                    context_render_ids.add(ctx_tl.id)
                else:
                    # CHA path — anchor to triggered_at, use synthetic ID
                    # so the entry can't collide with any active CHA
                    # already in tl_windows (excluded above) or a
                    # context CCA.
                    rec_id = (
                        ctx_tl.sp_recommendation_id
                        or ctx_tl.pg_recommendation_id
                        or ctx_tl.standard_response_id
                    )
                    triggered_d = cha_triggered_at_by_rec.get(rec_id)
                    if triggered_d is None:
                        # No matching TriggeredCHAEntry — can't compute
                        # window. Skip; purchased-rule won't fire for this
                        # orphan, but the data isn't present to fire on
                        # either.
                        continue
                    if ctx_tl.from_value is None or ctx_tl.to_value is None:
                        continue
                    if ctx_tl.sp_recommendation_id:
                        cha_source = "SP"
                        cha_tl_id_synth = f"cha-sp-{ctx_tl.id}"
                    elif ctx_tl.pg_recommendation_id:
                        cha_source = "PG"
                        cha_tl_id_synth = f"cha-pg-{ctx_tl.id}"
                    else:
                        cha_source = "QA"
                        cha_tl_id_synth = f"cha-qa-{ctx_tl.id}"
                    ctx_content, _ = await resolve_cha_content(
                        db, sub.id, ctx_tl.id, cha_source,
                        lock_trigger="PURCHASE_ORDER",
                    )
                    ctx_stubs = render_cha_from_content(ctx_content)
                    ctx_meta_inner = metadata_from_content({"timeline": {
                        "from_type": "DAS",
                        "from_value": int(ctx_tl.from_value),
                        "to_value": int(ctx_tl.to_value),
                    }})
                    ctx_from_d, ctx_to_d = cha_calendar_dates(
                        ctx_meta_inner, triggered_d,
                    )
                    tl_windows.append(TLWindow(
                        id=cha_tl_id_synth,
                        name=ctx_tl.name,
                        from_date=ctx_from_d, to_date=ctx_to_d,
                        created_at=triggered_d,
                        practices=ctx_stubs,
                        source="CHA" if cha_source != "QA" else "QA",
                        lineage_id=(
                            f"cha-sp-{ctx_tl.lineage_id}" if ctx_tl.sp_recommendation_id
                            else f"cha-pg-{ctx_tl.lineage_id}" if ctx_tl.pg_recommendation_id
                            else f"cha-qa-{ctx_tl.lineage_id}"
                        ),
                    ))
                    context_render_ids.add(cha_tl_id_synth)

        deduped = deduplicate_advisory(
            tl_windows, committed_practice_ids=committed_ids,
        )

        # Brand-Lock in Advisory-Only Mode (v1.12) — surface locked
        # brand + manufacturer per locked practice so the PWA
        # PracticeCard can render the "must-buy-this-brand" strip.
        # Walks dedup survivors, collects raw BRAND_NAME cosh_refs on
        # locked practices, and batch-resolves manufacturer/brand
        # names via BrandLookupCache. Separate from the APPROVED
        # order-item lookup above because an advisory-only sub has
        # no orders — every locked practice would otherwise miss the
        # manufacturer surface.
        locked_brand_ids: set[str] = set()
        locked_brand_raw_by_practice: dict[str, str] = {}
        for _dedup_tl in deduped:
            for _p in _dedup_tl.visible_practices:
                if not _p.is_brand_locked:
                    continue
                for _el in _p.elements:
                    if (_el.element_type or "").upper() == "BRAND_NAME" and _el.cosh_ref:
                        locked_brand_raw_by_practice[_p.id] = _el.cosh_ref
                        locked_brand_ids.add(_el.cosh_ref)
                        break
        locked_brand_name_by_id: dict[str, str | None] = {}
        locked_mfr_name_by_id: dict[str, str | None] = {}
        if locked_brand_ids:
            mfr_locked_rows = (await db.execute(
                select(
                    BrandLookupCache.trade_name_cosh_id,
                    BrandLookupCache.trade_name,
                    BrandLookupCache.trade_name_translations,
                    BrandLookupCache.manufacturer_name,
                    BrandLookupCache.manufacturer_translations,
                ).where(BrandLookupCache.trade_name_cosh_id.in_(locked_brand_ids))
            )).all()
            for tn_id, tn_en, tn_tr, mfr_en, mfr_tr in mfr_locked_rows:
                if tn_id not in locked_brand_name_by_id and tn_en:
                    locked_brand_name_by_id[tn_id] = pick_translation(
                        tn_tr or {}, lang, tn_en,
                    )
                if tn_id not in locked_mfr_name_by_id and mfr_en:
                    locked_mfr_name_by_id[tn_id] = pick_translation(
                        mfr_tr or {}, lang, mfr_en,
                    )

        # Phase 5 Chunk C (2026-12-09) — brand image library fallback.
        # When the Practice has no per-practice `brand_image_url` but the
        # client has uploaded an image for this brand, surface it as the
        # farmer-facing image. Priority stack enforced at emission below:
        #   1. Practice.brand_image_url   — per-practice override
        #   2. ClientBrandImage.image_url — library default
        #   3. NULL                       — no image
        from app.modules.clients.models import ClientBrandImage
        client_brand_image_by_id: dict[str, str] = {}
        if locked_brand_ids:
            cbi_rows = (await db.execute(
                select(
                    ClientBrandImage.brand_cosh_id, ClientBrandImage.image_url,
                ).where(
                    ClientBrandImage.client_id == pkg.client_id,
                    ClientBrandImage.brand_cosh_id.in_(locked_brand_ids),
                )
            )).all()
            for brand_id, url in cbi_rows:
                client_brand_image_by_id[brand_id] = url

        # v2 Checkbox 3 follow-up (2026-09-22) — parallel batch for
        # brand names the FARMER themselves recorded on the purchase
        # ack (via the picker's Cosh-catalog pick). Not the same as
        # the SE-authored brand — this is what the farmer actually
        # bought. Feeds the "Purchased: {brand} by {manufacturer}"
        # display on the practice card once ack'd. Free-text picks
        # are exposed directly from ack.purchased_brand_text (no
        # BrandLookupCache lookup needed).
        purchased_brand_ids: set[str] = {
            a.purchased_brand_cosh_id
            for a in ack_rows
            if a.purchased_brand_cosh_id
        }
        purchased_brand_name_by_id: dict[str, str | None] = {}
        purchased_mfr_name_by_id: dict[str, str | None] = {}
        if purchased_brand_ids:
            pb_rows = (await db.execute(
                select(
                    BrandLookupCache.trade_name_cosh_id,
                    BrandLookupCache.trade_name,
                    BrandLookupCache.trade_name_translations,
                    BrandLookupCache.manufacturer_name,
                    BrandLookupCache.manufacturer_translations,
                ).where(BrandLookupCache.trade_name_cosh_id.in_(purchased_brand_ids))
            )).all()
            for tn_id, tn_en, tn_tr, mfr_en, mfr_tr in pb_rows:
                if tn_id not in purchased_brand_name_by_id and tn_en:
                    purchased_brand_name_by_id[tn_id] = pick_translation(
                        tn_tr or {}, lang, tn_en,
                    )
                if tn_id not in purchased_mfr_name_by_id and mfr_en:
                    purchased_mfr_name_by_id[tn_id] = pick_translation(
                        mfr_tr or {}, lang, mfr_en,
                    )

        # 2026-06-29 — Phase 1 window absorption.
        # When BL-03 marks a TL as fully absorbed by another TL (every
        # practice it had got suppressed by matches in the same other
        # TL), the absorbing TL's effective window stretches to cover
        # this TL's span — and this TL drops from the rendered output
        # entirely. The principle, per user 2026-06-29: trust the SE's
        # broader spec to cover the narrower one, and don't surface
        # an empty "Covered elsewhere" section in place of useful
        # guidance. If the absorbing TL was a context-only entry
        # (loaded only because an APPROVED order references it), the
        # absorption pulls it back into the renderable set, populates
        # its dates in tl_date_map (which context-only TLs deliberately
        # don't enter), and extends the window across the merged span.
        dedup_by_id = {d.timeline.id: d for d in deduped}
        absorbed_skip: set[str] = set()
        for dedup_tl in deduped:
            if not dedup_tl.absorbed_into_tl_id:
                continue
            absorbing_id = dedup_tl.absorbed_into_tl_id
            absorbed_id = dedup_tl.timeline.id
            absorbing_dedup = dedup_by_id.get(absorbing_id)
            if absorbing_dedup is None:
                # Defensive: absorber not even in the dedup output.
                # Skip to keep absorbed TL visible.
                continue
            # Absorbed TL's dates: prefer tl_date_map if present
            # (active TLs), fall back to TimelineWindow attributes
            # (context-only TLs aren't in tl_date_map by design).
            if absorbed_id in tl_date_map:
                absorbed_from, absorbed_to, _abs_day = tl_date_map[absorbed_id]
            else:
                absorbed_from = dedup_tl.timeline.from_date
                absorbed_to = dedup_tl.timeline.to_date
            # Absorbing TL's dates + day_num — same fallback.
            if absorbing_id in tl_date_map:
                absorbing_from, absorbing_to, abs_day = tl_date_map[absorbing_id]
            else:
                absorbing_from = absorbing_dedup.timeline.from_date
                absorbing_to = absorbing_dedup.timeline.to_date
                # Context TLs have no native day_offset on the
                # subscription axis; pick the absorbed TL's day_num
                # because the absorbing window now covers today via
                # the absorbed TL's anchor.
                abs_day = tl_date_map.get(
                    absorbed_id, (None, None, 0),
                )[2]
            if absorbed_from is not None and absorbed_to is not None:
                merged_from = min(absorbing_from, absorbed_from)
                merged_to   = max(absorbing_to, absorbed_to)
                tl_date_map[absorbing_id] = (merged_from, merged_to, abs_day)
            else:
                tl_date_map[absorbing_id] = (absorbing_from, absorbing_to, abs_day)
            # If the absorber was context-only (not in window today by
            # its master from/to), lift it back into the renderable
            # set so the merged window actually shows.
            if absorbing_id in context_render_ids:
                context_render_ids.discard(absorbing_id)
            absorbed_skip.add(absorbed_id)

        # ── Phase 2C merge lift (2026-07-02) ───────────────────────────
        # For each anchor with a MergeGroup: rewrite the anchor's OR
        # relation to the merged shape (shared head Options + one
        # compound fallback + shared singletons), lifting member
        # residual practices into the anchor's relation with new
        # (part, option, position) coords so the PWA's existing OR
        # renderer picks up the merged card without special-casing.
        # Members drop from render via absorbed_skip; the anchor's
        # window unions across every member.
        merge_origin_names_by_anchor: dict[str, list[str]] = {}
        for dedup_tl in deduped:
            mg = dedup_tl.merge_group
            if mg is None:
                continue
            anchor_id = dedup_tl.timeline.id
            member_dedups = {
                mid: dedup_by_id[mid] for mid in mg.member_tl_ids
                if mid in dedup_by_id
            }
            dedup_tl.visible_practices = _apply_merge_group(
                anchor_dt=dedup_tl,
                member_dts=member_dedups,
                mg=mg,
            )
            # Members: skip standalone render + union their windows.
            for mid, member_dedup in member_dedups.items():
                absorbed_skip.add(mid)
                m_from, m_to = (
                    tl_date_map[mid][:2] if mid in tl_date_map
                    else (member_dedup.timeline.from_date, member_dedup.timeline.to_date)
                )
                if anchor_id in tl_date_map:
                    a_from, a_to, a_day = tl_date_map[anchor_id]
                    tl_date_map[anchor_id] = (
                        min(a_from, m_from), max(a_to, m_to), a_day,
                    )
            # "+N more" chip data.
            merge_origin_names_by_anchor[anchor_id] = [
                member_dedups[mid].timeline.name for mid in mg.member_tl_ids
                if mid in member_dedups
            ]

        # ── Resolve cosh_ref / unit_cosh_id UUIDs → friendly names. ──────────
        # Elements that point at a Cosh Core (COMMON_NAME, APPLICATION_METHOD,
        # ITK_NAME, *_UNIT, …) store the selection as a Cosh UUID in either
        # `cosh_ref` or `unit_cosh_id`. The PWA can't display UUIDs, so we
        # batch-resolve them here against `cosh_core_items.translations.en`.
        # One-shot lookup across every dedup-surviving practice keeps the
        # query cost flat regardless of advisory size.
        ref_ids: set[str] = set()
        for dedup_tl in deduped:
            for p in dedup_tl.visible_practices:
                for el in p.elements:
                    if el.cosh_ref and _is_uuid(el.cosh_ref):
                        ref_ids.add(el.cosh_ref)
                    if el.unit_cosh_id and _is_uuid(el.unit_cosh_id):
                        ref_ids.add(el.unit_cosh_id)
        name_by_cosh_id: dict[str, str] = {}
        if ref_ids:
            from app.modules.sync.models import CoshCoreItem
            for cosh_id, translations in (await db.execute(
                select(CoshCoreItem.cosh_id, CoshCoreItem.translations)
                .where(CoshCoreItem.cosh_id.in_(ref_ids))
            )).all():
                if isinstance(translations, dict):
                    label = pick_translation(translations, lang, "")
                    if label:
                        name_by_cosh_id[cosh_id] = label

        def _resolve(uuid_or_label: str | None) -> str | None:
            if not uuid_or_label:
                return uuid_or_label
            return name_by_cosh_id.get(uuid_or_label, uuid_or_label)

        # ── Phase T-4: SE-authored translations. ────────────────────────────
        # Batch-load Element.value + Package.description translations
        # for the farmer's locale in one round-trip. Callers of
        # `_element_value_localised()` fall through to the English
        # source when no APPROVED translation exists.
        #
        # `deduped` yields PracticeElement dataclasses (see
        # bl03_deduplication.py) which don't carry an `id` field —
        # the dedup layer strips it because it works purely by
        # value/type. Elements coming through the snapshot path
        # similarly have no id (the snapshot is a frozen JSON blob).
        # Use getattr with a default; when id is unavailable we
        # skip the lookup and let English fall through cleanly.
        from app.services.translation_reader import resolve_translations_batch
        from app.modules.translations.models import EntityType
        translatable_pairs: set[tuple[str, str]] = set()
        translatable_pairs.add((EntityType.PACKAGE_DESCRIPTION, pkg.id))
        for dedup_tl in deduped:
            for p in dedup_tl.visible_practices:
                for el in p.elements:
                    el_id = getattr(el, "id", None)
                    if el.value and el_id:
                        translatable_pairs.add((EntityType.ELEMENT_VALUE, el_id))
        # 2026-07-07 — CQ text swap. Both pending question + blank
        # path questions carry their `question_id`; enqueue them for
        # translation lookup here. English fallback via the resolver's
        # default None → serialise the English source.
        for _pq in pending_questions_by_tl.values():
            qid = _pq.get("question_id") if isinstance(_pq, dict) else None
            if qid:
                translatable_pairs.add((EntityType.CONDITIONAL_QUESTION_TEXT, qid))
        for _bps in blank_paths_by_tl.values():
            if isinstance(_bps, list):
                for _bp in _bps:
                    qid = _bp.get("question_id") if isinstance(_bp, dict) else None
                    if qid:
                        translatable_pairs.add((EntityType.CONDITIONAL_QUESTION_TEXT, qid))
        translation_map = await resolve_translations_batch(
            db, lang, translatable_pairs,
        )

        def _element_value_localised(el) -> str | None:
            if not el.value:
                return el.value
            el_id = getattr(el, "id", None)
            if el_id is None:
                return el.value
            localised = translation_map.get((EntityType.ELEMENT_VALUE, el_id))
            return localised or el.value

        def _cq_question_text_localised(qid: str | None, english: str) -> str:
            if not qid or not english:
                return english
            localised = translation_map.get(
                (EntityType.CONDITIONAL_QUESTION_TEXT, qid),
            )
            return localised or english

        # ── Build response ────────────────────────────────────────────────────
        timeline_data = []
        for dedup_tl in deduped:
            tl = dedup_tl.timeline
            # Context-only timelines exist purely to inform BL-03's
            # purchased rule — they are NOT in tl_date_map and must not
            # render to the farmer.
            if tl.id in context_render_ids:
                continue
            # 2026-06-29 — Phase 1 window absorption: this TL was fully
            # absorbed by another TL; its window has been merged into
            # the absorbing TL's entry above. Drop it from the render
            # so the farmer sees one extended section instead of an
            # empty "Covered elsewhere" sibling.
            if tl.id in absorbed_skip:
                continue
            from_d, to_d, day_num = tl_date_map[tl.id]
            # Frequency filter: hide frequency-based practices that aren't due today.
            # Non-frequency practices (frequency_days NULL) are always shown if in window.
            freq_filtered_practices = [
                p for p in dedup_tl.visible_practices
                if _is_frequency_due_today(p.frequency_days, from_d, today)
                # 2026-08-14 — Drop practices whose OR-Option lost.
                # See _is_or_loser + chosen_option_by_relation_part above.
                and not _is_or_loser(p)
            ]
            # 2026-06-19 — Per-practice ack lookup. occurrence_date is
            # the timeline's from_d for non-frequency (sticky across the
            # whole window) or today for frequency (each due day is its
            # own ack). Hidden practices drop out entirely here.
            tl_practices_out: list[dict] = []
            for p in freq_filtered_practices:
                occ_date = today if (p.frequency_days and p.frequency_days >= 2) else from_d
                ack = ack_by_key.get((tl.lineage_id, p.id, occ_date))
                if ack and ack.hidden_at is not None:
                    continue  # farmer "deleted" — invisible to them
                ack_status = "MARKED" if (ack and ack.marked_at is not None) else "ACTIVE"
                _locked_brand_ref = locked_brand_raw_by_practice.get(p.id)
                # 2026-09-25: effective purchased-brand cosh_id — manual
                # ack takes precedence when set, else fall back to the
                # brand from the received in-app order (populated via
                # `received_brand_by_practice_id` above). Powers the
                # auto-capture of "Purchased: {brand}" on the advisory
                # card without a manual Brands-screen trip.
                _effective_purchased_brand = (
                    (ack.purchased_brand_cosh_id if ack else None)
                    or received_brand_by_practice_id.get(p.id)
                )
                tl_practices_out.append({
                    "id": p.id, "l0_type": p.l0_type,
                    "l1_type": p.l1_type, "l2_type": p.l2_type,
                    "l2_name_loc": l2_name_loc.get(p.l2_type or "") or None,
                    "display_order": p.display_order, "is_special_input": p.is_special_input,
                    "relation_id": p.relation_id,
                    "relation_role": p.relation_role,
                    "relation_type": p.relation_type,
                    "frequency_days": p.frequency_days,
                    "is_frequency_due_today": True,
                    "is_purchased": p.id in approved_ids,
                    "fulfilment": fulfilment_by_practice.get(p.id),
                    "elements": [{
                        "element_type": el.element_type,
                        "cosh_ref": _resolve(el.cosh_ref),
                        "value": _element_value_localised(el),
                        "unit_cosh_id": _resolve(el.unit_cosh_id),
                    } for el in p.elements],
                    # Practice ack state + the occurrence_date the PWA
                    # must echo back on mark/unmark/hide calls.
                    "ack_status": ack_status,
                    # v1.8 (2026-09-17): 'I've purchased this' state for
                    # advisory-only INPUT practices. NULL in traditional
                    # flow (purchase there is tracked by the order pipeline).
                    "purchased_at": ack.purchased_at.isoformat() if (ack and ack.purchased_at) else None,
                    "occurrence_date": occ_date.isoformat(),
                    # Brand-Lock (v1.12) — is_brand_locked passes through
                    # from the SE authoring intent; locked_brand_name +
                    # locked_manufacturer_name resolved above from
                    # BrandLookupCache so the advisory-only PracticeCard
                    # can render Brand + Manufacturer prominently and
                    # disable the Brands button.
                    "is_brand_locked": p.is_brand_locked,
                    # 2026-11-26 — single S3 image per brand-locked
                    # practice; PWA renders it inline below the
                    # practice card so the farmer recognises the
                    # product on the dealer's shelf. NULL when the
                    # CM hasn't uploaded one (or the lock was later
                    # removed → auto-cleared).
                    "brand_image_url": (
                        getattr(p, "brand_image_url", None)
                        or (
                            client_brand_image_by_id.get(_locked_brand_ref)
                            if _locked_brand_ref else None
                        )
                    ),
                    "locked_brand_name": (
                        locked_brand_name_by_id.get(_locked_brand_ref)
                        if _locked_brand_ref else None
                    ),
                    "locked_manufacturer_name": (
                        locked_mfr_name_by_id.get(_locked_brand_ref)
                        if _locked_brand_ref else None
                    ),
                    # v2 (2026-09-22 Checkbox 3) — auto-tick + lock the
                    # "I've purchased this" checkbox once the item has
                    # been physically received via an in-app order
                    # (PackingList.farmer_received_at set). Once True,
                    # the PWA renders the checkbox as ticked + disabled;
                    # the unpurchase endpoint refuses to clear the ack.
                    "purchase_locked_by_order": (
                        p.id in purchase_locked_practice_ids
                    ),
                    # v2 Checkbox 3 follow-up (2026-09-22) — the brand
                    # (and optional photo) the farmer recorded on this
                    # ack. Cosh-catalog picks come with resolved
                    # display names from BrandLookupCache; free-text
                    # picks come through as `purchased_brand_text`.
                    # Both are NULL when no ack has been recorded or
                    # the ack has no brand attached (legacy pre-v2
                    # rows). The PWA card renders "Purchased: {brand}
                    # by {manufacturer}" when set.
                    # Name + manufacturer resolved from BOTH the manual-
                    # ack batch (`purchased_brand_name_by_id`) AND the
                    # order-brand batch (`brand_loc` / `manufacturer_by_
                    # brand`, both keyed by trade_name_cosh_id). Same
                    # BrandLookupCache under the hood; either dict will
                    # have the entry when the cosh_id is APPROVED.
                    "purchased_brand_name": (
                        (purchased_brand_name_by_id.get(_effective_purchased_brand)
                         or brand_loc.get(_effective_purchased_brand))
                        if _effective_purchased_brand else None
                    ),
                    "purchased_brand_manufacturer_name": (
                        (purchased_mfr_name_by_id.get(_effective_purchased_brand)
                         or manufacturer_by_brand.get(_effective_purchased_brand))
                        if _effective_purchased_brand else None
                    ),
                    "purchased_brand_cosh_id": _effective_purchased_brand,
                    "purchased_brand_text": (ack.purchased_brand_text if ack else None),
                    "purchased_photo_url": (ack.purchased_photo_url if ack else None),
                })
            tl_entry: dict = {
                "id": tl.id,
                # 2026-06-19 — Stable lineage id for the ack key.
                "lineage_id": tl.lineage_id,
                "name": tl.name,
                "source": tl.source,  # CCA | CHA
                "from_date": from_d.isoformat(),
                "to_date": to_d.isoformat(),
                "day_number": day_num,
                "suppressed_count": len(dedup_tl.suppressed),
                "practices": tl_practices_out,
                # 2026-11-25 — timestamp of the most-recent CM/CA
                # force-push that rewrote this timeline's snapshot
                # content for this farmer. PWA uses it to render a
                # "Recently updated" banner on practice cards for
                # 5 days (see project_aom_content_versioning memory).
                "force_pushed_at": (
                    tl.force_pushed_at.isoformat()
                    if getattr(tl, "force_pushed_at", None) else None
                ),
                # 2026-09-27 — half-open past cutoff. `to_date` is
                # exclusive, so today >= to_date means the last
                # inclusive day has elapsed. PWA uses this to render
                # past-window TLs read-only (no Order, no ack, Brands
                # list visible for reference only). Compared against
                # the ACTUAL current date (not the render-target
                # `today` local) so that the cluster endpoint —
                # which invokes this kernel with `for_date=<day-in-
                # cluster>` while walking a past cluster — still
                # marks those TLs as past-window. Using the render-
                # target date would evaluate today (=cluster day)
                # against to_d and miss the actual elapse.
                "past_window": date.today() >= to_d,
            }
            # 2026-07-02 — Phase 2C: expose the member origins that got
            # merged into this anchor so the PWA can render a subtle
            # "covers TL2, TL3" chip explaining why the window is wider.
            merged_origins = merge_origin_names_by_anchor.get(tl.id)
            if merged_origins:
                tl_entry["merged_from_tl_names"] = merged_origins
            # Include BL-02 pending question for this timeline (if any)
            if tl.id in pending_questions_by_tl:
                _pq = pending_questions_by_tl[tl.id]
                _pq_out = dict(_pq) if isinstance(_pq, dict) else _pq
                if isinstance(_pq_out, dict):
                    _pq_out["question_text"] = _cq_question_text_localised(
                        _pq_out.get("question_id"),
                        _pq_out.get("question_text", ""),
                    )
                tl_entry["pending_conditional_question"] = _pq_out
                tl_entry["has_pending_question"] = True
            # Per spec §6.4: blank-path questions for this timeline (named, with farmer's answer)
            if tl.id in blank_paths_by_tl:
                _bps = blank_paths_by_tl[tl.id]
                if isinstance(_bps, list):
                    _bps_out = []
                    for _bp in _bps:
                        _bp_out = dict(_bp) if isinstance(_bp, dict) else _bp
                        if isinstance(_bp_out, dict):
                            _bp_out["question_text"] = _cq_question_text_localised(
                                _bp_out.get("question_id"),
                                _bp_out.get("question_text", ""),
                            )
                        _bps_out.append(_bp_out)
                    tl_entry["blank_path_questions"] = _bps_out
                else:
                    tl_entry["blank_path_questions"] = _bps
            # CHA / QA metadata so the PWA can show "FruitFly" alongside
            # the date band and sort fresh diagnoses to the top of the
            # list. Only set on CHA/QA-source timelines; CCA gets nothing.
            cha_meta = cha_meta_by_tl_id.get(tl.id)
            if cha_meta:
                tl_entry["problem_name"] = cha_meta["problem_name"]
                tl_entry["triggered_at"] = cha_meta["triggered_at"]
            timeline_data.append(tl_entry)

        # 2026-09-18 bug fix — sort visible timelines by earliest
        # calendar from_date so a Sep-18-starting timeline surfaces
        # above a Sep-19-starting one on the farmer's advisory screen,
        # even when the SE authored them in reverse order. Same rule
        # as the cluster endpoint; kept here so callers hitting the
        # daily view directly (F-P promoted-farmer / non-cluster
        # rendering paths) get the same ordering.
        timeline_data.sort(
            key=lambda t: (t.get('from_date') or '', t.get('id') or ''),
        )

        pkg_type_val = (
            pkg.package_type.value if hasattr(pkg.package_type, "value")
            else (str(pkg.package_type) if pkg.package_type else None)
        )
        out.append({
            "subscription_id": sub.id,
            "client_id": sub.client_id,
            "package_id": sub.package_id,
            "package_name": pkg.name,
            "package_type": pkg_type_val,
            "crop_cosh_id": pkg.crop_cosh_id,
            "crop_start_date": sub.crop_start_date,
            "day_offset": day_offset,
            "reference_number": sub.reference_number,
            # Advisory-Only Mode (2026-09-16, v1.3 mirror). Snapshotted
            # on Subscription at create; surfaced here so the two
            # promoter render surfaces (facilitator + dealer
            # promoted-farmers views) can swap in the relaxed element
            # filter without a second API call.
            "advisory_only_mode": bool(sub.advisory_only_mode),
            "dealer_list_enabled": bool(sub.dealer_list_enabled),
            # v2 (2026-09-22 Checkbox 3) — hybrid mode marker. When
            # True (only meaningful alongside advisory_only_mode=True),
            # the PWA re-enables the Order button on PracticeCard and
            # the Orders tile on Crop Dashboard while keeping the
            # inputs-shown-upfront layout of pure Advisory-Only.
            "in_app_orders_enabled": bool(sub.in_app_orders_enabled) if sub.in_app_orders_enabled is not None else False,
            "timelines": timeline_data,
        })

        # VIEWED-locks are now taken inline by resolve_cca_content /
        # resolve_cha_content before each timeline is rendered (Phase 3).
        # The Phase 2 trailing call has been removed.

    return out


# ── Farmer: Unsubscribe ───────────────────────────────────────────────────────

@router.put("/farmer/subscriptions/{subscription_id}/unsubscribe")
async def unsubscribe(
    subscription_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Self-subscribed: cancel freely (ACTIVE or pending-payment
    WAITLISTED). Company-assigned: returns 400 (request required).

    2026-05-20: widened to include WAITLISTED so a farmer can
    cancel a self-initiated payment-pending subscription from the
    Home pending-payment card. The status filter on the lookup
    accepts both ACTIVE and WAITLISTED; the SELF-vs-ASSIGNED
    policy in is_self_unsubscribable still rejects assigned rows.
    """
    sub = (await db.execute(
        select(Subscription).where(
            Subscription.id == subscription_id,
            Subscription.farmer_user_id == current_user.id,
            Subscription.status.in_([
                SubscriptionStatus.ACTIVE,
                SubscriptionStatus.WAITLISTED,
            ]),
        )
    )).scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found or already cancelled")

    sub_type = sub.subscription_type.value if hasattr(sub.subscription_type, "value") else str(sub.subscription_type)
    if not is_self_unsubscribable(sub_type, sub.status):
        raise HTTPException(
            status_code=400,
            detail="Company-assigned subscriptions cannot be cancelled by the farmer. Please contact your company.",
        )

    # Cancel-and-route rule (2026-05-29): if a payment request is
    # currently PENDING with someone else, the farmer must cancel
    # that first. Prevents the awkward state where the subscription
    # is cancelled while a delegate is mid-Razorpay flow.
    pending_pay = (await db.execute(
        select(SubscriptionPaymentRequest).where(
            SubscriptionPaymentRequest.subscription_id == sub.id,
            SubscriptionPaymentRequest.status == "PENDING",
        )
    )).scalar_one_or_none()
    if pending_pay:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "pending_payment_blocks_unsubscribe",
                "message": "A payment request is currently pending. Cancel that first, then cancel the subscription.",
            },
        )

    was_waitlisted = sub.status == SubscriptionStatus.WAITLISTED
    # 2026-06-22 — voluntary farmer unsubscribe now flips to the
    # distinct UNSUBSCRIBED terminal (was CANCELLED). CANCELLED stays
    # exclusively for promoter-rejected assignments + SA-side cancels,
    # which lets the My Subscriptions page group the three lifecycle
    # buckets (Active / Unsubscribed / Completed) cleanly without a
    # subscription_type cross-check.
    sub.status = SubscriptionStatus.UNSUBSCRIBED
    await db.commit()
    return {
        "detail": ("Pending payment cancelled" if was_waitlisted else "Unsubscribed successfully"),
        "status": sub.status,
    }


# ── Farmer: Active advisories in district ─────────────────────────────────────

@router.get("/farmer/active-advisories-in-district")
async def active_advisories_in_district(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Returns active packages from clients serving the farmer's district."""
    farmer_district = current_user.district_cosh_id
    if not farmer_district:
        return []

    location_result = await db.execute(
        select(ClientLocation).where(
            ClientLocation.district_cosh_id == farmer_district,
            ClientLocation.status == "ACTIVE",
        )
    )
    client_ids = list({loc.client_id for loc in location_result.scalars().all()})
    if not client_ids:
        return []

    # Get active packages for these clients
    pkg_result = await db.execute(
        select(Package).where(
            Package.client_id.in_(client_ids),
            Package.status == "ACTIVE",
        ).order_by(Package.name)
    )
    packages = pkg_result.scalars().all()

    # Get farmer's already subscribed client+package combos to exclude them
    sub_result = await db.execute(
        select(Subscription).where(
            Subscription.farmer_user_id == current_user.id,
            Subscription.status.in_([SubscriptionStatus.ACTIVE, SubscriptionStatus.WAITLISTED]),
        )
    )
    existing_pkg_ids = {s.package_id for s in sub_result.scalars().all()}

    out = []
    for pkg in packages:
        if pkg.id in existing_pkg_ids:
            continue
        client = (await db.execute(select(Client).where(Client.id == pkg.client_id))).scalar_one_or_none()
        out.append({
            "package_id": pkg.id,
            "package_name": pkg.name,
            "crop_cosh_id": pkg.crop_cosh_id,
            "client_id": pkg.client_id,
            "company_name": client.display_name or client.full_name if client else None,
            "company_logo": client.logo_url if client else None,
            "primary_colour": client.primary_colour if client else None,
        })
    return out


# ── Farmer: Nearby dealers (for Ordering Screen) ─────────────────────────────

@router.get("/farmer/subscriptions/{subscription_id}/nearby-dealers")
async def nearby_dealers_for_farmer(
    subscription_id: str,
    order_type: Optional[str] = None,
    variety_id: Optional[str] = None,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Returns up to 5 nearest dealers + Promoter pinned first.
    order_type: PESTICIDE | FERTILISER | SEED — filters by sell_categories.

    `variety_id` is the seed-order brand-lock hook (Point 3a, 2026-06-18).
    When supplied, the picker drops any dealer not onboarded by the
    variety's owning client. Seed varieties are always brand-locked, so
    the PWA's seed-order picker must always pass this. Pesticide /
    fertiliser callers leave it null and use the existing brand-lock
    machinery on `/eligible-recipients-for-new-order`.
    """
    sub = (await db.execute(
        select(Subscription).where(
            Subscription.id == subscription_id,
            Subscription.farmer_user_id == current_user.id,
        )
    )).scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")

    # Coaching Sandbox — in an is_coaching workspace, the dealer
    # picker returns ONLY the student themselves (if they've self-
    # registered as a dealer). Prevents leaking real system-wide
    # dealers into the practice workspace's ordering flow. No-op
    # for real clients — the helper returns None and existing code
    # runs unchanged.
    from app.modules.coaching.service import get_coaching_student_for_workspace
    coaching_ctx = await get_coaching_student_for_workspace(db, sub.client_id)
    if coaching_ctx is not None:
        _student, student_user = coaching_ctx
        profile = (await db.execute(
            select(DealerProfile).where(DealerProfile.user_id == student_user.id)
        )).scalar_one_or_none()
        # Coaching: don't gate on shop GPS. Students often haven't
        # completed shop location setup; distance is meaningless when
        # there's only one recipient. Real farmers still get the GPS
        # filter — this branch is coaching-only.
        if not profile:
            return []
        gps_ok = bool(profile.shop_gps_lat and profile.shop_gps_lng)
        farmer_lat = lat or (float(current_user.gps_lat) if current_user.gps_lat else 0.0)
        farmer_lng = lng or (float(current_user.gps_lng) if current_user.gps_lng else 0.0)
        dist = _haversine_sub(
            farmer_lat, farmer_lng,
            float(profile.shop_gps_lat), float(profile.shop_gps_lng),
        ) if gps_ok else 0.0
        return [{
            "user_id": student_user.id,
            "name": student_user.name,
            "phone": student_user.phone,
            "shop_name": profile.shop_name,
            "shop_address": profile.shop_address,
            "shop_photo_url": profile.shop_photo_url,
            "sell_categories": profile.sell_categories or [],
            "distance_km": round(dist, 1),
            "is_promoter": True,
            "is_training_dealer": False,
            "shop_gps_lat": float(profile.shop_gps_lat) if gps_ok else None,
            "shop_gps_lng": float(profile.shop_gps_lng) if gps_ok else None,
        }]

    # Resolve the variety's client_id for the brand-lock filter. We
    # narrow on `variety.client_id`, not `sub.client_id`, because the
    # subscription's package can carry varieties from multiple
    # seed-company clients via VarietyPoP.
    brand_lock_client_id: Optional[str] = None
    if variety_id:
        from app.modules.seed_mgmt.models import SeedVariety as _Var
        from app.services.training import resolve_package_client_id
        var_row = (await db.execute(
            select(_Var.client_id).where(_Var.id == variety_id)
        )).scalar_one_or_none()
        if var_row is None:
            raise HTTPException(status_code=404, detail="Variety not found")
        # Defensive: varieties are typically parent-owned so this is
        # already the parent, but resolve so any training-child-owned
        # variety still surfaces the parent's onboarded dealers.
        brand_lock_client_id = await resolve_package_client_id(db, var_row)

    farmer_lat = lat or (float(current_user.gps_lat) if current_user.gps_lat else 0.0)
    farmer_lng = lng or (float(current_user.gps_lng) if current_user.gps_lng else 0.0)

    promoter_user_id = await _get_promoter(db, subscription_id, PromoterType.DEALER)

    # Accept both spellings (FERTILISER, FERTILIZER) — the rest of the
    # platform is mixed and the Orders V2 redesign standardises on
    # FERTILIZER, but legacy callers still send FERTILISER.
    # 2026-10-06 — order_type now maps to a LIST of acceptable
    # sell_categories, matching the union/dealer-mental-model the
    # product owner treats as atomic. "SEED" historically matched
    # only "SEEDS"; nurseries that sell live transplants only tick
    # "SEEDLINGS" in Shop Profile and were previously excluded from
    # every seed-stage recipient list. User direction 2026-10-06
    # treats Seeds + Seedlings as a single category — on seed
    # variety-details surfaces (informational) and on seed order
    # picker (nurseries can decline if they can't fulfil).
    category_map: dict[str, list[str]] = {
        "PESTICIDE": ["PESTICIDES"],
        "FERTILISER": ["FERTILISERS"],
        "FERTILIZER": ["FERTILISERS"],
        "SEED": ["SEEDS", "SEEDLINGS"],
    }
    required_cats = category_map.get((order_type or "").upper()) if order_type else None

    # Pre-compute the onboarded-dealer allow-list for the brand-lock
    # case. Cheaper than calling `_is_dealer_onboarded_by_client` per
    # dealer in the loop below (which would issue one query per row).
    #
    # 2026-09-17 — Advisory-Only Mode also filters to the sub's client's
    # onboarded dealers. The tile is positioned as "Nearby Dealers" but
    # its purpose in advisory-only is to PROMOTE the client's own
    # dealers (universities, KVKs surfacing their vetted retail network).
    # Without this scope, farmers would see random unrelated dealers.
    # Empty list is fine — the tile disappears rather than misleading.
    # Traditional flow (no advisory_only_mode) unchanged: still returns
    # all nearby dealers with matching sell_categories so the order-
    # picker keeps working.
    onboarded_dealer_ids: Optional[set[str]] = None
    scope_client_id = brand_lock_client_id or (
        sub.client_id if sub.advisory_only_mode else None
    )
    if scope_client_id:
        from app.modules.clients.models import ClientPromoter
        onboarded_rows = (await db.execute(
            select(ClientPromoter.user_id).where(
                ClientPromoter.client_id == scope_client_id,
                ClientPromoter.promoter_type == "DEALER",
                ClientPromoter.status == "ACTIVE",
            )
        )).scalars().all()
        onboarded_dealer_ids = set(onboarded_rows)

    # Training Dealer EXCLUSIVITY (2026-08-09): when the sub is on a
    # training-child client and the CA has designated a Training Dealer,
    # the picker returns ONLY that dealer — the whole point of the slot
    # is to isolate training orders from the client's real dealers. If
    # no Training Dealer is designated, we fall through to the normal
    # picker (onboarded real dealers) and training orders route through
    # them like today — the "Training" pill in the dealer PWA already
    # marks them as training.
    training_dealer_user_id: Optional[str] = None
    if sub.client_id != brand_lock_client_id and sub.client_id:
        from app.modules.clients.models import Client as _Client
        training_dealer_user_id = (await db.execute(
            select(_Client.training_dealer_user_id)
            .where(_Client.id == sub.client_id, _Client.is_training == True)  # noqa: E712
        )).scalar_one_or_none()

    if training_dealer_user_id:
        td_profile = (await db.execute(
            select(DealerProfile).where(DealerProfile.user_id == training_dealer_user_id)
        )).scalar_one_or_none()
        if td_profile and td_profile.shop_gps_lat and td_profile.shop_gps_lng:
            td_user = (await db.execute(
                select(User).where(User.id == training_dealer_user_id)
            )).scalar_one_or_none()
            if td_user:
                dist = _haversine_sub(
                    farmer_lat, farmer_lng,
                    float(td_profile.shop_gps_lat), float(td_profile.shop_gps_lng),
                )
                return [{
                    "user_id": td_user.id,
                    "name": td_user.name,
                    "phone": td_user.phone,
                    "shop_name": td_profile.shop_name,
                    "shop_address": td_profile.shop_address,
                    "shop_photo_url": td_profile.shop_photo_url,
                    "sell_categories": td_profile.sell_categories or [],
                    "distance_km": round(dist, 1),
                    "is_promoter": td_user.id == promoter_user_id,
                    "is_training_dealer": True,
                    "shop_gps_lat": float(td_profile.shop_gps_lat),
                    "shop_gps_lng": float(td_profile.shop_gps_lng),
                }]
        # Rare: Training Dealer id set but their profile is gone or
        # missing GPS — fall through to the normal picker so the farmer
        # isn't stuck with an empty list.

    # 2026-09-08 — Waive shop GPS gate for training subs. Same
    # rationale as the facilitator picker below.
    is_training_sub_row = (await db.execute(
        select(Client.is_training).where(Client.id == sub.client_id)
    )).scalar_one_or_none()
    is_training_sub = bool(is_training_sub_row)
    profiles = (await db.execute(select(DealerProfile))).scalars().all()
    results = []
    for profile in profiles:
        if required_cats and not (set(required_cats) & set(profile.sell_categories or [])):
            continue
        if onboarded_dealer_ids is not None and profile.user_id not in onboarded_dealer_ids:
            continue
        gps_ok = bool(profile.shop_gps_lat and profile.shop_gps_lng)
        if not gps_ok and not is_training_sub:
            continue
        dist = _haversine_sub(farmer_lat, farmer_lng,
                              float(profile.shop_gps_lat), float(profile.shop_gps_lng)) if gps_ok else 0.0
        dealer = (await db.execute(select(User).where(User.id == profile.user_id))).scalar_one_or_none()
        if dealer:
            results.append({
                "user_id": dealer.id,
                "name": dealer.name,
                "phone": dealer.phone,
                "shop_name": profile.shop_name,
                "shop_address": profile.shop_address,
                "shop_photo_url": profile.shop_photo_url,
                "sell_categories": profile.sell_categories or [],
                "distance_km": round(dist, 1),
                "is_promoter": dealer.id == promoter_user_id,
                "is_training_dealer": False,
                "shop_gps_lat": float(profile.shop_gps_lat) if gps_ok else None,
                "shop_gps_lng": float(profile.shop_gps_lng) if gps_ok else None,
            })

    # Promoter > distance. (Training Dealer exclusivity is handled
    # by the early return above, so this sort never mixes the two.)
    results.sort(key=lambda x: (
        0 if x["is_promoter"] else 1,
        x["distance_km"],
    ))
    return results[:5]


@router.get("/farmer/subscriptions/{subscription_id}/nearby-facilitators")
async def nearby_facilitators_for_farmer(
    subscription_id: str,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Returns up to 5 nearest ONBOARDED facilitators for the sub's
    client, with the pinned Promoter first. Non-onboarded facilitators
    are excluded — the picker is a reference list of vetted recipients
    for the order's client."""
    from app.modules.clients.models import ClientPromoter
    from app.modules.coaching.service import get_coaching_student_for_workspace
    from app.services.training import resolve_package_client_id
    sub = (await db.execute(
        select(Subscription).where(
            Subscription.id == subscription_id,
            Subscription.farmer_user_id == current_user.id,
        )
    )).scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")

    farmer_lat = lat or (float(current_user.gps_lat) if current_user.gps_lat else 0.0)
    farmer_lng = lng or (float(current_user.gps_lng) if current_user.gps_lng else 0.0)

    promoter_user_id = await _get_promoter(db, subscription_id, PromoterType.FACILITATOR)

    # Coaching Sandbox — if this is a coaching workspace, return
    # ONLY the student (if they've onboarded themselves as a
    # facilitator). Don't gate on User.gps_lat/lng — students often
    # haven't completed location setup and distance is meaningless
    # when there's only one recipient. Real farmers hit the standard
    # onboarded-facilitator query below (unchanged).
    coaching_ctx = await get_coaching_student_for_workspace(db, sub.client_id)
    if coaching_ctx is not None:
        _student, student_user = coaching_ctx
        # Must have an ACTIVE FACILITATOR ClientPromoter row at
        # the workspace — this is the "onboarded" gate.
        cp_exists = (await db.execute(
            select(ClientPromoter.id).where(
                ClientPromoter.client_id == sub.client_id,
                ClientPromoter.user_id == student_user.id,
                ClientPromoter.promoter_type == "FACILITATOR",
                ClientPromoter.status == "ACTIVE",
            ).limit(1)
        )).scalar_one_or_none()
        if cp_exists is None:
            return []
        gps_ok = bool(student_user.gps_lat and student_user.gps_lng)
        dist = _haversine_sub(
            farmer_lat, farmer_lng,
            float(student_user.gps_lat), float(student_user.gps_lng),
        ) if gps_ok else 0.0
        return [{
            "user_id": student_user.id,
            "name": student_user.name,
            "phone": student_user.phone,
            "distance_km": round(dist, 1),
            "is_promoter": True,
            "gps_lat": float(student_user.gps_lat) if gps_ok else None,
            "gps_lng": float(student_user.gps_lng) if gps_ok else None,
        }]

    # Training subs inherit the parent's onboarded facilitators.
    effective_client_id = await resolve_package_client_id(db, sub.client_id)
    onboarded_ids = set((await db.execute(
        select(ClientPromoter.user_id).where(
            ClientPromoter.client_id == effective_client_id,
            ClientPromoter.promoter_type == "FACILITATOR",
            ClientPromoter.status == "ACTIVE",
        )
    )).scalars().all())
    if not onboarded_ids:
        return []

    # 2026-09-08 — Waive GPS gate for training subs. Training
    # participants often skip GPS setup (they log in at events
    # from someone else's phone; the facilitator persona might
    # be the same user as the farmer). Anchor: IDF facilitator
    # Raghu (+916361748007) — real ACTIVE FACILITATOR at IDF —
    # was silently dropped from Raghu-farmer's training sub
    # picker because his User.gps_lat/lng were NULL.
    is_training_sub = effective_client_id != sub.client_id

    facilitators = (await db.execute(
        select(User).where(User.id.in_(onboarded_ids))
    )).scalars().all()
    results = []
    for fac in facilitators:
        gps_ok = bool(fac.gps_lat and fac.gps_lng)
        if not gps_ok and not is_training_sub:
            continue
        dist = _haversine_sub(farmer_lat, farmer_lng,
                              float(fac.gps_lat), float(fac.gps_lng)) if gps_ok else 0.0
        results.append({
            "user_id": fac.id,
            "name": fac.name,
            "phone": fac.phone,
            "distance_km": round(dist, 1),
            "is_promoter": fac.id == promoter_user_id,
            "gps_lat": float(fac.gps_lat) if gps_ok else None,
            "gps_lng": float(fac.gps_lng) if gps_ok else None,
        })

    results.sort(key=lambda x: (0 if x["is_promoter"] else 1, x["distance_km"]))
    return results[:5]


# ── Farmer: Brands screen (Advisory-Only Mode) ────────────────────────────────

@router.get("/farmer/subscriptions/{subscription_id}/practices/{practice_id}/brands")
async def get_practice_brands_farmer(
    subscription_id: str,
    practice_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Farmer-facing brand-catalog listing for a specific recommended
    input. Powers the Advisory-Only Mode Brands button on the advisory
    screen (fertilisers/pesticides). Refuses if the subscription is
    not in advisory_only_mode — traditional subs use the brand-lock
    order flow instead.

    Data source is the same Cosh catalog that drives the dealer's
    brand-picker via `bl07_brand_options.get_brand_options`. For the
    farmer view, we flatten the grouped result into a single list —
    the farmer has no dealer-preference concept, and no OR-group
    auto-close mechanics apply here.

    Response shape:
      {
        "is_locked": bool,
        "locked_brand_name": str | null,   # only when is_locked=True
        "brands": [{name, manufacturer}, ...],
        "client_name": str,                 # for the disclaimer footer
      }
    """
    from app.services.bl07_brand_options import get_brand_options

    sub = (await db.execute(
        select(Subscription).where(
            Subscription.id == subscription_id,
            Subscription.farmer_user_id == current_user.id,
        )
    )).scalar_one_or_none()
    if sub is None:
        raise HTTPException(status_code=404, detail="Subscription not found")
    if not sub.advisory_only_mode:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "brands_screen_advisory_only",
                "message": (
                    "The Brands screen is only available for advisory-only "
                    "subscriptions."
                ),
            },
        )

    # Client name for the disclaimer footer.
    client = (await db.execute(
        select(Client).where(Client.id == sub.client_id)
    )).scalar_one_or_none()
    client_name = (client.display_name or client.full_name) if client else ""

    # Reuse the dealer-side query. Passing farmer_user_id yields zero
    # DealerRelationship rows → every brand lands in group_other, which
    # we then flatten. Preferred/manufacturer scoring is meaningless
    # for a farmer, so we drop it.
    result = await get_brand_options(
        db, practice_id, current_user.id,
        lang=current_user.language_code or "en",
    )
    if result.is_locked:
        return {
            "is_locked": True,
            "locked_brand_name": result.locked_brand_name,
            "brands": [
                {"name": result.locked_brand_name, "manufacturer": None}
            ] if result.locked_brand_name else [],
            "client_name": client_name,
        }
    flat = []
    for grp in (result.group_recommended, result.group_my, result.group_other):
        for opt in (grp or []):
            # v2 (2026-09-22) — cosh_id added so the purchase-brand
            # picker can record `purchased_brand_cosh_id` on the ack.
            # Existing readers ignore the extra field (JSON additive).
            flat.append({
                "cosh_id": opt.cosh_id,
                "name": opt.name,
                "manufacturer": opt.manufacturer,
            })
    # Sort alphabetically by brand name for a stable, unbiased order.
    flat.sort(key=lambda b: (b["name"] or "").lower())
    # v1.9.2 (2026-09-17) — resolve the practice's chemistry pieces
    # (Common Name / AI concentration / Formulation) so the PWA can
    # render them at the TOP of the Brands page. Every brand on the
    # filtered list shares these values by definition; showing them
    # per row was redundant. See feedback on symbol/repetition avoidance.
    chemistry = await _resolve_practice_chemistry(
        db, practice_id, current_user.language_code or "en",
    )
    # v2 Checkbox 3 follow-up (2026-09-22) — resolve the SE's
    # recommended brand (BRAND_NAME element on the practice, when
    # present and non-locked) so the Brands screen can highlight it
    # at the top ("Recommended by [Client]: [Brand] by [Manufacturer]").
    # Frontend uses the same info to power the "not locked, may
    # substitute" note.
    from app.modules.advisory.models import Element
    from app.modules.orders.models import BrandLookupCache
    from app.services.i18n_cosh import pick_translation
    brand_el = (await db.execute(
        select(Element).where(
            Element.practice_id == practice_id,
            Element.element_type == "BRAND_NAME",
        )
    )).scalars().first()
    recommended_brand_name: str | None = None
    recommended_manufacturer_name: str | None = None
    if brand_el and brand_el.cosh_ref:
        lang = current_user.language_code or "en"
        row = (await db.execute(
            select(
                BrandLookupCache.trade_name,
                BrandLookupCache.trade_name_translations,
                BrandLookupCache.manufacturer_name,
                BrandLookupCache.manufacturer_translations,
            ).where(BrandLookupCache.trade_name_cosh_id == brand_el.cosh_ref)
        )).first()
        if row:
            tn_en, tn_tr, mfr_en, mfr_tr = row
            if tn_en:
                recommended_brand_name = pick_translation(tn_tr or {}, lang, tn_en)
            if mfr_en:
                recommended_manufacturer_name = pick_translation(mfr_tr or {}, lang, mfr_en)
    # 2026-09-27 — past-window flag drives the Brands screen's
    # read-only mode. Look up the practice's TL and check whether
    # today is >= its half-open exclusive to_date. Uses the frozen
    # snapshot first (so mid-season TL edits by the SE don't shift
    # what the farmer sees); falls back to the live master. False
    # when the TL / subscription lacks anchoring info.
    past_window = False
    try:
        from app.modules.subscriptions.snapshot_models import LockedTimelineSnapshot
        from app.modules.subscriptions.models import TriggeredCHAEntry
        from app.services.snapshot_render import (
            cca_calendar_dates, cha_calendar_dates, metadata_from_content,
        )

        tl_row = (await db.execute(
            select(Timeline).join(
                Practice, Practice.timeline_id == Timeline.id,
            ).where(Practice.id == practice_id)
        )).scalars().first()
        if tl_row is not None:
            # 2026-10-06 — Branch on CHA vs CCA. A Timeline attached to
            # an SP / PG / standard_response is a CHA/QA timeline; its
            # window anchors to the TriggeredCHAEntry.triggered_at (NOT
            # crop_start) and its frozen snapshot has source=SP/PG/QA
            # (NOT CCA). Pre-fix this branch hardcoded source="CCA" and
            # fell through to `cca_calendar_dates(meta, crop_start)`
            # which has no handler for from_type="DAYS_AFTER_DETECTION"
            # — returned (crop_start, crop_start) and made every CHA
            # practice look past-window the moment crop_start passed.
            # Advisory page `_today_advisory_for_user` already handles
            # CHAs correctly via `cha_calendar_dates`; this bug only
            # bit the Brands tap-through on CHA practices.
            tcha = (await db.execute(
                select(TriggeredCHAEntry).where(
                    TriggeredCHAEntry.subscription_id == sub.id,
                    TriggeredCHAEntry.status == "ACTIVE",
                    TriggeredCHAEntry.recommendation_id.in_([
                        rid for rid in (
                            tl_row.sp_recommendation_id,
                            tl_row.pg_recommendation_id,
                            tl_row.standard_response_id,
                        ) if rid
                    ]),
                )
            )).scalars().first() if any((
                tl_row.sp_recommendation_id,
                tl_row.pg_recommendation_id,
                tl_row.standard_response_id,
            )) else None

            today_d = date.today()
            if tcha is not None:
                # CHA/QA path — snapshot source matches the trigger
                # type; window anchors to triggered_at.
                snap = (await db.execute(
                    select(LockedTimelineSnapshot).where(
                        LockedTimelineSnapshot.subscription_id == sub.id,
                        LockedTimelineSnapshot.lineage_id == tl_row.lineage_id,
                        LockedTimelineSnapshot.source == tcha.recommendation_type,
                    )
                )).scalars().first()
                if snap is not None:
                    meta = metadata_from_content(snap.content)
                else:
                    meta = metadata_from_content({"timeline": {
                        "from_type": tl_row.from_type,
                        "from_value": int(tl_row.from_value),
                        "to_value": int(tl_row.to_value),
                    }})
                triggered_d = (
                    tcha.triggered_at.date()
                    if hasattr(tcha.triggered_at, "date")
                    else tcha.triggered_at
                )
                _, to_d = cha_calendar_dates(meta, triggered_d)
                past_window = today_d >= to_d
            elif sub.crop_start_date is not None:
                # CCA path — snapshot source=CCA; window anchors to
                # crop_start.
                snap = (await db.execute(
                    select(LockedTimelineSnapshot).where(
                        LockedTimelineSnapshot.subscription_id == sub.id,
                        LockedTimelineSnapshot.lineage_id == tl_row.lineage_id,
                        LockedTimelineSnapshot.source == "CCA",
                    )
                )).scalars().first()
                if snap is not None:
                    meta = metadata_from_content(snap.content)
                else:
                    meta = metadata_from_content({"timeline": {
                        "from_type": tl_row.from_type,
                        "from_value": int(tl_row.from_value),
                        "to_value": int(tl_row.to_value),
                    }})
                # 2026-09-28 — normalise crop_start_date to `date`; some
                # subs store it as datetime and the type propagates
                # through cca_calendar_dates, breaking the >= compare
                # further down. Same fix pattern as _upsert_practice_ack.
                crop_start = (
                    sub.crop_start_date.date()
                    if hasattr(sub.crop_start_date, 'date')
                    else sub.crop_start_date
                )
                _, to_d = cca_calendar_dates(meta, crop_start, today_d)
                past_window = today_d >= to_d
    except Exception:
        # Never let a diagnostic lookup break brand rendering.
        past_window = False

    return {
        "is_locked": False,
        "locked_brand_name": None,
        "brands": flat,
        "client_name": client_name,
        "recommended_brand_name": recommended_brand_name,
        "recommended_manufacturer_name": recommended_manufacturer_name,
        "past_window": past_window,
        **chemistry,
    }


@router.get(
    "/farmer/subscriptions/{subscription_id}"
    "/practices/{practice_id}/npk-brands",
)
async def get_practice_npk_brands_farmer(
    subscription_id: str,
    practice_id: str,
    picked_mixed_cosh_id: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Farmer-facing NPK brands flow for Advisory-Only Mode. Mirrors
    the dealer's `/dealer/orders/{oid}/items/{iid}/npk-options` shape
    for the two NPK dosage L2 types (CHEMICAL_FERTILIZERS_NPK_DOSAGES,
    FERTIGATION_NPK_DOSAGES) where the SE authored elemental N/P/K
    numbers rather than a specific product. Delegates to the shared
    `resolve_npk_options` resolver so dealer and farmer paths can't
    drift agronomically.

    Call pattern (same as dealer):
      1. GET without `picked_mixed_cosh_id` → shows ranked Mixed list
         + full enabled_straights (gap = full dose).
      2. Farmer taps a Mixed → GET with that cosh_id → straights now
         show only what's needed for the remaining gap.
      3. Farmer taps a specific common name on either list → calls
         `/npk-trade-names` below for branded options.

    Response shape matches the dealer endpoint. `applications_
    multiplier` is always 1 here — Advisory-Only Mode is per-
    application viewing, not a procurement total (farmer buys their
    own volume; no PO is created). Fertigation flag still signals
    water-soluble filtering to the engine.

    Auth: subscription must belong to current_user; subscription must
    be in advisory_only_mode. Non-NPK practices return 400.
    """
    from app.services.npk_options import NPK_L2_TYPES, resolve_npk_options

    sub = (await db.execute(
        select(Subscription).where(
            Subscription.id == subscription_id,
            Subscription.farmer_user_id == current_user.id,
        )
    )).scalar_one_or_none()
    if sub is None:
        raise HTTPException(status_code=404, detail="Subscription not found")
    if not sub.advisory_only_mode:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "brands_screen_advisory_only",
                "message": (
                    "The NPK Brands screen is only available for "
                    "advisory-only subscriptions."
                ),
            },
        )
    practice = (await db.execute(
        select(Practice).where(Practice.id == practice_id)
    )).scalar_one_or_none()
    if practice is None:
        raise HTTPException(status_code=404, detail="Practice not found")
    if practice.l2_type not in NPK_L2_TYPES:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "not_an_npk_practice",
                "message": "This practice is not an NPK dosage practice.",
            },
        )
    return await resolve_npk_options(
        db, practice,
        picked_mixed_cosh_id=picked_mixed_cosh_id,
        applications_multiplier=1,
    )


@router.get(
    "/farmer/subscriptions/{subscription_id}"
    "/practices/{practice_id}/npk-trade-names",
)
async def get_practice_npk_trade_names_farmer(
    subscription_id: str,
    practice_id: str,
    common_name_cosh_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Trade names available for a picked NPK common name — farmer
    view. Mirrors the dealer's `/dealer/orders/{oid}/items/{iid}/
    npk-trade-names` shape but returns a flat list (farmer has no
    "my brands" / dealership grouping). Branded options come from
    the same Cosh walk as the dealer path.

    Auth: subscription must belong to current_user; subscription must
    be in advisory_only_mode. Non-NPK practices return 400.
    """
    from app.services.npk_options import NPK_L2_TYPES
    from app.services.npk_trade_names import (
        trade_names_for_chemical_npk,
        trade_names_for_fertigation_npk,
    )

    sub = (await db.execute(
        select(Subscription).where(
            Subscription.id == subscription_id,
            Subscription.farmer_user_id == current_user.id,
        )
    )).scalar_one_or_none()
    if sub is None:
        raise HTTPException(status_code=404, detail="Subscription not found")
    if not sub.advisory_only_mode:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "brands_screen_advisory_only",
                "message": (
                    "The NPK Brands screen is only available for "
                    "advisory-only subscriptions."
                ),
            },
        )
    practice = (await db.execute(
        select(Practice).where(Practice.id == practice_id)
    )).scalar_one_or_none()
    if practice is None:
        raise HTTPException(status_code=404, detail="Practice not found")
    if practice.l2_type not in NPK_L2_TYPES:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "not_an_npk_practice",
                "message": "This practice is not an NPK dosage practice.",
            },
        )

    fertigation = practice.l2_type == "FERTIGATION_NPK_DOSAGES"
    lang = current_user.language_code or "en"
    if fertigation:
        rows = await trade_names_for_fertigation_npk(
            db, common_name_cosh_id, lang=lang,
        )
    else:
        rows = await trade_names_for_chemical_npk(
            db, common_name_cosh_id, lang=lang,
        )
    return {
        "common_name_cosh_id": common_name_cosh_id,
        "fertigation": fertigation,
        "trade_names": [
            {
                "cosh_id": tn_id,
                "name": name,
                "manufacturer_cosh_id": mfr,
            }
            for tn_id, name, mfr in rows
        ],
    }


# ── NPK Dosage per-brand purchase records (2026-10-30) ────────────────────


_NPK_PURCHASE_ROLES = {"MIXED", "STRAIGHT_N", "STRAIGHT_P", "STRAIGHT_K"}
_NPK_MATCH_TARGETS = {"N", "P", "K"}


@router.get(
    "/farmer/subscriptions/{subscription_id}"
    "/practices/{practice_id}/npk-purchases",
)
async def list_npk_purchases(
    subscription_id: str,
    practice_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List all per-brand purchase records the farmer has made against
    this NPK Dosage practice, each enriched with the computed kg to
    apply across their farm area ("Apply ~X kg of [brand] for your N
    acres"). `apply_kg` is null when any input (farm_area_acres,
    Cosh concentration, match_target) is unresolvable — PWA renders
    only the brand line in that case."""
    from app.modules.subscriptions.models import NpkDosagePurchase
    from app.services.npk_purchase_qty import compute_apply_kg

    sub = (await db.execute(
        select(Subscription).where(
            Subscription.id == subscription_id,
            Subscription.farmer_user_id == current_user.id,
        )
    )).scalar_one_or_none()
    if sub is None:
        raise HTTPException(status_code=404, detail="Subscription not found")

    rows = (await db.execute(
        select(NpkDosagePurchase).where(
            NpkDosagePurchase.subscription_id == subscription_id,
            NpkDosagePurchase.practice_id == practice_id,
            NpkDosagePurchase.farmer_user_id == current_user.id,
        ).order_by(NpkDosagePurchase.created_at)
    )).scalars().all()

    # area_acres kept in the response for backwards compat with the
    # earlier shape (acre-only subscriptions). scope_text is the
    # authoritative label the PWA renders — includes "N acres" OR
    # "N plants" depending on the practice's authoring unit.
    area = (
        float(sub.farm_area_acres)
        if sub.farm_area_acres is not None else None
    )
    out = []
    for r in rows:
        # Free-text brands never compute an apply quantity (no
        # concentration data). compute_apply_kg handles this by
        # returning None, so the UI just shows the brand + photo.
        result = (
            None if r.source == "FARMER_ENTERED"
            else await compute_apply_kg(db, r)
        )
        apply_kg = (round(result["apply_kg"], 2)
                    if result and result.get("apply_kg") is not None
                    else None)
        scope_text = result.get("scope_text") if result else None
        out.append({
            "id": r.id,
            "trade_name_cosh_id": r.trade_name_cosh_id,
            "trade_name_display": r.trade_name_display,
            "common_name_cosh_id": r.common_name_cosh_id,
            "product_role": r.product_role,
            "match_target": r.match_target,
            "source": r.source,
            "photo_url": r.photo_url,
            "apply_kg": apply_kg,
            "scope_text": scope_text,
            "area_acres": area,
            "created_at": r.created_at,
        })
    return {"purchases": out}


@router.post(
    "/farmer/subscriptions/{subscription_id}"
    "/practices/{practice_id}/npk-purchases",
    status_code=201,
)
async def create_npk_purchase(
    subscription_id: str,
    practice_id: str,
    body: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Record that the farmer has bought a specific brand against this
    NPK Dosage practice.

    Body shape:
      {
        "common_name_cosh_id": "<...>",
        "trade_name_cosh_id":  "<...>",
        "trade_name_display":  "<brand name as rendered>",
        "product_role":        "MIXED" | "STRAIGHT_N" | "STRAIGHT_P" | "STRAIGHT_K",
        "match_target":        "N" | "P" | "K"   # required when product_role=MIXED
      }

    Idempotent on (practice_id, farmer_user_id, trade_name_cosh_id)
    via unique constraint — a duplicate POST returns 409 with the
    existing row's id so the PWA can tick the brand as already-bought."""
    from app.modules.subscriptions.models import NpkDosagePurchase
    from app.services.npk_options import NPK_L2_TYPES

    sub = (await db.execute(
        select(Subscription).where(
            Subscription.id == subscription_id,
            Subscription.farmer_user_id == current_user.id,
        )
    )).scalar_one_or_none()
    if sub is None:
        raise HTTPException(status_code=404, detail="Subscription not found")
    if not sub.advisory_only_mode:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "advisory_only_only",
                "message": (
                    "NPK purchase records are only recorded for "
                    "advisory-only subscriptions."
                ),
            },
        )
    practice = (await db.execute(
        select(Practice).where(Practice.id == practice_id)
    )).scalar_one_or_none()
    if practice is None:
        raise HTTPException(status_code=404, detail="Practice not found")
    if practice.l2_type not in NPK_L2_TYPES:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "not_an_npk_practice",
                "message": "This practice is not an NPK dosage practice.",
            },
        )

    role = (body.get("product_role") or "").strip()
    if role not in _NPK_PURCHASE_ROLES:
        raise HTTPException(status_code=422, detail="product_role invalid")
    match_target = (body.get("match_target") or "").strip() or None
    if role == "MIXED":
        if match_target not in _NPK_MATCH_TARGETS:
            raise HTTPException(
                status_code=422,
                detail="match_target (N/P/K) required for MIXED role",
            )
    else:
        match_target = None  # ignore any sent value for Straights

    source = (body.get("source") or "COSH").strip().upper()
    if source not in {"COSH", "FARMER_ENTERED"}:
        raise HTTPException(status_code=422, detail="source invalid")

    cn_id = (body.get("common_name_cosh_id") or "").strip()
    tn_id = (body.get("trade_name_cosh_id") or "").strip()
    tn_display = (body.get("trade_name_display") or "").strip()
    photo_url = (body.get("photo_url") or "").strip() or None

    if source == "COSH":
        # Catalogued brand picked from the Brands drilldown — all three
        # Cosh refs required.
        if not (cn_id and tn_id and tn_display):
            raise HTTPException(
                status_code=422,
                detail="common_name_cosh_id, trade_name_cosh_id, trade_name_display required",
            )
        # Idempotent on the brand.
        existing = (await db.execute(
            select(NpkDosagePurchase).where(
                NpkDosagePurchase.practice_id == practice_id,
                NpkDosagePurchase.farmer_user_id == current_user.id,
                NpkDosagePurchase.trade_name_cosh_id == tn_id,
            )
        )).scalar_one_or_none()
        if existing is not None:
            return {"id": existing.id, "duplicate": True}
        row = NpkDosagePurchase(
            subscription_id=subscription_id,
            practice_id=practice_id,
            farmer_user_id=current_user.id,
            common_name_cosh_id=cn_id or None,
            trade_name_cosh_id=tn_id or None,
            trade_name_display=tn_display[:200],
            product_role=role,
            match_target=match_target,
            source="COSH",
            photo_url=photo_url,
        )
    else:
        # FARMER_ENTERED — free-text brand not in Cosh. Only
        # trade_name_display + photo (optional) matter; Cosh refs stay
        # NULL. Also open a MissingBrandReport so SA can later add the
        # brand to Cosh (same table the pesticide-side free-text flow
        # uses; source='FARMER' distinguishes origin).
        if not tn_display:
            raise HTTPException(
                status_code=422,
                detail="trade_name_display required for FARMER_ENTERED",
            )
        row = NpkDosagePurchase(
            subscription_id=subscription_id,
            practice_id=practice_id,
            farmer_user_id=current_user.id,
            common_name_cosh_id=None,
            trade_name_cosh_id=None,
            trade_name_display=tn_display[:200],
            product_role=role,
            match_target=match_target,
            source="FARMER_ENTERED",
            photo_url=photo_url,
        )
        try:
            from app.modules.orders.models import MissingBrandReport
            report = MissingBrandReport(
                dealer_user_id=current_user.id,
                brand_name_reported=tn_display[:500],
                photos=[photo_url] if photo_url else [],
                source="FARMER",
                l1_type="FERTILIZER",
                l2_practice=practice.l2_type,
            )
            db.add(report)
        except Exception as _e:
            import logging as _logging
            _logging.getLogger(__name__).warning(
                f"MissingBrandReport (farmer NPK free-text) write failed: {_e}"
            )

    db.add(row)
    await db.commit()
    await db.refresh(row)
    return {"id": row.id, "duplicate": False}


@router.delete(
    "/farmer/subscriptions/{subscription_id}"
    "/practices/{practice_id}/npk-purchases/{purchase_id}",
    status_code=204,
)
async def delete_npk_purchase(
    subscription_id: str,
    practice_id: str,
    purchase_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Farmer removes a brand from their purchase record for this
    practice (e.g., they changed their mind before actually buying)."""
    from app.modules.subscriptions.models import NpkDosagePurchase

    row = (await db.execute(
        select(NpkDosagePurchase).where(
            NpkDosagePurchase.id == purchase_id,
            NpkDosagePurchase.practice_id == practice_id,
            NpkDosagePurchase.subscription_id == subscription_id,
            NpkDosagePurchase.farmer_user_id == current_user.id,
        )
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Purchase record not found")
    await db.delete(row)
    await db.commit()
    return


@router.get("/practices/{practice_id}/brands")
async def get_practice_brands_author(
    practice_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Advisory-Only v1.10 (2026-09-17) — SE / CA / CM view of the
    filtered Cosh brand catalog for a practice they've authored. Uses
    the same strict filter (Common Name + AI% + Formulation) as the
    farmer's Brands page, so package authors can verify their preferred
    brands are in the Cosh catalog for the exact chemistry they picked,
    and can report gaps to the RootsTalk team.

    Auth: SA / CM (unconditional) OR SE / CA / CM-EDIT of the
    package's client. Global-package practices are visible to SA / CM
    only. Empty brand list surfaces as-is — that IS the actionable
    feedback ("nothing for this chemistry, please add").
    """
    from app.modules.advisory.models import (
        Practice, Package, Timeline, SPRecommendation, PGRecommendation,
    )
    from app.modules.advisory.router import (
        _assert_sa_or_cm, _assert_can_view_client_advisory,
    )
    from app.services.bl07_brand_options import get_brand_options
    from fastapi import HTTPException

    # Practice → Timeline → polymorphic parent → client_id.
    # Timeline is UCAT-polymorphic (Batch 39O): exactly one of
    # package_id / sp_recommendation_id / pg_recommendation_id /
    # standard_response_id is set. Pre-2026-12-04 this endpoint only
    # handled Package — SP/PG/SR practices 404'd with "Package not
    # found". Phase 3's Advisory Library lands users in SP flows
    # where they need Brands too.
    practice = (await db.execute(
        select(Practice).where(Practice.id == practice_id)
    )).scalar_one_or_none()
    if practice is None:
        raise HTTPException(status_code=404, detail="Practice not found")
    timeline = (await db.execute(
        select(Timeline).where(Timeline.id == practice.timeline_id)
    )).scalar_one_or_none()
    if timeline is None:
        raise HTTPException(status_code=404, detail="Timeline not found")

    # Resolve parent → client_id for the auth check.
    parent_client_id: Optional[str] = None
    if timeline.package_id:
        package = (await db.execute(
            select(Package).where(Package.id == timeline.package_id)
        )).scalar_one_or_none()
        if package is None:
            raise HTTPException(status_code=404, detail="Package not found")
        parent_client_id = package.client_id
    elif timeline.sp_recommendation_id:
        sp = (await db.execute(
            select(SPRecommendation).where(
                SPRecommendation.id == timeline.sp_recommendation_id,
            )
        )).scalar_one_or_none()
        if sp is None:
            raise HTTPException(
                status_code=404, detail="SP recommendation not found",
            )
        parent_client_id = sp.client_id
    elif timeline.pg_recommendation_id:
        pg = (await db.execute(
            select(PGRecommendation).where(
                PGRecommendation.id == timeline.pg_recommendation_id,
            )
        )).scalar_one_or_none()
        if pg is None:
            raise HTTPException(
                status_code=404, detail="PG recommendation not found",
            )
        parent_client_id = pg.client_id
    else:
        # standard_response_id or dangling Timeline — allow SA/CM only.
        parent_client_id = None

    # Auth: try SA/CM first (universal). If that fails, fall through
    # to client-scoped SE/CA/CM-EDIT check when the parent has a
    # client. Global / parentless practices allow SA/CM only.
    is_sa_or_cm = True
    try:
        await _assert_sa_or_cm(db, current_user)
    except HTTPException:
        is_sa_or_cm = False
    if not is_sa_or_cm:
        if not parent_client_id:
            raise HTTPException(
                status_code=403,
                detail={"code": "practice_brands_forbidden"},
            )
        await _assert_can_view_client_advisory(
            db, current_user.id, parent_client_id,
        )

    # Reuse the dealer-side query. SE users have no DealerRelationships,
    # so every brand lands in `group_other` — flatten to a single list.
    result = await get_brand_options(
        db, practice_id, current_user.id,
        lang=current_user.language_code or "en",
    )
    flat: list[dict] = []
    if result.is_locked:
        # Locked brand — return just the one.
        flat.append({
            "name": result.locked_brand_name,
            "manufacturer": None,
        })
    else:
        for grp in (result.group_recommended, result.group_my, result.group_other):
            for opt in (grp or []):
                flat.append({"name": opt.name, "manufacturer": opt.manufacturer})
        flat.sort(key=lambda b: (b["name"] or "").lower())

    chemistry = await _resolve_practice_chemistry(
        db, practice_id, current_user.language_code or "en",
    )
    return {
        "is_locked": result.is_locked,
        "locked_brand_name": result.locked_brand_name if result.is_locked else None,
        "brands": flat,
        **chemistry,
    }


async def _resolve_practice_chemistry(
    db: AsyncSession, practice_id: str, lang: str,
) -> dict:
    """v1.9.2 helper — load practice elements + resolve cascade
    cosh_refs to friendly display names for COMMON_NAME +
    AI_CONCENTRATION + FORMULATION + FORMULATION_AI_CONC. Returns a
    dict with 4 fields (any may be None). Used by the farmer Brands
    endpoint so the chemistry can render as a top-of-page identifier
    without repeating per row.
    """
    from app.modules.advisory.models import Element
    from app.modules.sync.models import CoshCoreItem
    from app.services.i18n_cosh import pick_translation

    elements = (await db.execute(
        select(Element).where(Element.practice_id == practice_id)
    )).scalars().all()

    def _find(type_name: str):
        return next(
            (e for e in elements
             if (e.element_type or "").upper() == type_name),
            None,
        )

    cn = _find("COMMON_NAME")
    ai = _find("AI_CONCENTRATION")
    fmt = _find("FORMULATION")
    combined = _find("FORMULATION_AI_CONC")

    # Batch-resolve cosh_ref UUIDs to friendly Cosh translations.
    cosh_ids: set[str] = set()
    for el in (cn, ai, fmt):
        if el and el.cosh_ref and _is_uuid(el.cosh_ref):
            cosh_ids.add(el.cosh_ref)
    resolved: dict[str, str] = {}
    if cosh_ids:
        cores = (await db.execute(
            select(CoshCoreItem).where(CoshCoreItem.cosh_id.in_(cosh_ids))
        )).scalars().all()
        for c in cores:
            label = pick_translation(c.translations or {}, lang, c.cosh_id)
            resolved[c.cosh_id] = label

    def _display(el) -> str | None:
        if el is None:
            return None
        if el.value and el.value.strip():
            return el.value.strip()
        if el.cosh_ref:
            return resolved.get(el.cosh_ref) or el.cosh_ref
        return None

    return {
        "practice_common_name": _display(cn),
        "practice_ai_display": _display(ai),
        "practice_formulation_display": _display(fmt),
        "practice_combined_display": _display(combined),
    }


# ── Farmer: Pre-start inputs (DBS practices + seed varieties) ─────────────────

@router.get("/farmer/subscriptions/{subscription_id}/pre-start-inputs")
async def get_pre_start_inputs(
    subscription_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Returns DBS (days before sowing) INPUT practices for pre-start ordering."""
    sub = (await db.execute(
        select(Subscription).where(
            Subscription.id == subscription_id,
            Subscription.farmer_user_id == current_user.id,
        )
    )).scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")

    tl_result = await db.execute(
        select(Timeline).where(
            Timeline.package_id == sub.package_id,
        )
    )
    timelines = tl_result.scalars().all()

    dbs_timelines = [tl for tl in timelines if tl.from_type.value == "DBS"]
    lang = current_user.language_code or "en"
    l2_name_loc = await _l2_name_loc_map(db, lang)

    out = []
    for tl in dbs_timelines:
        practices = (await db.execute(
            select(Practice).where(Practice.timeline_id == tl.id).order_by(Practice.display_order)
        )).scalars().all()
        input_practices = [p for p in practices if p.l0_type.value == "INPUT"]
        if input_practices:
            out.append({
                "timeline_id": tl.id,
                "timeline_name": tl.name,
                "days_before_sowing_from": tl.from_value,
                "days_before_sowing_to": tl.to_value,
                "practices": [
                    {
                        "id": p.id,
                        "l0_type": p.l0_type.value,
                        "l1_type": p.l1_type,
                        "l2_type": p.l2_type,
                        "l2_name_loc": l2_name_loc.get(p.l2_type or "") or None,
                        "display_order": p.display_order,
                    }
                    for p in input_practices
                ],
            })
    return out


# ── Farmer: Package authors (Crop Dashboard attribution) ────────────────────

@router.get("/farmer/subscriptions/{subscription_id}/authors")
async def get_package_authors_for_farmer(
    subscription_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Subject Experts credited on the farmer's package, in
    `display_order`. Name + designation + professional_profile joined
    from User (Batch D+E). Returns [] when the CA hasn't assigned any
    authors — the PWA hides the accordion in that case."""
    from app.modules.advisory.models import PackageAuthor
    sub = (await db.execute(
        select(Subscription).where(
            Subscription.id == subscription_id,
            Subscription.farmer_user_id == current_user.id,
        )
    )).scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")
    rows = (await db.execute(
        select(PackageAuthor, User)
        .join(User, User.id == PackageAuthor.user_id)
        .where(PackageAuthor.package_id == sub.package_id)
        .order_by(PackageAuthor.display_order, PackageAuthor.id)
    )).all()
    return [
        {
            "user_id": pa.user_id,
            "name": u.name,
            "designation": u.designation,
            "professional_profile": u.professional_profile,
            "display_order": pa.display_order,
        }
        for pa, u in rows
    ]


# ── Farmer: Missed items (expired practices) ──────────────────────────────────

@router.get("/farmer/subscriptions/{subscription_id}/missed-items")
async def get_missed_items(
    subscription_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Returns practices whose application window has fully passed."""
    sub = (await db.execute(
        select(Subscription).where(
            Subscription.id == subscription_id,
            Subscription.farmer_user_id == current_user.id,
        )
    )).scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")

    if not sub.crop_start_date:
        return []

    today = datetime.now(timezone.utc).date()
    crop_start = sub.crop_start_date.date() if hasattr(sub.crop_start_date, 'date') else sub.crop_start_date
    day_offset = (today - crop_start).days

    tl_result = await db.execute(
        select(Timeline).where(Timeline.package_id == sub.package_id)
    )
    timelines = tl_result.scalars().all()
    lang = current_user.language_code or "en"
    l2_name_loc = await _l2_name_loc_map(db, lang)

    missed = []
    for tl in timelines:
        is_missed = False
        window_end = None
        if tl.from_type.value == "DAS":
            if day_offset > tl.to_value:
                is_missed = True
                window_end = crop_start + timedelta(days=tl.to_value)
        elif tl.from_type.value == "DBS":
            # BL-17: DBS to=0 closes day BEFORE sowing — clamp upper bound.
            _tl_to = max(tl.to_value, 1)
            if day_offset > -_tl_to:
                is_missed = True
                window_end = crop_start - timedelta(days=_tl_to)

        if is_missed:
            practices = (await db.execute(
                select(Practice).where(Practice.timeline_id == tl.id).order_by(Practice.display_order)
            )).scalars().all()
            if practices:
                missed.append({
                    "timeline_id": tl.id,
                    "timeline_name": tl.name,
                    "from_type": tl.from_type.value,
                    "from_value": tl.from_value,
                    "to_value": tl.to_value,
                    "window_end": window_end,
                    "practices": [
                        {
                            "id": p.id,
                            "l0_type": p.l0_type.value,
                            "l1_type": p.l1_type,
                            "l2_type": p.l2_type,
                            "l2_name_loc": l2_name_loc.get(p.l2_type or "") or None,
                        }
                        for p in practices
                    ],
                })
    return missed


# ── Farmer: Expert setting (mode + available experts) ────────────────────────

@router.get("/farmer/subscriptions/{subscription_id}/expert-setting")
async def get_expert_setting(
    subscription_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Returns current expert preference + Promoter-Pundit if any + company's available pundits."""
    from app.modules.farmpundit.models import (
        FarmPunditPreference, FarmPunditProfile, ClientFarmPundit,
    )
    from app.modules.clients.models import ClientPromoter

    sub = await _get_subscription(db, subscription_id, current_user.id)

    # 1) Current preference (farmer's specific choice for this subscription)
    # PP V1 (2026-05-30): silent stale-override hiding. If the saved
    # preference no longer resolves to an ACTIVE Promoter-Pundit at
    # this Client (CA revoked PP, or F-P stepped down, or invitation
    # was withdrawn), the slot appears empty to the farmer and the
    # subscription quietly falls through to the pool. The farmer can
    # always type a new number. Re-typing the now-stale number returns
    # the 422 not_a_promoter_pundit message from set_pundit_preference.
    pref = (await db.execute(
        select(FarmPunditPreference).where(FarmPunditPreference.subscription_id == subscription_id)
    )).scalar_one_or_none()

    preferred_pundit = None
    if pref:
        # Eligibility gate — same shape as set_pundit_preference.
        from app.modules.farmpundit.models import ClientFarmPundit as _CFP
        from app.modules.clients.models import ClientPromoter as _CP
        eligible = (await db.execute(
            select(_CFP)
            .join(FarmPunditProfile, FarmPunditProfile.id == _CFP.pundit_id)
            .where(
                _CFP.pundit_id == pref.pundit_id,
                _CFP.client_id == sub.client_id,
                _CFP.role == "PROMOTER_PUNDIT",
                _CFP.status == "ACTIVE",
            )
        )).scalar_one_or_none()
        if eligible is not None:
            row = (await db.execute(
                select(FarmPunditProfile, User)
                .join(User, User.id == FarmPunditProfile.user_id)
                .where(FarmPunditProfile.id == pref.pundit_id)
            )).first()
            if row:
                profile, user_obj = row
                # Also gate on the upstream ClientPromoter binding —
                # if the F-P stepped down / was deactivated, the
                # ClientFarmPundit row may still exist but the
                # eligibility is gone.
                fp_still_active = (await db.execute(
                    select(_CP).where(
                        _CP.client_id == sub.client_id,
                        _CP.user_id == user_obj.id,
                        _CP.promoter_type == "FACILITATOR",
                        _CP.is_promoter == True,  # noqa: E712
                        _CP.status == "ACTIVE",
                    )
                )).scalar_one_or_none() is not None
                if fp_still_active:
                    preferred_pundit = {
                        "pundit_id": profile.id,
                        "name": user_obj.name,
                        "phone": user_obj.phone,
                    }

    # 2) Promoter-Pundit (active promoter who is also marked as Promoter-Pundit on this client)
    #
    # 2026-11-16 — Honour the RM-pinned override
    # (`Subscription.extra_promoter_pundit_user_id`, Farmer Support
    # mutation 2026-11-14) with the same priority as the BL-12a
    # routing service (`farmpundit/router.py::route_query`). Without
    # this the PWA chip shows the derived P-P while routing goes to
    # the pinned user — UI truth and routing truth get out of sync.
    # Pin is only considered if the pinned user is (still) a
    # designated P-P at this client via the FarmPundit profile.
    promoter_pundit = None
    try:
        pinned_user_id = sub.extra_promoter_pundit_user_id
        if pinned_user_id:
            pinned_user = (await db.execute(
                select(User).where(User.id == pinned_user_id)
            )).scalar_one_or_none()
            pp_profile = None
            if pinned_user:
                pp_profile = (await db.execute(
                    select(FarmPunditProfile).where(FarmPunditProfile.user_id == pinned_user.id)
                )).scalar_one_or_none()
            cfp = None
            if pp_profile:
                cfp = (await db.execute(
                    select(ClientFarmPundit).where(
                        ClientFarmPundit.client_id == sub.client_id,
                        ClientFarmPundit.pundit_id == pp_profile.id,
                        ClientFarmPundit.role == "PROMOTER_PUNDIT",
                        ClientFarmPundit.status == "ACTIVE",
                    )
                )).scalar_one_or_none()
            if pinned_user and pp_profile and cfp:
                promoter_pundit = {
                    "pundit_id": pp_profile.id,
                    "name": pinned_user.name,
                    "phone": pinned_user.phone,
                }

        # Fall back to the derived P-P (ACTIVE assignment's promoter
        # who is also a designated P-P at this client).
        if promoter_pundit is None:
            assignment = (await db.execute(
                select(PromoterAssignment).where(
                    PromoterAssignment.subscription_id == subscription_id,
                    PromoterAssignment.status == AssignmentStatus.ACTIVE,
                )
            )).scalar_one_or_none()
            if assignment:
                cp = (await db.execute(
                    select(ClientPromoter).where(
                        ClientPromoter.user_id == assignment.promoter_user_id,
                        ClientPromoter.client_id == sub.client_id,
                    )
                )).scalar_one_or_none()
                promoter_user = (await db.execute(
                    select(User).where(User.id == assignment.promoter_user_id)
                )).scalar_one_or_none()
                pp_profile = None
                if promoter_user:
                    pp_profile = (await db.execute(
                        select(FarmPunditProfile).where(FarmPunditProfile.user_id == promoter_user.id)
                    )).scalar_one_or_none()
                cfp = None
                if pp_profile:
                    cfp = (await db.execute(
                        select(ClientFarmPundit).where(
                            ClientFarmPundit.client_id == sub.client_id,
                            ClientFarmPundit.pundit_id == pp_profile.id,
                            ClientFarmPundit.role == "PROMOTER_PUNDIT",
                            ClientFarmPundit.status == "ACTIVE",
                        )
                    )).scalar_one_or_none()
                if cp and cfp and pp_profile and promoter_user:
                    promoter_pundit = {
                        "pundit_id": pp_profile.id,
                        "name": promoter_user.name,
                        "phone": promoter_user.phone,
                    }
    except Exception:
        promoter_pundit = None

    # 3) Company's available experts (FarmPundits onboarded by this client)
    # PP V1 (2026-05-30): phantom-pundit rows (searchable=False) are
    # excluded so the farmer never sees a Promoter-Pundit in the
    # picker. The only way to reach a P-P is by typing the phone
    # directly into the expert field (validated in set_pundit_preference).
    company_experts = []
    try:
        rows = (await db.execute(
            select(ClientFarmPundit, FarmPunditProfile, User)
            .join(FarmPunditProfile, FarmPunditProfile.id == ClientFarmPundit.pundit_id)
            .join(User, User.id == FarmPunditProfile.user_id)
            .where(
                ClientFarmPundit.client_id == sub.client_id,
                ClientFarmPundit.status == "ACTIVE",
                ClientFarmPundit.searchable.is_(True),
            )
        )).all()
        company_experts = [
            {
                "pundit_id": p.id,
                "name": u.name,
                "phone": u.phone,
                "role": link.role.value if hasattr(link.role, "value") else link.role,
            }
            for link, p, u in rows
        ]
    except Exception:
        company_experts = []

    if pref:
        mode = "SPECIFIC"
    elif promoter_pundit:
        mode = "PROMOTER_PUNDIT"
    else:
        mode = "REGULAR_TEAM"

    return {
        "mode": mode,
        "preferred_pundit": preferred_pundit,
        "promoter_pundit": promoter_pundit,
        "company_experts": company_experts,
    }


# ── Farmer: Seed availability check ──────────────────────────────────────────

@router.get("/farmer/subscriptions/{subscription_id}/seed-availability")
async def check_seed_availability(
    subscription_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Returns true if any seed/seedling varieties are linked to this subscription's PoP."""
    from app.modules.seed_mgmt.models import VarietyPoP
    sub = await _get_subscription(db, subscription_id, current_user.id)
    count = (await db.execute(
        select(func.count(VarietyPoP.id)).where(
            VarietyPoP.package_id == sub.package_id,
            VarietyPoP.status == "ACTIVE",
        )
    )).scalar() or 0
    return {"has_varieties": count > 0, "count": int(count)}


# ── Farmer: Update tentative/soft-confirmed farm area (does not lock) ────────

async def _assert_area_wise_or_untyped(db: AsyncSession, sub: Subscription) -> None:
    """Refuse the call when the subscription's crop is PLANT_WISE.

    Lenient direction (2026-05-27): we don't auto-null any
    farm_area_acres value that may already exist on a plant-wise
    subscription (legacy / Cosh-reclassified), but a fresh write to
    the area-wise endpoints is refused so we don't compound the
    drift. Untyped crops fall back to area-wise so the write goes
    through.
    """
    from app.services.cosh_crop_view import get_measure_for_biological_name
    from app.modules.advisory.models import Package as _Pkg
    pkg = (await db.execute(
        select(_Pkg).where(_Pkg.id == sub.package_id)
    )).scalar_one_or_none()
    if pkg is None or not pkg.crop_cosh_id:
        return  # No crop to look up; permit the write.
    measure = await get_measure_for_biological_name(db, pkg.crop_cosh_id)
    if measure == "PLANT_WISE":
        raise HTTPException(
            status_code=422,
            detail={
                "code": "wrong_measure_for_area_endpoint",
                "message": (
                    "This crop is plant-wise. Use the plant-count "
                    "endpoints instead of the farm-area endpoints."
                ),
            },
        )


async def _assert_plant_wise_or_untyped(db: AsyncSession, sub: Subscription) -> None:
    """Refuse the call when the subscription's crop is AREA_WISE.
    Mirror of `_assert_area_wise_or_untyped` for the plant-count
    endpoints. Untyped crops are tolerated (default area-wise) — a
    plant-count write on an untyped crop is permitted but unusual."""
    from app.services.cosh_crop_view import get_measure_for_biological_name
    from app.modules.advisory.models import Package as _Pkg
    pkg = (await db.execute(
        select(_Pkg).where(_Pkg.id == sub.package_id)
    )).scalar_one_or_none()
    if pkg is None or not pkg.crop_cosh_id:
        return
    measure = await get_measure_for_biological_name(db, pkg.crop_cosh_id)
    if measure == "AREA_WISE":
        raise HTTPException(
            status_code=422,
            detail={
                "code": "wrong_measure_for_plant_endpoint",
                "message": (
                    "This crop is area-wise. Use the farm-area "
                    "endpoints instead of the plant-count endpoints."
                ),
            },
        )


@router.put("/farmer/subscriptions/{subscription_id}/farm-area")
async def update_farm_area(
    subscription_id: str,
    data: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Update tentative or soft-confirmed farm area. Rejected if hard-locked."""
    sub = await _get_subscription(db, subscription_id, current_user.id)
    await _assert_area_wise_or_untyped(db, sub)
    if sub.farm_area_confirmed_at:
        raise HTTPException(status_code=400, detail="Farm area is locked and cannot be changed")
    new_area = data.get("farm_area_acres")
    if new_area is None:
        raise HTTPException(status_code=422, detail="farm_area_acres required")
    sub.farm_area_acres = new_area
    if data.get("area_unit"):
        sub.area_unit = data["area_unit"]
    await db.commit()
    return {
        "farm_area_acres": float(sub.farm_area_acres),
        "area_unit": sub.area_unit,
        "farm_area_confirmed_at": sub.farm_area_confirmed_at,
    }


# ── Farmer: Plant count + planting year (plant-wise crops) ───────────────────

@router.put("/farmer/subscriptions/{subscription_id}/plant-count")
async def update_plant_count(
    subscription_id: str,
    data: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Update tentative or soft-confirmed plant count + planting year.

    Plant-wise mirror of /farm-area. Refuses 400 if locked
    (`plant_count_confirmed_at`). At least one of (number_of_plants,
    planting_year) must be present in the payload.
    """
    sub = await _get_subscription(db, subscription_id, current_user.id)
    await _assert_plant_wise_or_untyped(db, sub)
    if sub.plant_count_confirmed_at:
        raise HTTPException(status_code=400, detail="Plant count is locked and cannot be changed")
    n = data.get("number_of_plants")
    y = data.get("planting_year")
    if n is None and y is None:
        raise HTTPException(
            status_code=422,
            detail="At least one of number_of_plants / planting_year required",
        )
    if n is not None:
        if not isinstance(n, int) or n <= 0:
            raise HTTPException(status_code=422, detail="number_of_plants must be a positive integer")
        sub.number_of_plants = n
    if y is not None:
        if not isinstance(y, int) or y < 1900 or y > 2100:
            raise HTTPException(status_code=422, detail="planting_year must be a year between 1900 and 2100")
        sub.planting_year = y
    await db.commit()
    return {
        "number_of_plants": sub.number_of_plants,
        "planting_year": sub.planting_year,
        "plant_count_confirmed_at": sub.plant_count_confirmed_at,
    }


@router.post("/farmer/subscriptions/{subscription_id}/plant-count/confirm")
async def confirm_plant_count(
    subscription_id: str,
    data: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Hard-lock the plant count + planting year. Mirror of
    /farm-area/confirm. Both fields must be set before confirmation."""
    sub = await _get_subscription(db, subscription_id, current_user.id)
    await _assert_plant_wise_or_untyped(db, sub)
    if data.get("number_of_plants") is not None:
        sub.number_of_plants = data["number_of_plants"]
    if data.get("planting_year") is not None:
        sub.planting_year = data["planting_year"]
    if not sub.number_of_plants or not sub.planting_year:
        raise HTTPException(
            status_code=422,
            detail="Both number_of_plants and planting_year are required to confirm",
        )
    sub.plant_count_confirmed_at = datetime.now(timezone.utc)
    await db.commit()
    return {
        "number_of_plants": sub.number_of_plants,
        "planting_year": sub.planting_year,
        "confirmed_at": sub.plant_count_confirmed_at,
    }


# ── Farmer: Confirm farm area (locks it in) ──────────────────────────────────

@router.post("/farmer/subscriptions/{subscription_id}/farm-area/confirm")
async def confirm_farm_area(
    subscription_id: str,
    data: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Locks in the farm area. Required at start date or first DAS order."""
    sub = await _get_subscription(db, subscription_id, current_user.id)
    new_area = data.get("farm_area_acres")
    if new_area is not None:
        sub.farm_area_acres = new_area
    if data.get("area_unit"):
        sub.area_unit = data["area_unit"]
    if not sub.farm_area_acres:
        raise HTTPException(status_code=422, detail="farm_area_acres required to confirm")
    sub.farm_area_confirmed_at = datetime.now(timezone.utc)
    await db.commit()
    return {
        "farm_area_acres": float(sub.farm_area_acres),
        "area_unit": sub.area_unit,
        "confirmed_at": sub.farm_area_confirmed_at,
    }


# ── Farmer: Buy-all DBS pesticides or fertilisers (single consolidated order) ──

@router.post("/farmer/subscriptions/{subscription_id}/orders/buy-all-dbs")
async def buy_all_dbs(
    subscription_id: str,
    data: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create a single consolidated order for all DBS pesticides OR fertilisers across all DBS timelines.
    data: { category: 'PESTICIDE' | 'FERTILISER', dealer_user_id?, facilitator_user_id? }
    """
    from datetime import date as dt_date, timedelta
    from app.modules.orders.models import Order, OrderItem, OrderStatus, OrderItemStatus

    sub = await _get_subscription(db, subscription_id, current_user.id)
    category = (data or {}).get("category")
    if category not in ("PESTICIDE", "FERTILISER"):
        raise HTTPException(status_code=422, detail="category must be PESTICIDE or FERTILISER")

    # ── Acreage soft-confirm on first DBS order ───────────────────────────
    # Tentative → Soft confirmed. Allow update unless already hard-locked.
    new_acreage = (data or {}).get("farm_area_acres")
    new_unit = (data or {}).get("area_unit") or "acres"

    if not sub.farm_area_acres:
        # First time — must provide acreage
        if not new_acreage:
            raise HTTPException(status_code=422, detail="farm_area_acres required for first order")
        sub.farm_area_acres = new_acreage
        sub.area_unit = new_unit
    elif new_acreage:
        # Soft update allowed (not yet hard-locked)
        if sub.farm_area_confirmed_at:
            raise HTTPException(status_code=400, detail="Farm area is locked and cannot be changed")
        sub.farm_area_acres = new_acreage
        sub.area_unit = new_unit
    # Note: do NOT set farm_area_confirmed_at — DBS is soft confirm only

    # Find all DBS timelines for this PoP
    timelines = (await db.execute(
        select(Timeline).where(Timeline.package_id == sub.package_id)
    )).scalars().all()
    dbs_timelines = [tl for tl in timelines if tl.from_type.value == "DBS"]
    if not dbs_timelines:
        raise HTTPException(status_code=400, detail="No DBS practices for this advisory")

    # Collect input practices matching the category
    matching_practices: list[Practice] = []
    for tl in dbs_timelines:
        practices = (await db.execute(
            select(Practice).where(Practice.timeline_id == tl.id).order_by(Practice.display_order)
        )).scalars().all()
        for p in practices:
            if p.l0_type.value != "INPUT":
                continue
            l1 = (p.l1_type or "").upper()
            if category == "PESTICIDE" and "PEST" in l1:
                matching_practices.append(p)
            elif category == "FERTILISER" and ("FERT" in l1 or "FERTI" in l1):
                matching_practices.append(p)

    if not matching_practices:
        raise HTTPException(status_code=400, detail=f"No DBS {category.lower()} practices found")

    # ── Timeline-type integrity sanity check (defensive) ──────────────────
    # All matching practices were filtered from dbs_timelines, so all of
    # their timelines are guaranteed to be DBS. We re-verify here so the
    # type-isolation guarantee is explicit and any future regression is
    # caught early.
    dbs_tl_ids = {tl.id for tl in dbs_timelines}
    bad = [p for p in matching_practices if p.timeline_id not in dbs_tl_ids]
    if bad:
        raise HTTPException(
            status_code=500,
            detail="Internal error: non-DBS practice slipped into DBS-only order",
        )

    # ── Relation completeness expansion ──────────────────────────────────
    # Per Practice Relations spec §8: when ordering a relation, ALL practices
    # from ALL Options of ALL Parts go in — the dealer resolves which Option
    # to fulfil per Part. So for any matched practice that participates in a
    # relation, pull in its sibling INPUT practices (DBS-bound only) even if
    # they don't match the category filter (e.g. a Pesticide OR-alternative
    # to a Fertiliser). The order_type stays as requested by the farmer; the
    # dealer side handles the mixed-category case (TODO Build C: dealer UI
    # may need to recognise mixed-category siblings in a relation order).
    relation_ids_in_set = {p.relation_id for p in matching_practices if p.relation_id}
    if relation_ids_in_set:
        matched_ids = {p.id for p in matching_practices}
        sibling_practices = (await db.execute(
            select(Practice).where(
                Practice.relation_id.in_(relation_ids_in_set),
                Practice.id.notin_(matched_ids),
            )
        )).scalars().all()
        for sp in sibling_practices:
            l0 = sp.l0_type.value if hasattr(sp.l0_type, 'value') else str(sp.l0_type)
            if l0 == "INPUT" and sp.timeline_id in dbs_tl_ids:
                matching_practices.append(sp)

    # ── Date-range computation ────────────────────────────────────────────
    # If crop_start_date is set, derive a focused buying window from the
    # actual DBS values of the practices being ordered (DBS values are
    # days BEFORE sowing; larger value = earlier date).
    # If not set, fall back to a generic today + 14 days window.
    today = dt_date.today()
    relevant_tl_ids = {p.timeline_id for p in matching_practices}
    relevant_dbs_pairs = [
        (int(tl.from_value), int(tl.to_value))
        for tl in dbs_timelines if tl.id in relevant_tl_ids
    ]

    if sub.crop_start_date and relevant_dbs_pairs:
        start = sub.crop_start_date.date() if hasattr(sub.crop_start_date, 'date') else sub.crop_start_date
        # from_value is the larger # of days before sowing (earliest);
        # to_value is the smaller # of days before sowing (latest).
        earliest_buy = start - timedelta(days=max(v[0] for v in relevant_dbs_pairs))
        latest_buy = start - timedelta(days=min(v[1] for v in relevant_dbs_pairs))
        date_from = max(today, earliest_buy)
        date_to = max(date_from, latest_buy)
    else:
        date_from = today
        date_to = today + timedelta(days=14)

    # 2026-06-19 — User reported the DBS path was creating SENT
    # orders with both dealer_user_id and facilitator_user_id NULL
    # (the PWA's order sheet never collected a recipient before
    # POST). The order went "into thin air". Plus reference_number
    # was never generated, so the Manage tab fell back to the raw
    # order UUID.
    #
    # Fix: land as DRAFT with a generated reference_number. The
    # farmer is then routed to `/orders/[id]` where the existing
    # DRAFT picker (brand-lock-aware via
    # `/eligible-recipients`) handles dealer / facilitator
    # selection.
    from app.modules.orders.router import _generate_order_reference
    reference_number = await _generate_order_reference(db)
    order = Order(
        subscription_id=subscription_id,
        farmer_user_id=current_user.id,
        client_id=sub.client_id,
        # No recipient set at create — farmer picks via the DRAFT
        # picker on the next screen.
        dealer_user_id=None,
        facilitator_user_id=None,
        date_from=date_from,
        date_to=date_to,
        category=category,
        status=OrderStatus.DRAFT,
        reference_number=reference_number,
        expires_at=datetime.now(timezone.utc) + timedelta(days=14),
    )
    db.add(order)
    await db.flush()

    # Resolve relation_type per relation_id once (to avoid N queries)
    rel_type_map: dict[str, str] = {}
    rel_ids_for_items = {p.relation_id for p in matching_practices if p.relation_id}
    if rel_ids_for_items:
        from app.modules.advisory.models import Relation
        rel_rows = (await db.execute(
            select(Relation).where(Relation.id.in_(rel_ids_for_items))
        )).scalars().all()
        rel_type_map = {
            r.id: (r.relation_type.value if hasattr(r.relation_type, 'value') else str(r.relation_type))
            for r in rel_rows
        }

    # ── Take snapshots BEFORE creating items (Phase 3.2) ─────────────────
    # Items carry a permanent pointer to the locked snapshot.
    from app.services.snapshot import take_snapshot
    import logging as _logging
    _po_logger = _logging.getLogger(__name__)

    timeline_ids_in_order = {p.timeline_id for p in matching_practices if p.timeline_id}
    snap_id_by_tl: dict[str, Optional[str]] = {}
    for tl_id in timeline_ids_in_order:
        try:
            snap = await take_snapshot(
                db, subscription_id, tl_id, "PURCHASE_ORDER", source="CCA",
            )
            snap_id_by_tl[tl_id] = snap.id
        except Exception as exc:  # noqa: BLE001 — best-effort
            _po_logger.warning(
                "PO snapshot capture failed sub=%s tl=%s: %s",
                subscription_id, tl_id, exc,
            )
            snap_id_by_tl[tl_id] = None

    for p in matching_practices:
        db.add(OrderItem(
            order_id=order.id,
            practice_id=p.id,
            timeline_id=p.timeline_id,
            relation_id=p.relation_id,
            relation_type=rel_type_map.get(p.relation_id) if p.relation_id else None,
            relation_role=p.relation_role,
            snapshot_id=snap_id_by_tl.get(p.timeline_id),
            status=OrderItemStatus.PENDING,
        ))

    await db.commit()
    await db.refresh(order)
    return {
        "order_id": order.id,
        "item_count": len(matching_practices),
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "category": category,
    }


# ── Helpers ────────────────────────────────────────────────────────────────────

async def _get_promoter(db, subscription_id: str, promoter_type: PromoterType) -> Optional[str]:
    result = (await db.execute(
        select(PromoterAssignment).where(
            PromoterAssignment.subscription_id == subscription_id,
            PromoterAssignment.promoter_type == promoter_type,
            PromoterAssignment.status == AssignmentStatus.ACTIVE,
        ).order_by(PromoterAssignment.assigned_at.desc()).limit(1)
    )).scalar_one_or_none()
    return result.promoter_user_id if result else None


def _haversine_sub(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    R = 6371.0
    dlat = radians(lat2 - lat1)
    dlng = radians(lng2 - lng1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlng / 2) ** 2
    return R * 2 * asin(sqrt(a))


# ── Phase 4.1: Admin debug endpoints for snapshots ──────────────────────────
#
# Two read-only endpoints for the SA support team. When a farmer reports
# "I'm seeing old advice" or a dealer says "the brand-lock is wrong",
# the SA can call these to verify exactly what was frozen at lock time
# (and when, and why) for the affected subscription.

def _require_sa_for_snapshots(current_user: User):
    from app.config import settings as _settings
    if current_user.email != _settings.sa_email:
        raise HTTPException(
            status_code=403, detail="Super Admin access required"
        )


@router.get("/admin/subscriptions/{subscription_id}/snapshots")
async def admin_list_subscription_snapshots(
    subscription_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """SA debug — list every locked-timeline snapshot recorded for one
    subscription, with timestamps and triggers. Content body is *not*
    returned here (use the per-snapshot endpoint for that)."""
    _require_sa_for_snapshots(current_user)

    from app.modules.subscriptions.snapshot_models import LockedTimelineSnapshot
    rows = (await db.execute(
        select(LockedTimelineSnapshot)
        .where(LockedTimelineSnapshot.subscription_id == subscription_id)
        .order_by(LockedTimelineSnapshot.locked_at.asc())
    )).scalars().all()

    return [
        {
            "id": s.id,
            "subscription_id": s.subscription_id,
            "timeline_id": s.timeline_id,
            "source": s.source,                  # CCA | PG | SP
            "lock_trigger": s.lock_trigger,      # PURCHASE_ORDER | VIEWED | BACKFILL
            "locked_at": s.locked_at,
            "schema_version": (s.content or {}).get("schema_version"),
            "practice_count": len((s.content or {}).get("practices") or []),
        }
        for s in rows
    ]


@router.get("/admin/bl01/config-errors")
async def admin_list_bl01_config_errors(
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """SA debug — most recent BL-01 (PoP guided elimination) config errors.

    Each row is one farmer hit on a configuration that doesn't resolve to
    any package OR resolves to multiple packages with no remaining
    parameter to ask. Investigate by checking the (client_id,
    crop_cosh_id, district_cosh_id) combination — usually means the SE
    is missing a PackageLocation, a PackageVariable, or has duplicate
    package fingerprints.
    """
    _require_sa_for_snapshots(current_user)

    from app.modules.subscriptions.config_error_models import DataConfigError
    rows = (await db.execute(
        select(DataConfigError)
        .where(DataConfigError.algorithm == "BL-01")
        .order_by(DataConfigError.occurred_at.desc())
        .limit(max(1, min(limit, 500)))
    )).scalars().all()

    return [
        {
            "id": r.id,
            "client_id": r.client_id,
            "crop_cosh_id": r.crop_cosh_id,
            "district_cosh_id": r.district_cosh_id,
            "answers_state": r.answers_state,
            "details": r.details,
            "observed_by_user_id": r.observed_by_user_id,
            "occurred_at": r.occurred_at,
        }
        for r in rows
    ]


@router.get("/admin/snapshots/{snapshot_id}")
async def admin_get_snapshot(
    snapshot_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """SA debug — full content of a single snapshot. Returns the entire
    JSONB payload so the SA can compare against current master tables."""
    _require_sa_for_snapshots(current_user)

    from app.modules.subscriptions.snapshot_models import LockedTimelineSnapshot
    row = (await db.execute(
        select(LockedTimelineSnapshot)
        .where(LockedTimelineSnapshot.id == snapshot_id)
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Snapshot not found")

    return {
        "id": row.id,
        "subscription_id": row.subscription_id,
        "timeline_id": row.timeline_id,
        "source": row.source,
        "lock_trigger": row.lock_trigger,
        "locked_at": row.locked_at,
        "content": row.content,
    }
