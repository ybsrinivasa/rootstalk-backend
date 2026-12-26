"""Paragraph-to-Timeline AI drafter — v2 (2026-12-26).

The big-brother of v1 (ai_draft.py, single practice). CM types a prose
description of an entire timeline window (e.g. "In the first two weeks
after sowing, apply DAP 2 kg/acre once every 2 days via fertigation.
Also spray chlorantraniliprole 0.5 ml/L if aphids appear on new shoots,
repeat after 10 days. Check for fruit borer every 3 days."). Claude
segments this into N practice intents and classifies each with
L0/L1/L2 + extracts raw strings. A second Claude call resolves the
raw strings against Cosh option lists for the practice's L2 — so "DAP"
becomes the Di-Ammonium Phosphate cosh_id, "spray" becomes the foliar-
spray cosh_id, and so on. Final output: N draft practice cards for the
CM to review, edit, and save all at once.

Design frozen in memory 2026-12-26:
    `project_paragraph_to_practice_v1_planned_2026_12_26.md`

v2.0 scope (this file):
    - Segment + classify (Call 1): L0 / L1 / L2 picked from taxonomy,
      raw strings extracted for every applicable field
    - Semantic option matching (Call 2): common_name + application_
      method + dosage_unit resolved to cosh_ids via Claude (handles
      DAP ≡ Di-Ammonium Phosphate, spray ≈ foliar spray, typos)
    - Label-claim cross-check per draft (reuses v1)
    - Brand + manufacturer returned as HINTS only (full resolution in
      v2.1 — needs a cascade: common_name → manufacturers → brands)
    - Unparsed segments returned with a reason for the CM to add
      manually (never silently dropped)

Non-goals:
    - Dual-write / rollback: the endpoint is read-only (draft generation
      only); the save loop is on the frontend using the existing per-
      pipe create endpoint
    - Multilingual: English only for v2 (same baseline as v1)
"""
from __future__ import annotations

import json
import logging
from typing import Optional

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.modules.package_library.ai_draft import (
    _lookup_label_claim,
    cross_check_label_claim,
    LabelClaimFlag,
)

logger = logging.getLogger(__name__)


# ── Schemas ───────────────────────────────────────────────────────────────────


class AiTimelineDraftRequest(BaseModel):
    description: str
    timeline_id: Optional[str] = None  # for logging; endpoint doesn't need it
    crop_cosh_id: Optional[str] = None


class DraftPractice(BaseModel):
    """One pre-filled practice candidate. Mirrors the shape of what the
    CM would normally fill in on PracticeFormModal; frontend lets her
    review + Edit + save."""
    # Taxonomy (inferred by Call 1)
    l0: str
    l1: Optional[str] = None
    l2: Optional[str] = None
    # Resolved element cosh_refs (filled by Call 2; null when ambiguous)
    common_name_cosh_id: Optional[str] = None
    application_method_cosh_id: Optional[str] = None
    dosage_unit_cosh_id: Optional[str] = None
    # Free-text / numeric fields pulled verbatim from Claude
    dosage_qty: Optional[str] = None
    frequency_days: Optional[int] = None
    instructions: Optional[str] = None
    # For NON_INPUT / INSTRUCTION L2s that have a TITLE field (e.g.
    # GENERAL_INSTRUCTIONS). Null on input practices where Common Name
    # is the practice label.
    title: Optional[str] = None
    # Hints the CM resolves manually in Edit (v2.0 doesn't resolve these)
    common_name_hint: Optional[str] = None
    application_method_hint: Optional[str] = None
    dosage_unit_hint: Optional[str] = None
    brand_hint: Optional[str] = None
    manufacturer_hint: Optional[str] = None
    # Per-draft diagnostics
    confidence_note: Optional[str] = None
    label_claim_flag: Optional[LabelClaimFlag] = None
    # The original segment of prose this draft came from (debug / UX)
    source_segment: Optional[str] = None


class UnparsedSegment(BaseModel):
    text: str
    reason: str


