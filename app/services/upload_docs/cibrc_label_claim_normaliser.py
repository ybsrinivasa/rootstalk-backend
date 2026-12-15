"""CIBRC Insecticides Label Claim xlsx normaliser.

Companion to `crop_health_normaliser.py` but for a different source
document type — CIBRC-published Major Uses of Pesticides (Insecticides).
Unlike the agri-team Crop Health Advisory file which is one xlsx per
crop with stage/timing structure, this is ONE master xlsx spanning
every crop CIBRC has certified. Each row is a single (chemistry,
crop, pest) approval with regulatory metadata (dosage, waiting
period, application method, etc.). No OR/AND groups, no timing bands.

Columns (confirmed against RootsTalk_CIBRCInsecticides_Full (8).xlsx):
    Common Name of Input       — chemistry name (single OR "A + B" combo)
    Product Type               — "Single" | "Combination"
    a.i. (%)                   — numeric; combos carry "N + M"
    Formulation Type           — EC, SC, CG, DT, WP, etc.
    Crop Name                  — 100+ variants, many spelling drifts
    Pest Name                  — "{Crop} - {Pest}" format
    a.i. Dosage                — numeric, optional
    a.i. Dosage Unit           — e.g. "g/acre"
    Formulation Dosage         — numeric, PRIMARY dosage field
    Formulation Dosage Unit    — e.g. "ml/L of water"
    Application Method         — 8-value vocab
    Waiting Period (days)      — int, optional
    Volume per plant           — optional
    Volume per plant unit      — optional
    Dosage Note                — free-text notes on dosage computation

Pipeline mirrors crop_health_normaliser:
    1. Row-level auto-corrections (trim, crop-name alias canonicalise)
    2. Row validation (vocab + required + numeric)
    3. Skip-silent for multi-crop / junk rows (flagged in report)
    4. Cosh match report (crop, pest, common_name with combo tolerance,
       formulation, application_method, dosage_unit)
    5. Write normalised xlsx preserving all columns + an appended
       `_cosh_match_notes` column
"""
from __future__ import annotations

import io
import re
from collections import Counter, defaultdict
from typing import Any, Optional

from openpyxl import Workbook, load_workbook


# ── Column constants (match xlsx headers exactly) ───────────────────

COL_COMMON_NAME = "Common Name of Input"
COL_PRODUCT_TYPE = "Product Type"
COL_AI_CONC = "a.i. (%)"

# 2026-12-10 — liquid formulation codes where CIBRC's 'a.i. (%)'
# column actually carries g/L values for molecules labelled per the
# global "300 SC" shorthand (= 300 g/L SC, ≈ 30 %w/v at SG=1). User
# call: CIBRC lists Broflanilide as `300% SC` / Chlorfenapyr `240% SC`
# / Dimpropyridaz `120% SL` — physically impossible as percentages.
# Standard trade conversion is ÷10. Solid formulations (WP, WG, GR,
# DP, SG, SP, FG, WS, DS) are NOT in this set — a value >100 there is
# more likely a data-entry mistake worth human review, not a
# convention mis-label.
_LIQUID_FORMULATION_CODES = frozenset({
    "SC", "SL", "EC", "OD", "ME", "CS", "SE", "EW", "EO",
    "DC", "FS", "ZC", "ZE", "ZW", "OF", "OL", "AL", "GL",
    "AF",  # AF = Aqueous Flowable, identical to SC per user 2026-12-12.
})

# 2026-12-12 — formulation aliases. Simple one-to-one rewrites applied
# to the Formulation Type column (same column + normalised comparison
# shape as `_DOSAGE_UNIT_ALIASES`).
_FORMULATION_ALIASES: dict[str, str] = {
    # "AF" (Aqueous Flowable) is identical to "SC" (Suspension
    # Concentrate) for regulatory purposes per user call 2026-12-12.
    "af": "SC",
}

# 2026-12-12 — per-(common_name, ai%) formulation overrides for rows
# marked "Other" in Formulation Type. CIBRC uses "Other" as a catch-
# all when the registered product uses a formulation not in CIBRC's
# dropdown. User's per-molecule mapping resolves the specific
# formulation for each known case.
#
# Key shape: (common_name_lowered_ws_collapsed, ai_pct_str_lowered).
# Match against raw CIBRC values BEFORE substring rewrites + alias so
# the key reflects the agri-team's wording (e.g., "chlorpyrifos" not
# the post-rewrite "chlorpyriphos").
_FORMULATION_OTHER_OVERRIDES: dict[tuple[str, str], str] = {
    # Single-molecule overrides.
    ("quinalphos", "25"): "EC",
    ("quinalphos", "05"): "GR",
    ("quinalphos", "5"): "GR",
    ("carbosulfan", "06"): "GR",
    ("carbosulfan", "6"): "GR",
    ("cartap hydrochloride", "04"): "GR",
    ("cartap hydrochloride", "4"): "GR",
    ("chlorpyrifos", "10"): "GR",    # CIBRC pre-rewrite spelling
    ("chlorpyriphos", "10"): "GR",   # post-rewrite (safety belt)
    ("deltamethrin", "25"): "WDG",
    ("thiamethoxam", "1.2"): "GR",
    # Combo-molecule overrides. Keyed on the CIBRC combo CN form
    # before alias decoration — values like "7.3 + 36.4 + 40 + 400"
    # come straight from the a.i. (%) cell and are kept literal.
    ("cyantraniliprole + diafenthiuron + diafenthiuron + diafenthiuron",
     "7.3 + 36.4 + 40 + 400"): "SC",
    ("fluxametamide + bifenthrin", "5.81 + 5.81"): "EC",
    ("flubendiamide + emamectin benzoate", "5.75 + 1.92"): "ME",
    ("imidacloprid + carboxin + thiram", "18 + 22.5 + 22.5"): "WS",
    ("nitenpyram + pymetrozine", "20 + 60"): "WG",
}

# 2026-12-12 — (common_name, ai%) pairs where the registered formu-
# lation genuinely doesn't exist in Cosh. Rows are skipped silently
# rather than left as noisy unmatched Formulation Type rows. If Cosh
# adds the formulation later, remove.
_FORMULATION_NOT_IN_COSH: set[tuple[str, str]] = {
    # Fenvalerate 2% is a "Low Volume Formulation" — special formu-
    # lation code that Cosh's formulations catalog doesn't carry.
    ("fenvalerate", "02"),
    ("fenvalerate", "2"),
}
COL_FORMULATION = "Formulation Type"
COL_CROP = "Crop Name"
COL_PEST = "Pest Name"
COL_AI_DOSAGE = "a.i. Dosage"
COL_AI_DOSAGE_UNIT = "a.i. Dosage Unit"
COL_FORM_DOSAGE = "Formulation Dosage"
COL_FORM_DOSAGE_UNIT = "Formulation Dosage Unit"
COL_APPLICATION_METHOD = "Application Method"
COL_WAITING_PERIOD = "Waiting Period (days)"
COL_VOLUME_PER_PLANT = "Volume per plant"
COL_VOLUME_PER_PLANT_UNIT = "Volume per plant unit"
COL_DOSAGE_NOTE = "Dosage Note"

LIVE_COLS = [
    COL_COMMON_NAME, COL_PRODUCT_TYPE, COL_AI_CONC, COL_FORMULATION,
    COL_CROP, COL_PEST, COL_AI_DOSAGE, COL_AI_DOSAGE_UNIT,
    COL_FORM_DOSAGE, COL_FORM_DOSAGE_UNIT, COL_APPLICATION_METHOD,
    COL_WAITING_PERIOD, COL_VOLUME_PER_PLANT, COL_VOLUME_PER_PLANT_UNIT,
    COL_DOSAGE_NOTE,
]

NOTES_COL = "_cosh_match_notes"

REQUIRED_COLS = (
    COL_COMMON_NAME, COL_PRODUCT_TYPE, COL_CROP, COL_PEST,
    COL_FORM_DOSAGE, COL_FORM_DOSAGE_UNIT, COL_APPLICATION_METHOD,
)

ALLOWED_PRODUCT_TYPES = frozenset({"Single", "Combination"})


# ── Crop alias map ───────────────────────────────────────────────────
# CIBRC's doc has spelling drift that doesn't exist in Cosh. Maps raw
# library text (lowercased, whitespace-normalised) → Cosh canonical
# name. Extend as new variants appear in later CIBRC releases.

_CROP_ALIASES: dict[str, str] = {
    # Rice family — 7+ spellings all → "Rice"
    "paddy": "Rice",
    "paddy (rice)": "Rice",
    "paddy(rice)": "Rice",
    "paddy ( rice)": "Rice",
    "rice (paddy)": "Rice",
    "transplanted rice": "Rice",
    "rice-nursery": "Rice",
    "rice nursery": "Rice",
    # Millet / Sorghum
    "bajra": "Pearl Millet",
    "sorghum": "Jowar",
    # Red gram / Pigeon pea family
    "red gram": "Pigeon Pea",
    "redgram": "Pigeon Pea",
    "red gram (tur or arhar)": "Pigeon Pea",
    "red gram (arhar/tur)": "Pigeon Pea",
    "pigeon pea or redgram (arhar/tur)": "Pigeon Pea",
    "pigeon pea (tur/arhar)": "Pigeon Pea",
    "pigeon pea (red gram/arhar/tu r)": "Pigeon Pea",
    "pigeon pea (red gram/arhar/tur)": "Pigeon Pea",
    "arhar": "Pigeon Pea",
    "tur": "Pigeon Pea",
    # Chickpea family
    "bengal gram": "Chickpea",
    "chick pea": "Chickpea",
    "gram": "Chickpea",
    # Black gram
    "blackgram": "Black Gram",
    # Chilli variants (incl. typo with backtick)
    "chilli`": "Chilli",
    "chilies": "Chilli",
    "chili": "Chilli",
    # Pluralisations / typos
    "gherkins": "Gherkin",
    "mandarins": "Mandarin",
    "peaches": "Peach",
    "barely": "Barley",   # typo in CIBRC
    "soyabean": "Soybean",
    "ground nut": "Groundnut",
    "bittergourd": "Bitter Gourd",
    "ridgegourd": "Ridge Gourd",
    # Other vernacular
    "bhindi": "Okra",
    "bhindi (okra)": "Okra",
    "okra (bhindi)": "Okra",
    "lady's finger": "Okra",
    "ladyfinger": "Okra",
    "eggplant": "Brinjal",
    "peanut": "Groundnut",
    # Scope-qualified → canonical (strip the parenthetical scope note)
    "rose (ornamental)": "Rose",
    "tobacco (nursery)": "Tobacco",
    "tomato nursery": "Tomato",
    "okra (seed treatment)": "Okra",
    # Beans / French bean → French Beans. User confirmed 2026-12-06
    # that CIBRC's bare "Beans" maps to Cosh's French Beans entry;
    # 2026-12-07 additionally flagged "French bean" (singular) as
    # drift from Cosh's "French Beans" (title-case plural). My earlier
    # alias value was "French Bean" (singular) — fixed here to match
    # Cosh's actual canonical.
    "beans": "French Beans",
    "french bean": "French Beans",
    # Green Pea → Pea
    "green pea": "Pea",
    # Peas (plural) → Pea
    "peas": "Pea",
    # Apples (plural) → Apple
    "apples": "Apple",
    # Cluster Beans (plural) → Cluster Bean
    "cluster beans": "Cluster Bean",
    # Cherries (plural) → Cherry
    "cherries": "Cherry",
    # Roses (plural) → Rose
    "roses": "Rose",
    # 2026-12-13 — Fungicide doc additions. Extractor chemistry-
    # verified: CIBRC lists Moong and Urd separately, so "Bean" alone
    # must be French Beans (all three "Bean" fungicide claims — Rust,
    # Halo Blight, Damping Off — exist in Cosh only under French Beans;
    # Halo Blight is French-Beans-exclusive). Kidney bean is a French
    # Beans synonym by cultivar.
    "bean": "French Beans",
    "kidney bean": "French Beans",
    # Grape (singular, CIBRC) → Grapes (Cosh plural canonical).
    "grape": "Grapes",
    # Chilli variants observed on fungicide xlsx (adds to existing
    # chilies/chili/chilli`).
    "chillies": "Chilli",
    "chilly": "Chilli",
    # Pulse crops Cosh canonicals.
    "moong": "Green Gram",
    "greengram": "Green Gram",
    "urd": "Black Gram",
    "urid": "Black Gram",
    # Betel → Betel Vine (Cosh canonical carries the "Vine" suffix).
    "betel": "Betel Vine",
    # Cowpea → Cow Pea (Cosh uses the space-separated form).
    "cowpea": "Cow Pea",
    # Soya bean (space-separated) → Soybean (Cosh single word).
    "soya bean": "Soybean",
    # Cluster bean synonym.
    "guar": "Cluster Bean",
    # Finger millet / ragi.
    "ragi": "Finger Millet",
    # Pearl millet synonym (no space).
    "pearlmillet": "Pearl Millet",
    # Maize synonym.
    "corn": "Maize",
}


# ── Common Name of Input substring rewrites ──────────────────────────
# Case-insensitive regex substitutions applied to Common Name BEFORE
# the exact-alias lookup below. Use these for spelling normalisations
# that need to apply WHEREVER the molecule name appears — as a
# standalone, inside a combo, or in any permutation. Exact-match
# aliases only handle one specific permutation.
#
# Each entry is (compiled_pattern, replacement, correction_reason).
# Replacement always wins on casing — e.g. "CHLORPYRIFOS" and
# "chlorpyrifos" both become "Chlorpyriphos".
_COMMON_NAME_SUBSTRING_REWRITES: list[tuple[re.Pattern, str, str]] = [
    # 2026-12-06: user call — treat all "Chlorpyrifos" (no 'h') as
    # "Chlorpyriphos" (with 'h'). CIBRC is inconsistent: 56 rows use
    # the -fos spelling, 11 use -phos. Cosh uses -phos exclusively.
    (
        re.compile(r"chlorpyrifos", re.IGNORECASE),
        "Chlorpyriphos",
        "common_name_chlorpyrifos_to_chlorpyriphos",
    ),
    # 2026-12-06: user call — all Lambda cyhalothrin variants
    # canonicalise to "Lambda-cyhalothrin". Covers "Lambda cyhalothrin"
    # (space), "Lambda-Cyhalothrin" (capital C), "lambda cyhalothrin"
    # (all lower), etc. 25 rows across 7 variant spellings.
    (
        re.compile(r"lambda[\s\-]?cyhalothrin", re.IGNORECASE),
        "Lambda-cyhalothrin",
        "common_name_lambda_cyhalothrin_canonical",
    ),
]


