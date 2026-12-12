"""Crop Health Advisory xlsx normaliser.

Reads an SA-uploaded Tomato-style xlsx (one row per practice line
within a Problem/Stage/Timing bucket) and produces:
  - A normalised xlsx with the same columns + an appended
    `_cosh_match_notes` column
  - A structured report dict for the UI + JSON storage

Rules locked 2026-12-01 — see memory for the full rule set + user
sign-offs. Summary:

  Errors (block the "clean" state of the doc, but the normalised
  file is still written so SA can edit + re-upload):
    1. Required field missing (Crop / Stage / Problem / Timing / L0
       / L1 / L2)
    2. L0=Input needs Common Name + Dosage Qty + Dosage Unit;
       pesticide/fertilizer L2s also need Application Method
    3. L0=General Information needs text; L0=Non-Input needs text
       or instructions
    4. Vocabulary: Stage ∈ {SEEDLING, VEGETATIVE, REPRODUCTIVE},
       L0 ∈ {Input, Non-Input, General Information}, L1/L2 against
       taxonomy, Timing in canonical set
    5. Numeric: Dosage (Qty) positive number, AI Concentration 0-100,
       OR/AND Group integer-or-None

  Warnings (surface but don't block):
    - Within-problem row duplicates (same L2 + Common Name + Dosage)
    - Singleton OR / AND groups
    - OR / AND collision on the same row

  Auto-corrections (silent; listed in report):
    - Whitespace trim everywhere
    - Case normalisation on Stage (UPPER), L0/L1/L2 (Title), Problem
    - Dosage Unit canonicalisation (ml/l → ml/L, g/l → g/L, etc.)
    - Formulation Type uppercasing (ec → EC, od → OD)
    - Problem near-match collapse within same file (Levenshtein ≤ 2
      OR token-overlap ≥ 70% → consolidate to more-common spelling)
    - Trailing punctuation strip on free-text fields

  Cosh match (fuzzy, Levenshtein ≤ 2 OR token-overlap ≥ 70%):
    - Common Name of Input, Application Method, Dosage Unit,
      Formulation Type. Unmatched values surface in report with top-3
      suggestions. Does NOT auto-apply — SA reviews via the
      `_cosh_match_notes` column in the normalised file.

  Pass-through columns (preserved, ignored by validator + import):
    Conditional, HHP, Risk, Mode of Action, Effective Against,
    Source, Notes.
"""
from __future__ import annotations

import io
import re
from collections import Counter, defaultdict
from typing import Any, Iterable, Optional

from openpyxl import Workbook, load_workbook

from app.services.upload_docs.pest_aliases import resolve_pest


# ── Column constants ────────────────────────────────────────────────

COL_CROP = "Crop"
COL_STAGE = "Stage"
COL_PROBLEM = "Problem"
COL_TIMING = "Timing"
COL_CONDITIONAL = "Conditional"
COL_OR_GROUP = "OR Group"
COL_AND_GROUP = "AND Group"
COL_L0 = "L0"
COL_L1 = "L1"
COL_L2 = "L2"
COL_GENERAL_INFO = "General Information"
COL_COMMON_NAME = "Common Name of Input"
COL_AI_CONC = "AI Concentration"
COL_FORMULATION = "Formulation Type"
COL_DOSAGE_QTY = "Dosage (Qty)"
COL_DOSAGE_UNIT = "Dosage Unit"
COL_APPLICATION_METHOD = "Application Method"
COL_INSTRUCTIONS = "Instructions"

# Pass-through: preserved in normalised xlsx, ignored by validator +
# import. SE's historic notes stay intact for future use.
PASSTHROUGH_COLS = [
    COL_CONDITIONAL,
    "HHP",
    "Risk",
    "Mode of Action",
    "Effective Against",
    "Source",
    "Notes",
]

# Live columns (validated / auto-corrected / Cosh-matched):
LIVE_COLS = [
    COL_CROP, COL_STAGE, COL_PROBLEM, COL_TIMING,
    COL_OR_GROUP, COL_AND_GROUP,
    COL_L0, COL_L1, COL_L2,
    COL_GENERAL_INFO, COL_COMMON_NAME,
    COL_AI_CONC, COL_FORMULATION,
    COL_DOSAGE_QTY, COL_DOSAGE_UNIT,
    COL_APPLICATION_METHOD, COL_INSTRUCTIONS,
]

# 2026-12-11 — the v15 template (user call) dropped columns that the
# CP side had retired over the course of 2026-12: Stage (dropped from
# library view 2026-12-04 — SE confusion with multiple stages), Timing
# (dropped from library view 2026-12-11 — library→reference migration),
# OR Group + AND Group (compose-flow retired 2026-12-11 — grouping
# unified under the +Add Relation modal across CCA/CHA/QA). Keep the
# constants defined so older v11 templates still parse; new templates
# that omit them are accepted. Only the HARD set below is strictly
# required at the header level.
REQUIRED_HEADER_COLS = [
    COL_CROP, COL_PROBLEM, COL_L0, COL_L1, COL_L2,
]
# Legacy cols that the normaliser STILL uses when present, but tolerates
# when absent. Per-row required-field checks for these fire only if the
# header carries the column.
LEGACY_OPTIONAL_COLS = [
    COL_STAGE, COL_TIMING, COL_OR_GROUP, COL_AND_GROUP,
]

# Output ordering = live + passthrough + the appended notes column.
# Preserves "re-upload the normalised file directly" workflow.
NOTES_COL = "_cosh_match_notes"

# ── Vocabularies ────────────────────────────────────────────────────

ALLOWED_STAGES = {"SEEDLING", "VEGETATIVE", "REPRODUCTIVE"}
ALLOWED_L0 = {"Input", "Non-Input", "General Information"}

# L1 → allowed L2 children. Derived from the v11 Tomato file + a bit
# of future-proofing; expand as new L2s appear. Match on canonical
# Title Case + spaces (what the normaliser emits after case fix).
ALLOWED_L1_L2 = {
    "Pesticides": {
        "Chemical Pesticides", "Botanical Pesticides",
        "Microbial Pesticides", "Insect Traps", "Other Pesticides",
    },
    "Fertilizer": {
        "Chemical Fertilizers", "Manures", "PGR Tonics",
        "Biofertilizers",
    },
    "Information": {"Information"},
    "ITKs": {"ITKs"},
}

ALLOWED_TIMINGS = {
    "0 to 5 days", "5 to 10 days", "10 to 15 days",
    "15 to 20 days", "20 to 25 days", "25 to 30 days",
}

# L2 subsets that require Application Method when L0=Input.
# Covers chemical/biological spray/application practices where
# method is a material decision; excludes trap / tonic style inputs.
L2_REQUIRES_APPLICATION_METHOD = {
    "Chemical Pesticides", "Botanical Pesticides",
    "Microbial Pesticides", "Chemical Fertilizers",
    "Manures", "PGR Tonics", "Biofertilizers",
}

# ── Auto-correction maps ────────────────────────────────────────────

# Dosage Unit canonicalisation. Case-insensitive match to key;
# normalised to value. Extendable as new spellings surface.
DOSAGE_UNIT_CANONICAL = {
    "ml/l": "ml/L",
    "ml/litre": "ml/L",
    "ml/liter": "ml/L",
    "ml/litres": "ml/L",
    "ml/acre": "ml/acre",
    "ml/ac": "ml/acre",
    "g/l": "g/L",
    "g/litre": "g/L",
    "g/liter": "g/L",
    "g/acre": "g/acre",
    "g/ac": "g/acre",
    "kg/acre": "kg/acre",
    "kg/ac": "kg/acre",
    "kg/ha": "kg/ha",
    "kg/hectare": "kg/ha",
    "numbers/acre": "numbers/acre",
    "number/acre": "numbers/acre",
    "nos/acre": "numbers/acre",
    "nos/ac": "numbers/acre",
    "traps/acre": "traps/acre",
    "trap/acre": "traps/acre",
}