class AiTimelineDraftResponse(BaseModel):
    drafts: list[DraftPractice] = []
    unparsed_segments: list[UnparsedSegment] = []


# ── Call 1 — segment + classify ───────────────────────────────────────────────


def _format_taxonomy_for_prompt(taxonomy: list[dict]) -> str:
    """Render the taxonomy tree as a compact, Claude-readable list.

    Shape:
        INPUT
          PESTICIDE
            CHEMICAL_PESTICIDES
            MICROBIAL_PESTICIDES
            ...
          FERTILIZER
            CHEMICAL_FERTILIZER_FERTIGATION_PRODUCTS
            ...
        NON_INPUT
          ...

    The `id` strings are what Claude must return — NOT the human labels.
    Claude's return values are validated against `TAXONOMY_SET` below.
    """
    lines = []
    for l0 in taxonomy:
        lines.append(l0["id"])
        for l1 in l0.get("l1", []):
            lines.append(f"  {l1['id']}")
            for l2 in l1.get("l2", []):
                lines.append(f"    {l2['id']}")
    return "\n".join(lines)


def _taxonomy_set(taxonomy: list[dict]) -> set[tuple[str, Optional[str], Optional[str]]]:
    """All valid (l0, l1, l2) triples. Claude return values are matched
    against this set; anything that doesn't match drops to unparsed."""
    out: set[tuple[str, Optional[str], Optional[str]]] = set()
    for l0 in taxonomy:
        out.add((l0["id"], None, None))  # L0-only (non-input bare rows)
        for l1 in l0.get("l1", []):
            out.add((l0["id"], l1["id"], None))
            for l2 in l1.get("l2", []):
                out.add((l0["id"], l1["id"], l2["id"]))
    return out