# ── Common Name of Input exact-match alias map ───────────────────────
# Applied AFTER the substring rewrites above, so keys reference the
# POST-rewrite form (e.g. "profenofos + lambda-cyhalothrin", not
# "profenofos + lambda cyhalothrin"). Lookup is case-insensitive.
#
# CIBRC often writes combo chemistries as bare molecule names
# ("Acetamiprid + Chlorpyrifos"); Cosh carries them decorated with
# AI% + formulation ("Acetamiprid 0.4% + Chlorpyriphos 20% EC"). Also
# covers isolated spelling drift (Ethofenoprox → Etofenprox) and
# Cosh's slash-form canonicals (Flumite → Flumite / Flufenzine).
_COMMON_NAME_ALIASES: dict[str, str] = {
    # ── Spelling fixes (user audit 2026-12-06)
    "ethofenoprox": "Etofenprox",
    # Note: "Lambda cyhalothrin" (standalone, 4 rows) is handled by the
    # substring rewrite above — no exact alias needed.
    # ── Slash-form Cosh canonicals
    "flumite": "Flumite / Flufenzine",
    # ── Combo bare → combo decorated. One-to-one mapping; each entry
    # represents ONE specific CIBRC-registered product (AI% +
    # formulation uniquely identifies it). Keys match the POST-substring
    # form of the Common Name.
    "cyantraniliprole + diafenthiuron + diafenthiuron + diafenthiuron":
        "Cyantraniliprole 7.3% + Diafenthiuron 36.4% SC",
    "acetamiprid + chlorpyriphos":
        "Acetamiprid 0.4% + Chlorpyriphos 20% EC",
    "flubendiamide + kresoxim methyl":
        "Flubendiamide 7.5% + Kresoxim-methyl 37.5% SC",
    "flonicamid + fipronil":
        "Flonicamid 20% + Fipronil 8% SC",
    # Note: Cosh orders this one Fipronil-first even though CIBRC
    # lists it Isoprothiolane-first.
    "isoprothiolane + fipronil":
        "Fipronil 5% + Isoprothiolane 28% EC",
    "chlorpyriphos + alphacypermethrin":
        "Chlorpyriphos 16% + Alphacypermethrin 1% EC",
    "bifenthrin + thiamethoxam":
        "Bifenthrin 10% + Thiamethoxam 5% SE",
    "beta-cyfluthrin + imidacloprid":
        "Beta-cyfluthrin 8.49% + Imidacloprid 19.81% OD",
    # Keyed on post-substring form — CIBRC writes
    # "Profenofos + Lambda Cyhalothrin"; substring rewrite converts
    # to "Profenofos + Lambda-cyhalothrin"; this exact alias then
    # decorates with AI% + formulation.
    "profenofos + lambda-cyhalothrin":
        "Profenofos 40% + Lambda-cyhalothrin 1.5% EC",
    # CIBRC writes "Cartap Hydrochloride + Emamectin benzoate"
    # (lowercase 'b'). Lower-cased key handles that.
    "cartap hydrochloride + emamectin benzoate":
        "Cartap Hydrochloride 7.5% + Emamectin Benzoate 0.25% GR",
    "cartap hydrochloride + buprofezin":
        "Cartap Hydrochloride 50% + Buprofezin 10% WP",
    # CIBRC orders this one Chlorantraniliprole-first; Cosh canonical
    # orders Thiamethoxam-first (second instance of this kind of swap,
    # after Isoprothiolane+Fipronil).
    "chlorantraniliprole + thiamethoxam + fipronil":
        "Thiamethoxam 1.25% + Fipronil 1.25% + Chlorantraniliprole 0.60% GR",
    "fluxametamide + flonicamid + abamectin":
        "Fluxametamide 5% + Flonicamid 15% + Abamectin 1.5% ME",
    "pyrifluquinazon + buprofezin":
        "Pyrifluquinazon 6% + Buprofezin 30% SC",
    "nitenpyram + pymetrozine":
        "Nitenpyram 20% + Pymetrozine 60% WG",
    # 2026-12-12 PM user batch — more combo-bare → combo-decorated.
    # Fenobucarb carries the "(BPMC)" annotation in Cosh (BPMC is
    # the chemical acronym for 2-sec-Butylphenyl methylcarbamate =
    # Fenobucarb). Same molecule, Cosh prefers the annotated form.
    "fenobucarb 20% + buprofezin 5% se":
        "Fenobucarb (BPMC) 20% + Buprofezin 5% SE",
    # Bare-combo variant observed on v37 rows 2009 + 2010 (no %, no
    # formulation suffix in CN; the AI% and Formulation Type columns
    # carry the info). Same Cosh canonical.
    "fenobucarb + buprofezin":
        "Fenobucarb (BPMC) 20% + Buprofezin 5% SE",
    # Triple combo observed on v37 rows 2011-2013 — Cosh DOESN'T use
    # the (BPMC) annotation here (verified 2026-12-12 against the
    # common_names_of_inputs catalog). Match Cosh verbatim.
    "fenobucarb + buprofezin + acephate":
        "Fenobucarb 22.5% + Buprofezin 11.25% + Acephate 2.5% ME",
    # CIBRC lists molecules in input order (Imidacloprid first);
    # Cosh canonical reorders (Carboxin first). Also adds WS formu-
    # lation suffix absent from CIBRC CN column.
    "imidacloprid + carboxin + thiram":
        "Carboxin 22.5% + Thiram 22.5% + Imidacloprid 18% WS",
    "fluxametamide + bifenthrin":
        "Fluxametamide 5.81% + Bifenthrin 5.81% EC",

    # 2026-12-13 — bare CIBRC "Sulphur" → Cosh's Chemical-Pesticides
    # canonical "Wettable Sulphur". The 47 CIBRC Sulphur rows span
    # multiple AI%/formulations (80% WP, 85% DP, 80% WG, 40% SC,
    # 55.16% SC, 52% FS) — all are micronised elemental sulphur
    # products registered as wettable sulphur. Cosh has decorated
    # entries (`Sulphur 80% WDG`, `Sulphur 90%`, etc.) but those are
    # currently tagged as Chemical Fertilizer products; the SE picks
    # the umbrella "Wettable Sulphur" at compose time and the AI% +
    # formulation columns carry the row-specific detail.
    "sulphur": "Wettable Sulphur",

    # ── 2026-12-13 fungicide xlsx batch ─────────────────────────────
    # "Pyraclostrobin Al" is a CIBRC printing error on p.13 of the
    # 30.09.2026 Fungicide MUP — "AL" denotes an aluminium salt,
    # which pyraclostrobin isn't. All six independent signals
    # (80% WP strength, grape rate ≈ 2 g/L, water-mould disease
    # targets, Fosetyl-Al combo filings elsewhere in the PDF, F-
    # section placement) point to Fosetyl-Al. CIBRC wording preserved
    # in the extractor output; alias applied here.
    "pyraclostrobin al": "Fosetyl-Al",
    "pyraclostrobin al 80% wp": "Fosetyl-Al",
    # Kresoxim-methyl bare — Cosh canonical uses space, not hyphen,
    # on the bare form. Combos in Cosh inconsistently use the hyphen;
    # exact-alias only fires on the bare form so combo matches stay
    # intact.
    "kresoxim-methyl": "Kresoxim methyl",
    # Streptomycin Sulphate + Tetracycline Hydrochloride — Cosh
    # canonical PRESERVES two typos ("Tetracylin" missing a 'c',
    # "hydrocloride" missing 'h'). Alias matches Cosh verbatim.
    "streptomycin sulphate + tetracycline hydrochloride":
        "Streptomycin sulphate + Tetracylin hydrocloride",
    # Metalaxyl-M + Mancozeb — Cosh combo forms use "Metalaxyl M"
    # (space, no hyphen). Alias strips hyphen; L2-linked stripped
    # form picks up both 3.9%+64% WG and 4%+64% WP via combo-match.
    "metalaxyl-m + mancozeb": "Metalaxyl M + Mancozeb",
    # Boscalid + Pyraclostrobin — Cosh orders Pyraclostrobin first.
    "boscalid + pyraclostrobin":
        "Pyraclostrobin 12.8% + Boscalid 25.2% WG",
    # Note: "Tetraniliprole + Lambda-cyhalothrin" in CIBRC is already
    # in the post-substring form (CIBRC happens to use the Cosh
    # hyphenation here); exact alias just decorates it.
    "tetraniliprole + lambda-cyhalothrin":
        "Tetraniliprole 16% + Lambda-cyhalothrin 10% OD",
    # ── Known no-commercial-brand (DO NOT alias, DO NOT delete)
    # Some CIBRC-registered label-claim combos have no commercial
    # product in the market, so Cosh doesn't catalogue them — the
    # Cosh Common Name match will stay unmatched for these and
    # that's correct. Documenting them here so future audits of
    # unmatched entries don't waste time looking for an alias.
    # User call 2026-12-06:
    #   - "Lambda-cyhalothrin + Lufenuron" (3 rows post-substring
    #     normalisation from "Lambda cyhalothrin + Lufenuron") —
    #     no commercial brand.
}


# ── Application method alias map ─────────────────────────────────────
# CIBRC's application method vocab drifts from Cosh's. Applied during
# row auto-correction on the Application Method column. Case-insensitive.
_APPLICATION_METHOD_ALIASES: dict[str, str] = {
    # User call 2026-12-06 — CIBRC writes "Nursery Seedling Drench",
    # Cosh canonical is "Seedling Dip". Accept the shorter variant
    # too since the SE may rephrase in future releases.
    "seedling drench": "Seedling Dip",
    "nursery seedling drench": "Seedling Dip",
    # 2026-12-13 — CIBRC fungicide xlsx uses the shorter "Post-harvest
    # Dip"; Cosh canonical is "Post-harvest Dipping".
    "post-harvest dip": "Post-harvest Dipping",
}


# ── Dosage unit alias map ────────────────────────────────────────────
# CIBRC appends "of water" / uses per-tree, per-sucker — Cosh's
# canonical forms drop the "of water" suffix and use "/plant" for
# any per-plant scope. Applied to both a.i. Dosage Unit and
# Formulation Dosage Unit columns during row auto-correction.
# Case-insensitive match on the trimmed value.
_DOSAGE_UNIT_ALIASES: dict[str, str] = {
    "ml/l of water": "ml/L",
    "g/l of water": "g/L",
    "g/tree": "g/plant",
    "ml/tree": "ml/plant",
    "g/sucker": "g/plant",
}


# ── Pest alias / expansion map ───────────────────────────────────────
# CIBRC's pest names drift from Cosh's biological_names catalog. Three
# correction patterns per the SE's audit on 2026-12-06:
#   (1) Scoped rename — one CIBRC pest → one Cosh canonical, scoped by
#       crop (same "Jassid" might mean different pest in a different
#       crop; be explicit).
#   (2) Global rename — the renaming applies regardless of crop
#       (e.g. "Jassids" → "Leaf hoppers" everywhere).
#   (3) One-to-many expansion — CIBRC lumps several pests into one row
#       ("Cotton - bollworms"); Cosh wants each separately. We
#       duplicate the input row, one output per expanded pest,
#       preserving every other column verbatim.
#
# Extend any of these three as new CIBRC drift surfaces.
# Keys are lowercased + trimmed with trailing punctuation stripped so
# messy variants like "Fruit borer -" collapse to the canonical bucket.

