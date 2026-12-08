"""One-off cleanup: dedup Practices within each DRAFT SpRec's Timelines.

Context (2026-12-08): an earlier merge migration that consolidated
orphan DRAFT SpRecs into a single target DRAFT per (client, crop,
problem) reparented Timelines + moved Practices by just updating
`timeline_id`, without deduping practices within the merged Timeline.
Result: six DRAFT SpRecs ended up with stacked copies of the same
molecule inside the same Timeline — Tomato Late Blight being the
worst offender at 13 dup practices across its 3 Timelines.

Composer-side fix landed in `sp_composer.py` / `label_claim_composer.py`
so future re-composes won't recreate the problem. This script cleans
the data that's already there.

Dedup policy:
  - Key = `dedup_key_for_elements(l0_type, els)` from the shared module.
  - Within a group of >1 practices, pick the survivor:
      1. Prefer practices with a `relation_id` (they're part of an OR/
         AND structure and we don't want to orphan the relation).
      2. Tie-break: lowest display_order wins (first-added SE intent).
  - Delete losers' Element rows + Practice rows.
  - After deletion, repack display_order to 0..N-1 within each Timeline.

Dry-run mode (default) prints the plan without touching data.
Pass `--commit` to apply.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict

from sqlalchemy import select, update, delete
from sqlalchemy.ext.asyncio import AsyncSession

# Import app.main first so all model modules register their mappers
# — the Timeline <> StandardResponse relationship won't resolve
# otherwise.
from app.main import app  # noqa: F401
from app.database import AsyncSessionLocal
from app.modules.advisory.models import (
    Element, Practice, PracticeConditional, SPRecommendation, Timeline,
)
from app.services.upload_docs.dedup_keys import dedup_key_for_elements


async def _dedup_timeline(
    db: AsyncSession, tl: Timeline, *, commit: bool,
) -> tuple[int, int]:
    """Returns (practices_deleted, elements_deleted) for this Timeline."""
    practices = (await db.execute(
        select(Practice).where(Practice.timeline_id == tl.id)
        .order_by(Practice.display_order)
    )).scalars().all()
    if len(practices) < 2:
        return (0, 0)

    pr_ids = [p.id for p in practices]
    rows = (await db.execute(
        select(Element).where(Element.practice_id.in_(pr_ids))
    )).scalars().all()
    # Fetch any conditionals on this Timeline's practices so we can
    # (a) prefer conditional-carriers as survivors and (b) delete the
    # losers' conditionals before dropping the practice rows.
    conds = (await db.execute(
        select(PracticeConditional).where(PracticeConditional.practice_id.in_(pr_ids))
    )).scalars().all()
    cond_pids: set[str] = {c.practice_id for c in conds}

    els_by_p: dict[str, dict[str, str]] = defaultdict(dict)
    el_rows_by_p: dict[str, list[Element]] = defaultdict(list)
    for el in rows:
        el_rows_by_p[el.practice_id].append(el)
        if el.element_type not in els_by_p[el.practice_id]:
            els_by_p[el.practice_id][el.element_type] = el.value or ""

    groups: dict[tuple, list[Practice]] = defaultdict(list)
    for p in practices:
        k = dedup_key_for_elements(p.l0_type, els_by_p.get(p.id, {}))
        groups[k].append(p)

    losers: list[Practice] = []
    for k, members in groups.items():
        if len(members) < 2:
            continue
        # Survivor preference: conditional > relation > lowest display_order.
        with_cond = [m for m in members if m.id in cond_pids]
        with_rel = [m for m in members if m.relation_id]
        if with_cond:
            keep = min(with_cond, key=lambda m: m.display_order)
        elif with_rel:
            keep = min(with_rel, key=lambda m: m.display_order)
        else:
            keep = min(members, key=lambda m: m.display_order)
        losers.extend([m for m in members if m.id != keep.id])

    if not losers:
        return (0, 0)

    loser_ids = {m.id for m in losers}
    elements_to_del = sum(len(el_rows_by_p.get(pid, [])) for pid in loser_ids)

    if commit:
        # Delete conditionals first (if any), then Elements, then Practices.
        loser_cond_ids = [c.practice_id for c in conds if c.practice_id in loser_ids]
        if loser_cond_ids:
            await db.execute(
                delete(PracticeConditional).where(
                    PracticeConditional.practice_id.in_(loser_cond_ids),
                )
            )
        await db.execute(
            delete(Element).where(Element.practice_id.in_(loser_ids))
        )
        await db.execute(
            delete(Practice).where(Practice.id.in_(loser_ids))
        )
        await db.flush()

        # Repack display_order 0..N-1 within this Timeline.
        remaining = (await db.execute(
            select(Practice).where(Practice.timeline_id == tl.id)
            .order_by(Practice.display_order)
        )).scalars().all()
        for i, pr in enumerate(remaining):
            if pr.display_order != i:
                pr.display_order = i
        await db.flush()

    return (len(losers), elements_to_del)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--commit", action="store_true", help="apply changes (default: dry-run)")
    parser.add_argument("--sp", help="limit to a single SpRec id prefix (first 8 chars)")
    args = parser.parse_args()

    async with AsyncSessionLocal() as db:
        sps = (await db.execute(
            select(SPRecommendation).where(SPRecommendation.status == "DRAFT")
        )).scalars().all()
        total_pr = 0
        total_el = 0
        touched_sps = 0
        for sp in sps:
            if args.sp and not sp.id.startswith(args.sp):
                continue
            tls = (await db.execute(
                select(Timeline).where(Timeline.sp_recommendation_id == sp.id)
            )).scalars().all()
            sp_pr = 0
            sp_el = 0
            for tl in tls:
                pr_del, el_del = await _dedup_timeline(db, tl, commit=args.commit)
                sp_pr += pr_del
                sp_el += el_del
            if sp_pr:
                touched_sps += 1
                print(f"SpRec {sp.id[:8]} client {sp.client_id[:8]}: "
                      f"{sp_pr} practices + {sp_el} elements")
            total_pr += sp_pr
            total_el += sp_el

        print(f"\n== {'COMMIT' if args.commit else 'DRY-RUN'} ==")
        print(f"SpRecs touched: {touched_sps}")
        print(f"Practices deleted: {total_pr}")
        print(f"Elements deleted:  {total_el}")

        if args.commit:
            await db.commit()
            print("Committed.")
        else:
            print("(dry-run — no changes made)")


if __name__ == "__main__":
    asyncio.run(main())
