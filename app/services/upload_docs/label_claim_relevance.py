"""Live-derivation of Label Claim regulatory context per Practice.

For each Practice (or library row) inside an advisory artefact, return
one of:
  - "PEST"       — approved for THIS crop + THIS pest (emerald chip)
  - "CROP"       — approved for THIS crop, different pest (amber chip)
  - "CROP_GROUP" — approved for a RELATED crop in the same curated
                   family (e.g., Chilli's claim shown on Capsicum).
                   Sky-blue chip.
  - None         — no CIBRC Label Claim entry on this crop or its
                   family; nothing shown

Chip priority: PEST > CROP > CROP_GROUP > None.

Only INPUT-kind pesticide/chemistry L2 Practices qualify — ITKs,
fertilisers, general-information rows have no concept of label claim.

Match strategy per molecule:
  1. Exact common_name_cosh_id match (Element.cosh_ref on COMMON_NAME).
  2. Fallback: lowercased name match against common_name_of_input.

Chemistry class scope: Label Claim docs today are INSECTICIDES only;
query runs across all chemistry classes so FUNGICIDES etc. auto-join
when those doc types ship — no code change needed.
"""
from __future__ import annotations

from typing import Optional, Sequence

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.advisory.models import (
    Element, Practice, SPRecommendation, Timeline,
)
from app.modules.upload_docs.models import CibrcLabelClaimPractice


# L2 types that carry a chemistry identity — these are the only ones
# where Label Claim can apply. Non-chemistry L2s (ITKs, fertilisers,
# instructions) have no CIBRC counterpart.
_CHEMISTRY_L2S = frozenset({
    "CHEMICAL_PESTICIDES",
    "MICROBIAL_PESTICIDES",
    "BOTANICAL_PESTICIDES",
    "CHEMICAL_HERBICIDES",
    "OTHER_PESTICIDES",
})


def _norm(s: Optional[str]) -> str:
    return (s or "").strip().lower()


async def _resolve_chips_for_molecules(
    db: AsyncSession,
    *,
    crop_cosh_id: Optional[str],
    pest_cosh_id: Optional[str],
    molecules: Sequence[dict],
) -> dict[str, str]:
    """Core resolver shared across all surfaces.

    ``molecules`` is a sequence of ``{key, cosh_ref, value}`` dicts.
      - ``key`` — whatever the caller wants in the result dict
        (practice_id, library_row_id, …).
      - ``cosh_ref`` — molecule's cosh id (preferred match path).
      - ``value`` — text form (fallback match path).
      - ``pest_cosh_id`` *(optional)* — per-molecule pest context,
        used for the PEST tier when the caller has heterogeneous pest
        context per row (e.g., CHA Library browse rows). When absent,
        the top-level ``pest_cosh_id`` arg is used instead.

    Returns ``{key: "PEST" | "CROP" | "CROP_GROUP"}``. Molecules with
    no match are omitted from the dict.
    """
    if not crop_cosh_id or not molecules:
        return {}
    # Lazy import to avoid service → router cycle at import time. The
    # dicts are module-level constants; re-resolve is cheap.
    from app.modules.upload_docs.router import (
        _FAMILY_BY_CROP_ID,
        _LC_CROP_FAMILIES,
    )
    family = _FAMILY_BY_CROP_ID.get(crop_cosh_id)
    family_crop_ids: set[str] = (
        set(_LC_CROP_FAMILIES[family].keys()) if family else set()
    )
    family_crop_ids.add(crop_cosh_id)

    cosh_ids = {m["cosh_ref"] for m in molecules if m.get("cosh_ref")}
    value_set = {_norm(m.get("value")) for m in molecules if m.get("value")}
    value_set.discard("")

    lib_conds = []
    if cosh_ids:
        lib_conds.append(
            CibrcLabelClaimPractice.common_name_cosh_id.in_(cosh_ids)
        )
    if value_set:
        lib_conds.append(
            func.lower(CibrcLabelClaimPractice.common_name_of_input).in_(value_set)
        )
    if not lib_conds:
        return {}

    lib_rows = (await db.execute(
        select(CibrcLabelClaimPractice).where(
            CibrcLabelClaimPractice.crop_cosh_id.in_(family_crop_ids),
            or_(*lib_conds),
        )
    )).scalars().all()
    if not lib_rows:
        return {}

    # Index matches per molecule key (cosh_id or name) to a list of
    # (crop_cosh_id, pest_cosh_id) pairs. The priority ladder below
    # walks these lists per practice.
    cosh_matches: dict[str, list[tuple[str, Optional[str]]]] = {}
    name_matches: dict[str, list[tuple[str, Optional[str]]]] = {}
    for r in lib_rows:
        pair = (r.crop_cosh_id, r.pest_cosh_id)
        if r.common_name_cosh_id:
            cosh_matches.setdefault(r.common_name_cosh_id, []).append(pair)
        nkey = _norm(r.common_name_of_input)
        if nkey:
            name_matches.setdefault(nkey, []).append(pair)

    chips: dict[str, str] = {}
    for m in molecules:
        matches: list[tuple[str, Optional[str]]] = []
        if m.get("cosh_ref") and m["cosh_ref"] in cosh_matches:
            matches = cosh_matches[m["cosh_ref"]]
        else:
            nkey = _norm(m.get("value"))
            if nkey and nkey in name_matches:
                matches = name_matches[nkey]
        if not matches:
            continue
        # Priority ladder: PEST > CROP > CROP_GROUP. Per-molecule
        # pest_cosh_id overrides the top-level arg when present.
        effective_pest = m.get("pest_cosh_id") or pest_cosh_id
        hit_pest = bool(
            effective_pest
            and any(c == crop_cosh_id and p == effective_pest for c, p in matches)
        )
        hit_crop = any(c == crop_cosh_id for c, _ in matches)
        hit_group = bool(family) and any(
            c in family_crop_ids and c != crop_cosh_id for c, _ in matches
        )
        if hit_pest:
            chips[m["key"]] = "PEST"
        elif hit_crop:
            chips[m["key"]] = "CROP"
        elif hit_group:
            chips[m["key"]] = "CROP_GROUP"
    return chips


