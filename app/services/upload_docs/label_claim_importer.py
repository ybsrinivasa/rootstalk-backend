"""Import published CIBRC Label Claim xlsx into the
`cibrc_label_claim_practice` library table.

Phase 4 Slice 2. Called by publish-to-CP / unpublish-from-CP endpoints
when the document is a Label Claim type (LABEL_CLAIM_INSECTICIDE,
future LABEL_CLAIM_FUNGICIDE, etc.). Shape mirrors the Crop Health
Advisory library importer (`library_importer._rebuild_library_for_crop`)
but keyed on `chemistry_class` instead of `crop_cosh_id`, since a
single Label Claim xlsx spans every crop CIBRC has certified for that
chemistry.

Invariant: for a given chemistry_class, the rows in
`cibrc_label_claim_practice` reflect the currently-serving published
document (or no rows if nothing is currently published).

Cosh resolution happens at ingest. For each Normalised xlsx row we
try to resolve:
  - crop_cosh_id against Cosh crops (biological_names classified as Crop)
  - pest_cosh_id against Cosh biological_names (via _match_tokens so
    slash-form, plural/singular, trailing-punct tolerance applies)
  - common_name_cosh_id against Cosh common_names_of_inputs

Unresolved fields stay NULL in the library — the regulatory data
still enters, and the CP picker's pest/crop filter can only target
the resolved rows. The raw strings are preserved on the library row
for audit + later resolution if Cosh catches up.
"""
from __future__ import annotations

import io
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional
from urllib.request import urlopen

from openpyxl import load_workbook
from sqlalchemy import delete, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.sync.models import CoshCoreItem
from app.modules.upload_docs.models import (
    CibrcLabelClaimPractice,
    DOC_TYPE_TO_CHEMISTRY_CLASS,
    UploadedDocument,
)
from app.services.cosh_crop_view import list_crops
from app.services.upload_docs.cibrc_label_claim_normaliser import (
    COL_AI_CONC, COL_AI_DOSAGE, COL_AI_DOSAGE_UNIT, COL_APPLICATION_METHOD,
    COL_COMMON_NAME, COL_CROP, COL_DOSAGE_NOTE, COL_FORM_DOSAGE,
    COL_FORM_DOSAGE_UNIT, COL_FORMULATION, COL_PEST, COL_PRODUCT_TYPE,
    COL_VOLUME_PER_PLANT, COL_VOLUME_PER_PLANT_UNIT, COL_WAITING_PERIOD,
    NOTES_COL, _match_tokens,
)
import re


COSH_BIOLOGICAL_NAMES = "biological_names"
COSH_COMMON_NAMES_OF_INPUTS = "common_names_of_inputs"


# ── Helpers ──────────────────────────────────────────────────────────

def _s(v: Any) -> Optional[str]:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _dec(v: Any) -> Optional[Decimal]:
    """Coerce xlsx cell to Decimal or None. CIBRC's placeholder '?'
    becomes None; blank strings become None. Non-numeric strings
    become None (match report already flagged non-numerics)."""
    if v is None:
        return None
    s = str(v).strip()
    if not s or s == "?":
        return None
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        return None


def _int(v: Any) -> Optional[int]:
    if v is None:
        return None
    s = str(v).strip()
    if not s or s == "?":
        return None
    try:
        return int(float(s))
    except (ValueError, TypeError):
        return None


# ── Cosh lookup builders ─────────────────────────────────────────────

async def _build_biological_name_lookup(
    db: AsyncSession,
) -> dict[str, str]:
    """Return a dict `{match_token: cosh_id}` for every ACTIVE
    biological_name in Cosh, where tokens come from `_match_tokens`
    (which applies slash-form, plural/singular, trailing-punct
    tolerance). First-wins on collision — rare at the token level
    since full names are mostly unique. Used for both pest + crop
    resolution (crops are a filtered subset of biological_names;
    `list_crops` returns the crop subset).
    """
    rows = (await db.execute(
        select(CoshCoreItem).where(
            CoshCoreItem.core_type == COSH_BIOLOGICAL_NAMES,
            CoshCoreItem.status == "active",
        )
    )).scalars().all()
    out: dict[str, str] = {}
    for row in rows:
        tr = row.translations or {}
        name = (tr.get("en") or tr.get("English") or "").strip()
        if not name:
            continue
        for token in _match_tokens(name):
            out.setdefault(token, row.cosh_id)
    return out


