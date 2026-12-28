"""Paragraph-to-Timeline AI drafter — v2.5 (2026-12-27).

Per-L2 dynamic element extraction. CM types a prose description of a
timeline window; Claude segments it into N practice intents, picks
L0/L1/L2 from the full taxonomy, and extracts fields matching the
chosen L2's actual element spec (not a one-size-fits-all pesticide
shape). Then a second Claude call resolves cosh-dropdown strings (e.g.
"DAP" → Di-Ammonium Phosphate cosh_id, "spray" → Foliar Spray cosh_id,
"50 °C" → Celsius cosh_id) by matching against the L2's live Cosh
option lists.

The design shift from v2.0: previously the response schema had a flat
set of fields (common_name_cosh_id, application_method_cosh_id,
dosage_qty, …) which only mapped cleanly onto ~20 of the 70 L2s (input
pesticides, fertilizers, ITKS, general instructions). The other 50
patterns — SPACING, SEED_TREATMENT, SOWING_*, PLANTING_SYSTEM,
IRRIGATION, CULTURAL, POST_HARVEST, HARVESTING, MEDIA — have different
element shapes (TEMPERATURE / TIME / DISTANCE / DEPTH_OF_SOWING /
IRRIGATION_DURATION / NUMBER_OF_PLANTS / BED_WIDTH / PIT_LENGTH, etc.)
that the v2.0 schema couldn't carry. v2.5 replaces the flat schema with
a per-practice `elements` dict keyed by actual element field names, so
whatever Claude extracts for the picked L2 flows through to the Edit
modal / Save-all loop without translation.

Design doc: `~/Downloads/ai-timeline-draft-v2.5-design-2026-12-27.md`

Scope frozen 2026-12-27 after YB walked the complete taxonomy (26
element patterns, 70 L2s). Three deferred follow-ups noted at the end:
    - brand-first inputs → backfill COMMON_NAME via upward cascade walk
    - AND/OR relations + Conditional Questions from paragraphs
    - media patterns (cosmetic coverage)
"""
from __future__ import annotations

import json
import logging
from typing import Optional

from pydantic import BaseModel
import re
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.modules.package_library.ai_draft import (
    _lookup_label_claim,
    cross_check_label_claim,
    LabelClaimFlag,
)
from app.services.l2_element_rules import (
    L2_ELEMENT_RULES,
    PLANT_WISE_EXTRA_FIELDS,
    PLANT_WISE_EXTRAS_APPLY_TO,
    applies_plant_wise_extras,
    get_l2_spec,
)
from app.services.practice_taxonomy import get_practice_taxonomy

logger = logging.getLogger(__name__)


# ── Schemas ───────────────────────────────────────────────────────────────────


class AiTimelineDraftRequest(BaseModel):
    description: str
    timeline_id: Optional[str] = None
    crop_cosh_id: Optional[str] = None
    # 2026-12-27 v2.5 — gates the plant-wise VOLUME_PER_PLANT +
    # VOLUME_PER_PLANT_UNIT extras on the 11 input L2s that opt in
    # (see PLANT_WISE_EXTRAS_APPLY_TO). Frontend passes the Package's
    # crop measure. null / AREA_WISE → extras omitted.
    crop_measure: Optional[str] = None


class ElementValue(BaseModel):
    """One element slot on a drafted practice. Exactly one of
    (cosh_ref, value) is populated for resolved fields; `hint` holds
    the raw string when resolution failed so the frontend can surface
    it as a dropdown suggestion. All-None means Claude found nothing
    for this field in the segment."""
    cosh_ref: Optional[str] = None
    value: Optional[str] = None
    raw: Optional[str] = None
    hint: Optional[str] = None


class DraftPractice(BaseModel):
    l0: str
    l1: str
    l2: str
    # Dict keyed by the exact element field names from the L2's spec
    # (COMMON_NAME, DOSAGE, FORMULATION, TEMPERATURE, DEPTH_OF_SOWING,
    # BED_WIDTH, REPEAT_INTERVAL, …). Only populated keys appear;
    # omitted keys mean Claude didn't find anything for that field.
    elements: dict[str, ElementValue] = {}
    label_claim_flag: Optional[LabelClaimFlag] = None
    confidence_note: Optional[str] = None
    source_segment: Optional[str] = None


class UnparsedSegment(BaseModel):
    text: str
    reason: str


class SkippedDuplicate(BaseModel):
    """A paragraph intent that Claude flagged as already present on the
    timeline. Prevents the CM from accidentally double-drafting a
    practice that's already saved (common when re-drafting a modified
    paragraph that still mentions some unchanged items)."""
    text: str
    existing_summary: str  # human-readable summary of the matched practice
    reason: str


# ── v3 (2026-12-27) — Relations + Conditional Questions from paragraphs ──
#
# One paragraph can imply groupings between practices ("spray A OR
# spray B", "apply A AND dust B") and conditional branches ("if aphids,
# spray A; otherwise inspect"). v3 draws these alongside the practice
# drafts in the same Claude call; frontend Save-all does 4 waves
# (practices → relations → CQs → CQ bindings) to persist them.
#
# Scope limits (v3.0):
#   - Pure AND and pure OR only; mixed AND-OR shapes deferred to v3.1
#   - Each CQ has AT MOST one YES binding + one NO binding (matches
#     backend's PracticeConditional / RelationConditional UniqueConstraint
#     on practice_id / relation_id)
#   - BOTH answer type not emitted by v3


class DraftRelation(BaseModel):
    """A proposed AND/OR grouping of drafted practices.
    `practice_indices` are 0-based into `AiTimelineDraftResponse.drafts`
    (post-validation ordering). Resolved to real practice_ids during
    the frontend's Save-all wave 2."""
    relation_type: str  # "AND" | "OR" ; IF is handled via CQ bindings
    practice_indices: list[int]
    expression: Optional[str] = None  # CM-visible display string


class DraftCQBinding(BaseModel):
    """One side (YES or NO) of a Conditional Question, pointing at
    either a single drafted practice OR a drafted relation."""
    target: str  # "practice" | "relation"
    index: int   # draft practice index (if target=practice) OR relation index (if target=relation)
    answer: str  # "YES" | "NO"


class DraftConditionalQuestion(BaseModel):
    question_text: str
    bindings: list[DraftCQBinding] = []


class UnparsedStructure(BaseModel):
    """A relation or CQ whose references couldn't be resolved against
    the surviving `drafts` list (invalid index, points to a dropped
    practice, etc.). Surfaced so CM understands why Claude's structural
    proposal didn't come through."""
    kind: str      # "relation" | "conditional_question"
    detail: str    # short description of what Claude proposed
    reason: str


class AiTimelineDraftResponse(BaseModel):
    drafts: list[DraftPractice] = []
    unparsed_segments: list[UnparsedSegment] = []
    skipped_duplicates: list[SkippedDuplicate] = []
    relations: list[DraftRelation] = []
    conditional_questions: list[DraftConditionalQuestion] = []
    unparsed_structures: list[UnparsedStructure] = []


# ── Per-L2 spec compiler ──────────────────────────────────────────────────────


# Short human-friendly tag for each source type — tells Claude what
# kind of value to extract (text / number / cosh dropdown / cosh
# cascade / upload). Cascade fields and upload fields are typically
# NOT extracted directly from the paragraph (cascade needs parent
# field resolved first; uploads are manual) — Claude should leave
# those as null for the CM to fill in Edit.
_SOURCE_TAG = {
    "text_box":          "text",
    "text_area":         "text (long)",
    "number_2dec":       "number",
    "number_4dec":       "number",
    "auto_calculated":   "auto",
    "hyperlink":         "url (manual)",
    "media_image":       "image upload (manual)",
    "media_audio":       "audio upload (manual)",
    "media_video":       "video upload (manual)",
}


def _source_tag(source: str) -> str:
    """One-line tag describing the element source for Claude."""
    if source in _SOURCE_TAG:
        return _SOURCE_TAG[source]
    if source.startswith("cosh_core:"):
        slug = source.split(":", 1)[1]
        return f"cosh dropdown ({slug})"
    if source.startswith("cosh_cascade:"):
        slug = source.split(":", 1)[1]
        return (
            f"cosh cascade ({slug}) — extract the raw string the user wrote "
            "(e.g. 'WP', '50%', 'Confidor'); dropdown-resolution happens in Edit"
        )
    return source


