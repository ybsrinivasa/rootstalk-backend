"""Own Brand retro-attach — Phase 5 Chunk E (2026-12-09).

Fires in two situations:
  1. SA PUT on `/admin/clients/{cid}/manufacturers` — the client's
     linked-manufacturer set changed, so brands that weren't
     eligible before may now be. Called inline inside the PUT handler.
  2. Explicit POST on `/client/{cid}/brand-list/retro-attach` — CA
     trigger (reserved for Phase 2's Recommended Brands flow; wired
     in Phase 1 for operability but no CP button ships).

Scope (settled 2026-12-09):
  - DRAFT SpRec Practices only — no AOM / content-versioning
    semantics in Phase 1; ACTIVE / INACTIVE untouched.
  - INPUT L0 only (brand concept doesn't apply to Non-Input / GI).
  - Only practices with NO existing BRAND_NAME Element (fill empty
    slots, never overwrite).

Algorithm:
  - Load all DRAFT INPUT Input Practices of the client that lack a
    BRAND_NAME Element.
  - For each, read COMMON_NAME / AI_CONCENTRATION / FORMULATION
    cosh_refs from Elements. Any missing → skip (matcher needs
    all three cosh_ids).
  - Call `match_brands_for_practice`. 1 match → attach; 0 or >1 →
    skip. The >1 case defers to the next SE edit / re-compose.

Returns:
    {practices_attached: int, by_sprec: [{sp_id, count}]}
"""
from __future__ import annotations

from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.advisory.models import (
    Element, Practice, PracticeL0, SPRecommendation, Timeline,
)
from app.services.own_brand_matcher import (
    attach_brand_to_practice, match_brands_for_practice,
)


async def retro_attach_for_client(
    db: AsyncSession, client_id: str,
) -> dict:
    """Walk DRAFT Input Practices for this client, attach a single-
    match Own Brand where possible, return a per-SpRec count.

    Idempotent — practices that already have a BRAND_NAME Element
    are skipped unconditionally; re-running returns 0.

    Does NOT commit — the caller holds the transaction.
    """
    # 0. Client lock toggle (Phase 2 Chunk I). Fetched once; threaded
    # into every attach so RECOMMENDED-source attaches honour it.
    # OWN-source attaches always lock regardless.
    from app.modules.clients.models import Client as _Client
    lock_recommended = bool((await db.execute(
        select(_Client.lock_recommended_brands).where(_Client.id == client_id)
    )).scalar_one_or_none())

    # 1. All DRAFT SpRec ids for this client.
    sp_ids = [
        r[0] for r in (await db.execute(
            select(SPRecommendation.id).where(
                SPRecommendation.client_id == client_id,
                SPRecommendation.status == "DRAFT",
            )
        )).all()
    ]
    if not sp_ids:
        return {"practices_attached": 0, "by_sprec": []}

    # 2. All Timelines + Practices under those SpRecs.
    tl_rows = (await db.execute(
        select(Timeline.id, Timeline.sp_recommendation_id).where(
            Timeline.sp_recommendation_id.in_(sp_ids),
        )
    )).all()
    tl_to_sp = {tid: sid for tid, sid in tl_rows}
    if not tl_to_sp:
        return {"practices_attached": 0, "by_sprec": []}

    practices = (await db.execute(
        select(Practice).where(
            Practice.timeline_id.in_(list(tl_to_sp.keys())),
            Practice.l0_type == PracticeL0.INPUT,
        )
    )).scalars().all()
    if not practices:
        return {"practices_attached": 0, "by_sprec": []}
    pr_by_id = {p.id: p for p in practices}
    pr_ids = list(pr_by_id.keys())

    # 3. Load the Elements we need: COMMON_NAME, AI_CONCENTRATION,
    # FORMULATION, BRAND_NAME. The BRAND_NAME check filters out
    # already-attached practices up front.
    el_rows = (await db.execute(
        select(Element).where(
            Element.practice_id.in_(pr_ids),
            Element.element_type.in_((
                "COMMON_NAME", "AI_CONCENTRATION", "FORMULATION",
                "BRAND_NAME",
            )),
        )
    )).scalars().all()
    els_by_practice: dict[str, dict[str, Element]] = defaultdict(dict)
    for el in el_rows:
        # First-seen per element_type wins (Practice shouldn't have
        # duplicates but defensive).
        if el.element_type not in els_by_practice[el.practice_id]:
            els_by_practice[el.practice_id][el.element_type] = el

    # 4. Walk candidates.
    by_sprec_count: dict[str, int] = defaultdict(int)
    total_attached = 0
    for p in practices:
        els = els_by_practice.get(p.id, {})
        if "BRAND_NAME" in els:
            continue  # already has a brand — skip
        cn = els.get("COMMON_NAME")
        ai = els.get("AI_CONCENTRATION")
        form = els.get("FORMULATION")
        cn_cosh = cn.cosh_ref if cn else None
        ai_cosh = ai.cosh_ref if ai else None
        form_cosh = form.cosh_ref if form else None
        if not cn_cosh:
            continue  # common_name is always required
        # Per-L2 matcher handles the ai/formulation requirement check
        # itself (Chunk J) — pass the practice's L2 so the matcher
        # drops only the required ones.
        matches = await match_brands_for_practice(
            db, client_id=client_id,
            l2_type=p.l2_type,
            common_name_cosh_id=cn_cosh,
            ai_cosh_id=ai_cosh,
            formulation_cosh_id=form_cosh,
        )
        if len(matches) != 1:
            continue  # 0 or >1 — defer to compose-time / SE action
        await attach_brand_to_practice(
            db, practice=p, brand=matches[0],
            lock_recommended=lock_recommended,
        )
        sp_id = tl_to_sp.get(p.timeline_id)
        if sp_id:
            by_sprec_count[sp_id] += 1
        total_attached += 1

    by_sprec = [
        {"sp_id": sid, "count": n}
        for sid, n in sorted(by_sprec_count.items(), key=lambda x: -x[1])
    ]
    return {"practices_attached": total_attached, "by_sprec": by_sprec}