_SEGMENT_SYSTEM_PROMPT_TEMPLATE = """You are helping a Content Manager author a set of crop-advisory practices inside a Timeline window. The user will give you a paragraph in English (sometimes imperfect grammar; farmer-vernacular terms are fine; typos acceptable).

Your job: split the paragraph into individual practice intents, and for each one return:
  - "segment_text": the substring of the user's paragraph this intent came from (approximate; for traceability only)
  - "l0", "l1", "l2": the practice taxonomy triple, picked from the list below. STRONG PREFERENCE: try hard to classify every actionable practice. Non-chemical actions have taxonomy slots too:
      * Scouting / monitoring / observation / general advice → INSTRUCTION / GENERAL / GENERAL_INSTRUCTIONS (catch-all)
      * Cultural practices (pruning, staking, thinning, earthing-up, top-dressing, nipping, etc.) → NON_INPUT / CULTURAL / CULTURAL_*
      * Irrigation (drip, sprinkler, furrow, flood, basin) → NON_INPUT / IRRIGATION / WATER_*
      * Sowing / planting (line, broadcasting, dibbling, transplanting, raised beds, etc.) → NON_INPUT / SOWING_METHOD / SOWING_*
      * Seed treatment (hot water, sun drying, soaking, etc.) → NON_INPUT / SEED_TREATMENT / SEED_TREATMENT_*
      * Weed management → NON_INPUT / WEED_MANAGEMENT / WEED_MANUAL
      * Harvesting, post-harvest handling → NON_INPUT / HARVESTING or POST_HARVEST / ...
      * Spacing, planting system → NON_INPUT / SPACING or PLANTING_SYSTEM / ...
    Use `unparsed` ONLY when the segment is genuinely non-actionable (weather commentary, pleasantries, broken text).
  - "raw": a dict of raw strings for the fields you can identify in this intent:
      - "chemical" (string): the PRIMARY INPUT IDENTIFIER for this practice — the thing that would go in the "Common Name" dropdown for its L2. Varies by L2:
          * For chemical / microbial / botanical pesticides: the active ingredient (e.g. "Imidacloprid", "Mancozeb", "Bacillus subtilis", "Neem oil")
          * For chemical fertilizers: the fertiliser salt or product name (e.g. "DAP", "Urea", "MOP", "NPK 19-19-19")
          * For insect traps: the trap type (e.g. "Blue Sticky Trap", "Yellow Sticky Trap", "Pheromone Trap", "Light Trap")
          * For biocontrol agents: the agent name (e.g. "Trichoderma viride", "Beauveria bassiana")
          * For irrigation / cultural / sowing practices: null (these L2s typically don't have a Common Name)
        Do NOT return brand names here; those go in "brand" below.
      - "brand" (string): the commercial product name if mentioned (e.g. "Confidor", "Admire")
      - "manufacturer" (string): the maker if mentioned (e.g. "Bayer", "Syngenta")
      - "dose_qty" (string): numeric dose quantity ("0.3", "2", "0.5-1", "10")
      - "dose_unit" (string): the dose unit as written ("ml/L", "g/L", "kg/acre", "ml per plant", "traps/acre", etc.)
      - "application_method" (string): the method as written ("spray", "drench", "fertigation", "broadcast", "foliar spray", "set up", etc.)
      - "frequency_days" (integer): if the practice should be repeated every N days ("every 10 days" → 10, "weekly" → 7, "fortnightly" → 14, "monthly" → 30). Also applies to monitoring / scouting practices ("check for borer every 3 days" → 3) — the GENERAL_INSTRUCTIONS L2 has a Repeat Interval field that reads from here.
      - "title" (string): a short imperative phrase naming the practice (3-6 words), suitable for display as a title. Applies mainly to NON_INPUT and INSTRUCTION L2s that have a TITLE field — e.g. "Check for fruit borer" / "Prune lateral branches" / "Apply drip irrigation" / "Hand-weed around the base". For INPUT practices (pesticides, fertilizers) the Common Name already serves as the practice label — return null for title on those. Leave null when unsure.
      - "instructions" (string): the LEFTOVER guidance from the user's intent — the parts that AREN'T already captured by the structured fields above (title, chemical, brand, manufacturer, dose_qty, dose_unit, application_method, frequency_days). Do NOT restate any of those. Capture ONLY the extra context, e.g. "in the morning only" / "cover the whole plant" / "if infestation persists" / "wear gloves" / "spread evenly" / "scout 5 plants per acre at random". If every detail is already in a structured field, return null — do not pad.

For fields you cannot identify in the intent, return null — DO NOT invent values.

If a segment of the paragraph cannot be mapped to any (l0, l1, l2) triple from the taxonomy, put it in "unparsed" with a short "reason".

The taxonomy triples you must pick from (return the ID strings exactly, case sensitive):

{taxonomy_block}

Return ONLY valid JSON of this shape:

{{
  "practices": [
    {{
      "segment_text": "...",
      "l0": "INPUT",
      "l1": "FERTILIZER",
      "l2": "CHEMICAL_FERTILIZER_FERTIGATION_PRODUCTS",
      "raw": {{
        "chemical": "DAP",
        "brand": null,
        "manufacturer": null,
        "dose_qty": "2",
        "dose_unit": "kg/acre",
        "application_method": "fertigation",
        "frequency_days": 2,
        "title": null,
        "instructions": null
      }}
    }}
  ],
  "unparsed": [
    {{"text": "...", "reason": "..."}}
  ]
}}

No markdown, no commentary.
"""


def _call_claude_segment_and_classify(
    description: str, taxonomy: list[dict],
) -> dict:
    """Synchronous Claude call for segmentation + classification.

    Returns {"practices": [...], "unparsed": [...]} or raises.
    """
    import anthropic

    client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
    taxonomy_block = _format_taxonomy_for_prompt(taxonomy)
    prompt = _SEGMENT_SYSTEM_PROMPT_TEMPLATE.format(taxonomy_block=taxonomy_block)
    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=4000,  # bigger budget — N practices with raw dicts
        system=prompt,
        messages=[{"role": "user", "content": description.strip()}],
    )
    raw = response.content[0].text.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    logger.info(
        "ai_timeline_draft_call1 in=%d out=%d stop=%s",
        response.usage.input_tokens,
        response.usage.output_tokens,
        response.stop_reason,
    )
    return json.loads(raw)