async def _build_common_name_lookups(
    db: AsyncSession,
) -> tuple[dict[str, str], dict[str, str]]:
    """Returns two lookups for common_names_of_inputs:
    - token_lookup: `{match_token: cosh_id}` — for fast exact-token
      intersect. Covers 99% of clean rows after the alias+substring
      canonicalisation pass.
    - catalog_lower: `{full_name_lower: cosh_id}` — for the combo-match
      fallback. CIBRC often lists a combo as bare molecule names
      ("Lambda-cyhalothrin + Lufenuron") that no single Cosh entry
      exact-matches as a token, but the decorated combo entries in
      Cosh ("Lambda-cyhalothrin 5% + Lufenuron 40% WDG") contain
      all the bare parts as word-boundary tokens IN ORDER. The
      match report uses `_combo_match` for exactly this case; the
      importer needs the parallel capability to return the matched
      cosh_id."""
    rows = (await db.execute(
        select(CoshCoreItem).where(
            CoshCoreItem.core_type == COSH_COMMON_NAMES_OF_INPUTS,
            CoshCoreItem.status == "active",
        )
    )).scalars().all()
    token_lookup: dict[str, str] = {}
    catalog_lower: dict[str, str] = {}
    for row in rows:
        tr = row.translations or {}
        name = (tr.get("en") or tr.get("English") or "").strip()
        if not name:
            continue
        for token in _match_tokens(name):
            token_lookup.setdefault(token, row.cosh_id)
        catalog_lower.setdefault(name.lower(), row.cosh_id)
    return token_lookup, catalog_lower


async def _build_crop_lookup(db: AsyncSession) -> dict[str, str]:
    """`{crop_name_lower: cosh_id}` for Cosh crops. Direct lowercase
    lookup — plural tolerance is handled in `_resolve_crop` so the
    lookup stays canonical (Cosh crop names are curated singular)."""
    crops = await list_crops(db)
    return {c["name_en"].strip().lower(): c["cosh_id"] for c in crops}


def _resolve_crop(
    crop_name: Optional[str],
    crop_lookup: dict[str, str],
) -> Optional[str]:
    """Lookup crop_cosh_id, with plural → singular fold for common
    English plurals (CIBRC Fungicide xlsx has "Apples"/"Cherries"/
    "Roses"/"Cluster Beans" where Cosh canonical is singular)."""
    if not crop_name:
        return None
    key = crop_name.strip().lower()
    hit = crop_lookup.get(key)
    if hit:
        return hit
    # ies → y (Cherries → Cherry)
    if key.endswith("ies") and len(key) > 3:
        hit = crop_lookup.get(key[:-3] + "y")
        if hit:
            return hit
    # trailing s (Apples → Apple, Roses → Rose, Cluster Beans → Cluster Bean)
    if key.endswith("s") and len(key) > 1:
        hit = crop_lookup.get(key[:-1])
        if hit:
            return hit
    return None


def _resolve_by_tokens(
    name: Optional[str],
    token_lookup: dict[str, str],
) -> Optional[str]:
    if not name:
        return None
    for token in _match_tokens(name):
        hit = token_lookup.get(token)
        if hit:
            return hit
    return None


