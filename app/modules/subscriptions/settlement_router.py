"""
Monthly settlement endpoints — SA + CA.

2026-12-19 — Step 4 of the two-tier pricing rollout. Lifecycle:
  (no row + month open) → PENDING implicit, live-aggregated
  SA fills amount + reference        → PAYMENT_INITIATED (row written)
  CA confirms receipt                → ACKNOWLEDGED (row locks)

Notifications (FCM + email) are step 5 of the rollout — stubbed hooks
in place; the actual send is wired in the next commit.
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.dependencies import get_current_user
from app.modules.clients.models import (
    Client, ClientUser, ClientUserRole, CMClientAssignment, CMRights,
)
from app.modules.platform.models import StatusEnum, User
from app.modules.subscriptions.models import (
    MonthlySettlement, MonthlySettlementStatus,
)
from app.services.settlement_aggregates import (
    aggregate_client_month, list_clients_for_month,
    per_crop_breakdown, per_facilitator_breakdown,
    IST,
)


router = APIRouter(tags=["Settlements"])


# ── Auth helpers ───────────────────────────────────────────────────────────────

def _require_sa(current_user: User):
    if not settings.sa_email or current_user.email != settings.sa_email:
        raise HTTPException(status_code=403, detail="Super Admin access required")


async def _assert_ca_or_cm_edit(
    db: AsyncSession, user: User, client_id: str,
) -> None:
    """CA + CM(EDIT) + SA. Same shape as the pricing router helper.
    Settlements are a CA-visible / CA-acknowledgeable thing; FM is NOT
    included here because the "acknowledged payment" is a CA-level
    authority."""
    if settings.sa_email and user.email == settings.sa_email:
        return
    ca = (await db.execute(
        select(ClientUser.role).where(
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
            "code": "ca_or_cm_edit_required",
            "message": (
                "Only the Client's CA (or a CM with EDIT rights) can "
                "view / acknowledge settlements."
            ),
        },
    )


def _validate_year_month(year: int, month: int) -> None:
    if year < 2020 or year > 2100:
        raise HTTPException(
            status_code=422,
            detail={"code": "year_out_of_range",
                    "message": "year must be in [2020, 2100]."},
        )
    if month < 1 or month > 12:
        raise HTTPException(
            status_code=422,
            detail={"code": "month_out_of_range",
                    "message": "month must be in [1, 12]."},
        )


def _serialise_settlement_row(row: MonthlySettlement, *, extras: dict | None = None) -> dict:
    out = {
        "id": row.id,
        "client_id": row.client_id,
        "year": row.year,
        "month": row.month,
        "status": row.status,
        "sub_count_snapshot": row.sub_count_snapshot,
        "gross_markup_paise_snapshot": row.gross_markup_paise_snapshot,
        "amount_paid_paise": row.amount_paid_paise,
        "payment_method": row.payment_method,
        "payment_reference": row.payment_reference,
        "payment_initiated_at": row.payment_initiated_at,
        "payment_initiated_by_user_id": row.payment_initiated_by_user_id,
        "acknowledged_at": row.acknowledged_at,
        "acknowledged_by_user_id": row.acknowledged_by_user_id,
        "sa_notes": row.sa_notes,
        "ca_notes": row.ca_notes,
        "created_at": row.created_at,
    }
    if extras:
        out.update(extras)
    return out


# ── SA Portal ──────────────────────────────────────────────────────────────────

@router.get("/sa/settlements")
async def sa_list_settlements_by_month(
    year: int,
    month: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """SA Portal — one row per real client with their aggregated totals
    for the requested IST calendar month, plus the current settlement
    row (if one exists) so the SA sees who's paid, who's acknowledged,
    who's still pending.

    Use case: "It's December 3rd. Who do I owe for November?" → GET
    /sa/settlements?year=2026&month=11 returns the full roster with
    aggregates + each client's row status."""
    _require_sa(current_user)
    _validate_year_month(year, month)

    aggregates = await list_clients_for_month(db, year, month)

    existing_rows = (await db.execute(
        select(MonthlySettlement).where(
            MonthlySettlement.year == year,
            MonthlySettlement.month == month,
        )
    )).scalars().all()
    by_client_id = {r.client_id: r for r in existing_rows}

    out = []
    for a in aggregates:
        row = by_client_id.get(a["client_id"])
        serialised_row = _serialise_settlement_row(row) if row else None
        out.append({
            **a,
            "status": row.status if row else MonthlySettlementStatus.PENDING.value,
            "settlement_row": serialised_row,
        })
    return {"year": year, "month": month, "clients": out}