async def _molecules_from_timelines(
    db: AsyncSession, timeline_ids: Sequence[str],
) -> list[dict]:
    """Collect COMMON_NAME molecules for chemistry Practices under the
    given timelines. Returns the list shape ``_resolve_chips_for_
    molecules`` expects (key = practice_id).
    """
    if not timeline_ids:
        return []
    practices = (await db.execute(
        select(Practice).where(
            Practice.timeline_id.in_(timeline_ids),
            Practice.l2_type.in_(_CHEMISTRY_L2S),
        )
    )).scalars().all()
    if not practices:
        return []
    practice_ids = [p.id for p in practices]
    common_name_els = (await db.execute(
        select(Element).where(
            Element.practice_id.in_(practice_ids),
            Element.element_type == "COMMON_NAME",
        )
    )).scalars().all()
    el_by_practice: dict[str, Element] = {}
    for el in common_name_els:
        if el.practice_id not in el_by_practice:
            el_by_practice[el.practice_id] = el
    return [
        {"key": pid, "cosh_ref": el.cosh_ref, "value": el.value}
        for pid, el in el_by_practice.items()
    ]


async def label_claim_relevance_for_sp(
    db: AsyncSession, sp_id: str,
) -> dict[str, str]:
    """Returns ``{practice_id: chip}`` for one SpRec. PEST tier active
    (SpRec carries ``specific_problem_cosh_id``)."""
    sp = await db.get(SPRecommendation, sp_id)
    if sp is None or sp.crop_cosh_id is None:
        return {}
    tl_ids = (await db.execute(
        select(Timeline.id).where(Timeline.sp_recommendation_id == sp_id)
    )).scalars().all()
    molecules = await _molecules_from_timelines(db, tl_ids)
    return await _resolve_chips_for_molecules(
        db,
        crop_cosh_id=sp.crop_cosh_id,
        pest_cosh_id=sp.specific_problem_cosh_id,
        molecules=molecules,
    )


async def label_claim_relevance_for_package(
    db: AsyncSession, package_id: str,
) -> dict[str, str]:
    """Returns ``{practice_id: chip}`` for one Package. PEST tier not
    available (Packages have no pest axis), so only CROP / CROP_GROUP
    tiers return."""
    from app.modules.advisory.models import Package
    pkg = await db.get(Package, package_id)
    if pkg is None or pkg.crop_cosh_id is None:
        return {}
    tl_ids = (await db.execute(
        select(Timeline.id).where(Timeline.package_id == package_id)
    )).scalars().all()
    molecules = await _molecules_from_timelines(db, tl_ids)
    return await _resolve_chips_for_molecules(
        db,
        crop_cosh_id=pkg.crop_cosh_id,
        pest_cosh_id=None,
        molecules=molecules,
    )


async def label_claim_relevance_for_standard_response(
    db: AsyncSession, sr_id: str,
) -> dict[str, str]:
    """Returns ``{practice_id: chip}`` for one Q&A Standard Response.
    When the SR is crop-agnostic (``crop_cosh_id`` NULL) no chips
    resolve — the regulatory context is undefined."""
    from app.modules.farmpundit.models import StandardResponse
    sr = await db.get(StandardResponse, sr_id)
    if sr is None or sr.crop_cosh_id is None:
        return {}
    tl_ids = (await db.execute(
        select(Timeline.id).where(Timeline.standard_response_id == sr_id)
    )).scalars().all()
    molecules = await _molecules_from_timelines(db, tl_ids)
    return await _resolve_chips_for_molecules(
        db,
        crop_cosh_id=sr.crop_cosh_id,
        pest_cosh_id=None,
        molecules=molecules,
    )


async def label_claim_relevance_for_library_rows(
    db: AsyncSession,
    *,
    crop_cosh_id: Optional[str],
    molecules: Sequence[dict],
) -> dict[str, str]:
    """Generic entry point for library browse surfaces. Caller shapes
    the molecule list with ``key`` = library row id. No pest context
    (library rows are reference-only), so only CROP / CROP_GROUP tiers
    return.
    """
    return await _resolve_chips_for_molecules(
        db,
        crop_cosh_id=crop_cosh_id,
        pest_cosh_id=None,
        molecules=molecules,
    )
