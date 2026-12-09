"""Own Brand matcher — Phase 5 Chunk D (2026-12-09).

Resolves "which Own Brand(s) match this Input Practice?" at compose
time. Called by both `sp_composer` (Advisory Library source) and
`label_claim_composer` (CIBRC source) right after each new Input
Practice is flushed. Returns 0 / 1 / N matching brand candidates;
the caller handles each case:

  - 0 matches → no brand attach (practice stays without
    BRAND_NAME / MANUFACTURER elements).
  - 1 match  → caller writes BRAND_NAME + MANUFACTURER Elements and
    sets `Practice.is_brand_locked = True`. Own-Brand lock is
    automatic (settled 2026-12-09).
  - N matches → caller adds the practice to the compose response's
    `needs_brand_choice` list. The CP picker opens a sync modal; SE
    picks one; frontend commits the choice via
    `/brand-list/resolve-choices`.

Match key: `(common_name_cosh_id, ai_cosh_id, formulation_cosh_id, l2)`.
Application method is NOT in the key — a brand is sold regardless of
how the farmer applies it.

Eligibility gate mirrors `own_brands.list_eligible_own_brands`: the
brand's manufacturer must be in the Client's `client_cosh_manufacturers`
set AND the brand must carry non-null manufacturer + common_name + ai
+ formulation on `BrandLookupCache`. The common_name's active-status
and L2 association are intrinsic to the practice (we're matching by
the practice's actual l2 + cosh_ids), so they don't need re-checking
here.
"""
from __future__ import annotations

from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.clients.models import ClientCoshManufacturer
from app.modules.orders.models import BrandLookupCache


async def match_brands_for_practice(
    db: AsyncSession,
    *,
    client_id: str,
    common_name_cosh_id: Optional[str],
    ai_cosh_id: Optional[str],
    formulation_cosh_id: Optional[str],
) -> list[dict]:
    """Return all Own Brands that match this practice's
    (common_name, ai, formulation) triple.

    Returns `[]` when:
      - any match-key input is None (can't match on empty),
      - client has no linked manufacturers,
      - no brand in the cache matches the key for the client's
        manufacturer set.

    Each returned dict carries the fields the caller needs to write
    Elements + the display info for the resolve modal:

        {
          brand_cosh_id, brand_name, brand_translations,
          manufacturer_cosh_id, manufacturer_name, manufacturer_translations,
        }

    Caller resolves the user-facing language via `pick_translation`;
    we return the translations dicts verbatim so language handling
    stays centralised.
    """
    if not common_name_cosh_id or not ai_cosh_id or not formulation_cosh_id:
        return []

    # Client's linked Cosh manufacturers.
    linked_mfr_ids = {
        r[0]
        for r in (await db.execute(
            select(ClientCoshManufacturer.cosh_manufacturer_id).where(
                ClientCoshManufacturer.client_id == client_id,
            )
        )).all()
    }
    if not linked_mfr_ids:
        return []

    # Match on BrandLookupCache keyed by (common_name, ai, formulation).
    rows = (await db.execute(
        select(
            BrandLookupCache.trade_name_cosh_id,
            BrandLookupCache.trade_name,
            BrandLookupCache.trade_name_translations,
            BrandLookupCache.manufacturer_cosh_id,
            BrandLookupCache.manufacturer_name,
            BrandLookupCache.manufacturer_translations,
        ).where(
            BrandLookupCache.manufacturer_cosh_id.in_(linked_mfr_ids),
            BrandLookupCache.common_name_cosh_id == common_name_cosh_id,
            BrandLookupCache.ai_concentration_cosh_id == ai_cosh_id,
            BrandLookupCache.formulation_cosh_id == formulation_cosh_id,
        )
    )).all()
    return [
        {
            "brand_cosh_id": tn_id,
            "brand_name": tn_name,
            "brand_translations": tn_tr or {},
            "manufacturer_cosh_id": mfr_id,
            "manufacturer_name": mfr_name,
            "manufacturer_translations": mfr_tr or {},
        }
        for tn_id, tn_name, tn_tr, mfr_id, mfr_name, mfr_tr in rows
    ]


async def attach_brand_to_practice(
    db: AsyncSession,
    *,
    practice,  # Practice ORM instance
    brand: dict,
) -> None:
    """Write BRAND_NAME + MANUFACTURER Elements for this brand onto
    the practice and set `is_brand_locked = True`.

    `brand` is one of the dicts returned by `match_brands_for_practice`.
    Also used by `resolve-choices` endpoint when the SE picks from the
    multi-match modal.

    Element shape per plan doc §Auto-attach logic:

        | element_type | value             | cosh_ref                |
        | BRAND_NAME   | brand display     | brand_cosh_id           |
        | MANUFACTURER | manufacturer name | manufacturer_cosh_id    |

    Values default to English (`translations.en`); PWA render path
    applies the farmer's language via `pick_translation` at response
    time, same as the Nov-26 locked-brand pattern.

    Idempotent across the practice: if BRAND_NAME / MANUFACTURER
    Elements already exist (unexpected but defensive), they are
    replaced in-place. Keeps the one-brand-per-practice invariant.
    """
    from app.modules.advisory.models import Element

    trans = brand.get("brand_translations") or {}
    brand_en = (
        trans.get("en") or trans.get("English") or brand.get("brand_name")
    )
    mtr = brand.get("manufacturer_translations") or {}
    mfr_en = (
        mtr.get("en") or mtr.get("English") or brand.get("manufacturer_name")
    )

    # Find existing BRAND_NAME / MANUFACTURER Elements (defensive —
    # auto-attach typically runs on a fresh Practice with no brand).
    existing = (await db.execute(
        select(Element).where(
            Element.practice_id == practice.id,
            Element.element_type.in_(("BRAND_NAME", "MANUFACTURER")),
        )
    )).scalars().all()
    by_type = {e.element_type: e for e in existing}

    bn = by_type.get("BRAND_NAME")
    if bn is None:
        db.add(Element(
            practice_id=practice.id,
            element_type="BRAND_NAME",
            value=brand_en,
            cosh_ref=brand["brand_cosh_id"],
            display_order=0,
        ))
    else:
        bn.value = brand_en
        bn.cosh_ref = brand["brand_cosh_id"]

    mn = by_type.get("MANUFACTURER")
    if mn is None:
        db.add(Element(
            practice_id=practice.id,
            element_type="MANUFACTURER",
            value=mfr_en,
            cosh_ref=brand["manufacturer_cosh_id"],
            display_order=0,
        ))
    else:
        mn.value = mfr_en
        mn.cosh_ref = brand["manufacturer_cosh_id"]

    practice.is_brand_locked = True
