"""Paragraph-to-Practice AI drafter — v1 (2026-12-26).

CM types a prose description of a practice in the SA Portal Global
Package Library modal. Claude parses the paragraph and returns five
field candidates: instructions, application_method, dosage_qty,
dosage_unit, frequency_days. The backend then cross-checks the
extracted dosage against CIBRC Label Claim data for the relevant
(chemical × crop) pair and returns a reconfirmation flag when the
typed value disagrees with the registered label-claim value.

The parser only pre-fills; it never commits. The CM always reviews
in the form below before saving. Worst case (parser returns all-null
or Claude times out) = CM fills the form manually = today's experience.
"""
from __future__ import annotations

import json
import logging
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.modules.upload_docs.models import CibrcLabelClaimPractice

logger = logging.getLogger(__name__)


# ── Enum vocabularies — Claude's output is validated against these ────────────
#
# Any extracted value not in these sets is dropped to null. This is the
# backstop against the model hallucinating a plausible-sounding but
# invalid value (e.g. "smear" for application_method). Vocabularies
# intentionally overlap with but do not invent new taxonomy — they
# mirror the enum the existing form accepts.

APPLICATION_METHODS = frozenset({
    "spray", "drench", "broadcast", "dust", "fertigation",
    "soil_application", "foliar", "seed_treatment", "other",
})

DOSAGE_UNITS = frozenset({
    "ml/L", "g/L", "ml/acre", "g/acre", "kg/acre", "L/acre",
    "g/plant", "ml/plant", "ppm", "other",
})


# ── Request / response schemas ────────────────────────────────────────────────


class AiDraftRequest(BaseModel):
    """CM's prose description + context the backend needs for label-claim
    cross-check. All context fields are optional — the cross-check just
    quietly skips when context is missing."""
    description: str
    crop_cosh_id: Optional[str] = None


class LabelClaimFlag(BaseModel):
    """Payload for the amber reconfirmation nudge in the UI.

    Populated only when all three hold:
      1. CM typed a numeric dose
      2. We resolved the chemical + crop to exactly one label-claim row
      3. Typed dose disagrees with registered dose (outside tolerance)

    Absence of this field in the response means "no mismatch" — NOT
    "approved." It may just mean we couldn't look it up.
    """
    chemical_name: str
    registered_qty: str
    registered_unit: str
    typed_qty: str
    typed_unit: Optional[str] = None
    message: str


class AiDraftResponse(BaseModel):
    """All fields are optional — null means Claude didn't find the
    value in the prose OR the value failed validation. The frontend
    pre-fills only non-null fields and leaves the rest untouched.

    `common_name_hint` is the extracted chemical / fertilizer name
    (e.g. "DAP", "Imidacloprid"). Used by the frontend to look up the
    matching option in the already-loaded COMMON_NAME dropdown. Also
    used server-side for the label-claim cross-check.
    """
    instructions: Optional[str] = None
    application_method: Optional[str] = None
    dosage_qty: Optional[str] = None
    dosage_unit: Optional[str] = None
    frequency_days: Optional[int] = None
    common_name_hint: Optional[str] = None
    label_claim_flag: Optional[LabelClaimFlag] = None


# ── Prompt ────────────────────────────────────────────────────────────────────

# Strict JSON extraction prompt. Enum values are inlined so Claude can
# never produce out-of-vocabulary values. "Return null when unsure" is
# the key instruction — we want conservative parsing, not creative
# interpretation.
_SYSTEM_PROMPT = """You are helping a Content Manager author a single crop-advisory practice for Indian farmers. The user will give you a description in their own words (English). Your job: extract five fields and return them as JSON. If a field is not mentioned or unclear, return null for that field. DO NOT invent values.

Fields to extract:

1. "instructions" (string): The user's prose cleaned up into one or two clear sentences. Preserve her meaning verbatim; only fix obvious grammar, spelling, or punctuation. If no instructional content is given, null.

2. "application_method" (string): Exactly one of these values, or null:
   "spray", "drench", "broadcast", "dust", "fertigation",
   "soil_application", "foliar", "seed_treatment", "other".
   If the user's words don't match any of these clearly, pick "other".
   If no method mentioned at all, null.

3. "dosage_qty" (string): The numeric quantity portion of the dose,
   e.g. "0.3" or "2" or "0.5-1". If no dose mentioned, null.

4. "dosage_unit" (string): The unit portion of the dose, normalised to
   exactly one of: "ml/L", "g/L", "ml/acre", "g/acre", "kg/acre",
   "L/acre", "g/plant", "ml/plant", "ppm", "other".
   If no dose mentioned, null.

5. "frequency_days" (integer): If the practice should be repeated
   every N days, return N. "weekly" -> 7, "fortnightly" -> 14,
   "monthly" -> 30. If one-time or unclear, null.

6. "chemical_name" (string): If the user names a specific chemical
   or active ingredient (e.g. "Imidacloprid", "Mancozeb", "Copper
   Oxychloride"), return the chemical's common name. If no chemical
   named OR it's a non-chemical practice (ITK, fertiliser, cultural),
   null. This is NOT written back to the form; used only for label-
   claim lookup.

Return ONLY valid JSON. No markdown, no explanation.
"""


