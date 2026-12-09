"""Backfill `cosh_ref` on AI_CONCENTRATION Elements of
LC-composed practices (Phase 5 Chunk D follow-up, 2026-12-09).

Background: before `label_claim_composer` was patched to resolve
AI cosh_refs, every LC-composed Practice landed with
`AI_CONCENTRATION: value='<text>', cosh_ref=None`. The SP edit
modal binds its AI dropdown to `cosh_ref || value`, so the bare
text falls through and the AI ↔ Formulation cross-filter poisons
both dropdowns (user-reported on Tomato Fruit Borer /
Lambda-cyhalothrin 04.90%).

This script walks every Practice where `source='LABEL_CLAIM'` and
its `AI_CONCENTRATION` Element has a value but no cosh_ref, looks
up the correct cosh_ref via the same `list_ai_concentrations`
cascade + `_normalize_ai_text` normalisation that compose uses now,
and patches the Element.

Idempotent — safe to re-run; already-populated cosh_refs are left
alone. Dry-run default; `--commit` applies. `--l2 X` optionally
limits to one L2 (useful if you want to test the flow on one
chemistry first).
"""
from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict

from sqlalchemy import select

from app.main import app  # noqa: F401
from app.database import AsyncSessionLocal
from app.modules.advisory.models import Element, Practice
from app.services.upload_docs.sp_composer import (
    _build_ai_lookup_for_common_names, _normalize_ai_text,
)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--commit", action="store_true")
    parser.add_argument("--l2", default=None, help="limit to a single L2 type")
    args = parser.parse_args()

    async with AsyncSessionLocal() as db:
        # Pull every AI_CONCENTRATION Element on a LABEL_CLAIM practice
        # that has a value but no cosh_ref. One join on the Element side
        # keeps this cheap.
        q = (
            select(
                Element.id, Element.value,
                Practice.id, Practice.l2_type,
            )
            .select_from(Element.__table__.join(
                Practice.__table__, Practice.id == Element.practice_id,
            ))
            .where(
                Element.element_type == "AI_CONCENTRATION",
                Element.cosh_ref.is_(None),
                Element.value.is_not(None),
                Practice.source == "LABEL_CLAIM",
            )
        )
        if args.l2:
            q = q.where(Practice.l2_type == args.l2)
        rows = (await db.execute(q)).all()
        if not rows:
            print("Nothing to backfill.")
            return
        print(f"Candidate AI_CONCENTRATION elements: {len(rows)}")

        # For each practice, we also need its COMMON_NAME cosh_ref.
        pr_ids = {r[2] for r in rows}
        cn_rows = (await db.execute(
            select(Element.practice_id, Element.cosh_ref).where(
                Element.practice_id.in_(pr_ids),
                Element.element_type == "COMMON_NAME",
                Element.cosh_ref.is_not(None),
            )
        )).all()
        cn_by_practice = {pid: cref for pid, cref in cn_rows}

        # Group candidates by (l2_type, cn_cosh_id) so we build one
        # ai_lookup per group (cascade is per-common_name + L2).
        groups: dict[tuple[str, str], list[tuple[str, str, str]]] = defaultdict(list)
        unresolved_cn: list[tuple[str, str]] = []
        for el_id, el_value, pr_id, pr_l2 in rows:
            cn = cn_by_practice.get(pr_id)
            if not cn:
                unresolved_cn.append((el_id, el_value))
                continue
            groups[(pr_l2 or "", cn)].append((el_id, el_value, pr_id))

        print(f"Distinct (L2, common_name) groups: {len(groups)}")
        if unresolved_cn:
            print(
                f"Skipping {len(unresolved_cn)} elements — COMMON_NAME "
                f"has no cosh_ref (can't resolve AI without it)."
            )

        patched = 0
        no_match = 0
        for (l2_type, cn_cosh_id), items in groups.items():
            ai_lookup = await _build_ai_lookup_for_common_names(
                db, {cn_cosh_id}, l2_type=l2_type or "CHEMICAL_PESTICIDES",
            )
            for el_id, el_value, _pr_id in items:
                norm = _normalize_ai_text(el_value)
                raw = (el_value or "").strip().lower()
                ref = ai_lookup.get((cn_cosh_id, norm)) or ai_lookup.get(
                    (cn_cosh_id, raw),
                )
                if ref is None:
                    no_match += 1
                    continue
                if args.commit:
                    # Fetch the Element row + mutate in place so the
                    # commit at the end picks it up.
                    el = (await db.execute(
                        select(Element).where(Element.id == el_id)
                    )).scalar_one()
                    el.cosh_ref = ref
                patched += 1

        print(
            f"\n== {'COMMIT' if args.commit else 'DRY-RUN'} ==\n"
            f"Patched: {patched}\n"
            f"No cascade match: {no_match}\n"
            f"COMMON_NAME missing: {len(unresolved_cn)}"
        )
        if args.commit:
            await db.commit()
            print("Committed.")
        else:
            print("(dry-run — no changes)")


if __name__ == "__main__":
    asyncio.run(main())