def _l1_for_l2(l2_id: str, taxonomy: list[dict]) -> tuple[Optional[str], Optional[str]]:
    """Return (L0, L1) that contain this L2. None if not found."""
    for l0 in taxonomy:
        for l1 in l0.get("l1", []):
            for l2 in l1.get("l2", []):
                if l2["id"] == l2_id:
                    return l0["id"], l1["id"]
    return None, None


def _compile_l2_spec_block(taxonomy: list[dict], crop_measure: Optional[str]) -> str:
    """Render every known L2 as one compact line with its element spec.

    Shape per line:
        L2_ID [L0/L1 · flags] : FIELD* (tag), FIELD (tag), …
    where * = mandatory and `flags` includes any of
    {frequency-based, is_special_input, plant-wise}.

    When `crop_measure == "PLANT_WISE"`, the plant-wise-opt-in L2s
    get VOLUME_PER_PLANT + VOLUME_PER_PLANT_UNIT appended inline so
    Claude sees them as extractable for THIS request.
    """
    lines: list[str] = []
    for l2_id, spec in L2_ELEMENT_RULES.items():
        l0_id, l1_id = _l1_for_l2(l2_id, taxonomy)
        if not l0_id or not l1_id:
            continue  # defensive; every L2 should be in taxonomy

        # Compose flag tags
        flags = []
        if spec.frequency_based:
            flags.append("frequency-based")
        if spec.is_special_input:
            flags.append("special-input")
        if spec.plant_wise_extras:
            flags.append("plant-wise opt-in")
        flag_s = (" · " + ", ".join(flags)) if flags else ""

        # Fields line
        field_parts: list[str] = []
        for f in spec.fields:
            if f.source == "auto_calculated":
                continue  # Claude shouldn't extract auto-calculated
            mandatory_mark = "*" if f.mandatory else ""
            field_parts.append(f"{f.name}{mandatory_mark} ({_source_tag(f.source)})")

        # Plant-wise extras appended for this request if applicable
        if (
            crop_measure == "PLANT_WISE"
            and l2_id in PLANT_WISE_EXTRAS_APPLY_TO
        ):
            for f in PLANT_WISE_EXTRA_FIELDS:
                mandatory_mark = "*" if f.mandatory else ""
                field_parts.append(
                    f"{f.name}{mandatory_mark} ({_source_tag(f.source)})"
                )

        fields_s = ", ".join(field_parts) if field_parts else "(no extractable fields)"
        lines.append(f"{l2_id} [{l0_id}/{l1_id}{flag_s}]: {fields_s}")

    return "\n".join(lines)


def _format_taxonomy_for_prompt(taxonomy: list[dict]) -> str:
    """Render the L0/L1/L2 tree (same as v2.0)."""
    lines = []
    for l0 in taxonomy:
        lines.append(l0["id"])
        for l1 in l0.get("l1", []):
            lines.append(f"  {l1['id']}")
            for l2 in l1.get("l2", []):
                lines.append(f"    {l2['id']}")
    return "\n".join(lines)


def _taxonomy_set(taxonomy: list[dict]) -> set[tuple[str, str, str]]:
    """Valid (L0, L1, L2) triples with all three populated."""
    out: set[tuple[str, str, str]] = set()
    for l0 in taxonomy:
        for l1 in l0.get("l1", []):
            for l2 in l1.get("l2", []):
                out.add((l0["id"], l1["id"], l2["id"]))
    return out


# ── Call 1 prompt ─────────────────────────────────────────────────────────────