@router.post("/sa/settlements")
async def sa_create_or_initiate_settlement(
    data: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """SA marks payment initiated for a (client, year, month). Creates
    the row if it doesn't exist, transitions PENDING → PAYMENT_INITIATED.

    Idempotency: re-posting for a row already in PAYMENT_INITIATED or
    ACKNOWLEDGED returns 409 with the current state — forces the SA
    to explicitly reconcile instead of silently overwriting.

    Body shape:
      {
        "client_id": "...",
        "year": 2026, "month": 11,
        "amount_paid_paise": 150000,      // required, > 0
        "payment_method": "NEFT",         // required, freeform
        "payment_reference": "SBIN2612...", // required, freeform
        "sa_notes": "..."                 // optional
      }
    """
    _require_sa(current_user)

    client_id = data.get("client_id")
    year = data.get("year")
    month = data.get("month")
    amount = data.get("amount_paid_paise")
    method = (data.get("payment_method") or "").strip()
    reference = (data.get("payment_reference") or "").strip()
    sa_notes = data.get("sa_notes")

    if not client_id or not isinstance(client_id, str):
        raise HTTPException(status_code=422, detail="client_id required")
    if not isinstance(year, int) or not isinstance(month, int):
        raise HTTPException(status_code=422, detail="year + month required as integers")
    _validate_year_month(year, month)
    if not isinstance(amount, int) or amount < 1:
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_amount",
                    "message": "amount_paid_paise must be a positive integer."},
        )
    if not method:
        raise HTTPException(status_code=422, detail="payment_method required")
    if not reference:
        raise HTTPException(status_code=422, detail="payment_reference required")

    # Client sanity
    client = (await db.execute(
        select(Client.id, Client.is_coaching, Client.is_internal_training, Client.is_training)
        .where(Client.id == client_id)
    )).first()
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found")
    if client.is_coaching or client.is_internal_training or client.is_training:
        raise HTTPException(
            status_code=422,
            detail={"code": "sandbox_client_not_settleable",
                    "message": "Coaching / training sandbox clients don't participate in settlement."},
        )

    row = (await db.execute(
        select(MonthlySettlement).where(
            MonthlySettlement.client_id == client_id,
            MonthlySettlement.year == year,
            MonthlySettlement.month == month,
        )
    )).scalar_one_or_none()
    if row is not None and row.status != MonthlySettlementStatus.PENDING.value:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "settlement_already_filed",
                "message": f"Settlement for this client/month is already {row.status}.",
                "current_status": row.status,
            },
        )

    totals = await aggregate_client_month(db, client_id, year, month)
    if row is None:
        row = MonthlySettlement(
            client_id=client_id,
            year=year,
            month=month,
        )
        db.add(row)

    row.status = MonthlySettlementStatus.PAYMENT_INITIATED.value
    row.sub_count_snapshot = totals.sub_count
    row.gross_markup_paise_snapshot = totals.gross_markup_paise
    row.amount_paid_paise = amount
    row.payment_method = method
    row.payment_reference = reference
    row.payment_initiated_at = datetime.now(timezone.utc)
    row.payment_initiated_by_user_id = current_user.id
    if sa_notes is not None:
        row.sa_notes = sa_notes
    await db.commit()

    # Step 5 hook: fire FCM + email to the client's CA. Stubbed here
    # so the write path stays idempotent even if notifications 500.
    # TODO(step-5): wire real send.

    return _serialise_settlement_row(row, extras={"totals": {
        "sub_count": totals.sub_count,
        "gross_markup_paise": totals.gross_markup_paise,
        "gross_base_paise": totals.gross_base_paise,
        "gross_fee_paise": totals.gross_fee_paise,
    }})