# (1) Scoped rename: (crop_canonical_lower, raw_pest_suffix_key) →
#     canonical pest suffix.
_PEST_ALIASES: dict[tuple[str, str], str] = {
    # ── Rice hopper family (user call 2026-12-07): three canonicals
    # Brown Plant Hopper / White Backed Plant Hopper / Green Leaf
    # Hopper. CIBRC splits multi-word pest names across cells, so
    # many stubs need mapping back to a canonical. Ambiguous leftovers
    # (bare "Hopper", "Plant", "Leaf") go to _PEST_SKIPS above.
    ("rice", "yellow stem borer"): "Stem Borer",
    # Brown Plant Hopper
    ("rice", "brown plant"): "Brown Plant Hopper",
    ("rice", "brown"): "Brown Plant Hopper",      # super-truncated
    ("rice", "pests: brown plant"): "Brown Plant Hopper",  # 1 compound row
    ("rice", "hopper (bph)"): "Brown Plant Hopper",        # BPH = Brown Plant Hopper
    # White Backed Plant Hopper (adds to the existing white/backed aliases)
    ("rice", "white"): "White Backed Plant Hopper",
    ("rice", "backed plant hopper"): "White Backed Plant Hopper",
    ("rice", "backed plant"): "White Backed Plant Hopper",
    ("rice", "backed plant hopper and"): "White Backed Plant Hopper",
    ("rice", "white back plant"): "White Backed Plant Hopper",
    ("rice", "white back plant hopper"): "White Backed Plant Hopper",
    ("rice", "back plant hopper"): "White Backed Plant Hopper",  # typo "Back"
    ("rice", "white backed"): "White Backed Plant Hopper",
    # Green Leaf Hopper (per user's three-canonical model; was previously
    # aliased to "Leaf Hopper" but the user wants the more specific form)
    ("rice", "green leaf hopper"): "Green Leaf Hopper",
    ("rice", "green leaf"): "Green Leaf Hopper",
    ("rice", "green"): "Green Leaf Hopper",       # super-truncated
    # Compound multi-pest / redundant-prefix rows — pick the dominant
    # canonical. Downstream de-dupes on (crop, pest, chemical, dosage).
    ("rice", "rice leaf hopper"): "Leaf Hopper",   # redundant "Rice -" prefix
    ("rice", "rice leaf folder"): "Leaf Folder",
    ("rice", "green leaf hopper rice leaf hopper"): "Green Leaf Hopper",
    # ── Cotton bollworm family (user audit 2026-12-07):
    # Four Cosh canonicals exist — American/Pink/Spiny/Spotted Bollworm.
    # Egyptian bollworm is another name for Spotted bollworm (per user).
    # Rows 739-742 + 745 in the current xlsx are TRUNCATED versions
    # (CIBRC dropped the suffix): "Spotted"/"Spiny"/"Pink"/"American"
    # on their own as pest names. Direct aliases to the full canonical.
    # Note: "boll worm" / "boll worms" variants are handled upstream
    # by _PEST_SUBSTRING_REWRITES (collapse to Bollworm / Bollworms),
    # so aliases key on the collapsed form.
    ("cotton", "spotted"): "Spotted Bollworm",
    ("cotton", "spiny"): "Spiny Bollworm",
    ("cotton", "pink"): "Pink Bollworm",
    ("cotton", "american"): "American Bollworm",
    ("cotton", "egyptian bollworm"): "Spotted Bollworm",
    # ── Brinjal — 7 variants all mean Shoot and Fruit Borer
    ("brinjal", "fruit"): "Shoot and Fruit Borer",
    ("brinjal", "fruit borer"): "Shoot and Fruit Borer",
    ("brinjal", "fruit and"): "Shoot and Fruit Borer",
    ("brinjal", "shoot"): "Shoot and Fruit Borer",
    ("brinjal", "shoot borer"): "Shoot and Fruit Borer",
    ("brinjal", "shoot and fruit borer"): "Shoot and Fruit Borer",
    # Epilachna is the scientific genus for Hadda Beetle. "Epilachna
    # grub" = the larval stage of the same pest. Cosh canonical is
    # "Brinjal - Hadda Beetle". User call 2026-12-07.
    ("brinjal", "epilachna grub"): "Hadda Beetle",
    # ── Chickpea
    ("chickpea", "pod borer"): "Pod Borer / Helicoverpa Caterpillar",
    # Cotton Aphids handled globally — see _PEST_ALIASES_GLOBAL below.

    # ── Pigeon Pea pod-borer family (user call 2026-12-07): bare
    # "Spotted" is a truncation of Spotted Pod Borer. Scientific name
    # "Maruca vitrata" = Spotted Pod Borer. The three canonicals are
    # Gram/Spotted/Spiny Pod Borer; generic "Pod borer" expands to all
    # three (handled in _PEST_EXPANSIONS below).
    ("pigeon pea", "spotted"): "Spotted Pod Borer",
    ("pigeon pea", "maruca vitrata"): "Spotted Pod Borer",

    # ── Leaf Miner → Serpentine Leaf Miner (user call 2026-12-07):
    # Cosh canonicalises "Leaf Miner" as "Serpentine Leaf Miner" ONLY
    # for 5 crops (where Liriomyza trifolii is the dominant leaf-mining
    # species): Tomato, Capsicum, Chilli, Cotton, Castor. For all
    # other crops Cosh uses bare "Leaf Miner" — so this rewrite is
    # scoped, not global. Applying globally would move values from
    # matching to non-matching for Groundnut, Citrus, Gherkin, etc.
    ("tomato", "leaf miner"): "Serpentine Leaf Miner",
    ("tomato", "liriomyza trifolii"): "Serpentine Leaf Miner",
    ("tomato", "and leaf miner"): "Serpentine Leaf Miner",  # stray "and" prefix (1 row)
    ("capsicum", "leaf miner"): "Serpentine Leaf Miner",
    ("capsicum", "liriomyza trifolii"): "Serpentine Leaf Miner",
    ("chilli", "leaf miner"): "Serpentine Leaf Miner",
    ("chilli", "liriomyza trifolii"): "Serpentine Leaf Miner",
    ("cotton", "leaf miner"): "Serpentine Leaf Miner",
    ("cotton", "liriomyza trifolii"): "Serpentine Leaf Miner",
    ("castor", "leaf miner"): "Serpentine Leaf Miner",
    ("castor", "liriomyza trifolii"): "Serpentine Leaf Miner",
    # Redundant-prefix leaf-miner variants (CIBRC occasionally repeats
    # the crop name inside the pest). Non-Serpentine crops → bare
    # "Leaf Miner".
    ("groundnut", "groundnut leaf miner"): "Leaf Miner",
    ("mustard", "mustard leaf miner"): "Leaf Miner",
    # Watermelon's Liriomyza trifolii → bare "Leaf Miner" because
    # Cosh doesn't have a Serpentine Leaf Miner canonical for
    # Watermelon (only the 5 crops above have it).
    ("watermelon", "liriomyza trifolii"): "Leaf Miner",

    # ── Okra Shoot And Fruit Borer family (user call 2026-12-07):
    # Cosh canonical is "Okra - Shoot And Fruit Borer" (capital "And").
    # Also exists: "Okra - Fruit Borer/Helicoverpa Caterpillar" (for
    # the explicit Helicoverpa case, handled by the earlier alias
    # above). CIBRC truncates / fragments heavily — Shoot, Fruit,
    # Borer, Fruit borer, Shoot borer, Shoot /Fruit borer, etc. All
    # map to the single Cosh canonical.
    ("okra", "shoot"): "Shoot And Fruit Borer",
    ("okra", "shoot borer"): "Shoot And Fruit Borer",
    ("okra", "shoot /fruit borer"): "Shoot And Fruit Borer",
    ("okra", "borer"): "Shoot And Fruit Borer",
    ("okra", "fruit"): "Shoot And Fruit Borer",
    ("okra", "fruit borer"): "Shoot And Fruit Borer",
    ("okra", "fruit borers"): "Shoot And Fruit Borer",
    # Compound rows where Shoot/Fruit Borer is one of several pests
    # mentioned — pick that canonical (library downstream de-dupes).
    ("okra", "spodoptera caterpillar fruit borer"): "Shoot And Fruit Borer",
    ("okra", "aphid- aphis gossypii shoot"): "Shoot And Fruit Borer",
    # Okra Mite family — Cosh has only bare "Okra - Mite"; all Red
    # Spider Mite variants map here. Trailing-"and" case too.
    ("okra", "red spider mite"): "Mite",
    ("okra", "red spider mites"): "Mite",
    ("okra", "mites and"): "Mite",

    # ── Cardamom + Castor Shoot and Capsule Borer (user call 2026-12-07):
    # User consolidated Cosh so the canonical is "Shoot and Capsule
    # Borer" (combined) for both crops. Standalone "Capsule Borer" was
    # removed from Cosh; standalone "Shoot Borer" still exists on
    # Cardamom but any CIBRC variant maps to the combined canonical
    # per user intent. Panicle (borer) on Cardamom is also the same
    # pest per user (2026-12-07 follow-up).
    ("cardamom", "shoot"): "Shoot and Capsule Borer",
    ("cardamom", "shoot borer"): "Shoot and Capsule Borer",
    ("cardamom", "capsule borer"): "Shoot and Capsule Borer",
    ("cardamom", "panicle"): "Shoot and Capsule Borer",
    ("cardamom", "panicle borer"): "Shoot and Capsule Borer",
    # Castor — forward-looking (not in current xlsx but CIBRC may add)
    ("castor", "shoot"): "Shoot and Capsule Borer",
    ("castor", "shoot borer"): "Shoot and Capsule Borer",
    ("castor", "capsule borer"): "Shoot and Capsule Borer",

    # ── Tea Mosquito Bug (user call 2026-12-07): Cosh canonical is
    # "Tea - Tea Mosquito Bug" (the crop prefix is repeated inside the
    # pest name because "Tea Mosquito Bug" is the common name of the
    # specific insect — Helopeltis antonii). CIBRC's bare "Mosquito
    # bug" needs the "Tea" repeated. Variants that already start with
    # "Tea " match Cosh via case-insensitive tolerance; only the bare
    # forms need aliasing here (8 rows).
    ("tea", "mosquito bug"): "Tea Mosquito Bug",
    # Pure "Tea - Tea" cells (garbled, 2 rows) also map to Tea
    # Mosquito Bug per user intent (it's the most common Tea-specific
    # pest; garbled rows most likely dropped the "Mosquito Bug" suffix
    # during data entry).
    ("tea", "tea"): "Tea Mosquito Bug",

    # ── Other Tea cleanups (user call 2026-12-07)
    # Looper family → Cosh's "Tea - Semilooper" (same pest; Cosh has
    # only one looper canonical for Tea).
    ("tea", "looper"): "Semilooper",
    ("tea", "lopper"): "Semilooper",       # observed typo
    ("tea", "tea looper"): "Semilooper",   # redundant prefix
    # "Hopper caterpillar" is also Semilooper per user.
    ("tea", "hopper caterpillar"): "Semilooper",
    # Generic "Caterpillar" on Tea = Semilooper per user 2026-12-07.
    ("tea", "caterpillar"): "Semilooper",
    # Redundant prefix: "Tea - Tea Thrips" → "Tea - Thrips"
    ("tea", "tea thrips"): "Thrips",

    # ── 2026-12-07 batch of 16 pest-name canonicalisations (user call).
    # Each entry below maps a CIBRC variant to its Cosh canonical.
    # Trailing "and" + punctuation are handled generically by
    # `_strip_trail`; these aliases cover the specific per-crop renames.
    ("brinjal", "red spider mite"): "Mite",
    ("sugarcane", "top borer"): "Top Shoot Borer",
    ("sugarcane", "top"): "Top Shoot Borer",
    ("soybean", "green semilooper"): "Semilooper",
    ("rice", "folder"): "Leaf Folder",       # truncation
    # Tomato - Tomato fruit borer (redundant prefix) → Fruit Borer.
    # The generic "Tomato - Fruit Borer" case already matches Cosh.
    ("tomato", "tomato fruit borer"): "Fruit Borer",
    # Rose Mite variants — Cosh has only bare "Rose - Mite"; all
    # specific-species variants (Two Spotted, Red Spider, Spider)
    # map to the generic.
    ("rose", "two spotted"): "Mite",
    ("rose", "two spotted mite"): "Mite",
    ("rose", "two spotted mites"): "Mite",
    ("rose", "red spider mite"): "Mite",
    ("rose", "red spider mites"): "Mite",
    ("rose", "spider mite"): "Mite",
    # Chilli split-fragments from "Tobacco caterpillar" — the sibling
    # fragment is usually the other half. Both land on Spodoptera
    # Caterpillar (Cosh canonical, matches the existing global rewrite).
    ("chilli", "tobacco"): "Spodoptera Caterpillar",
    ("chilli", "caterpillar"): "Spodoptera Caterpillar",
    # Pyrilla = Leaf Hopper on Sugarcane (common name for the pest
    # Pyrilla perpusilla, which Cosh catalogues as Leaf Hopper).
    ("sugarcane", "pyrilla"): "Leaf Hopper",
    # Gray/Grey Weevil = Ash Weevil in Cotton context.
    ("cotton", "grey weevil"): "Ash Weevil",
    ("cotton", "gray weevil"): "Ash Weevil",   # future-proofing
    # Mustard - Sawfly (bare) → Mustard Sawfly (Cosh's canonical
    # repeats "Mustard" because it's the common name of the species,
    # Athalia lugens proxima).
    ("mustard", "sawfly"): "Mustard Sawfly",
    # Apple Red Spider Mite → Apple - Mites (Cosh keeps European Red
    # Mite and Two Spotted Mite as separate canonicals; the generic
    # Red Spider Mite + Mite / Mites variants fold into bare Mites).
    ("apple", "red spider mite"): "Mites",
    # Groundnut Leaf feeder = Leaf Miner (Cosh canonical).
    ("groundnut", "leaf feeder"): "Leaf Miner",

    # ── 2026-12-07 batch #2 of 17 pest-name canonicalisations.
    ("soybean", "leaf worm"): "Leaf Webber",
    # "Paddy (Rice) - Rice Hispa" → crop canonicalises to Rice, then
    # redundant "Rice" prefix on pest drops.
    ("rice", "rice hispa"): "Hispa",
    # Rice Stem Borer redundant-prefix variant (my existing alias
    # ("rice", "yellow stem borer") → "Stem Borer" is a sibling pattern).
    ("rice", "rice stem borer"): "Stem Borer",
    # Rice - Blight truncation (Cosh has Bacterial Blight, Leaf Blight,
    # Sheath Blight — the generic "Blight" per user maps to Bacterial).
    ("rice", "blight"): "Bacterial Blight",
    # Apple Spider Mite family — Cosh keeps European Red Mite and Two
    # Spotted Mite as separate canonicals; anything else that reads as
    # a generic "spider mite" variant folds into bare Mites.
    ("apple", "spotted red"): "Mites",
    ("apple", "spider mite"): "Mites",
    ("apple", "european red spider mite"): "Mites",
    # Chilli Fruit/Shoot Borer — Cosh has only "Chilli - Fruit Borer"
    # (no Shoot Borer entry for Chilli). Both the Fruit truncation
    # and the Shoot Borer variant fold into Fruit Borer per user.
    ("chilli", "fruit"): "Fruit Borer",
    ("chilli", "shoot borer"): "Fruit Borer",
    # Tomato - Whitefly fly (stray "fly" after my substring collapse
    # of "white fly" → "Whitefly"; original CIBRC must have had "White
    # fly fly" — probably a copy-paste duplication).
    ("tomato", "whitefly fly"): "Whitefly",
    # Apple "Woolly Aphid" is the Cosh canonical (two L's, verified
    # 2026-12-12 against cosh_pest_list CSV). The earlier assumption
    # that Cosh used "Wooly Aphid" (single L) was wrong — the alias
    # was degrading correct inputs to the typo. Both single- and
    # double-L inputs now converge on "Apple - Woolly Aphid" via the
    # wooly/wolly → Woolly substring rewrites + the existing Cosh
    # exact match.
    # Brinjal nematode family — user generalises all specific species
    # (Root knot, Reniform) to Cosh's bare "Nematode" entry. Cosh does
    # keep "Brinjal - Reniform Nematode" separately but user's intent
    # is to fold into the generic.
    ("brinjal", "root knot nematode"): "Nematode",
    ("brinjal", "reni form nematode"): "Nematode",
    # Peach Leaf curl aphid (and plural variant for Peaches crop which
    # canonicalises to Peach). Both singular + plural alias keys since
    # dict lookup is exact on the suffix.
    ("peach", "leaf curl aphid"): "Aphid",
    ("peach", "leaf curl aphids"): "Aphid",

    # ── Mango Leaf Hoppers family (user call 2026-12-07): Cosh
    # canonical is "Mango - Leaf Hoppers" (plural). CIBRC has many
    # variants that all refer to the same pest complex (mainly
    # Idioscopus niveosparsus / I. nitidulus / Amritodus atkinsoni).
    # Hopper/Leaf hopper/Idioscopus/I. niveosparsus → Leaf Hoppers.
    ("mango", "hopper"): "Leaf Hoppers",
    ("mango", "hoppers"): "Leaf Hoppers",
    ("mango", "leaf hopper"): "Leaf Hoppers",       # singular drift
    ("mango", "mango hopper"): "Leaf Hoppers",      # redundant "Mango" prefix
    ("mango", "mango hoppers"): "Leaf Hoppers",     # redundant + plural
    ("mango", "idioscopus"): "Leaf Hoppers",        # genus-only scientific
    ("mango", "i. niveosparsus"): "Leaf Hoppers",   # abbreviated species
    ("mango", "idioscopus niveosparsus"): "Leaf Hoppers",  # full scientific
    ("mango", "idioscopus nitidulus"): "Leaf Hoppers",     # sibling species
    ("mango", "amritodus atkinsoni"): "Leaf Hoppers",      # third hopper species

    # ── Scientific-name → per-crop canonical (user call 2026-12-07
    # confirmed; mappings derived from Cosh biological_names probe).
    # Helicoverpa armigera is called different things in different
    # crops, so these are scoped not global.
    ("chilli", "helicoverpa armigera"): "Fruit Borer",
    ("tomato", "helicoverpa armigera"): "Fruit Borer",
    # 2026-12-09 — Crop Health advisory authors use common vernacular;
    # Cosh biological_names carry more specific canonicals. Verified
    # against live Cosh Tomato entries.
    #   file 'Mosaic Virus'          → Cosh 'Mosaic Disease'
    #   file 'Leaf Curl Virus'       → Cosh 'Tomato Yellow Leaf Curl Virus'
    #   file 'Nematode'              → Cosh 'Root Knot Nematode' (primary
    #                                   tomato nematode in Indian farming)
    #   file 'Phosphorus Deficiency' → Cosh 'Phosphorous Deficiency'
    #                                   (Cosh carries British/misspelled form)
    ("tomato", "mosaic virus"): "Mosaic Disease",
    ("tomato", "leaf curl virus"): "Tomato Yellow Leaf Curl Virus",
    ("tomato", "nematode"): "Root Knot Nematode",
    ("tomato", "phosphorus deficiency"): "Phosphorous Deficiency",
    ("soybean", "helicoverpa armigera"): "Pod Borer/Helicoverpa Caterpillar",
    ("groundnut", "helicoverpa armigera"): "Gram Pod Borer/Helicoverpa Caterpillar",
    ("groundnut", "american bollworm"): "Gram Pod Borer/Helicoverpa Caterpillar",
    ("okra", "helicoverpa armigera"): "Fruit Borer/Helicoverpa Caterpillar",
    # Earias vitella IS the Shoot And Fruit Borer species on Okra (not
    # the Fruit Borer/Helicoverpa case) — corrected 2026-12-07 as part
    # of the full Okra pest-name cleanup pass.
    ("okra", "fruit borer- earias vitella"): "Shoot And Fruit Borer",
    # CIBRC "Red gram" canonicalises to "Pigeon Pea" upstream via
    # `_CROP_ALIASES`; scoped alias here keys on the canonical.
    ("pigeon pea", "helicoverpa armigera"): "Helicoverpa Caterpillar/Gram Pod Borer",
    ("cauliflower", "helicoverpa armigera"): "Helicoverpa Caterpillar",
    # "Cauliflower - American boll worm" → (boll-worm substring collapses
    # to "American Bollworm") → scoped alias to the Cosh canonical.
    ("cauliflower", "american bollworm"): "Helicoverpa Caterpillar",
    # Cotton scientific names. American Bollworm handled; Cosh's
    # canonical for Cotton is "American Bollworm / Helicoverpa
    # Caterpillar" so slash-tolerance in `_match_tokens` will catch
    # either half of the alias output.
    ("cotton", "helicoverpa armigera"): "American Bollworm",
    ("cotton", "pectinophora gossypiella"): "Pink Bollworm",
    ("cotton", "earias vitella"): "Spotted Bollworm",
    # Trailing "and" observed on "Soybean - Helicoverpa armigera and"
    # (1 row, 2026-12-07). Trailing-punct strip doesn't catch "and";
    # specific scoped alias.
    ("soybean", "helicoverpa armigera and"): "Pod Borer/Helicoverpa Caterpillar",

    # ── 2026-12-12 PM: user report batch #1 (134 unmatched rows) ────
    # Mandarin: CIBRC writes "Soft greens scale" (lowercase + spurious
    # 's' on green); Cosh canonical is "Green Scale".
    ("mandarin", "soft greens scale"): "Green Scale",
    # Chilli: CIBRC's "White aphid" — Cosh for Chilli has only the
    # generic "Aphid".
    ("chilli", "white aphid"): "Aphid",
    # Maize stem-borer family: Cosh has only the generic "Stem Borer"
    # on Maize. CIBRC writes species-level names (Spotted = Chilo
    # partellus, Pink = Sesamia inferens). Both regulatory claims land
    # on the generic Cosh canonical.
    ("maize", "spotted stem borer"): "Stem Borer",
    ("maize", "pink stem borer"): "Stem Borer",
    # Compound cell naming two stem-borer species on one row — same
    # regulatory claim on Maize's single Cosh canonical.
    ("maize", "stem borer pink stem borer"): "Stem Borer",
    # Soybean: "Fruit Borer" and "Tobacco" are CIBRC colloquialisms
    # for Helicoverpa armigera and Spodoptera litura respectively.
    # Soybean's Cosh canonicals are "Pod Borer/Helicoverpa Caterpillar"
    # (slash-form) and "Spodoptera Caterpillar".
    ("soybean", "fruit borer"): "Pod Borer/Helicoverpa Caterpillar",
    ("soybean", "tobacco"): "Spodoptera Caterpillar",
    # Tomato: "Tobacco" fragment = Spodoptera Caterpillar.
    ("tomato", "tobacco"): "Spodoptera Caterpillar",
    # Sugarcane: "Early shoot" is a truncation of "Early Shoot Borer".
    ("sugarcane", "early shoot"): "Early Shoot Borer",

    # ── 2026-12-12 PM: user report batch #2 (remaining 119 unmatched) ─
    # Each entry below targets one of the specific CIBRC spellings seen
    # in the staging v37 upload. Grouped by crop for readability.

    # Apple
    ("apple", "wolly apple aphid"): "Woolly Aphid",
    ("apple", "woolly apple aphid"): "Woolly Aphid",
    ("apple", "sanjose scale"): "Scale",
    ("apple", "green aphid"): "Aphid",

    # Banana — Burrowing nematode (= Radopholus similis) maps to the
    # generic Nematode Cosh entry (Banana has no Burrowing-specific
    # canonical).
    ("banana", "burrowing nematode"): "Nematode",
    ("banana", "radopholus similis"): "Nematode",

    # Bitter Gourd — Leaf Caterpillars is the generic term for the
    # cucurbit Pumpkin Caterpillar (Diaphania indica).
    ("bitter gourd", "leaf caterpillars"): "Pumpkin Caterpillar",

    # Brinjal
    ("brinjal", "two spotted spider mite"): "Mite",
    ("brinjal", "red spider"): "Mite",

    # Cabbage
    ("cabbage", "cabbage aphid"): "Aphid",
    ("cabbage", "mustard aphid"): "Aphid",
    ("cabbage", "diamond moth back"): "Diamond Back Moth",
    ("cabbage", "dbm"): "Diamond Back Moth",

    # Cauliflower
    ("cauliflower", "mustard aphid"): "Aphid",
    ("cauliflower", "fruit borer"): "Head Borer",

    # Chilli — CIBRC uses many redundant-prefix + colloquial variants.
    # All Chilli "fruit borer"-like rows collapse to Fruit Borer.
    ("chilli", "yellow"): "Mite/Yellow Mite",
    ("chilli", "chilli yellow mite"): "Mite/Yellow Mite",
    ("chilli", "borer"): "Fruit Borer",
    ("chilli", "chilli fruit"): "Fruit Borer",
    ("chilli", "chilli fruit borer"): "Fruit Borer",
    ("chilli", "chilli thrips"): "Thrips",
    ("chilli", "pod borer"): "Fruit Borer",
    ("chilli", "gram pod borer"): "Fruit Borer",
    ("chilli", "fruit borer complex"): "Fruit Borer",

    # Chickpea
    ("chickpea", "gram pod borer"): "Pod Borer/Helicoverpa Caterpillar",

    # Citrus
    ("citrus", "citrus psylla"): "Psylla",
    ("citrus", "black citrus"): "Aphid",

    # Cotton — bollworm complex + sucking + jassid variants
    ("cotton", "cotton mealybug"): "Mealybug",
    ("cotton", "aphis"): "Aphid",
    ("cotton", "jassid (leaf hopper)"): "Leaf Hopper",
    ("cotton", "jassid s"): "Leaf Hopper",

    # Cucumber
    ("cucumber", "cucumber moth"): "Pumpkin Caterpillar",

    # Gherkin
    ("gherkin", "red pumpkin beetle"): "Pumpkin Beetle",
    ("gherkin", "fruit borer"): "Fruit Fly",

    # Grapes
    ("grapes", "red spider mite"): "Mite",

    # Groundnut
    ("groundnut", "groundnut leaf minor"): "Leaf Miner",
    # Tikka disease = Late Leaf Spot (Cercosporidium personatum).
    ("groundnut", "tikka leaf spot"): "Late Leaf Spot",

    # Jowar
    ("jowar", "red spider mite"): "Mite",
    ("jowar", "ear head midge"): "Midge",
    ("jowar", "earhead midge"): "Midge",

    # Maize
    ("maize", "stem fly"): "Shoot Fly",
    ("maize", "(faw)"): "Fall Armyworm",

    # Pomegranate — the "Pomegranate butterfly" is Deudorix epijarbas,
    # colloquially the fruit-borer of pomegranate.
    ("pomegranate", "pomegranate butterfly"): "Fruit Borer",

    # Rice (incl. Paddy variants — crop canonicalisation strips the
    # paren/alias upstream, so keys are scoped to "rice"). All
    # redundant-prefix rows collapse.
    ("rice", "rice gall midge"): "Gall Midge",
    ("rice", "rice yellow stem borer"): "Stem Borer",
    ("rice", "rice case worm"): "Caseworm",
    ("rice", "rice ear head bug"): "Gundhi Bug",
    ("rice", "white backed plant"): "White Backed Plant Hopper",
    ("rice", "medinalis)"): "Leaf Folder",
    ("rice", "blast"): "Leaf Blast",
    ("rice", "and glume discoloration"): "Grain Discoloration",
    ("rice", "and blast disease"): "Leaf Blast",

    # Sesamum
    ("sesamum", "leaf webber"): "Leaf Webber and Capsule Borer",

    # Soybean
    ("soybean", "shoot fly"): "Stem Fly",
    ("soybean", "girdle"): "Girdle Beetle",

    # Sugarcane — bare "Shoot borer" on Sugarcane most commonly means
    # Early Shoot Borer (Chilo infuscatellus). "Early" alone is a
    # truncation of the same.
    ("sugarcane", "shoot borer"): "Early Shoot Borer",
    ("sugarcane", "early"): "Early Shoot Borer",

    # Sunflower
    ("sunflower", "bihar hairy caterpillar"): "Hairy Caterpillar",

    # Tomato — pinworm + mite variants
    ("tomato", "two spotted spider mite"): "Red Spider Mite",
    ("tomato", "tomato pinworm"): "Pinworm",
    ("tomato", "mite"): "Red Spider Mite",
    ("tomato", "mites"): "Red Spider Mite",
    ("tomato", "early blight leaf spot"): "Early Blight",

    # Wheat
    ("wheat", "ear head caterpillar"): "Armyworm/Oriental Armyworm",

    # Okra — generic Nematode Cosh entry
    ("okra", "root knot nematode"): "Nematode",

    # Black Gram — CIBRC calls Pod Borer "Fruit Borer" on this crop.
    ("black gram", "fruit borer"): "Pod Borer",

    # ── 2026-12-13 Fungicide disease aliases (batch 1) ──────────────
    # Chilli — CIBRC's "Fruit rot" on Chilli is Colletotrichum capsici,
    # same pathogen as Anthracnose. Cosh has only Anthracnose on Chilli.
    ("chilli", "fruit rot"): "Anthracnose",
    ("chilli", "fruit rot (anthracnose)"): "Anthracnose",
    ("chilli", "die- back"): "Dieback",
    # Groundnut Tikka — Hindi for leaf spot; the Cosh canonical for
    # Cercosporidium personatum is Late Leaf Spot.
    ("groundnut", "tikka"): "Late Leaf Spot",
    ("groundnut", "tikka disease"): "Late Leaf Spot",
    # Groundnut Root Rot variants — all point to Cosh's Dry Root Rot
    # (Macrophomina phaseolina = Rhizoctonia bataticola, same fungus).
    ("groundnut", "root rot"): "Dry Root Rot",
    ("groundnut", "root rot (macrophomina phaseolina)"): "Dry Root Rot",
    ("groundnut", "root rot (rhizoctonia bataticola)"): "Dry Root Rot",
    # Rice — Brown leaf spot is Cosh's Brown Spot; Dirty Panicle is
    # Grain Discoloration; Bacterial Leaf Blight is Bacterial Blight.
    ("rice", "brown leaf spot"): "Brown Spot",
    ("rice", "brown leaf spot (helminthosporium oryzae)"): "Brown Spot",
    ("rice", "dirty panicle"): "Grain Discoloration",
    ("rice", "bacterial leaf blight"): "Bacterial Blight",
    # Cumin — Alternaria blight is the Cosh generic Blight entry.
    ("cumin", "alternaria blight"): "Blight",
    # Maize — Turcicum/Maydis leaf blights are Cosh's Leaf Blight.
    ("maize", "turcicum leaf blight"): "Leaf Blight",
    ("maize", "maydis leaf blight"): "Leaf Blight",
    # Soybean specialisations — Myrothecium leaf spot vs Cosh's
    # Myrothecium Spot; Pod blight → Leaf Spot and Pod Blight; root
    # rot variants → Root Rot; seedling blight variants → Seedling
    # Blight; Frog eye → Target Leaf Spot.
    ("soybean", "myrothecium leaf spot"): "Myrothecium Spot",
    ("soybean", "pod blight"): "Leaf Spot and Pod Blight",
    ("soybean", "fusarium root rot"): "Root Rot",
    ("soybean", "phytophthora root rot"): "Root Rot",
    ("soybean", "rhizoctonia seedling blight"): "Seedling Blight",
    ("soybean", "pythium seedling blight"): "Seedling Blight",
    ("soybean", "frog eye leaf spot"): "Target Leaf Spot",
    # Jowar — Grain smut is the generic Smut entry.
    ("jowar", "grain smut"): "Smut",
    # Citrus — redundant crop prefix.
    ("citrus", "citrus canker"): "Canker",
    # Pomegranate — bare "Leaf spot" aliases to Cosh's Leaf and Fruit
    # Spot (the combined entry).
    ("pomegranate", "leaf spot"): "Leaf and Fruit Spot",
    # Banana — Sigatoka leaf spot is Cosh's generic Leaf Spot.
    ("banana", "sigatoka leaf spot"): "Leaf Spot",

    # ── 2026-12-13 "Leaf spot" judgment calls per user ──────────────
    # CIBRC uses bare "Leaf spot" on many crops where Cosh has
    # multiple specific leaf-spot canonicals. User's per-crop
    # defaults below; case-insensitive lookup handles "Leaf Spot" /
    # "Leaf spot" capitalisation drift. Groundnut is a 2-way expansion
    # (both Early + Late Leaf Spot), handled in _PEST_EXPANSIONS below.
    ("chilli", "leaf spot"): "Cercospora Leaf Spot",
    ("cauliflower", "leaf spot"): "Alternaria Leaf Spot",
    ("cotton", "leaf spot"): "Alternaria Leaf Spot",
    ("cotton", "leaf spots"): "Alternaria Leaf Spot",  # plural variant
    ("soybean", "leaf spot"): "Cercospora Leaf Spot",
    ("cucumber", "leaf spot"): "Target Leaf Spot",
    ("watermelon", "leaf spot"): "Alternaria Leaf Spot",
    ("tomato", "leaf spot"): "Septoria Leaf Spot",
    # Tomato bacterial variant → Cosh's bare "Bacterial Spot".
    ("tomato", "bacterial leaf spot"): "Bacterial Spot",

    # ── 2026-12-13 Potato bacterial aliases (user judgment call) ───
    # Blackleg and Soft rot (both Pectobacterium carotovorum
    # subspecies) land on Cosh's "Potato - Bacterial Soft Rot";
    # "Bacterial brown wilt" is the Ralstonia solanacearum disease =
    # Cosh's "Potato - Bacterial Wilt".
    ("potato", "blackleg"): "Bacterial Soft Rot",
    ("potato", "soft rot"): "Bacterial Soft Rot",
    ("potato", "bacterial brown wilt"): "Bacterial Wilt",
    # Potato - Black scurf disease (suffix after paren-strip) →
    # Cosh's bare Black Scurf. The (Rhizoctonia solani) annotation
    # gets stripped upstream by _pest_suffix_key's paren handler.
    ("potato", "black scurf disease"): "Black Scurf",

    # ── 2026-12-13 batch #2 (user judgment calls) ──────────────────
    ("tobacco", "frog eye leaf"): "Frog-eye Leaf Spot",
    ("black gram", "leaf spot"): "Cercospora Leaf Spot",
    ("green gram", "leaf spot"): "Cercospora Leaf Spot",
    # Apple Fly speck — slash-tolerance at Cosh match time matches
    # Cosh's bare "Sooty Blotch" to either half of this slash form.
    ("apple", "fly speck"): "Sooty Blotch/Flyspeck",
    # Rice "Bakane" → Cosh's "Bakane Disease" (full form).
    ("rice", "bakane"): "Bakane Disease",
    # Mango Botryosphaeria — the fungal genus that causes dieback on
    # Mango. Cosh canonical = bare "Dieback". Trailing period on
    # "spp." is stripped by _strip_trail upstream.
    ("mango", "botryosphaeria spp"): "Dieback",

    # ── 2026-12-13 batch #4 (recheck pass against Cosh) ─────────────
    # Apple — Cosh canonicals use slash-form for Alternaria Blotch
    # (`Alternaria Leaf Blotch/Alternarai Leaf Spot` — note the Cosh-
    # side typo "Alternarai" preserved; slash-match tolerates it) and
    # Premature Leaf Fall (`Premature Leaf Fall/Marssonina Blotch`).
    # Verified 2026-12-13 against live staging Cosh.
    ("apple", "apple scab"): "Scab",
    ("apple", "alternaria blotch"): "Alternaria Leaf Blotch/Alternarai Leaf Spot",
    ("apple", "apple blotch"): "Alternaria Leaf Blotch/Alternarai Leaf Spot",
    ("apple", "leaf scab"): "Scab",
    ("apple", "fruit scab"): "Scab",
    ("apple", "marssonina leaf blotch"): "Premature Leaf Fall/Marssonina Blotch",
    ("apple", "premature leaf fall disease"): "Premature Leaf Fall/Marssonina Blotch",
    ("apple", "alternaria leaf spot"): "Alternaria Leaf Blotch/Alternarai Leaf Spot",
    ("apple", "alternaria leaf spot and blight"): "Alternaria Leaf Blotch/Alternarai Leaf Spot",
    ("apple", "alternaria spot/blight"): "Alternaria Leaf Blotch/Alternarai Leaf Spot",
    # Scientific names → Cosh commons on Apple.
    ("apple", "botrytis cinerea"): "Grey Mold",
    ("apple", "penicillium sp"): "Blue Mold",
    ("apple", "alternaria alternata"): "Alternaria Leaf Blotch/Alternarai Leaf Spot",
    ("apple", "mucor piriformis"): "Mucor Rot",

    # Rice blast + bakanae + dirty panicle variants
    ("rice", "rice blast"): "Leaf Blast",
    ("rice", "blast disease"): "Leaf Blast",
    ("rice", "blast of rice"): "Leaf Blast",
    ("rice", "panicle blast"): "Neck Blast",
    ("rice", "bakanae"): "Bakane Disease",
    ("rice", "dirty panicle complex"): "Grain Discoloration",
    ("rice", "dirty panicles- grain discoloration"): "Grain Discoloration",
    ("rice", "dirty panicle disease"): "Grain Discoloration",
    ("rice", "glume discoloration"): "Grain Discoloration",
    ("rice", "rice sheath blight"): "Sheath Blight",

    # Wheat rusts + blight + bunt + root aphid
    ("wheat", "black rust"): "Rust/Stem Rust",
    ("wheat", "blight"): "Leaf Blight",
    ("wheat", "leaf rust"): "Rust/Brown Rust",
    ("wheat", "blast like disease"): "Blast",
    ("wheat", "root aphid"): "Aphid",

    # Maize downy mildew + blight + rust variants
    ("maize", "sorghum downy mildew"): "Downy Mildew",
    ("maize", "sugarcane downy mildew"): "Downy Mildew",
    ("maize", "phillippine downy mildew"): "Downy Mildew",
    ("maize", "browny stripe downy mildew"): "Downy Mildew",
    ("maize", "common rust"): "Rust",
    ("maize", "turcicum blight"): "Leaf Blight",
    ("maize", "northern leaf blight"): "Leaf Blight",
    ("maize", "southern leaf blight"): "Leaf Blight",
    ("maize", "northern corn leaf blight"): "Leaf Blight",
    ("maize", "southern corn leaf blight"): "Leaf Blight",
    ("maize", "blight"): "Leaf Blight",

    # Chilli — Anthracnose umbrella covers CIBRC's many fruit-rot /
    # ripe-rot / leaf-spot labels (all Colletotrichum capsici).
    ("chilli", "anthracnose leaf spot"): "Anthracnose",
    ("chilli", "anthracnose diseases"): "Anthracnose",
    ("chilli", "anthracnose fruit rot"): "Anthracnose",
    ("chilli", "ripe rot"): "Anthracnose",
    ("chilli", "fruit rot/spots"): "Anthracnose",
    ("chilli", "powdery mildew"): "Powdery Mildew",  # safety belt

    # Soybean
    ("soybean", "rhizoctonia root rot"): "Root Rot",
    ("soybean", "stem blight"): "Pod and Stem Blight",

    # Pomegranate
    ("pomegranate", "alternaria fruit spot"): "Fruit Spot",
    ("pomegranate", "anthracnose disease"): "Anthracnose",
    ("pomegranate", "cercospora leaf spot"): "Leaf and Fruit Spot",
    ("pomegranate", "alternaria leaf spot"): "Leaf and Fruit Spot",
    ("pomegranate", "leaf spots"): "Leaf and Fruit Spot",
    ("pomegranate", "phytophthora fruit rot"): "Fruit Rot",

    # Citrus
    ("citrus", "bacterial canker"): "Canker",
    ("citrus", "alternaria spot"): "Leaf Spot",
    ("citrus", "gummosis"): "Gummosis",
    ("citrus", "phytophthora foot rot"): "Gummosis",

    # Chickpea Wilt — all paren variants collapse to bare "wilt"
    # after paren-strip. One scoped alias handles them all.
    ("chickpea", "wilt"): "Fusarium Wilt",

    # Cotton
    ("cotton", "alternaria leaf blight"): "Alternaria Leaf Spot",
    ("cotton", "alternaria leaf"): "Alternaria Leaf Spot",
    ("cotton", "boll rot complex"): "Boll Rot",

    # Cumin — paren-strip collapses "cumin blight (alternaria burnsii)"
    # to "cumin blight".
    ("cumin", "cumin blight"): "Blight",
    ("cumin", "early blight"): "Blight",

    # Groundnut
    ("groundnut", "tikka leaf spot disease"): "Late Leaf Spot",
    ("groundnut", "sclerotium rot"): "Stem Rot",

    # Black Gram — plural + "disease" suffix variants collapse.
    ("black gram", "leaf spot disease"): "Cercospora Leaf Spot",
    ("black gram", "leaf spots"): "Cercospora Leaf Spot",

    # Pea
    ("pea", "ascochyta foot rot"): "Ascochyta Blight",

    # Mango — scientific name aliases.
    ("mango", "diplodia spp"): "Dieback",
    ("mango", "colletotrichum gloeosporiodes"): "Anthracnose",

    # Banana Sigatoka family — all CIBRC spellings → Cosh's bare Leaf
    # Spot (the Sigatoka diseases are Mycosphaerella spp. that cause
    # leaf-spotting).
    ("banana", "sigatoka leaf spot/blight"): "Leaf Spot",
    ("banana", "sigatoka leaf spots"): "Leaf Spot",
    ("banana", "sigatoka"): "Leaf Spot",
    ("banana", "sigatoka leaf spot disease"): "Leaf Spot",
    ("banana", "yellow sigatoka disease"): "Leaf Spot",

    # Gourds — per-crop Cosh Leaf Spot defaults (Snake Gourd + Ash
    # Gourd have no Leaf Spot canonical, so those stay unresolved).
    ("muskmelon", "leaf spot"): "Alternaria Leaf Spot",
    ("gherkin", "leaf spot"): "Alternaria Leaf Spot",
    ("bitter gourd", "leaf spot"): "Alternaria Leaf Spot",
    ("ridge gourd", "leaf spot"): "Alternaria Leaf Spot",

    # Onion
    ("onion", "stemphylium"): "Stemphylium Blight",
    ("onion", "stemphylium leaf blight"): "Stemphylium Blight",

    # Rose
    ("rose", "black spot disease"): "Black Spot",
    ("rose", "anthracnose leaf spot"): "Anthracnose",

    # Coffee
    ("coffee", "rust disease"): "Rust",
    ("coffee", "coffee leaf rust"): "Rust",

    # Tea
    ("tea", "grey blight disease"): "Grey Blight",

    # French Beans
    ("french beans", "leaf spot"): "Cercospora Leaf Spot",

    # Tomato Alternaria aliases — Alternaria solani on Tomato = Early
    # Blight (not a separate Alternaria Leaf Spot canonical).
    ("tomato", "alternaria blight"): "Early Blight",
    ("tomato", "alternaria leaf spot"): "Early Blight",
    ("tomato", "septoria leaf blight"): "Septoria Leaf Spot",

    # Tobacco — Cercospora nicotianae causes Frog-eye Leaf Spot
    # (Cosh canonical, verified 2026-12-13 on staging — note the
    # hyphen in "Frog-eye" and the "Leaf Spot" suffix). "Leaf spot"
    # on Tobacco → same.
    ("tobacco", "leaf spot"): "Frog-eye Leaf Spot",
    ("tobacco", "frog eye spot"): "Frog-eye Leaf Spot",

    # Grapes
    ("grapes", "anthracnose disease"): "Anthracnose",

    # Cardamom — Cosh spells it "Azukal" (without the 'h'); user's
    # file uses "Azhukal". Alias to canonical form.
    ("cardamom", "azhukal"): "Azukal Disease",

    # Jowar — "Loose smut" is covered by Cosh's bare "Smut" entry
    # (Jowar doesn't carry separate Loose/Grain Smut canonicals).
    ("jowar", "loose smut"): "Smut",

    # ── 2026-12-15 batch #5 (user judgment calls, fungicide review) ─
    # Brinjal — Cosh has it as a slash-form `Phomopsis Blight/Fruit
    # Rot`; alias to the exact slash-form so `_match_tokens` resolves.
    ("brinjal", "blight"): "Phomopsis Blight/Fruit Rot",
    # Onion — bare "Blight" on CIBRC = Stemphylium Blight per SE.
    ("onion", "blight"): "Stemphylium Blight",
    # Rose — plural "Leaf Spots" on CIBRC = Black Spot per SE.
    ("rose", "leaf spots"): "Black Spot",
    # Cardamom — Pythium / Rhizoctonia paren qualifier stripped
    # upstream by _pest_suffix_key; alias the bare form.
    ("cardamom", "rhizome rot"): "Rhizome Rot",
    # Cucumber + Bitter Gourd — strip trailing " disease" on Downy
    # Mildew. Scoped per-crop (memory: probe before global rename) so
    # other crops where CIBRC says "Downy mildew disease" don't get
    # silently remapped to a Cosh entry they don't carry.
    ("cucumber", "downy mildew disease"): "Downy Mildew",
    ("bitter gourd", "downy mildew disease"): "Downy Mildew",
}


