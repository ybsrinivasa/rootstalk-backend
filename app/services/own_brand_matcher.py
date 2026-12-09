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

from app.modules.clients.models import ClientCoshManufacturer, ClientRecommendedBrand
from app.modules.orders.models import BrandLookupCache
from app.services.own_brands import l2_has_brand_flow, l2_requires


_BRAND_CACHE_SELECT = (
    BrandLookupCache.trade_name_cosh_id,
    BrandLookupCache.trade_name,
    BrandLookupCache.trade_name_translations,
    BrandLookupCache.manufacturer_cosh_id,
    BrandLookupCache.manufacturer_name,
    BrandLookupCache.manufacturer_translations,
)


def _row_to_brand_dict(row, source: str) -> dict:
    tn_id, tn_name, tn_tr, mfr_id, mfr_name, mfr_tr = row
    return {
        "brand_cosh_id": tn_id,
        "brand_name": tn_name,
        "brand_translations": tn_tr or {},
        "manufacturer_cosh_id": mfr_id,
        "manufacturer_name": mfr_name,
        "manufacturer_translations": mfr_tr or {},
        "source": source,  # "OWN" | "RECOMMENDED"
    }


async def match_brands_for_practice(
    db: AsyncSession,
    *,
    client_id: str,
    l2_type: Optional[str],
    common_name_cosh_id: Optional[str],
    ai_cosh_id: Optional[str] = None,
    formulation_cosh_id: Optional[str] = None,
) -> list[dict]:
    """Return brand candidates that match this practice, from either
    the Client's Own Brands or Recommended Brands.

    Match key is **per-L2** (Chunk J 2026-12-09):
      - common_name always required (the anchor).
      - ai + formulation required ONLY for L2s whose Cosh spec marks
        them required — e.g. Chemical Pesticides needs both; Insect
        Traps needs neither; Chemical Fertilizer Products needs
        formulation but not ai.
      - NPK Dosages L2s have no trade-name flow — short-circuit to [].

    Priority (settled 2026-12-09 for Phase 2):
      1. Query Own Brands first (manufacturer in `client_cosh_manufacturers`).
      2. If Own has ≥1 match → return those; skip Recommended entirely.
      3. Else query Recommended (brand_cosh_id in
         `client_recommended_brands`); return those tagged
         `source="RECOMMENDED"`.
      4. If both empty → `[]`.

    Each returned dict carries a `source` field (`"OWN"` | `"RECOMMENDED"`)
    so the caller (attacher / resolver) can apply the right lock
    semantics.

    Returns `[]` when a REQUIRED match-key input is None for this L2.
    An absent-but-not-required cosh_id is fine — the query filter
    simply doesn't restrict on that column.
    """
    if not common_name_cosh_id:
        return []
    if l2_type and not l2_has_brand_flow(l2_type):
        return []  # NPK Dosages — no trade-name flow

    # Per-L2 field requirements.
    needs_ai = bool(l2_type) and l2_requires(l2_type, "ai")
    needs_form = bool(l2_type) and l2_requires(l2_type, "formulation")
    if needs_ai and not ai_cosh_id:
        return []
    if needs_form and not formulation_cosh_id:
        return []

    # Build filter list conditionally.
    def _base_where():
        where = [
            BrandLookupCache.common_name_cosh_id == common_name_cosh_id,
        ]
        if needs_ai:
            where.append(BrandLookupCache.ai_concentration_cosh_id == ai_cosh_id)
        if needs_form:
            where.append(BrandLookupCache.formulation_cosh_id == formulation_cosh_id)
        return where

    # 1. Own Brands.
    linked_mfr_ids = {
        r[0]
        for r in (await db.execute(
            select(ClientCoshManufacturer.cosh_manufacturer_id).where(
                ClientCoshManufacturer.client_id == client_id,
            )
        )).all()
    }
    if linked_mfr_ids:
        own_rows = (await db.execute(
            select(*_BRAND_CACHE_SELECT).where(
                BrandLookupCache.manufacturer_cosh_id.in_(linked_mfr_ids),
                *_base_where(),
            )
        )).all()
        if own_rows:
            return [_row_to_brand_dict(r, "OWN") for r in own_rows]

    # 2. Recommended Brands fallback.
    recommended_ids = {
        r[0]
        for r in (await db.execute(
            select(ClientRecommendedBrand.brand_cosh_id).where(
                ClientRecommendedBrand.client_id == client_id,
            )
        )).all()
    }
    if not recommended_ids:
        return []
    rec_rows = (await db.execute(
        select(*_BRAND_CACHE_SELECT).where(
            BrandLookupCache.trade_name_cosh_id.in_(recommended_ids),
            *_base_where(),
        )
    )).all()
    return [_row_to_brand_dict(r, "RECOMMENDED") for r in rec_rows]


async def attach_brand_to_practice(
    db: AsyncSession,
    *,
    practice,  # Practice ORM instance
    brand: dict,
    lock_recommended: bool = False,
) -> None:
    """Write BRAND_NAME + MANUFACTURER Elements for this brand onto
    the practice and set `is_brand_locked` per the source rules.

    `brand` is one of the dicts returned by `match_brands_for_practice`
    (must carry `source: "OWN" | "RECOMMENDED"` field — added Phase 2).
    Also used by `resolve-choices` endpoint.

    Lock semantics (settled 2026-12-09):
      - `source="OWN"`         → always `is_brand_locked = True`.
      - `source="RECOMMENDED"` → `is_brand_locked = lock_recommended`
        (the caller passes `Client.lock_recommended_brands`).
      - `source` missing (pre-Phase-2 callers) → treat as OWN for
        back-compat; always lock.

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

    source = brand.get("source", "OWN")
    if source == "RECOMMENDED":
        practice.is_brand_locked = bool(lock_recommended)
    else:
        practice.is_brand_locked = True
