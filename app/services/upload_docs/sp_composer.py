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

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from collections import defaultdict

from app.modules.advisory.models import (
    Element, Practice, PracticeL0, Relation, RelationType,
    SPRecommendation, Timeline,
)
from app.services.upload_docs.dedup_keys import (
    dedup_key_for_elements, dedup_key_for_lib_row,
)
from app.services.own_brand_matcher import (
    attach_brand_to_practice, match_brands_for_practice,
)
from app.services.relations import encode_role
from app.modules.sync.models import CoshCoreItem
from app.modules.upload_docs.models import SpecificProblemPractice
from app.services.cosh_options_view import (
    list_ai_concentrations, list_common_names_for_l2, list_formulations,
)
from app.services.l2_element_rules import L2_ELEMENT_RULES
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


async def _build_cosh_lookups(db: AsyncSession) -> dict[str, dict[str, str]]:
    """Return per-core-type name→cosh_id lookups, name lower-cased
    and trimmed. Used by _make_elements_for_practice to populate
    cosh_ref on Elements so the SP edit modal's Cosh-backed dropdowns
    pre-select correctly.

    Core_type plurals match the ones already in use by
    `/admin/upload-docs/compose` route (see Phase 1 memory for the
    singular-vs-plural debugging story).

    Also matches the normaliser's paren-code + NPK-ratio aliases:
      - Formulations like "Wettable Powder (WP)" also indexed under
        just "WP"
      - common_names_of_inputs like "N:P:K(19:19:19)" also indexed
        under "19:19:19"
    """
    import re as _re
    PAREN = _re.compile(r"\(([A-Za-z0-9\- ]{1,10})\)")
    NPK = _re.compile(r"[A-Za-z:]+\(([\d:\.]+)\)")

    def build(entries: list[tuple[str, dict]], *,
              expand_paren=False, expand_npk=False) -> dict[str, str]:
        out: dict[str, str] = {}
        for cosh_id, tr in entries:
            if not isinstance(tr, dict):
                continue
            name = (tr.get("en") or tr.get("English") or "").strip()
            if not name:
                continue
            out.setdefault(name.lower(), cosh_id)
            if expand_paren:
                m = PAREN.search(name)
                if m:
                    out.setdefault(m.group(1).strip().lower(), cosh_id)
            if expand_npk:
                m = NPK.search(name)
                if m:
                    out.setdefault(m.group(1).strip().lower(), cosh_id)
        return out

    async def fetch(core_type: str) -> list[tuple[str, dict]]:
        rows = (await db.execute(
            select(CoshCoreItem.cosh_id, CoshCoreItem.translations)
            .where(CoshCoreItem.core_type == core_type)
            .where(CoshCoreItem.status == "active")
        )).all()
        return [(r[0], r[1]) for r in rows]

    return {
        "common_name": build(
            await fetch("common_names_of_inputs"), expand_npk=True,
        ),
        "itk_name": build(await fetch("itk_data")),
        "formulation": build(
            await fetch("formulations"), expand_paren=True,
        ),
        "application_method": build(await fetch("application_methods")),
        "dosage_unit": build(await fetch("units_data")),
    }