@router.get("/sa/settlements/{settlement_id}")
async def sa_get_settlement(
    settlement_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """SA detail view — includes per-crop + per-facilitator breakdown
    recomputed live from the subs (not the snapshot) so the SA can
    audit the snapshot if the CA disputes."""
    _require_sa(current_user)
    row = (await db.execute(
        select(MonthlySettlement).where(MonthlySettlement.id == settlement_id)
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Settlement not found")
    crops = await per_crop_breakdown(db, row.client_id, row.year, row.month)
    facs = await per_facilitator_breakdown(db, row.client_id, row.year, row.month)
    totals = await aggregate_client_month(db, row.client_id, row.year, row.month)
    return _serialise_settlement_row(row, extras={
        "per_crop_breakdown": crops,
        "per_facilitator_breakdown": facs,
        "live_totals": {
            "sub_count": totals.sub_count,
            "gross_markup_paise": totals.gross_markup_paise,
            "gross_base_paise": totals.gross_base_paise,
            "gross_fee_paise": totals.gross_fee_paise,
        },
    })


# ── CA Portal ──────────────────────────────────────────────────────────────────

@router.get("/client/{client_id}/settlements")
async def ca_list_client_settlements(
    client_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """CA Portal — list of settlement rows for this client, newest
    first. Includes a "current open month" preview (live aggregate for
    the IST calendar month we're in right now, so the CA can see
    what's accruing)."""
    await _assert_ca_or_cm_edit(db, current_user, client_id)

    rows = (await db.execute(
        select(MonthlySettlement).where(
            MonthlySettlement.client_id == client_id,
        ).order_by(
            MonthlySettlement.year.desc(),
            MonthlySettlement.month.desc(),
        )
    )).scalars().all()

    # Current open month preview — IST now.
    now_ist = datetime.now(IST)
    open_totals = await aggregate_client_month(db, client_id, now_ist.year, now_ist.month)

    return {
        "settlements": [_serialise_settlement_row(r) for r in rows],
        "open_month_preview": {
            "year": now_ist.year,
            "month": now_ist.month,
            "sub_count": open_totals.sub_count,
            "total_markup_paise": open_totals.gross_markup_paise,
        },
    }


@router.get("/client/{client_id}/settlements/{settlement_id}")
async def ca_get_client_settlement(
    client_id: str,
    settlement_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """CA detail view — includes per-crop + per-facilitator breakdown
    so the CA can show their facilitators which sub drove which share
    of the pool."""
    await _assert_ca_or_cm_edit(db, current_user, client_id)
    row = (await db.execute(
        select(MonthlySettlement).where(
            MonthlySettlement.id == settlement_id,
            MonthlySettlement.client_id == client_id,
        )
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Settlement not found")
    crops = await per_crop_breakdown(db, client_id, row.year, row.month)
    facs = await per_facilitator_breakdown(db, client_id, row.year, row.month)
    return _serialise_settlement_row(row, extras={
        "per_crop_breakdown": crops,
        "per_facilitator_breakdown": facs,
    })


@router.post("/client/{client_id}/settlements/{settlement_id}/acknowledge")
async def ca_acknowledge_settlement(
    client_id: str,
    settlement_id: str,
    data: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """CA confirms receipt of payment. PAYMENT_INITIATED → ACKNOWLEDGED.
    Optional `ca_notes` for the audit trail."""
    await _assert_ca_or_cm_edit(db, current_user, client_id)
    row = (await db.execute(
        select(MonthlySettlement).where(
            MonthlySettlement.id == settlement_id,
            MonthlySettlement.client_id == client_id,
        )
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Settlement not found")
    if row.status != MonthlySettlementStatus.PAYMENT_INITIATED.value:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "not_in_payment_initiated",
                "message": f"Can only acknowledge from PAYMENT_INITIATED; current status is {row.status}.",
                "current_status": row.status,
            },
        )

    row.status = MonthlySettlementStatus.ACKNOWLEDGED.value
    row.acknowledged_at = datetime.now(timezone.utc)
    row.acknowledged_by_user_id = current_user.id
    ca_notes = data.get("ca_notes") if isinstance(data, dict) else None
    if ca_notes is not None:
        row.ca_notes = ca_notes
    await db.commit()

    # Step 5 hook: fire FCM + email to eywafarm (SA) so they can close
    # the ledger. TODO(step-5): wire real send.

    return _serialise_settlement_row(row)
