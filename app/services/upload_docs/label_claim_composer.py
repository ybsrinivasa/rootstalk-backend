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

