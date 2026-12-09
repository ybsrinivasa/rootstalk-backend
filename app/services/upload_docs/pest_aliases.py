"""Shared pest-name alias resolution — Phase 3+ 2026-12-09.

Started as a facade over the CIBRC Insecticides normaliser's three
pest-alias dicts so that the SA Advisory Library normaliser
(`crop_health_normaliser`) can benefit from the same hand-curated
rules CIBRC built up over ~6 months. User framing 2026-12-09:

> "We created several rules while matching CIBRC with RootsTalk
> Normalisation for Label Claim. Many of these rules are applicable
> to Agri Team's document on Pest Management Recommendations. Can
> we extend the rule to cover the latter too?"

And on the architectural choice (keep fuzzy + add aliases rather
than replace):

> "I don't want to loose the fuzzyness that you've built. Please
> explore what additional can be built. A simple example is 'Root
> Grubs' and 'White Grubs'. The LC understands that the two are
> the same, but Pest management doesn't. And fuzzyness may not
> cover this, isn't it?"

Right — fuzzy Levenshtein / token-overlap can't catch semantic
synonyms (Root Grubs ↔ White Grubs: 4 edits, 0 token overlap). Aliases
are deterministic lookups; fuzzy is the resilience layer. Both run,
aliases first.

**Layering** (same in both normalisers):

    1. Hand-curated aliases (this module)
        1a. Expansion       (one raw → N canonicals; row fans out)
        1b. Scoped rename   (crop + pest → single canonical)
        1c. Global rename   (pest → single canonical, any crop)
    2. Fuzzy fallback       (existing per-normaliser logic)
    3. Unresolved           (surface in Cosh-match report)

**Ownership for v1**: the three dicts physically live in
`cibrc_insecticide_normaliser.py` — that's where they evolved +
where the SE + I adds new entries as new CIBRC releases drop.
This module re-exports them + exposes the resolver. If the dict
grows substantially with Crop-Health-only entries later, we can
promote ownership here. Low-risk start.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

# Re-export the live dicts so callers only know about this module.
from app.services.upload_docs.cibrc_insecticide_normaliser import (
    _PEST_ALIASES as PEST_ALIASES,
    _PEST_ALIASES_GLOBAL as PEST_ALIASES_GLOBAL,
    _PEST_EXPANSIONS as PEST_EXPANSIONS,
    _strip_trail as strip_trail,
)


@dataclass(frozen=True)
class ResolveResult:
    """Outcome of a pest-alias lookup.

    - `canonical_pests`: tuple of pest names (NOT crop-prefixed). One
      entry for scoped/global rewrites or the unchanged case; many
      entries for expansions (compound-cell splits).
    - `rule`: `"pest_expansion"` / `"pest_alias_scoped"` /
      `"pest_alias_global"` / `None` (no alias matched).
    - `was_rewritten`: True iff the raw input differs from the first
      canonical output. Useful for correction-record logging.
    """
    canonical_pests: tuple[str, ...]
    rule: Optional[str]
    was_rewritten: bool


def resolve_pest(canonical_crop: str, raw_pest: str) -> ResolveResult:
    """Look up the pest in the shared alias dicts.

    - `canonical_crop`: already-canonical crop name (caller handles
      alias/casing on the crop side). Used as the scope key for
      `PEST_ALIASES` and `PEST_EXPANSIONS`.
    - `raw_pest`: the raw pest name as it appears in the source xlsx.
      May or may not include a `"{canonical_crop} - "` prefix; this
      function strips it if present (CIBRC's native shape) + looks up
      the suffix. Crop Health callers who pass just the bare pest
      (no prefix) get the same resolution path.

    Returns a `ResolveResult`. When no alias hits, `canonical_pests =
    (raw_pest,)` and `rule = None` — caller can forward the raw name
    to the next layer (fuzzy) unchanged.
    """
    if not raw_pest:
        return ResolveResult((raw_pest,), None, False)
    # Strip optional "{crop} - " prefix so the key is comparable with
    # the dict keys regardless of whether the caller passed it.
    pest_suffix = raw_pest
    crop_key = (canonical_crop or "").strip().lower()
    if canonical_crop:
        prefix_lower = f"{canonical_crop.strip().lower()} - "
        if pest_suffix.lower().startswith(prefix_lower):
            pest_suffix = pest_suffix[len(prefix_lower):]
    suffix_key = strip_trail(pest_suffix.strip()).lower()
    if not suffix_key:
        return ResolveResult((raw_pest,), None, False)

    # (1a) Expansion first — produces multiple canonicals.
    exps = PEST_EXPANSIONS.get((crop_key, suffix_key))
    if exps:
        return ResolveResult(tuple(exps), "pest_expansion", True)

    # (1b) Scoped rename (crop-specific).
    scoped = PEST_ALIASES.get((crop_key, suffix_key))
    if scoped is not None:
        return ResolveResult((scoped,), "pest_alias_scoped", scoped != pest_suffix.strip())

    # (1c) Global rename (any crop).
    glob = PEST_ALIASES_GLOBAL.get(suffix_key)
    if glob is not None:
        return ResolveResult((glob,), "pest_alias_global", glob != pest_suffix.strip())

    # No alias matched — caller falls back to fuzzy.
    return ResolveResult((raw_pest,), None, False)