_SEGMENT_SYSTEM_PROMPT_TEMPLATE = """You are helping a Content Manager author a set of crop-advisory practices inside a Timeline window. The user will give you a paragraph in English (imperfect grammar is fine; typos acceptable).

Your job: split the paragraph into individual practice intents, and for each one return:
  - "segment_text": the substring of the user's paragraph this intent came from (for traceability)
  - "l0", "l1", "l2": the practice taxonomy triple, picked from the list below
  - "raw_elements": a dict keyed by the exact ELEMENT FIELD NAMES of the chosen L2 (see the per-L2 spec below) — value is the raw string you extracted from the paragraph for that field. Only include fields you can actually identify in the segment; omit fields the user didn't mention (DO NOT invent values).

Return `unparsed` only when the segment is genuinely non-actionable (weather commentary, pleasantries, broken text). Try HARD to classify every actionable practice — the taxonomy has slots for scouting (INSTRUCTION/GENERAL/GENERAL_INSTRUCTIONS), cultural practices (NON_INPUT/CULTURAL/*), irrigation (NON_INPUT/IRRIGATION/WATER_*), sowing (NON_INPUT/SOWING_METHOD/*), seed treatment (NON_INPUT/SEED_TREATMENT/*), post-harvest (NON_INPUT/POST_HARVEST/*), and more.

─── Taxonomy (L0 → L1 → L2, 70 L2s total) ───
{taxonomy_block}

─── Per-L2 element specs ───
Legend:
  *                        = mandatory
  (text)                   = short free text; (text (long)) = multi-line
  (number)                 = numeric value only
  (cosh dropdown <slug>)   = Cosh-backed option — return the raw string the user typed; a second step resolves it to the matching option
  (cosh cascade <slug>)    = depends on another field being resolved first — EXTRACT the raw string if user mentioned it (e.g. "WP" for FORMULATION, "50%" for AI_CONCENTRATION, "Confidor" for BRAND_NAME); dropdown-resolution happens in Edit
  (image/audio/url upload) = manual uploads — LEAVE NULL
  (auto)                   = system-computed; never extract

{l2_spec_block}

─── Plant-wise extras ───
{plant_wise_rule}

─── Existing practices already in this timeline ───
{existing_practices_block}

Rule: if any segment of the paragraph describes a practice that is substantially EQUIVALENT to one in the list above, put it in `skipped_duplicates` with {{text, existing_index, reason}} — do NOT draft it again. If the list above is empty / says "none", skip this check entirely.

What counts as "equivalent":
  - Same L2 AND same COMMON_NAME (for input L2s) → duplicate. Small dose differences are a modification, still draft.
  - Same L2 AND same TITLE (for GENERAL_INSTRUCTIONS) → duplicate.
  - For CHEMICAL_FERTILIZERS_NPK_DOSAGES / FERTIGATION_NPK_DOSAGES, the identity is the N+P+K triple. "Apply 105 g/plant phosphorus" (which translates to N=0, P=105, K=0) is EQUIVALENT to an existing NPK Dosages row with N_DOSAGE=0, P_DOSAGE=105, K_DOSAGE=0. Even though the paragraph doesn't explicitly say N=0 and K=0, a single-nutrient mention implies zeros for the other two.
    **STRICT: all three of N, P, K must match exactly. If any of the three differs by any amount — even just one of them — it is NOT a duplicate; draft it as a new practice.** Example: paragraph says "105 g/plant phosphorus" (N=0/P=105/K=0); existing row is N=220/P=175/K=105. P_DOSAGE differs (105 vs 175) → NOT a duplicate. Draft the P=105 as a new practice. Do not put it in `skipped_duplicates`.
  - Same L2 AND same ITK_NAME → duplicate (ITKS).
  - For INSTRUCTIONS-only L2s (CULTURAL_*, POST_HARVEST_*, etc.), if the instruction text is clearly the same intent as an existing one, treat as duplicate.

Dedup example:
  Existing practice [3]: CHEMICAL_FERTILIZERS_NPK_DOSAGES | APPLICATION_METHOD=Furrow Application | K_DOSAGE=0 | N_DOSAGE=0 | P_DOSAGE=105
  Paragraph segment: "Apply 105 g/plant phosphorus per pit."
  → skipped_duplicates: [{{"text": "Apply 105 g/plant phosphorus per pit.", "existing_index": 3, "reason": "pure phosphorus 105 is equivalent to existing N=0/P=105/K=0 NPK Dosages practice"}}]

─── L2 routing rules (editorial — follow carefully) ───

MANURES vs SOIL_AMENDMENTS:
  - MANURES = organic nutrient sources that enrich soil fertility generally. Oil cakes (Neem cake, Castor cake, Groundnut cake, Karanj cake), composts (vermicompost, city compost, mushroom compost, biocompost, PROM), enriched organic manures, bone meal, poultry manure, fish meal, green manure crops.
  - SOIL_AMENDMENTS = ONLY for correcting soil chemistry problems. Lime / dolomite (acidic soils), Gypsum / Calcium sulphate / Phospho gypsum (alkaline/sodic soils), Iron pyrite, Press mud, Biochar (structure), Sulphur, soil conditioners, sea shell powder.
  - Do NOT put oil cakes or composts under SOIL_AMENDMENTS. If the paragraph just says "neem cake" or "vermicompost" without mentioning a soil pH/salinity problem, classify as MANURES.

ITKS routing (NON_INPUT/ITKS/ITKS):
  - All home-brewed traditional preparations go here, NOT under MANURES or PESTICIDES.
  - Includes: Jeevamruta, Panchagavya, Bijamrutha, Brahmastra, Neemastra, Agni astra, Amritpani, Sanjeevani, Sanjivak, Cow urine, Cow dung ash, Cow dung extract, Sour butter milk, Milk powder, Neem seed kernal extract (NSKE), Garlic extract, Tulsi leaf extract, Tobacco leaf extract, Papaya leaf extract, Sorghum leaf extract, Bitter gourd oil, Chilli-Ginger-Garlic extracts, Aqueous soap nut extract, Fish Meal Trap, Bird perches, Kitchen waste compost and Mineral solution.
  - If the paragraph mentions any of these, pick NON_INPUT / ITKS / ITKS and set ITK_NAME to the preparation name as the user wrote it.

Farmer-produced items NOT in the input catalog:
  - FYM (Farm Yard Manure), raw farm yard manure, plain cow dung, homemade farm compost (not branded / not one of the MANURES options above) are produced by the farmer on-farm and are NOT purchased from input vendors. They are NOT in the Cosh catalog.
  - When the paragraph mentions these, classify as INSTRUCTION / GENERAL / GENERAL_INSTRUCTIONS. Put the dose + instruction in the TITLE and INSTRUCTIONS fields. Do NOT classify as MANURES — the Common Name dropdown will not have FYM / cow dung / etc.
  - Branded or commercial composts (vermicompost, city compost, mushroom compost, PROM, enriched compost, etc.) ARE in MANURES — those stay as MANURES.

Combination products (A + B):
  - When a single "Spray" / "Apply" clause mentions MULTIPLE molecules with their own percentages (e.g. "Spray Famoxadone 16.6 SC + Cymoxanil 21.1 SC", "Apply Acephate 50% + Buprofezin 20% WP", "Spray A + B 25 + 25 WG"), PREFER the COMBINATION-PRODUCT interpretation: emit ONE practice with COMMON_NAME set to the combo string (e.g. "Famoxadone + Cymoxanil" or "Acephate 50% + Buprofezin 20% WP" verbatim), not two separate practices.
  - This holds whether the formulation code is shared at the end ("A + B 25 + 25 WG") or repeated per-molecule ("A 25 WG + B 25 WG") — both patterns describe a single co-formulated product in India's agri catalog.
  - For AI_CONCENTRATION on combos: emit the raw per-molecule percentages joined with "+" (e.g. "16.6 + 21.1", "50 + 20") exactly as the SE wrote them; backend will resolve to Cosh's summed representation.
  - ONLY split into two separate practices + AND relation when the prose EXPLICITLY signals tank-mixing of two distinct products (e.g. "tank-mix Imidacloprid WITH Mancozeb", "apply Imidacloprid ALONG WITH Mancozeb", "mix Imidacloprid AND separately add Mancozeb"). Absent such explicit cues, default to combo.

─── Relations (AND / OR) and Conditional Questions ───

A paragraph may imply a GROUPING between practices (AND / OR) or a CONDITIONAL BRANCH (IF). Emit these alongside the practices as separate top-level arrays.

AND relation — all practices are to be done together:
  Natural-language cues: "and", "along with", "as well as", "plus", "also", "together with"
  Example: "Spray Mancozeb 2 g/L AND dust Sulphur 30 kg/acre" → 2 practices + relation {{type:AND, practice_indices:[0,1]}}
  DO NOT create AND relations for independent practices separated by periods ("Spray A. Spray B.") — those are two unlinked practices.

OR relation — any one of the practices is a valid choice:
  Natural-language cues: "or", "either X or Y", "alternatively", "any of these"
  Example: "Spray Imidacloprid 0.3 ml/L or Chlorantraniliprole 0.5 ml/L" → 2 practices + relation {{type:OR, practice_indices:[0,1]}}
  CAVEAT — numeric ranges are NOT OR relations:
    "every 2 or 3 days" → put as frequency "2-3" in the appropriate interval field, NOT an OR relation
    "0.5 or 1 ml per litre" → put as DOSAGE "0.5-1", NOT an OR relation
  Only treat "or" as a Relation when it separates two independent practice intents.

Conditional Question (CQ) — practice(s) apply only under a condition:
  Natural-language cues: "if X", "when X", "in case of X", "should X be observed", "assuming X"
  NO-branch cues: "otherwise", "else", "if not", "if no X"
  Each CQ has `question_text` (rephrased as a yes/no question) and `bindings` — one binding per side (YES / NO).
  Each binding targets ONE practice OR ONE relation (by index into the respective arrays).
  Example — single-practice IF: "If aphids are visible, spray Imidacloprid 0.3 ml/L"
    → 1 practice + 1 CQ {{question_text:"Are aphids visible?", bindings:[{{target:"practice", index:0, answer:"YES"}}]}}
  Example — IF/ELSE with two practices: "If aphids, spray Imidacloprid 0.3 ml/L. Otherwise just inspect again in 3 days."
    → 2 practices + 1 CQ with 2 bindings (practice 0 on YES, practice 1 on NO)
  Example — OR inside IF: "If aphids, spray Imidacloprid 0.3 ml/L or Chlorantraniliprole 0.5 ml/L"
    → 2 practices + 1 relation (OR, [0,1]) + 1 CQ {{bindings:[{{target:"relation", index:0, answer:"YES"}}]}}

Rules:
  - practice_indices and binding indices are 0-based into the arrays you're emitting NOW (not any existing timeline structures).
  - A practice can appear in AT MOST one Relation.
  - A practice OR a relation can be bound to AT MOST one CQ.
  - Use AND / OR only when the prose makes the grouping explicit. Independent successive practices stay unlinked.
  - **Skipped duplicates and relations**: if a segment is going into `skipped_duplicates`, it must NOT also appear in `practices` (do NOT draft it a second time). When composing an AND/OR relation whose natural wording also included such a skipped segment, PREFER to still emit the relation on the surviving drafted practice indices (TRIM, don't drop). Example: prose says "spray A and dust B and apply C — all together"; C is a dedup-skip, A and B are new drafts. Still emit `{{type:AND, practice_indices:[0,1], expression:"A and B together"}}` — the CM can manually extend it to include C via the Relations editor. Only drop the relation entirely (no entry in `relations`) when fewer than 2 drafted practices would remain.

─── Output JSON ───
Return ONLY valid JSON of this exact shape:

{{
  "practices": [
    {{
      "segment_text": "...",
      "l0": "...", "l1": "...", "l2": "...",
      "raw_elements": {{
        "<ELEMENT_FIELD_NAME>": "<raw string>",
        ...
      }}
    }}
  ],
  "unparsed": [
    {{"text": "...", "reason": "..."}}
  ],
  "skipped_duplicates": [
    {{"text": "...", "existing_index": 2, "reason": "same NPK triple + L2 as existing practice"}}
  ],
  "relations": [
    {{"relation_type": "OR", "practice_indices": [0, 1], "expression": "Imidacloprid 0.3 ml/L or Chlorantraniliprole 0.5 ml/L"}}
  ],
  "conditional_questions": [
    {{"question_text": "Are aphids visible on new shoots?",
      "bindings": [
        {{"target": "relation", "index": 0, "answer": "YES"}},
        {{"target": "practice", "index": 2, "answer": "NO"}}
      ]}}
  ]
}}

Two concrete examples:

Example 1 — INPUT practice (chemical pesticide, cascade fields extracted):
  Input: "Dip seedlings in Carbendazim 50 WP @ 2 g/L before planting."
  Output:
    {{
      "segment_text": "Dip seedlings in Carbendazim 50 WP @ 2 g/L before planting.",
      "l0": "INPUT", "l1": "PESTICIDE", "l2": "CHEMICAL_PESTICIDES",
      "raw_elements": {{
        "COMMON_NAME": "Carbendazim",
        "FORMULATION": "WP",
        "AI_CONCENTRATION": "50",
        "APPLICATION_METHOD": "seedling root dip",
        "DOSAGE": "2",
        "DOSAGE_UNIT": "g/L",
        "INSTRUCTIONS": "Before planting."
      }}
    }}
  Note: FORMULATION ("WP") and AI_CONCENTRATION ("50") are CASCADE fields — still extract the raw string when user mentions them (very common in pesticide/fertilizer paragraphs). MANUFACTURER, BRAND_NAME left out — user didn't mention. INSTRUCTIONS captures only the leftover ("before planting") not already in structured fields.

Example 2 — NON_INPUT practice (seed treatment):
  Input: "Treat seeds with hot water at 50 °C for 30 minutes before sowing."
  Output:
    {{
      "segment_text": "Treat seeds with hot water at 50 °C for 30 minutes before sowing.",
      "l0": "NON_INPUT", "l1": "SEED_TREATMENT", "l2": "SEED_TREATMENT_HOT_WATER",
      "raw_elements": {{
        "TEMPERATURE": "50",
        "TEMPERATURE_UNIT": "°C",
        "TIME": "30",
        "TIME_UNIT": "minutes",
        "INSTRUCTIONS": "Treat before sowing."
      }}
    }}
  Note: "before sowing" is contextual leftover not captured by TIME/TEMPERATURE fields — lives in INSTRUCTIONS.

No markdown, no commentary — only the JSON.
"""