# ── Call 2 — semantic option matching ────────────────────────────────────────


async def _fetch_l2_option_lists(
    db: AsyncSession, l2: str,
) -> dict[str, list[dict]]:
    """Load Cosh option lists for the three fields we auto-resolve.

    Returns {"common_name": [...], "application_method": [...],
    "dosage_unit": [...]}. Each value is a list of {"cosh_id", "name"}.
    """
    from app.services.cosh_options_view import (
        list_common_names_for_l2,
        list_application_methods_for_l2,
        list_units_for_l2,
    )
    out: dict[str, list[dict]] = {}
    try:
        cn = await list_common_names_for_l2(db, l2)
        out["common_name"] = [{"cosh_id": x["cosh_id"], "name": x["name"]} for x in cn]
    except Exception as e:
        logger.warning("fetch common_names for L2=%s failed: %s", l2, e)
        out["common_name"] = []
    try:
        am = await list_application_methods_for_l2(db, l2)
        out["application_method"] = [{"cosh_id": x["cosh_id"], "name": x["name"]} for x in am]
    except Exception as e:
        logger.warning("fetch application_methods for L2=%s failed: %s", l2, e)
        out["application_method"] = []
    try:
        du = await list_units_for_l2(db, l2, "dosage_unit")
        out["dosage_unit"] = [{"cosh_id": x["cosh_id"], "name": x["name"]} for x in du]
    except Exception as e:
        logger.warning("fetch dosage_units for L2=%s failed: %s", l2, e)
        out["dosage_unit"] = []
    return out


_RESOLVE_SYSTEM_PROMPT = """You are helping resolve raw user-typed strings into exact option IDs from a vocabulary. For each practice item given, match the raw string for each field against the provided options list for that field, and return the matching option's `cosh_id` — or null if there's no clear semantic match.

Semantic matching: "DAP" matches "Di-Ammonium Phosphate" (synonyms). "spray" matches "Foliar Spray" (same concept). "ml/L" matches "ml/litre". "fertigation" matches "Apply Through Drip Irrigation". "Blue Sticky Trap" matches "Blue Sticky Trap" even if the Cosh entry is pluralised or has small spelling variants. Handle common typos ("chloratraniprole" → "Chlorantraniliprole"). Be CONFIDENT about synonyms you know (DAP, MOP, Urea, common Indian pesticide names, trap types, biocontrol agents). Return null ONLY when you have NO clear semantic match — do NOT guess.

Return ONLY valid JSON of this shape:

{
  "resolutions": [
    {
      "practice_index": 0,
      "common_name_cosh_id": "uuid-or-null",
      "application_method_cosh_id": "uuid-or-null",
      "dosage_unit_cosh_id": "uuid-or-null"
    }
  ]
}

No markdown, no commentary.
"""


def _call_claude_resolve_options(
    practices_with_options: list[dict],
) -> dict:
    """Synchronous Claude call for option resolution.

    `practices_with_options` is a list of dicts, each:
        {
          "practice_index": int,
          "raw": {"chemical": ..., "application_method": ..., "dose_unit": ...},
          "options": {
            "common_name": [{"cosh_id", "name"}, ...],
            "application_method": [...],
            "dosage_unit": [...]
          }
        }

    Returns {"resolutions": [...]} or raises.
    """
    import anthropic

    client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
    user_payload = json.dumps(practices_with_options, ensure_ascii=False)
    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=2000,
        system=_RESOLVE_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_payload}],
    )
    raw = response.content[0].text.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    logger.info(
        "ai_timeline_draft_call2 in=%d out=%d stop=%s",
        response.usage.input_tokens,
        response.usage.output_tokens,
        response.stop_reason,
    )
    return json.loads(raw)


# ── Orchestration ─────────────────────────────────────────────────────────────