async def _build_relations_for_timeline(
    db: AsyncSession,
    timeline_id: str,
    practice_meta: list[dict],
) -> None:
    """Materialise OR / AND Relations from the library rows' or_group /
    and_group ints, mapping each Practice's `relation_id` + `relation_role`.

    SE convention (settled Phase 1, confirmed again 2026-12-04):
      - OR GROUP: sequential ordinal within a RUN. A run of consecutive
        rows (in source-row order within a timing) with or_group values
        1, 2, 3, ..., N forms ONE OR group of N alternative members.
        or_group=0 (or blank) terminates a run; or_group=1 after a
        higher value implicitly ends the previous run and starts a
        new one. Each number is the member's ordinal, NOT a group ID.
      - AND GROUP: same number = same AND bundle (group ID semantics,
        NOT ordinal). Can coexist with an OR context ("combo-alternative"
        pattern: BT and Jaggery both OR=1 AND=1 means they're one
        combo as alternative 1 of an OR group).

    My first-cut relation code grouped by or_group NUMBER as if it
    were a group ID → Propineb (or=1) and Copper Oxychloride (or=2)
    at Anthracnose 5-10 days got filed as two separate degenerate
    groups of one, neither becoming a Relation. Fixed here by
    walking runs.

    `practice_meta` is in the frontend's practice_ids order, which
    reflects the library backend's (problem, timing, stage_rank,
    source_row) ordering — so after dedup the surviving reps are in
    the right order for run detection.

    Role encoding per app/services/relations.py — PART_n__OPT_m__POS_p.
    """
    def _ag_of(m: dict) -> int:
        try:
            return int(m.get("and_group") or 0)
        except (TypeError, ValueError):
            return 0

    def _og_of(m: dict) -> int:
        try:
            return int(m.get("or_group") or 0)
        except (TypeError, ValueError):
            return 0

    # Walk in order, extract OR runs. A run is a maximal sequence of
    # consecutive members whose or_group is 1, 2, 3, ..., N.
    runs: list[list[dict]] = []
    current: list[dict] = []
    expected = 1
    for m in practice_meta:
        og = _og_of(m)
        if og == 0:
            # Terminator.
            if current:
                runs.append(current); current = []; expected = 1
            continue
        if og == 1 and current:
            # Reset to 1 after any prior value → close previous run,
            # start fresh with this as the new run's first member.
            runs.append(current); current = []; expected = 1
        if og == expected:
            current.append(m)
            expected += 1
        else:
            # Broken sequence (gap / dup / decrease). Close whatever
            # we have; treat this row as standalone for now.
            if current:
                runs.append(current); current = []; expected = 1
    if current:
        runs.append(current)

    # Track which practices are "claimed" by an OR relation so pure
    # AND bundles only cover the remainder.
    or_claimed_ids: set[str] = set()

    for run in runs:
        if len(run) < 2:
            # Degenerate — one alt with no partners. Caller decided
            # earlier (Phase 1) that or_group=1 alone should've been
            # or_group=0; we don't create a relation, just let it
            # render as a standalone practice.
            continue

        # Within the run, AND-bundle members (same and_group ≥ 1)
        # collapse into a single option. and_group=0 members each
        # stand as their own option. Order of options follows first
        # appearance of each distinct and_group / each standalone.
        options: list[list[dict]] = []
        and_to_opt_idx: dict[int, int] = {}
        for m in run:
            ag = _ag_of(m)
            if ag >= 1 and ag in and_to_opt_idx:
                options[and_to_opt_idx[ag]].append(m)
            else:
                options.append([m])
                if ag >= 1:
                    and_to_opt_idx[ag] = len(options) - 1

        if len(options) < 2:
            # The whole run turned out to be one AND bundle — not
            # really an OR relation, more a pure AND. Skip here;
            # the pure-AND pass below will catch it.
            continue

        rel = Relation(
            timeline_id=timeline_id,
            relation_type=RelationType.OR,
        )
        db.add(rel)
        await db.flush()

        for opt_idx, positions in enumerate(options, start=1):
            for pos_idx, m in enumerate(positions, start=1):
                m["practice"].relation_id = rel.id
                m["practice"].relation_role = encode_role(
                    part=1, option=opt_idx, position=pos_idx,
                )
                or_claimed_ids.add(m["practice"].id)

    # Pure AND relations: members with and_group ≥ 1 that aren't
    # already captured by an OR relation. Grouped by and_group
    # number (ID semantics).
    and_groups: dict[int, list[dict]] = defaultdict(list)
    for m in practice_meta:
        ag = _ag_of(m)
        if ag >= 1 and m["practice"].id not in or_claimed_ids:
            and_groups[ag].append(m)

    for ag, members in and_groups.items():
        if len(members) < 2:
            continue
        rel = Relation(
            timeline_id=timeline_id,
            relation_type=RelationType.AND,
        )
        db.add(rel)
        await db.flush()
        for pos_idx, m in enumerate(members, start=1):
            m["practice"].relation_id = rel.id
            m["practice"].relation_role = encode_role(
                part=1, option=1, position=pos_idx,
            )


async def _build_l2_common_name_lookup(
    db: AsyncSession, l2_types: set[str],
) -> dict[str, list[dict]]:
    """For each L2 type, return the actual eligibility-list of
    common_names that this L2's dropdown shows. Needed because some
    L2s (BOTANICAL_PESTICIDES, MICROBIAL_PESTICIDES, etc.) don't
    carry the bare common_name — they only list variants like
    'Azadirachtin 1 EC', 'Azadirachtin 0.03 EC', ... Composing with
    the bare cosh_ref produces an empty dropdown even though the
    name clearly exists in Cosh.
    """
    out: dict[str, list[dict]] = {}
    for l2 in l2_types:
        if not l2:
            continue
        try:
            opts = await list_common_names_for_l2(db, l2_type=l2)
        except Exception:
            opts = []
        out[l2] = opts
    return out