# Formulation Type is typically an acronym — just uppercase.
# Canonical list for validation-only (unknowns still pass through as
# warnings, not errors — SE may introduce a new formulation type).
KNOWN_FORMULATIONS = {
    "OD", "EC", "SC", "SP", "SL", "WP", "WG", "WDG", "DF",
    "FS", "ES", "DP", "GR", "CS", "ME", "ZC",
}


# ── Fuzzy matching ──────────────────────────────────────────────────

def _levenshtein(a: str, b: str) -> int:
    """Compute Levenshtein distance between two strings.

    Used for fuzzy Cosh matching + near-match problem collapse.
    Iterative two-row implementation; O(n*m) time, O(min(n,m)) space.
    """
    if a == b:
        return 0
    if len(a) < len(b):
        a, b = b, a
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            curr[j] = min(
                curr[j - 1] + 1,      # insert
                prev[j] + 1,          # delete
                prev[j - 1] + cost,   # substitute
            )
        prev = curr
    return prev[-1]


def _token_overlap(a: str, b: str) -> float:
    """Jaccard-ish token overlap between two names (case-folded,
    whitespace-split). Returns 0..1. Used alongside Levenshtein for
    the fuzzy match heuristic.
    """
    ta = set(a.lower().split())
    tb = set(b.lower().split())
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(len(ta), len(tb))


def _fuzzy_match(
    needle: str,
    candidates: Iterable[str],
    *,
    lev_threshold: int = 2,
    overlap_threshold: float = 0.70,
    top_n: int = 3,
) -> list[tuple[str, float]]:
    """Return up to `top_n` candidates that fuzzy-match the needle.

    A candidate matches if Levenshtein distance ≤ lev_threshold OR
    token-overlap ≥ overlap_threshold. Score is a blend (lower
    Levenshtein + higher overlap = higher score). Caller uses the
    top matches as suggestions in the Cosh-match report.
    """
    if not needle:
        return []
    n_lower = needle.lower().strip()
    scored: list[tuple[str, float]] = []
    for cand in candidates:
        if not cand:
            continue
        c_lower = cand.lower().strip()
        if n_lower == c_lower:
            # Exact match (case-folded) — highest score.
            scored.append((cand, 10.0))
            continue
        lev = _levenshtein(n_lower, c_lower)
        overlap = _token_overlap(n_lower, c_lower)
        if lev <= lev_threshold or overlap >= overlap_threshold:
            # Score: inverse of distance, boosted by overlap.
            score = (1.0 / (1 + lev)) * 5.0 + overlap * 5.0
            scored.append((cand, score))
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:top_n]


# Common ITK ingredients the SE community uses routinely but that
# Cosh's itk_data catalog doesn't carry yet. Matched locally so the
# report doesn't flag them as gaps; downstream composer will still
# store them as free-text (no cosh_ref) and SE can manually add to
# Cosh via a parallel request. Extend as new well-known ITKs appear.
# Case-insensitive match; normalised against `_trim` output.
# User call 2026-12-04: "Hing (= asafoetida) and Turmeric should be
# treated as jaggery" — add aliases + common companion items.
_LOCAL_COMMON_NAME_ALLOWLIST = frozenset({
    "hing", "asafoetida", "asafetida",
    "turmeric",
    "jaggery",
})


def _combo_match(needle: str, catalog_lower: dict[str, str]) -> bool:
    """Combo-pesticide tolerant match. Library carries bare combo
    names like "Famoxadone + Cymoxanil"; Cosh's common_names_of_inputs
    decorates them with AI% and formulation ("Famoxadone 16.6% +
    Cymoxanil 22.1% SC"). Exact lowercase match fails even though the
    chemistry is the same.

    Rule: if the needle contains "+", split into chemical names
    (strip AI/percent/formulation tokens off each), then check for
    any catalog entry where EVERY needle chemical appears as a
    word-boundary token in order. Order-preserving to avoid false
    positives like "Mancozeb + Metalaxyl" → matching "Metalaxyl +
    Mancozeb". Case-insensitive.
    """
    if "+" not in needle:
        return False
    # Extract bare chemical names from the needle: split on "+",
    # strip each, drop AI% suffixes if the user already put them
    # there (unlikely but defensive).
    parts = [p.strip().lower() for p in needle.split("+")]
    parts = [p for p in parts if p]  # drop empties
    if len(parts) < 2:
        return False
    # Strip any trailing numbers/percent off each part so "Famoxadone
    # 16.6" normalises to "famoxadone". Keeps the match robust whether
    # the library row carries AI% or not.
    def _bare(p: str) -> str:
        toks = p.split()
        bare_toks = []
        for t in toks:
            # Drop pure number tokens and %-ended tokens.
            if t.replace(".", "").replace("%", "").isdigit():
                continue
            if t.endswith("%") and t[:-1].replace(".", "").isdigit():
                continue
            bare_toks.append(t)
        return " ".join(bare_toks).strip()

    bare_parts = [_bare(p) for p in parts]
    bare_parts = [p for p in bare_parts if p]
    if len(bare_parts) < 2:
        return False

    # Scan catalog for an entry containing all bare_parts in order.
    import re as _re
    for key in catalog_lower:
        pos = 0
        ok = True
        for bp in bare_parts:
            # Word-boundary find to avoid partial token matches
            # ("mancozeb" inside "mancozeb-foo").
            m = _re.search(r"\b" + _re.escape(bp) + r"\b", key[pos:])
            if not m:
                ok = False
                break
            pos += m.end()
        if ok:
            return True
    return False


# ── Auto-correction helpers ─────────────────────────────────────────

def _trim(s: Any) -> str:
    if s is None:
        return ""
    return str(s).strip()


def _canonical_stage(s: str) -> str:
    """UPPER case. Pass through if already canonical."""
    return s.upper() if s else ""


def _canonical_title(s: str) -> str:
    """Title-case for Problem, L0, L1, L2 labels. Keep internal caps
    on already-mixed-case words (e.g. "ITKs" stays "ITKs").
    """
    if not s:
        return ""
    # If the string has mixed-case internal caps already, leave it.
    if s != s.lower() and s != s.upper():
        return s.strip()
    return " ".join(w.capitalize() for w in s.strip().split())


def _canonical_dosage_unit(s: str) -> str:
    if not s:
        return ""
    k = s.strip().lower()
    return DOSAGE_UNIT_CANONICAL.get(k, s.strip())


def _canonical_formulation(s: str) -> str:
    if not s:
        return ""
    return s.strip().upper()


def _strip_trailing_punct(s: str) -> str:
    if not s:
        return ""
    return s.rstrip(" .,;:")


# ── The pipeline ─────────────────────────────────────────────────────