# ── Claude call ────────────────────────────────────────────────────────────────


def _call_claude(description: str) -> dict:
    """Synchronous Claude call. Returns the raw parsed JSON (dict),
    or raises on any failure. Caller handles timeouts + retries.

    English-only for v1 — no _indic_budget inflation. Response is JSON
    so the budget just needs to fit six short string fields — 400
    tokens is overkill but cheap.
    """
    import anthropic

    client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
    response = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=400,
        system=_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": description.strip()}],
    )
    raw = response.content[0].text.strip()
    # Strip markdown code fences defensively (same hygiene as
    # claude_service.analyze_crop_image).
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    logger.info(
        "ai_draft_claude in=%d out=%d stop=%s",
        response.usage.input_tokens,
        response.usage.output_tokens,
        response.stop_reason,
    )
    return json.loads(raw)


# ── Field validation ──────────────────────────────────────────────────────────


def _validate_fields(raw: dict) -> dict:
    """Per-field validation. Each field passes through only if it's
    non-empty AND matches the vocabulary. Invalid fields drop to None
    silently — never fail the whole response.

    The input comes from Claude and should already be enum-compliant,
    but defence in depth: a model refresh, a prompt tweak, or a prompt
    injection in the user's paragraph could all produce garbage; this
    layer is the final guard before data touches the form.
    """
    out = {
        "instructions": None,
        "application_method": None,
        "dosage_qty": None,
        "dosage_unit": None,
        "frequency_days": None,
        "chemical_name": None,
    }

    v = raw.get("instructions")
    if isinstance(v, str) and v.strip():
        out["instructions"] = v.strip()

    v = raw.get("application_method")
    if isinstance(v, str) and v.strip() in APPLICATION_METHODS:
        out["application_method"] = v.strip()

    v = raw.get("dosage_qty")
    if isinstance(v, (str, int, float)) and str(v).strip():
        # Accept numeric or range strings ("0.3", "2", "0.5-1"); reject
        # anything that's not substantially numeric (prevents "a little"
        # or "handful" from leaking through).
        s = str(v).strip()
        if any(c.isdigit() for c in s):
            out["dosage_qty"] = s

    v = raw.get("dosage_unit")
    if isinstance(v, str) and v.strip() in DOSAGE_UNITS:
        out["dosage_unit"] = v.strip()

    v = raw.get("frequency_days")
    if isinstance(v, int) and 1 <= v <= 365:
        out["frequency_days"] = v
    elif isinstance(v, str) and v.strip().isdigit():
        n = int(v.strip())
        if 1 <= n <= 365:
            out["frequency_days"] = n

    v = raw.get("chemical_name")
    if isinstance(v, str) and v.strip():
        out["chemical_name"] = v.strip()

    return out


# ── Label-claim cross-check ───────────────────────────────────────────────────


def _dose_to_decimal(qty: Optional[str]) -> Optional[Decimal]:
    """Try to parse '0.3' or '2' or '0.5-1' into a Decimal. For ranges,
    returns the midpoint (0.75 for "0.5-1"). Returns None on failure."""
    if not qty:
        return None
    s = qty.strip()
    try:
        if "-" in s:
            lo, hi = s.split("-", 1)
            d_lo = Decimal(lo.strip())
            d_hi = Decimal(hi.strip())
            return (d_lo + d_hi) / 2
        return Decimal(s)
    except (ValueError, ArithmeticError):
        return None


async def _lookup_label_claim(
    db: AsyncSession, *, crop_cosh_id: str, chemical_name: str,
) -> Optional[CibrcLabelClaimPractice]:
    """Resolve (crop, chemical) → exactly one label-claim row.

    We're deliberately strict: return a match only when ONE row is
    found. If the chemical is ambiguous for this crop (multiple
    label-claim entries for multiple pests), v1 skips the cross-check
    rather than guessing which row is relevant. v2 will take pest
    context into account.

    Match is case-insensitive on `common_name_of_input` + exact on
    `crop_cosh_id`.
    """
    chem_norm = chemical_name.strip().lower()
    if not chem_norm:
        return None
    rows = (await db.execute(
        select(CibrcLabelClaimPractice).where(
            CibrcLabelClaimPractice.crop_cosh_id == crop_cosh_id,
            func.lower(CibrcLabelClaimPractice.common_name_of_input) == chem_norm,
            CibrcLabelClaimPractice.formulation_dosage.is_not(None),
            CibrcLabelClaimPractice.formulation_dosage_unit.is_not(None),
        )
    )).scalars().all()
    if len(rows) != 1:
        return None
    return rows[0]


