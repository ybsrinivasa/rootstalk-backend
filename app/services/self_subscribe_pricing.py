"""
Per-sub self-subscription fee resolver (two-tier pricing).

2026-12-19 — Single source of truth for computing a Subscription's
`(base, markup, total)` snapshot at create time. Replaces the earlier
"read `Client.subscription_fee_paise` or fall back to
`settings.subscription_amount_paise`" chain used for farmer self-
subscribe.

Shape:
  total_paise = base_paise + markup_paise
  base_paise  = platform_settings.base_subscription_fee_paise
                  (SA-controlled singleton; seeded 9900 = ₹99)
  markup_paise = client_crop_pricing[client_id, crop_cosh_id].markup_paise
                  (CA-controlled, default 0, lookup on SELF subs only)

ASSIGNED subs (promoter / pool / FTS / training-push): callers resolve
`base` here but pass `markup = 0` when they build the Subscription row.
They continue to use `Client.subscription_fee_paise` for the amount
actually charged / pool-consumed — base is snapshotted only for
settlement report consistency going forward.

Fallback behaviour:
- platform_settings row missing (shouldn't happen — seeded by
  migration k0h5d3f86l2b): raise. Caller treats as a config error.
- client_crop_pricing row missing: treat as `markup=0`. No markup
  configured yet for this (client, crop).
- crop_cosh_id None (shouldn't happen for farmer-facing paths —
  subscribe needs a Package which has a crop): markup=0.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.clients.models import ClientCropPricing
from app.modules.platform.models import PlatformSetting


@dataclass(frozen=True)
class SelfSubPrice:
    base_paise: int
    markup_paise: int

    @property
    def total_paise(self) -> int:
        return self.base_paise + self.markup_paise


async def _fetch_base_paise(db: AsyncSession) -> int:
    row = (await db.execute(
        select(PlatformSetting.base_subscription_fee_paise).where(
            PlatformSetting.id == "singleton"
        )
    )).scalar_one_or_none()
    if row is None:
        raise RuntimeError(
            "platform_settings singleton row is missing — expected to be "
            "seeded by alembic migration k0h5d3f86l2b. Investigate before "
            "allowing new subscriptions."
        )
    return int(row)


async def resolve_self_subscribe_price(
    db: AsyncSession,
    client_id: str,
    crop_cosh_id: Optional[str],
) -> SelfSubPrice:
    """Compute (base, markup) for a SELF sub at create time.

    Called by /farmer/subscriptions POST. Markup applies ONLY to SELF
    subs — ASSIGNED paths call `resolve_base_only_price` instead.
    """
    base_paise = await _fetch_base_paise(db)
    markup_paise = 0
    if crop_cosh_id:
        markup = (await db.execute(
            select(ClientCropPricing.markup_paise).where(
                ClientCropPricing.client_id == client_id,
                ClientCropPricing.crop_cosh_id == crop_cosh_id,
            )
        )).scalar_one_or_none()
        if markup is not None:
            markup_paise = int(markup)
    return SelfSubPrice(base_paise=base_paise, markup_paise=markup_paise)


async def resolve_base_only_price(db: AsyncSession) -> SelfSubPrice:
    """Snapshot shape for ASSIGNED subs. Base from platform_settings,
    markup always 0. Used by promoter-assign / pool-topup / FTS-invite /
    training-push-assign so their Subscription rows have consistent
    columns for settlement reporting (filter by subscription_type=SELF
    on the read side to exclude these from "payable to client" math)."""
    base_paise = await _fetch_base_paise(db)
    return SelfSubPrice(base_paise=base_paise, markup_paise=0)