def _bare_combo_parts(needle: str) -> list[str]:
    """Strip percentages / dosage decorations from each '+' part of a
    combo name. "Acetamiprid 0.4% + Chlorpyriphos 20% EC" →
    ["acetamiprid", "chlorpyriphos ec"]. Returns [] if `needle` has
    no '+' or fewer than 2 parts after stripping."""
    if "+" not in needle:
        return []
    parts = [p.strip().lower() for p in needle.split("+") if p.strip()]
    if len(parts) < 2:
        return []
    out = []
    for p in parts:
        toks = p.split()
        bare = []
        for t in toks:
            # Drop numeric-only or percentage tokens
            if t.replace(".", "").replace("%", "").isdigit():
                continue
            if t.endswith("%") and t[:-1].replace(".", "").isdigit():
                continue
            bare.append(t)
        joined = " ".join(bare).strip()
        if joined:
            out.append(joined)
    return out if len(out) >= 2 else []


def _resolve_common_name(
    name: Optional[str],
    token_lookup: dict[str, str],
    catalog_lower: dict[str, str],
) -> Optional[str]:
    """Common-name resolution with combo fallback. First tries exact-
    token intersect (fast dict lookup); on miss, if `name` looks like
    a bare combo ("A + B [+ C]"), scans catalog for a decorated entry
    containing every bare chemical as a word-boundary token IN ORDER
    (so "A + B" doesn't false-match an entry listed "B + A"). Returns
    the first matching cosh_id, or None if neither path hits.

    Mirrors the two-step logic in `_cosh_match_report` where Common
    Name is the one column that has `allow_combo=True`."""
    hit = _resolve_by_tokens(name, token_lookup)
    if hit:
        return hit
    if not name:
        return None
    bare_parts = _bare_combo_parts(name)
    if not bare_parts:
        return None
    for key, cosh_id in catalog_lower.items():
        pos = 0
        ok = True
        for bp in bare_parts:
            m = re.search(r"\b" + re.escape(bp) + r"\b", key[pos:])
            if not m:
                ok = False
                break
            pos += m.end()
        if ok:
            return cosh_id
    return None


# ── Normalised xlsx parser ───────────────────────────────────────────

def parse_normalised_label_claim_xlsx(raw: bytes) -> list[dict]:
    """Parse the Normalised CIBRC Label Claim xlsx into row dicts.
    Preserves `_source_row` (1-indexed, header at row 1). Skips
    fully-blank rows.

    Expansions have already been materialised by the normaliser —
    this parser just enumerates the output rows. We compute
    `_expansion_index` per source_row so library rows are
    deterministic across re-ingests.
    """
    wb = load_workbook(io.BytesIO(raw), data_only=True)
    ws = wb["Insecticides"] if "Insecticides" in wb.sheetnames else wb.active
    if ws is None or ws.max_row < 2:
        return []
    headers = [c.value for c in ws[1]]
    out: list[dict] = []
    # Track (source_row → expansion counter) across the sheet
    exp_counter: dict[int, int] = {}
    for row_idx, raw_row in enumerate(
        ws.iter_rows(min_row=2, values_only=True), start=2,
    ):
        row = {headers[i]: v for i, v in enumerate(raw_row) if i < len(headers)}
        if not any(_s(v) for v in row.values()):
            continue
        row["_source_row"] = row_idx
        # The normaliser doesn't stamp the original xlsx row onto
        # expanded rows — each output line is just sequential here.
        # For expansion_index we use the output-row-order index within
        # the sheet (0 for a fresh source_row, increments if the same
        # source_row recurs). That gives us a stable, deterministic key
        # even though the Normalised xlsx has already materialised the
        # expansion.
        row["_expansion_index"] = exp_counter.get(row_idx, 0)
        exp_counter[row_idx] = exp_counter.get(row_idx, 0) + 1
        out.append(row)
    return out


# ── Published-doc lookup + rebuild entry point ───────────────────────

async def _current_published_label_claim_doc(
    db: AsyncSession, doc_type: str,
) -> Optional[UploadedDocument]:
    """The one row that should drive the Label Claim library for this
    chemistry class: the most recent document of `doc_type` with
    published_at set. Returns None if nothing is currently published.
    Label Claim docs have NULL crop_cosh_id (one xlsx covers all crops
    for that chemistry)."""
    return (await db.execute(
        select(UploadedDocument).where(
            UploadedDocument.doc_type == doc_type,
            UploadedDocument.crop_cosh_id.is_(None),
            UploadedDocument.published_at.isnot(None),
        ).order_by(desc(UploadedDocument.published_at)).limit(1)
    )).scalars().first()