def _resolve_common_name_for_l2(
    l2_options: list[dict],
    common_name_text: str,
    ai_text: Optional[str],
    formulation_text: Optional[str],
    bare_cosh_id: Optional[str],
) -> Optional[str]:
    """Pick the best cosh_id from the L2's eligibility list for the
    SA library row's (common_name, AI, formulation) triplet.

    Strategy:
      1. If the bare cosh_id is in the eligibility list, use it (works
         for L2s like CHEMICAL_PESTICIDES where the bare name IS the
         eligibility entry).
      2. Otherwise try to match a variant constructed from
         "{common_name} {ai} {formulation}" (e.g. "Azadirachtin 1 EC").
      3. If that doesn't match exactly, fall back to the first variant
         whose name starts with the common_name AND contains both the
         AI token and the formulation token.
      4. Otherwise None.
    """
    if not l2_options:
        return None
    opt_by_id = {o["cosh_id"]: o for o in l2_options}
    # (1) Bare passes eligibility?
    if bare_cosh_id and bare_cosh_id in opt_by_id:
        return bare_cosh_id

    cn_lower = common_name_text.strip().lower()
    ai_lower = (ai_text or "").strip().lower()
    form_lower = (formulation_text or "").strip().lower()

    # (2) Exact "Name AI Formulation" construction.
    if ai_lower and form_lower:
        needle = f"{cn_lower} {ai_lower} {form_lower}"
        for o in l2_options:
            if (o.get("name") or "").strip().lower() == needle:
                return o["cosh_id"]

    # (3) Partial match — name startswith common_name AND contains
    # both AI and formulation tokens.
    if ai_lower and form_lower:
        for o in l2_options:
            name = (o.get("name") or "").strip().lower()
            if name.startswith(cn_lower) and ai_lower in name and form_lower in name:
                return o["cosh_id"]

    # (4) No luck.
    return None


async def _build_ai_lookup_for_common_names(
    db: AsyncSession,
    common_name_cosh_ids: set[str],
    l2_type: str = "CHEMICAL_PESTICIDES",
) -> dict[tuple[str, str], str]:
    """AI concentration cosh_ids are SCOPED per common_name (unlike
    the global formulations core). Call the cascade endpoint once per
    distinct common_name to build a {(cn_cosh_id, ai_name_lower):
    ai_cosh_id} lookup.

    Why this matters (2026-12-04 bug): the SP edit modal has an
    AI ↔ Formulation cross-filter that passes the current AI as a
    `ai_concentration=X` query param on the formulation cascade. If
    X is the raw text "10.26" (not a cosh_id), the backend filter
    returns an empty formulation list → the modal's auto-clear rule
    wipes our FORMULATION cosh_ref → user sees blank. Resolving AI
    to its real cosh_id up front avoids the whole mess.
    """
    out: dict[tuple[str, str], str] = {}
    for cn_id in common_name_cosh_ids:
        if not cn_id:
            continue
        opts = await list_ai_concentrations(
            db, common_name_cosh_id=cn_id,
            trade_name_cosh_id=None, l2_type=l2_type,
            formulation_cosh_id=None,
        )
        for o in opts:
            name = (o.get("name") or "").strip().lower()
            if not name:
                continue
            # Index under both the raw lowercased name AND the
            # numeric-normalized form, so a CIBRC-side "04.90" still
            # finds a Cosh-side "4.9" (user caught 2026-12-09). Combo
            # AIs like "5 + 40" fall through to the raw key.
            out[(cn_id, name)] = o["cosh_id"]
            norm = _normalize_ai_text(name)
            if norm and norm != name:
                out.setdefault((cn_id, norm), o["cosh_id"])
    return out


def _normalize_ai_text(s: Optional[str]) -> str:
    """Canonicalise an AI-concentration display string for matching.

    Numeric values: parse as float, strip trailing zeros + leading
    zeros. `"04.90"` → `"4.9"`, `"5"` → `"5"`, `"5.00"` → `"5"`.
    Anything that doesn't parse (combo AIs like `"5 + 40"`,
    unknowns) returns the raw stripped-lower form so the caller can
    still attempt a literal match.
    """
    if not s:
        return ""
    raw = s.strip().lower()
    try:
        f = float(raw)
    except (TypeError, ValueError):
        return raw
    if f == int(f):
        return str(int(f))
    return f"{f:g}"


