"""Compose SpRecommendation rows from Advisory Library selections.

Phase 3 Slice 5 (2026-12-04). Called by the CP's "Add to
recommendation → Confirm" flow. Translates the user's per-practice
checkbox selections into fully-formed `SPRecommendation` +
`Timeline` + `Practice` + `Element` rows that the existing
CHA-Specific-Problem surface already renders and publishes.

The write is idempotent per request (if the request fails mid-way
SQLAlchemy rolls back the whole transaction), but NOT idempotent
across requests — hitting Confirm twice creates two DRAFTs. The
user's existing DRAFT flow (via /cha/sp/crops) is where duplicates
should be reconciled.

Compose rules settled during design (see Phase 3 discussion):
  - One SpRecommendation per (client, crop, specific_problem_cosh_id)
    selected. Problems in the library that don't resolve against
    Cosh `biological_names` are skipped + surfaced in the response.
  - Timeline from_type = "DAYS_AFTER_DETECTION" (matches the SP
    schema default); from_value/to_value parsed from the library's
    "0 to 5 days" strings.
  - Timeline.name = "{stage} · {timing}" to preserve the stage
    scoping in the Timeline label (SPRecommendation itself doesn't
    carry a stage — stage is a per-timeline concept here).
  - OR / AND group integers from the library row get stashed on
    the Practice via free-text in Element rows ("OR_GROUP"/
    "AND_GROUP" element_type values) so Slice 6's Move UX can
    preserve/break them explicitly. Not surfaced in the farmer
    render.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.advisory.models import (
    Element, Practice, PracticeL0, SPRecommendation, Timeline,
)
from app.modules.sync.models import CoshCoreItem
from app.modules.upload_docs.models import SpecificProblemPractice
from app.services.practice_taxonomy import TAXONOMY


# Map library L0 string → Practice.l0_type enum value.
_L0_MAP = {
    "Input": PracticeL0.INPUT,
    "Non-Input": PracticeL0.NON_INPUT,
    "General Information": PracticeL0.INSTRUCTION,
}


def _resolve_taxonomy_id(label: Optional[str], candidate_ids: list[str]) -> Optional[str]:
    """Map a library's free-text L1/L2 label to the corresponding
    canonical taxonomy id (UPPER_SNAKE_CASE) used by the SP edit
    modal's dropdown. Returns None if no match — caller stores NULL,
    which keeps the practice saveable but makes the modal's L1/L2
    dropdown show "pick L1/L2" placeholder until the user resolves
    manually.

    Matching tolerates:
      - Case: "Pesticides" vs "PESTICIDES"
      - Spaces → underscores: "Chemical Pesticides" → "CHEMICAL_PESTICIDES"
      - Plural ↔ singular: library's "Pesticides" (L1) matches
        taxonomy's "PESTICIDE" (singular L1); library's "ITK" matches
        taxonomy's "ITKS".

    Discovered 2026-12-04 — composer was writing library label text
    directly, breaking the Edit Practice modal's pre-fill (it does a
    strict id equality check against the taxonomy).
    """
    if not label:
        return None
    needle = label.strip().upper().replace(" ", "_").replace("-", "_")
    # Exact match first.
    if needle in candidate_ids:
        return needle
    # Singular ↔ plural drift.
    if needle.endswith("S") and needle[:-1] in candidate_ids:
        return needle[:-1]
    if (needle + "S") in candidate_ids:
        return needle + "S"
    return None


def _resolve_l1_l2(
    l0_enum: PracticeL0, l1_label: Optional[str], l2_label: Optional[str],
) -> tuple[Optional[str], Optional[str]]:
    """Resolve library L1 + L2 labels to the canonical taxonomy IDs.
    Scoped by L0 so we don't match (say) a PESTICIDE L2 under a
    NON_INPUT L0. L2 candidates further scoped by resolved L1.

    Fallback: if the resolved L0's taxonomy has only ONE L1 choice
    (today: INSTRUCTION's GENERAL), use it even when the library's
    label text doesn't textually match. Same single-child rule for
    L2. Covers the INSTRUCTION case where library rows say
    "Information / Information" but taxonomy says "GENERAL /
    GENERAL_INSTRUCTIONS".
    """
    l0_key = l0_enum.value  # "INPUT" | "NON_INPUT" | "INSTRUCTION" | "MEDIA"
    l1_candidates = list(TAXONOMY.get(l0_key, {}).keys())
    l1_id = _resolve_taxonomy_id(l1_label, l1_candidates)
    if l1_id is None and len(l1_candidates) == 1:
        l1_id = l1_candidates[0]
    if l1_id is None:
        return (None, None)
    l2_candidates = TAXONOMY[l0_key][l1_id]
    l2_id = _resolve_taxonomy_id(l2_label, l2_candidates)
    if l2_id is None and len(l2_candidates) == 1:
        l2_id = l2_candidates[0]
    return (l1_id, l2_id)


# "0 to 5 days" → (0, 5). "10 to 15 days" → (10, 15). None if unparseable.
_TIMING_RE = re.compile(r"\s*(\d+)\s*to\s*(\d+)\s*days?\s*", re.IGNORECASE)


def _parse_timing(s: Optional[str]) -> tuple[int, int]:
    """Return (from_value, to_value). Falls back to (0, 0) if we
    can't parse — Timeline requires non-null values but the user
    can edit them in the DRAFT."""
    if not s:
        return (0, 0)
    m = _TIMING_RE.search(s)
    if not m:
        return (0, 0)
    return (int(m.group(1)), int(m.group(2)))


async def _resolve_problem_cosh_id(
    db: AsyncSession, crop_name_en: str, problem_name: str,
) -> Optional[str]:
    """Look up a Cosh biological_names entry matching
    "{crop_name_en} - {problem_name}". Case-insensitive on the
    English surface form. Returns the Cosh id or None.

    `biological_names` is the core_type that actually carries the
    "crop + problem" composite (confirmed on staging 2026-12-01 —
    e.g. "Sweet Corn - Leaf Blight", "Tomato - Aphid").
    """
    needle = f"{crop_name_en} - {problem_name}".strip().lower()
    rows = (await db.execute(
        select(CoshCoreItem.cosh_id, CoshCoreItem.translations)
        .where(CoshCoreItem.core_type == "biological_names")
        .where(CoshCoreItem.status == "active")
    )).all()
    for cosh_id, tr in rows:
        if not isinstance(tr, dict):
            continue
        en = (tr.get("en") or tr.get("English") or "").strip().lower()
        if en == needle:
            return cosh_id
    return None


def _make_elements_for_practice(
    lib: SpecificProblemPractice,
) -> list[Element]:
    """Build Element rows from a library practice. Only creates
    elements where the library row has a non-null value. cosh_ref
    is deliberately left null — Slice 5 ships the SE's text as-is;
    a future pass can re-resolve against Cosh.
    """
    els: list[Element] = []
    order = 0
    def add(element_type: str, value: Optional[str]) -> None:
        nonlocal order
        if not value:
            return
        els.append(Element(
            element_type=element_type,
            value=value,
            display_order=order,
        ))
        order += 1

    # Order matches typical farmer-facing render:
    # Name first, then strength, then formulation, then dose+method,
    # then free-text (instructions / description for INFO rows).
    add("COMMON_NAME", lib.common_name_of_input)
    add("AI_CONCENTRATION", lib.ai_concentration)
    add("FORMULATION", lib.formulation_type)
    add("DOSAGE", lib.dosage_qty)
    add("DOSAGE_UNIT", lib.dosage_unit)
    add("APPLICATION_METHOD", lib.application_method)
    # INSTRUCTION rows carry their prose in general_information, not
    # in a per-practice Instructions cell — map to DESCRIPTION.
    if lib.l0 == "General Information":
        add("DESCRIPTION", lib.general_information)
    else:
        add("DESCRIPTION", lib.instructions)

    # 2026-12-04: OR_GROUP / AND_GROUP elements NOT persisted. User
    # decided (Phase 3 rework) to drop stage-aware timelines in
    # favour of collapsed-per-timing + dedup. OR/AND groups are
    # per-stage semantics that don't survive collapse; the SE
    # re-establishes alternative relations in the DRAFT edit UI if
    # they want them.
    return els


async def compose_recommendations_from_library(
    db: AsyncSession,
    *,
    client_id: str,
    crop_cosh_id: str,
    crop_name_en: str,
    problems: list[dict],
) -> dict:
    """Compose SpRecommendation rows from the user's library picks.

    `problems` shape (matches the frontend payload):
        [{
            "problem_name": "Aphid",
            "stages": [{
                "stage": "SEEDLING",
                "timings": [{
                    "timing": "0 to 5 days",
                    "practice_ids": ["<lib row id>", ...],
                }]
            }]
        }]

    Returns:
        {
            "created": [{sp_id, problem_name, timeline_count,
                         practice_count}],
            "unresolved_problems": ["name1", "name2", ...],
            "totals": {recommendations, timelines, practices},
        }
    """
    created: list[dict] = []
    unresolved: list[str] = []
    totals = {"recommendations": 0, "timelines": 0, "practices": 0}

    # Collect all library practice ids up-front so we can bulk-fetch.
    all_lib_ids: set[str] = set()
    for p in problems:
        for s in p.get("stages", []):
            for t in s.get("timings", []):
                for pid in t.get("practice_ids", []):
                    all_lib_ids.add(pid)
    if not all_lib_ids:
        return {"created": created, "unresolved_problems": unresolved, "totals": totals}

    lib_by_id: dict[str, SpecificProblemPractice] = {
        r.id: r for r in (await db.execute(
            select(SpecificProblemPractice).where(
                SpecificProblemPractice.id.in_(all_lib_ids),
            )
        )).scalars().all()
    }

    # 2026-12-04: Phase 3 pivot — RootsTalk's existing model has no
    # formal stage dimension on Timeline (confirmed with user: single
    # flat timeline list per SPRecommendation). Rather than retrofit
    # stage support, we collapse selections across stages into one
    # Timeline per (problem, timing). Within each (problem, timing)
    # bucket we dedup practices by the same signature the normaliser's
    # `duplicate_input_in_bucket` warning uses:
    #     (L2 lower, Common Name lower, Dosage Qty, Dosage Unit)
    # OR/AND groups are dropped on collapse — their "pick one of these
    # alternatives" semantics are inherently per-stage context, and
    # merging across stages invalidates them. The SE can re-establish
    # OR relations manually in the DRAFT edit UI.
    def _dedup_sig(lib: SpecificProblemPractice) -> tuple:
        return (
            (lib.l2 or "").strip().lower(),
            (lib.common_name_of_input or "").strip().lower(),
            (lib.dosage_qty or "").strip(),
            (lib.dosage_unit or "").strip().lower(),
            # L0 participates — a "General Information" row with the
            # same empty-ish substance signature as an Input row
            # (unlikely but possible) shouldn't dedup against it.
            (lib.l0 or "").strip(),
            # For General Information rows: include the prose text so
            # genuinely-different GIs don't collapse into one.
            (lib.general_information or "").strip().lower(),
        )

    for p in problems:
        problem_name = p["problem_name"]
        problem_cosh_id = await _resolve_problem_cosh_id(
            db, crop_name_en, problem_name,
        )
        if problem_cosh_id is None:
            unresolved.append(problem_name)
            continue

        sp = SPRecommendation(
            specific_problem_cosh_id=problem_cosh_id,
            client_id=client_id,
            crop_cosh_id=crop_cosh_id,
            status="DRAFT",
            version=1,
        )
        db.add(sp)
        await db.flush()  # materialise sp.id for FK references below

        # Collapse all stages into a flat {timing: [practice_ids]}
        # map for this problem, deduping by signature as we go.
        by_timing: dict[str, dict[tuple, str]] = {}
        for s in p.get("stages", []):
            for t in s.get("timings", []):
                timing = t["timing"]
                bucket = by_timing.setdefault(timing, {})
                for pid in t.get("practice_ids", []):
                    lib = lib_by_id.get(pid)
                    if lib is None:
                        continue
                    sig = _dedup_sig(lib)
                    # First-win on dedup — if an identical practice
                    # has already been added from an earlier stage,
                    # skip it. Preserves one representative row.
                    bucket.setdefault(sig, pid)

        tl_count = 0
        pr_count = 0
        for timing in by_timing:
            uniq_pids = list(by_timing[timing].values())
            if not uniq_pids:
                continue
            from_v, to_v = _parse_timing(timing)
            tl = Timeline(
                sp_recommendation_id=sp.id,
                name=timing,
                from_type="DAYS_AFTER_DETECTION",
                from_value=from_v,
                to_value=to_v,
            )
            db.add(tl)
            await db.flush()
            tl_count += 1
            for order, pid in enumerate(uniq_pids):
                lib = lib_by_id.get(pid)
                if lib is None:
                    continue
                l0 = _L0_MAP.get(lib.l0 or "", PracticeL0.INPUT)
                # Map library's label text → canonical taxonomy IDs so
                # the SP edit modal can pre-fill the L1/L2 dropdowns.
                l1_id, l2_id = _resolve_l1_l2(l0, lib.l1, lib.l2)
                practice = Practice(
                    timeline_id=tl.id,
                    l0_type=l0,
                    l1_type=l1_id,
                    l2_type=l2_id,
                    display_order=order,
                )
                db.add(practice)
                await db.flush()
                for el in _make_elements_for_practice(lib):
                    el.practice_id = practice.id
                    db.add(el)
                pr_count += 1

        created.append({
            "sp_id": sp.id,
            "problem_name": problem_name,
            "problem_cosh_id": problem_cosh_id,
            "timeline_count": tl_count,
            "practice_count": pr_count,
        })
        totals["recommendations"] += 1
        totals["timelines"] += tl_count
        totals["practices"] += pr_count

    return {
        "created": created,
        "unresolved_problems": unresolved,
        "totals": totals,
    }
