"""Shared dedup keys for cross-source Practice reconciliation.

Used by sp_composer (Advisory Library), label_claim_composer (CIBRC),
and the one-off cleanup migration for 2026-12-08's merge-dup aftermath.

Key shape, per 2026-12-07 settlement:
  - Input/Non-Input practices: (common_name, ai, formulation, method)
  - General-Information practices: ('GI', instructions_text)
Dosage deliberately excluded (user: "it would be rather very strange
if two dosages are approved for the same pest").

Element-shape tolerance: AL's Botanical/Microbial L2s compose a single
FORMULATION_AI_CONC "EC · 1" textbox instead of discrete FORMULATION +
AI_CONCENTRATION fields. The key-from-elements path unpacks this via
the same split logic the router's picker uses.
"""
from __future__ import annotations

from typing import Optional

from app.modules.advisory.models import PracticeL0


DedupKey = tuple


def _lower(s: Optional[str]) -> str:
    return (s or "").strip().lower()


def _unpack_form_ai(els: dict[str, str]) -> tuple[str, str]:
    """Return (formulation, ai) tolerating both element shapes."""
    form = (els.get("FORMULATION") or "").strip()
    ai = (els.get("AI_CONCENTRATION") or "").strip()
    if form and ai:
        return (form, ai)
    combined = (els.get("FORMULATION_AI_CONC") or "").strip()
    if combined:
        parts = [p.strip() for p in combined.split("·") if p.strip()]
        if len(parts) >= 2:
            if not form:
                form = parts[0]
            if not ai:
                ai = parts[1]
        elif len(parts) == 1:
            if not form:
                form = parts[0]
            elif not ai:
                ai = parts[0]
    return (form, ai)


def dedup_key_for_elements(l0_enum: Optional[PracticeL0], els: dict[str, str]) -> DedupKey:
    """Build the dedup key from a practice's Element rows + its L0 enum."""
    if l0_enum == PracticeL0.INSTRUCTION:
        return ("GI", _lower(els.get("INSTRUCTIONS")))
    form, ai = _unpack_form_ai(els)
    return (
        "INP",
        _lower(els.get("COMMON_NAME") or els.get("ITK_NAME")),
        _lower(ai),
        _lower(form),
        _lower(els.get("APPLICATION_METHOD")),
    )


def dedup_key_for_lib_row(
    *,
    l0_label: Optional[str],
    common_name_of_input: Optional[str],
    ai_concentration: Optional[str],
    formulation_type: Optional[str],
    application_method: Optional[str],
    general_information: Optional[str],
) -> DedupKey:
    """Build the dedup key from an Advisory Library row's raw fields.

    `l0_label` is the library's free-text L0 string ("Input" /
    "Non-Input" / "General Information") since the library row carries
    the raw label, not the PracticeL0 enum.
    """
    if (l0_label or "").strip() == "General Information":
        return ("GI", _lower(general_information))
    return (
        "INP",
        _lower(common_name_of_input),
        _lower(ai_concentration),
        _lower(formulation_type),
        _lower(application_method),
    )