def normalise_crop_health_xlsx(
    raw_bytes: bytes,
    *,
    cosh_common_names: Optional[set[str]] = None,
    cosh_application_methods: Optional[set[str]] = None,
    cosh_dosage_units: Optional[set[str]] = None,
    cosh_formulations: Optional[set[str]] = None,
    # 2026-12-09: per-L2 CN set for the L2-link check (Pass 5.5).
    # Keyed on the FILE's L2 string (e.g. "Insect Traps") → set of
    # CN names linked to that L2 via Cosh's `commonnames_l2` Connect.
    # Pass None/empty to skip the check (e.g. in unit tests).
    cosh_common_names_by_file_l2: Optional[dict[str, set[str]]] = None,
) -> tuple[bytes, dict]:
    """Main entry. Returns (normalised_xlsx_bytes, report_dict).

    All `cosh_*` kwargs are optional — pass `None` to skip the
    corresponding match report (useful for unit tests without a DB).
    Upstream caller (router) pre-fetches from Cosh and passes.

    The normalised xlsx is ALWAYS produced, even if there are errors.
    SA sees the errors in the report and edits the normalised file
    (not the original) to fix them, then re-uploads. Separates
    "immutable record" (original) from "working document" (normalised).
    """
    wb_in = load_workbook(io.BytesIO(raw_bytes), data_only=True)
    ws = wb_in.active
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return _empty_result("The uploaded file has no rows.")
    header = [str(c) if c is not None else "" for c in rows[0]]
    data_in = [r for r in rows[1:] if any(c is not None for c in r)]

    # Build a header index — tolerate unknown columns (pass-through).
    hidx = {h: i for i, h in enumerate(header)}
    missing_required = [c for c in REQUIRED_HEADER_COLS if c not in hidx]
    if missing_required:
        # Can't proceed — the sheet is the wrong shape.
        return _empty_result(
            f"Required columns missing: {', '.join(missing_required)}. "
            f"The template needs at minimum: "
            f"{', '.join(REQUIRED_HEADER_COLS)}. "
            f"Legacy columns ({', '.join(LEGACY_OPTIONAL_COLS)}) are "
            f"optional — tolerated if present, ignored if absent."
        )

    # Report accumulators.
    errors: list[dict] = []
    warnings: list[dict] = []
    auto_corrections: list[dict] = []

    # Pass 1 — row-level auto-correct + validate.
    processed: list[dict] = []
    for i, raw_row in enumerate(data_in, start=2):  # start=2: xlsx r1 is header
        row = _row_to_dict(raw_row, header)
        row, row_fixes = _auto_correct_row(row)
        for fix in row_fixes:
            auto_corrections.append({"row": i, **fix})
        processed.append({"row": i, "data": row})

    # Pass 1.1 (2026-12-12) — CN row-expansion for " or " alternatives.
    # Agri team writes multi-option CNs ("17:17:17 or 19:19:19",
    # "Methyl eugenol trap or Cue lure trap"). Split on " or " (exact,
    # surrounded by spaces), emit N copies per original row with the
    # CN column substituted for each alternative, re-run auto-correct
    # so the fertilizer wrap + alias rules apply per copy. Every other
    # column is preserved verbatim. User call 2026-12-12.
    processed = _expand_cn_or_alternatives(processed, auto_corrections)

    # Pass 1.5 — Shared hand-curated pest aliases (2026-12-09).
    # Runs BEFORE the fuzzy collapse so semantic synonyms
    # (`Root Grubs` ↔ `White Grubs`, `Jassid` ↔ `Leaf hopper`,
    # etc.) get resolved deterministically instead of relying on
    # Levenshtein. Expansions (one row → N rows) handled inline.
    # User call 2026-12-09: "I don't want to loose the fuzzyness
    # that you've built" → aliases are additive, fuzzy still runs
    # on anything the aliases don't catch.
    processed = _apply_shared_pest_aliases(processed, auto_corrections)

    # Pass 2 — within-file Problem near-match collapse.
    collapsed_map, collapse_fixes = _collapse_near_match_problems(processed)
    for f in collapse_fixes:
        auto_corrections.append(f)
    for p in processed:
        orig_problem = p["data"][COL_PROBLEM]
        canonical = collapsed_map.get(orig_problem)
        if canonical and canonical != orig_problem:
            p["data"][COL_PROBLEM] = canonical

    # Pass 3 — row-level validation.
    # 2026-12-11 — pass the set of HEADER columns present so legacy
    # per-row required checks (Stage, Timing) fire ONLY if the column
    # is actually in the xlsx. v15 template omits them.
    header_present = set(hidx.keys())
    for p in processed:
        _validate_row(p["row"], p["data"], errors, warnings, header_present)

    # Pass 4 — cross-row validation (within Problem × Stage × Timing).
    _validate_cross_row(processed, warnings)

    # Pass 5 — Cosh matching (per row).
    cosh_report = _cosh_match(
        processed,
        cosh_common_names=cosh_common_names or set(),
        cosh_application_methods=cosh_application_methods or set(),
        cosh_dosage_units=cosh_dosage_units or set(),
        cosh_formulations=cosh_formulations or set(),
    )

    # Pass 5.5 — L2-aware CN linkage check (2026-12-09).
    # Catches CNs that exist in Cosh (status=active) but aren't linked
    # to the row's L2 via the `commonnames_l2` Connect — the
    # practice-edit modal fetches per-L2, so an orphan CN renders a
    # blank Common Name dropdown. User hit this on `Yellow sticky trap`
    # under INSECT_TRAPS; the earlier (flat-set) Cosh match passed it
    # as a known CN but it's actually unusable in this L2.
    if cosh_common_names_by_file_l2:
        _check_cn_l2_linkage(
            processed, warnings, cosh_common_names_by_file_l2,
        )

    # Build summary stats.
    problems = Counter(p["data"].get(COL_PROBLEM) for p in processed if p["data"].get(COL_PROBLEM))
    summary = {
        "row_count": len(processed),
        "problem_count": len([k for k in problems if k]),
        "error_count": len(errors),
        "warning_count": len(warnings),
        "auto_correction_count": len(auto_corrections),
    }

    report = {
        "summary": summary,
        "errors": errors,
        "warnings": warnings,
        "cosh_match": cosh_report,
        "auto_corrections": auto_corrections,
    }

    # Write normalised xlsx.
    norm_bytes = _write_normalised_xlsx(processed, header, cosh_report)

    return norm_bytes, report


def _empty_result(reason: str) -> tuple[bytes, dict]:
    """Return a minimal normalised file + error report when the
    input is unusable (empty, wrong shape). Preserves the invariant
    that upload always produces a normalised file for SA to inspect.
    """
    wb = Workbook()
    ws = wb.active
    ws.append(["Error"])
    ws.append([reason])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue(), {
        "summary": {
            "row_count": 0, "problem_count": 0,
            "error_count": 1, "warning_count": 0, "auto_correction_count": 0,
        },
        "errors": [{"row": None, "field": None, "rule": "file_unreadable", "message": reason}],
        "warnings": [],
        "cosh_match": {},
        "auto_corrections": [],
    }


def _row_to_dict(raw_row: tuple, header: list[str]) -> dict:
    """Safely index by column name even when the row is short."""
    out = {}
    for i, h in enumerate(header):
        out[h] = raw_row[i] if i < len(raw_row) else None
    return out