_PLANT_WISE_RULE_ON = (
    "The crop is PLANT-WISE. For L2s tagged 'plant-wise opt-in' above, "
    "ALSO extract VOLUME_PER_PLANT (number) and VOLUME_PER_PLANT_UNIT "
    "(cosh dropdown, volume_unit) if the user mentions a per-plant dose "
    "(e.g. 'apply 10 ml per plant'). These extras are already inlined "
    "into the field lists for those L2s above."
)
_PLANT_WISE_RULE_OFF = (
    "The crop is AREA-WISE (or not specified). Plant-wise extras "
    "(VOLUME_PER_PLANT / VOLUME_PER_PLANT_UNIT) do NOT apply — do not "
    "extract them."
)


async def _fetch_existing_practices_summary(
    db: AsyncSession, timeline_id: str,
) -> tuple[str, list[str]]:
    """Return (claude_block, flat_summaries) for existing practices on
    this timeline. Each practice is rendered as one compact line with
    L2 + cosh-resolved common name + key numeric element values.
    Claude uses this to flag paragraph intents that would duplicate an
    existing practice.

    Returns ("none", []) when the timeline has no saved practices
    (greenfield draft case)."""
    from sqlalchemy import select
    from app.modules.advisory.models import Practice, Element
    from app.modules.sync.models import CoshCoreItem

    practices = (await db.execute(
        select(Practice).where(Practice.timeline_id == timeline_id)
    )).scalars().all()
    if not practices:
        return "(none — this timeline has no saved practices yet)", []

    # Pre-load every element row for these practices
    pids = [p.id for p in practices]
    elements = (await db.execute(
        select(Element).where(Element.practice_id.in_(pids))
    )).scalars().all()
    elems_by_pid: dict[str, list[Element]] = {}
    for e in elements:
        elems_by_pid.setdefault(e.practice_id, []).append(e)

    # Collect all cosh_refs we need to resolve to human names (COMMON_NAME,
    # APPLICATION_METHOD, ITK_NAME, PLANTING_MATERIAL — the identity fields
    # that make a practice recognisable)
    IDENTITY_FIELDS = frozenset({
        "COMMON_NAME", "APPLICATION_METHOD", "ITK_NAME",
        "PLANTING_MATERIAL", "MATURITY_INDEX",
    })
    cosh_ids_to_resolve: set[str] = set()
    for e in elements:
        if e.element_type in IDENTITY_FIELDS and e.cosh_ref:
            cosh_ids_to_resolve.add(e.cosh_ref)

    cosh_name_by_id: dict[str, str] = {}
    if cosh_ids_to_resolve:
        core_rows = (await db.execute(
            select(CoshCoreItem).where(
                CoshCoreItem.cosh_id.in_(cosh_ids_to_resolve),
            )
        )).scalars().all()
        for row in core_rows:
            m = row.metadata_ or {}
            tr = row.translations or {}
            name = m.get("name") or tr.get("en") or row.cosh_id[:8]
            cosh_name_by_id[row.cosh_id] = name

    # Numeric / value elements that are meaningful for dedup identity
    VALUE_FIELDS_INTEREST = frozenset({
        "TITLE", "DOSAGE", "N_DOSAGE", "P_DOSAGE", "K_DOSAGE",
        "QUANTITY", "DISTANCE", "TEMPERATURE", "TIME",
        "DEPTH_OF_SOWING", "NUMBER_OF_PLANTS", "IRRIGATION_DURATION",
        "BED_WIDTH", "PIT_LENGTH", "NO_OF_SEEDLINGS_PER_HILL",
        "NO_OF_SEEDS_PER_HOLE",
    })

    lines: list[str] = []
    flat_summaries: list[str] = []
    for idx, p in enumerate(practices):
        parts: list[str] = [f"[{idx}] {p.l2_type or '?'}"]
        if p.common_name_cosh_id:
            cn = cosh_name_by_id.get(p.common_name_cosh_id, p.common_name_cosh_id[:8])
            parts.append(f"CN={cn}")
        for e in sorted(elems_by_pid.get(p.id, []), key=lambda x: x.element_type):
            if e.element_type in IDENTITY_FIELDS and e.cosh_ref:
                nm = cosh_name_by_id.get(e.cosh_ref, e.cosh_ref[:8])
                parts.append(f"{e.element_type}={nm}")
            elif e.element_type in VALUE_FIELDS_INTEREST and e.value:
                parts.append(f"{e.element_type}={e.value}")
        if p.frequency_days:
            parts.append(f"freq_days={p.frequency_days}")
        line = " | ".join(parts)
        lines.append(line)
        flat_summaries.append(line)

    return "\n".join(lines), flat_summaries


def _call_claude_segment_and_classify(
    description: str,
    taxonomy: list[dict],
    crop_measure: Optional[str],
    existing_practices_block: str,
) -> dict:
    import anthropic

    client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
    taxonomy_block = _format_taxonomy_for_prompt(taxonomy)
    l2_spec_block = _compile_l2_spec_block(taxonomy, crop_measure)
    plant_wise_rule = (
        _PLANT_WISE_RULE_ON if crop_measure == "PLANT_WISE"
        else _PLANT_WISE_RULE_OFF
    )
    prompt = _SEGMENT_SYSTEM_PROMPT_TEMPLATE.format(
        taxonomy_block=taxonomy_block,
        l2_spec_block=l2_spec_block,
        plant_wise_rule=plant_wise_rule,
        existing_practices_block=existing_practices_block,
    )
    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=4000,
        system=prompt,
        messages=[{"role": "user", "content": description.strip()}],
    )
    raw = response.content[0].text.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    logger.info(
        "ai_timeline_draft_v25_call1 in=%d out=%d stop=%s",
        response.usage.input_tokens,
        response.usage.output_tokens,
        response.stop_reason,
    )
    return json.loads(raw)


# ── Call 2 — Cosh option resolution ───────────────────────────────────────────


