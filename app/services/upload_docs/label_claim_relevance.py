"""Live-derivation of Label Claim regulatory context per Practice.

For each Practice inside an SpRecommendation, return one of:
  - "PEST"  — molecule is CIBRC-approved for THIS crop + THIS pest
              (the strongest regulatory backing; emerald chip in UI)
  - "CROP"  — molecule is CIBRC-approved for THIS crop but for a
              DIFFERENT pest (SE's judgment extends the claim;
              amber chip in UI)
  - None    — no CIBRC Label Claim entry on this crop; nothing shown

Only INPUT-kind pesticide/chemistry L2 Practices qualify — ITKs,
fertilisers, general-information rows have no concept of label claim.

Match strategy:
  1. Exact common_name_cosh_id match (Element.cosh_ref on COMMON_NAME).
     Precise molecule identity via Cosh.
  2. Fallback: token-match the Element value against common_name_of_
     input in the library (lowercased, trimmed). Catches cases where
     the Element has no cosh_ref (hand-edited practices).

Chemistry class scope: Label Claim docs today are INSECTICIDES only;
FUNGICIDES / HERBICIDES / ACARICIDES will auto-join when those doc
types ship — no code change needed. We query all chemistry classes
and let the match happen.
"""
from __future__ import annotations

from typing import Optional

from sqlalchemy import select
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


async def label_claim_relevance_for_sp(
    db: AsyncSession, sp_id: str,
) -> dict[str, str]:
    """Returns `{practice_id: "PEST" | "CROP"}` — one entry per
    practice that has a non-None chip. Practices with no chip are
    omitted from the dict (frontend treats absence as "no chip").
    """
    sp = await db.get(SPRecommendation, sp_id)
    if sp is None or sp.crop_cosh_id is None:
        return {}
    # Pest context of this SpRec — the specific_problem the SE is
    # authoring for. Determines PEST vs CROP tagging.
    sp_pest_cosh_id = sp.specific_problem_cosh_id

    # Fetch all Practices in this SpRec's timelines + their Elements.
    tl_ids = (await db.execute(
        select(Timeline.id).where(Timeline.sp_recommendation_id == sp_id)
    )).scalars().all()
    if not tl_ids:
        return {}
    practices = (await db.execute(
        select(Practice).where(
            Practice.timeline_id.in_(tl_ids),
            Practice.l2_type.in_(_CHEMISTRY_L2S),
        )
    )).scalars().all()
    if not practices:
        return {}
    practice_ids = [p.id for p in practices]

    # Gather each Practice's COMMON_NAME element (value + cosh_ref).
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
    if not el_by_practice:
        return {}

    # Collect the Cosh common_name ids + lowercased value strings we
    # need to probe the library against.
    cosh_ids = {el.cosh_ref for el in el_by_practice.values() if el.cosh_ref}
    value_set = {_norm(el.value) for el in el_by_practice.values() if el.value}

    # Pull all Library rows for this crop whose molecule matches any
    # of our Practices (by cosh_id OR by name string). One query gets
    # the full relevance context.
    lib_conds = []
    if cosh_ids:
        lib_conds.append(CibrcLabelClaimPractice.common_name_cosh_id.in_(cosh_ids))
    if value_set:
        # Case-insensitive name match for the fallback path. SQLAlchemy's
        # ilike() is fine on Postgres; keeps per-row filter in-DB.
        from sqlalchemy import or_, func
        lib_conds.append(
            func.lower(CibrcLabelClaimPractice.common_name_of_input).in_(value_set)
        )
    if not lib_conds:
        return {}
    from sqlalchemy import or_
    lib_rows = (await db.execute(
        select(CibrcLabelClaimPractice).where(
            CibrcLabelClaimPractice.crop_cosh_id == sp.crop_cosh_id,
            or_(*lib_conds),
        )
    )).scalars().all()
    if not lib_rows:
        return {}

    # Index library matches by both keys for fast lookup per Practice.
    # cosh_id_to_pests: molecule cosh_id → set of pest_cosh_ids it's
    # CIBRC-approved for on this crop
    # name_to_pests: lowercased common_name_of_input → same
    cosh_id_to_pests: dict[str, set[str]] = {}
    name_to_pests: dict[str, set[str]] = {}
    for r in lib_rows:
        pcid = r.pest_cosh_id  # may be None if library row has an
                               # unresolved pest; counts as "CROP only"
        if r.common_name_cosh_id:
            cosh_id_to_pests.setdefault(r.common_name_cosh_id, set()).add(pcid or "")
        nkey = _norm(r.common_name_of_input)
        if nkey:
            name_to_pests.setdefault(nkey, set()).add(pcid or "")

    chips: dict[str, str] = {}
    for pid, el in el_by_practice.items():
        pests: set[str] = set()
        if el.cosh_ref and el.cosh_ref in cosh_id_to_pests:
            pests = cosh_id_to_pests[el.cosh_ref]
        else:
            nkey = _norm(el.value)
            if nkey in name_to_pests:
                pests = name_to_pests[nkey]
        if not pests:
            continue  # no match → no chip
        # Non-empty pests: does any match the SpRec's pest?
        if sp_pest_cosh_id and sp_pest_cosh_id in pests:
            chips[pid] = "PEST"
        else:
            chips[pid] = "CROP"
    return chips