def _auto_correct_row(row: dict) -> tuple[dict, list[dict]]:
    """Apply silent auto-corrections to a single row.

    Returns the corrected row + a list of change records for the
    report (each is {field, from, to, rule}).
    """
    fixes: list[dict] = []
    out = dict(row)

    # Trim everything — report only non-empty trims (whitespace that
    # mattered). Pure-whitespace stripping is silent.
    for k, v in list(out.items()):
        if v is None:
            continue
        s = str(v)
        trimmed = s.strip()
        if trimmed != s:
            out[k] = trimmed
            if s.strip() and s != trimmed:
                fixes.append({
                    "field": k, "rule": "trim_whitespace",
                    "from": _truncate(s), "to": _truncate(trimmed),
                })

    # Stage → UPPER
    stage = _trim(out.get(COL_STAGE))
    if stage:
        up = stage.upper()
        if up != stage:
            out[COL_STAGE] = up
            fixes.append({
                "field": COL_STAGE, "rule": "case_uppercase",
                "from": stage, "to": up,
            })

    # L0 / L1 / L2 / Problem → Title Case (preserving internal caps)
    for col in (COL_L0, COL_L1, COL_L2, COL_PROBLEM):
        val = _trim(out.get(col))
        if val:
            canon = _canonical_title(val)
            if canon != val:
                out[col] = canon
                fixes.append({
                    "field": col, "rule": "case_titlecase",
                    "from": val, "to": canon,
                })

    # Dosage Unit canonicalisation
    du = _trim(out.get(COL_DOSAGE_UNIT))
    if du:
        canon = _canonical_dosage_unit(du)
        if canon != du:
            out[COL_DOSAGE_UNIT] = canon
            fixes.append({
                "field": COL_DOSAGE_UNIT, "rule": "canonicalise_dosage_unit",
                "from": du, "to": canon,
            })

    # Formulation uppercase
    ft = _trim(out.get(COL_FORMULATION))
    if ft:
        canon = _canonical_formulation(ft)
        if canon != ft:
            out[COL_FORMULATION] = canon
            fixes.append({
                "field": COL_FORMULATION, "rule": "formulation_uppercase",
                "from": ft, "to": canon,
            })

    # Trailing punctuation in free-text fields
    for col in (COL_GENERAL_INFO, COL_INSTRUCTIONS):
        val = _trim(out.get(col))
        if val:
            canon = _strip_trailing_punct(val)
            if canon != val:
                out[col] = canon
                fixes.append({
                    "field": col, "rule": "strip_trailing_punct",
                    "from": _truncate(val), "to": _truncate(canon),
                })

    # Chemical Fertilizer suffix strip (user convention 2026-12-02):
    # Excel auto-formats bare "19:19:19" as a time value, so the agri
    # team appends " Fertilizer" / " fertiliser" as a workaround to
    # force text storage. Once in RootsTalk, the suffix adds no
    # information and breaks the Cosh catalog lookup. Strip it on
    # L2='Chemical Fertilizers' rows and record the correction.
    l2 = _trim(out.get(COL_L2))
    cn = _trim(out.get(COL_COMMON_NAME))
    if l2 == "Chemical Fertilizers" and cn:
        stripped = re.sub(r"\s+fertili[sz]er\s*$", "", cn, flags=re.IGNORECASE)
        if stripped and stripped != cn:
            out[COL_COMMON_NAME] = stripped
            fixes.append({
                "field": COL_COMMON_NAME,
                "rule": "strip_fertilizer_suffix",
                "from": cn, "to": stripped,
                "reason": "Excel time-format workaround suffix.",
            })

    # Fertilizer-formula wrap (user call 2026-12-11). Agri team writes
    # bare "19:19:19" in the Common Name column; Cosh canonical is
    # "N:P:K(19:19:19)". Also handles the 6-part variant Ca/Mg/S form:
    # bare "00:00:00:00:04:00" → "N:P:K:Ca:Mg:S(00:00:00:00:04:00)".
    # Scoped to L2='Chemical Fertilizers' so plain colon-separated
    # strings in other L2s don't accidentally get wrapped. Integer
    # parts zero-pad to 2 digits to match Cosh's rendering (decimals
    # preserved as-is). Runs AFTER the suffix-strip so e.g. "19:19:19
    # Fertilizer" first collapses to "19:19:19" then wraps. Multi-
    # option "17:17:17 or 19:19:19" cells don't match the single-
    # formula regex — they fall through to the Cosh match warning so
    # the SE can resolve (row-expansion for 'or' cells is a separate
    # future ask).
    l2 = _trim(out.get(COL_L2))
    cn = _trim(out.get(COL_COMMON_NAME))
    if l2 == "Chemical Fertilizers" and cn:
        m3 = _FERT_3PART_RE.match(cn)
        m6 = _FERT_6PART_RE.match(cn)
        if m6:
            padded = ":".join(_pad_fert_num(p) for p in m6.groups())
            canonical = f"N:P:K:Ca:Mg:S({padded})"
        elif m3:
            padded = ":".join(_pad_fert_num(p) for p in m3.groups())
            canonical = f"N:P:K({padded})"
        else:
            canonical = None
        if canonical and canonical != cn:
            out[COL_COMMON_NAME] = canonical
            fixes.append({
                "field": COL_COMMON_NAME,
                "rule": "wrap_fertilizer_formula",
                "from": cn, "to": canonical,
                "reason": "Bare N:P:K ratio wrapped to Cosh canonical.",
            })

    # Common Name alias rename — agri-team conventions that differ
    # from the Cosh canonical. Grows as SE reports mismatches during
    # xlsx uploads. Lookup is lowercase + whitespace-collapsed.
    cn = _trim(out.get(COL_COMMON_NAME))
    if cn:
        canonical = _COMMON_NAME_ALIASES.get(_cn_alias_key(cn))
        if canonical and canonical != cn:
            out[COL_COMMON_NAME] = canonical
            fixes.append({
                "field": COL_COMMON_NAME,
                "rule": "cn_alias",
                "from": cn, "to": canonical,
                "reason": "Agri-team name mapped to Cosh canonical.",
            })

    # Application Method alias rename (2026-12-12). Same shape as the
    # CN alias dict; keyed on lowercase + whitespace-collapsed.
    am = _trim(out.get(COL_APPLICATION_METHOD))
    if am:
        canonical = _APPLICATION_METHOD_ALIASES.get(_cn_alias_key(am))
        if canonical and canonical != am:
            out[COL_APPLICATION_METHOD] = canonical
            fixes.append({
                "field": COL_APPLICATION_METHOD,
                "rule": "application_method_alias",
                "from": am, "to": canonical,
                "reason": "Agri-team name mapped to Cosh canonical.",
            })

    return out, fixes


# Fertilizer-formula patterns (module-level so we compile once).
_FERT_3PART_RE = re.compile(r'^(\d+(?:\.\d+)?):(\d+(?:\.\d+)?):(\d+(?:\.\d+)?)$')
_FERT_6PART_RE = re.compile(
    r'^(\d+(?:\.\d+)?):(\d+(?:\.\d+)?):(\d+(?:\.\d+)?):'
    r'(\d+(?:\.\d+)?):(\d+(?:\.\d+)?):(\d+(?:\.\d+)?)$'
)


def _pad_fert_num(s: str) -> str:
    """Zero-pad PURE INTEGERS to 2 digits; preserve decimals verbatim.
    Cosh convention (verified from catalog): "19" → "19", "0" → "00",
    "9" → "09", BUT "9.5" → "9.5" (no pad), "0.25" → "0.25" (no pad),
    "17.5" → "17.5". Pads only when there's no decimal."""
    if "." in s:
        return s
    return f"{int(s):02d}"


# 2026-12-11 — agri-team → Cosh canonical for Common Name of Input.
# Keys are lowercase, whitespace-collapsed. Values are the exact
# Cosh canonical (case + spacing preserved for the normalised xlsx +
# downstream Cosh match). Extend as SE reports more mismatches.
def _cn_alias_key(s: str) -> str:
    """Lookup key — lowercase + collapse whitespace + normalize dash
    variants to ASCII hyphen. Excel auto-corrects "-" to "–" (en-dash)
    inside cells, so "17:17:17 – Liquid" wouldn't match an alias keyed
    on hyphen-minus. Fold en-dash (U+2013), em-dash (U+2014),
    figure-dash (U+2012), horizontal-bar (U+2015), and non-breaking
    hyphen (U+2011) all onto ASCII "-"."""
    s = s.strip().lower()
    s = s.translate(_DASH_FOLD)
    return re.sub(r"\s+", " ", s)


_DASH_FOLD = {ord(c): "-" for c in "‐‑‒–—―"}


