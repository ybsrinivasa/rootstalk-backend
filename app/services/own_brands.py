"""Own Brands service — Phase 5 Chunk B (2026-12-09).

Lists eligible Own Brands for a Client, where "Own" means the brand's
manufacturer is in the Client's `client_cosh_manufacturers` set
(authored by the SA from the Client-detail Manufacturer section).

Eligibility gate (confirmed 2026-12-09):
    A brand surfaces only when ALL of these hold:
      1. `manufacturer_cosh_id` is in the Client's linked set.
      2. The row carries `common_name_cosh_id`, `ai_concentration_cosh_id`,
         `formulation_cosh_id` (all non-null in BrandLookupCache).
      3. The `common_name` is `status=active` in Cosh.
      4. The `common_name` has at least one L2 association in the
         `commonnames_l2` Cosh Connect, AND that L2 is one of the
         INPUT L2 types (Phase 1 scope — brand attach only applies to
         Input practices).

Data source: `brand_lookup_cache` (materialised join of all five
tradename_* Connects, refreshed via SA endpoint). Plus live joins
against Cosh for the active-status + L2 checks since those aren't
baked into the cache.

Output shape per brand row (one row per (trade_name × common_name × L2)
tuple — a combo brand or a cross-L2 common_name produces multiple rows):

    {
      brand_cosh_id, brand_name,
      manufacturer_cosh_id, manufacturer_name,
      common_name_cosh_id, common_name,
      ai_concentration, formulation,
      l0, l1, l2,
      image_url,          # NULL until Chunk C ships the image library
    }

Phase 1 design calls (see Plan doc §Open questions, resolved 2026-12-09):
  - Authoring surface is English — names resolve from `translations.en`
    with cosh_id fallback.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.clients.models import ClientBrandImage, ClientCoshManufacturer
from app.modules.orders.models import BrandLookupCache
from app.modules.sync.models import CoshConnectRow, CoshCoreItem
from app.services.cosh_constants import (
    COSH_COMMON_NAMES_CORE,
    COSH_COMMONNAMES_L2_CONNECT,
    COSH_L2_DATA_CORE,
    PYTHON_L2_TO_COSH_UUID,
)
from app.services.cosh_options_view import (
    L2_COMPLETENESS_REQUIREMENTS, L2_TYPES_WITHOUT_TRADE_NAMES,
)
from app.services.practice_taxonomy import TAXONOMY


def l2_requires(l2_type: str, field: str) -> bool:
    """True if this L2 requires `field` (one of "ai", "formulation",
    "manufacturer") per `L2_COMPLETENESS_REQUIREMENTS`. Returns False
    for L2s not in the spec (e.g. NPK Dosages which use no trade-name
    flow at all — their brand coverage is intentionally zero).
    """
    return field in L2_COMPLETENESS_REQUIREMENTS.get(l2_type, frozenset())


def l2_has_brand_flow(l2_type: str) -> bool:
    """False for L2s that don't use the trade-name flow (NPK Dosages).
    Brand auto-attach + Own Brands list + Recommended Brand picker
    all short-circuit these L2s to zero results.
    """
    return l2_type not in L2_TYPES_WITHOUT_TRADE_NAMES


# Phase 1: Input L0 only. Build the set from TAXONOMY so adding a new
# Input L2 downstream automatically surfaces brands for it.
INPUT_L2_TYPES: frozenset[str] = frozenset(
    l2
    for l1_map in TAXONOMY.get("INPUT", {}).values()
    for l2 in l1_map
)

# Reverse map: Cosh l2_data cosh_id → Python L2 enum string.
_COSH_UUID_TO_PYTHON_L2: dict[str, str] = {
    v: k for k, v in PYTHON_L2_TO_COSH_UUID.items()
}


def _l1_for_l2(l2: str) -> Optional[str]:
    """Return the L1 name that houses this L2 under INPUT, or None."""
    for l1_name, l2_list in TAXONOMY.get("INPUT", {}).items():
        if l2 in l2_list:
            return l1_name
    return None


def _en_name(translations, fallback: str) -> str:
    """Pick the English translation from a Cosh translations map.
    Falls back to the cosh_id (passed as `fallback`) if nothing maps.
    """
    if isinstance(translations, dict):
        name = translations.get("en") or translations.get("English")
        if name:
            return name
        # First non-empty value as a last resort.
        for v in translations.values():
            if v:
                return v
    return fallback


async def list_eligible_own_brands(
    db: AsyncSession, client_id: str,
) -> list[dict]:
    """Return the eligible Own Brands for this Client, as described in
    the module docstring.

    Returns `[]` when the Client has no linked manufacturers or none
    of the linked manufacturers have brands passing the eligibility
    gate.
    """
    # 1. Client's linked manufacturer cosh_ids.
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

    # 2. BrandLookupCache rows where manufacturer is in the client's
    # set + common_name non-null. ai + formulation are L2-dependent
    # (Chunk J 2026-12-09) — not required at query time; filtered
    # per L2 during the fan-out loop.
    cache_rows = (await db.execute(
        select(BrandLookupCache).where(
            BrandLookupCache.manufacturer_cosh_id.in_(linked_mfr_ids),
            BrandLookupCache.common_name_cosh_id.isnot(None),
        )
    )).scalars().all()
    if not cache_rows:
        return []

    # 3. Resolve common_names — need the English name AND to filter
    # out inactive ones.
    cn_ids = {r.common_name_cosh_id for r in cache_rows}
    cn_rows = (await db.execute(
        select(CoshCoreItem.cosh_id, CoshCoreItem.translations).where(
            CoshCoreItem.core_type == COSH_COMMON_NAMES_CORE,
            CoshCoreItem.cosh_id.in_(cn_ids),
            CoshCoreItem.status == "active",
        )
    )).all()
    active_cn_name: dict[str, str] = {
        cosh_id: _en_name(trans, cosh_id)
        for cosh_id, trans in cn_rows
    }

    # 4a. Brand images from the client's image library (Chunk C). Keyed
    # by brand_cosh_id (= trade_name_cosh_id).
    brand_ids = {r.trade_name_cosh_id for r in cache_rows}
    img_rows = (await db.execute(
        select(ClientBrandImage.brand_cosh_id, ClientBrandImage.image_url).where(
            ClientBrandImage.client_id == client_id,
            ClientBrandImage.brand_cosh_id.in_(brand_ids),
        )
    )).all()
    image_by_brand: dict[str, str] = {b: u for b, u in img_rows}

    # 4. L2 associations for the active common_names.
    cnl2_rows = (await db.execute(
        select(CoshConnectRow).where(
            CoshConnectRow.connect_type == COSH_COMMONNAMES_L2_CONNECT,
            CoshConnectRow.status == "active",
        )
    )).scalars().all()
    cn_to_l2_uuids: dict[str, set[str]] = defaultdict(set)
    for r in cnl2_rows:
        ep = {e.get("role"): e.get("cosh_id") for e in (r.endpoints or [])}
        cn = ep.get(COSH_COMMON_NAMES_CORE)
        l2 = ep.get(COSH_L2_DATA_CORE)
        if cn in active_cn_name and l2:
            cn_to_l2_uuids[cn].add(l2)

    # 5. Assemble output rows. Each cache row fans out across its
    # common_name's L2s (filtered to INPUT only). Per-L2 eligibility
    # check (Chunk J): a brand surfaces for an L2 only when every
    # Cosh-required field for that L2 is populated on the cache row.
    out: list[dict] = []
    for row in cache_rows:
        cn_id = row.common_name_cosh_id
        if cn_id not in active_cn_name:
            continue  # inactive common_name — gate (3)
        for l2_uuid in cn_to_l2_uuids.get(cn_id, ()):
            l2_enum = _COSH_UUID_TO_PYTHON_L2.get(l2_uuid)
            if l2_enum is None or l2_enum not in INPUT_L2_TYPES:
                continue  # not an Input L2 — Phase 1 scope
            if not l2_has_brand_flow(l2_enum):
                continue  # NPK Dosages — no trade-name flow by design
            # Per-L2 field check
            if l2_requires(l2_enum, "ai") and not row.ai_concentration_cosh_id:
                continue
            if l2_requires(l2_enum, "formulation") and not row.formulation_cosh_id:
                continue
            out.append({
                "brand_cosh_id": row.trade_name_cosh_id,
                "brand_name": _en_name(
                    row.trade_name_translations, row.trade_name,
                ),
                "manufacturer_cosh_id": row.manufacturer_cosh_id,
                "manufacturer_name": _en_name(
                    row.manufacturer_translations, row.manufacturer_name or row.manufacturer_cosh_id,
                ),
                "common_name_cosh_id": cn_id,
                "common_name": active_cn_name[cn_id],
                "ai_concentration": row.ai_concentration_display,
                "formulation_cosh_id": row.formulation_cosh_id,
                "formulation": _en_name(
                    row.formulation_translations, row.formulation_name or row.formulation_cosh_id,
                ),
                "l0": "INPUT",
                "l1": _l1_for_l2(l2_enum),
                "l2": l2_enum,
                "image_url": image_by_brand.get(row.trade_name_cosh_id),
            })
    out.sort(key=lambda r: (
        (r["brand_name"] or "").casefold(),
        (r["common_name"] or "").casefold(),
        r["l2"],
    ))
    return out
