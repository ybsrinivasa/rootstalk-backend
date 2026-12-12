"""CIBRC pest-name resolution — new layers added 2026-12-12 PM.

Sits BELOW the hand-curated `_PEST_ALIASES` / `_PEST_EXPANSIONS` in
`cibrc_insecticide_normaliser.py` (those are authoritative overrides).
Each layer kicks in only if higher layers couldn't resolve the row:

    1. Numeric-only / empty drop    → report + skip
    2. Scientific-name → common     → full binomial, abbrev. genus,
                                      `spp.` genus-rollup
    3. Umbrella pest expansion      → "sucking pest" → per-crop list
    4. Multi-pest row-expansion     → "A; B; C" → N rows
    5. Fuzzy fallback (edit-dist 2) → catches CIBRC typos

The per-crop Cosh pest reverse index (step 0) is a shared foundation
all layers lean on — built lazily per-normalise-call from the
`cosh_pest_names: set[str]` input the normaliser already receives.

Design rules:
- Each layer can either (a) resolve to 1+ canonical pest suffixes, or
  (b) pass through to the next layer.
- Every resolution records a reason (`scientific_full`,
  `scientific_abbrev_genus`, `umbrella_sucking_pest`, …) so the
  normaliser report explains WHY a row changed.
- Hand-curated wins: if the existing dicts already handle a case,
  these layers never fire for it.
- Fuzzy match is intentionally LAST — regulatory data should prefer
  "unresolvable, flag for SE review" over "best-guess silently
  applied when confidence was middling."
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher


# ═════════════════════════════════════════════════════════════════════
# Step 0 — Per-crop Cosh pest reverse index (foundation)
# ═════════════════════════════════════════════════════════════════════

def build_crop_pest_index(
    cosh_pest_names: set[str],
) -> dict[str, dict]:
    """From Cosh's biological_names ("Crop - Pest"), build a per-crop
    reverse index used by all resolution layers.

    Returns::

        {
            crop_lower: {
                "exact": {pest_suffix_lower: original_suffix},
                "longest_first": [(pest_suffix_lower, original_suffix), ...],
                "by_genus": {genus_lower: [original_suffix, ...]},
            }
        }

    "exact" is for direct lookup. "longest_first" is used by the
    multi-pest splitter's greedy longest-match scan. "by_genus" is
    used by `spp.` resolution — maps genus initial (first word of
    scientific name) to Cosh pest suffixes known to share that genus
    on this crop; populated from `_SCIENTIFIC_TO_COMMON` at call-time
    because we need the common names to find Cosh entries.
    """
    by_crop: dict[str, dict] = {}
    for full in cosh_pest_names:
        if " - " not in full:
            continue
        crop, suffix = full.split(" - ", 1)
        crop_key = crop.strip().lower()
        suffix = suffix.strip()
        bucket = by_crop.setdefault(crop_key, {
            "exact": {}, "longest_first": [], "by_genus": {},
        })
        # "Fruit Borer/Helicoverpa Caterpillar" — slash variants are
        # Cosh aliases; index each side separately so pest strings in
        # CIBRC matching EITHER side resolve.
        for variant in suffix.split("/"):
            v = variant.strip()
            if v:
                v_low = v.lower()
                bucket["exact"].setdefault(v_low, v)
                bucket["longest_first"].append((v_low, v))

    # Sort longest-first per crop (for greedy substring match).
    for crop_key, bucket in by_crop.items():
        bucket["longest_first"].sort(key=lambda t: -len(t[0]))

    # Populate by_genus from scientific map: for each scientific name,
    # if ANY of its candidate common names is a Cosh pest for a crop,
    # index that pest under the genus (first word of the scientific
    # name). One scientific → multiple candidate commons supports
    # context-variant species like Helicoverpa armigera.
    for sci, candidates in _SCIENTIFIC_TO_COMMON.items():
        genus = sci.split()[0].lower() if sci else ""
        if not genus:
            continue
        for crop_key, bucket in by_crop.items():
            for common in candidates:
                common_low = common.lower()
                if common_low in bucket["exact"]:
                    orig = bucket["exact"][common_low]
                    if orig not in bucket["by_genus"].setdefault(genus, []):
                        bucket["by_genus"][genus].append(orig)
                    break  # first-matching candidate wins per scientific

    return by_crop


# ═════════════════════════════════════════════════════════════════════
# Step 1 — Numeric-only / empty detection
# ═════════════════════════════════════════════════════════════════════

_NUMERIC_PEST_RE = re.compile(r"^[\d\s\-/.,%+:()x×]*$")


def is_unresolvable_cell(suffix: str) -> bool:
    """True when the pest suffix is empty or carries no alphabetic
    character (pure numbers / dosage leakage / blank). Caller should
    DROP the row with an audit entry — extrapolating from adjacent
    rows risks silent regulatory miscategorisation."""
    if not suffix or not suffix.strip():
        return True
    if not re.search(r"[A-Za-z]", suffix):
        return True
    return bool(_NUMERIC_PEST_RE.match(suffix.strip()))


# ═════════════════════════════════════════════════════════════════════
# Step 2 — Scientific → common name map
# ═════════════════════════════════════════════════════════════════════
#
# Static dict built from pest biology knowledge. Keys are lowercased
# scientific binomials (Genus species). Values are Cosh-canonical
# English common names. Only entries that correspond to at least one
# Cosh pest on some crop are useful — the resolver cross-references
# against the per-crop index at lookup time.
#
# Keys OMIT the "spp." suffix — spp. rollup is handled by the by_genus
# bucket at resolution time.

# Values are LISTS of candidate Cosh canonicals. Same species often
# resolves to different Cosh pest names depending on the crop context
# (Helicoverpa armigera is "American Bollworm" on Cotton, "Fruit Borer"
# on Tomato / Okra, "Pod Borer" / "Helicoverpa Caterpillar" on legumes).
# The resolver tries each candidate against the per-crop index and
# picks the first that exists.
_SCIENTIFIC_TO_COMMON: dict[str, list[str]] = {
    # ── Lepidoptera (moths, caterpillars, borers) ───────────────────
    # Helicoverpa armigera is the most context-variant pest — many
    # Cosh canonicals across crops; order matters (first match wins).
    "helicoverpa armigera": [
        "American Bollworm",
        "Fruit Borer",
        "Helicoverpa Caterpillar",
        "Pod Borer / Helicoverpa Caterpillar",
        "Helicoverpa Caterpillar/Gram Pod Borer",
        "Fruit Borer/Helicoverpa Caterpillar",
    ],
    "pectinophora gossypiella": ["Pink Bollworm"],
    "earias vittella": ["Spotted Bollworm"],
    "earias insulana": ["Spiny Bollworm"],
    "spodoptera litura": ["Spodoptera Caterpillar", "Tobacco Caterpillar"],
    "spodoptera frugiperda": ["Fall Armyworm"],
    "spodoptera exigua": ["Spodoptera Caterpillar"],
    "plutella xylostella": ["Diamond Back Moth"],
    "leucinodes orbonalis": [
        "Shoot and Fruit Borer", "Shoot And Fruit Borer",
    ],
    "scirpophaga incertulas": ["Yellow Stem Borer", "Stem Borer"],
    "scirpophaga innotata": ["White Stem Borer", "Stem Borer"],
    "chilo partellus": ["Stem Borer"],
    "chilo suppressalis": ["Stem Borer"],
    "cnaphalocrocis medinalis": ["Leaf Folder"],
    "maruca vitrata": ["Spotted Pod Borer", "Pod Borer"],
    "maruca testulalis": ["Spotted Pod Borer"],
    "etiella zinckenella": ["Pod Borer"],
    "ostrinia furnacalis": ["Stem Borer"],
    "sesamia inferens": ["Pink Stem Borer", "Stem Borer"],
    "agrotis ipsilon": ["Cutworm"],
    "mythimna separata": ["Armyworm"],
    "achaea janata": ["Semilooper"],
    "diaphania indica": ["Leaf Webber"],
    "crocidolomia binotalis": ["Head Borer"],
    "cydia pomonella": ["Codling Moth"],
    "phthorimaea operculella": ["Potato Tuber Moth"],
    "tuta absoluta": ["Pinworm"],
    "bactrocera dorsalis": ["Fruit Fly"],
    "bactrocera cucurbitae": ["Fruit Fly"],
    "bactrocera zonata": ["Fruit Fly"],
    "dacus ciliatus": ["Fruit Fly"],
    "zeugodacus cucurbitae": ["Fruit Fly"],
    # ── Diptera (flies, midges, miners) ─────────────────────────────
    "liriomyza trifolii": ["Serpentine Leaf Miner", "Leaf Miner"],
    "liriomyza sativae": ["Serpentine Leaf Miner", "Leaf Miner"],
    "liriomyza huidobrensis": ["Serpentine Leaf Miner", "Leaf Miner"],
    "orseolia oryzae": ["Gall Midge"],
    "contarinia sorghicola": ["Gall Midge"],
    # ── Hemiptera (aphids, hoppers, bugs, whitefly) ─────────────────
    "aphis gossypii": ["Aphid"],
    "aphis craccivora": ["Aphid"],
    "aphis fabae": ["Aphid"],
    "myzus persicae": ["Aphid"],
    "lipaphis erysimi": ["Aphid"],
    "brevicoryne brassicae": ["Aphid"],
    "rhopalosiphum maidis": ["Aphid"],
    "rhopalosiphum padi": ["Aphid"],
    "schizaphis graminum": ["Aphid"],
    "bemisia tabaci": ["Whitefly"],
    "trialeurodes vaporariorum": ["Whitefly"],
    "nilaparvata lugens": ["Brown Plant Hopper"],
    "sogatella furcifera": ["White Backed Plant Hopper"],
    "nephotettix virescens": ["Green Leaf Hopper", "Leaf Hopper"],
    "nephotettix nigropictus": ["Green Leaf Hopper", "Leaf Hopper"],
    "amrasca biguttula": ["Leaf Hopper"],
    "amrasca devastans": ["Leaf Hopper"],
    "empoasca kerri": ["Leaf Hopper"],
    "idioscopus clypealis": ["Leaf Hopper"],
    "idioscopus nitidulus": ["Leaf Hopper"],
    "helopeltis antonii": ["Tea Mosquito Bug"],
    "helopeltis theivora": ["Tea Mosquito Bug"],
    "clavigralla gibbosa": ["Pod Bug"],
    "nezara viridula": ["Stink Bug"],
    "dysdercus cingulatus": ["Red Cotton Bug"],
    "dysdercus koenigii": ["Red Cotton Bug"],
    "oxycarenus laetus": ["Dusky Cotton Bug"],
    # ── Thysanoptera (thrips) ───────────────────────────────────────
    "scirtothrips dorsalis": ["Thrips", "Black Thrips"],
    "thrips tabaci": ["Thrips"],
    "thrips palmi": ["Thrips"],
    "frankliniella occidentalis": ["Thrips"],
    "frankliniella schultzei": ["Thrips"],
    "megalurothrips distalis": ["Thrips"],
    "retithrips syriacus": ["Thrips"],
    # ── Acari (mites) ───────────────────────────────────────────────
    "tetranychus urticae": [
        "Red Spider Mite", "Mite", "Mite/Spider Mite",
    ],
    "tetranychus cinnabarinus": ["Red Spider Mite", "Mite"],
    "tetranychus macfarlanei": ["Red Spider Mite", "Mite"],
    "polyphagotarsonemus latus": [
        "Yellow Mite", "Mite/Yellow Mite", "Mite",
    ],
    "oligonychus coffeae": ["Red Spider Mite", "Mite"],
    "aceria litchii": ["Erinose Mite"],
    "aceria mangiferae": ["Bud Mite"],
    "brevipalpus phoenicis": ["Scarlet Mite"],
    "panonychus citri": ["Citrus Red Mite"],
    # ── Pseudococcidae (mealybugs) ──────────────────────────────────
    "phenacoccus solenopsis": ["Mealybug"],
    "ferrisia virgata": ["Mealybug"],
    "maconellicoccus hirsutus": ["Mealybug"],
    "planococcus citri": ["Mealybug"],
    "paracoccus marginatus": ["Mealybug"],
    # ── Coleoptera (beetles, weevils, grubs) ────────────────────────
    "epilachna vigintioctopunctata": ["Hadda Beetle"],
    "henosepilachna vigintioctopunctata": ["Hadda Beetle"],
    "aulacophora foveicollis": ["Red Pumpkin Beetle"],
    "diabrotica undecimpunctata": ["Rootworm"],
    "myllocerus undecimpustulatus": ["Ash Weevil"],
    "holotrichia serrata": ["White Grub", "Root Grub/White Grub"],
    "holotrichia consanguinea": ["White Grub", "Root Grub/White Grub"],
    "anomala bengalensis": ["White Grub", "Root Grub/White Grub"],
    "lema praeusta": ["Shoot Weevil"],
    "callosobruchus chinensis": ["Pulse Beetle"],
    "callosobruchus maculatus": ["Pulse Beetle"],
    # ── Other ───────────────────────────────────────────────────────
    "meloidogyne incognita": ["Root Knot Nematode"],
    "meloidogyne javanica": ["Root Knot Nematode"],
    "pratylenchus coffeae": ["Root Lesion Nematode"],
    "radopholus similis": ["Burrowing Nematode"],
    "odontotermes obesus": ["Termite"],
    "microtermes obesi": ["Termite"],
}


# Abbreviated-genus patterns commonly seen in CIBRC xlsx cells:
# "L. trifolii", "H. armigera", "S. litura", etc. Keyed by the
# abbreviation shape (lowercase single-letter + period + species).
# Resolution: expand to full binomial by looking up the species name
# against _SCIENTIFIC_TO_COMMON — if exactly one entry's genus starts
# with that letter, we have a unique expansion. Ambiguous cases fall
# through to the fuzzy fallback.
_ABBREV_GENUS_RE = re.compile(r"^([a-z])\.\s*([a-z]+(?:\s+[a-z]+)*)$", re.IGNORECASE)


def resolve_scientific(
    raw_suffix: str,
    crop_bucket: dict,
) -> tuple[list[str], str] | None:
    """Try to resolve a pest suffix as a scientific name.

    Returns (resolved_common_names, reason) or None if not recognised.

    Reasons: `scientific_full`, `scientific_abbrev_genus`,
    `scientific_spp_rollup`.
    """
    if not raw_suffix or not crop_bucket:
        return None
    s = raw_suffix.strip().lower()

    # `spp.` rollup — strip the token, treat as "Genus spp."
    spp_match = re.match(r"^([a-z]+)\s+spp\.?$", s)
    if spp_match:
        genus = spp_match.group(1)
        candidates = crop_bucket.get("by_genus", {}).get(genus, [])
        if candidates:
            # Dedup while preserving order.
            seen, out = set(), []
            for c in candidates:
                if c.lower() not in seen:
                    seen.add(c.lower())
                    out.append(c)
            return (out, "scientific_spp_rollup")
        return None

    exact = crop_bucket.get("exact", {})

    def _first_matching(candidates: list[str]) -> str | None:
        for c in candidates:
            if c.lower() in exact:
                return exact[c.lower()]
        return None

    # Full binomial — direct lookup. Candidates are tried in order;
    # first one present on this crop wins.
    if s in _SCIENTIFIC_TO_COMMON:
        hit = _first_matching(_SCIENTIFIC_TO_COMMON[s])
        if hit:
            return ([hit], "scientific_full")
        return None

    # Abbreviated genus — "L. trifolii". Expand if exactly one entry's
    # genus starts with that letter + species matches.
    m = _ABBREV_GENUS_RE.match(s)
    if m:
        letter, species = m.group(1).lower(), m.group(2).lower()
        # Find all scientifics whose genus starts with `letter` AND
        # species component matches the tail.
        hits_sci = [
            sci for sci in _SCIENTIFIC_TO_COMMON
            if sci.startswith(letter) and sci.split(" ", 1)[1:] and
               sci.split(" ", 1)[1] == species
        ]
        if len(hits_sci) == 1:
            hit = _first_matching(_SCIENTIFIC_TO_COMMON[hits_sci[0]])
            if hit:
                return ([hit], "scientific_abbrev_genus")
    return None


# ═════════════════════════════════════════════════════════════════════
# Step 3 — Umbrella pest expansions (per-crop)
# ═════════════════════════════════════════════════════════════════════
#
# Keyed on (crop_lower, umbrella_term_lower). Values are LISTS of the
# specific Cosh pest suffixes the umbrella term expands to on that
# crop. The sucking-pest sets below are derived from the Cosh pest
# reverse index as of 2026-12-12; re-verify when Cosh adds a new
# feeding-group pest. User's bollworm singular/plural rule is also
# encoded here (singular = American only; plural = all four).

_UMBRELLA_EXPANSIONS: dict[tuple[str, str], list[str]] = {
    # ── Sucking pests (aphid + thrips + whitefly + leafhopper +
    #    mealybug + mite + mirid bug) — composition varies per crop
    #    based on what Cosh actually has.
    ("cotton", "sucking pest"): [
        "Aphid", "Leaf Hopper", "Mealybug", "Mirid Bug",
        "Mite", "Thrips", "Whitefly",
    ],
    ("cotton", "sucking pests"): [
        "Aphid", "Leaf Hopper", "Mealybug", "Mirid Bug",
        "Mite", "Thrips", "Whitefly",
    ],
    # CIBRC also writes "Sucking insects" (lowercase i) + "Sucking
    # Insects" — both lowercase to "sucking insects" in the key.
    ("cotton", "sucking insects"): [
        "Aphid", "Leaf Hopper", "Mealybug", "Mirid Bug",
        "Mite", "Thrips", "Whitefly",
    ],
    ("chilli", "sucking pest"): [
        "Aphid", "Leaf Hopper", "Mealybug",
        "Mite/Spider Mite", "Mite/Yellow Mite", "Thrips", "Whitefly",
    ],
    ("chilli", "sucking pests"): [
        "Aphid", "Leaf Hopper", "Mealybug",
        "Mite/Spider Mite", "Mite/Yellow Mite", "Thrips", "Whitefly",
    ],
    ("capsicum", "sucking pest"): [
        "Aphid", "Leaf Hopper", "Mealybug",
        "Mite/Spider Mite", "Mite/Yellow Mite", "Thrips", "Whitefly",
    ],
    ("capsicum", "sucking pests"): [
        "Aphid", "Leaf Hopper", "Mealybug",
        "Mite/Spider Mite", "Mite/Yellow Mite", "Thrips", "Whitefly",
    ],
    ("tomato", "sucking pest"): [
        "Aphid", "Leaf Hopper", "Mealybug",
        "Red Spider Mite", "Thrips", "Whitefly",
    ],
    ("tomato", "sucking pests"): [
        "Aphid", "Leaf Hopper", "Mealybug",
        "Red Spider Mite", "Thrips", "Whitefly",
    ],
    ("brinjal", "sucking pest"): [
        "Aphid", "Leaf Hopper", "Mealybug",
        "Mite", "Thrips", "Whitefly",
    ],
    ("brinjal", "sucking pests"): [
        "Aphid", "Leaf Hopper", "Mealybug",
        "Mite", "Thrips", "Whitefly",
    ],
    ("okra", "sucking pest"): [
        "Aphid", "Leaf Hopper", "Mealybug",
        "Mite", "Thrips", "Whitefly",
    ],
    ("okra", "sucking pests"): [
        "Aphid", "Leaf Hopper", "Mealybug",
        "Mite", "Thrips", "Whitefly",
    ],
    ("pigeon pea", "sucking pest"): [
        "Aphid", "Leaf Hopper", "Mealybug", "Mite", "Thrips", "Whitefly",
    ],
    ("pigeon pea", "sucking pests"): [
        "Aphid", "Leaf Hopper", "Mealybug", "Mite", "Thrips", "Whitefly",
    ],

    # ── Bollworm singular vs plural (user rule 2026-12-12):
    # SINGULAR "bollworm" on Cotton = American bollworm only
    # (Helicoverpa armigera is the default when unqualified).
    # PLURAL "bollworms" = all four Cosh canonicals.
    # Existing `_PEST_EXPANSIONS` in the normaliser currently maps
    # BOTH singular + plural → all four; the resolver layer overrides
    # the singular case.
    ("cotton", "bollworm"): ["American Bollworm"],
}


def resolve_umbrella(
    raw_suffix: str,
    crop_lower: str,
) -> tuple[list[str], str] | None:
    """Expand umbrella pest terms per crop. Returns (suffixes, reason)
    or None."""
    if not raw_suffix or not crop_lower:
        return None
    key = (crop_lower, raw_suffix.strip().lower())
    exps = _UMBRELLA_EXPANSIONS.get(key)
    if exps:
        return (exps, "umbrella_expansion")
    return None


# ═════════════════════════════════════════════════════════════════════
# Step 4 — Multi-pest row-expansion
# ═════════════════════════════════════════════════════════════════════

# Separator detection: semicolon is unambiguous, comma is risky (inside
# names), slash is ambiguous (Cosh uses slash for aliases), `+` and `&`
# work. For run-on text without separators, we rely on the per-crop
# longest-first greedy match.
_HARD_SEP_RE = re.compile(r"[;+&]")
_SOFT_SEP_RE = re.compile(r"\s{2,}")


def split_multi_pest(raw_suffix: str, crop_bucket: dict) -> list[str] | None:
    """Split a multi-pest cell into per-pest fragments.

    Two paths:
    (a) Hard separator present (`;` `+` `&`) — split on it.
    (b) No separator, but the suffix contains 2+ known Cosh pests as
        substrings — greedy longest-match over `crop_bucket["longest_first"]`.

    Returns the resolved pest suffixes list, or None if not multi-pest.
    """
    if not raw_suffix:
        return None
    s = raw_suffix.strip()

    # (a) Hard separator split
    if _HARD_SEP_RE.search(s):
        frags = [f.strip() for f in _HARD_SEP_RE.split(s) if f.strip()]
        if len(frags) >= 2:
            return frags

    # (b) Greedy longest-match over known Cosh pests
    longest_first = crop_bucket.get("longest_first", [])
    if not longest_first:
        return None
    remaining = s.lower()
    hits: list[str] = []
    seen_lower: set[str] = set()
    changed = True
    while changed and remaining.strip():
        changed = False
        for suffix_low, orig in longest_first:
            if suffix_low in remaining and suffix_low not in seen_lower:
                hits.append(orig)
                seen_lower.add(suffix_low)
                remaining = remaining.replace(suffix_low, " ", 1)
                changed = True
                break
    if len(hits) >= 2:
        return hits
    return None


# ═════════════════════════════════════════════════════════════════════
# Step 5 — Fuzzy fallback
# ═════════════════════════════════════════════════════════════════════

def resolve_fuzzy(
    raw_suffix: str,
    crop_bucket: dict,
    *,
    threshold: float = 0.88,
) -> tuple[list[str], str] | None:
    """Last-resort match: pick the single Cosh pest with highest
    sequence similarity to the raw suffix, IF above threshold.

    Deliberately conservative — a wrong fuzzy match silently
    mislabels a regulatory claim. When two candidates tie within 0.03
    of each other, we abstain (ambiguous).

    Returns (suffix, "fuzzy_edit_distance") or None.
    """
    if not raw_suffix or not crop_bucket:
        return None
    s = raw_suffix.strip().lower()
    if len(s) < 4:
        return None  # too short, high false-positive risk
    scored: list[tuple[float, str]] = []
    for suffix_low, orig in crop_bucket.get("longest_first", []):
        ratio = SequenceMatcher(None, s, suffix_low).ratio()
        if ratio >= threshold:
            scored.append((ratio, orig))
    if not scored:
        return None
    scored.sort(reverse=True)
    best_ratio, best_orig = scored[0]
    # Ambiguity guard: runner-up within 0.03 means we can't trust it.
    if len(scored) > 1 and scored[1][0] >= best_ratio - 0.03:
        return None
    return ([best_orig], "fuzzy_edit_distance")
