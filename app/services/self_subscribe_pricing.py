"""
Per-sub self-subscription fee resolver (two-tier pricing).

2026-12-19 — Single source of truth for computing a Subscription's
`(base, markup, total)` snapshot at create time.

2027-01-01 (AM) — Shipped a duplicate per-client override column
(`Client.base_subscription_fee_paise_override`) + new SA Portal section.
Retired same day: YB pointed out the existing
`Client.subscription_fee_paise` (set via Companies → Edit → Subscription
fee per crop, under Advisory-Only Mode) is already the per-client
subscription-fee control CAs and SAs are used to. Resolver now reads
that field instead; the new column + endpoints were reverted.

Shape:
  total_paise = base_paise + markup_paise
  base_paise  = clients.subscription_fee_paise
                  IF NOT NULL for this client (per-client override set
                  via Companies → Edit → Subscription fee per crop;
                  currently gated behind Advisory-Only Mode in the UI)
                ELSE platform_settings.base_subscription_fee_paise
                  (SA-controlled singleton; seeded 9900 = ₹99)
  markup_paise = client_crop_pricing[client_id, crop_cosh_id].markup_paise
                  (CA-controlled, default 0, lookup on SELF subs only)

ASSIGNED subs (promoter / pool / FTS / training-push): callers resolve
`base` here but pass `markup = 0` when they build the Subscription row.
The per-client base override applies equally to ASSIGNED paths because
"Test Org's base IS ₹1 for this client" is a client-level fact — a
promoter pushing a Package for that client should also see ₹1.

Fallback behaviour:
- client.subscription_fee_paise IS NULL: read global base.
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

from app.modules.clients.models import Client, ClientCropPricing
from app.modules.platform.models import PlatformSetting


@dataclass(frozen=True)
class SelfSubPrice:
    base_paise: int
    markup_paise: int

    @property
    def total_paise(self) -> int:
        return self.base_paise + self.markup_paise


async def _fetch_global_base_paise(db: AsyncSession) -> int:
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


async def _resolve_base_paise(db: AsyncSession, client_id: str) -> int:
    """Per-client override (Client.subscription_fee_paise) wins over
    the global platform base. Non-null value on the client row is
    treated as "this client's base fee, full stop"; CA markup layers
    on top as usual."""
    override = (await db.execute(
        select(Client.subscription_fee_paise).where(
            Client.id == client_id
        )
    )).scalar_one_or_none()
    if override is not None:
        return int(override)
    return await _fetch_global_base_paise(db)


async def resolve_self_subscribe_price(
    db: AsyncSession,
    client_id: str,
    crop_cosh_id: Optional[str],
) -> SelfSubPrice:
    """Compute (base, markup) for a SELF sub at create time.

    Called by /farmer/subscriptions POST. Markup applies ONLY to SELF
    subs — ASSIGNED paths call `resolve_base_only_price` instead.
    """
    base_paise = await _resolve_base_paise(db, client_id)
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


async def resolve_base_only_price(
    db: AsyncSession,
    client_id: Optional[str] = None,
) -> SelfSubPrice:
    """Snapshot shape for ASSIGNED subs. Base from client override if
    set, else global platform_settings. Markup always 0.

    `client_id` is optional for backward compatibility with older call
    sites that passed no client context (they get the global base).
    New call sites should pass `client_id` so the override applies to
    assigned subs too — "Test Org's base IS ₹1" should hold
    regardless of assigner path.
    """
    if client_id is not None:
        base_paise = await _resolve_base_paise(db, client_id)
    else:
        base_paise = await _fetch_global_base_paise(db)
    return SelfSubPrice(base_paise=base_paise, markup_paise=0)