def _frequency_days_from_raw(v) -> Optional[int]:
    """Validate frequency_days from Claude's raw output."""
    if isinstance(v, int) and 1 <= v <= 365:
        return v
    if isinstance(v, str) and v.strip().isdigit():
        n = int(v.strip())
        if 1 <= n <= 365:
            return n
    return None


def _dose_qty_from_raw(v) -> Optional[str]:
    """Accept string like '0.3', '2', '0.5-1'. Reject non-numeric."""
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    if any(c.isdigit() for c in s):
        return s
    return None


def _validate_against_taxonomy(
    l0: Optional[str], l1: Optional[str], l2: Optional[str],
    taxo_set: set,
) -> bool:
    return (l0, l1, l2) in taxo_set


async def draft_timeline_from_paragraph(
    db: AsyncSession, req: AiTimelineDraftRequest,
) -> AiTimelineDraftResponse:
    """Full v2 pipeline: Claude segment+classify → Claude resolve options
    → label-claim cross-check per draft. Any step can degrade; the
    response is always an AiTimelineDraftResponse (possibly empty)."""
    if not settings.anthropic_api_key:
        logger.warning("ai_timeline_draft called but ANTHROPIC_API_KEY not set")
        return AiTimelineDraftResponse()

    from app.services.practice_taxonomy import get_practice_taxonomy
    taxonomy = get_practice_taxonomy()
    taxo_set = _taxonomy_set(taxonomy)

    # ── Call 1 ──
    try:
        call1 = _call_claude_segment_and_classify(req.description, taxonomy)
    except Exception as e:
        logger.error("ai_timeline_draft call1 failed: %s", e)
        raise  # endpoint maps to 503

    raw_practices = call1.get("practices") or []
    unparsed_raw = call1.get("unparsed") or []

    unparsed: list[UnparsedSegment] = []
    for u in unparsed_raw:
        if isinstance(u, dict) and u.get("text"):
            unparsed.append(UnparsedSegment(
                text=str(u["text"]),
                reason=str(u.get("reason") or "unclassified"),
            ))

    # Validate each returned practice's taxonomy triple. Invalid triples
    # drop to unparsed — never silently accepted.
    valid_practices: list[dict] = []
    for p in raw_practices:
        if not isinstance(p, dict):
            continue
        l0 = p.get("l0")
        l1 = p.get("l1")
        l2 = p.get("l2")
        seg = p.get("segment_text") or ""
        if not l0:
            unparsed.append(UnparsedSegment(text=seg, reason="missing L0"))
            continue
        # The create endpoint REQUIRES l1 + l2 (schemas.PracticeCreateIn).
        # Partial classifications (L0-only, L0+L1) can't be saved even
        # after the CM reviews — drop to unparsed with a clear reason.
        if not l1 or not l2:
            unparsed.append(UnparsedSegment(
                text=seg,
                reason=f"incomplete taxonomy (need L0/L1/L2 — got {l0}/{l1 or '-'}/{l2 or '-'})",
            ))
            continue
        if not _validate_against_taxonomy(l0, l1, l2, taxo_set):
            unparsed.append(UnparsedSegment(
                text=seg,
                reason=f"invalid taxonomy triple: {l0}/{l1}/{l2}",
            ))
            continue
        valid_practices.append(p)

    # ── Call 2 (only for practices with an L2 that has element fields) ──
    # Group by L2 so we fetch option lists once per L2.
    # Build payload for Claude.
    resolve_payload: list[dict] = []
    options_by_index: dict[int, dict] = {}
    for idx, p in enumerate(valid_practices):
        l2 = p.get("l2")
        if not l2:
            continue
        raw = p.get("raw") or {}
        chem = raw.get("chemical")
        method = raw.get("application_method")
        unit = raw.get("dose_unit")
        if not (chem or method or unit):
            # Nothing to resolve for this practice
            continue
        try:
            opts = await _fetch_l2_option_lists(db, l2)
        except Exception as e:
            logger.warning("fetch options for L2=%s failed: %s", l2, e)
            continue
        options_by_index[idx] = opts
        resolve_payload.append({
            "practice_index": idx,
            "raw": {
                "chemical": chem,
                "application_method": method,
                "dose_unit": unit,
            },
            "options": {
                "common_name": opts["common_name"],
                "application_method": opts["application_method"],
                "dosage_unit": opts["dosage_unit"],
            },
        })

    resolutions_by_index: dict[int, dict] = {}
    if resolve_payload:
        try:
            call2 = _call_claude_resolve_options(resolve_payload)
            for res in call2.get("resolutions") or []:
                idx = res.get("practice_index")
                if isinstance(idx, int):
                    resolutions_by_index[idx] = res
        except Exception as e:
            # Call 2 failure is non-fatal — drafts come back without
            # resolved cosh_ids; CM resolves manually in Edit.
            logger.warning("ai_timeline_draft call2 failed (non-fatal): %s", e)

    # ── Assemble drafts ──
    drafts: list[DraftPractice] = []
    for idx, p in enumerate(valid_practices):
        raw = p.get("raw") or {}
        chem = raw.get("chemical")
        method = raw.get("application_method")
        unit = raw.get("dose_unit")
        brand = raw.get("brand")
        manufacturer = raw.get("manufacturer")
        res = resolutions_by_index.get(idx, {})
        common_name_cosh_id = res.get("common_name_cosh_id") if isinstance(res, dict) else None
        application_method_cosh_id = res.get("application_method_cosh_id") if isinstance(res, dict) else None
        dosage_unit_cosh_id = res.get("dosage_unit_cosh_id") if isinstance(res, dict) else None

        # Hints: raw string shown to CM only when we did NOT resolve
        # (ambiguous or not-in-vocabulary). Resolved cosh_ref removes
        # the hint since the dropdown will be auto-selected.
        common_name_hint = chem if (chem and not common_name_cosh_id) else None
        application_method_hint = method if (method and not application_method_cosh_id) else None
        dosage_unit_hint = unit if (unit and not dosage_unit_cosh_id) else None

        dose_qty = _dose_qty_from_raw(raw.get("dose_qty"))
        freq = _frequency_days_from_raw(raw.get("frequency_days"))
        instructions = raw.get("instructions")
        if isinstance(instructions, str):
            instructions = instructions.strip() or None
        else:
            instructions = None
        title_raw = raw.get("title")
        title = title_raw.strip() if isinstance(title_raw, str) and title_raw.strip() else None

        draft = DraftPractice(
            l0=p["l0"],
            l1=p.get("l1"),
            l2=p.get("l2"),
            common_name_cosh_id=common_name_cosh_id,
            application_method_cosh_id=application_method_cosh_id,
            dosage_unit_cosh_id=dosage_unit_cosh_id,
            dosage_qty=dose_qty,
            frequency_days=freq,
            instructions=instructions,
            title=title,
            common_name_hint=common_name_hint,
            application_method_hint=application_method_hint,
            dosage_unit_hint=dosage_unit_hint,
            brand_hint=brand if isinstance(brand, str) and brand.strip() else None,
            manufacturer_hint=manufacturer if isinstance(manufacturer, str) and manufacturer.strip() else None,
            source_segment=p.get("segment_text"),
        )

        # Label-claim cross-check — needs crop context + resolved
        # chemical name (not cosh_id, since v1's lookup matches by
        # common_name_of_input text). Use the raw chemical string.
        if req.crop_cosh_id and chem and (dose_qty or unit):
            try:
                row = await _lookup_label_claim(
                    db, crop_cosh_id=req.crop_cosh_id, chemical_name=chem,
                )
                draft.label_claim_flag = cross_check_label_claim(
                    dose_qty, unit, row,
                )
            except Exception as e:
                logger.warning("label-claim check draft idx=%d failed: %s", idx, e)

        drafts.append(draft)

    return AiTimelineDraftResponse(drafts=drafts, unparsed_segments=unparsed)