# ── Pest name substring rewrites ─────────────────────────────────────
# Case-insensitive regex substitutions applied to the Pest Name BEFORE
# the alias/expansion lookup. Collapses CIBRC's whole-document
# spelling drift (e.g. "boll worm" with space → "Bollworm") so that
# downstream aliases + expansions + Cosh match all see one canonical
# form. Mirrors the _COMMON_NAME_SUBSTRING_REWRITES mechanism.
_PEST_SUBSTRING_REWRITES: list[tuple[re.Pattern, str, str]] = [
    # "boll worms" (plural first, so the singular rule below doesn't
    # partial-match it) → "Bollworms". Captures ~20 rows across Cotton
    # Pink/Spotted/American + bare "Boll worms" / "Boll Worms" variants.
    (
        re.compile(r"\bboll\s+worms\b", re.IGNORECASE),
        "Bollworms",
        "pest_boll_worms_canonical",
    ),
    (
        re.compile(r"\bboll\s+worm\b", re.IGNORECASE),
        "Bollworm",
        "pest_boll_worm_canonical",
    ),
    # "planthoppers"/"planthopper" (no space) → "plant hoppers" /
    # "plant hopper". Plural first to avoid partial-match by the
    # singular rule. 5+ rows across Rice brown/white-backed variants.
    (
        re.compile(r"\bplanthoppers\b", re.IGNORECASE),
        "Plant Hoppers",
        "pest_planthopper_split",
    ),
    (
        re.compile(r"\bplanthopper\b", re.IGNORECASE),
        "Plant Hopper",
        "pest_planthopper_split",
    ),
    # "leafhopper" (no space) → "leaf hopper". 1 row observed on Rice.
    (
        re.compile(r"\bleafhopper\b", re.IGNORECASE),
        "Leaf Hopper",
        "pest_leafhopper_split",
    ),
    # "stemborer" (no space) → "Stem Borer". Observed on Rice (Yellow
    # Stemborer) + Maize (Spotted Stemborer) 2026-12-12. Applied
    # globally so future CIBRC releases on other crops normalise too.
    (
        re.compile(r"\bstemborer\b", re.IGNORECASE),
        "Stem Borer",
        "pest_stemborer_split",
    ),
    # "wooly" (one L) → "Woolly" (two L). Apple + Sugarcane both use
    # the two-L spelling in Cosh. 2026-12-12.
    (
        re.compile(r"\bwooly\b", re.IGNORECASE),
        "Woolly",
        "pest_wooly_spelling",
    ),
    # "wolly" (single L, variant typo of Wooly) → "Woolly".
    (
        re.compile(r"\bwolly\b", re.IGNORECASE),
        "Woolly",
        "pest_wolly_spelling",
    ),
    # "helicovepra" → "Helicoverpa" (letter swap typo, 2026-12-12).
    (
        re.compile(r"\bhelicovepra\b", re.IGNORECASE),
        "Helicoverpa",
        "pest_helicovepra_spelling",
    ),
    # "shoofly" (no t) → "Shoot Fly". Observed on Maize.
    (
        re.compile(r"\bshoofly\b", re.IGNORECASE),
        "Shoot Fly",
        "pest_shoofly_spelling",
    ),
    # "leaf minor" → "Leaf Miner" (minor/miner homophone typo).
    (
        re.compile(r"\bleaf\s+minor\b", re.IGNORECASE),
        "Leaf Miner",
        "pest_leaf_minor_spelling",
    ),
    # "ball worm" / "ball worms" → "Bollworm" / "Bollworms" (Ba vs Bo
    # typo). Observed on Cotton. Collapses to the bollworm family.
    (
        re.compile(r"\bball\s+worms\b", re.IGNORECASE),
        "Bollworms",
        "pest_ball_worms_canonical",
    ),
    (
        re.compile(r"\bball\s+worm\b", re.IGNORECASE),
        "Bollworm",
        "pest_ball_worm_canonical",
    ),
    # "semi looper" / "semi-looper" (CIBRC splits with a space OR a
    # hyphen) → Cosh's "Semilooper" (no separator). Castor had the
    # original 1 row; Soybean batch 2026-12-07 added hyphen variants.
    # Applied globally so future CIBRC releases on other crops pick up
    # the same canonicalisation.
    (
        re.compile(r"\bsemi[\s\-]+looper\b", re.IGNORECASE),
        "Semilooper",
        "pest_semilooper_canonical",
    ),
    # "whitegrub" / "whitegrubs" (no space) → "White Grub" / "White
    # Grubs". 1 row observed (Groundnut - Whitegrub); applied globally
    # so future CIBRC releases pick up any crop with this form.
    # Cosh's canonicals are slash-form "{Crop} - Root Grub/White Grub",
    # which the slash-tolerance in `_match_tokens` already matches
    # once the spaces are restored.
    (
        re.compile(r"\bwhitegrubs\b", re.IGNORECASE),
        "White Grubs",
        "pest_whitegrub_canonical",
    ),
    (
        re.compile(r"\bwhitegrub\b", re.IGNORECASE),
        "White Grub",
        "pest_whitegrub_canonical",
    ),
    # "Fall army worm" (CIBRC splits across spaces, inconsistent case)
    # → "Fall Armyworm" (Cosh canonical, one word). ~20 rows on Maize
    # alone across 7 case/spacing variants. Also pre-collapses any
    # future Baby Corn / Jowar / Sugarcane / Sweet Corn occurrences
    # (Cosh has Fall Armyworm for each of those crops too).
    (
        re.compile(r"\bfall\s+army\s+worm\b", re.IGNORECASE),
        "Fall Armyworm",
        "pest_fall_armyworm_canonical",
    ),
    # "Mealy bug" / "Mealy bugs" (CIBRC splits with a space) → Cosh's
    # "Mealybug" / "Mealybugs" (no space). Grapes has the most but
    # Cosh uses the single-word form consistently across crops.
    (
        re.compile(r"\bmealy\s+bugs\b", re.IGNORECASE),
        "Mealybugs",
        "pest_mealybug_canonical",
    ),
    (
        re.compile(r"\bmealy\s+bug\b", re.IGNORECASE),
        "Mealybug",
        "pest_mealybug_canonical",
    ),
    # "white flies" / "white fly" (CIBRC splits with a space) → collapse
    # to Cosh's canonical single-word form. Plural first to avoid the
    # singular rule partial-matching. ~45 rows across many crops.
    (
        re.compile(r"\bwhite\s+flies\b", re.IGNORECASE),
        "Whiteflies",
        "pest_whitefly_canonical",
    ),
    (
        re.compile(r"\bwhite\s+fly\b", re.IGNORECASE),
        "Whitefly",
        "pest_whitefly_canonical",
    ),
    # "Tobacco caterpillar" is CIBRC's common name for Spodoptera
    # litura; Cosh canonical is the scientific name "Spodoptera
    # Caterpillar" everywhere. ~50 rows across Chilli, Soybean,
    # Cabbage, Tomato, Cotton, Groundnut, Capsicum. User call
    # 2026-12-07 (user's "Spodopter" was a typo).
    (
        re.compile(r"\btobacco\s+caterpillar\b", re.IGNORECASE),
        "Spodoptera Caterpillar",
        "pest_tobacco_caterpillar_canonical",
    ),
    # Spodoptera family (user call 2026-12-07): all Spodoptera spp.
    # and Spodoptera litura → "Spodoptera Caterpillar" (= the common
    # Tobacco Caterpillar / Armyworm complex). Spodoptera frugiperda
    # is EXCEPTED — it's Fall Armyworm, a distinct Cosh canonical
    # (Maize/Baby Corn/Jowar/Sugarcane/Sweet Corn - Fall Armyworm).
    # Order matters: specific species first, then bare "Spodoptera"
    # with a negative lookahead so it doesn't double-fire on the
    # output of earlier rules.
    (
        re.compile(r"\bspodoptera\s+frugiperda\b", re.IGNORECASE),
        "Fall Armyworm",
        "pest_spodoptera_frugiperda_canonical",
    ),
    (
        re.compile(r"\bspodoptera\s+litura\b", re.IGNORECASE),
        "Spodoptera Caterpillar",
        "pest_spodoptera_litura_canonical",
    ),
    (
        re.compile(r"\bspodoptera\s+spp\.?", re.IGNORECASE),
        "Spodoptera Caterpillar",
        "pest_spodoptera_spp_canonical",
    ),
    # Bare "Spodoptera" (genus alone, no species) — captures CIBRC
    # one-offs "Groundnut - Spodoptera" / "Cabbage - Spodoptera". The
    # negative lookahead prevents a second match on the "Spodoptera"
    # part of the output of the rules above ("Spodoptera Caterpillar").
    (
        re.compile(
            r"\bspodoptera\b(?!\s+(?:caterpillar|frugiperda|litura|spp))",
            re.IGNORECASE,
        ),
        "Spodoptera Caterpillar",
        "pest_spodoptera_bare_canonical",
    ),
]