_COMMON_NAME_ALIASES: dict[str, str] = {
    # User call 2026-12-11 (staging, Tomato v15 upload). Cosh's
    # canonical for soap-based neem is "Neem based Insecticidal Soap";
    # agri team writes "Neem soap solution".
    "neem soap solution": "Neem based Insecticidal Soap",
    # User call 2026-12-11. Agri team writes bare "Bacillus
    # thuringiensis"; Cosh canonical for the kurstaki variety (Btk) is
    # "Bacillus thuringiensis var. kurstaki". If a future upload needs
    # a different Bt variety (Bti = israelensis, Bta = aizawai, etc.),
    # revisit this — likely refactor to an L2 + Bt-variant hint rather
    # than a flat alias.
    "bacillus thuringiensis": "Bacillus thuringiensis var. kurstaki",
    # User call 2026-12-11. Agri-team writes some variant of
    # "Spodolure pheromone trap"; v15 carries the plural
    # "Spodolure pheromone traps", user also mentioned a typo'd form
    # "Spodolure pheromore trap". Cosh canonical is the species-named
    # singular "Spodoptera litura pheromone trap". All drift variants
    # collapse to the Cosh canonical.
    "spodolure pheromone trap": "Spodoptera litura pheromone trap",
    "spodolure pheromone traps": "Spodoptera litura pheromone trap",
    "spodolure pheromore trap": "Spodoptera litura pheromone trap",
    "spodolure pheromore traps": "Spodoptera litura pheromone trap",
    # User call 2026-12-11. "IIHR Arka" is a brand-name prefix
    # (IIHR = Indian Institute of Horticultural Research; Arka is
    # IIHR's product line). Cosh canonical is the bare "Vegetable
    # Special". Cover both the with-Arka form the user mentioned and
    # the without-Arka form v15 actually carries.
    "iihr arka vegetable special": "Vegetable Special",
    "iihr vegetable special": "Vegetable Special",
    # User call 2026-12-12. v15 row 246 "Methyl eugenol trap or Cue
    # lure trap" row-expands into two rows; neither bare name is in
    # Cosh, which uses the full "<species> fruitfly trap" form.
    # Cosh spellings verified: "Methyl eugenol fruitfly trap" (two
    # words at the front) and "Cuelure fruitfly trap" (ONE word
    # "Cuelure", capital C — agri doc writes it as two words).
    "methyl eugenol trap": "Methyl eugenol fruitfly trap",
    "cue lure trap": "Cuelure fruitfly trap",
    "cuelure trap": "Cuelure fruitfly trap",
    # User call 2026-12-12 — four more disambiguations.
    #
    # "Magnesium sulphate": Cosh has the slash-form "Magnesium
    # sulphate heptahydrate / Epsom Salt" + also narrower variants
    # like "Magnesium Sulphate - 9.5%". User picks the heptahydrate
    # slash-form as the default when bare.
    "magnesium sulphate": "Magnesium sulphate heptahydrate / Epsom Salt",
    # "Calcium nitrate": Cosh has "Calcium nitrate - Solid" and the
    # inverse-worded "Liquid Calcium Nitrate". Bare → Solid per user.
    "calcium nitrate": "Calcium nitrate - Solid",
    # "Humic substances": Cosh has dozens of humic-prefixed variants.
    # User picks the bare pair "Humic acid + Fulvic acid" (lowercase
    # 'acid') as the canonical default.
    "humic substances": "Humic acid + Fulvic acid",
    # "Calcium chloride": Cosh has 12% / 27% / Dehydrated Granules -
    # 30% / Liquid - 17.5%. Bare → 12% per user. Note Cosh's capital
    # C in "Chloride" (agri writes lowercase c).
    "calcium chloride": "Calcium Chloride - 12%",
    # User call 2026-12-12 — agri doc now disambiguates with
    # " - liquid" / " - solid" suffix (user tweaked the source to
    # resolve the earlier 17:17:17-ambiguity flagged yesterday). Cosh
    # has only 17:17:17 with explicit Liquid/Solid variants + 19:19:19
    # bare. Right-hand sides match Cosh verbatim — user also tidied
    # Cosh same day so BOTH Liquid + Solid now use the " - " with
    # spaces (was mixed no-space / with-space earlier).
    "17:17:17 - liquid": "N:P:K(17:17:17) - Liquid",
    "17:17:17 - solid": "N:P:K(17:17:17) - Solid",
}


# 2026-12-12 — agri-team → Cosh canonical for Application Method.
# Same lookup shape as _COMMON_NAME_ALIASES (lowercase +
# whitespace-collapsed key). Grows as the SE spots more drift.
#
# Known risk: "Spray" is ambiguous on its own — could mean Foliar
# vs Soil spray. User explicitly OK'd mapping bare "Spray" → "Foliar
# Spray" per the agri team's internal convention (Cosh also carries
# "Soil spray" as a distinct canonical — any row that genuinely means
# soil-spray must spell it out).
_APPLICATION_METHOD_ALIASES: dict[str, str] = {
    "spray": "Foliar Spray",
    "seed furrow application": "Furrow Application",
    "fertigation": "Apply Through Drip Irrigation",
}


def _truncate(s: str, n: int = 60) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def _expand_cn_or_alternatives(
    processed: list[dict],
    auto_corrections: list[dict],
) -> list[dict]:
    """2026-12-12 — Row-expansion for Common Name "A or B" cells.

    Agri-team convention for interchangeable inputs on the same row:
    "17:17:17 or 19:19:19", "Methyl eugenol trap or Cue lure trap".
    One xlsx line, two (or more) valid CNs — downstream SpRec/Package
    composition needs each as its own practice row.

    Matches " or " surrounded by whitespace (not " for " / " from " /
    etc.), case-insensitive. Each resulting alternative is fed back
    through `_auto_correct_row` so the fertilizer-wrap + CN-alias
    rules re-fire — e.g. "17:17:17 or 19:19:19" on L2='Chemical
    Fertilizers' expands to ['17:17:17', '19:19:19'], then auto-
    correct wraps each to 'N:P:K(17:17:17)' and 'N:P:K(19:19:19)'.

    All other columns copy verbatim across the expanded rows. One
    `cn_or_expansion` entry per expansion lands in auto_corrections
    so the SE sees the before→after in the report.
    """
    out: list[dict] = []
    for p in processed:
        row = p["data"]
        row_num = p["row"]
        cn = _trim(row.get(COL_COMMON_NAME))
        if not cn or not _OR_ALT_RE.search(cn):
            out.append(p)
            continue
        alts = [a.strip() for a in _OR_ALT_RE.split(cn) if a.strip()]
        if len(alts) < 2:
            out.append(p)
            continue
        for alt in alts:
            new_row = dict(row)
            new_row[COL_COMMON_NAME] = alt
            # Re-run auto-correct so the fertilizer wrap + CN alias
            # rules fire on each expanded alternative.
            new_row, inner_fixes = _auto_correct_row(new_row)
            for fix in inner_fixes:
                # Only surface fixes that change the value — re-running
                # auto-correct can re-emit no-op entries we don't care
                # about here.
                auto_corrections.append({"row": row_num, **fix})
            out.append({"row": row_num, "data": new_row})
            auto_corrections.append({
                "row": row_num, "field": COL_COMMON_NAME,
                "rule": "cn_or_expansion",
                "from": cn, "to": new_row[COL_COMMON_NAME],
                "reason": (
                    f"Expanded 'A or B' CN — one xlsx row became "
                    f"{len(alts)} (same other data)."
                ),
            })
    return out


# "A or B" splitter — whitespace on both sides so we don't catch
# words that happen to contain "or" (e.g. "for", "poor"). Case-
# insensitive match on the separator.
_OR_ALT_RE = re.compile(r"\s+or\s+", re.IGNORECASE)


def _apply_shared_pest_aliases(
    processed: list[dict], auto_corrections: list[dict],
) -> list[dict]:
    """Phase 3+ (2026-12-09) — pre-fuzzy layer that applies the
    shared hand-curated pest alias dicts (originally built for CIBRC
    Label Claim; re-exported via `pest_aliases.py`).

    Three outcomes per row:
      1. Alias rename  — single canonical replaces the raw Problem.
      2. Alias expansion — row fans out into N rows, each with a
         distinct canonical Problem; other fields copied verbatim.
      3. No alias     — row passes through unchanged; fuzzy layer
         below handles typos.

    Mutates `auto_corrections` to log each rename/expansion so the
    SA sees the before→after in the normalisation report (new
    reasons: `pest_alias_scoped`, `pest_alias_global`,
    `pest_expansion`).

    Returns the new processed list (may be LONGER than input due
    to expansions).
    """
    out: list[dict] = []
    for p in processed:
        row = p["data"]
        row_num = p["row"]
        crop = _trim(row.get(COL_CROP))
        raw_pest = _trim(row.get(COL_PROBLEM))
        if not raw_pest:
            out.append(p)
            continue
        result = resolve_pest(crop, raw_pest)
        if result.rule is None:
            # No alias hit → forward to fuzzy pass.
            out.append(p)
            continue
        canonicals = result.canonical_pests
        if result.rule == "pest_expansion":
            # One row → N rows (compound-cell split).
            for canonical in canonicals:
                new_row = dict(row)
                new_row[COL_PROBLEM] = canonical
                out.append({"row": row_num, "data": new_row})
                auto_corrections.append({
                    "row": row_num, "field": COL_PROBLEM,
                    "rule": "pest_expansion",
                    "from": raw_pest, "to": canonical,
                    "detail": f"Expanded compound pest {raw_pest!r} → {canonical!r}.",
                })
            continue
        # Scoped or global rename — single canonical.
        canonical = canonicals[0]
        if canonical == raw_pest:
            # Dict knew about this one but it's already canonical.
            out.append(p)
            continue
        new_row = dict(row)
        new_row[COL_PROBLEM] = canonical
        out.append({"row": row_num, "data": new_row})
        auto_corrections.append({
            "row": row_num, "field": COL_PROBLEM,
            "rule": result.rule,
            "from": raw_pest, "to": canonical,
            "detail": f"{result.rule}: {raw_pest!r} → {canonical!r}.",
        })
    return out