async def _rebuild_library_for_label_claim(
    db: AsyncSession, doc_type: str,
) -> int:
    """Wipe + repopulate cibrc_label_claim_practice for the chemistry
    class derived from `doc_type`. Returns rows inserted (0 if nothing
    published, valid "empty library" state). Caller commits."""
    chemistry_class = DOC_TYPE_TO_CHEMISTRY_CLASS.get(doc_type)
    if not chemistry_class:
        # Unknown doc_type — nothing to do, no error. (Defensive; the
        # publish endpoint's dispatch already gates on known types.)
        return 0

    # 1. Wipe existing rows for this chemistry class.
    await db.execute(
        delete(CibrcLabelClaimPractice).where(
            CibrcLabelClaimPractice.chemistry_class == chemistry_class,
        )
    )

    # 2. Find the current published doc for this chemistry class.
    doc = await _current_published_label_claim_doc(db, doc_type)
    if doc is None or not doc.normalised_s3_url:
        return 0

    # 3. Fetch + parse the Normalised xlsx.
    raw = urlopen(doc.normalised_s3_url).read()
    parsed = parse_normalised_label_claim_xlsx(raw)
    if not parsed:
        return 0

    # 4. Build Cosh lookup tables ONCE for the full ingest.
    crop_lookup = await _build_crop_lookup(db)
    bio_name_lookup = await _build_biological_name_lookup(db)
    common_name_lookup, common_name_catalog = await _build_common_name_lookups(db)

    # 5. Materialise library rows.
    now = datetime.now(timezone.utc)
    library_rows: list[CibrcLabelClaimPractice] = []
    for d in parsed:
        crop_raw = _s(d.get(COL_CROP))
        pest_raw = _s(d.get(COL_PEST))
        common_raw = _s(d.get(COL_COMMON_NAME))
        library_rows.append(CibrcLabelClaimPractice(
            source_doc_id=doc.id,
            source_row=d.get("_source_row") or 0,
            expansion_index=d.get("_expansion_index") or 0,
            chemistry_class=chemistry_class,
            crop_cosh_id=_resolve_crop(crop_raw, crop_lookup),
            crop_name_raw=(crop_raw or "")[:100] or None,
            pest_cosh_id=_resolve_by_tokens(pest_raw, bio_name_lookup),
            pest_name_raw=(pest_raw or "")[:255] or None,
            common_name_of_input=(common_raw or "")[:255] or None,
            common_name_cosh_id=_resolve_common_name(
                common_raw, common_name_lookup, common_name_catalog,
            ),
            ai_concentration=_s(d.get(COL_AI_CONC)),
            formulation_type=_s(d.get(COL_FORMULATION)),
            ai_dosage=_dec(d.get(COL_AI_DOSAGE)),
            ai_dosage_unit=_s(d.get(COL_AI_DOSAGE_UNIT)),
            formulation_dosage=_dec(d.get(COL_FORM_DOSAGE)),
            formulation_dosage_unit=_s(d.get(COL_FORM_DOSAGE_UNIT)),
            application_method=_s(d.get(COL_APPLICATION_METHOD)),
            waiting_period_days=_int(d.get(COL_WAITING_PERIOD)),
            volume_per_plant=_dec(d.get(COL_VOLUME_PER_PLANT)),
            volume_per_plant_unit=_s(d.get(COL_VOLUME_PER_PLANT_UNIT)),
            dosage_note=_s(d.get(COL_DOSAGE_NOTE)),
            cosh_match_notes=_s(d.get(NOTES_COL)),
            created_at=now,
        ))

    db.add_all(library_rows)
    return len(library_rows)