# ── Pest skip set ────────────────────────────────────────────────────
# (crop_canonical_lower, pest_suffix_key) tuples that silently drop
# the row. Used for CIBRC data-entry stubs left over after a multi-word
# pest got cell-wrapped into fragments — the sibling fragment usually
# already carries the full regulatory claim via a scoped alias. User
# call 2026-12-07: "We have just three - Brown Plant Hopper; White
# Backed Plant Hopper; Green Leaf Hopper." Fragments that don't match
# one of the three canonicals aren't recoverable and would otherwise
# clutter the match report with meaningless partial values.
_PEST_SKIPS: set[tuple[str, str]] = {
    # Rice hopper-family CIBRC-split leftovers
    ("rice", "hopper"),        # pure leftover from "Brown Plant | Hopper" etc.
    ("rice", "hoppers"),       # plural variant of above
    ("rice", "hopper and"),    # trailing "and" variant
    ("rice", "leaf"),          # too ambiguous (Hopper? Folder? Blast?)
    # "Plant" alone — ambiguous between Brown Plant Hopper / White
    # Backed Plant Hopper. Was previously aliased to "Plant Hopper"
    # (not a Cosh canonical); now skipped.
    ("rice", "plant"),
    ("rice", "plant hopper"),  # same ambiguity after split
    ("rice", "plant hoppers"),
    # ── Okra data-garbage (2026-12-07): dosage pasted into the Pest
    # Name column. No recoverable pest info; skip silently.
    ("okra", "0.02 g/plant"),
    ("okra", "800 to 910 g/ha"),
    # ── 2026-12-12 PM: more data-entry fragments + junk observed on
    # the v37 CIBRC xlsx that have no recoverable canonical.
    ("rice", "rice"),                      # truncated to crop name
    ("rice", "38igut"),                    # alphanumeric junk
    ("rice", "and diseases viz"),          # prose fragment
    ("rice", "yellow"),                    # ambiguous (stem borer? dwarf?)
    ("rice", "diseases: sheath"),          # prose fragment
    ("rice", "sheath"),                    # ambiguous (sheath blight/rot)
    ("chilli", "and"),                     # conjunction-only fragment
    ("chilli", "chilli fruit"),            # covered by alias, kept for safety
    ("chilli", "white mite"),              # ambiguous (spider vs yellow mite)
    ("tomato", "leaf"),                    # fragment
    ("tomato", "miner"),                   # fragment
    ("soybean", "beetle"),                 # ambiguous
    ("soybean", "caterpillar"),            # ambiguous
    ("tomato", "caterpillar"),             # ambiguous
    ("sugarcane", "borer"),                # ambiguous (5 borer variants)
    ("french beans", "grey"),              # no Grey pest on French Beans
    ("cabbage", "leaf feeder"),            # too generic
    ("apple", "tortricid moth"),           # Codling Moth not in Apple Cosh
    # 2026-12-12 PM — Cosh doesn't have these pests on these crops;
    # CIBRC regulatory data is wider than our Cosh pest list. Skipped
    # silently rather than left as unmatched noise. Entries are keyed
    # on the PRE-alias CIBRC form ("jassids") because the skip check
    # fires BEFORE the global alias (`jassids → Leaf hoppers`).
    # If Cosh adds the pest for the crop later, remove.
    ("pea", "jassids"),
    ("black gram", "jassids"),
    ("black gram", "whitefly"),
    ("cumin", "jassids"),
    ("groundnut", "leaf webber"),
    # Dosage leakage into pest column — same pattern as Okra.
    ("cucumber", "0.02 g/plant"),
    ("cucumber", "160 to 200 g/ha"),
    ("pomegranate", "0.20g/ dripper"),
    ("pomegranate", "0.80 g/ plant"),
}

# (2) Global rename: raw suffix key → canonical suffix, regardless of crop.
_PEST_ALIASES_GLOBAL: dict[str, str] = {
    "jassid": "Leaf hopper",
    "jassids": "Leaf hoppers",
    # Plural → singular Cosh canonicals (user call 2026-12-06).
    "aphids": "Aphid",
    "whiteflies": "Whitefly",
    "leaf hoppers": "Leaf Hopper",
    "leafhoppers": "Leaf Hopper",
    # 2026-12-12 — "Tobacco leaf eating caterpillar" is the colloquial
    # name for Spodoptera litura in CIBRC paperwork. Cosh canonical is
    # "Spodoptera Caterpillar" (available on Cotton, Cabbage, and ~25
    # other crops). Global alias — any crop that has the Cosh entry
    # picks it up automatically.
    "tobacco leaf eating caterpillar": "Spodoptera Caterpillar",
    "tobacco leaf eating caterpillars": "Spodoptera Caterpillar",
    # Generic "Leaf eating caterpillar" without the Tobacco prefix also
    # means Spodoptera litura in CIBRC paperwork. Observed on Tomato +
    # Groundnut 2026-12-12.
    "leaf eating caterpillar": "Spodoptera Caterpillar",
    "leaf eating caterpillars": "Spodoptera Caterpillar",
    # Trailing slash variant (`Tomato - Leaf eating caterpillar/`).
    "leaf eating caterpillar/": "Spodoptera Caterpillar",
    # Plural "Cut worms" → singular Cosh canonical.
    "cut worms": "Cutworm",
    "cut worm": "Cutworm",
    # Root Grub(s) ↔ White Grub(s): universally equivalent in Cosh
    # (slash-form canonical `{Crop} - Root Grub/White Grub`). CIBRC
    # canonical is `White Grub` (set by the whitegrub-regex rewrite
    # a few blocks up). Crop Health advisory authors use `Root Grub`.
    # User call 2026-12-09: align Crop Health to CIBRC canonical.
    "root grub": "White Grub",
    "root grubs": "White Grubs",
}