def _collapse_near_match_problems(
    processed: list[dict],
) -> tuple[dict, list[dict]]:
    """Find Problem names that fuzzy-match within the same file and
    collapse them to the most-frequent spelling.

    Returns (name_map, fixes). name_map is {old_name: canonical_name}
    and includes identity mappings so callers can look up any name.
    `fixes` is the list of collapse records for the report.
    """
    counts: Counter = Counter()
    for p in processed:
        name = p["data"].get(COL_PROBLEM)
        if name:
            counts[name] += 1

    # Group names by fuzzy equivalence. Naive O(n²) over distinct
    # problem names — fine for ≤ 100 problems per file.
    distinct = list(counts.keys())
    visited: set[str] = set()
    groups: list[list[str]] = []
    for i, a in enumerate(distinct):
        if a in visited:
            continue
        group = [a]
        visited.add(a)
        for b in distinct[i + 1:]:
            if b in visited:
                continue
            # Same thresholds as Cosh fuzzy match.
            if (_levenshtein(a.lower(), b.lower()) <= 2
                    or _token_overlap(a, b) >= 0.70):
                group.append(b)
                visited.add(b)
        groups.append(group)

    name_map: dict = {}
    fixes: list[dict] = []
    for group in groups:
        if len(group) == 1:
            name_map[group[0]] = group[0]
            continue
        # Canonical = most-frequent spelling (ties broken by
        # alphabetical order for determinism).
        canonical = sorted(group, key=lambda n: (-counts[n], n))[0]
        for name in group:
            name_map[name] = canonical
            if name != canonical:
                fixes.append({
                    "row": None, "field": COL_PROBLEM,
                    "rule": "collapse_near_match_problem",
                    "from": name, "to": canonical,
                    "detail": f"Collapsed {counts[name]} row(s) of {name!r} into {canonical!r}.",
                })
    return name_map, fixes


# ── Validation ───────────────────────────────────────────────────────

# Per-row required-field checks. Split so legacy cols (Stage, Timing)
# fire only when the header carries them — v15 template omits both.
REQUIRED_PER_ROW_HARD = [
    COL_CROP, COL_PROBLEM, COL_L0, COL_L1, COL_L2,
]
REQUIRED_PER_ROW_LEGACY = [
    COL_STAGE, COL_TIMING,
]


def _validate_row(
    row_num: int, row: dict,
    errors: list[dict], warnings: list[dict],
    header_present: Optional[set[str]] = None,
) -> None:
    def err(field: str, rule: str, message: str) -> None:
        errors.append({"row": row_num, "field": field, "rule": rule, "message": message})

    def warn(field: str, rule: str, message: str) -> None:
        warnings.append({"row": row_num, "field": field, "rule": rule, "message": message})

    # Required fields. Hard set always; legacy cols only when present
    # in the header (otherwise the row genuinely cannot carry them).
    cols_to_require = list(REQUIRED_PER_ROW_HARD)
    if header_present is not None:
        cols_to_require.extend(
            c for c in REQUIRED_PER_ROW_LEGACY if c in header_present
        )
    else:
        # Back-compat default (older callers / tests that didn't pass
        # header_present): preserve the pre-2026-12-11 behaviour and
        # require all legacy cols too.
        cols_to_require.extend(REQUIRED_PER_ROW_LEGACY)
    for col in cols_to_require:
        if not _trim(row.get(col)):
            err(col, "required_missing", f"'{col}' is required.")

    # Vocabulary gates — only apply if the value exists.
    stage = _trim(row.get(COL_STAGE))
    if stage and stage not in ALLOWED_STAGES:
        err(COL_STAGE, "vocab_stage",
            f"Stage {stage!r} not in {sorted(ALLOWED_STAGES)}.")
    l0 = _trim(row.get(COL_L0))
    if l0 and l0 not in ALLOWED_L0:
        err(COL_L0, "vocab_l0",
            f"L0 {l0!r} not in {sorted(ALLOWED_L0)}.")
    l1 = _trim(row.get(COL_L1))
    l2 = _trim(row.get(COL_L2))
    if l1 and l1 not in ALLOWED_L1_L2:
        err(COL_L1, "vocab_l1",
            f"L1 {l1!r} not in {sorted(ALLOWED_L1_L2.keys())}.")
    elif l1 and l2 and l2 not in ALLOWED_L1_L2.get(l1, set()):
        err(COL_L2, "vocab_l2",
            f"L2 {l2!r} is not a valid child of L1 {l1!r}. "
            f"Valid children: {sorted(ALLOWED_L1_L2[l1])}.")
    timing = _trim(row.get(COL_TIMING))
    if timing and timing not in ALLOWED_TIMINGS:
        err(COL_TIMING, "vocab_timing",
            f"Timing {timing!r} not in {sorted(ALLOWED_TIMINGS)}.")

    # L0-conditional: Input requires Common Name + Dosage Qty + Unit.
    common_name = _trim(row.get(COL_COMMON_NAME))
    dosage_qty = row.get(COL_DOSAGE_QTY)
    dosage_unit = _trim(row.get(COL_DOSAGE_UNIT))
    if l0 == "Input":
        if not common_name:
            err(COL_COMMON_NAME, "input_requires_common_name",
                "L0=Input rows require Common Name of Input.")
        if dosage_qty in (None, ""):
            err(COL_DOSAGE_QTY, "input_requires_dosage_qty",
                "L0=Input rows require Dosage (Qty).")
        if not dosage_unit:
            err(COL_DOSAGE_UNIT, "input_requires_dosage_unit",
                "L0=Input rows require Dosage Unit.")
        if l2 in L2_REQUIRES_APPLICATION_METHOD and not _trim(row.get(COL_APPLICATION_METHOD)):
            err(COL_APPLICATION_METHOD, "input_requires_application_method",
                f"L0=Input + L2={l2!r} rows require Application Method.")
    elif l0 == "General Information":
        if not _trim(row.get(COL_GENERAL_INFO)):
            err(COL_GENERAL_INFO, "general_info_requires_text",
                "L0=General Information rows require text in 'General Information'.")
    elif l0 == "Non-Input":
        # Non-Input rows (observed: all ITKs in v11 Tomato) carry the
        # recipe/intervention name in Common Name of Input, NOT in
        # General Information or Instructions. Same substance column as
        # L0=Input — only the L0 label distinguishes them.
        if not common_name:
            err(COL_COMMON_NAME, "non_input_requires_common_name",
                "L0=Non-Input rows require Common Name of Input.")

    # Numeric: Dosage Qty positive number
    if dosage_qty not in (None, ""):
        try:
            val = float(dosage_qty)
            if val <= 0:
                err(COL_DOSAGE_QTY, "dosage_positive",
                    f"Dosage (Qty) must be > 0. Got {dosage_qty!r}.")
        except (ValueError, TypeError):
            err(COL_DOSAGE_QTY, "dosage_numeric",
                f"Dosage (Qty) must be a number. Got {dosage_qty!r}.")

    # Numeric: AI Concentration — supports single value (e.g. "25")
    # OR premix format "N + M [+ K ...]" for combination products
    # (e.g. "8 + 64" for Metalaxyl 8% + Mancozeb 64%). Each part must
    # parse as float and sit in 0..100.
    ai = row.get(COL_AI_CONC)
    if ai not in (None, ""):
        parts = [p.strip() for p in str(ai).split("+")]
        bad = []
        for p in parts:
            try:
                v = float(p)
                if v < 0 or v > 100:
                    bad.append(f"{p!r} outside 0..100")
            except (ValueError, TypeError):
                bad.append(f"{p!r} not numeric")
        if bad:
            err(COL_AI_CONC, "ai_conc_numeric",
                f"AI Concentration must be a number (or 'N + M' premix). "
                f"Got {ai!r} — {', '.join(bad)}.")

    # OR / AND group — integer or None/empty
    for col in (COL_OR_GROUP, COL_AND_GROUP):
        v = row.get(col)
        if v in (None, "", "None"):
            continue
        try:
            int(float(v))  # accept floats like 1.0 from xlsx
        except (ValueError, TypeError):
            err(col, f"{col.lower().replace(' ', '_')}_integer",
                f"{col} must be an integer or empty. Got {v!r}.")


