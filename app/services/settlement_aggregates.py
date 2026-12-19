"""
Monthly settlement aggregation queries.

2026-12-19 — Pure read-side service for computing "what does eywafarm
owe each client for month M" live off the Subscription table. Writes
(settlement row creation + state transitions) live in the router.

Attribution rule:
  - subscription_date (= ACTIVE timestamp = when Razorpay captured)
    falls in [IST start-of-month, IST start-of-next-month).
  - subscription_type = 'SELF'.
  - status = 'ACTIVE' (WAITLISTED = no money captured).
  - Soft-deleted subs excluded by the usual session listener.

Scope exclusions (hardcoded):
  - Coaching workspace subs (Client.is_coaching)
  - Internal Training workspace subs (Client.is_internal_training)
  - Legacy training-child subs (Client.is_training)

IST handling: subscription_date is stored as a UTC-aware timestamp,
but settlement months are IST calendar months. Convert bucket
boundaries to UTC for the range query — the DB stays UTC-native but
the user-facing month label is IST.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Optional

from sqlalchemy import select, func, and_
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.subscriptions.models import (
    Subscription, SubscriptionStatus, SubscriptionType,
)
from app.modules.clients.models import Client


# IST is fixed +5:30 (no DST). datetime.timezone object:
IST = timezone(timedelta(hours=5, minutes=30))


def ist_month_bounds_utc(year: int, month: int) -> tuple[datetime, datetime]:
    """Return [start, end) in UTC for the given IST calendar month.

    Example: (2026, 11) → ('2026-10-31 18:30:00+00', '2026-11-30 18:30:00+00')
    because IST midnight is 18:30 the previous UTC day.
    """
    if month < 1 or month > 12:
        raise ValueError("month must be 1..12")
    start_ist = datetime(year, month, 1, 0, 0, 0, tzinfo=IST)
    if month == 12:
        end_ist = datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=IST)
    else:
        end_ist = datetime(year, month + 1, 1, 0, 0, 0, tzinfo=IST)
    return start_ist.astimezone(timezone.utc), end_ist.astimezone(timezone.utc)


def _base_sub_filter(client_id: str, start_utc: datetime, end_utc: datetime):
    """Common WHERE for every settlement aggregate query. Returns a
    SQLAlchemy ClauseList suitable for `.where(*filter)` style usage.
    """
    return [
        Subscription.client_id == client_id,
        Subscription.subscription_type == SubscriptionType.SELF,
        Subscription.status == SubscriptionStatus.ACTIVE,
        Subscription.subscription_date >= start_utc,
        Subscription.subscription_date < end_utc,
        Subscription.markup_paise.is_not(None),  # exclude pre-two-tier rows
    ]


@dataclass(frozen=True)
class SettlementTotals:
    sub_count: int
    gross_markup_paise: int
    gross_base_paise: int           # informational — what farmers paid as base
    gross_fee_paise: int            # base + markup, what farmers actually paid


async def aggregate_client_month(
    db: AsyncSession, client_id: str, year: int, month: int,
) -> SettlementTotals:
    """Aggregate totals for one (client, month). O(1) rows returned."""
    start_utc, end_utc = ist_month_bounds_utc(year, month)
    row = (await db.execute(
        select(
            func.count(Subscription.id).label("sub_count"),
            func.coalesce(func.sum(Subscription.markup_paise), 0).label("gross_markup"),
            func.coalesce(func.sum(Subscription.base_subscription_fee_paise), 0).label("gross_base"),
            func.coalesce(func.sum(Subscription.subscription_fee_paise), 0).label("gross_fee"),
        )
        .where(*_base_sub_filter(client_id, start_utc, end_utc))
    )).one()
    return SettlementTotals(
        sub_count=int(row.sub_count or 0),
        gross_markup_paise=int(row.gross_markup or 0),
        gross_base_paise=int(row.gross_base or 0),
        gross_fee_paise=int(row.gross_fee or 0),
    )


async def per_crop_breakdown(
    db: AsyncSession, client_id: str, year: int, month: int,
) -> list[dict]:
    """Per-crop breakdown for the month. Joins Package for crop_cosh_id.
    Returns `[{crop_cosh_id, sub_count, markup_per_sub, total_markup}, ...]`
    sorted by total_markup desc. Caller resolves cosh name separately
    (i18n via farmer-vs-SA language choice)."""
    from app.modules.advisory.models import Package
    start_utc, end_utc = ist_month_bounds_utc(year, month)
    rows = (await db.execute(
        select(
            Package.crop_cosh_id.label("crop"),
            func.count(Subscription.id).label("cnt"),
            func.coalesce(func.sum(Subscription.markup_paise), 0).label("total_markup"),
        )
        .join(Package, Package.id == Subscription.package_id)
        .where(*_base_sub_filter(client_id, start_utc, end_utc))
        .group_by(Package.crop_cosh_id)
        .order_by(func.sum(Subscription.markup_paise).desc())
    )).all()
    out = []
    for r in rows:
        cnt = int(r.cnt or 0)
        total = int(r.total_markup or 0)
        out.append({
            "crop_cosh_id": r.crop,
            "sub_count": cnt,
            "total_markup_paise": total,
            # Markup-per-sub is constant for a (client, crop) — rows
            # differ only if the CA changed markup mid-month and we
            # ever see both values here. In practice, non-retroactive
            # snapshotting means a crop with a mid-month markup change
            # would show two distinct per-sub values; we surface the
            # average for the summary row and leave the drill-down to
            # whoever opens the detail pane.
            "markup_per_sub_paise": (total // cnt) if cnt else 0,
        })
    return out


async def per_facilitator_breakdown(
    db: AsyncSession, client_id: str, year: int, month: int,
) -> list[dict]:
    """Per-facilitator attribution. Uses `signup_promoter_user_id` —
    the immutable-at-signup field that stays stable even if the sub's
    `promoter_user_id` is later rewritten by Follow-up Promoter
    mutations. SELF subs have no signup_promoter — those get bucketed
    under NULL (the "farmer self-discovered us" column)."""
    from app.modules.platform.models import User
    start_utc, end_utc = ist_month_bounds_utc(year, month)
    rows = (await db.execute(
        select(
            Subscription.signup_promoter_user_id.label("fac"),
            User.name.label("fac_name"),
            User.phone.label("fac_phone"),
            func.count(Subscription.id).label("cnt"),
            func.coalesce(func.sum(Subscription.markup_paise), 0).label("total_markup"),
        )
        .outerjoin(User, User.id == Subscription.signup_promoter_user_id)
        .where(*_base_sub_filter(client_id, start_utc, end_utc))
        .group_by(
            Subscription.signup_promoter_user_id,
            User.name, User.phone,
        )
        .order_by(func.sum(Subscription.markup_paise).desc())
    )).all()
    return [
        {
            "signup_promoter_user_id": r.fac,
            "facilitator_name": r.fac_name,
            "facilitator_phone": r.fac_phone,
            "sub_count": int(r.cnt or 0),
            "total_markup_paise": int(r.total_markup or 0),
        }
        for r in rows
    ]


async def list_clients_for_month(
    db: AsyncSession, year: int, month: int,
) -> list[dict]:
    """SA Portal — list every real client with their aggregated totals
    for the month. Zero-markup clients are included for completeness
    (so the SA sees the full roster each month). Excludes training /
    coaching workspace Clients."""
    start_utc, end_utc = ist_month_bounds_utc(year, month)
    # Pull just real clients (v_real_clients view would be ideal, but
    # the view's definition may not include clients with zero subs in
    # the window — do the aggregate client-side).
    client_rows = (await db.execute(
        select(Client.id, Client.full_name, Client.short_name).where(
            Client.is_coaching.is_(False),
            Client.is_internal_training.is_(False),
            Client.is_training.is_(False),
        )
    )).all()

    # Aggregate in one query across all clients.
    agg_rows = (await db.execute(
        select(
            Subscription.client_id.label("cid"),
            func.count(Subscription.id).label("cnt"),
            func.coalesce(func.sum(Subscription.markup_paise), 0).label("total_markup"),
        )
        .where(
            Subscription.subscription_type == SubscriptionType.SELF,
            Subscription.status == SubscriptionStatus.ACTIVE,
            Subscription.subscription_date >= start_utc,
            Subscription.subscription_date < end_utc,
            Subscription.markup_paise.is_not(None),
        )
        .group_by(Subscription.client_id)
    )).all()
    by_client: dict[str, tuple[int, int]] = {r.cid: (int(r.cnt or 0), int(r.total_markup or 0)) for r in agg_rows}
    return [
        {
            "client_id": c.id,
            "client_full_name": c.full_name,
            "client_short_name": c.short_name,
            "sub_count": by_client.get(c.id, (0, 0))[0],
            "total_markup_paise": by_client.get(c.id, (0, 0))[1],
        }
        for c in client_rows
    ]