# (3) One → many expansion: (crop_canonical_lower, raw_pest_suffix_key)
#     → list of canonical pest suffixes. One input row becomes len(list)
#     output rows.
_PEST_EXPANSIONS: dict[tuple[str, str], list[str]] = {
    ("cotton", "bollworms"): [
        "American Bollworm",
        "Pink Bollworm",
        "Spiny Bollworm",
        "Spotted Bollworm",
    ],
    # 2026-12-12 — user rule: SINGULAR "bollworm" on Cotton = American
    # bollworm only (default for the unqualified term, Helicoverpa
    # armigera). Moved out of the hand-curated dict so the umbrella-
    # expansion layer in `pest_resolution.py` can serve it — keeping
    # the singular/plural split visible in one place.
    # PLURAL "bollworms" retains the 4-expansion below.
    # NOTE: "boll worm" / "boll worms" variants no longer need their
    # own expansions — `_PEST_SUBSTRING_REWRITES` collapses them to
    # "Bollworm"/"Bollworms" upstream, which then hit the two
    # expansions above. Keeping the `("cotton", "boll worm")` /
    # `("cotton", "boll worms")` entries here would be dead code.
    #
    # "Bollworm complex" and "Bollworms complex" are CIBRC suffixes
    # meaning "all four bollworms together" (observed 2026-12-07).
    # Expand like bare Bollworm(s).
    ("cotton", "bollworm complex"): [
        "American Bollworm",
        "Pink Bollworm",
        "Spiny Bollworm",
        "Spotted Bollworm",
    ],
    ("cotton", "bollworms complex"): [
        "American Bollworm",
        "Pink Bollworm",
        "Spiny Bollworm",
        "Spotted Bollworm",
    ],
    # Multi-pest compound cell observed in CIBRC xlsx; preserve all
    # four bollworms + the scientific name is just an alias for
    # American Bollworm (= Helicoverpa armigera), so the 4-expansion
    # covers it without creating a duplicate.
    ("cotton", "bollworms- helicoverpa armigera"): [
        "American Bollworm",
        "Pink Bollworm",
        "Spiny Bollworm",
        "Spotted Bollworm",
    ],
    # ── Pigeon Pea pod-borer family (user call 2026-12-07): generic
    # "Pod borer" / "Pod borer complex" → 3 canonicals. CIBRC uses
    # many Red gram / Pigeon pea crop spellings but `_CROP_ALIASES`
    # canonicalises them all to "Pigeon Pea" upstream, so the keys
    # here are scoped to "pigeon pea".
    ("pigeon pea", "pod borer"): [
        "Helicoverpa Caterpillar/Gram Pod Borer",
        "Spotted Pod Borer",
        "Spiny Pod Borer",
    ],
    ("pigeon pea", "pod borer complex"): [
        "Helicoverpa Caterpillar/Gram Pod Borer",
        "Spotted Pod Borer",
        "Spiny Pod Borer",
    ],
    # ── Tea generic Mites + compound (user call 2026-12-07):
    # "Tea - Mites" is ambiguous — Cosh has five Tea mite canonicals.
    # Expand to all five so the regulatory claim lands against each.
    ("tea", "mites"): [
        "Pink Mite", "Purple Mite", "Red Spider Mite",
        "Scarlet Mite", "Yellow Mite",
    ],
    # Compound cell with two specific mites named — split into each.
    ("tea", "scarlet mite red spider mite"): [
        "Scarlet Mite", "Red Spider Mite",
    ],

    # ── 2026-12-07 batch #2 compound-cell expansions.
    # Chilli - Thrips Mites → two separate pests.
    ("chilli", "thrips mites"): ["Thrips", "Mite/Spider Mite"],
    # Cotton - Whitefly Aphids → two separate pests (uses Cosh
    # canonicals: Whitefly singular, Aphid singular).
    ("cotton", "whitefly aphids"): ["Whitefly", "Aphid"],
    # Paddy (Rice) - Brown plant hopper Gall midge → two pests.
    # After crop canonicalisation: Rice - Brown plant hopper Gall midge.
    # Suffix key "brown plant hopper gall midge" expands to the two
    # specific Cosh canonicals.
    ("rice", "brown plant hopper gall midge"): [
        "Brown Plant Hopper", "Gall Midge",
    ],
    # Chilli Mites — Cosh splits into two slash-form entries, one for
    # spider mites, one for yellow mites.
    ("chilli", "mites"): [
        "Mite/Spider Mite",
        "Mite/Yellow Mite",
    ],

    # ── 2026-12-12 PM: multi-pest run-on cells observed on v37 xlsx.
    # These don't carry a hard separator the multi-pest splitter can
    # detect — hand-curated expansions for the specific wordings.
    ("brinjal", "leucinodes orbonalis aphids"): [
        "Shoot and Fruit Borer", "Aphid",
    ],
    ("brinjal", "aphis gossypii thrips- thrips tabaci"): [
        "Aphid", "Thrips",
    ],
    ("bitter gourd", "aphis gossypii pumpkin"): [
        "Aphid", "Pumpkin Caterpillar",
    ],
    ("bitter gourd", "caterpillar- diaphania indica"): ["Pumpkin Caterpillar"],
    ("ridge gourd", "aphis gossypii pumpkin"): [
        "Aphid", "Pumpkin Caterpillar",
    ],
    ("ridge gourd", "caterpillar- diaphania indica"): ["Pumpkin Caterpillar"],
    ("watermelon", "aphis gossypii leaf miner"): [
        "Aphid", "Leaf Miner",
    ],
    ("cotton", "jassid whitefly"): ["Leaf Hopper", "Whitefly"],
    ("cotton", "helicoverpa armigera thrips"): [
        "American Bollworm", "Thrips",
    ],
    ("tomato", "helicoverpa armigera leaf miner: liriomyza trifolii thrips"): [
        "Fruit Borer", "Serpentine Leaf Miner", "Thrips",
    ],
    ("cotton", "pectinophora gossypiella leaf worm: spodoptera caterpillar american"): [
        "Pink Bollworm", "Spodoptera Caterpillar", "American Bollworm",
    ],
    # Soybean "Defoliators" — generic umbrella for leaf-eating
    # caterpillars. Cosh entries that fit: Spodoptera Caterpillar,
    # Semilooper, Hairy Caterpillar (Soybean has all three).
    ("soybean", "defoliators"): [
        "Spodoptera Caterpillar", "Semilooper", "Hairy Caterpillar",
    ],
    # Black Gram pod-borer complex — three Cosh canonicals: Pod
    # Borer (bare Helicoverpa), Spotted Pod Borer, Spiny Pod Borer.
    # Same pattern as Pigeon Pea pod borer complex.
    ("black gram", "black gram pod borer complex"): [
        "Pod Borer", "Spotted Pod Borer", "Spiny Pod Borer",
    ],
    ("black gram", "pod borer complex"): [
        "Pod Borer", "Spotted Pod Borer", "Spiny Pod Borer",
    ],

    # 2026-12-13 — Groundnut "Leaf spot" expands to both Early + Late
    # Leaf Spot per user. Both are significant fungal diseases
    # (Cercospora arachidicola = Early, Cercosporidium personatum =
    # Late); CIBRC fungicide registrations typically cover both.
    ("groundnut", "leaf spot"): [
        "Early Leaf Spot", "Late Leaf Spot",
    ],

    # 2026-12-13 — more 2-way expansions per user judgment.
    ("brinjal", "leaf spot"): [
        "Alternaria Leaf Spot", "Cercospora Leaf Spot",
    ],
    ("wheat", "bunt"): [
        "Hill Bunt", "Karnal Bunt",
    ],
    # Banana Fruit rot — Anthracnose (slash form Cosh has as bare
    # "Anthracnose"; match tolerance handles the slash split) + the
    # distinct Cigar End Rot entry.
    ("banana", "fruit rot"): [
        "Anthracnose/Fruit Rot", "Cigar End Rot",
    ],

    # ── 2026-12-13 batch #4 multi-pest expansions ──────────────────
    # Apple compound cell listing both diseases on one row.
    ("apple", "alternaria blotch apple scab"): [
        "Alternaria Blotch", "Scab",
    ],
    # Chilli — Fruit rot + Dieback co-mentioned.
    ("chilli", "fruit rot /die- back"): ["Anthracnose", "Dieback"],
    # Soybean multi-genus Leaf spots cell.
    ("soybean", "leaf spots"): [
        "Alternaria Leaf Spot", "Cercospora Leaf Spot", "Myrothecium Spot",
    ],
    # Pomegranate compound Bacterial Blight + Alternaria.
    ("pomegranate", "bacterial blight alternaria"): [
        "Bacterial Blight", "Leaf and Fruit Spot",
    ],
    # Wheat "Bunt of Wheat" — same 2-way as "Bunt" (user call).
    ("wheat", "bunt of wheat"): ["Hill Bunt", "Karnal Bunt"],
    # Wheat multi-rust shorthand → all three rust slash-forms.
    ("wheat", "rust (brown/leaf/stem/stripe)"): [
        "Rust/Brown Rust", "Rust/Stem Rust", "Rust/Yellow Rust",
    ],
    # Groundnut "Leaf spots" plural — same 2-way as singular.
    ("groundnut", "leaf spots"): ["Early Leaf Spot", "Late Leaf Spot"],

    # ── 2026-12-15 batch #5 (user judgment calls, fungicide review) ─
    # Mango — bare "leaf spot" splits into the two fungal causes per SE.
    ("mango", "leaf spot"): ["Anthracnose", "Phoma Blight"],
    # Apple — bare "Fruit rot" splits into the two canonical Apple
    # fruit rots per SE. (Separate from the Alternaria Blotch alias.)
    ("apple", "fruit rot"): ["Bitter Rot", "Black Rot"],
    # Wheat — the double-parens CIBRC entry
    # "Rust (Brown/Leaf/Stem/Stripe) (Puccinia graminis tritici)" is
    # reduced by iterative paren-strip to bare "rust", so the existing
    # `("wheat", "rust (brown/leaf/stem/stripe)")` key never fires.
    # Match on the post-strip suffix instead.
    ("wheat", "rust"): [
        "Rust/Brown Rust", "Rust/Stem Rust", "Rust/Yellow Rust",
    ],
    # Tomato — bare "Fruit spot" splits per SE.
    ("tomato", "fruit spot"): ["Anthracnose", "Early Blight"],
    # Rice — "Blast (Pyricularia oryzae) of Rice" paren is mid-string
    # (not trailing), so paren-strip leaves it intact. Match the full
    # suffix. Separate from the existing bare "blast of rice" alias
    # (= Leaf Blast only) at the scoped-rename section.
    ("rice", "blast (pyricularia oryzae) of rice"): [
        "Leaf Blast", "Neck Blast",
    ],
}


def _pest_suffix_key(raw_pest: str, canonical_crop: str) -> Optional[str]:
    """Extract the pest-name suffix (text after '{crop} - '), lowered
    and stripped of trailing punctuation. Returns None if the pest
    name doesn't start with the crop prefix (defensive).

    2026-12-13 — also strips trailing parenthesised scientific names
    ("Late blight (Phytophthora infestans)" → "late blight") so the
    alias dict can key on the bare common name. Mirrors the trailing-
    paren strip already present on the Cosh-match side via
    `_annotation_strip_variants`. Fungicide xlsx carries scientific
    names inline in Pest Name per the extractor convention; this
    layer makes the alias path see the same bare form as Cosh-match.
    """
    if not raw_pest or not canonical_crop:
        return None
    prefix = f"{canonical_crop} - "
    if not raw_pest.lower().startswith(prefix.lower()):
        return None
    suffix = raw_pest[len(prefix):].strip()
    # Iteratively strip trailing parenthesised annotations so multi-
    # paren cells like "Gummosis (Foot Rot) (Phytophthora palmivora)"
    # → "Gummosis" collapse through to the bare canonical. A single
    # pass wouldn't touch the inner "(Foot Rot)" paren.
    prev = None
    while prev != suffix:
        prev = suffix
        suffix = _TRAIL_PAREN_RE.sub("", suffix).strip()
    # Strip trailing punctuation (incl. en/em dash) + trailing
    # conjunction words ("and"/"or"/"&"). Shared helper matches
    # `_clean_alt` so alias lookup + Cosh-match tokens agree.
    suffix = _strip_trail(suffix)
    return suffix.lower()


def _apply_pest_aliases_and_expand(
    row: dict, row_idx: int, canonical_crop: str,
    crop_pest_index: Optional[dict] = None,
) -> tuple[list[dict], list[dict]]:
    """Returns (output_rows, auto_correction_records). Normally one
    output row; MAY return multiple if the pest expands.

    Resolution ladder:
      0. Numeric/empty pest cell → drop (returns [], with skip entry
         encoded as a correction so the caller can route to skipped[]).
      1. Hand-curated _PEST_EXPANSIONS (authoritative; "bollworms" → 4).
      2. Hand-curated _PEST_ALIASES scoped rename.
      3. Hand-curated _PEST_ALIASES_GLOBAL rename.
      4. Scientific name → common (full / abbrev-genus / spp. rollup).
      5. Umbrella expansion ("sucking pest" → list, per crop).
      6. Multi-pest split (hard-separator + greedy longest-match).
      7. Fuzzy fallback (edit-distance, threshold 0.88, abstain on tie).
      8. Pass through unchanged → downstream Cosh match will flag.
    """
    from app.services.upload_docs.pest_resolution import (
        is_unresolvable_cell, resolve_scientific, resolve_umbrella,
        split_multi_pest, resolve_fuzzy,
    )

    raw_pest = _trim(row.get(COL_PEST))
    suffix_key = _pest_suffix_key(raw_pest, canonical_crop)
    if suffix_key is None:
        return ([row], [])
    crop_key = canonical_crop.strip().lower()
    corrections: list[dict] = []
    crop_bucket = (crop_pest_index or {}).get(crop_key) or {}

    # (0) Numeric/empty drop — mark with a sentinel correction so caller
    # can route to skipped[]. Can't return [] + plain correction list
    # without losing the audit trail; use a reserved reason.
    if is_unresolvable_cell(suffix_key):
        corrections.append({
            "row": row_idx, "field": COL_PEST,
            "from": raw_pest, "to": "",
            "reason": "pest_unresolvable_dropped",
        })
        return ([], corrections)

    # Helper to produce N expanded rows from a list of canonical suffixes.
    def _expand(suffixes: list[str], reason: str) -> tuple[list[dict], list[dict]]:
        out: list[dict] = []
        cs: list[dict] = []
        for exp in suffixes:
            new_row = dict(row)
            new_pest = f"{canonical_crop} - {exp}"
            new_row[COL_PEST] = new_pest
            out.append(new_row)
            cs.append({
                "row": row_idx, "field": COL_PEST,
                "from": raw_pest, "to": new_pest,
                "reason": reason,
            })
        return (out, cs)

    # (1) Hand-curated expansion dict.
    exps = _PEST_EXPANSIONS.get((crop_key, suffix_key))
    if exps:
        return _expand(exps, "pest_expansion")

    # (2) Scoped rename.
    scoped = _PEST_ALIASES.get((crop_key, suffix_key))
    if scoped is not None:
        new_pest = f"{canonical_crop} - {scoped}"
        if new_pest != raw_pest:
            new_row = dict(row)
            new_row[COL_PEST] = new_pest
            corrections.append({
                "row": row_idx, "field": COL_PEST,
                "from": raw_pest, "to": new_pest,
                "reason": "pest_alias_scoped",
            })
            return ([new_row], corrections)
        return ([row], [])

    # (3) Global rename.
    glob = _PEST_ALIASES_GLOBAL.get(suffix_key)
    if glob is not None:
        new_pest = f"{canonical_crop} - {glob}"
        if new_pest != raw_pest:
            new_row = dict(row)
            new_row[COL_PEST] = new_pest
            corrections.append({
                "row": row_idx, "field": COL_PEST,
                "from": raw_pest, "to": new_pest,
                "reason": "pest_alias_global",
            })
            return ([new_row], corrections)
        return ([row], [])

    # Short-circuit: if the suffix is already an exact Cosh pest for
    # this crop, no resolution needed — the existing row is correct
    # as-is. Prevents the fuzzy fallback from emitting noise
    # corrections on already-valid rows.
    if suffix_key in crop_bucket.get("exact", {}):
        return ([row], [])

    # (4) Scientific-name resolution.
    sci = resolve_scientific(suffix_key, crop_bucket)
    if sci:
        return _expand(sci[0], sci[1])

    # (5) Umbrella expansion.
    umb = resolve_umbrella(suffix_key, crop_key)
    if umb:
        return _expand(umb[0], umb[1])

    # (6) Multi-pest split — rolls into _expand because every fragment
    # becomes its own row. Each fragment runs through the alias ladder
    # (scoped → global → exact) so "Fruit borer; Leaf miner" on Tomato
    # emits ("Tomato - Fruit Borer", "Tomato - Serpentine Leaf Miner")
    # not the raw fragments which wouldn't Cosh-match on their own.
    frags = split_multi_pest(suffix_key, crop_bucket)
    if frags and len(frags) >= 2:
        canonical: list[str] = []
        for frag in frags:
            f = frag.strip()
            f_low = f.lower()
            mapped = (
                _PEST_ALIASES.get((crop_key, f_low))
                or _PEST_ALIASES_GLOBAL.get(f_low)
                or crop_bucket.get("exact", {}).get(f_low)
                or f  # fall through — Cosh match stage flags it
            )
            canonical.append(mapped)
        return _expand(canonical, "multi_pest_split")

    # (7) Fuzzy fallback (last resort, abstain when ambiguous).
    fuz = resolve_fuzzy(suffix_key, crop_bucket)
    if fuz:
        return _expand(fuz[0], fuz[1])

    # (8) Pass through unchanged — Cosh match warning will fire.
    return ([row], [])


def _canonicalise_crop(raw: str) -> tuple[Optional[str], bool]:
    """Returns (canonical_name_or_None, was_rewritten).
    canonical_name_or_None is None if we can't/shouldn't try to map
    (multi-crop or junk — caller should skip the row)."""
    if not raw:
        return (None, False)
    trimmed = raw.strip()
    low = trimmed.lower()

    # Skip multi-crop rows (comma / "&" separated lists) and junk
    # (sentence-form strings — CIBRC's own doc mixes these in).
    if "," in trimmed or "&" in trimmed:
        return (None, False)
    if re.match(r"^\s*for\s+", trimmed, re.IGNORECASE):
        return (None, False)
    if re.match(r"^\s*\(", trimmed):
        return (None, False)
    if low == "public health":
        return (None, False)

    # Alias lookup
    if low in _CROP_ALIASES:
        return (_CROP_ALIASES[low], low != _CROP_ALIASES[low].lower())

    return (trimmed, False)


# ── Helpers ──────────────────────────────────────────────────────────

def _trim(s: Any) -> str:
    if s is None:
        return ""
    return str(s).strip()


def _is_numeric_possibly_combo(v: Any) -> bool:
    """Accepts bare numbers and 'N + M [+ K ...]' combo strings."""
    s = _trim(v)
    if not s:
        return True  # empty = skip the check
    parts = [p.strip() for p in s.split("+")]
    for p in parts:
        try:
            float(p)
        except (ValueError, TypeError):
            return False
    return True


def _is_numeric(v: Any) -> bool:
    s = _trim(v)
    if not s:
        return True
    try:
        float(s)
        return True
    except (ValueError, TypeError):
        return False


def _is_int(v: Any) -> bool:
    s = _trim(v)
    if not s:
        return True
    try:
        f = float(s)
        return f == int(f)
    except (ValueError, TypeError):
        return False


# ── Slash-alternative + plural/singular match tolerance ──────────────
# Cosh's biological_names + common_names_of_inputs use slash-separated
# alternates for synonymous names ("Cotton - American Bollworm /
# Helicoverpa Caterpillar", "Flumite / Flufenzine", "Mite/Spider Mite").
# Cosh also drifts on plural/singular (Cotton - Leaf Hopper vs Brinjal
# - Leaf Hoppers). To avoid a flood of unmatched rows that are really
# the same entity, the matcher canonicalises both the xlsx value AND
# every catalog entry into a set of lookup tokens:
#   - lowercase + collapse whitespace
#   - for a "Crop - Pest" name, split pest part on '/' into alts
#   - for each alt, also add a de-pluralised form of the last word
# Match succeeds if the xlsx-side token set intersects the catalog's
# aggregated token set. Applied by _cosh_match_report below.


def _depluralize_last_word(s: str) -> Optional[str]:
    """If the last word of s looks plural, return s with that word
    singularised; else None. English rules only — good enough for the
    biology nouns in the CIBRC/Cosh catalogs (hopper/hoppers,
    aphid/aphids, nematode/nematodes, mite/mites, whitefly/whiteflies).
    """
    s = s.strip()
    if not s:
        return None
    words = s.split()
    if not words:
        return None
    last = words[-1]
    low = last.lower()
    if len(low) <= 2:
        return None
    # whiteflies → whitefly
    if low.endswith("ies") and len(low) > 3:
        new_last = last[:-3] + "y"
    # tomatoes → tomato (but not species → specie)
    elif low.endswith("es") and len(low) > 4 and low[-4] in "sxzh":
        new_last = last[:-2]
    # hoppers → hopper, but not glass → glas
    elif low.endswith("s") and not low.endswith("ss") and not low.endswith("us"):
        new_last = last[:-1]
    else:
        return None
    return " ".join(words[:-1] + [new_last])


_WS_RE = re.compile(r"\s+")
_SLASH_SPLIT_RE = re.compile(r"\s*/\s*")
# ASCII hyphen + en-dash (U+2013) + em-dash (U+2014) + common punct.
# 2026-12-13 — also strip trailing straight/curly quotes. Don't
# include `)` or `]` here — those need to stay so the paren-strip
# regex sees balanced `(...)` / `[...]` to remove.
_TRAIL_PUNCT_RE = re.compile(r"[\s\-,:;.–—\"'’”]+$")
# Trailing conjunctions ("...and" / "...or" / "...&") — CIBRC frequently
# leaves hanging words after a compound-pest cell got truncated.
_TRAIL_CONJ_RE = re.compile(r"\s+(and|or|&)\s*$", re.IGNORECASE)
# 2026-12-11 — inner dash followed by whitespace-separated binomial-
# looking annotation: "Whitefly- Bemisia tabaci" / "Thrips – Thrips
# palmi" / "Leaf hopper – Amrasca biguttula biguttula". The dash +
# trailing-whitespace is REQUIRED so intra-word hyphens like "red-
# hairy caterpillar" don't false-split. Covers ASCII hyphen, en-dash
# (U+2013), em-dash (U+2014).
_INNER_DASH_ANNOTATION_RE = re.compile(r"\s*[-–—]\s+(\S+(?:\s+\S+)+)$")
# 2026-12-11 — trailing parenthetical annotation: "Fruit borer
# (H.armigera )" / "Jassid (leaf hopper)" / "Pod Borer (H. armigera)".
_TRAIL_PAREN_RE = re.compile(r"\s*\([^)]*\)\s*$")