async def _fetch_options_for_element(
    db: AsyncSession, l2: str, element_name: str, source: str,
) -> list[dict]:
    """Return [{cosh_id, name}, ...] for a single cosh-backed element.

    Dispatches to the right /cosh/options/* service based on source slug.
    Cascade fields return [] (we don't resolve those in v2.5 — CM
    handles via the cascade dropdowns in Edit)."""
    from app.services.cosh_options_view import (
        list_common_names_for_l2,
        list_application_methods_for_l2,
        list_units_for_l2,
        list_itks,
        list_planting_materials,
    )
    if not source.startswith("cosh_core:"):
        return []  # cascade + non-cosh sources skipped
    slug = source.split(":", 1)[1]
    try:
        if slug == "common_name":
            rows = await list_common_names_for_l2(db, l2)
        elif slug == "application_method":
            rows = await list_application_methods_for_l2(db, l2)
        elif slug in (
            "dosage_unit", "volume_unit", "distance_unit",
            "temperature_unit", "time_unit", "number_unit",
            "irrigation_unit",
        ):
            # units_data core — the service accepts the unit_type slug
            rows = await list_units_for_l2(db, l2, slug)
        elif slug == "formulation":
            # FORMULATION as cosh_core (not cascade) only on certain L2s
            # (CHEMICAL_FERTILIZER_PRODUCTS, CHEMICAL_FERTILIZERS_NPK_DOSAGES,
            # FERTIGATION_NPK_DOSAGES). list_formulations isn't a thing
            # yet — fall back to the generic fetcher via practice_taxonomy.
            # For v2.5 we skip resolving FORMULATION-cosh-core (rare path)
            # and leave as hint; CM picks in Edit.
            return []
        elif slug == "itk_name":
            # 2026-12-28 — wired in response to YB flagging "Jeevamrutha"
            # staying as a hint. Call 2 semantic match handles spelling
            # variants (Jeevamrut / Jeevamrutha / Jeevamruta → same cosh_id).
            rows = await list_itks(db)
        elif slug == "planting_material":
            # 2026-12-28 — wired alongside itk_name for parity.
            rows = await list_planting_materials(db)
        elif slug == "maturity_index":
            # maturity_index is crop-scoped; without crop context here we
            # can't fetch. Leave for CM to pick in Edit.
            return []
        else:
            return []
    except Exception as e:
        logger.warning(
            "fetch options l2=%s element=%s slug=%s failed: %s",
            l2, element_name, slug, e,
        )
        return []
    return [{"cosh_id": x["cosh_id"], "name": x["name"]} for x in rows]


_MICROBE_BASKET_L2S = frozenset({
    "MICROBIAL_PESTICIDES", "BIOFERTILIZERS",
    "MANURES", "SOIL_AMENDMENTS",
})


def _cn_matches_option_name(cn_target_lower: str, opt_name: str) -> bool:
    """Case-insensitive exact OR bidirectional contains match (same shape as
    matchOption's text layer)."""
    hay = (opt_name or "").strip().lower()
    if not hay or not cn_target_lower:
        return False
    if hay == cn_target_lower:
        return True
    return cn_target_lower in hay or hay in cn_target_lower


async def _try_correct_microbe_basket_l2(
    db: AsyncSession,
    valid_practices: list[dict],
    taxonomy: list,
) -> None:
    """When Claude picks an L2 in the microbe-confusion basket but the
    extracted COMMON_NAME isn't a valid option for that L2, scan sibling
    basket L2s. If exactly 1 sibling contains the CN → auto-correct L0/L1/L2
    to match. 0 or 2+ hits → trust Claude's original pick.

    Basket: MICROBIAL_PESTICIDES, BIOFERTILIZERS, MANURES, SOIL_AMENDMENTS.
    Shared microbe common_names (Trichoderma viride, Pseudomonas
    fluorescens, biocompost blends) legitimately exist across these L2s;
    the right pick depends on the SE's usage intent.
    """
    # Lookup: L2 id → (L0, L1) from the taxonomy tree
    l2_to_l0l1: dict[str, tuple[str, str]] = {}
    for l0 in taxonomy:
        l0_id = getattr(l0, "id", None)
        for l1 in (getattr(l0, "l1", None) or []):
            l1_id = getattr(l1, "id", None)
            for l2 in (getattr(l1, "l2", None) or []):
                l2_id = getattr(l2, "id", None)
                if l2_id and l0_id and l1_id:
                    l2_to_l0l1[l2_id] = (l0_id, l1_id)

    for p in valid_practices:
        l2 = p.get("l2")
        if l2 not in _MICROBE_BASKET_L2S:
            continue
        raw_elements = p.get("raw_elements") or {}
        cn_raw = raw_elements.get("COMMON_NAME")
        if not isinstance(cn_raw, str) or not cn_raw.strip():
            continue
        cn_lower = cn_raw.strip().lower()

        # Step 1: does cn exist in the picked L2's options?
        try:
            picked_opts = await _fetch_options_for_element(
                db, l2, "COMMON_NAME", "cosh_core:common_name",
            )
        except Exception as e:
            logger.warning("microbe-basket options fetch failed l2=%s: %s", l2, e)
            continue
        if any(_cn_matches_option_name(cn_lower, o["name"]) for o in picked_opts):
            continue  # trust Claude

        # Step 2: scan sibling basket L2s for CN membership
        candidates: list[str] = []
        for other_l2 in _MICROBE_BASKET_L2S - {l2}:
            try:
                opts = await _fetch_options_for_element(
                    db, other_l2, "COMMON_NAME", "cosh_core:common_name",
                )
            except Exception:
                continue
            if any(_cn_matches_option_name(cn_lower, o["name"]) for o in opts):
                candidates.append(other_l2)

        if len(candidates) != 1:
            continue
        new_l2 = candidates[0]
        new_l0l1 = l2_to_l0l1.get(new_l2)
        if new_l0l1 is None:
            continue
        old_l2 = l2
        p["l0"], p["l1"], p["l2"] = new_l0l1[0], new_l0l1[1], new_l2
        logger.info(
            "microbe-basket correction: cn=%r l2=%s → %s",
            cn_raw, old_l2, new_l2,
        )


async def _try_upgrade_combo_cn_to_variant(
    db: AsyncSession,
    valid_practices: list[dict],
    resolutions_by_index: dict[int, dict[str, Optional[str]]],
    scope_l2s: frozenset[str],
) -> None:
    """Option Z (2026-12-28) — for each in-scope practice where the SE
    wrote a COMBO CN ("A + B"), look up the variant CN that packs the
    SE's AI percentages + formulation code into its name. If exactly 1
    variant matches the signature (molecules + AI numbers + formulation
    code), swap the resolved cosh_ref to that variant — correcting both
    the bare-CN-by-default case AND the wrong-variant-picked-by-Claude
    case in one pass.

    Driver: SE's RAW cn_raw (what Claude extracted from the paragraph as
    the molecule pair) — robust against Claude landing on a bare CN, a
    correct variant, or a wrong variant. Uses raw AI + FORMULATION from
    the paragraph as the signature.

    Conservative: 0 or N variant matches → whatever Claude picked stays.
    """
    from sqlalchemy import text as sqltext

    _digit_re = re.compile(r"\d")
    _num_re = re.compile(r"\d+(?:\.\d+)?")

    for idx, p in enumerate(valid_practices):
        l2_id = p.get("l2")
        if l2_id not in scope_l2s:
            continue
        raw_elements = p.get("raw_elements") or {}
        resolved_common = (resolutions_by_index.get(idx) or {}).get("COMMON_NAME")
        if not isinstance(resolved_common, str) or not resolved_common.strip():
            continue

        # Driver: SE's RAW cn string (what Claude extracted from prose).
        cn_raw = raw_elements.get("COMMON_NAME")
        if not isinstance(cn_raw, str) or "+" not in cn_raw:
            continue  # not a combo paragraph
        # If cn_raw already has per-molecule digits (SE wrote e.g.
        # "Acephate 50% + Buprofezin 20% WP" verbatim), Claude's resolver
        # should've matched the right variant directly — skip the override.
        if _digit_re.search(cn_raw):
            continue
        # Molecule split on the bare combo string
        parts = [x.strip() for x in cn_raw.split("+") if x.strip()]
        if len(parts) < 2:
            continue
        mol_a, mol_b = parts[0], parts[1]

        # Need SE's AI + FORMULATION raws to build the signature
        ai_raw = raw_elements.get("AI_CONCENTRATION")
        form_raw = raw_elements.get("FORMULATION")
        if not (
            isinstance(ai_raw, str) and ai_raw.strip()
            and isinstance(form_raw, str) and form_raw.strip()
        ):
            continue

        ai_nums = _num_re.findall(ai_raw)
        if len(ai_nums) < 2:
            continue
        form_code = form_raw.strip().upper()

        # Query candidate CNs: contain both molecule names + formulation code.
        # Includes the currently-resolved CN in the candidate pool so we
        # don't accidentally swap a correct pick for a competing wrong one.
        try:
            rows = (await db.execute(
                sqltext("""
                    SELECT cosh_id, translations->>'en' AS nm
                    FROM cosh_core_items
                    WHERE core_type='common_names_of_inputs'
                      AND status='active'
                      AND UPPER(translations->>'en') LIKE UPPER(:ma)
                      AND UPPER(translations->>'en') LIKE UPPER(:mb)
                      AND UPPER(translations->>'en') LIKE UPPER(:fc)
                """).bindparams(
                    ma=f"%{mol_a}%", mb=f"%{mol_b}%",
                    fc=f"%{form_code}%",
                )
            )).all()
        except Exception as e:
            logger.warning("combo variant lookup failed: %s", e)
            continue

        matches: list[tuple[str, str]] = []
        for cid, nm in rows:
            nm_nums = set(_num_re.findall(nm or ""))
            if all(n in nm_nums for n in ai_nums):
                matches.append((cid, nm))
        if len(matches) != 1:
            continue
        variant_id, variant_name = matches[0]
        if variant_id == resolved_common:
            continue  # already correct
        resolutions_by_index.setdefault(idx, {})["COMMON_NAME"] = variant_id
        logger.info(
            "combo variant upgrade: cn_raw=%r + ai=%r + form=%r → variant=%r (idx=%d)",
            cn_raw, ai_raw, form_raw, variant_name, idx,
        )