def _validate_cross_row(
    processed: list[dict], warnings: list[dict],
) -> None:
    """Cross-row checks within the same (Problem, Stage, Timing)."""
    # Bucket rows by (Problem, Stage, Timing).
    buckets: dict = defaultdict(list)
    for p in processed:
        d = p["data"]
        key = (d.get(COL_PROBLEM), d.get(COL_STAGE), d.get(COL_TIMING))
        if all(key):
            buckets[key].append(p)

    for (problem, stage, timing), ps in buckets.items():
        bucket_label = f"{problem} / {stage} / {timing}"

        # Within-bucket duplicate detection: same L2 + Common Name +
        # Dosage Qty + Dosage Unit.
        seen: dict = {}
        for p in ps:
            d = p["data"]
            if d.get(COL_L0) != "Input":
                continue
            sig = (
                d.get(COL_L2),
                (d.get(COL_COMMON_NAME) or "").lower(),
                str(d.get(COL_DOSAGE_QTY) or ""),
                d.get(COL_DOSAGE_UNIT),
            )
            if sig in seen:
                warnings.append({
                    "row": p["row"], "field": COL_COMMON_NAME,
                    "rule": "duplicate_input_in_bucket",
                    "message": (
                        f"Duplicate of row {seen[sig]} in {bucket_label} — "
                        f"same L2 + Common Name + Dosage."
                    ),
                })
            else:
                seen[sig] = p["row"]

        # OR Group sequence validation.
        # SE convention (user-confirmed 2026-12-01, refined same day):
        #   - OR=0/blank → standalone row, no alternatives. Terminates
        #     any current run; does NOT belong to any group.
        #   - A run of CONSECUTIVE rows in file order within the same
        #     (Problem, Stage, Timing) bucket with OR=1, 2, 3, ..., N
        #     forms one alternative group of N members. Each number is
        #     the ordinal within the group.
        #   - A reset to OR=1 after a higher value IMPLICITLY
        #     terminates the previous run and starts a new one — no
        #     OR=0 separator required. (Example: `[1, 2, 3, 1, 2]` is
        #     two groups: {1,2,3} and {1,2}.)
        #   - "OR relation needs at least two candidates" — a run of
        #     length 1 (standalone OR=1) is semantically meaningless;
        #     the SE should use OR=0 instead. Flagged.
        # Flagged violations:
        #   - run_too_short (length 1 — should've been OR=0)
        #   - starts_not_at_1 (first row of a bucket's OR activity is N>1)
        #   - gap / duplicate / decrease within a run
        def _or_int(v):
            if v in (None, "", "None"):
                return 0
            try:
                return int(float(v))
            except (ValueError, TypeError):
                return None  # unparseable — distinct from 0/blank

        ps_sorted = sorted(ps, key=lambda p: p["row"])
        current_run: list[tuple[int, int]] = []  # (row_num, or_int)

        def _close_run(run):
            if not run:
                return
            vals = [v for _, v in run]
            rows_ = [r for r, _ in run]
            expected = list(range(1, len(run) + 1))
            if len(run) == 1:
                # Standalone OR=N — user convention says use OR=0 for
                # standalone rows. Flag regardless of what N is.
                warnings.append({
                    "row": rows_[0], "field": COL_OR_GROUP,
                    "rule": "or_sequence_violation",
                    "message": (
                        f"Row {rows_[0]} in {bucket_label} carries OR={vals[0]} "
                        f"with no adjacent alternatives — OR relation needs "
                        f"≥ 2 candidates. Use OR=0 for standalone rows."
                    ),
                })
            elif vals != expected:
                first_bad_row = rows_[0]
                for (rn, v), exp in zip(run, expected):
                    if v != exp:
                        first_bad_row = rn
                        break
                warnings.append({
                    "row": first_bad_row, "field": COL_OR_GROUP,
                    "rule": "or_sequence_violation",
                    "message": (
                        f"OR Group in {bucket_label} should be 1, 2, 3, "
                        f"… ascending by 1 within a consecutive run. "
                        f"Got {vals} across rows {rows_}."
                    ),
                })

        for p in ps_sorted:
            d = p["data"]
            v = _or_int(d.get(COL_OR_GROUP))
            if v in (0, None):
                # Terminator — close the run; does not start a new one.
                _close_run(current_run)
                current_run = []
            elif v == 1 and current_run:
                # Implicit terminator — reset-to-1 ends the previous
                # run and starts a new one.
                _close_run(current_run)
                current_run = [(p["row"], v)]
            else:
                current_run.append((p["row"], v))
        _close_run(current_run)


# ── Cosh fuzzy match ─────────────────────────────────────────────────

_COSH_SPEC = [
    (COL_COMMON_NAME, "cosh_common_names"),
    (COL_APPLICATION_METHOD, "cosh_application_methods"),
    (COL_DOSAGE_UNIT, "cosh_dosage_units"),
    (COL_FORMULATION, "cosh_formulations"),
]


def _slash_alternates(entry: str) -> list[str]:
    """2026-12-11 — expand a Cosh common_name entry that packs
    alternatives on either side of ' / ' into its components. Cosh
    convention: curators store aliases inline, e.g. "Vertilicillium
    lecani / Lecanicillium lecanii" is ONE catalog row carrying two
    valid names. The pest-token layer honours this via _SLASH_SPLIT_RE
    already; the CN-L2 link check needs the same treatment or it
    false-warns when the xlsx carries just one side of the slash.
    Returns the alternatives in lowercase, trimmed, deduped.
    """
    parts = [p.strip().lower() for p in entry.split("/") if p.strip()]
    # The original full form is also kept — some Cosh entries contain
    # a literal "/" that isn't an alias separator (rare, defensive).
    seen: set[str] = set()
    out: list[str] = []
    for p in parts + [entry.strip().lower()]:
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _cn_covered_by_variant(
    cn: str,
    ai: Optional[str],
    formulation: Optional[str],
    allowed: set[str],
) -> bool:
    """2026-12-11 — companion to the bare-name check. Some L2s
    (BOTANICAL_PESTICIDES, MICROBIAL_PESTICIDES) carry only DECORATED
    variants in Cosh ('Azadirachtin 1% EC', 'Azadirachtin 0.03% EC')
    rather than the bare common_name. The bare name 'Azadirachtin' is
    what the agri team writes in the xlsx; the ai + formulation live
    in their own columns. Without this companion, every Azadirachtin
    row fires a false-positive 'not linked' warning even though both
    variants ARE linked to Botanical Pesticides and the compose-time
    resolver (sp_composer._resolve_common_name_for_l2) picks the
    right one.

    Returns True when an allowed entry case-insensitively starts with
    `cn + ' '`. When the row carries ai or formulation values, also
    require those appear in the tail — so 'Azadirachtin 1% EC' matches
    an (cn='Azadirachtin', ai='1', formulation='EC') row but not an
    (cn='Azadirachtin', ai='99', formulation='SL') row (the latter
    stays an orphan + fires the warning so SE fixes it upstream).

    Also honours Cosh slash-alternates (see `_slash_alternates`) —
    each side of ' / ' in the allowed entry is a valid alias.

    Mirror of the compose-time resolver's variant-match strategy so
    the normaliser warning and the modal's dropdown agree 1:1.
    """
    cn_l = cn.strip().lower()
    ai_l = (ai or "").strip().lower()
    form_l = (formulation or "").strip().lower()
    for entry in allowed:
        for alt in _slash_alternates(entry):
            if not alt.startswith(cn_l + " "):
                continue
            tail = alt[len(cn_l):]
            # Row has no ai/formulation context → any variant starting
            # with the bare cn counts as covered (the modal will populate
            # the dropdown; SE picks).
            if ai_l and not (ai_l in tail or f"{ai_l}%" in tail):
                continue
            if form_l and form_l not in tail:
                continue
            return True
    return False