def _format_registered_dose(row: CibrcLabelClaimPractice) -> tuple[str, str]:
    """Return ('0.3', 'ml/L') pair. Numeric formatting strips trailing
    zeros so "0.3000" renders as "0.3"."""
    qty = row.formulation_dosage
    unit = row.formulation_dosage_unit or ""
    if qty is None:
        return ("", unit)
    # Normalise Decimal to shortest representation
    q_str = format(qty.normalize(), "f")
    if "." in q_str:
        q_str = q_str.rstrip("0").rstrip(".")
    return (q_str, unit)


# Flag mismatch if typed qty disagrees with registered by >25%. The
# label-claim dose has a ± tolerance in practice; 25% catches typos
# like "3 ml/L" vs registered "0.3 ml/L" (10× off) without firing on
# "0.35 vs 0.3" which is operational drift, not a mistake.
_MISMATCH_RATIO_TOLERANCE = Decimal("0.25")


def _units_compatible(typed: Optional[str], registered: str) -> bool:
    """True if units match or are null-vs-known. Mismatched units get
    a different flag message than mismatched quantities (unit flag is
    stronger — it's a different chemistry concept, not operational
    drift)."""
    if typed is None:
        return True  # CM omitted unit; we'll just show registered as a hint
    return typed == registered


def cross_check_label_claim(
    extracted_qty: Optional[str],
    extracted_unit: Optional[str],
    row: Optional[CibrcLabelClaimPractice],
) -> Optional[LabelClaimFlag]:
    """Pure function: compare extracted dose vs label-claim row.
    Returns a LabelClaimFlag only when the comparison actually finds
    a mismatch. Caller decides whether to attach to the response."""
    if row is None:
        return None
    reg_qty_str, reg_unit = _format_registered_dose(row)
    if not reg_qty_str or not reg_unit:
        return None

    # Unit mismatch takes precedence — if the CM typed g/L and label
    # says ml/L, that's a chemistry-level error, not a dose typo.
    if extracted_unit and extracted_unit != reg_unit:
        return LabelClaimFlag(
            chemical_name=row.common_name_of_input or "",
            registered_qty=reg_qty_str,
            registered_unit=reg_unit,
            typed_qty=extracted_qty or "",
            typed_unit=extracted_unit,
            message=(
                f"Label claim for {row.common_name_of_input} on this crop "
                f"is {reg_qty_str} {reg_unit}. You typed {extracted_qty or '?'} "
                f"{extracted_unit}. Please reconfirm."
            ),
        )

    # Quantity ratio check (units match or typed unit missing).
    typed_decimal = _dose_to_decimal(extracted_qty)
    reg_decimal = _dose_to_decimal(reg_qty_str)
    if typed_decimal is None or reg_decimal is None or reg_decimal == 0:
        return None
    diff_ratio = abs(typed_decimal - reg_decimal) / reg_decimal
    if diff_ratio <= _MISMATCH_RATIO_TOLERANCE:
        return None  # Within tolerance, silent pass
    return LabelClaimFlag(
        chemical_name=row.common_name_of_input or "",
        registered_qty=reg_qty_str,
        registered_unit=reg_unit,
        typed_qty=extracted_qty or "",
        typed_unit=extracted_unit,
        message=(
            f"Label claim for {row.common_name_of_input} on this crop "
            f"is {reg_qty_str} {reg_unit}. You typed {extracted_qty} "
            f"{extracted_unit or reg_unit}. Please reconfirm."
        ),
    )


# ── Orchestration ─────────────────────────────────────────────────────────────


async def draft_practice_from_paragraph(
    db: AsyncSession, req: AiDraftRequest,
) -> AiDraftResponse:
    """Full pipeline: Claude extraction → field validation → optional
    label-claim cross-check. Any step can degrade gracefully; the
    response is always an AiDraftResponse (possibly all-null)."""
    if not settings.anthropic_api_key:
        logger.warning("ai_draft called but ANTHROPIC_API_KEY not set")
        return AiDraftResponse()
    try:
        raw = _call_claude(req.description)
    except Exception as e:
        logger.error("ai_draft claude call failed: %s", e)
        # 503 so the frontend can show "Draft unavailable — please fill
        # the form manually." Caller maps this to HTTPException.
        raise
    fields = _validate_fields(raw)
    resp = AiDraftResponse(
        instructions=fields["instructions"],
        application_method=fields["application_method"],
        dosage_qty=fields["dosage_qty"],
        dosage_unit=fields["dosage_unit"],
        frequency_days=fields["frequency_days"],
        common_name_hint=fields["chemical_name"],
    )
    # Label-claim cross-check: needs crop context + resolved chemical.
    chem = fields["chemical_name"]
    if req.crop_cosh_id and chem and (fields["dosage_qty"] or fields["dosage_unit"]):
        row = await _lookup_label_claim(
            db, crop_cosh_id=req.crop_cosh_id, chemical_name=chem,
        )
        resp.label_claim_flag = cross_check_label_claim(
            fields["dosage_qty"], fields["dosage_unit"], row,
        )
    return resp