def _strip_trail(s: str) -> str:
    """Strip trailing punctuation (incl. en/em dash) AND trailing
    conjunction words (and/or/&) from a pest suffix. Shared by
    `_pest_suffix_key` (alias lookup) and `_clean_alt` (Cosh match
    tokens) so both sides see the same canonical form."""
    prev = None
    while prev != s:
        prev = s
        s = _TRAIL_CONJ_RE.sub("", s)
        s = _TRAIL_PUNCT_RE.sub("", s)
    return s.strip()


def _clean_alt(alt: str) -> str:
    """Strip trailing whitespace + punctuation + trailing conjunctions
    from an alternative. Matches the semantics of `_pest_suffix_key`
    so `"Cotton - Pink Bollworm:"`, `"Chilli - Thrips and"`, and
    clean forms all land on the same token."""
    return _strip_trail(alt)


def _annotation_strip_variants(alt: str) -> list[str]:
    """2026-12-11 — emit additional alt variants with trailing
    annotations stripped. Covers two CIBRC-common patterns:

      (a) "whitefly- bemisia tabaci" → "whitefly"
          Inner dash (ASCII hyphen, en-dash, or em-dash) + required
          trailing whitespace + a two-or-more-word suffix. The
          trailing-whitespace requirement prevents intra-word hyphens
          like "red-hairy caterpillar" from false-splitting.

      (b) "fruit borer (h.armigera )" → "fruit borer"
          Trailing parenthetical annotation.

    Returns the stripped variants (0 to 2), excluding the input alt
    itself (caller already adds that). Empty list if neither pattern
    hits.
    """
    out: list[str] = []
    m = _INNER_DASH_ANNOTATION_RE.search(alt)
    if m:
        prefix = alt[:m.start()].strip()
        if prefix:
            out.append(prefix)
    m = _TRAIL_PAREN_RE.search(alt)
    if m:
        prefix = alt[:m.start()].strip()
        if prefix:
            out.append(prefix)
    return out


def _match_tokens(name: str) -> set[str]:
    """Canonical lookup tokens for a crop/pest/common-name value.
    Handles slash-separated alternatives, trailing-punctuation drift,
    and plural/singular tolerance. For 'Crop - Pest' names, slash-split
    applies only to the pest portion (crop stays stable so Chilli/Mite
    doesn't bleed into a non-Chilli entry).

    2026-12-11 — also emits annotation-stripped variants for each
    alt (see `_annotation_strip_variants`) so inputs like
    "Brinjal - Whitefly- Bemisia tabaci" or "Chilli - Fruit borer
    (H.armigera)" also match the bare "Brinjal - Whitefly" /
    "Chilli - Fruit borer" canonical token Cosh already has.
    Variants are additive — the original token is still emitted, so
    nothing that matched before stops matching.
    """
    name = _WS_RE.sub(" ", name.strip()).lower()
    if not name:
        return set()
    # Detect 'Crop - Pest' pattern; split only pest on '/'
    parts = name.split(" - ", 1)
    if len(parts) == 2:
        crop = parts[0].strip()
        pest = parts[1].strip()
        alts = [p.strip() for p in _SLASH_SPLIT_RE.split(pest) if p.strip()]
        out: set[str] = set()
        for alt in alts:
            alt = _clean_alt(alt)
            if not alt:
                continue
            out.add(f"{crop} - {alt}")
            dep = _depluralize_last_word(alt)
            if dep and dep != alt:
                out.add(f"{crop} - {dep}")
            # 2026-12-11 — annotation-stripped variants.
            for stripped in _annotation_strip_variants(alt):
                stripped = _clean_alt(stripped)
                if not stripped:
                    continue
                out.add(f"{crop} - {stripped}")
                dep = _depluralize_last_word(stripped)
                if dep and dep != stripped:
                    out.add(f"{crop} - {dep}")
        return out
    # Non-"Crop - Pest" (e.g. a Common Name of Input with a slash)
    alts = [p.strip() for p in _SLASH_SPLIT_RE.split(name) if p.strip()]
    out = set()
    for alt in alts:
        alt = _clean_alt(alt)
        if not alt:
            continue
        out.add(alt)
        dep = _depluralize_last_word(alt)
        if dep and dep != alt:
            out.add(dep)
        for stripped in _annotation_strip_variants(alt):
            stripped = _clean_alt(stripped)
            if not stripped:
                continue
            out.add(stripped)
            dep = _depluralize_last_word(stripped)
            if dep and dep != stripped:
                out.add(dep)
    return out


# ── Combo-pesticide match (mirrors crop_health_normaliser._combo_match) ─

def _combo_match(needle: str, catalog_lower: set[str] | dict[str, Any]) -> bool:
    """For a bare combo like 'Imidacloprid + Lambda-cyhalothrin', match
    any catalog entry where every bare chemical appears as a
    word-boundary token IN ORDER (so 'A + B' doesn't false-match 'B + A').
    """
    if "+" not in needle:
        return False
    parts = [p.strip().lower() for p in needle.split("+") if p.strip()]
    if len(parts) < 2:
        return False

    def _bare(p: str) -> str:
        toks = p.split()
        bare_toks = []
        for t in toks:
            if t.replace(".", "").replace("%", "").isdigit():
                continue
            if t.endswith("%") and t[:-1].replace(".", "").isdigit():
                continue
            bare_toks.append(t)
        return " ".join(bare_toks).strip()

    bare_parts = [_bare(p) for p in parts if _bare(p)]
    if len(bare_parts) < 2:
        return False

    for key in catalog_lower:
        pos = 0
        ok = True
        for bp in bare_parts:
            m = re.search(r"\b" + re.escape(bp) + r"\b", key[pos:])
            if not m:
                ok = False
                break
            pos += m.end()
        if ok:
            return True
    return False


# ── Main entry point ─────────────────────────────────────────────────

def _maybe_convert_ai_gperlitre(
    corrected: dict, row_idx: int, auto_corrections: list[dict],
) -> None:
    """Rewrite CIBRC's g/L-labelled-as-% a.i. values for liquid
    formulations. For liquids the global trade shorthand '300 SC'
    means 300 g/L SC ≈ 30 %w/v (specific gravity ≈ 1). CIBRC's
    `a.i. (%)` column carries the bare 300 but a %w/v > 100 is
    physically impossible. We divide by 10 + log an auto_correction.
    """
    ai_raw = _trim(corrected.get(COL_AI_CONC))
    form_raw = _trim(corrected.get(COL_FORMULATION)).upper()
    if not ai_raw or not form_raw:
        return
    try:
        ai_val = float(ai_raw)
    except (ValueError, TypeError):
        return
    if ai_val <= 100:
        return
    if form_raw not in _LIQUID_FORMULATION_CODES:
        return
    new_val = ai_val / 10.0
    new_str = f"{new_val:g}"  # drops trailing zeros (30.0 → "30")
    auto_corrections.append({
        "row": row_idx, "field": COL_AI_CONC,
        "from": ai_raw, "to": new_str,
        "reason": "ai_glper_to_pct",
        "detail": (
            f"CIBRC lists a.i.={ai_raw!r} for formulation "
            f"{form_raw!r}; liquid formulations use g/L convention "
            f"in trade names (e.g. '300 SC' = 300 g/L SC). "
            f"Converted to %w/v={new_str} (÷10 at specific gravity ≈ 1)."
        ),
    })
    corrected[COL_AI_CONC] = new_str