def _ws_collapse(s: str) -> str:
    """Lowercase + strip + collapse internal whitespace to nothing.

    Used by the Cosh biological_names resolver to tolerate agri-team
    vs Cosh spacing drift: `Mealy Bug` ↔ `Mealybug`, `Catface` ↔
    `Cat Face`, `Sunscald` ↔ `Sun Scald`. Collapses ONLY whitespace
    (not hyphens or other punctuation) so we don't accidentally merge
    entries that are legitimately distinct.
    """
    return "".join(s.strip().lower().split())


async def _resolve_problem_cosh_id(
    db: AsyncSession, crop_name_en: str, problem_name: str,
) -> Optional[str]:
    """Look up a Cosh biological_names entry matching
    "{crop_name_en} - {problem_name}". Returns the Cosh id or None.

    `biological_names` is the core_type that actually carries the
    "crop + problem" composite (confirmed on staging 2026-12-01 —
    e.g. "Sweet Corn - Leaf Blight", "Tomato - Aphid").

    Three layers of tolerance (2026-12-09, after agri team's current
    Tomato library carried 7 problem names that weren't exact Cosh
    matches; see MEMORY `project_pest_alias_shared_module_2026_12_09`):

    1. **Pest alias rewrite** via the shared `pest_aliases.resolve_pest`
       facade — turns `Mosaic Virus` into `Mosaic Disease`,
       `Leaf Curl Virus` into `Tomato Yellow Leaf Curl Virus`, etc.
       Same dicts the Crop Health + CIBRC normalisers use at upload
       time, so already-published library rows benefit without a
       re-upload.

    2. **Whitespace-collapse match** — case-insensitive + strip +
       collapse internal whitespace. Catches `Mealy Bug` ↔ `Mealybug`,
       `Catface` ↔ `Cat Face`, `Sunscald` ↔ `Sun Scald`.

    3. **Slash-form synonym tolerance** — Cosh encodes synonym pairs
       as slash-separated names in the problem part (e.g.
       `Tomato - Root Grub/White Grub`). We split on `/` on both
       sides and match on any alternate overlap.
    """
    from app.services.upload_docs.pest_aliases import resolve_pest

    # Candidate problem names: raw + alias-rewritten. Include both so
    # we try whatever the library row has AND the canonical form.
    raw_problem = (problem_name or "").strip()
    alias_result = resolve_pest(crop_name_en or "", raw_problem)
    candidate_problems: list[str] = [raw_problem]
    if alias_result.rule is not None:
        for c in alias_result.canonical_pests:
            if c and c not in candidate_problems:
                candidate_problems.append(c)

    needle_crop = _ws_collapse(crop_name_en or "")

    # Build the set of alphanumeric-only alternates for each candidate.
    needle_alts: set[str] = set()
    for cp in candidate_problems:
        for part in cp.split("/"):
            key = _ws_collapse(part)
            if key:
                needle_alts.add(key)

    rows = (await db.execute(
        select(CoshCoreItem.cosh_id, CoshCoreItem.translations)
        .where(CoshCoreItem.core_type == "biological_names")
        .where(CoshCoreItem.status == "active")
    )).all()
    for cosh_id, tr in rows:
        if not isinstance(tr, dict):
            continue
        en = (tr.get("en") or tr.get("English") or "").strip()
        if not en:
            continue
        en_l = en.lower()
        # Expect "{crop} - {problem}"; fall back to whole-string match
        # for entries that don't follow the composite convention.
        if " - " not in en_l:
            if _ws_collapse(en) == needle_crop + next(iter(needle_alts), ""):
                return cosh_id
            continue
        en_crop, en_problem = en.split(" - ", 1)
        if _ws_collapse(en_crop) != needle_crop:
            continue
        en_alts = {
            _ws_collapse(p) for p in en_problem.split("/") if p.strip()
        }
        if en_alts & needle_alts:
            return cosh_id
    return None