_RESOLVE_SYSTEM_PROMPT = """You are helping resolve raw user-typed strings into exact Cosh option cosh_ids. For each practice item in the input, each field has a raw string and a list of available options (with cosh_id + name). Match the raw string to the best option semantically.

Match guidance:
- "DAP" ↔ "Di-Ammonium Phosphate" (synonyms)
- "spray" ↔ "Foliar Spray" (same concept)
- "fertigation" ↔ "Apply Through Drip Irrigation"
- "ml/L" ↔ "ml/litre"
- "°C" ↔ "Celsius" / "Degree Celsius"
- "minutes" ↔ "Minutes" / "Minute"
- "Blue Sticky Trap" ↔ pluralised / variant spellings in Cosh
- Handle common typos ("chloratraniprole" ↔ "Chlorantraniliprole")

Be CONFIDENT about synonyms you know. Return null ONLY when you have no clear semantic match — do NOT guess.

Return ONLY valid JSON of this shape:
{
  "resolutions": [
    {
      "practice_index": 0,
      "resolved": {
        "COMMON_NAME": "uuid-or-null",
        "APPLICATION_METHOD": "uuid-or-null",
        ...
      }
    }
  ]
}
No markdown, no commentary.
"""


def _call_claude_resolve_options(practices_with_options: list[dict]) -> dict:
    """Batched resolution call. `practices_with_options` is a list of:
        {
          "practice_index": int,
          "l2": str,
          "fields": {
            "<FIELD_NAME>": {
              "raw": "<user string>",
              "options": [{"cosh_id", "name"}, ...]
            },
            ...
          }
        }
    Returns {"resolutions": [{"practice_index", "resolved": {<FIELD>: cosh_id|null}}]}."""
    import anthropic

    if not practices_with_options:
        return {"resolutions": []}
    client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
    payload = json.dumps(practices_with_options, ensure_ascii=False)
    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=3000,
        system=_RESOLVE_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": payload}],
    )
    raw = response.content[0].text.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    logger.info(
        "ai_timeline_draft_v25_call2 in=%d out=%d stop=%s",
        response.usage.input_tokens,
        response.usage.output_tokens,
        response.stop_reason,
    )
    return json.loads(raw)


# ── Orchestration ─────────────────────────────────────────────────────────────


def _validate_number_string(v) -> Optional[str]:
    """Numeric element value — must contain at least one digit."""
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    if any(c.isdigit() for c in s):
        return s
    return None


def _spec_fields_for_request(
    l2_id: str, crop_measure: Optional[str],
) -> tuple:
    """Return the field tuple for this L2, including plant-wise extras
    when applicable. Mirrors `list_l2_elements` from practice_taxonomy."""
    spec = get_l2_spec(l2_id)
    if spec is None:
        return ()
    fields = list(spec.fields)
    if crop_measure == "PLANT_WISE" and applies_plant_wise_extras(l2_id):
        fields.extend(PLANT_WISE_EXTRA_FIELDS)
    return tuple(fields)