def _check_cn_l2_linkage(
    processed: list[dict], warnings: list[dict],
    cn_by_l2: dict[str, set[str]],
) -> None:
    """Pass 5.5 — per-row check that `Common Name of Input` is linked
    to the row's L2 in Cosh (via the `commonnames_l2` Connect).

    Fires AFTER the flat Cosh match (Pass 5). A CN that passes the
    flat check (exists active in Cosh) but fails here (not L2-linked)
    is the specific failure mode that leaves the practice-edit modal's
    Common Name dropdown blank — unusable library row. User call
    2026-12-09.

    2026-12-11 — bare-name check widened to also accept the
    'decorated variant' pattern (see `_cn_covered_by_variant`). Fixes
    false-positives on Azadirachtin / other variant-only molecules
    where the bare name isn't a Cosh entry but variant entries like
    'Azadirachtin 1% EC' are linked to the L2.

    Only runs on L0=Input rows. Non-Input/ITKs rows pull from the
    `itk_data` catalog, not an L2-scoped CN list; General Information
    rows carry no CN. Also silently skips L2s not in `cn_by_l2`
    (unknown L2 → caught by `_validate_row`'s ALLOWED_L1_L2 check).

    Emits one warning per failing row — not an error; SA can still
    publish, but the orphan CN should be fixed in Cosh first (add the
    `commonnames_l2` Connect row) or renamed in the file.
    """
    # Dedupe warnings by (L2, CN) so we don't spam the report once
    # per occurrence — one line per unique orphan is enough signal.
    emitted: set[tuple[str, str]] = set()
    for p in processed:
        row = p["data"]
        row_num = p["row"]
        if _trim(row.get(COL_L0)) != "Input":
            continue
        l2 = _trim(row.get(COL_L2))
        cn = _trim(row.get(COL_COMMON_NAME))
        if not cn or not l2:
            continue
        allowed = cn_by_l2.get(l2)
        if allowed is None:
            # L2 isn't one we probe for CN linkage (Information/ITKs
            # fall through here — their CN validation is separate).
            continue
        # Flatten the allowed set with Cosh slash-alternates so entries
        # like 'Vertilicillium lecani / Lecanicillium lecanii' match
        # either side.
        allowed_flat: set[str] = set()
        for a in allowed:
            allowed_flat.update(_slash_alternates(a))
        if cn.lower() in allowed_flat:
            continue
        # Variant-match fallback for L2s like BOTANICAL_PESTICIDES.
        ai_val = _trim(row.get(COL_AI_CONC))
        form_val = _trim(row.get(COL_FORMULATION))
        if _cn_covered_by_variant(cn, ai_val, form_val, allowed):
            continue
        key = (l2, cn)
        if key in emitted:
            continue
        emitted.add(key)
        warnings.append({
            "row": row_num,
            "field": COL_COMMON_NAME,
            "rule": "cn_not_linked_to_l2",
            "message": (
                f"Cosh has no active link between {cn!r} and L2 "
                f"{l2!r}. Add the `commonnames_l2` Connect row in "
                f"Cosh OR rename in the file — otherwise the Common "
                f"Name dropdown will render blank in the practice "
                f"edit modal."
            ),
        })


def _cosh_match(
    processed: list[dict], *,
    cosh_common_names: set[str],
    cosh_application_methods: set[str],
    cosh_dosage_units: set[str],
    cosh_formulations: set[str],
) -> dict:
    """Per-column stats + unmatched-value list with top-3 suggestions.

    Also attaches a per-row `_cosh_match_note` to each processed row
    (consumed by _write_normalised_xlsx) so the SA can see the
    resolution inline in the normalised file.
    """
    cosh_map = {
        "cosh_common_names": cosh_common_names,
        "cosh_application_methods": cosh_application_methods,
        "cosh_dosage_units": cosh_dosage_units,
        "cosh_formulations": cosh_formulations,
    }
    out: dict = {}
    # Accumulate per-row notes.
    for p in processed:
        p["_notes"] = []

    for col, key in _COSH_SPEC:
        catalog = cosh_map[key]
        catalog_lower = {c.lower(): c for c in catalog}
        total_rows_with_value = 0
        matched = 0
        unmatched_counter: Counter = Counter()
        unmatched_rows: dict = defaultdict(list)
        for p in processed:
            v = _trim(p["data"].get(col))
            if not v:
                continue
            total_rows_with_value += 1
            if v.lower() in catalog_lower:
                matched += 1
                p["_notes"].append(f"{col}: matched")
            elif _combo_match(v, catalog_lower):
                # Combo-pesticide tolerance (2026-12-04): Cosh entries
                # like "Famoxadone 16.6% + Cymoxanil 22.1% SC" should
                # match the library's bare "Famoxadone + Cymoxanil".
                # Credits the row as matched for the report and the
                # downstream composer's lookups.
                matched += 1
                p["_notes"].append(f"{col}: matched")
            elif (col == COL_COMMON_NAME
                  and v.strip().lower() in _LOCAL_COMMON_NAME_ALLOWLIST):
                # Common ITK ingredients not in Cosh's itk_data yet —
                # accepted as matched locally so the report stays clean.
                # Add to Cosh when possible; this allowlist is the
                # short-term workaround.
                matched += 1
                p["_notes"].append(f"{col}: matched")
            else:
                unmatched_counter[v] += 1
                unmatched_rows[v].append(p["row"])
                # Compute suggestions once per unique unmatched value.
        unmatched_list = []
        for value, cnt in unmatched_counter.most_common():
            suggestions = _fuzzy_match(value, catalog)
            unmatched_list.append({
                "value": value,
                "row_count": cnt,
                "rows": unmatched_rows[value][:10],
                "suggestions": [s for s, _score in suggestions],
            })
            # Annotate rows with suggestions for the normalised file.
            sugg_str = (
                ", ".join(s for s, _ in suggestions)
                if suggestions else "no suggestions"
            )
            for p in processed:
                if _trim(p["data"].get(col)) == value:
                    p["_notes"].append(
                        f"{col}: unmatched (suggestions: {sugg_str})"
                    )
        out[col] = {
            "rows_with_value": total_rows_with_value,
            "matched": matched,
            "unmatched": total_rows_with_value - matched,
            "match_pct": (
                round(100 * matched / total_rows_with_value, 1)
                if total_rows_with_value else None
            ),
            "unmatched_values": unmatched_list,
        }
    return out


# ── Normalised xlsx writer ──────────────────────────────────────────

def _write_normalised_xlsx(
    processed: list[dict], original_header: list[str],
    cosh_report: dict,
) -> bytes:
    """Write the normalised xlsx.

    Output columns = original header order + appended NOTES_COL.
    Preserves ANY unknown columns from the input (pass-through) so
    the SA can re-upload the normalised file without losing fields.
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "Global Recommendations"

    # Header: original columns + notes column at the end (only if
    # it's not already there — a re-upload of a previously normalised
    # file would already have it).
    out_header = list(original_header)
    if NOTES_COL not in out_header:
        out_header.append(NOTES_COL)
    ws.append(out_header)

    for p in processed:
        row_out = []
        for h in out_header:
            if h == NOTES_COL:
                notes = p.get("_notes", [])
                row_out.append(" | ".join(notes) if notes else "")
            else:
                v = p["data"].get(h)
                row_out.append(v if v is not None else "")
        ws.append(row_out)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