def _make_elements_for_practice(
    lib: SpecificProblemPractice,
    l2_id: Optional[str],
    cosh_lookups: dict[str, dict[str, str]],
    ai_lookup: dict[tuple[str, str], str],
    l2_common_name_options: list[dict],
) -> list[Element]:
    """Build Element rows from a library practice, mapped to the
    canonical element_type names the L2 spec expects.

    Discovered 2026-12-04 (bug): my first pass wrote element_type
    "DESCRIPTION" and "COMMON_NAME" blindly, but the L2 spec expects:
      - ITKS L2 → ITK_NAME (not COMMON_NAME)
      - GENERAL_INSTRUCTIONS L2 → TITLE + INSTRUCTIONS (not DESCRIPTION)
      - Pesticide/fertilizer L2s → COMMON_NAME + INSTRUCTIONS (not
        DESCRIPTION)
    Fields not in the L2 spec are silently skipped — they'd be
    rejected by the modal's L2 validator anyway.

    Also: Cosh-backed dropdowns (COMMON_NAME, ITK_NAME, FORMULATION,
    APPLICATION_METHOD, DOSAGE_UNIT) need `cosh_ref` populated or
    the modal's `<select value={cosh_ref || value}>` renders blank
    because the option values are cosh_ids, not display text. We
    resolve via the pre-built name→id lookups passed in from the
    router.

    `cosh_lookups` shape:
      {
        "common_name": {"cyantraniliprole": "<cosh_id>", ...},
        "itk_name":     {"chilli-ginger-garlic extracts": "<cosh_id>", ...},
        "formulation":  {"od": "<cosh_id>", "wettable powder (wp)": "<cosh_id>", ...},
        "application_method": {"foliar spray": "<cosh_id>", ...},
        "dosage_unit":  {"ml/l": "<cosh_id>", ...},
      }
    All keys lowercased + trimmed. Lookup returns None if unresolved;
    element still stored with its raw value so the SE sees + can
    manually re-pick in the modal.

    OR_GROUP / AND_GROUP elements NOT persisted (per Phase 3 rework
    decision — group semantics are per-stage and don't survive
    the collapse).
    """
    spec = L2_ELEMENT_RULES.get(l2_id) if l2_id else None
    spec_field_names = {f.name for f in spec.fields} if spec else None

    els: list[Element] = []
    order = 0

    def add(element_type: str, value: Optional[str], cosh_ref: Optional[str] = None) -> None:
        nonlocal order
        if not value and not cosh_ref:
            return
        # If we have an L2 spec, only emit fields the spec accepts.
        # Without a spec (unresolved L2 — rare), emit everything the
        # library has so nothing's lost.
        if spec_field_names is not None and element_type not in spec_field_names:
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
        return cosh_lookups.get(bucket, {}).get(text.strip().lower())

    # ── Name field: ITK_NAME for ITKs, COMMON_NAME for everything else
    if lib.common_name_of_input:
        # The L2 spec tells us which name field applies.
        if spec_field_names and "ITK_NAME" in spec_field_names:
            add("ITK_NAME", lib.common_name_of_input,
                cosh_ref=lookup("itk_name", lib.common_name_of_input))
        else:
            # Prefer the L2 eligibility list over the flat common_name
            # lookup: some L2s (BOTANICAL/MICROBIAL pesticides) carry
            # variant-named entries ("Azadirachtin 1 EC") rather than
            # bare common_names, and the bare cosh_ref would render as
            # a blank dropdown. _resolve_common_name_for_l2 picks the
            # variant matching the row's AI + formulation.
            bare_id = lookup("common_name", lib.common_name_of_input)
            cn_ref = _resolve_common_name_for_l2(
                l2_common_name_options,
                lib.common_name_of_input,
                lib.ai_concentration,
                lib.formulation_type,
                bare_id,
            ) or bare_id
            add("COMMON_NAME", lib.common_name_of_input, cosh_ref=cn_ref)

    # ── AI concentration. Scoped per common_name — look up the
    # cosh_id via ai_lookup keyed on (common_name_cosh_id, ai_text).
    # Critical: must set cosh_ref here (not just value), because the
    # modal's AI ↔ Formulation cross-filter passes this value as a
    # `ai_concentration=X` query param on the formulation cascade,
    # which expects a cosh_id. If it's raw text, cascade returns
    # empty → formulation cosh_ref gets cleared → user sees blank.
    if lib.ai_concentration:
        ai_cn_id = None
        if lib.common_name_of_input:
            ai_cn_id = cosh_lookups.get("common_name", {}).get(
                lib.common_name_of_input.strip().lower()
            )
        ai_ref = ai_lookup.get(
            (ai_cn_id or "", lib.ai_concentration.strip().lower())
        ) if ai_cn_id else None
        add("AI_CONCENTRATION", lib.ai_concentration, cosh_ref=ai_ref)

    # ── Formulation. Two shapes exist across L2s:
    #     - FORMULATION (cosh-backed) on CHEMICAL_PESTICIDES etc.
    #     - FORMULATION_AI_CONC (free textbox) on MICROBIAL/
    #       BOTANICAL_PESTICIDES — combines formulation + AI as
    #       one string.
    if lib.formulation_type:
        add("FORMULATION", lib.formulation_type,
            cosh_ref=lookup("formulation", lib.formulation_type))
    # Textbox variant — concatenate formulation + AI into one display
    # string. Only emits when the L2 spec has FORMULATION_AI_CONC.
    if lib.formulation_type or lib.ai_concentration:
        parts = [p for p in (lib.formulation_type, lib.ai_concentration) if p]
        add("FORMULATION_AI_CONC", " · ".join(parts))

    # ── Dosage + dosage unit
    if lib.dosage_qty:
        add("DOSAGE", lib.dosage_qty)
    if lib.dosage_unit:
        add("DOSAGE_UNIT", lib.dosage_unit,
            cosh_ref=lookup("dosage_unit", lib.dosage_unit))

    # ── Application method
    if lib.application_method:
        add("APPLICATION_METHOD", lib.application_method,
            cosh_ref=lookup("application_method", lib.application_method))

    # ── Free text — depends on L0 bucket + L2 spec
    if lib.l0 == "General Information":
        # GENERAL_INSTRUCTIONS spec has TITLE (mandatory) + optional
        # INSTRUCTIONS. Library's general_information is the prose —
        # put a short snippet in TITLE and the full text in
        # INSTRUCTIONS so both are seeded.
        gi = lib.general_information or ""
        if gi:
            # First 60 chars as a summary title; full text in body.
            title = gi if len(gi) <= 60 else gi[:57].rstrip() + "…"
            add("TITLE", title)
            add("INSTRUCTIONS", gi)
    else:
        add("INSTRUCTIONS", lib.instructions)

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
            "blocked_by_active": [{problem_name, active_sp_id}, ...],
        }

    `blocked_by_active` entries flag problems whose latest SpRec is
    ACTIVE and has no corresponding DRAFT — SE must call
    `clone-to-draft` on the active_sp_id before re-composing. See
    `router.py::clone_client_sp_to_draft`.
    """
    created: list[dict] = []
    unresolved: list[str] = []
    blocked_by_active: list[dict] = []
    needs_brand_choice: list[dict] = []
    totals = {"recommendations": 0, "timelines": 0, "practices": 0}

    # Collect all library practice ids up-front so we can bulk-fetch.
    all_lib_ids: set[str] = set()
    for p in problems:
        for s in p.get("stages", []):
            for t in s.get("timings", []):
                for pid in t.get("practice_ids", []):
                    all_lib_ids.add(pid)
    if not all_lib_ids:
        return {
            "created": created,
            "unresolved_problems": unresolved,
            "blocked_by_active": blocked_by_active,
            "needs_brand_choice": needs_brand_choice,
            "totals": totals,
        }

    lib_by_id: dict[str, SpecificProblemPractice] = {
        r.id: r for r in (await db.execute(
            select(SpecificProblemPractice).where(
                SpecificProblemPractice.id.in_(all_lib_ids),
            )
        )).scalars().all()
    }

    # Pre-build Cosh name→id lookups once per compose. The modal's
    # Cosh-backed dropdowns bind to cosh_id values; without this
    # resolution the elements would store only free-text values and
    # the dropdowns would render blank at edit time.
    cosh_lookups = await _build_cosh_lookups(db)

    # Per-L2 common-name eligibility list. Some L2s (BOTANICAL_PESTICIDES,
    # MICROBIAL_PESTICIDES) carry variant-named common_names like
    # "Azadirachtin 1 EC" rather than the bare "Azadirachtin" — the
    # dropdown only shows variants. We need to pick the variant
    # matching the library row's AI + formulation at compose time or
    # the modal's Common Name dropdown renders blank.
    l2_types_needed: set[str] = set()
    for lib in lib_by_id.values():
        l0 = _L0_MAP.get(lib.l0 or "", PracticeL0.INPUT)
        _, l2_id = _resolve_l1_l2(l0, lib.l1, lib.l2)
        if l2_id:
            l2_types_needed.add(l2_id)
    l2_cn_lookup = await _build_l2_common_name_lookup(db, l2_types_needed)

    # AI concentrations are scoped per common_name. Collect every
    # distinct common_name we're going to need, then batch-call the
    # cascade once per name. Avoids the modal's AI ↔ Formulation
    # cross-filter wiping our FORMULATION cosh_ref on load.
    cn_cosh_ids_needed: set[str] = set()
    for lib in lib_by_id.values():
        if lib.common_name_of_input:
            cn_id = cosh_lookups["common_name"].get(
                lib.common_name_of_input.strip().lower()
            )
            if cn_id:
                cn_cosh_ids_needed.add(cn_id)
    ai_lookup = await _build_ai_lookup_for_common_names(
        db, cn_cosh_ids_needed,
    )

    # Phase 5 Phase 2 Chunk H (2026-12-09) — fetch the client's
    # lock_recommended_brands toggle once per compose batch. Threaded
    # into every attach_brand_to_practice call so Recommended-source
    # attaches honour the per-client toggle, Own-source attaches
    # always lock.
    from app.modules.clients.models import Client as _Client
    _client_row = (await db.execute(
        select(_Client.lock_recommended_brands).where(_Client.id == client_id)
    )).scalar_one_or_none()
    lock_recommended = bool(_client_row)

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

        # Find-or-create the DRAFT SpRec for (client, crop, problem).
        # Earlier behaviour was "always create new DRAFT" — that broke
        # the moment two picker sources (Advisory Library + CIBRC
        # Label Claim) wanted to co-exist for the same (client, crop,
        # problem). With find-or-create, both composers converge on
        # the same SpRec and the SP display page sees the complete
        # picture. User audit 2026-12-07.
        #
        # 2026-12-08 audit: if no DRAFT exists but an ACTIVE does, the
        # compose must NOT silently create a new v=1 DRAFT — doing so
        # (plus a subsequent publish) would replace the live advisory
        # with a tiny new one. Instead, surface the block via
        # `blocked_by_active` and let the frontend route the SE through
        # `clone-to-draft` to start a new version.
        sp = (await db.execute(
            select(SPRecommendation).where(
                SPRecommendation.client_id == client_id,
                SPRecommendation.crop_cosh_id == crop_cosh_id,
                SPRecommendation.specific_problem_cosh_id == problem_cosh_id,
                SPRecommendation.status == "DRAFT",
            ).order_by(desc(SPRecommendation.created_at)).limit(1)
        )).scalars().first()
        if sp is None:
            # Check for an ACTIVE row in the lineage before creating fresh.
            active_sp = (await db.execute(
                select(SPRecommendation).where(
                    SPRecommendation.client_id == client_id,
                    SPRecommendation.crop_cosh_id == crop_cosh_id,
                    SPRecommendation.specific_problem_cosh_id == problem_cosh_id,
                    SPRecommendation.status == "ACTIVE",
                ).limit(1)
            )).scalars().first()
            if active_sp is not None:
                blocked_by_active.append({
                    "problem_name": problem_name,
                    "problem_cosh_id": problem_cosh_id,
                    "active_sp_id": active_sp.id,
                })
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
            # Find-or-create Timeline for this (sp, timing). Earlier
            # behaviour was always-create, which would produce two
            # "0 to 5 days" bands when Label Claim and Advisory Library
            # both target the same timing on the same SpRec. User
            # audit 2026-12-07.
            tl = (await db.execute(
                select(Timeline).where(
                    Timeline.sp_recommendation_id == sp.id,
                    Timeline.name == timing,
                ).limit(1)
            )).scalars().first()
            if tl is None:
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
                existing_keys: set[tuple] = set()
            else:
                # Dedup against Practices already in this Timeline.
                # Scenario (2026-12-08 audit): SE re-composes the same
                # library picks (e.g. first as individuals, then with OR
                # ticked); without this filter, each re-compose stacked
                # another full set into the Timeline. Mirrors the pattern
                # the Label Claim composer uses.
                existing_practices = (await db.execute(
                    select(Practice).where(Practice.timeline_id == tl.id)
                )).scalars().all()
                existing_keys = set()
                if existing_practices:
                    pr_ids = [p.id for p in existing_practices]
                    rows = (await db.execute(
                        select(Element).where(Element.practice_id.in_(pr_ids))
                    )).scalars().all()
                    els_by_p: dict[str, dict[str, str]] = defaultdict(dict)
                    for el in rows:
                        if el.element_type not in els_by_p[el.practice_id]:
                            els_by_p[el.practice_id][el.element_type] = el.value or ""
                    for pr in existing_practices:
                        existing_keys.add(
                            dedup_key_for_elements(
                                pr.l0_type, els_by_p.get(pr.id, {}),
                            )
                        )
            # Track per-practice metadata so we can build OR/AND
            # Relations after all Practice rows for this timeline
            # are in the session.
            tl_practice_meta: list[dict] = []
            # Starting display_order for new practices — if Timeline
            # was found-not-created, respect the existing max+1 so new
            # picks sort after existing ones instead of colliding.
            existing_max_order = (await db.execute(
                select(Practice.display_order)
                .where(Practice.timeline_id == tl.id)
                .order_by(desc(Practice.display_order)).limit(1)
            )).scalar_one_or_none()
            base_order = (existing_max_order or -1) + 1
            order_offset = 0
            for pid in uniq_pids:
                lib = lib_by_id.get(pid)
                if lib is None:
                    continue
                # Cross-call dedup: skip picks already represented in
                # this Timeline. Also registers the key so a same-call
                # repeat (unlikely after _dedup_sig) still dedups.
                key = dedup_key_for_lib_row(
                    l0_label=lib.l0,
                    common_name_of_input=lib.common_name_of_input,
                    ai_concentration=lib.ai_concentration,
                    formulation_type=lib.formulation_type,
                    application_method=lib.application_method,
                    general_information=lib.general_information,
                )
                if key in existing_keys:
                    continue
                existing_keys.add(key)
                l0 = _L0_MAP.get(lib.l0 or "", PracticeL0.INPUT)
                # Map library's label text → canonical taxonomy IDs so
                # the SP edit modal can pre-fill the L1/L2 dropdowns.
                l1_id, l2_id = _resolve_l1_l2(l0, lib.l1, lib.l2)
                practice = Practice(
                    timeline_id=tl.id,
                    l0_type=l0,
                    l1_type=l1_id,
                    l2_type=l2_id,
                    display_order=base_order + order_offset,
                    source="ADVISORY_LIBRARY",
                )
                db.add(practice)
                await db.flush()
                for el in _make_elements_for_practice(
                    lib, l2_id, cosh_lookups, ai_lookup,
                    l2_cn_lookup.get(l2_id or "", []) if l2_id else [],
                ):
                    el.practice_id = practice.id
                    db.add(el)
                # Phase 5 Chunk D (2026-12-09) — Own Brand auto-attach.
                # Resolve the practice's (common_name, ai, formulation)
                # cosh_ids from the library row + the cascaded lookups,
                # then try to match against the Client's Own Brands.
                # Scope: INPUT L0 only (Phase 1). Behaviour per match
                # count: 0 → no attach · 1 → attach immediately · >1 →
                # add to needs_brand_choice for sync SE resolution.
                if l0 == PracticeL0.INPUT:
                    cn_text = (lib.common_name_of_input or "").strip().lower()
                    ai_text = _normalize_ai_text(lib.ai_concentration)
                    form_text = (lib.formulation_type or "").strip().lower()
                    cn_cosh_id = cosh_lookups.get("common_name", {}).get(cn_text) if cn_text else None
                    ai_cosh_id = ai_lookup.get((cn_cosh_id or "", ai_text)) if (cn_cosh_id and ai_text) else None
                    form_cosh_id = cosh_lookups.get("formulation", {}).get(form_text) if form_text else None
                    matches = await match_brands_for_practice(
                        db,
                        client_id=client_id,
                        l2_type=l2_id,
                        common_name_cosh_id=cn_cosh_id,
                        ai_cosh_id=ai_cosh_id,
                        formulation_cosh_id=form_cosh_id,
                    )
                    if len(matches) == 1:
                        await attach_brand_to_practice(
                            db, practice=practice, brand=matches[0],
                            lock_recommended=lock_recommended,
                        )
                    elif len(matches) > 1:
                        needs_brand_choice.append({
                            "practice_id": practice.id,
                            "sp_id": sp.id,
                            "problem_name": problem_name,
                            "timeline": timing,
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
                                for m in matches
                            ],
                        })
                tl_practice_meta.append({
                    "practice": practice,
                    "or_group": lib.or_group,
                    "and_group": lib.and_group,
                })
                order_offset += 1
                pr_count += 1
            # Build OR / AND Relations from library group memberships.
            # Must run AFTER all Practice rows are flushed (relations
            # reference practice ids). Mutates practice.relation_id +
            # relation_role in-place; the surrounding commit catches them.
            await _build_relations_for_timeline(
                db, tl.id, tl_practice_meta,
            )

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
        "blocked_by_active": blocked_by_active,
        "needs_brand_choice": needs_brand_choice,
        "totals": totals,
    }
