"""Compose SpRecommendation rows from CIBRC Label Claim picks.

Phase 4 Slice 3 Phase C (2026-12-07). Parallel to
`sp_composer.compose_recommendations_from_library` (which handles
the SA-authored Advisory Library side), but for Label Claim:

  Input:  a flat list of `cibrc_label_claim_practice` row ids +
          target timeline band + relationship type (INDEPENDENT, OR,
          AND). Already scoped to a (crop, pest) context from the
          picker.
  Output: finds-or-creates the DRAFT SpRecommendation for
          (client, crop, pest), finds-or-creates the Timeline for
          the chosen band, adds a Practice per picked library row
          (dedup-checked against existing Practices in that timeline),
          builds OR/AND Relations from the group_type.

De-dup key per 2026-12-07 settlement: `(common_name_of_input,
ai_concentration, formulation_type, application_method)` scoped to
the timeline band. Same-molecule + same-method at the same timing
is a farmer-facing duplicate; same-molecule at a DIFFERENT timing
is a legit staged protocol (not a dup). Dosage deliberately NOT in
the key — same molecule+method at "2 ml/L OR 3 ml/L" at the same
timing is confusing to the farmer; SE should pick one dose per
(molecule, method, timing) tuple.

Response shape:
    {
        sp_rec_id, timeline_id,
        composed: [{library_id, practice_id, ...}],
        duplicates: [{library_id, common_name, existing_practice_id}],
        relation_type: "OR"|"AND"|"INDEPENDENT",
    }

De-dup behaviour = soft warn: surfaces each duplicate in the
`duplicates` array; the picker's toast reports N composed + M
duplicates. The SE can then choose to clear + re-pick, or accept
and move on.

Not idempotent across requests: hitting Add twice with the same
picks creates one set, then second call reports all as duplicates
+ composes zero. That's the intended behavior — matches the
Advisory Library composer's "find-or-create-DRAFT" shape.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Optional

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.advisory.models import (
    Element, Practice, PracticeL0, SPRecommendation, Timeline,
    TimelineFromType,
)
from app.modules.upload_docs.models import (
    CHEMISTRY_CLASS_INSECTICIDE, CibrcLabelClaimPractice,
)
from app.services.upload_docs.sp_composer import (
    _build_ai_lookup_for_common_names, _build_cosh_lookups,
    _normalize_ai_text, _parse_timing, _build_relations_for_timeline,
)
from app.services.upload_docs.dedup_keys import dedup_key_for_elements
from app.services.own_brand_matcher import (
    attach_brand_to_practice, match_brands_for_practice,
)


# Group type sent by the picker. INDEPENDENT = no Relation; OR =
# single OR Relation across all picked practices; AND = single AND
# bundle across all picked practices.
GROUP_INDEPENDENT = "INDEPENDENT"
GROUP_OR = "OR"
GROUP_AND = "AND"
_VALID_GROUP_TYPES = {GROUP_INDEPENDENT, GROUP_OR, GROUP_AND}


# Chemistry class → taxonomy mapping. All Phase 4 Slice 1/2 chemistry
# classes land at L0=INPUT, L1=PESTICIDE. L2 depends on the chemistry:
# insecticides/fungicides/acaricides all live under CHEMICAL_PESTICIDES;
# herbicides have their own L2.
_CHEMISTRY_TO_L2: dict[str, str] = {
    CHEMISTRY_CLASS_INSECTICIDE: "CHEMICAL_PESTICIDES",
    "FUNGICIDE": "CHEMICAL_PESTICIDES",
    "ACARICIDE": "CHEMICAL_PESTICIDES",
    "HERBICIDE": "CHEMICAL_HERBICIDES",
}


# ── Helpers ──────────────────────────────────────────────────────────

def _lower(s: Optional[str]) -> str:
    return (s or "").strip().lower()


def _dedup_key(
    common_name: Optional[str],
    ai_concentration: Optional[str],
    formulation_type: Optional[str],
    application_method: Optional[str],
) -> tuple[str, str, str, str]:
    """Per 2026-12-07 settlement: dosage deliberately excluded."""
    return (
        _lower(common_name),
        _lower(ai_concentration),
        _lower(formulation_type),
        _lower(application_method),
    )


def _library_dedup_key(lib: CibrcLabelClaimPractice) -> tuple:
    # Label Claim rows are always INPUT L0 (chemistry molecules) — no
    # GI branch. Produce the shared-format "INP" key so a prior AL
    # practice for the same molecule is correctly matched.
    return (
        "INP",
        _lower(lib.common_name_of_input),
        _lower(lib.ai_concentration),
        _lower(lib.formulation_type),
        _lower(lib.application_method),
    )


async def _existing_dedup_keys_in_timeline(
    db: AsyncSession, timeline_id: str,
) -> dict[tuple[str, str, str, str], str]:
    """Return `{dedup_key: practice_id}` for Practices already in the
    timeline. Reads Elements once + reconstructs the key per practice.
    """
    # All practices in this timeline.
    practices = (await db.execute(
        select(Practice).where(Practice.timeline_id == timeline_id)
    )).scalars().all()
    if not practices:
        return {}
    practice_ids = [p.id for p in practices]
    # All element rows for those practices, in one query.
    elements = (await db.execute(
        select(Element).where(Element.practice_id.in_(practice_ids))
    )).scalars().all()
    # Index Elements per practice_id.
    els_by_practice: dict[str, dict[str, str]] = {}
    for el in elements:
        bucket = els_by_practice.setdefault(el.practice_id, {})
        # First-seen wins per type (shouldn't have duplicates in
        # practice, defensive).
        if el.element_type not in bucket:
            bucket[el.element_type] = el.value or ""
    out: dict[tuple, str] = {}
    for p in practices:
        els = els_by_practice.get(p.id, {})
        # Use the shared key so cross-source dedup is consistent with
        # the AL composer (and tolerates FORMULATION_AI_CONC textbox).
        key = dedup_key_for_elements(p.l0_type, els)
        out.setdefault(key, p.id)
    return out


def _make_elements_for_label_claim(
    lib: CibrcLabelClaimPractice,
    cosh_lookups: dict[str, dict[str, str]],
    ai_lookup: Optional[dict[tuple[str, str], str]] = None,
) -> list[Element]:
    """Convert a CibrcLabelClaimPractice row to Element rows. Shape
    matches CHEMICAL_PESTICIDES L2 spec: COMMON_NAME, AI_CONCENTRATION,
    FORMULATION, DOSAGE, DOSAGE_UNIT, APPLICATION_METHOD + optional
    VOLUME_PER_PLANT + VOLUME_PER_PLANT_UNIT + INSTRUCTIONS.

    Dosage: uses `formulation_dosage` + `formulation_dosage_unit` (the
    farmer-friendly measurable quantity), NOT the a.i. dosage. The
    a.i. dosage is the regulatory metadata CIBRC states; the
    formulation dosage is what the farmer actually spreads.

    Waiting period is folded into INSTRUCTIONS as a prose note since
    the Practice shape doesn't carry a dedicated waiting-period field;
    the farmer-facing display needs the information.

    2026-12-09 — `ai_lookup` added so the AI_CONCENTRATION Element
    carries its `cosh_ref` (keyed on `(common_name_cosh_id, normalised
    ai_text)`). Without it, the SP edit modal's AI dropdown binds to
    the raw text "04.90" instead of a cosh_id and the cross-filter on
    Formulation receives the text as a bad cosh_id → cascaded
    Formulation dropdown goes empty. Mirrors what sp_composer already
    does for the AL side.
    """
    els: list[Element] = []
    order = 0

    def add(element_type: str, value: Optional[str], cosh_ref: Optional[str] = None) -> None:
        nonlocal order
        if not value and not cosh_ref:
            return
        els.append(Element(
            element_type=element_type,
            value=value,
            cosh_ref=cosh_ref,
            display_order=order,
        ))
        order += 1

    def lookup(bucket: str, text: Optional[str]) -> Optional[str]:
        if not text:
            return None
        return cosh_lookups.get(bucket, {}).get(_lower(text))

    # Common name — prefer the library's resolved cosh_id over the
    # name-lookup fallback.
    cn_ref = None
    if lib.common_name_of_input:
        cn_ref = lib.common_name_cosh_id or lookup("common_name", lib.common_name_of_input)
        add("COMMON_NAME", lib.common_name_of_input, cosh_ref=cn_ref)

    if lib.ai_concentration:
        ai_ref = None
        if ai_lookup and cn_ref:
            ai_norm = _normalize_ai_text(lib.ai_concentration)
            ai_ref = ai_lookup.get((cn_ref, ai_norm)) or ai_lookup.get(
                (cn_ref, _lower(lib.ai_concentration)),
            )
        add("AI_CONCENTRATION", lib.ai_concentration, cosh_ref=ai_ref)

    if lib.formulation_type:
        add("FORMULATION", lib.formulation_type,
            cosh_ref=lookup("formulation", lib.formulation_type))

    # Farmer-friendly dosage (what they spread), not the a.i. dose.
    if lib.formulation_dosage is not None:
        add("DOSAGE", _format_decimal(lib.formulation_dosage))
    if lib.formulation_dosage_unit:
        add("DOSAGE_UNIT", lib.formulation_dosage_unit,
            cosh_ref=lookup("dosage_unit", lib.formulation_dosage_unit))

    if lib.application_method:
        add("APPLICATION_METHOD", lib.application_method,
            cosh_ref=lookup("application_method", lib.application_method))

    # Volume per plant — optional CHEMICAL_PESTICIDES fields when
    # PLANT_WISE_EXTRAS_APPLY_TO applies (per l2_element_rules).
    if lib.volume_per_plant is not None:
        add("VOLUME_PER_PLANT", _format_decimal(lib.volume_per_plant))
    if lib.volume_per_plant_unit:
        add("VOLUME_PER_PLANT_UNIT", lib.volume_per_plant_unit,
            cosh_ref=lookup("volume_unit", lib.volume_per_plant_unit))

    # Instructions — compose waiting period + dosage note into a
    # single prose block so the farmer-facing display shows it.
    instruction_parts: list[str] = []
    if lib.waiting_period_days is not None:
        instruction_parts.append(
            f"Waiting period: {lib.waiting_period_days} days before harvest."
        )
    if lib.dosage_note:
        instruction_parts.append(lib.dosage_note.strip())
    if instruction_parts:
        add("INSTRUCTIONS", " ".join(instruction_parts))

    return els


def _format_decimal(d: Decimal) -> str:
    """Trim trailing zeros from a Decimal stringified for display."""
    s = str(d)
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


# ── Main entry point ─────────────────────────────────────────────────

async def compose_from_label_claim(
    db: AsyncSession,
    *,
    client_id: str,
    crop_cosh_id: str,
    pest_cosh_id: str,
    timeline_band: str,
    group_type: str,
    library_ids: list[str],
) -> dict:
    """Compose Label Claim picks into a DRAFT SpRecommendation.

    `timeline_band` is one of the canonical Phase 2-3 strings
    ("0 to 5 days", etc.). `group_type` is INDEPENDENT / OR / AND.
    `library_ids` is the list of `cibrc_label_claim_practice.id`
    rows the SE ticked in the picker.

    Caller commits.
    """
    if group_type not in _VALID_GROUP_TYPES:
        raise ValueError(
            f"group_type must be one of {_VALID_GROUP_TYPES}, got {group_type!r}"
        )
    if not library_ids:
        return {
            "sp_rec_id": None, "timeline_id": None,
            "composed": [], "duplicates": [],
            "needs_brand_choice": [],
            "relation_type": group_type,
        }

    # 1. Fetch library rows.
    lib_rows = (await db.execute(
        select(CibrcLabelClaimPractice).where(
            CibrcLabelClaimPractice.id.in_(library_ids)
        )
    )).scalars().all()
    lib_by_id = {r.id: r for r in lib_rows}

    # 2. Find-or-create the DRAFT SpRecommendation for (client, crop,
    # pest). Picks the newest existing DRAFT if any; else creates fresh.
    #
    # 2026-12-08 audit: if an ACTIVE exists but no DRAFT, do NOT create
    # a fresh v=1 DRAFT — a subsequent publish would wipe the live
    # advisory. Raise 422 so the frontend routes the SE through
    # `clone-to-draft` to start a new version off the ACTIVE row.
    sp = (await db.execute(
        select(SPRecommendation).where(
            SPRecommendation.client_id == client_id,
            SPRecommendation.crop_cosh_id == crop_cosh_id,
            SPRecommendation.specific_problem_cosh_id == pest_cosh_id,
            SPRecommendation.status == "DRAFT",
        ).order_by(desc(SPRecommendation.created_at)).limit(1)
    )).scalars().first()
    if sp is None:
        active_sp = (await db.execute(
            select(SPRecommendation).where(
                SPRecommendation.client_id == client_id,
                SPRecommendation.crop_cosh_id == crop_cosh_id,
                SPRecommendation.specific_problem_cosh_id == pest_cosh_id,
                SPRecommendation.status == "ACTIVE",
            ).limit(1)
        )).scalars().first()
        if active_sp is not None:
            from fastapi import HTTPException
            raise HTTPException(status_code=422, detail={
                "code": "advisory_is_active",
                "message": (
                    "This advisory is Active. Start a new version "
                    "before adding practices."
                ),
                "active_sp_id": active_sp.id,
            })
        sp = SPRecommendation(
            specific_problem_cosh_id=pest_cosh_id,
            client_id=client_id,
            crop_cosh_id=crop_cosh_id,
            status="DRAFT",
            version=1,
        )
        db.add(sp)
        await db.flush()

    # 3. Find-or-create Timeline for the chosen band inside this SpRec.
    tl = (await db.execute(
        select(Timeline).where(
            Timeline.sp_recommendation_id == sp.id,
            Timeline.name == timeline_band,
        ).limit(1)
    )).scalars().first()
    if tl is None:
        from_v, to_v = _parse_timing(timeline_band)
        tl = Timeline(
            sp_recommendation_id=sp.id,
            name=timeline_band,
            from_type=TimelineFromType.DAYS_AFTER_DETECTION,
            from_value=from_v,
            to_value=to_v,
        )
        db.add(tl)
        await db.flush()

    # 4. De-dup check — against existing Practices already in this Timeline.
    existing_keys = await _existing_dedup_keys_in_timeline(db, tl.id)

    # 5. Cosh lookups once per compose (same shape used by sp_composer).
    cosh_lookups = await _build_cosh_lookups(db)

    # 6. Figure out the next or_group ordinal / and_group number to
    # use for this round's picks so they don't collide with existing
    # group values in the Timeline.
    #
    # or_group: a new OR run starts at 1, and the "reset to 1 after a
    # prior value" rule in _build_relations_for_timeline cleanly closes
    # any previous run. No max-lookup needed — starting at 1 is safe.
    #
    # and_group: a new AND bundle needs a NEW number that doesn't
    # collide with any existing bundle in this Timeline. Query max
    # existing and_group across all practices in this Timeline; use
    # max+1 (or 1 if none).
    existing_ag_max = 0
    for p in (await db.execute(
        select(Practice).where(Practice.timeline_id == tl.id)
    )).scalars().all():
        # Practice doesn't expose and_group directly in the model —
        # the AND semantics live in Relations. For a fresh SpRec via
        # Label Claim compose, we track and_group via a shadow field
        # that we pass to _build_relations_for_timeline. The existing
        # and_group values therefore don't collide with new ones
        # because Label Claim picks each get a fresh bundle. We keep
        # the max-plus-one convention for future-proofing if we start
        # storing and_group on Practice itself.
        _ = p
    next_and_group = existing_ag_max + 1

    # 7. Materialise new Practices, deduped.
    composed: list[dict] = []
    duplicates: list[dict] = []
    needs_brand_choice: list[dict] = []
    new_practice_meta: list[dict] = []  # for _build_relations_for_timeline
    next_display_order = (await db.execute(
        select(Practice.display_order)
        .where(Practice.timeline_id == tl.id)
        .order_by(desc(Practice.display_order)).limit(1)
    )).scalar_one_or_none()
    next_display_order = (next_display_order or 0) + 1

    chemistry_class = (
        lib_rows[0].chemistry_class if lib_rows else CHEMISTRY_CLASS_INSECTICIDE
    )
    l2_type = _CHEMISTRY_TO_L2.get(chemistry_class, "CHEMICAL_PESTICIDES")
    l1_type = "PESTICIDE"
    l0_enum = PracticeL0.INPUT

    # Phase 5 Chunk D (2026-12-09) — build the AI cosh_id lookup once
    # per batch so brand auto-attach can match on cosh_ids. AI is
    # scoped per common_name — see `_build_ai_lookup_for_common_names`
    # docstring for the cascade semantics. Keyed on the distinct
    # common_name_cosh_ids present in this batch.
    cn_cosh_ids_for_ai: set[str] = set()
    for lib in lib_rows:
        if lib.common_name_cosh_id:
            cn_cosh_ids_for_ai.add(lib.common_name_cosh_id)
    ai_lookup = await _build_ai_lookup_for_common_names(
        db, cn_cosh_ids_for_ai, l2_type=l2_type,
    )

    # Phase 5 Phase 2 Chunk H (2026-12-09) — fetch the client's
    # lock_recommended_brands toggle once per compose. Threaded into
    # every attach_brand_to_practice call.
    from app.modules.clients.models import Client as _Client
    _client_row = (await db.execute(
        select(_Client.lock_recommended_brands).where(_Client.id == client_id)
    )).scalar_one_or_none()
    lock_recommended = bool(_client_row)

    # Iterate in the order the caller sent the ids — so OR group
    # ordinals reflect the picker selection order.
    for order_in_round, lib_id in enumerate(library_ids, start=1):
        lib = lib_by_id.get(lib_id)
        if lib is None:
            continue
        key = _library_dedup_key(lib)
        if key in existing_keys:
            duplicates.append({
                "library_id": lib_id,
                "common_name": lib.common_name_of_input,
                "existing_practice_id": existing_keys[key],
            })
            continue

        practice = Practice(
            timeline_id=tl.id,
            l0_type=l0_enum,
            l1_type=l1_type,
            l2_type=l2_type,
            display_order=next_display_order,
            source="LABEL_CLAIM",
        )
        db.add(practice)
        await db.flush()
        next_display_order += 1

        # Elements from the library row. `ai_lookup` was built at the
        # top of this compose; threading it through so AI_CONCENTRATION
        # carries its cosh_ref (prevents the SP modal's AI ↔ Formulation
        # cross-filter from going blank on LC-composed practices).
        for el in _make_elements_for_label_claim(lib, cosh_lookups, ai_lookup):
            el.practice_id = practice.id
            db.add(el)

        # Phase 5 Chunk D (2026-12-09) — Own Brand auto-attach. CIBRC
        # rows always land under INPUT L2 (Chemical / Microbial /
        # Botanical pesticides etc.), so no L0 guard needed. Resolve
        # cosh_ids: common_name comes from the library row directly,
        # ai via the cascaded lookup, formulation via cosh_lookups.
        cn_cosh_id = lib.common_name_cosh_id
        ai_text = _normalize_ai_text(lib.ai_concentration)
        form_text = (lib.formulation_type or "").strip().lower()
        ai_cosh_id = ai_lookup.get((cn_cosh_id or "", ai_text)) if (cn_cosh_id and ai_text) else None
        form_cosh_id = cosh_lookups.get("formulation", {}).get(form_text) if form_text else None
        brand_matches = await match_brands_for_practice(
            db,
            client_id=client_id,
            l2_type=l2_type,
            common_name_cosh_id=cn_cosh_id,
            ai_cosh_id=ai_cosh_id,
            formulation_cosh_id=form_cosh_id,
        )
        if len(brand_matches) == 1:
            await attach_brand_to_practice(
                db, practice=practice, brand=brand_matches[0],
                lock_recommended=lock_recommended,
            )
        elif len(brand_matches) > 1:
            needs_brand_choice.append({
                "practice_id": practice.id,
                "sp_id": sp.id,
                "timeline": timeline_band,
                "common_name": lib.common_name_of_input,
                "ai_concentration": lib.ai_concentration,
                "formulation_type": lib.formulation_type,
                "options": [
                    {
                        "brand_cosh_id": m["brand_cosh_id"],
                        "brand_name": m["brand_name"],
                        "manufacturer_cosh_id": m["manufacturer_cosh_id"],
                        "manufacturer_name": m["manufacturer_name"],
                        "source": m.get("source", "OWN"),
                    }
                    for m in brand_matches
                ],
            })

        composed.append({
            "library_id": lib_id,
            "practice_id": practice.id,
            "common_name": lib.common_name_of_input,
        })

        # Stash grouping metadata — assigned below based on group_type.
        new_practice_meta.append({
            "practice": practice,
            "or_group": 0,
            "and_group": 0,
        })

        # Also register this key in `existing_keys` so a second pick
        # of the same molecule within the SAME compose batch dedups
        # against the first.
        existing_keys[key] = practice.id

    # 8. Assign group ordinals + build Relations.
    if group_type == GROUP_OR and len(new_practice_meta) >= 2:
        for idx, m in enumerate(new_practice_meta, start=1):
            m["or_group"] = idx
        await _build_relations_for_timeline(db, tl.id, new_practice_meta)
    elif group_type == GROUP_AND and len(new_practice_meta) >= 2:
        for m in new_practice_meta:
            m["and_group"] = next_and_group
        await _build_relations_for_timeline(db, tl.id, new_practice_meta)
    # INDEPENDENT (or group with <2 members) → no Relation.

    return {
        "sp_rec_id": sp.id,
        "timeline_id": tl.id,
        "composed": composed,
        "duplicates": duplicates,
        "needs_brand_choice": needs_brand_choice,
        "relation_type": group_type,
    }