def normalise_cibrc_label_claim_xlsx(
    raw_bytes: bytes,
    *,
    cosh_crop_names: set[str],           # canonical crop names
    cosh_pest_names: set[str],           # biological_names (already "Crop - Pest")
    cosh_common_names: set[str],
    cosh_application_methods: set[str],
    cosh_dosage_units: set[str],
    cosh_formulations: set[str],
    # 2026-12-09 — CNs linked to CHEMICAL_PESTICIDES via the Cosh
    # `commonnames_l2` Connect. Separate from the flat cosh_common_names
    # (which unions ALL L2s) so we can emit a specific warning when a
    # CN exists in Cosh but isn't L2-linked — the practice-edit modal
    # renders a blank Common Name dropdown in that case. Dry-run 2026-
    # 12-09 found 134/232 CIBRC-Insecticides CNs orphan (mostly
    # combination molecules). Pass None/empty to skip the check.
    cosh_common_names_l2_linked: Optional[set[str]] = None,
    # 2026-12-10 — formulations REACHABLE under CHEMICAL_PESTICIDES
    # via the TN cascade (a formulation can exist in the Cosh catalog
    # but not be used by any TN under this L2, in which case the
    # modal's Formulation Type dropdown shows blank). Dry-run surfaced
    # `AF` + `Other` as orphans (64 CIBRC rows). Pass None/empty to
    # skip the check.
    cosh_formulations_reachable_for_l2: Optional[set[str]] = None,
) -> tuple[bytes, dict]:
    """Returns (normalised_xlsx_bytes, report_dict).

    Report shape:
        {
            summary: {row_count, kept, skipped,
                      error_count, warning_count, auto_correction_count},
            errors: [...],
            warnings: [...],
            skipped: [...],
            auto_corrections: [...],
            cosh_match: {col_label: {rows_with_value, matched, unmatched,
                                     match_pct, unmatched_values: [...]}}
        }
    """
    try:
        wb = load_workbook(io.BytesIO(raw_bytes), data_only=True)
    except Exception as e:
        return _empty_result(f"Could not open xlsx: {e}")

    # Expect either a single sheet or a "Insecticides" sheet specifically.
    ws = wb["Insecticides"] if "Insecticides" in wb.sheetnames else wb.active
    if ws is None or ws.max_row < 2:
        return _empty_result("xlsx has no data rows.")

    headers = [c.value for c in ws[1]]
    missing = [c for c in LIVE_COLS if c not in headers]
    if missing:
        return _empty_result(f"Missing required columns: {missing}")

    # Build lower-case Cosh lookup sets for case-insensitive matching.
    cosh_crop_lower = {c.lower() for c in cosh_crop_names}
    cosh_pest_lower = {c.lower() for c in cosh_pest_names}

    # Per-crop pest reverse index — shared by all resolution layers.
    # Built once per normalise-call.
    from app.services.upload_docs.pest_resolution import build_crop_pest_index
    crop_pest_index = build_crop_pest_index(cosh_pest_names)
    cosh_common_lower = {c.lower() for c in cosh_common_names}
    cosh_app_lower = {c.lower() for c in cosh_application_methods}
    cosh_du_lower = {c.lower() for c in cosh_dosage_units}
    cosh_form_lower = {c.lower() for c in cosh_formulations}

    raw_rows = list(ws.iter_rows(min_row=2, values_only=True))
    processed: list[dict] = []
    errors: list[dict] = []
    warnings: list[dict] = []
    skipped: list[dict] = []
    auto_corrections: list[dict] = []

    for row_idx, raw_row in enumerate(raw_rows, start=2):
        row = {headers[i]: v for i, v in enumerate(raw_row) if i < len(headers)}
        if not any(_trim(v) for v in row.values()):
            continue  # fully blank row

        # Per-row auto-corrections (whitespace trim) — skip reporting
        # pure-whitespace trims; they're noisy.
        corrected: dict = {}
        for k, v in row.items():
            if v is None:
                corrected[k] = None
            else:
                corrected[k] = str(v).strip() if isinstance(v, str) else v

        # a.i. g/L → %w/v auto-correct (2026-12-10). Divide by 10 when
        # a.i. > 100 AND formulation is liquid (see _LIQUID_FORMULATION_CODES).
        _maybe_convert_ai_gperlitre(corrected, row_idx, auto_corrections)

        # Common Name junk skip — CIBRC occasionally has data-entry
        # garbage in the Common Name column (e.g. literal ",", 2 rows
        # for Paddy/Rice stem borer + leaf folder in the 2026-12
        # dataset). No way to recover a molecule from pure punctuation,
        # so skip silently like multi-crop rows.
        raw_cn_for_skip = _trim(corrected.get(COL_COMMON_NAME))
        if raw_cn_for_skip and not re.search(r"[A-Za-z]", raw_cn_for_skip):
            skipped.append({
                "row": row_idx,
                "reason": "common_name_junk",
                "common_name": raw_cn_for_skip,
                "message": (
                    f"Common Name of Input {raw_cn_for_skip!r} contains "
                    f"no alphabetic characters — data-entry garbage, "
                    f"skipped."
                ),
            })
            continue

        # Crop canonicalisation (alias check + multi-crop/junk skip)
        raw_crop = _trim(corrected.get(COL_CROP))
        canonical, rewritten = _canonicalise_crop(raw_crop)
        if canonical is None:
            skipped.append({
                "row": row_idx,
                "reason": "multi_crop_or_junk",
                "crop": raw_crop,
                "message": (
                    f"Crop {raw_crop!r} is a multi-crop list / "
                    f"non-crop text — skipped."
                ),
            })
            continue
        if canonical != raw_crop:
            auto_corrections.append({
                "row": row_idx, "field": COL_CROP,
                "from": raw_crop, "to": canonical,
                "reason": ("crop_alias" if rewritten
                           else "crop_whitespace_canonicalised"),
            })
            corrected[COL_CROP] = canonical
            # Pest Name carries the SAME crop variant as a prefix
            # ("Rice (Paddy) - Yellow stem borer"). Rewrite the prefix
            # to match the canonical crop so the pest_format check +
            # downstream Cosh biological_names resolution both work.
            raw_pest = _trim(corrected.get(COL_PEST))
            old_prefix = f"{raw_crop} - "
            if raw_pest.lower().startswith(old_prefix.lower()):
                new_pest = f"{canonical} - {raw_pest[len(old_prefix):]}"
                if new_pest != raw_pest:
                    auto_corrections.append({
                        "row": row_idx, "field": COL_PEST,
                        "from": raw_pest, "to": new_pest,
                        "reason": "pest_prefix_followed_crop_alias",
                    })
                    corrected[COL_PEST] = new_pest

        # Dosage unit canonicalisation — strip CIBRC's "of water"
        # suffixes, map "/tree" and "/sucker" scopes to "/plant".
        # Applies to both the a.i. Dosage Unit and Formulation Dosage
        # Unit columns.
        for du_col in (COL_AI_DOSAGE_UNIT, COL_FORM_DOSAGE_UNIT):
            raw_du = _trim(corrected.get(du_col))
            if raw_du:
                canon_du = _DOSAGE_UNIT_ALIASES.get(raw_du.lower())
                if canon_du and canon_du != raw_du:
                    auto_corrections.append({
                        "row": row_idx, "field": du_col,
                        "from": raw_du, "to": canon_du,
                        "reason": "dosage_unit_alias",
                    })
                    corrected[du_col] = canon_du

        # Application method canonicalisation.
        raw_am = _trim(corrected.get(COL_APPLICATION_METHOD))
        if raw_am:
            canon_am = _APPLICATION_METHOD_ALIASES.get(raw_am.lower())
            if canon_am and canon_am != raw_am:
                auto_corrections.append({
                    "row": row_idx, "field": COL_APPLICATION_METHOD,
                    "from": raw_am, "to": canon_am,
                    "reason": "application_method_alias",
                })
                corrected[COL_APPLICATION_METHOD] = canon_am

        # Formulation Type canonicalisation (2026-12-12). Three layers:
        #   (a) Known-not-in-Cosh pairs (Fenvalerate 2% Low Volume) →
        #       skip the row silently with an audit entry.
        #   (b) Per-(cn, ai%) overrides when Formulation = "Other" →
        #       rewrite to the specific formulation code. Uses RAW
        #       CIBRC CN + AI% values (before substring rewrites), so
        #       keys reflect the agri-team's wording.
        #   (c) Simple global aliases (AF → SC) → rewrite.
        raw_form = _trim(corrected.get(COL_FORMULATION))
        raw_cn_for_form = _trim(corrected.get(COL_COMMON_NAME))
        raw_ai_for_form = _trim(corrected.get(COL_AI_CONC))
        if raw_form and raw_cn_for_form:
            cn_key = re.sub(r"\s+", " ", raw_cn_for_form.strip().lower())
            ai_key = re.sub(r"\s+", " ", raw_ai_for_form.strip().lower())
            # (a) Not-in-Cosh skip.
            if (cn_key, ai_key) in _FORMULATION_NOT_IN_COSH:
                skipped.append({
                    "row": row_idx,
                    "reason": "formulation_not_in_cosh",
                    "common_name": raw_cn_for_form,
                    "ai_concentration": raw_ai_for_form,
                    "formulation_type": raw_form,
                    "message": (
                        f"{raw_cn_for_form} {raw_ai_for_form}% uses a "
                        f"formulation not present in Cosh — regulatory "
                        f"claim preserved in audit but not composable."
                    ),
                })
                continue
            # (b) Per-(cn, ai%) override for Formulation = "Other".
            if raw_form.lower() == "other":
                override = _FORMULATION_OTHER_OVERRIDES.get((cn_key, ai_key))
                if override:
                    auto_corrections.append({
                        "row": row_idx, "field": COL_FORMULATION,
                        "from": raw_form, "to": override,
                        "reason": "formulation_other_override",
                    })
                    corrected[COL_FORMULATION] = override
                    raw_form = override
        # (c) Simple alias — AF → SC and any future one-to-one maps.
        if raw_form:
            canon_form = _FORMULATION_ALIASES.get(raw_form.lower())
            if canon_form and canon_form != raw_form:
                auto_corrections.append({
                    "row": row_idx, "field": COL_FORMULATION,
                    "from": raw_form, "to": canon_form,
                    "reason": "formulation_alias",
                })
                corrected[COL_FORMULATION] = canon_form

        # Common Name of Input canonicalisation — two-stage:
        #   (a) Substring rewrites (chlorpyrifos→chlorpyriphos, all
        #       Lambda cyhalothrin variants → Lambda-cyhalothrin) —
        #       apply wherever the molecule name appears, including
        #       inside combos.
        #   (b) Exact alias lookup (combo bare → combo decorated,
        #       isolated spelling fixes) — operates on the
        #       post-substring value.
        # Both run before the Cosh match pass so exact-string match
        # can hit the Cosh catalog.
        raw_cn = _trim(corrected.get(COL_COMMON_NAME))
        if raw_cn:
            # (a) Substring rewrites — may chain if multiple patterns
            # match (e.g. "Chlorpyrifos + Lambda cyhalothrin" would
            # fire both).
            for pattern, replacement, reason in _COMMON_NAME_SUBSTRING_REWRITES:
                if pattern.search(raw_cn):
                    new_cn = pattern.sub(replacement, raw_cn)
                    if new_cn != raw_cn:
                        auto_corrections.append({
                            "row": row_idx, "field": COL_COMMON_NAME,
                            "from": raw_cn, "to": new_cn,
                            "reason": reason,
                        })
                        corrected[COL_COMMON_NAME] = new_cn
                        raw_cn = new_cn
            # (b) Exact alias lookup on the post-substring value.
            canon_cn = _COMMON_NAME_ALIASES.get(raw_cn.lower())
            if canon_cn and canon_cn != raw_cn:
                auto_corrections.append({
                    "row": row_idx, "field": COL_COMMON_NAME,
                    "from": raw_cn, "to": canon_cn,
                    "reason": "common_name_alias",
                })
                corrected[COL_COMMON_NAME] = canon_cn

        # Pest-name substring rewrites — collapse CIBRC spelling
        # drift ("boll worm" → "Bollworm", etc.) BEFORE the alias +
        # expansion lookup so keys in those dicts can reference the
        # canonical form. Runs on the full "{Crop} - {Pest}" value;
        # the regex word boundaries prevent crop-name collisions.
        raw_pest = _trim(corrected.get(COL_PEST))
        if raw_pest:
            for pattern, replacement, reason in _PEST_SUBSTRING_REWRITES:
                if pattern.search(raw_pest):
                    new_pest = pattern.sub(replacement, raw_pest)
                    if new_pest != raw_pest:
                        auto_corrections.append({
                            "row": row_idx, "field": COL_PEST,
                            "from": raw_pest, "to": new_pest,
                            "reason": reason,
                        })
                        corrected[COL_PEST] = new_pest
                        raw_pest = new_pest

        # Trailing-junk cleanup on the Pest Name value itself. The
        # strip was already applied inside `_pest_suffix_key` (alias
        # lookup) and `_clean_alt` (Cosh match tokens), so matches have
        # always worked for `"Chilli - Thrips and"` et al. But the
        # Normalised xlsx preserves the untouched pest value — this
        # step rewrites it so the download carries the clean form too.
        # Applied to the pest portion only (keeps crop prefix stable).
        if raw_pest and " - " in raw_pest:
            crop_prefix, pest_suffix = raw_pest.split(" - ", 1)
            cleaned_suffix = _strip_trail(pest_suffix)
            if cleaned_suffix and cleaned_suffix != pest_suffix:
                new_pest = f"{crop_prefix} - {cleaned_suffix}"
                auto_corrections.append({
                    "row": row_idx, "field": COL_PEST,
                    "from": raw_pest, "to": new_pest,
                    "reason": "pest_trailing_cleanup",
                })
                corrected[COL_PEST] = new_pest
                raw_pest = new_pest

        # Pest skip — drop irrecoverable split leftovers (e.g. "Rice -
        # Hopper" alone, after a sibling row already carried the full
        # "Rice - Brown Plant Hopper" via scoped alias). Checked AFTER
        # substring rewrites + crop-prefix rewrite so skip keys reference
        # the canonical form. Row is removed from processed[]; preserved
        # in skipped[] for audit.
        canon_crop_for_skip = _trim(corrected.get(COL_CROP))
        pest_suffix_for_skip = _pest_suffix_key(
            _trim(corrected.get(COL_PEST)), canon_crop_for_skip,
        )
        if pest_suffix_for_skip is not None and (
            (canon_crop_for_skip.lower(), pest_suffix_for_skip) in _PEST_SKIPS
        ):
            skipped.append({
                "row": row_idx,
                "reason": "pest_fragment",
                "crop": canon_crop_for_skip,
                "pest": _trim(corrected.get(COL_PEST)),
                "message": (
                    f"Pest {corrected.get(COL_PEST)!r} is a CIBRC "
                    f"data-entry fragment (sibling row carries the "
                    f"full regulatory claim). Skipped silently."
                ),
            })
            continue

        # Pest-name alias + expansion (after crop-prefix rewrite + the
        # substring rewrites above, so suffix extraction uses the
        # canonical crop AND canonical pest spelling). May yield
        # multiple rows for expansion cases ("bollworms" → 4 rows) or
        # zero rows for numeric/empty cells (dropped with audit trail).
        expanded_rows, pest_corrections = _apply_pest_aliases_and_expand(
            corrected, row_idx, _trim(corrected.get(COL_CROP)),
            crop_pest_index,
        )
        # Route numeric/empty drops to skipped[] with the raw context;
        # the SE can inspect these in the upload report. Other
        # corrections flow through auto_corrections[] as usual.
        for c in pest_corrections:
            if c.get("reason") == "pest_unresolvable_dropped":
                skipped.append({
                    "row": row_idx,
                    "reason": "pest_unresolvable",
                    "crop": _trim(corrected.get(COL_CROP)),
                    "pest": c.get("from"),
                    "message": (
                        f"Pest cell {c.get('from')!r} is numeric-only / "
                        f"empty / has no alphabetic content — dropped. "
                        f"Fix the source xlsx or leave for SE review."
                    ),
                })
            else:
                auto_corrections.append(c)

        # Row-level validation + processed-list insertion per expanded row.
        for expanded in expanded_rows:
            _validate_row(row_idx, expanded, errors, warnings)
            processed.append({"row": row_idx, "data": expanded, "_notes": []})

    # ── Normalisation-time dedup (user call 2026-12-08) ─────────────
    # CIBRC publishes multiple rows per (crop, pest, molecule) when it
    # splits the same regulatory claim across several pest-name
    # variants ("Cardamom - Shoot" / "Shoot borer" / "Capsule borer"
    # all now alias to "Shoot and Capsule Borer"). Downstream library
    # consumers don't need to see those duplicates.
    #
    # Key = 6-tuple (crop, pest, common_name, ai_concentration,
    # formulation_type, application_method). Crop + pest MUST be in
    # the key so Acephate-approved-for-Thrips doesn't collapse into
    # Acephate-approved-for-ShootBorer (different regulatory claims).
    # Dose excluded per user: "it would be rather very strange if two
    # dosages are approved for the same pest."
    seen_keys: set = set()
    deduplicated: list[dict] = []
    dedup_removed_count = 0
    for p in processed:
        d = p["data"]
        def _k(col: str) -> str:
            v = d.get(col)
            return (str(v).strip().lower()) if v is not None else ""
        key = (
            _k(COL_CROP), _k(COL_PEST), _k(COL_COMMON_NAME),
            _k(COL_AI_CONC), _k(COL_FORMULATION),
            _k(COL_APPLICATION_METHOD),
        )
        if key in seen_keys:
            dedup_removed_count += 1
            continue
        seen_keys.add(key)
        deduplicated.append(p)
    processed = deduplicated

    # Cosh match pass
    cosh_match = _cosh_match_report(
        processed,
        cosh_crop_lower=cosh_crop_lower,
        cosh_pest_lower=cosh_pest_lower,
        cosh_common_lower=cosh_common_lower,
        cosh_app_lower=cosh_app_lower,
        cosh_du_lower=cosh_du_lower,
        cosh_form_lower=cosh_form_lower,
    )

    # Unresolved crops also count as skip candidates — a row whose crop
    # isn't in Cosh's crop list can't be surfaced in CP (CP picker is
    # keyed on cosh crop_id). Emit a warning but DON'T drop from the
    # normalised file — Cosh ops may catch up later.
    for p in processed:
        crop = _trim(p["data"].get(COL_CROP)).lower()
        if crop and crop not in cosh_crop_lower:
            warnings.append({
                "row": p["row"], "field": COL_CROP,
                "rule": "crop_not_in_cosh",
                "message": (
                    f"Crop {p['data'].get(COL_CROP)!r} is not in the "
                    f"Cosh crops catalog. Add to the alias map in "
                    f"cibrc_label_claim_normaliser.py or ask Cosh ops "
                    f"to catalogue it. Row will not surface in CP "
                    f"until this resolves."
                ),
            })

    # 2026-12-09 — Pass 5.5 equivalent: per-CN check that the molecule
    # is linked to L2=CHEMICAL_PESTICIDES in Cosh. Separate from the
    # cosh_match report (which only checks existence in the flat CN
    # catalog). Fires when the CN passes the flat check (in catalog,
    # active) but is missing a `commonnames_l2` Connect row — makes
    # the practice-edit modal's Common Name dropdown render blank
    # downstream. Mirrors crop_health_normaliser._check_cn_l2_linkage;
    # single-L2 per file (INSECTICIDE → CHEMICAL_PESTICIDES) so no
    # per-row L2 lookup needed.
    if cosh_common_names_l2_linked:
        l2_lower = {c.strip().lower() for c in cosh_common_names_l2_linked}
        emitted_cns: set[str] = set()
        for p in processed:
            cn = _trim(p["data"].get(COL_COMMON_NAME))
            if not cn:
                continue
            cn_lower = cn.lower()
            if cn_lower in l2_lower:
                continue
            if cn_lower in emitted_cns:
                continue
            emitted_cns.add(cn_lower)
            warnings.append({
                "row": p["row"], "field": COL_COMMON_NAME,
                "rule": "cn_not_linked_to_l2",
                "message": (
                    f"Cosh has no active link between {cn!r} and L2 "
                    f"'Chemical Pesticides'. Add the `commonnames_l2` "
                    f"Connect row in Cosh — otherwise the Common Name "
                    f"dropdown will render blank in the practice edit "
                    f"modal for this molecule."
                ),
            })

    # 2026-12-10 — Formulation orphan check. A formulation code that
    # exists in Cosh's `formulations` Core but isn't reached by any
    # Trade Name under CHEMICAL_PESTICIDES won't appear in the modal's
    # Formulation Type dropdown → blank. Dedupe per formulation value.
    if cosh_formulations_reachable_for_l2:
        form_lower = {
            f.strip().lower() for f in cosh_formulations_reachable_for_l2
        }
        emitted_forms: set[str] = set()
        for p in processed:
            ft = _trim(p["data"].get(COL_FORMULATION))
            if not ft:
                continue
            ft_lower = ft.lower()
            if ft_lower in form_lower:
                continue
            if ft_lower in emitted_forms:
                continue
            emitted_forms.add(ft_lower)
            warnings.append({
                "row": p["row"], "field": COL_FORMULATION,
                "rule": "formulation_not_reachable_for_l2",
                "message": (
                    f"Formulation {ft!r} isn't reached by any Trade "
                    f"Name under L2 'Chemical Pesticides' in Cosh. "
                    f"Modal Formulation Type dropdown will render blank "
                    f"for practices with this value. Either register a "
                    f"TN with this formulation under the L2 in Cosh, "
                    f"or update the CIBRC source to a reachable code."
                ),
            })

    normalised_bytes = _write_normalised_xlsx(processed, headers)

    summary = {
        "row_count": len(raw_rows),
        "kept": len(processed),
        "skipped": len(skipped),
        "deduplicated": dedup_removed_count,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "auto_correction_count": len(auto_corrections),
    }
    return (
        normalised_bytes,
        {
            "summary": summary,
            "errors": errors,
            "warnings": warnings,
            "skipped": skipped,
            "auto_corrections": auto_corrections,
            "cosh_match": cosh_match,
        },
    )


# ── Validation ───────────────────────────────────────────────────────

def _validate_row(
    row_num: int, row: dict,
    errors: list[dict], warnings: list[dict],
) -> None:
    def err(field: str, rule: str, message: str) -> None:
        errors.append({"row": row_num, "field": field, "rule": rule, "message": message})

    def warn(field: str, rule: str, message: str) -> None:
        warnings.append({"row": row_num, "field": field, "rule": rule, "message": message})

    for col in REQUIRED_COLS:
        if not _trim(row.get(col)):
            err(col, "required_missing", f"'{col}' is required.")

    pt = _trim(row.get(COL_PRODUCT_TYPE))
    if pt and pt not in ALLOWED_PRODUCT_TYPES:
        err(COL_PRODUCT_TYPE, "vocab_product_type",
            f"Product Type {pt!r} not in {sorted(ALLOWED_PRODUCT_TYPES)}.")

    # Pest Name format check — expect "{Crop} - {Pest}" matching the
    # Crop Name column. Gives Cosh biological_names resolution a shot.
    crop = _trim(row.get(COL_CROP))
    pest = _trim(row.get(COL_PEST))
    if crop and pest and not pest.lower().startswith(f"{crop.lower()} - "):
        errors.append({
            "row": row_num, "field": COL_PEST,
            "rule": "pest_format",
            "message": (
                f"Pest Name {pest!r} doesn't start with '{crop} - '. "
                f"Cosh biological_names resolution expects the "
                f"'{{Crop}} - {{Pest}}' format."
            ),
        })

    # Numerics — allow premix combo format for a.i. (%). Also
    # tolerate "?" as a CIBRC placeholder for unknown AI% (seen on
    # ~10 rows in the 2026-12 dataset) — warning not error.
    ai_raw = _trim(row.get(COL_AI_CONC))
    if ai_raw == "?":
        warn(COL_AI_CONC, "ai_unknown",
             "a.i. (%) marked '?' — CIBRC placeholder for unknown. "
             "Row preserved; SE should verify from upstream source.")
    elif not _is_numeric_possibly_combo(ai_raw):
        err(COL_AI_CONC, "numeric",
            f"a.i. (%) must be numeric (or 'N + M' for combos). "
            f"Got {row.get(COL_AI_CONC)!r}.")
    if not _is_numeric(row.get(COL_AI_DOSAGE)):
        err(COL_AI_DOSAGE, "numeric",
            f"a.i. Dosage must be numeric. Got {row.get(COL_AI_DOSAGE)!r}.")
    if not _is_numeric(row.get(COL_FORM_DOSAGE)):
        err(COL_FORM_DOSAGE, "numeric",
            f"Formulation Dosage must be numeric. "
            f"Got {row.get(COL_FORM_DOSAGE)!r}.")
    if not _is_int(row.get(COL_WAITING_PERIOD)):
        err(COL_WAITING_PERIOD, "integer",
            f"Waiting Period must be an integer number of days. "
            f"Got {row.get(COL_WAITING_PERIOD)!r}.")


# ── Cosh match report ────────────────────────────────────────────────

def _cosh_match_report(
    processed: list[dict],
    *,
    cosh_crop_lower: set[str],
    cosh_pest_lower: set[str],
    cosh_common_lower: set[str],
    cosh_app_lower: set[str],
    cosh_du_lower: set[str],
    cosh_form_lower: set[str],
) -> dict:
    """Six match sub-reports: Crop, Pest, Common Name, Application
    Method, Dosage Unit, Formulation.

    Matching strategy (2026-12-07): canonicalise both the xlsx value
    and each catalog entry via `_match_tokens` → lookup via set
    intersection. This gives case-insensitive match + slash-alternative
    tolerance (`Rice - Brown Plant Hopper` matches
    `Rice - Plant Hopper/Brown Plant Hopper` AND Cosh's bare
    `Rice - Brown Plant Hopper`) + plural/singular tolerance
    (`Cotton - Leaf Hoppers` matches Cosh's `Cotton - Leaf Hopper`).
    """
    # Build token index per catalog once — avoids re-tokenising every
    # row.
    specs = [
        (COL_CROP, cosh_crop_lower, False),
        (COL_PEST, cosh_pest_lower, False),
        (COL_COMMON_NAME, cosh_common_lower, True),   # combo-match enabled
        (COL_APPLICATION_METHOD, cosh_app_lower, False),
        (COL_FORM_DOSAGE_UNIT, cosh_du_lower, False),
        (COL_FORMULATION, cosh_form_lower, False),
    ]
    catalog_token_sets: dict[str, set[str]] = {}
    for col, catalog_lower, _ in specs:
        tokens: set[str] = set()
        for entry in catalog_lower:
            tokens.update(_match_tokens(entry))
        catalog_token_sets[col] = tokens

    out: dict = {}
    for col, catalog_lower, allow_combo in specs:
        catalog_tokens = catalog_token_sets[col]
        total = 0
        matched = 0
        unmatched_counter: Counter = Counter()
        unmatched_rows: dict = defaultdict(list)
        for p in processed:
            v = _trim(p["data"].get(col))
            if not v:
                continue
            total += 1
            v_tokens = _match_tokens(v)
            if v_tokens & catalog_tokens:
                matched += 1
                p["_notes"].append(f"{col}: matched")
            elif allow_combo and _combo_match(v, catalog_lower):
                matched += 1
                p["_notes"].append(f"{col}: matched")
            else:
                unmatched_counter[v] += 1
                unmatched_rows[v].append(p["row"])
                p["_notes"].append(f"{col}: unmatched")
        unmatched_list = []
        for value, cnt in unmatched_counter.most_common():
            unmatched_list.append({
                "value": value,
                "row_count": cnt,
                "rows": unmatched_rows[value][:10],
            })
        out[col] = {
            "rows_with_value": total,
            "matched": matched,
            "unmatched": total - matched,
            "match_pct": (
                round(100 * matched / total, 1) if total else None
            ),
            "unmatched_values": unmatched_list,
        }
    return out


# ── Normalised xlsx writer ───────────────────────────────────────────

def _write_normalised_xlsx(processed: list[dict], src_headers: list) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Insecticides"

    # Preserve the original header order + append the notes column.
    all_headers = [h for h in src_headers if h]
    if NOTES_COL not in all_headers:
        all_headers.append(NOTES_COL)
    ws.append(all_headers)

    for p in processed:
        d = p["data"]
        row_out = []
        for h in all_headers:
            if h == NOTES_COL:
                row_out.append(" | ".join(p.get("_notes", [])))
            else:
                row_out.append(d.get(h))
        ws.append(row_out)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _empty_result(reason: str) -> tuple[bytes, dict]:
    wb = Workbook()
    ws = wb.active
    ws.append(LIVE_COLS + [NOTES_COL])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue(), {
        "summary": {
            "row_count": 0, "kept": 0, "skipped": 0,
            "error_count": 1, "warning_count": 0, "auto_correction_count": 0,
        },
        "errors": [{"row": None, "field": None, "rule": "file_error", "message": reason}],
        "warnings": [], "skipped": [], "auto_corrections": [], "cosh_match": {},
    }