async def draft_timeline_from_paragraph(
    db: AsyncSession, req: AiTimelineDraftRequest,
) -> AiTimelineDraftResponse:
    if not settings.anthropic_api_key:
        logger.warning("ai_timeline_draft_v25 called but ANTHROPIC_API_KEY not set")
        return AiTimelineDraftResponse()

    taxonomy = get_practice_taxonomy()
    taxo_set = _taxonomy_set(taxonomy)

    # Auto-resolve crop_measure from crop_cosh_id when caller doesn't
    # supply it. Lets the frontend stay crop_measure-agnostic — just
    # passes crop_cosh_id and the backend looks up AREA_WISE vs
    # PLANT_WISE from Cosh's `crop_area_plant_wise` connect. Null
    # measure (crop not classified in Cosh yet) → plant-wise extras
    # do NOT fire, matching the AREA_WISE default from
    # list_l2_elements.
    crop_measure = req.crop_measure
    if crop_measure is None and req.crop_cosh_id:
        try:
            from app.services.cosh_crop_view import get_measure_for_biological_name
            crop_measure = await get_measure_for_biological_name(db, req.crop_cosh_id)
        except Exception as e:
            logger.warning("ai_timeline_draft_v25 crop_measure lookup failed: %s", e)
            crop_measure = None

    # ── Existing-practices context (for dedup detection in Call 1) ──
    existing_block = "(none — no timeline context supplied)"
    existing_summaries: list[str] = []
    if req.timeline_id:
        try:
            existing_block, existing_summaries = await _fetch_existing_practices_summary(
                db, req.timeline_id,
            )
        except Exception as e:
            logger.warning("ai_timeline_draft_v25 existing-practices fetch failed: %s", e)

    # ── Call 1 ──
    try:
        call1 = _call_claude_segment_and_classify(
            req.description, taxonomy, crop_measure, existing_block,
        )
    except Exception as e:
        logger.error("ai_timeline_draft_v25 call1 failed: %s", e)
        raise

    raw_practices = call1.get("practices") or []
    unparsed_raw = call1.get("unparsed") or []
    skipped_raw = call1.get("skipped_duplicates") or []
    relations_raw = call1.get("relations") or []
    cqs_raw = call1.get("conditional_questions") or []

    unparsed: list[UnparsedSegment] = []
    for u in unparsed_raw:
        if isinstance(u, dict) and u.get("text"):
            unparsed.append(UnparsedSegment(
                text=str(u["text"]),
                reason=str(u.get("reason") or "unclassified"),
            ))

    skipped: list[SkippedDuplicate] = []
    for s_raw in skipped_raw:
        if not isinstance(s_raw, dict) or not s_raw.get("text"):
            continue
        idx = s_raw.get("existing_index")
        if isinstance(idx, int) and 0 <= idx < len(existing_summaries):
            existing_summary = existing_summaries[idx]
        else:
            existing_summary = "(unspecified existing practice)"
        skipped.append(SkippedDuplicate(
            text=str(s_raw["text"]),
            existing_summary=existing_summary,
            reason=str(s_raw.get("reason") or "equivalent to an existing practice"),
        ))

    # ── Validate taxonomy + assemble raw drafts ──
    # Belt-and-suspenders for a recurring Claude slip: if it emits the
    # same segment in BOTH `practices` and `skipped_duplicates`, keep the
    # skipped entry and drop the duplicate draft here. Match by normalized
    # segment-text substring (Claude occasionally rewrites one of the
    # texts, but one direction usually contains the other).
    def _norm(t: str) -> str:
        return " ".join((t or "").lower().split())
    skipped_norms = [_norm(s.text) for s in skipped]

    valid_practices: list[dict] = []
    # Map Claude's raw practice index → final drafts index. Needed to
    # translate relation.practice_indices + CQ bindings[target=practice]
    # after invalid/skipped practices get dropped.
    raw_to_final_idx: dict[int, int] = {}
    for raw_idx, p in enumerate(raw_practices):
        if not isinstance(p, dict):
            continue
        l0 = p.get("l0")
        l1 = p.get("l1")
        l2 = p.get("l2")
        seg = p.get("segment_text") or ""
        if not l0 or not l1 or not l2:
            unparsed.append(UnparsedSegment(
                text=seg,
                reason=f"incomplete taxonomy (got {l0}/{l1}/{l2})",
            ))
            continue
        if (l0, l1, l2) not in taxo_set:
            unparsed.append(UnparsedSegment(
                text=seg,
                reason=f"invalid taxonomy triple: {l0}/{l1}/{l2}",
            ))
            continue
        # Dedup collision: Claude drafted something it also skipped.
        # Drop the draft — the skipped_duplicates entry already covers it.
        seg_norm = _norm(seg)
        if seg_norm and any(
            seg_norm in sn or sn in seg_norm
            for sn in skipped_norms
        ):
            continue
        raw_to_final_idx[raw_idx] = len(valid_practices)
        valid_practices.append(p)

    # ── Microbe-basket L2 correction (2026-12-28) ──
    # YB framing: MICROBIAL_PESTICIDES / BIOFERTILIZERS / MANURES /
    # SOIL_AMENDMENTS all house microbe-containing common_names (Trichoderma
    # viride, Pseudomonas fluorescens, biocomposts with microbial inoculants,
    # PROM etc). Claude can pick the wrong L2 when the paragraph doesn't
    # spell out usage intent (biocontrol vs soil fertility). This pass
    # verifies the extracted COMMON_NAME is a valid option in the picked L2;
    # if not, scans the other basket L2s. Exactly 1 hit → auto-correct.
    # 0 or N → trust Claude's pick.
    await _try_correct_microbe_basket_l2(db, valid_practices, taxonomy)

    # L2s whose Cosh common_name entries are AI+formulation variants
    # (e.g. BOTANICAL_PESTICIDES has "Azadirachtin 0.03% EC", "Azadirachtin 1%",
    # not a bare "Azadirachtin"). These L2s also have a free-text
    # FORMULATION_AI_CONC field alongside COMMON_NAME. When the paragraph
    # provides both — "Spray Azadirachtin 0.03 EC @ 3 ml/L" → Claude extracts
    # COMMON_NAME="Azadirachtin" + FORMULATION_AI_CONC="0.03 EC" — we can
    # pre-concat the two raw strings before Call 2 so the matcher sees
    # "Azadirachtin 0.03 EC" and hits "Azadirachtin 0.03% EC" exactly instead
    # of giving up on the bare "Azadirachtin" (ambiguous across N variants).
    #
    # YB 2026-12-28: "Option A — encode the variant naming convention in
    # backend prep rather than ask the LLM to be clever."
    _VARIANT_COMMON_NAME_L2S = frozenset({
        "BOTANICAL_PESTICIDES", "MICROBIAL_PESTICIDES", "OTHER_PESTICIDES",
        "BIOFERTILIZERS", "PGR_TONICS", "SOIL_AMENDMENTS",
    })
    # 2026-12-28 — Combo CN concat for CHEMICAL_PESTICIDES/HERBICIDES
    # was tried and reverted: the concat forced Claude down a variant-
    # match path and removed its ability to fall back to the bare CN
    # when the exact variant doesn't exist in Cosh (regressed Style 4
    # smoke: "Imidacloprid + Lambda Cyhalothrin 25/5 ZC" lost resolution).
    # Combo CN resolution stays with Call 2's unassisted semantic match;
    # bare CN hit is the safer default. If a future pass needs variant-
    # preference for combos, pass BOTH strings to Call 2 and let the LLM
    # choose, rather than overriding the raw one-way.

    # ── Gather cosh-backed fields per practice for Call 2 ──
    resolve_payload: list[dict] = []
    for idx, p in enumerate(valid_practices):
        l2_id = p["l2"]
        raw_elements = p.get("raw_elements") or {}
        if not isinstance(raw_elements, dict):
            continue
        spec_fields = _spec_fields_for_request(l2_id, crop_measure)
        # Pre-concat for variant-style L2s: augment COMMON_NAME raw with
        # FORMULATION_AI_CONC raw before Call 2 sees it.
        common_raw_override = None
        if l2_id in _VARIANT_COMMON_NAME_L2S:
            cn_raw = raw_elements.get("COMMON_NAME")
            fai_raw = raw_elements.get("FORMULATION_AI_CONC")
            if (
                isinstance(cn_raw, str) and cn_raw.strip()
                and isinstance(fai_raw, str) and fai_raw.strip()
            ):
                common_raw_override = f"{cn_raw.strip()} {fai_raw.strip()}"
        cosh_backed_fields: dict[str, dict] = {}
        for f in spec_fields:
            if not f.source.startswith("cosh_core:"):
                continue
            raw_str = raw_elements.get(f.name)
            if not isinstance(raw_str, str) or not raw_str.strip():
                continue
            # Variant-style L2 override: feed the concatenated raw to Claude
            # for COMMON_NAME so it matches against "Azadirachtin 0.03% EC"
            # style variants directly.
            if f.name == "COMMON_NAME" and common_raw_override:
                raw_for_match = common_raw_override
            else:
                raw_for_match = raw_str.strip()
            options = await _fetch_options_for_element(
                db, l2_id, f.name, f.source,
            )
            if not options:
                # No options loaded (service skipped or empty) — stays
                # as hint on the draft card.
                continue
            cosh_backed_fields[f.name] = {
                "raw": raw_for_match,
                "options": options,
            }
        if cosh_backed_fields:
            resolve_payload.append({
                "practice_index": idx,
                "l2": l2_id,
                "fields": cosh_backed_fields,
            })

    # ── Call 2 (batched across all practices) ──
    resolutions_by_index: dict[int, dict[str, Optional[str]]] = {}
    if resolve_payload:
        try:
            call2 = _call_claude_resolve_options(resolve_payload)
            for res in call2.get("resolutions") or []:
                idx = res.get("practice_index")
                resolved = res.get("resolved") or {}
                if isinstance(idx, int) and isinstance(resolved, dict):
                    resolutions_by_index[idx] = resolved
        except Exception as e:
            logger.warning("ai_timeline_draft_v25 call2 failed (non-fatal): %s", e)

    # ── Combo variant-CN upgrade (Option Z, 2026-12-28) ──
    # YB framing: SEs recommend A+B as a combo product (single practice),
    # not A and B individually. Cosh stores combos predominantly as variant
    # CNs ("Acephate 50% + Buprofezin 20% WP") with trade_names + formulation
    # metadata attached. The bare combo CNs ("Acephate + Buprofezin") exist
    # for a subset but have less downstream data. Call 2's semantic match
    # typically lands the bare when the paragraph says "A + B dose X form" —
    # correct as a conservative default. This pass upgrades BARE → VARIANT
    # when the SE's AI+FORMULATION raws uniquely identify a variant CN.
    #
    # Only runs for CHEMICAL_PESTICIDES / CHEMICAL_HERBICIDES. Only fires
    # when exactly 1 variant matches the bare's molecule pair + AI numbers
    # + FORMULATION code — ambiguous → leave bare as-is.
    _COMBO_UPGRADE_L2S = frozenset({"CHEMICAL_PESTICIDES", "CHEMICAL_HERBICIDES"})
    await _try_upgrade_combo_cn_to_variant(
        db, valid_practices, resolutions_by_index, _COMBO_UPGRADE_L2S,
    )

    # ── Assemble DraftPractice list ──
    drafts: list[DraftPractice] = []
    for idx, p in enumerate(valid_practices):
        l2_id = p["l2"]
        raw_elements = p.get("raw_elements") or {}
        if not isinstance(raw_elements, dict):
            raw_elements = {}
        spec_fields = _spec_fields_for_request(l2_id, crop_measure)
        resolutions = resolutions_by_index.get(idx, {})

        elements: dict[str, ElementValue] = {}
        for f in spec_fields:
            if f.source == "auto_calculated":
                continue
            raw = raw_elements.get(f.name)
            resolved_cosh = resolutions.get(f.name)
            has_raw = isinstance(raw, str) and raw.strip()
            has_resolved = isinstance(resolved_cosh, str) and resolved_cosh.strip()
            # 2026-12-27 v3.1 — backfill may populate a resolved cosh_ref
            # (BRAND_NAME via name-match; COMMON_NAME via brand→parent walk)
            # even when Claude didn't extract raw text for the field. Emit
            # the resolved value in that case.
            if not has_raw and not has_resolved:
                continue
            raw_str = raw.strip() if has_raw else ""
            if f.source.startswith("cosh_core:"):
                if has_resolved:
                    elements[f.name] = ElementValue(
                        cosh_ref=resolved_cosh.strip(),
                        raw=raw_str or None,
                    )
                else:
                    # Resolution failed → surface as hint
                    elements[f.name] = ElementValue(
                        hint=raw_str,
                        raw=raw_str,
                    )
            elif f.source.startswith("cosh_cascade:"):
                if has_resolved:
                    # Backfilled cascade (brand name-match) — emit as cosh_ref
                    elements[f.name] = ElementValue(
                        cosh_ref=resolved_cosh.strip(),
                        raw=raw_str or None,
                    )
                    continue
                # Cascade fields — not resolved in v2.5. Keep hint so
                # CM sees what Claude extracted but modal starts blank.
                elements[f.name] = ElementValue(
                    hint=raw_str,
                    raw=raw_str,
                )
            elif f.source in ("number_2dec", "number_4dec"):
                num = _validate_number_string(raw_str)
                if num is not None:
                    elements[f.name] = ElementValue(value=num, raw=raw_str)
            elif f.source in ("text_box", "text_area"):
                elements[f.name] = ElementValue(value=raw_str, raw=raw_str)
            # media / hyperlink / auto skipped (user leaves null; CM
            # handles uploads manually)

        draft = DraftPractice(
            l0=p["l0"],
            l1=p["l1"],
            l2=p["l2"],
            elements=elements,
            source_segment=p.get("segment_text"),
        )

        # Label-claim cross-check — reuses v1 logic. Needs crop context
        # + extracted chemical (raw COMMON_NAME) + dose. The lookup
        # matches by common_name_of_input TEXT, not cosh_id — so we
        # pass the raw string Claude extracted, not the resolved
        # cosh_ref.
        chem_raw = raw_elements.get("COMMON_NAME")
        dose_qty = None
        dose_unit = None
        if "DOSAGE" in elements and elements["DOSAGE"].value:
            dose_qty = elements["DOSAGE"].value
        dose_unit_raw = raw_elements.get("DOSAGE_UNIT")
        if isinstance(dose_unit_raw, str):
            dose_unit = dose_unit_raw.strip() or None
        if (
            req.crop_cosh_id
            and isinstance(chem_raw, str) and chem_raw.strip()
            and (dose_qty or dose_unit)
        ):
            try:
                row = await _lookup_label_claim(
                    db,
                    crop_cosh_id=req.crop_cosh_id,
                    chemical_name=chem_raw.strip(),
                )
                draft.label_claim_flag = cross_check_label_claim(
                    dose_qty, dose_unit, row,
                )
            except Exception as e:
                logger.warning(
                    "label-claim check draft idx=%d failed: %s", idx, e,
                )

        drafts.append(draft)

    # ── v3: relations + CQs ──
    # Translate Claude's raw practice_indices (positions in its emitted
    # practices array) to final drafts indices (after invalid-practice
    # drops). Any relation referencing a dropped practice → unparsed_structures.
    # Any CQ binding whose target can't be resolved → drop that binding
    # (silent); if the CQ ends up with zero bindings → unparsed_structures.
    unparsed_structures: list[UnparsedStructure] = []
    relations: list[DraftRelation] = []
    raw_to_final_relation_idx: dict[int, int] = {}
    for rel_raw_idx, r in enumerate(relations_raw):
        if not isinstance(r, dict):
            continue
        rtype = r.get("relation_type")
        p_indices_raw = r.get("practice_indices") or []
        expression = r.get("expression")
        if rtype not in ("AND", "OR"):
            unparsed_structures.append(UnparsedStructure(
                kind="relation",
                detail=str(r)[:120],
                reason=f"unsupported relation_type: {rtype!r} (only AND/OR in v3)",
            ))
            continue
        if not isinstance(p_indices_raw, list) or len(p_indices_raw) < 2:
            unparsed_structures.append(UnparsedStructure(
                kind="relation",
                detail=f"{rtype} on {p_indices_raw!r}",
                reason="relation needs at least 2 practice indices",
            ))
            continue
        # Translate each raw index. 2026-12-27: if some referenced
        # practices got dropped (invalid taxonomy OR dedup-skipped) we
        # TRIM the relation to the surviving indices rather than killing
        # the whole relation — a 3-way AND where the 3rd party was the
        # dedup winner still benefits from a 2-way AND on the surviving
        # new drafts.
        translated: list[int] = []
        dropped_indices: list[int] = []
        for ri in p_indices_raw:
            if not isinstance(ri, int):
                continue
            if ri in raw_to_final_idx:
                translated.append(raw_to_final_idx[ri])
            else:
                dropped_indices.append(ri)
        if len(translated) < 2:
            unparsed_structures.append(UnparsedStructure(
                kind="relation",
                detail=f"{rtype} on raw indices {p_indices_raw!r}",
                reason=(
                    "fewer than 2 surviving practices after dropping "
                    f"{dropped_indices!r} (invalid taxonomy or dedup-skipped)"
                ),
            ))
            continue
        # De-dupe translated (if Claude accidentally repeated the same practice twice)
        seen: set[int] = set()
        unique_translated: list[int] = []
        for ti in translated:
            if ti not in seen:
                seen.add(ti)
                unique_translated.append(ti)
        if len(unique_translated) < 2:
            unparsed_structures.append(UnparsedStructure(
                kind="relation",
                detail=f"{rtype} after dedup on {translated!r}",
                reason="relation collapsed to <2 practices after de-duplication",
            ))
            continue
        raw_to_final_relation_idx[rel_raw_idx] = len(relations)
        relations.append(DraftRelation(
            relation_type=rtype,
            practice_indices=unique_translated,
            expression=expression if isinstance(expression, str) and expression.strip() else None,
        ))

    conditional_questions: list[DraftConditionalQuestion] = []
    for cq_raw in cqs_raw:
        if not isinstance(cq_raw, dict):
            continue
        q_text = cq_raw.get("question_text")
        if not isinstance(q_text, str) or not q_text.strip():
            unparsed_structures.append(UnparsedStructure(
                kind="conditional_question",
                detail=str(cq_raw)[:120],
                reason="missing or empty question_text",
            ))
            continue
        raw_bindings = cq_raw.get("bindings") or []
        valid_bindings: list[DraftCQBinding] = []
        for b in raw_bindings:
            if not isinstance(b, dict):
                continue
            target = b.get("target")
            idx = b.get("index")
            answer = b.get("answer")
            if target not in ("practice", "relation"):
                continue
            if answer not in ("YES", "NO"):
                continue
            if not isinstance(idx, int):
                continue
            # Resolve the target index
            if target == "practice":
                if idx not in raw_to_final_idx:
                    continue  # referenced practice was dropped
                final_idx = raw_to_final_idx[idx]
            else:  # relation
                if idx not in raw_to_final_relation_idx:
                    continue  # referenced relation was dropped
                final_idx = raw_to_final_relation_idx[idx]
            valid_bindings.append(DraftCQBinding(
                target=target,
                index=final_idx,
                answer=answer,
            ))
        if not valid_bindings:
            unparsed_structures.append(UnparsedStructure(
                kind="conditional_question",
                detail=q_text.strip()[:120],
                reason="no valid bindings (all targets were dropped or invalid)",
            ))
            continue
        conditional_questions.append(DraftConditionalQuestion(
            question_text=q_text.strip(),
            bindings=valid_bindings,
        ))

    return AiTimelineDraftResponse(
        drafts=drafts,
        unparsed_segments=unparsed,
        skipped_duplicates=skipped,
        relations=relations,
        conditional_questions=conditional_questions,
        unparsed_structures=unparsed_structures,
    )
