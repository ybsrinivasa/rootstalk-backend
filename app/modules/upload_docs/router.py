"""SA Upload Documents — xlsx reference-doc management.

Phase 1 (2026-12-01) scope — this surface does NOT import into DB.
It stores originals immutably + runs the normaliser pipeline +
produces a report + writes a normalised xlsx to S3. The import step
that creates SpecificProblem / Timeline / Practice rows is Phase 2,
a separate feature downstream.

All endpoints SA-gated.
"""
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, Form
from sqlalchemy import case, select, desc, update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.dependencies import get_current_user
from app.modules.platform.models import User
from app.modules.sync.models import CoshCoreItem
from app.modules.advisory.router import _assert_can_view_client_advisory
from app.modules.upload_docs.models import (
    UploadedDocument,
    SpecificProblemPractice,
    CibrcLabelClaimPractice,
    CHEMISTRY_CLASS_INSECTICIDE,
    KNOWN_DOC_TYPES,
    DOC_TYPE_CROP_HEALTH_ADVISORY,
    DOC_TYPE_LABEL_CLAIM_INSECTICIDE,
    STATUS_UPLOADED,
    STATUS_SUPERSEDED,
)
from app.services.upload_docs.crop_health_normaliser import (
    normalise_crop_health_xlsx,
)
from app.services.upload_docs.library_importer import (
    _rebuild_library_for_crop,
)
from app.services.upload_docs.cibrc_insecticide_normaliser import (
    normalise_cibrc_insecticide_xlsx,
)
from app.services.upload_docs.label_claim_importer import (
    _rebuild_library_for_label_claim,
)
from app.services.upload_docs.label_claim_composer import (
    compose_from_label_claim,
    GROUP_INDEPENDENT, GROUP_OR, GROUP_AND,
    _format_decimal,
)
from app.services.upload_docs.sp_composer import (
    compose_recommendations_from_library,
)

router = APIRouter(tags=["Upload Documents"])


XLSX_CONTENT_TYPES = {
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    # Some browsers (Safari especially) send a short form or octet-stream
    # for .xlsx. Accept both so the SA doesn't have to re-pick the file.
    "application/octet-stream",
    "application/vnd.ms-excel",
    "",
}
MAX_XLSX_SIZE = 10 * 1024 * 1024  # 10 MB — plenty for the Tomato v11 shape (62 KB)


def _require_sa(current_user: User) -> None:
    if not settings.sa_email or current_user.email != settings.sa_email:
        raise HTTPException(
            status_code=403,
            detail={"code": "sa_only", "message": "SA access required."},
        )


import re

_PAREN_CODE_RE = re.compile(r"\(([A-Za-z0-9\- ]{1,10})\)")
# Captures the numeric ratio inside a `PREFIX(X:Y:Z)` style Cosh
# entry — e.g. "N:P:K(19:19:19)" → "19:19:19",
# "N:P:K:Ca:Mg:S(08:24:24:00:04:06)" → "08:24:24:00:04:06".
_NPK_RATIO_RE = re.compile(r"[A-Za-z:]+\(([\d:\.]+)\)")


async def _fetch_cosh_catalog(
    db: AsyncSession, core_type: str, *,
    expand_paren_aliases: bool = False,
    expand_npk_aliases: bool = False,
) -> set[str]:
    """Return the set of English names in a Cosh core_type. Falls back
    to an empty set if the core_type has no active items — the
    normaliser handles that gracefully (every value becomes
    "unmatched" with no suggestions).

    `expand_paren_aliases`: for catalogs where Cosh stores both the
    full name AND a bracketed code (e.g. formulations stores
    "Wettable Powder (WP)"), also add the bracketed code "WP" as an
    accepted alias so the SE's file can carry either the full name
    OR the short code. Without this, short-code entries in the SE's
    file (which is the SE's natural convention) all come back as
    unmatched even though Cosh has them.
    """
    rows = (await db.execute(
        select(CoshCoreItem.translations).where(
            CoshCoreItem.core_type == core_type,
            CoshCoreItem.status == "active",
        )
    )).scalars().all()
    out: set[str] = set()
    for tr in rows:
        if not isinstance(tr, dict):
            continue
        name = tr.get("en") or tr.get("English")
        if name and isinstance(name, str):
            name = name.strip()
            out.add(name)
            if expand_paren_aliases:
                m = _PAREN_CODE_RE.search(name)
                if m:
                    out.add(m.group(1).strip())
            if expand_npk_aliases:
                m = _NPK_RATIO_RE.search(name)
                if m:
                    out.add(m.group(1).strip())
    return out


# ═══════════════════════════════════════════════════════════════════════
# List + history
# ═══════════════════════════════════════════════════════════════════════

@router.get("/admin/upload-docs/crop-health")
async def list_crop_health_docs(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List the LATEST (STATUS_UPLOADED) document per crop_cosh_id
    for doc_type=CROP_HEALTH_ADVISORY. SA Portal "Upload Documents"
    page's main table.
    """
    _require_sa(current_user)
    rows = (await db.execute(
        select(UploadedDocument).where(
            UploadedDocument.doc_type == DOC_TYPE_CROP_HEALTH_ADVISORY,
            UploadedDocument.status == STATUS_UPLOADED,
        ).order_by(UploadedDocument.uploaded_at.desc())
    )).scalars().all()
    return [_doc_out(d) for d in rows]


@router.get("/admin/upload-docs/crop-health/history")
async def list_crop_health_history(
    crop_cosh_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Full version history for one (CROP_HEALTH_ADVISORY, crop)
    bucket — newest first, superseded rows included.
    """
    _require_sa(current_user)
    rows = (await db.execute(
        select(UploadedDocument).where(
            UploadedDocument.doc_type == DOC_TYPE_CROP_HEALTH_ADVISORY,
            UploadedDocument.crop_cosh_id == crop_cosh_id,
        ).order_by(desc(UploadedDocument.version))
    )).scalars().all()
    return [_doc_out(d) for d in rows]


# ═══════════════════════════════════════════════════════════════════════
# Upload + normalise (single-shot)
# ═══════════════════════════════════════════════════════════════════════

@router.post("/admin/upload-docs/crop-health", status_code=201)
async def upload_crop_health_doc(
    crop_cosh_id: str = Form(...),
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Upload a new Crop Health Advisory xlsx for a crop.

    Single shot:
      1. Supersedes the current UPLOADED row for this
         (CROP_HEALTH_ADVISORY, crop) if any.
      2. Stores original to S3 (immutable).
      3. Runs normaliser → produces report + normalised xlsx.
      4. Stores normalised to S3.
      5. Writes UploadedDocument row with everything inline.

    Returns the full new row shape (same as list endpoint).
    """
    _require_sa(current_user)

    # Validate content type + size up front.
    base_ct = (file.content_type or "").split(";", 1)[0].strip()
    if base_ct not in XLSX_CONTENT_TYPES:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "wrong_content_type",
                "message": (
                    f"Expected .xlsx file; got {file.content_type!r}. "
                    "Please upload an Excel workbook."
                ),
            },
        )
    raw = await file.read()
    if len(raw) > MAX_XLSX_SIZE:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "file_too_large",
                "message": f"File exceeds {MAX_XLSX_SIZE // (1024*1024)} MB cap.",
            },
        )

    # Fetch Cosh reference catalogs. core_type strings are plural in
    # the Cosh schema (confirmed on staging 2026-12-01: my first-cut
    # singulars returned 0 rows across all 4 columns, hence 0% match
    # rate). Common Name of Input spans two Cosh catalogs by SE
    # convention: `common_names_of_inputs` for chemical / fertiliser
    # actives (Urea, Flutriafol, Azadirachtin, …) and `itk_data` for
    # ITK recipes (Jeevamruta, Panchagavya, Neem Seed Kernel Extract,
    # …). We union them so a value matches if either catalog accepts.
    # Common Name: chemicals/fertilisers live in common_names_of_inputs;
    # ITK recipes live in itk_data. NPK entries in the former are
    # wrapped (`N:P:K(19:19:19)`) but the SE types just the ratio
    # (`19:19:19`) — expand the ratio as an alias so both forms match.
    cosh_common = (
        await _fetch_cosh_catalog(
            db, "common_names_of_inputs", expand_npk_aliases=True,
        )
    ) | (
        await _fetch_cosh_catalog(db, "itk_data")
    )
    cosh_appl = await _fetch_cosh_catalog(db, "application_methods")
    cosh_unit = await _fetch_cosh_catalog(db, "units_data")
    # Formulations: Cosh stores full names with the pesticide code in
    # parens ("Wettable Powder (WP)"), but the SE file uses just the
    # code ("WP"). Expand both as valid aliases.
    cosh_form = await _fetch_cosh_catalog(
        db, "formulations", expand_paren_aliases=True,
    )

    # Per-L2 CN set for Pass 5.5's L2-linkage check (2026-12-09 user
    # call: `Yellow sticky trap` passed the flat Cosh check but was
    # orphan from INSECT_TRAPS). Loose check per user instruction —
    # L2-link only, no TN-completeness filter (separate check for that).
    from app.services.cosh_options_view import (
        list_common_names_linked_to_l2, strip_combo_concentrations,
    )
    _FILE_L2_TO_COSH_L2 = {
        "Chemical Pesticides":  ("CHEMICAL_PESTICIDES",),
        "Chemical Herbicides":  ("CHEMICAL_HERBICIDES",),
        "Botanical Pesticides": ("BOTANICAL_PESTICIDES",),
        "Microbial Pesticides": ("MICROBIAL_PESTICIDES",),
        "Insect Biocontrol Agents": ("INSECT_BIOCONTROL_AGENTS",),
        "Insect Traps":         ("INSECT_TRAPS",),
        "Other Pesticides":     ("OTHER_PESTICIDES",),
        "Adjuvants":            ("ADJUVANTS",),
        "Manures":              ("MANURES",),
        # "Chemical Fertilizers" in the file doesn't distinguish
        # fertigation vs product sub-L2s; accept if the CN is linked
        # to either.
        "Chemical Fertilizers": (
            "CHEMICAL_FERTILIZER_PRODUCTS",
            "CHEMICAL_FERTILIZER_FERTIGATION_PRODUCTS",
        ),
        "Biofertilizers":       ("BIOFERTILIZERS",),
        "PGR Tonics":           ("PGR_TONICS",),
        "Soil Amendments":      ("SOIL_AMENDMENTS",),
    }
    cosh_cn_by_file_l2: dict[str, set[str]] = {}
    for file_l2, cosh_enums in _FILE_L2_TO_COSH_L2.items():
        merged: set[str] = set()
        for enum in cosh_enums:
            rows = await list_common_names_linked_to_l2(db, enum)
            for r in rows:
                name = r.get("name")
                if not name:
                    continue
                merged.add(name)
                # Cosh combination CNs embed concentrations + formulation
                # (`Acephate 45% + Cypermethrin 5% DF`); add the stripped
                # molecule-only form so bare-CN agri-team files match too.
                stripped = strip_combo_concentrations(name)
                if stripped and stripped != name:
                    merged.add(stripped)
        cosh_cn_by_file_l2[file_l2] = merged

    # Run normaliser.
    try:
        normalised_bytes, report = normalise_crop_health_xlsx(
            raw,
            cosh_common_names=cosh_common,
            cosh_application_methods=cosh_appl,
            cosh_dosage_units=cosh_unit,
            cosh_formulations=cosh_form,
            cosh_common_names_by_file_l2=cosh_cn_by_file_l2,
        )
    except Exception as e:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "normaliser_failed",
                "message": f"Could not read the xlsx: {e}",
            },
        )

    # Upload both files to S3. Build dummy UploadFile wrappers so we
    # can reuse the existing upload_to_s3 helper's content-type +
    # bucket plumbing without duplicating the boto3 code.
    import io
    from app.modules.media.router import upload_to_s3

    # Original.
    orig_wrapper = _BytesUpload(
        raw,
        file.filename or f"crop_health_{crop_cosh_id[:8]}.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    orig_res = await upload_to_s3(
        orig_wrapper, folder="upload-docs/crop-health/original",
        allowed_types={"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
        max_size_bytes=MAX_XLSX_SIZE,
    )

    # Normalised.
    base = (file.filename or "crop_health.xlsx").rsplit(".", 1)[0]
    norm_wrapper = _BytesUpload(
        normalised_bytes,
        f"{base}_normalised.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    norm_res = await upload_to_s3(
        norm_wrapper, folder="upload-docs/crop-health/normalised",
        allowed_types={"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
        max_size_bytes=MAX_XLSX_SIZE,
    )

    # Supersede the current UPLOADED row + compute new version.
    current = (await db.execute(
        select(UploadedDocument).where(
            UploadedDocument.doc_type == DOC_TYPE_CROP_HEALTH_ADVISORY,
            UploadedDocument.crop_cosh_id == crop_cosh_id,
            UploadedDocument.status == STATUS_UPLOADED,
        )
    )).scalars().first()
    if current is not None:
        current.status = STATUS_SUPERSEDED
    # Version = max existing + 1 for this bucket.
    latest_version = (await db.execute(
        select(UploadedDocument.version).where(
            UploadedDocument.doc_type == DOC_TYPE_CROP_HEALTH_ADVISORY,
            UploadedDocument.crop_cosh_id == crop_cosh_id,
        ).order_by(desc(UploadedDocument.version)).limit(1)
    )).scalar_one_or_none()
    next_version = (latest_version or 0) + 1

    row = UploadedDocument(
        doc_type=DOC_TYPE_CROP_HEALTH_ADVISORY,
        crop_cosh_id=crop_cosh_id,
        version=next_version,
        status=STATUS_UPLOADED,
        uploaded_by_user_id=current_user.id,
        uploaded_at=datetime.now(timezone.utc),
        original_filename=file.filename or "unnamed.xlsx",
        original_s3_url=orig_res["url"],
        normalised_s3_url=norm_res["url"],
        report_json=report,
        summary_json=report.get("summary", {}),
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _doc_out(row)


# ═══════════════════════════════════════════════════════════════════════
# Label Claim · Insecticides — upload / list / history (Phase 4 Slice 1,
# 2026-12-06).
#
# Unlike CROP_HEALTH_ADVISORY (one xlsx per crop), CIBRC Label Claim
# docs are one master xlsx spanning every crop. So:
#   - No crop_cosh_id on the upload — it's always NULL on the row
#   - Supersede semantics key on (doc_type, crop_cosh_id=NULL)
#   - List endpoint returns at most one current document
#   - History shows all versions
#
# Uses the same `UploadedDocument` table + `_doc_out` serializer +
# shared publish/unpublish/download endpoints (which are keyed on
# doc_id and work regardless of doc_type).
# ═══════════════════════════════════════════════════════════════════════

@router.get("/admin/upload-docs/label-claim-insecticide")
async def list_label_claim_insecticide_docs(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sa(current_user)
    rows = (await db.execute(
        select(UploadedDocument).where(
            UploadedDocument.doc_type == DOC_TYPE_LABEL_CLAIM_INSECTICIDE,
            UploadedDocument.status == STATUS_UPLOADED,
        ).order_by(UploadedDocument.uploaded_at.desc())
    )).scalars().all()
    return [_doc_out(d) for d in rows]


@router.get("/admin/upload-docs/label-claim-insecticide/history")
async def list_label_claim_insecticide_history(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sa(current_user)
    rows = (await db.execute(
        select(UploadedDocument).where(
            UploadedDocument.doc_type == DOC_TYPE_LABEL_CLAIM_INSECTICIDE,
        ).order_by(desc(UploadedDocument.version))
    )).scalars().all()
    return [_doc_out(d) for d in rows]


@router.post("/admin/upload-docs/label-claim-insecticide", status_code=201)
async def upload_label_claim_insecticide(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Upload a new CIBRC Insecticides Label Claim xlsx.

    Single shot:
      1. Supersedes the current UPLOADED row for
         (LABEL_CLAIM_INSECTICIDE, crop=NULL) if any.
      2. Stores original to S3 (immutable).
      3. Runs CIBRC Insecticide normaliser → report + normalised xlsx.
      4. Stores normalised to S3.
      5. Writes UploadedDocument row with everything inline.
    """
    _require_sa(current_user)

    base_ct = (file.content_type or "").split(";", 1)[0].strip()
    if base_ct not in XLSX_CONTENT_TYPES:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "wrong_content_type",
                "message": (
                    f"Expected .xlsx file; got {file.content_type!r}. "
                    "Please upload an Excel workbook."
                ),
            },
        )
    raw = await file.read()
    if len(raw) > MAX_XLSX_SIZE:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "file_too_large",
                "message": f"File exceeds {MAX_XLSX_SIZE // (1024*1024)} MB cap.",
            },
        )

    # Fetch Cosh reference catalogs for the match report. Crops use
    # the dedicated Cosh view (biological_names-derived); pests use
    # biological_names directly (same core_type that drives SP
    # recommendations).
    from app.services.cosh_crop_view import list_crops
    cosh_crops_list = await list_crops(db)
    cosh_crop_names = {c.get("name_en") for c in cosh_crops_list if c.get("name_en")}

    cosh_pests = await _fetch_cosh_catalog(db, "biological_names")
    cosh_common = (
        await _fetch_cosh_catalog(
            db, "common_names_of_inputs", expand_npk_aliases=True,
        )
    ) | (
        await _fetch_cosh_catalog(db, "itk_data")
    )
    cosh_appl = await _fetch_cosh_catalog(db, "application_methods")
    cosh_unit = await _fetch_cosh_catalog(db, "units_data")
    cosh_form = await _fetch_cosh_catalog(
        db, "formulations", expand_paren_aliases=True,
    )

    # 2026-12-09 — L2-link check parity with Crop Health. CIBRC
    # Insecticides is single-L2 per file (CHEMICAL_PESTICIDES); fetch
    # the L2-linked CN set and pass it through for the orphan warning.
    # Dry-run on current library found 134/232 CNs orphan — mostly
    # combination molecules. Normaliser flags + Cosh data-ops team
    # populates the `commonnames_l2` Connect.
    from app.services.cosh_options_view import (
        list_common_names_linked_to_l2,
        list_formulations_reachable_for_l2,
        strip_combo_concentrations,
    )
    _l2_rows = await list_common_names_linked_to_l2(db, "CHEMICAL_PESTICIDES")
    # Include BOTH the raw Cosh CN AND the stripped molecule-only form
    # so CIBRC's split-column convention (`Acephate + Cypermethrin`)
    # matches Cosh's combo-embedded convention
    # (`Acephate 45% + Cypermethrin 5% DF`). User call 2026-12-10 —
    # 70+ combination false positives collapsed to zero by this pass.
    cosh_common_l2: set[str] = set()
    for r in _l2_rows:
        name = r.get("name")
        if not name:
            continue
        cosh_common_l2.add(name)
        stripped = strip_combo_concentrations(name)
        if stripped and stripped != name:
            cosh_common_l2.add(stripped)
    # 2026-12-10 — formulation reachability under CHEMICAL_PESTICIDES.
    # Also expand the paren-code aliases ("Suspension Concentrate (SC)"
    # → "SC") so SE's short-code forms match.
    _form_rows = await list_formulations_reachable_for_l2(db, "CHEMICAL_PESTICIDES")
    cosh_form_l2: set[str] = set()
    for r in _form_rows:
        name = r.get("name")
        if not name:
            continue
        cosh_form_l2.add(name)
        m = _PAREN_CODE_RE.search(name)
        if m:
            cosh_form_l2.add(m.group(1).strip())

    try:
        normalised_bytes, report = normalise_cibrc_insecticide_xlsx(
            raw,
            cosh_crop_names=cosh_crop_names,
            cosh_pest_names=cosh_pests,
            cosh_common_names=cosh_common,
            cosh_application_methods=cosh_appl,
            cosh_dosage_units=cosh_unit,
            cosh_formulations=cosh_form,
            cosh_common_names_l2_linked=cosh_common_l2,
            cosh_formulations_reachable_for_l2=cosh_form_l2,
        )
    except Exception as e:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "normaliser_failed",
                "message": f"Could not read the xlsx: {e}",
            },
        )

    from app.modules.media.router import upload_to_s3
    orig_wrapper = _BytesUpload(
        raw,
        file.filename or "cibrc_insecticides.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    orig_res = await upload_to_s3(
        orig_wrapper, folder="upload-docs/label-claim-insecticide/original",
        allowed_types={"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
        max_size_bytes=MAX_XLSX_SIZE,
    )
    base = (file.filename or "cibrc_insecticides.xlsx").rsplit(".", 1)[0]
    norm_wrapper = _BytesUpload(
        normalised_bytes,
        f"{base}_normalised.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    norm_res = await upload_to_s3(
        norm_wrapper, folder="upload-docs/label-claim-insecticide/normalised",
        allowed_types={"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
        max_size_bytes=MAX_XLSX_SIZE,
    )

    # Supersede the current UPLOADED row (crop_cosh_id IS NULL).
    current = (await db.execute(
        select(UploadedDocument).where(
            UploadedDocument.doc_type == DOC_TYPE_LABEL_CLAIM_INSECTICIDE,
            UploadedDocument.crop_cosh_id.is_(None),
            UploadedDocument.status == STATUS_UPLOADED,
        )
    )).scalars().first()
    if current is not None:
        current.status = STATUS_SUPERSEDED
    latest_version = (await db.execute(
        select(UploadedDocument.version).where(
            UploadedDocument.doc_type == DOC_TYPE_LABEL_CLAIM_INSECTICIDE,
            UploadedDocument.crop_cosh_id.is_(None),
        ).order_by(desc(UploadedDocument.version)).limit(1)
    )).scalar_one_or_none()
    next_version = (latest_version or 0) + 1

    row = UploadedDocument(
        doc_type=DOC_TYPE_LABEL_CLAIM_INSECTICIDE,
        crop_cosh_id=None,
        version=next_version,
        status=STATUS_UPLOADED,
        uploaded_by_user_id=current_user.id,
        uploaded_at=datetime.now(timezone.utc),
        original_filename=file.filename or "cibrc_insecticides.xlsx",
        original_s3_url=orig_res["url"],
        normalised_s3_url=norm_res["url"],
        report_json=report,
        summary_json=report.get("summary", {}),
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _doc_out(row)


# ═══════════════════════════════════════════════════════════════════════
# Download helpers (304-redirect to S3 URL — public bucket per existing
# convention; callers' auth is still enforced by this route).
# ═══════════════════════════════════════════════════════════════════════

# ═══════════════════════════════════════════════════════════════════════
# Publish / unpublish to Client Portal (Slice 1 of Phase 2, 2026-12-02)
#
# The publish gate is per-document-row, not per-crop. The CP's current
# library for a given (doc_type, crop) bucket is the newest row where
# published_at IS NOT NULL. Re-uploading without re-publishing keeps
# the prior PUBLISHED version serving the CP — so SA has to opt in
# explicitly for each new version (safe default, prevents an
# in-progress edit from accidentally going live).
# ═══════════════════════════════════════════════════════════════════════

@router.post("/admin/upload-docs/{doc_id}/publish-to-cp")
async def publish_to_cp(
    doc_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sa(current_user)
    doc = await db.get(UploadedDocument, doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found.")
    # Only the current (STATUS_UPLOADED) row per bucket should be
    # publishable — a SUPERSEDED row being republished would be
    # confusing (CP ordering by published_at desc would surface it
    # over a newer upload if that newer upload isn't yet published,
    # masking the actual author intent). Blocked.
    if doc.status != STATUS_UPLOADED:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "not_current_version",
                "message": (
                    "Only the latest version of a document can be "
                    "published. This row has been superseded."
                ),
            },
        )
    doc.published_at = datetime.now(timezone.utc)
    doc.published_by_user_id = current_user.id
    # Flush the publish flip so the rebuild's SELECT inside the same
    # session sees this row as the newest published.
    await db.flush()
    await _rebuild_library_for_doc(db, doc)
    await db.commit()
    await db.refresh(doc)
    return _doc_out(doc)


@router.post("/admin/upload-docs/{doc_id}/unpublish-from-cp")
async def unpublish_from_cp(
    doc_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sa(current_user)
    doc = await db.get(UploadedDocument, doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found.")
    doc.published_at = None
    doc.published_by_user_id = None
    # Rebuild — if there's an older published version for this
    # (doc_type, crop_or_chemistry), the library falls back to it;
    # otherwise the library goes empty.
    await db.flush()
    await _rebuild_library_for_doc(db, doc)
    await db.commit()
    await db.refresh(doc)
    return _doc_out(doc)


async def _rebuild_library_for_doc(
    db: AsyncSession, doc: UploadedDocument,
) -> None:
    """Dispatch to the right library rebuilder based on doc_type.
    CROP_HEALTH_ADVISORY → `sa_specific_problem_practice` keyed on crop;
    LABEL_CLAIM_* → `cibrc_label_claim_practice` keyed on chemistry
    class (derived from doc_type)."""
    if doc.doc_type == DOC_TYPE_CROP_HEALTH_ADVISORY:
        await _rebuild_library_for_crop(db, doc.crop_cosh_id)
    elif doc.doc_type == DOC_TYPE_LABEL_CLAIM_INSECTICIDE:
        await _rebuild_library_for_label_claim(db, doc.doc_type)
    # Unknown doc_type is a no-op — publish gate still flips, but
    # no library is populated. Caller sees this as "publish succeeded"
    # which matches v1 behaviour for doc types that pre-date Slice 2.


# Peek into the current CP-visible library for a crop. SA-only
# debug endpoint until the CP read endpoint ships in Slice 3.
@router.get("/admin/upload-docs/library")
async def get_library_for_crop(
    crop_cosh_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sa(current_user)
    rows = (await db.execute(
        select(SpecificProblemPractice)
        .where(SpecificProblemPractice.crop_cosh_id == crop_cosh_id)
        .order_by(
            SpecificProblemPractice.problem_name,
            SpecificProblemPractice.source_row,
        )
    )).scalars().all()
    return {
        "crop_cosh_id": crop_cosh_id,
        "row_count": len(rows),
        "rows": [
            {
                "id": r.id,
                "source_doc_id": r.source_doc_id,
                "source_row": r.source_row,
                "problem_name": r.problem_name,
                "stage": r.stage,
                "timing": r.timing,
                "or_group": r.or_group,
                "and_group": r.and_group,
                "l0": r.l0, "l1": r.l1, "l2": r.l2,
                "common_name_of_input": r.common_name_of_input,
                "ai_concentration": r.ai_concentration,
                "formulation_type": r.formulation_type,
                "dosage_qty": r.dosage_qty,
                "dosage_unit": r.dosage_unit,
                "application_method": r.application_method,
                "general_information": r.general_information,
                "instructions": r.instructions,
                "cosh_match_notes": r.cosh_match_notes,
            }
            for r in rows
        ],
    }


@router.get("/admin/upload-docs/{doc_id}/original")
async def download_original(
    doc_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sa(current_user)
    doc = await db.get(UploadedDocument, doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found.")
    return {"url": doc.original_s3_url, "filename": doc.original_filename}


@router.get("/admin/upload-docs/{doc_id}/normalised")
async def download_normalised(
    doc_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sa(current_user)
    doc = await db.get(UploadedDocument, doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found.")
    if not doc.normalised_s3_url:
        raise HTTPException(
            status_code=404,
            detail="Normalised file not available (normaliser failed).",
        )
    return {"url": doc.normalised_s3_url, "filename": f"{doc.original_filename.rsplit('.', 1)[0]}_normalised.xlsx"}


# ─────────────────────────────────────────────────────────────────────

def _doc_out(d: UploadedDocument) -> dict:
    return {
        "id": d.id,
        "doc_type": d.doc_type,
        "crop_cosh_id": d.crop_cosh_id,
        "version": d.version,
        "status": d.status,
        "uploaded_at": d.uploaded_at,
        "uploaded_by_user_id": d.uploaded_by_user_id,
        "original_filename": d.original_filename,
        "original_s3_url": d.original_s3_url,
        "normalised_s3_url": d.normalised_s3_url,
        "published_at": d.published_at,
        "published_by_user_id": d.published_by_user_id,
        "summary": d.summary_json,
        # NOTE: report_json CAN be large on a verbose upload.
        # Inlined in the list payload for now — if a future upload
        # hits 500 KB+ we'll switch to per-doc fetch.
        "report": d.report_json,
    }


# ─────────────────────────────────────────────────────────────────────
# Shim: wrap raw bytes as the UploadFile shape `upload_to_s3` expects.
# upload_to_s3 reads `.content_type`, `.filename`, and awaits `.read()`.
# ─────────────────────────────────────────────────────────────────────

class _BytesUpload:
    def __init__(self, data: bytes, filename: str, content_type: str):
        self._data = data
        self.filename = filename
        self.content_type = content_type

    async def read(self) -> bytes:
        return self._data


# ═══════════════════════════════════════════════════════════════════════
# Client Portal read endpoints (Phase 2 Slice 3, 2026-12-02)
#
# The CP browses the SA-published library per crop. Auth reuses the
# advisory read gate (_assert_can_view_client_advisory) — same scope
# as CCA/PG/SP viewers: ACTIVE ClientUser(SE|CA) or CM-EDIT. This
# slice is READ-ONLY; selection + compose-to-Package is Phase 3.
# ═══════════════════════════════════════════════════════════════════════

@router.get("/client/{client_id}/advisory-library/crops")
async def cp_list_published_crops(
    client_id: str,
    lang: str = "en",
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Crops that currently have published library content. The list
    is global (not per-client) — same published library serves every
    client — but we scope the endpoint under /client/{cid}/ for auth
    convenience + future per-client filtering (e.g. client's
    subscribed crops).
    """
    await _assert_can_view_client_advisory(db, current_user.id, client_id)
    crop_ids = (await db.execute(
        select(SpecificProblemPractice.crop_cosh_id).distinct()
    )).scalars().all()
    if not crop_ids:
        return []
    from app.services.i18n_cosh import resolve_names_by_cosh_id
    name_by_id = await resolve_names_by_cosh_id(db, crop_ids, lang)
    out = [
        {"cosh_id": cid, "name_en": name_by_id.get(cid) or cid}
        for cid in crop_ids
    ]
    out.sort(key=lambda r: (r["name_en"] or "").lower())
    return out


def _dedup_form_ai(els: dict[str, str]) -> tuple[str, str]:
    """Return (formulation_type, ai_concentration) for the dedup key,
    tolerating two Element shapes:
    - Chemical/fertiliser L2s: discrete FORMULATION + AI_CONCENTRATION
    - Botanical/microbial pesticide L2s: single FORMULATION_AI_CONC
      textbox like "EC · 1" (format `{formulation} · {ai}` per
      sp_composer._make_elements_for_practice)

    Needed because AL library rows always have discrete formulation
    + ai_concentration columns; without this fallback the composed
    Practice's dedup_key sees empty strings for those fields on L2s
    that use the combined textbox, and the picker's row-match misses.
    User-caught 2026-12-07 on Azadirachtin (Botanical Pesticide).
    """
    form = (els.get("FORMULATION") or "").strip()
    ai = (els.get("AI_CONCENTRATION") or "").strip()
    if form and ai:
        return (form, ai)
    combined = (els.get("FORMULATION_AI_CONC") or "").strip()
    if combined:
        parts = [p.strip() for p in combined.split("·") if p.strip()]
        if len(parts) >= 2:
            # Order per composer: formulation first, ai second.
            if not form:
                form = parts[0]
            if not ai:
                ai = parts[1]
        elif len(parts) == 1:
            # Just one component in the textbox — stash it in whichever
            # field is still empty. Rare but tolerated.
            if not form:
                form = parts[0]
            elif not ai:
                ai = parts[0]
    return (form, ai)


# NOTE: /composed-state must register BEFORE the /{crop_cosh_id}
# catch-all below — FastAPI matches by registration order, and the
# catch-all accepts any string as `crop_cosh_id`, swallowing the
# `composed-state` URL otherwise. Bug caught 2026-12-07 after the
# response came back as a stub crop payload instead of composed data.
@router.get("/client/{client_id}/advisory-library/composed-state")
async def cp_composed_state(
    client_id: str,
    crop_cosh_id: str,
    pest_cosh_id: str,
    timeline_band: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Picker continuity endpoint — returns the current composed state
    of the DRAFT SpRecommendation for (client, crop, pest) at the
    chosen timeline_band. Both pickers (Advisory Library + Label Claim)
    call this on mount + after every compose so already-composed rows
    render with an "Added" badge + relation context.

    Response shape:
        {
            sp_rec_id,         # NULL if no SpRec exists yet
            sp_status,         # "DRAFT" | "ACTIVE" | null
            timeline_id,       # NULL if that timeline_band doesn't exist
            composed: [
                {
                    practice_id,
                    source,     # "ADVISORY_LIBRARY" | "LABEL_CLAIM" | null
                    dedup_key: {
                        common_name, ai_concentration,
                        formulation_type, application_method,
                    },
                    relation_id,    # null if standalone
                    relation_type,  # "OR" | "AND" | null
                }
            ]
        }

    Status widening (2026-12-08): returns both DRAFT and ACTIVE if
    either exists. Preference order DRAFT > ACTIVE (SE is actively
    editing a DRAFT if one exists; only fall back to the live advisory
    when there isn't one). The frontend uses sp_status to lock Add
    buttons on an ACTIVE-backed row — editing requires clone-to-draft.
    """
    from app.modules.advisory.models import (
        Element, Practice, Relation, SPRecommendation, Timeline,
    )
    await _assert_can_view_client_advisory(db, current_user.id, client_id)

    # 1. Prefer latest DRAFT; fall back to ACTIVE.
    sp = (await db.execute(
        select(SPRecommendation).where(
            SPRecommendation.client_id == client_id,
            SPRecommendation.crop_cosh_id == crop_cosh_id,
            SPRecommendation.specific_problem_cosh_id == pest_cosh_id,
            SPRecommendation.status.in_(["DRAFT", "ACTIVE"]),
        ).order_by(
            # DRAFT sorts before ACTIVE; most recent of each wins.
            (SPRecommendation.status == "DRAFT").desc(),
            SPRecommendation.created_at.desc(),
        ).limit(1)
    )).scalars().first()
    if sp is None:
        return {
            "sp_rec_id": None, "sp_status": None,
            "timeline_id": None, "composed": [],
        }

    # 2. Find the Timeline for the chosen band.
    tl = (await db.execute(
        select(Timeline).where(
            Timeline.sp_recommendation_id == sp.id,
            Timeline.name == timeline_band,
        ).limit(1)
    )).scalars().first()
    if tl is None:
        return {
            "sp_rec_id": sp.id, "sp_status": sp.status,
            "timeline_id": None, "composed": [],
        }

    # 3. All Practices in that Timeline + their Elements + Relations.
    practices = (await db.execute(
        select(Practice).where(Practice.timeline_id == tl.id)
    )).scalars().all()
    if not practices:
        return {
            "sp_rec_id": sp.id, "sp_status": sp.status,
            "timeline_id": tl.id, "composed": [],
        }
    practice_ids = [p.id for p in practices]
    elements = (await db.execute(
        select(Element).where(Element.practice_id.in_(practice_ids))
    )).scalars().all()
    els_by_practice: dict[str, dict[str, str]] = {}
    for el in elements:
        bucket = els_by_practice.setdefault(el.practice_id, {})
        if el.element_type not in bucket:
            bucket[el.element_type] = el.value or ""

    # Relation lookup for type resolution.
    relation_ids = {p.relation_id for p in practices if p.relation_id}
    rel_by_id: dict[str, Relation] = {}
    if relation_ids:
        rel_by_id = {
            r.id: r for r in (await db.execute(
                select(Relation).where(Relation.id.in_(relation_ids))
            )).scalars().all()
        }

    composed = []
    for p in practices:
        els = els_by_practice.get(p.id, {})
        rel_type = None
        if p.relation_id:
            rel = rel_by_id.get(p.relation_id)
            if rel is not None:
                rel_type = (
                    rel.relation_type.value
                    if hasattr(rel.relation_type, "value")
                    else str(rel.relation_type)
                )
        form, ai = _dedup_form_ai(els)
        # See composed-state-by-crop below for the rationale on
        # `common_name` falling back to ITK_NAME/TITLE and `description`
        # carrying INSTRUCTIONS text (2026-12-09 fix).
        composed.append({
            "practice_id": p.id,
            "source": p.source,
            "dedup_key": {
                "common_name": (
                    els.get("COMMON_NAME") or els.get("ITK_NAME") or ""
                ),
                "ai_concentration": ai,
                "formulation_type": form,
                "application_method": els.get("APPLICATION_METHOD") or "",
                "description": els.get("INSTRUCTIONS") or "",
            },
            "relation_id": p.relation_id,
            "relation_type": rel_type,
        })
    return {
        "sp_rec_id": sp.id, "sp_status": sp.status,
        "timeline_id": tl.id, "composed": composed,
    }


@router.get("/client/{client_id}/advisory-library/composed-state-by-crop")
async def cp_composed_state_by_crop(
    client_id: str,
    crop_cosh_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Bulk composed-state for ALL (pest, timeline) tuples under a
    crop. Drives the Advisory Library picker's "Added" marking —
    it needs to check every row in a Problem/Timing tree against
    the current DRAFT, not just one (pest, timeline) combo like the
    Label Claim picker does.

    Also used indirectly by any future picker that wants a crop-wide
    continuity signal.

    Response shape:
        {
            composed: [{
                problem_name,        # resolved from SpRec.specific_problem
                                     # _cosh_id → biological_names.en with
                                     # the "{Crop} - " prefix stripped,
                                     # so it matches AL library's
                                     # `problem_name` string directly
                problem_cosh_id,     # also surfaced for LC consumers
                timeline_band,       # Timeline.name (e.g. "0 to 5 days")
                practice_id,
                source,              # ADVISORY_LIBRARY | LABEL_CLAIM | null
                dedup_key: {common_name, ai_concentration,
                            formulation_type, application_method},
                relation_id, relation_type,
            }]
        }
    """
    from app.modules.advisory.models import (
        Element, Practice, Relation, SPRecommendation, Timeline,
    )
    await _assert_can_view_client_advisory(db, current_user.id, client_id)

    sps = (await db.execute(
        select(SPRecommendation).where(
            SPRecommendation.client_id == client_id,
            SPRecommendation.crop_cosh_id == crop_cosh_id,
            SPRecommendation.status.in_(["DRAFT", "ACTIVE"]),
        )
    )).scalars().all()
    if not sps:
        return {"composed": []}

    # Group sps by (specific_problem_cosh_id). Preference order:
    # DRAFT > ACTIVE; within a status band, most recent wins. If both
    # DRAFT + ACTIVE exist for a pest, DRAFT wins (SE is actively
    # editing a copy; the ACTIVE is the published baseline). Status
    # widened 2026-12-08 so "Added" badges survive past publish.
    def _rank(sp: SPRecommendation) -> tuple:
        return (
            0 if sp.status == "DRAFT" else 1,
            -(sp.created_at.timestamp() if sp.created_at else 0),
        )
    sp_by_pest: dict[str, SPRecommendation] = {}
    for sp in sps:
        prev = sp_by_pest.get(sp.specific_problem_cosh_id)
        if prev is None or _rank(sp) < _rank(prev):
            sp_by_pest[sp.specific_problem_cosh_id] = sp

    sp_ids = [sp.id for sp in sp_by_pest.values()]
    pest_cosh_ids = list(sp_by_pest.keys())

    # Resolve pest_cosh_ids to names, then strip "{Crop} - " prefix
    # to align with AL library's `problem_name` shape.
    from app.services.i18n_cosh import resolve_names_by_cosh_id
    crop_name_map = await resolve_names_by_cosh_id(db, [crop_cosh_id], "en")
    crop_name = (crop_name_map.get(crop_cosh_id) or "").strip()
    crop_prefix = f"{crop_name} - "
    pest_name_map = await resolve_names_by_cosh_id(db, pest_cosh_ids, "en")
    # Fan out one composed entry per label the library might carry:
    #   (a) slash alternates — `Root Grub/White Grub` → both.
    #   (b) reverse aliases — any raw name that pest_aliases maps to
    #       this Cosh canonical (e.g. library row says `Mosaic Virus`
    #       but the SpRec was composed against `Mosaic Disease`).
    # Symmetric to the slash + alias tolerance in
    # sp_composer._resolve_problem_cosh_id (2026-12-09).
    from app.services.upload_docs.pest_aliases import (
        PEST_ALIASES as _PA, PEST_ALIASES_GLOBAL as _PAG,
    )
    crop_key = crop_name.strip().lower()
    _reverse_aliases: dict[str, list[str]] = {}
    for (ck, raw_lower), canonical in _PA.items():
        if ck == crop_key:
            _reverse_aliases.setdefault(
                canonical.strip().lower(), []
            ).append(raw_lower)
    for raw_lower, canonical in _PAG.items():
        _reverse_aliases.setdefault(
            canonical.strip().lower(), []
        ).append(raw_lower)

    problem_names_by_pest: dict[str, list[str]] = {}
    for pid, full in pest_name_map.items():
        full = (full or "").strip()
        bare = full[len(crop_prefix):] if full.startswith(crop_prefix) else full
        alts: list[str] = [p.strip() for p in bare.split("/") if p.strip()] or [bare]
        expanded: list[str] = list(alts)
        for a in alts:
            for raw in _reverse_aliases.get(a.strip().lower(), []):
                if raw not in expanded:
                    expanded.append(raw)
        problem_names_by_pest[pid] = expanded

    # All Timelines + Practices + Elements + Relations for these SpRecs
    # in bulk.
    timelines = (await db.execute(
        select(Timeline).where(Timeline.sp_recommendation_id.in_(sp_ids))
    )).scalars().all()
    if not timelines:
        return {"composed": []}
    tl_by_id = {t.id: t for t in timelines}
    tl_ids = [t.id for t in timelines]

    practices = (await db.execute(
        select(Practice).where(Practice.timeline_id.in_(tl_ids))
    )).scalars().all()
    if not practices:
        return {"composed": []}
    practice_ids = [p.id for p in practices]

    elements = (await db.execute(
        select(Element).where(Element.practice_id.in_(practice_ids))
    )).scalars().all()
    els_by_practice: dict[str, dict[str, str]] = {}
    for el in elements:
        bucket = els_by_practice.setdefault(el.practice_id, {})
        if el.element_type not in bucket:
            bucket[el.element_type] = el.value or ""

    relation_ids = {p.relation_id for p in practices if p.relation_id}
    rel_by_id: dict[str, Relation] = {}
    if relation_ids:
        rel_by_id = {
            r.id: r for r in (await db.execute(
                select(Relation).where(Relation.id.in_(relation_ids))
            )).scalars().all()
        }

    sp_by_id = {sp.id: sp for sp in sp_by_pest.values()}
    composed = []
    for p in practices:
        tl = tl_by_id.get(p.timeline_id)
        if tl is None:
            continue
        sp = sp_by_id.get(tl.sp_recommendation_id)
        if sp is None:
            continue
        els = els_by_practice.get(p.id, {})
        rel_type = None
        if p.relation_id:
            rel = rel_by_id.get(p.relation_id)
            if rel is not None:
                rel_type = (
                    rel.relation_type.value
                    if hasattr(rel.relation_type, "value")
                    else str(rel.relation_type)
                )
        form, ai = _dedup_form_ai(els)
        problem_names = problem_names_by_pest.get(
            sp.specific_problem_cosh_id, [""]
        )
        # dedup_key needs to carry enough content to discriminate:
        #   * input practices (unique by COMMON_NAME + AI + FORM + METHOD)
        #   * ITKS practices  (COMMON_NAME field is empty server-side —
        #                      use ITK_NAME; also carries description)
        #   * GENERAL_INFORMATION practices (no product fields at all —
        #                      rely entirely on INSTRUCTIONS text)
        # Without the `description` discriminator, three GI practices on
        # the same (problem, timing) all collapse to `||||` and compose
        # of one marks all three (user hit 2026-12-09, Mealy Bug).
        # NOTE: don't fall back to TITLE here — TITLE is a derived
        # snippet of general_information (first 60 chars), while the
        # library-row equivalent is `common_name_of_input` which is
        # EMPTY for GI practices. For GI the discriminator is the
        # description field alone.
        name_discriminator = (
            els.get("COMMON_NAME") or els.get("ITK_NAME") or ""
        )
        description = els.get("INSTRUCTIONS") or ""
        for problem_name in problem_names:
            composed.append({
                "problem_name": problem_name,
                "problem_cosh_id": sp.specific_problem_cosh_id,
                "sp_rec_id": sp.id,
                "sp_status": sp.status,
                "timeline_band": tl.name,
                "practice_id": p.id,
                "source": p.source,
                "dedup_key": {
                    "common_name": name_discriminator,
                    "ai_concentration": ai,
                    "formulation_type": form,
                    "application_method": els.get("APPLICATION_METHOD") or "",
                    "description": description,
                },
                "relation_id": p.relation_id,
                "relation_type": rel_type,
            })
    return {"composed": composed}


@router.get("/client/{client_id}/advisory-library/{crop_cosh_id}")
async def cp_get_library_for_crop(
    client_id: str,
    crop_cosh_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Grouped library content for one crop. Returns the hierarchy
    the CP browser renders:

        { crop: {cosh_id, name_en},
          problems: [{
            name,
            timings: [{
              timing,  # "0 to 5 days", etc.
              practices: [{...the row...}]
            }]
          }]
        }

    2026-12-04: stage axis dropped per user call ("the moment the SE
    sees multiple stages, he might panic"). Practices are deduped
    across stages within each (problem, timing) bucket using the
    same signature the composer uses. First-seen wins — SQL sorts
    by stage life-cycle order (SEEDLING → VEGETATIVE → REPRODUCTIVE
    via the _stage_rank CASE), so the earliest-stage row is kept as
    the representative. Returns empty `problems` list if the crop
    isn't published.
    """
    await _assert_can_view_client_advisory(db, current_user.id, client_id)

    # Order rows by stage LIFE-CYCLE (not alphabetic) so first-seen
    # dedup keeps the earliest-stage representative.
    _stage_rank = case(
        (SpecificProblemPractice.stage == "SEEDLING", 0),
        (SpecificProblemPractice.stage == "VEGETATIVE", 1),
        (SpecificProblemPractice.stage == "REPRODUCTIVE", 2),
        else_=99,
    )
    rows = (await db.execute(
        select(SpecificProblemPractice)
        .where(SpecificProblemPractice.crop_cosh_id == crop_cosh_id)
        .order_by(
            SpecificProblemPractice.problem_name,
            SpecificProblemPractice.timing,
            _stage_rank,
            SpecificProblemPractice.source_row,
        )
    )).scalars().all()

    # Resolve crop name.
    from app.services.i18n_cosh import resolve_names_by_cosh_id
    name_by_id = await resolve_names_by_cosh_id(db, [crop_cosh_id], "en")

    # Dedup signature — must mirror sp_composer._dedup_sig so the
    # browse view matches the composed SpRecommendation 1:1.
    def _sig(r: SpecificProblemPractice) -> tuple:
        return (
            (r.l2 or "").strip().lower(),
            (r.common_name_of_input or "").strip().lower(),
            (r.dosage_qty or "").strip(),
            (r.dosage_unit or "").strip().lower(),
            (r.l0 or "").strip(),
            (r.general_information or "").strip().lower(),
        )

    # Problem → Timing → list of deduped practice dicts.
    problems: dict = {}
    for r in rows:
        p = problems.setdefault(r.problem_name, {
            "name": r.problem_name, "timings": {}, "_seen_sigs": {},
        })
        timing_key = r.timing or "(no timing)"
        t = p["timings"].setdefault(timing_key, {"timing": timing_key, "practices": []})
        # First-seen wins on dedup — identical practice from a later
        # stage is skipped.
        sig_key = (timing_key, _sig(r))
        if sig_key in p["_seen_sigs"]:
            continue
        p["_seen_sigs"][sig_key] = True
        t["practices"].append(_practice_out(r))

    def _timing_sort_key(timing_name: str) -> tuple:
        import re as _re
        m = _re.match(r"\s*(\d+)", timing_name)
        return (int(m.group(1)) if m else 10**6, timing_name)

    def _flatten():
        out = []
        for p in problems.values():
            timings_sorted = sorted(
                p["timings"].values(),
                key=lambda t: _timing_sort_key(t["timing"]),
            )
            out.append({"name": p["name"], "timings": timings_sorted})
        return out

    return {
        "crop": {
            "cosh_id": crop_cosh_id,
            "name_en": name_by_id.get(crop_cosh_id) or crop_cosh_id,
        },
        "problems": _flatten(),
    }


from pydantic import BaseModel


class _ComposeTiming(BaseModel):
    timing: str
    practice_ids: list[str]


class _ComposeStage(BaseModel):
    stage: str
    timings: list[_ComposeTiming]


class _ComposeProblem(BaseModel):
    problem_name: str
    stages: list[_ComposeStage]


class _ComposePayload(BaseModel):
    crop_cosh_id: str
    problems: list[_ComposeProblem]


class _LabelClaimComposePayload(BaseModel):
    crop_cosh_id: str
    pest_cosh_id: str
    timeline_band: str
    # group_type is ignored by the frontend as of 2026-12-11 (OR/AND
    # quick-compose buttons retired; SE builds Relations post-compose
    # via the SpRec's own Relations modal, same pattern CCA uses).
    # Kept here for backward compatibility with any stale client.
    # Defaults to INDEPENDENT and treats OR/AND as INDEPENDENT
    # internally; the Relations-modal path is strictly more capable.
    group_type: str = "INDEPENDENT"
    library_ids: list[str]


class _LabelClaimToTimelineComposePayload(BaseModel):
    """LC → CCA Timeline (2026-12-11). Destination Timeline is given
    via the URL path; payload just carries the picked LC library ids.
    No group_type — CCA Timeline practices are always composed as
    standalone; SE builds Relations after via the Timeline's own
    `+ Add Relation` modal (which supports chained/complex expressions
    beyond OR/AND)."""
    library_ids: list[str]


@router.post("/client/{client_id}/advisory-library/compose", status_code=201)
async def cp_compose_from_library(
    client_id: str,
    payload: _ComposePayload,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Write selected library practices into DRAFT SpRecommendations.

    One SpRecommendation per problem that resolves against Cosh
    `biological_names`. Problems that don't resolve are returned in
    `unresolved_problems` so the UI can surface them — the write for
    other problems still succeeds (partial success, not all-or-nothing,
    because unresolved problems may be fixed by a Cosh update later
    without the user needing to redo the whole selection).
    """
    # Edit-scope gate — same roles that can author SP today.
    from app.modules.advisory.router import _assert_can_edit_client_advisory
    await _assert_can_edit_client_advisory(db, current_user.id, client_id)

    # Resolve the crop name once for the problem-name lookup.
    from app.services.i18n_cosh import resolve_names_by_cosh_id
    name_by_id = await resolve_names_by_cosh_id(db, [payload.crop_cosh_id], "en")
    crop_name_en = name_by_id.get(payload.crop_cosh_id)
    if not crop_name_en:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "crop_not_found",
                "message": "Could not resolve the crop's English name from Cosh.",
            },
        )

    result = await compose_recommendations_from_library(
        db,
        client_id=client_id,
        crop_cosh_id=payload.crop_cosh_id,
        crop_name_en=crop_name_en,
        problems=[p.model_dump() for p in payload.problems],
    )
    await db.commit()
    return result


@router.post(
    "/client/{client_id}/advisory-library/label-claim/compose",
    status_code=201,
)
async def cp_compose_label_claim(
    client_id: str,
    payload: _LabelClaimComposePayload,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Compose picked CIBRC Label Claim rows into a DRAFT
    SpRecommendation keyed on (client, crop, pest). Idempotent
    find-or-create on the SpRec + Timeline; dedup check on picks
    (same molecule+ai+formulation+method at the same timing is a
    duplicate, soft-warn via response's `duplicates` array).

    Payload:
        {
            crop_cosh_id, pest_cosh_id, timeline_band, group_type,
            library_ids: [...]
        }
    Response: {sp_rec_id, timeline_id, composed: [], duplicates: [],
               relation_type}
    """
    from app.modules.advisory.router import _assert_can_edit_client_advisory
    await _assert_can_edit_client_advisory(db, current_user.id, client_id)
    # OR/AND quick-compose semantics retired 2026-12-11 (user call —
    # SpRec Relations modal is strictly more capable + unifies the
    # grouping mental model across CCA/CHA/QA). Legacy OR/AND payloads
    # are silently promoted to INDEPENDENT; SE wires grouping after
    # via the SpRec's `+ Add Relation` modal.
    group_type = payload.group_type if payload.group_type == GROUP_INDEPENDENT else GROUP_INDEPENDENT
    if not payload.library_ids:
        raise HTTPException(
            status_code=422,
            detail={"code": "no_picks", "message": "At least one library_id is required."},
        )

    result = await compose_from_label_claim(
        db,
        client_id=client_id,
        crop_cosh_id=payload.crop_cosh_id,
        pest_cosh_id=payload.pest_cosh_id,
        timeline_band=payload.timeline_band,
        group_type=group_type,
        library_ids=payload.library_ids,
    )
    await db.commit()
    return result


# ── LC → Timeline composer (2026-12-11) ──────────────────────────────
#
# Parent-agnostic core composer + one thin endpoint per Timeline parent
# surface (CCA Package / CHA SpRec / CHA PGRec / QA Standard Response).
# The composer itself reads only `timeline_id` because Timeline is a
# single table keyed to its parent via one of 4 nullable FK columns
# (package_id / sp_recommendation_id / pg_recommendation_id /
# standard_response_id — exactly one set per row per advisory/models.py
# docstring). Each endpoint validates its parent's ownership then
# delegates. Extracted from the original CCA endpoint 2026-12-11.

# Chemistry class → L2 enum mapping (module-level per the 2026-12-11
# LC → CCA memo rule).
_CHEMISTRY_TO_L2 = {
    "INSECTICIDE": "CHEMICAL_PESTICIDES",
    "FUNGICIDE": "CHEMICAL_PESTICIDES",
    "HERBICIDE": "CHEMICAL_HERBICIDES",
    "ACARICIDE": "CHEMICAL_PESTICIDES",
}


async def _compose_label_claim_to_timeline_core(
    db: AsyncSession, *, timeline_id: str, library_ids: list[str],
) -> dict:
    """Parent-agnostic LC → Timeline composer. Caller validates
    parent ownership + Timeline-belongs-to-parent before calling.
    """
    from app.modules.advisory.models import (
        Element as _Element,
        Practice as _Practice,
    )
    from collections import defaultdict
    from sqlalchemy import func as _func

    lib_rows = (await db.execute(
        select(CibrcLabelClaimPractice).where(
            CibrcLabelClaimPractice.id.in_(library_ids),
        )
    )).scalars().all()
    lib_by_id = {r.id: r for r in lib_rows}

    existing_prs = (await db.execute(
        select(_Practice).where(_Practice.timeline_id == timeline_id)
    )).scalars().all()
    existing_pr_ids = [p.id for p in existing_prs]
    existing_els = (await db.execute(
        select(_Element).where(_Element.practice_id.in_(existing_pr_ids))
    )).scalars().all() if existing_pr_ids else []
    by_prac: dict[str, dict[str, str]] = defaultdict(dict)
    for e in existing_els:
        bucket = by_prac[e.practice_id]
        if e.element_type not in bucket:
            bucket[e.element_type] = e.value or ""

    def _dedup_key_from_existing(p) -> tuple:
        pe = by_prac.get(p.id, {})
        return (
            (p.l0_type or "").strip().lower(),
            (pe.get("COMMON_NAME") or "").strip().lower(),
            (pe.get("DOSAGE") or "").strip(),
            (pe.get("DOSAGE_UNIT") or "").strip().lower(),
        )
    existing_keys: dict[tuple, str] = {}
    for p in existing_prs:
        k = _dedup_key_from_existing(p)
        if k not in existing_keys:
            existing_keys[k] = p.id

    def _dedup_key_from_lib(lib: CibrcLabelClaimPractice) -> tuple:
        return (
            "input",
            (lib.common_name_of_input or "").strip().lower(),
            _format_decimal(lib.formulation_dosage) or "",
            (lib.formulation_dosage_unit or "").strip().lower(),
        )

    next_order = (await db.execute(
        select(_func.coalesce(_func.max(_Practice.display_order), 0))
        .where(_Practice.timeline_id == timeline_id)
    )).scalar() or 0

    composed: list[dict] = []
    duplicates: list[dict] = []

    for lib_id in library_ids:
        lib = lib_by_id.get(lib_id)
        if lib is None:
            continue
        key = _dedup_key_from_lib(lib)
        if key in existing_keys:
            duplicates.append({
                "library_id": lib_id,
                "common_name": lib.common_name_of_input,
                "existing_practice_id": existing_keys[key],
            })
            continue
        next_order += 1
        l2_type = _CHEMISTRY_TO_L2.get(
            lib.chemistry_class, "CHEMICAL_PESTICIDES",
        )
        practice = _Practice(
            timeline_id=timeline_id,
            l0_type="INPUT",
            l1_type="PESTICIDE",
            l2_type=l2_type,
            display_order=next_order,
            source="LABEL_CLAIM",
        )
        db.add(practice)
        await db.flush()

        order = 0

        def _add_el(et: str, value, cosh_ref=None, unit_cosh_id=None):
            nonlocal order
            if value is None or (isinstance(value, str) and not value.strip()):
                if not cosh_ref:
                    return
            db.add(_Element(
                practice_id=practice.id,
                element_type=et,
                value=str(value) if value is not None else None,
                cosh_ref=cosh_ref,
                unit_cosh_id=unit_cosh_id,
                display_order=order,
            ))
            order += 1

        if lib.common_name_of_input or lib.common_name_cosh_id:
            _add_el("COMMON_NAME", lib.common_name_of_input, cosh_ref=lib.common_name_cosh_id)
        if lib.ai_concentration:
            _add_el("AI_CONCENTRATION", lib.ai_concentration)
        if lib.formulation_type:
            _add_el("FORMULATION", lib.formulation_type)
        if lib.formulation_dosage is not None:
            _add_el("DOSAGE", _format_decimal(lib.formulation_dosage))
        if lib.formulation_dosage_unit:
            _add_el("DOSAGE_UNIT", lib.formulation_dosage_unit)
        if lib.application_method:
            _add_el("APPLICATION_METHOD", lib.application_method)
        if lib.waiting_period_days is not None:
            _add_el("WAITING_PERIOD", str(lib.waiting_period_days))
        if lib.volume_per_plant is not None:
            _add_el("VOLUME_PER_PLANT", _format_decimal(lib.volume_per_plant))
        if lib.volume_per_plant_unit:
            _add_el("VOLUME_UNIT", lib.volume_per_plant_unit)

        composed.append({
            "library_id": lib_id,
            "practice_id": practice.id,
            "common_name": lib.common_name_of_input,
        })
        existing_keys[key] = practice.id

    await db.commit()
    return {
        "timeline_id": timeline_id,
        "composed": composed,
        "duplicates": duplicates,
    }


@router.post(
    "/client/{client_id}/packages/{package_id}/timelines/{timeline_id}/label-claim/compose",
    status_code=201,
)
async def cp_compose_label_claim_to_timeline(
    client_id: str, package_id: str, timeline_id: str,
    payload: _LabelClaimToTimelineComposePayload,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """CCA Package Timeline variant. See
    _compose_label_claim_to_timeline_core for the shared composer logic."""
    from app.modules.advisory.router import _assert_can_edit_client_advisory
    from app.modules.advisory.models import (
        Package as _Package, Timeline as _Timeline,
    )
    await _assert_can_edit_client_advisory(db, current_user.id, client_id)
    if not payload.library_ids:
        raise HTTPException(
            status_code=422,
            detail={"code": "no_picks", "message": "At least one library_id is required."},
        )

    tl = (await db.execute(
        select(_Timeline).join(_Package, _Package.id == _Timeline.package_id).where(
            _Timeline.id == timeline_id,
            _Timeline.package_id == package_id,
            _Package.client_id == client_id,
        )
    )).scalar_one_or_none()
    if tl is None:
        raise HTTPException(
            status_code=404,
            detail="Timeline not found or doesn't belong to this client's package.",
        )
    return await _compose_label_claim_to_timeline_core(
        db, timeline_id=timeline_id, library_ids=payload.library_ids,
    )


# ── 2026-12-11 — CHA SP / CHA PG / QA SR parent-surface variants ─────

@router.post(
    "/client/{client_id}/sp-recommendations/{sp_id}/timelines/{timeline_id}/label-claim/compose",
    status_code=201,
)
async def cp_compose_label_claim_to_sp_timeline(
    client_id: str, sp_id: str, timeline_id: str,
    payload: _LabelClaimToTimelineComposePayload,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """CHA Specific-Problem SpRec Timeline variant."""
    from app.modules.advisory.router import _assert_can_edit_client_advisory
    from app.modules.advisory.models import (
        SPRecommendation as _SPRec, Timeline as _Timeline,
    )
    await _assert_can_edit_client_advisory(db, current_user.id, client_id)
    if not payload.library_ids:
        raise HTTPException(
            status_code=422,
            detail={"code": "no_picks", "message": "At least one library_id is required."},
        )
    tl = (await db.execute(
        select(_Timeline).join(
            _SPRec, _SPRec.id == _Timeline.sp_recommendation_id,
        ).where(
            _Timeline.id == timeline_id,
            _Timeline.sp_recommendation_id == sp_id,
            _SPRec.client_id == client_id,
        )
    )).scalar_one_or_none()
    if tl is None:
        raise HTTPException(
            status_code=404,
            detail="Timeline not found or doesn't belong to this client's SpRec.",
        )
    return await _compose_label_claim_to_timeline_core(
        db, timeline_id=timeline_id, library_ids=payload.library_ids,
    )


@router.post(
    "/client/{client_id}/pg-recommendations/{pg_id}/timelines/{timeline_id}/label-claim/compose",
    status_code=201,
)
async def cp_compose_label_claim_to_pg_timeline(
    client_id: str, pg_id: str, timeline_id: str,
    payload: _LabelClaimToTimelineComposePayload,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """CHA Problem-Group PGRec Timeline variant."""
    from app.modules.advisory.router import _assert_can_edit_client_advisory
    from app.modules.advisory.models import (
        PGRecommendation as _PGRec, Timeline as _Timeline,
    )
    await _assert_can_edit_client_advisory(db, current_user.id, client_id)
    if not payload.library_ids:
        raise HTTPException(
            status_code=422,
            detail={"code": "no_picks", "message": "At least one library_id is required."},
        )
    tl = (await db.execute(
        select(_Timeline).join(
            _PGRec, _PGRec.id == _Timeline.pg_recommendation_id,
        ).where(
            _Timeline.id == timeline_id,
            _Timeline.pg_recommendation_id == pg_id,
            _PGRec.client_id == client_id,
        )
    )).scalar_one_or_none()
    if tl is None:
        raise HTTPException(
            status_code=404,
            detail="Timeline not found or doesn't belong to this client's PGRec.",
        )
    return await _compose_label_claim_to_timeline_core(
        db, timeline_id=timeline_id, library_ids=payload.library_ids,
    )


@router.post(
    "/client/{client_id}/standard-responses/{sr_id}/timelines/{timeline_id}/label-claim/compose",
    status_code=201,
)
async def cp_compose_label_claim_to_sr_timeline(
    client_id: str, sr_id: str, timeline_id: str,
    payload: _LabelClaimToTimelineComposePayload,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """QA Standard Response Timeline variant."""
    from app.modules.advisory.router import _assert_can_edit_client_advisory
    from app.modules.advisory.models import Timeline as _Timeline
    from app.modules.farmpundit.models import StandardResponse as _SR
    await _assert_can_edit_client_advisory(db, current_user.id, client_id)
    if not payload.library_ids:
        raise HTTPException(
            status_code=422,
            detail={"code": "no_picks", "message": "At least one library_id is required."},
        )
    tl = (await db.execute(
        select(_Timeline).join(
            _SR, _SR.id == _Timeline.standard_response_id,
        ).where(
            _Timeline.id == timeline_id,
            _Timeline.standard_response_id == sr_id,
            _SR.client_id == client_id,
        )
    )).scalar_one_or_none()
    if tl is None:
        raise HTTPException(
            status_code=404,
            detail="Timeline not found or doesn't belong to this client's Standard Response.",
        )
    return await _compose_label_claim_to_timeline_core(
        db, timeline_id=timeline_id, library_ids=payload.library_ids,
    )


def _practice_out(r: SpecificProblemPractice) -> dict:
    return {
        "id": r.id,
        "source_row": r.source_row,
        "or_group": r.or_group,
        "and_group": r.and_group,
        "l0": r.l0, "l1": r.l1, "l2": r.l2,
        "common_name_of_input": r.common_name_of_input,
        "ai_concentration": r.ai_concentration,
        "formulation_type": r.formulation_type,
        "dosage_qty": r.dosage_qty,
        "dosage_unit": r.dosage_unit,
        "application_method": r.application_method,
        "general_information": r.general_information,
        "instructions": r.instructions,
        "cosh_match_notes": r.cosh_match_notes,
    }


# ═══════════════════════════════════════════════════════════════════════
# Phase 4 Slice 3 — CP read endpoints for CIBRC Label Claim library.
#
# Three endpoints, all scoped under /client/{client_id}/ for auth:
#   - /label-claim/chemistry-classes  → list chemistry tabs with published
#     content (for sub-tabs; MVP returns just INSECTICIDE)
#   - /label-claim/by-pest            → Pest-level view (primary)
#   - /label-claim/by-crop            → Crop-level view (fallback when SE
#     has a molecule in mind that's approved for a different pest)
# ═══════════════════════════════════════════════════════════════════════

def _label_claim_row_out(r: CibrcLabelClaimPractice) -> dict:
    """Shape sent to CP picker. Preserves cosh_id fields so CP can do
    de-dup client-side if useful + the resolve-and-compose round-trip
    doesn't need to re-fetch. `pest_name_raw` is the normalised pest
    string (post-alias+substring) which the Crop-level view displays
    so the SE knows which pest this molecule is approved for."""
    return {
        "id": r.id,
        "chemistry_class": r.chemistry_class,
        "crop_cosh_id": r.crop_cosh_id,
        "crop_name_raw": r.crop_name_raw,
        "pest_cosh_id": r.pest_cosh_id,
        "pest_name_raw": r.pest_name_raw,
        "common_name_of_input": r.common_name_of_input,
        "common_name_cosh_id": r.common_name_cosh_id,
        "ai_concentration": r.ai_concentration,
        "formulation_type": r.formulation_type,
        "ai_dosage": str(r.ai_dosage) if r.ai_dosage is not None else None,
        "ai_dosage_unit": r.ai_dosage_unit,
        "formulation_dosage": str(r.formulation_dosage) if r.formulation_dosage is not None else None,
        "formulation_dosage_unit": r.formulation_dosage_unit,
        "application_method": r.application_method,
        "waiting_period_days": r.waiting_period_days,
        "volume_per_plant": str(r.volume_per_plant) if r.volume_per_plant is not None else None,
        "volume_per_plant_unit": r.volume_per_plant_unit,
        "dosage_note": r.dosage_note,
        "cosh_match_notes": r.cosh_match_notes,
    }


@router.get("/client/{client_id}/advisory-library/label-claim/chemistry-classes")
async def cp_list_label_claim_chemistry_classes(
    client_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Chemistry classes with any published Label Claim library rows.
    Drives the chemistry sub-tabs in the CP picker. MVP returns
    `[{"value": "INSECTICIDE", "label": "Insecticides"}]` when the
    insecticide xlsx is published; grows to Fungicides/Herbicides/
    Acaricides as those doc types start getting uploads.
    """
    await _assert_can_view_client_advisory(db, current_user.id, client_id)
    classes = (await db.execute(
        select(CibrcLabelClaimPractice.chemistry_class).distinct()
    )).scalars().all()
    # Stable display order: Insecticides first, then alphabetical for
    # anything else (future chemistries).
    _LABELS = {
        CHEMISTRY_CLASS_INSECTICIDE: "Insecticides",
        "FUNGICIDE": "Fungicides",
        "HERBICIDE": "Herbicides",
        "ACARICIDE": "Acaricides",
    }
    _ORDER = {
        CHEMISTRY_CLASS_INSECTICIDE: 0,
        "FUNGICIDE": 1,
        "HERBICIDE": 2,
        "ACARICIDE": 3,
    }
    out = [
        {"value": c, "label": _LABELS.get(c, c.title())}
        for c in sorted(classes, key=lambda c: (_ORDER.get(c, 99), c))
    ]
    return out


@router.get("/client/{client_id}/advisory-library/label-claim/crops")
async def cp_list_label_claim_crops(
    client_id: str,
    chemistry_class: str = CHEMISTRY_CLASS_INSECTICIDE,
    lang: str = "en",
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Crops that currently have published Label Claim library content
    for the given chemistry class. Powers the crop dropdown in the CP
    picker's Label Claim tab. Returns `[{cosh_id, name_en}]` sorted
    alphabetically. Excludes unresolved-crop rows (where crop_cosh_id
    is NULL) since the picker's crop dropdown can only show resolved
    crops.
    """
    await _assert_can_view_client_advisory(db, current_user.id, client_id)
    crop_ids = (await db.execute(
        select(CibrcLabelClaimPractice.crop_cosh_id).distinct().where(
            CibrcLabelClaimPractice.chemistry_class == chemistry_class,
            CibrcLabelClaimPractice.crop_cosh_id.isnot(None),
        )
    )).scalars().all()
    if not crop_ids:
        return []
    from app.services.i18n_cosh import resolve_names_by_cosh_id
    name_by_id = await resolve_names_by_cosh_id(db, crop_ids, lang)
    out = [
        {"cosh_id": cid, "name_en": name_by_id.get(cid) or cid}
        for cid in crop_ids
    ]
    out.sort(key=lambda r: (r["name_en"] or "").lower())
    return out


@router.get("/client/{client_id}/advisory-library/label-claim/pests")
async def cp_list_label_claim_pests(
    client_id: str,
    crop_cosh_id: str,
    chemistry_class: str = CHEMISTRY_CLASS_INSECTICIDE,
    lang: str = "en",
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Pests that currently have published Label Claim content for the
    given (chemistry_class, crop). Powers the pest dropdown in the CP
    picker. Excludes unresolved-pest rows (where pest_cosh_id is NULL)
    — the Crop-level view still exposes those via /by-crop.
    """
    await _assert_can_view_client_advisory(db, current_user.id, client_id)
    pest_ids = (await db.execute(
        select(CibrcLabelClaimPractice.pest_cosh_id).distinct().where(
            CibrcLabelClaimPractice.chemistry_class == chemistry_class,
            CibrcLabelClaimPractice.crop_cosh_id == crop_cosh_id,
            CibrcLabelClaimPractice.pest_cosh_id.isnot(None),
        )
    )).scalars().all()
    if not pest_ids:
        return []
    from app.services.i18n_cosh import resolve_names_by_cosh_id
    name_by_id = await resolve_names_by_cosh_id(db, pest_ids, lang)
    # Cosh biological_names are "Crop - Pest" format. Strip the crop
    # prefix in the display name so the dropdown shows just the pest.
    crop_names = await resolve_names_by_cosh_id(db, [crop_cosh_id], lang)
    crop_prefix = f"{(crop_names.get(crop_cosh_id) or '').strip()} - "
    out = []
    for pid in pest_ids:
        full = (name_by_id.get(pid) or pid).strip()
        display = full[len(crop_prefix):] if full.startswith(crop_prefix) else full
        out.append({"cosh_id": pid, "name_en": display, "full_name_en": full})
    out.sort(key=lambda r: (r["name_en"] or "").lower())
    return out


@router.get("/client/{client_id}/advisory-library/label-claim/by-pest")
async def cp_label_claim_by_pest(
    client_id: str,
    crop_cosh_id: str,
    pest_cosh_id: str,
    chemistry_class: str = CHEMISTRY_CLASS_INSECTICIDE,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Pest-level view — rows where both crop and pest are resolved
    against the requested Cosh ids. Primary picker view. Order: by
    common_name_of_input for predictable scanning, then source_row
    for stability when the same molecule appears twice (different
    formulation).
    """
    await _assert_can_view_client_advisory(db, current_user.id, client_id)
    rows = (await db.execute(
        select(CibrcLabelClaimPractice)
        .where(
            CibrcLabelClaimPractice.chemistry_class == chemistry_class,
            CibrcLabelClaimPractice.crop_cosh_id == crop_cosh_id,
            CibrcLabelClaimPractice.pest_cosh_id == pest_cosh_id,
        )
        .order_by(
            CibrcLabelClaimPractice.common_name_of_input,
            CibrcLabelClaimPractice.source_row,
            CibrcLabelClaimPractice.expansion_index,
        )
    )).scalars().all()
    return [_label_claim_row_out(r) for r in rows]


@router.get("/client/{client_id}/advisory-library/label-claim/by-crop")
async def cp_label_claim_by_crop(
    client_id: str,
    crop_cosh_id: str,
    chemistry_class: str = CHEMISTRY_CLASS_INSECTICIDE,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Crop-level view — rows for the crop regardless of pest. Used
    when SE has a specific molecule in mind that isn't in the Pest-
    level list (molecule is CIBRC-approved for a different pest on
    the same crop; SE's judgment extends the use). Each row carries
    `pest_name_raw` so the picker can show "approved for X pest".

    Order: by common_name_of_input (so SE can scan the molecule they
    have in mind), then by pest_name_raw so rows of the same molecule
    group together.
    """
    await _assert_can_view_client_advisory(db, current_user.id, client_id)
    rows = (await db.execute(
        select(CibrcLabelClaimPractice)
        .where(
            CibrcLabelClaimPractice.chemistry_class == chemistry_class,
            CibrcLabelClaimPractice.crop_cosh_id == crop_cosh_id,
        )
        .order_by(
            CibrcLabelClaimPractice.common_name_of_input,
            CibrcLabelClaimPractice.pest_name_raw,
            CibrcLabelClaimPractice.source_row,
            CibrcLabelClaimPractice.expansion_index,
        )
    )).scalars().all()
    return [_label_claim_row_out(r) for r in rows]


# ── Phase 5 Chunk B (2026-12-09) — Brand List / Own Brands ────────────────

@router.get("/client/{client_id}/brand-list/own-brands")
async def cp_list_own_brands(
    client_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Phase 5 Own Brands list — brands manufactured by any of the
    Client's SA-linked Cosh Manufacturers, filtered by the eligibility
    gate (see `app/services/own_brands.py` docstring).

    One row per (trade_name × common_name × L2) tuple. Combo brands
    and cross-L2 common_names produce multiple rows — the picker UI
    table renders each on its own line with the L2 chip discriminating.

    Reuses the advisory read gate (`_assert_can_view_client_advisory`)
    so SE / CA / CM-EDIT all see it; author surface shipped later
    adds the stricter edit gate on PUT endpoints when Recommended
    Brands arrives in Phase 2.
    """
    from app.services.own_brands import list_eligible_own_brands
    await _assert_can_view_client_advisory(db, current_user.id, client_id)
    return await list_eligible_own_brands(db, client_id)


@router.put("/client/{client_id}/brand-list/own-brands/{brand_cosh_id}/image")
async def cp_upload_own_brand_image(
    client_id: str,
    brand_cosh_id: str,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Phase 5 Chunk C — upload / replace the image for an Own Brand in
    this Client's library. One image per (client, brand_cosh_id):
    re-upload overwrites, S3 object of the previous image is NOT
    removed (snapshot references may still need it).

    Caps + MIME match the Nov-26 Practice-level pattern: 5 MB, JPEG /
    PNG / WebP / GIF. Gated by `_assert_can_edit_client_advisory`.

    Validation: the brand's manufacturer must be in the Client's
    `client_cosh_manufacturers` set — stops a stray cosh_id (e.g. from
    a copy-paste in another tab) uploading an image for a brand the
    client doesn't own.
    """
    from app.modules.advisory.router import _assert_can_edit_client_advisory
    from app.modules.clients.models import (
        ClientBrandImage, ClientCoshManufacturer,
    )
    from app.modules.media.router import IMAGE_CONTENT_TYPES, upload_to_s3
    from app.modules.orders.models import BrandLookupCache

    await _assert_can_edit_client_advisory(db, current_user.id, client_id)

    # Validate brand is in this Client's Own Brands set.
    mfr_id = (await db.execute(
        select(BrandLookupCache.manufacturer_cosh_id).where(
            BrandLookupCache.trade_name_cosh_id == brand_cosh_id,
        ).limit(1)
    )).scalar_one_or_none()
    if mfr_id is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "brand_not_in_cache", "message": "Brand not found."},
        )
    linked_mfr_ids = {
        r[0] for r in (await db.execute(
            select(ClientCoshManufacturer.cosh_manufacturer_id).where(
                ClientCoshManufacturer.client_id == client_id,
            )
        )).all()
    }
    if mfr_id not in linked_mfr_ids:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "brand_not_in_own_brands",
                "message": (
                    "This brand's manufacturer is not linked to the "
                    "Client. Ask the SA to link the manufacturer first."
                ),
            },
        )

    result = await upload_to_s3(
        file, folder="client-brand-images",
        allowed_types=IMAGE_CONTENT_TYPES,
        max_size_bytes=5 * 1024 * 1024,
    )
    url = result["url"]

    existing = (await db.execute(
        select(ClientBrandImage).where(
            ClientBrandImage.client_id == client_id,
            ClientBrandImage.brand_cosh_id == brand_cosh_id,
        )
    )).scalar_one_or_none()
    if existing is None:
        db.add(ClientBrandImage(
            client_id=client_id,
            brand_cosh_id=brand_cosh_id,
            image_url=url,
            uploaded_by=current_user.id,
        ))
    else:
        existing.image_url = url
        existing.uploaded_by = current_user.id
    await db.commit()
    return {"brand_cosh_id": brand_cosh_id, "image_url": url}


@router.delete("/client/{client_id}/brand-list/own-brands/{brand_cosh_id}/image")
async def cp_delete_own_brand_image(
    client_id: str,
    brand_cosh_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Phase 5 Chunk C — clear the image for an Own Brand. Drops the
    `client_brand_images` row. Does NOT delete the S3 object. Idempotent
    (no-op if the row didn't exist).
    """
    from app.modules.advisory.router import _assert_can_edit_client_advisory
    from app.modules.clients.models import ClientBrandImage
    from sqlalchemy import delete

    await _assert_can_edit_client_advisory(db, current_user.id, client_id)
    await db.execute(
        delete(ClientBrandImage).where(
            ClientBrandImage.client_id == client_id,
            ClientBrandImage.brand_cosh_id == brand_cosh_id,
        )
    )
    await db.commit()
    return {"brand_cosh_id": brand_cosh_id, "image_url": None}


@router.post("/client/{client_id}/brand-list/resolve-choices")
async def cp_resolve_brand_choices(
    client_id: str,
    payload: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Phase 5 Chunk D — commit SE brand picks from the compose modal.

    Payload: `{"choices": [{"practice_id": "...", "brand_cosh_id": "..."}]}`

    Writes BRAND_NAME + MANUFACTURER Elements for each practice +
    sets `is_brand_locked = True`. Validates:
      - Practice belongs to a DRAFT SpRec of this client.
      - Brand's manufacturer is in the client's `client_cosh_manufacturers`.

    Response: `{"attached": N, "errors": [{practice_id, code, message}]}`.
    Partial success — practices that fail validation report errors;
    the rest still attach.
    """
    from app.modules.advisory.router import _assert_can_edit_client_advisory
    from app.modules.advisory.models import (
        Practice, SPRecommendation, Timeline,
    )
    from app.modules.clients.models import (
        Client, ClientCoshManufacturer, ClientRecommendedBrand,
    )
    from app.modules.orders.models import BrandLookupCache
    from app.services.own_brand_matcher import attach_brand_to_practice

    await _assert_can_edit_client_advisory(db, current_user.id, client_id)

    choices = payload.get("choices") or []
    if not isinstance(choices, list) or not choices:
        raise HTTPException(
            status_code=422,
            detail={"code": "no_choices", "message": "At least one choice required."},
        )

    linked_mfr_ids = {
        r[0] for r in (await db.execute(
            select(ClientCoshManufacturer.cosh_manufacturer_id).where(
                ClientCoshManufacturer.client_id == client_id,
            )
        )).all()
    }
    # Phase 2 — Recommended Brand set + lock toggle.
    recommended_ids = {
        r[0] for r in (await db.execute(
            select(ClientRecommendedBrand.brand_cosh_id).where(
                ClientRecommendedBrand.client_id == client_id,
            )
        )).all()
    }
    lock_recommended = bool((await db.execute(
        select(Client.lock_recommended_brands).where(Client.id == client_id)
    )).scalar_one_or_none())

    attached = 0
    errors: list[dict] = []
    for choice in choices:
        practice_id = choice.get("practice_id")
        brand_cosh_id = choice.get("brand_cosh_id")
        if not practice_id or not brand_cosh_id:
            errors.append({
                "practice_id": practice_id,
                "code": "missing_field",
                "message": "practice_id and brand_cosh_id required.",
            })
            continue
        # Validate practice is in a DRAFT SpRec of this client.
        pr = (await db.execute(
            select(Practice, SPRecommendation).join(
                Timeline, Timeline.id == Practice.timeline_id,
            ).join(
                SPRecommendation, SPRecommendation.id == Timeline.sp_recommendation_id,
            ).where(
                Practice.id == practice_id,
                SPRecommendation.client_id == client_id,
                SPRecommendation.status == "DRAFT",
            )
        )).first()
        if pr is None:
            errors.append({
                "practice_id": practice_id,
                "code": "practice_not_found",
                "message": "Practice not found in a DRAFT SpRec of this client.",
            })
            continue
        practice = pr[0]
        brand_row = (await db.execute(
            select(
                BrandLookupCache.trade_name_cosh_id,
                BrandLookupCache.trade_name,
                BrandLookupCache.trade_name_translations,
                BrandLookupCache.manufacturer_cosh_id,
                BrandLookupCache.manufacturer_name,
                BrandLookupCache.manufacturer_translations,
            ).where(BrandLookupCache.trade_name_cosh_id == brand_cosh_id).limit(1)
        )).first()
        if brand_row is None:
            errors.append({
                "practice_id": practice_id,
                "code": "brand_not_found",
                "message": "Brand not found in cache.",
            })
            continue
        tn_id, tn_name, tn_tr, mfr_id, mfr_name, mfr_tr = brand_row
        # Validate brand belongs to EITHER Own (manufacturer in linked)
        # OR Recommended (brand in curated set). Phase 2 widening: resolve
        # source so attach honours the right lock semantic.
        if mfr_id in linked_mfr_ids:
            source = "OWN"
        elif tn_id in recommended_ids:
            source = "RECOMMENDED"
        else:
            errors.append({
                "practice_id": practice_id,
                "code": "brand_not_in_client_set",
                "message": "Brand is not in this client's Own or Recommended Brands.",
            })
            continue
        await attach_brand_to_practice(
            db,
            practice=practice,
            brand={
                "brand_cosh_id": tn_id,
                "brand_name": tn_name,
                "brand_translations": tn_tr or {},
                "manufacturer_cosh_id": mfr_id,
                "manufacturer_name": mfr_name,
                "manufacturer_translations": mfr_tr or {},
                "source": source,
            },
            lock_recommended=lock_recommended,
        )
        attached += 1

    await db.commit()
    return {"attached": attached, "errors": errors}


@router.get("/client/{client_id}/sp-recommendations/{sp_id}/own-brand-chips")
async def cp_sp_own_brand_chips(
    client_id: str,
    sp_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Phase 5 Chunk D — for each Practice in this SpRec, report
    whether it has an Own Brand attached. CP SpRec detail renders an
    `Own Brand` chip next to Pest/Crop Label Claim chips.

    "Own Brand" means the Practice has a BRAND_NAME element whose
    cosh_ref is in the Client's Own Brands set (manufacturer_cosh_id
    in `client_cosh_manufacturers`). Live derivation — no stored
    state.

    Response shape (updated 2026-12-09 Phase 2b):
        {
          "chips":     {practice_id: "OWN_BRAND" | "RECOMMENDED_BRAND" | "STALE_BRAND"},
          "images":    {practice_id: "<library image_url>"},
        }

    Chip values:
      - OWN_BRAND         — brand's manufacturer in client's linked set.
      - RECOMMENDED_BRAND — brand in client's Recommended list,
                            manufacturer NOT linked.
      - STALE_BRAND       — brand attached but neither Own nor
                            Recommended (CA removed from Recommended
                            after attach, OR SE manually set). Farmer
                            still sees the brand; chip is a signal to
                            the SE/CA to decide whether to clean up.
      - PICK_BRAND        — INPUT practice with NO brand attached AND
                            the matcher finds >=1 eligible candidate
                            (Own or Recommended). SE skipped resolving
                            from the compose modal; this chip lets them
                            resolve inline later. Count returned in
                            `pick_brand_candidates`.

    Response also carries `pick_brand_candidates: {practice_id: count}`
    so the frontend can show the candidate count in the chip tooltip
    + decide whether to open a picker (count>=1) vs no-op (count=0,
    chip not emitted).

    `images` is the Client-scoped Brand Image Library fallback. STALE
    brands typically won't have a library image (upload is gated on
    Own Brand set), but the join doesn't exclude them in case a
    library row lingers after a manufacturer-link change.
    """
    from app.modules.advisory.router import _assert_can_view_client_advisory
    from app.modules.advisory.models import (
        Element, Practice, PracticeL0, SPRecommendation, Timeline,
    )
    from app.modules.clients.models import (
        ClientBrandImage, ClientCoshManufacturer, ClientRecommendedBrand,
    )
    from app.modules.orders.models import BrandLookupCache
    from app.services.own_brand_matcher import match_brands_for_practice

    await _assert_can_view_client_advisory(db, current_user.id, client_id)

    # 1. All INPUT Practices in this SpRec with a BRAND_NAME element.
    sp = (await db.execute(
        select(SPRecommendation).where(
            SPRecommendation.id == sp_id,
            SPRecommendation.client_id == client_id,
        )
    )).scalar_one_or_none()
    if sp is None:
        return {"chips": {}, "images": {}, "pick_brand_candidates": {}}

    # 1. All INPUT practices in this SpRec + their BRAND_NAME / COMMON_NAME
    # / AI_CONCENTRATION / FORMULATION Element cosh_refs.
    pr_rows = (await db.execute(
        select(Practice.id, Practice.l2_type).select_from(
            Practice.__table__.join(
                Timeline.__table__, Practice.timeline_id == Timeline.id,
            )
        ).where(
            Timeline.sp_recommendation_id == sp_id,
            Practice.l0_type == PracticeL0.INPUT,
        )
    )).all()
    practice_l2: dict[str, str] = {pid: l2 for pid, l2 in pr_rows}
    if not practice_l2:
        return {"chips": {}, "images": {}, "pick_brand_candidates": {}}

    el_rows = (await db.execute(
        select(Element.practice_id, Element.element_type, Element.cosh_ref).where(
            Element.practice_id.in_(practice_l2.keys()),
            Element.element_type.in_((
                "BRAND_NAME", "COMMON_NAME", "AI_CONCENTRATION", "FORMULATION",
            )),
        )
    )).all()
    cosh_by_practice: dict[str, dict[str, str]] = {}
    for pid, et, cref in el_rows:
        if not cref:
            continue
        bucket = cosh_by_practice.setdefault(pid, {})
        if et not in bucket:
            bucket[et] = cref

    # 2. Client sets (one query each).
    linked = {
        r[0] for r in (await db.execute(
            select(ClientCoshManufacturer.cosh_manufacturer_id).where(
                ClientCoshManufacturer.client_id == client_id,
            )
        )).all()
    }
    recommended_ids = {
        r[0] for r in (await db.execute(
            select(ClientRecommendedBrand.brand_cosh_id).where(
                ClientRecommendedBrand.client_id == client_id,
            )
        )).all()
    }

    # 3. Manufacturer map for the attached brands (branded practices only).
    attached_brand_ids = {
        v["BRAND_NAME"] for v in cosh_by_practice.values()
        if v.get("BRAND_NAME")
    }
    mfr_by_brand: dict[str, str] = {}
    if attached_brand_ids:
        mfr_by_brand = {
            tn: mfr for tn, mfr in (await db.execute(
                select(
                    BrandLookupCache.trade_name_cosh_id,
                    BrandLookupCache.manufacturer_cosh_id,
                ).where(BrandLookupCache.trade_name_cosh_id.in_(attached_brand_ids))
            )).all()
        }

    chips: dict[str, str] = {}
    brand_by_practice: dict[str, str] = {}
    brandless_input_practices: list[str] = []

    for pid, l2 in practice_l2.items():
        elements = cosh_by_practice.get(pid, {})
        brand_ref = elements.get("BRAND_NAME")
        if brand_ref:
            mfr = mfr_by_brand.get(brand_ref)
            if mfr and mfr in linked:
                chips[pid] = "OWN_BRAND"
            elif brand_ref in recommended_ids:
                chips[pid] = "RECOMMENDED_BRAND"
            else:
                # Phase 2b (2026-12-09) — brand attached but neither in
                # Own (linked mfr) nor Recommended. Two scenarios:
                #   - CA removed the brand from Recommended after attach.
                #   - SE manually typed/picked a brand that was never
                #     on either list.
                # Informational chip only — farmer still sees the brand.
                chips[pid] = "STALE_BRAND"
            brand_by_practice[pid] = brand_ref
        else:
            # No BRAND_NAME on this INPUT practice → candidate for
            # inline-resolve chip (Phase 2b). Matcher run below only
            # if we have enough cosh_refs to make a sensible match.
            brandless_input_practices.append(pid)

    # 4. Inline-resolve chip (PICK_BRAND) — run matcher per brand-less
    # INPUT practice; add chip when candidates >=1. Zero candidates →
    # skip (no point in surfacing a picker that has nothing to show).
    pick_brand_candidates: dict[str, int] = {}
    for pid in brandless_input_practices:
        els = cosh_by_practice.get(pid, {})
        cn = els.get("COMMON_NAME")
        if not cn:
            continue  # matcher needs at least a common_name
        l2 = practice_l2.get(pid) or ""
        candidates = await match_brands_for_practice(
            db,
            client_id=client_id,
            l2_type=l2,
            common_name_cosh_id=cn,
            ai_cosh_id=els.get("AI_CONCENTRATION"),
            formulation_cosh_id=els.get("FORMULATION"),
        )
        if candidates:
            chips[pid] = "PICK_BRAND"
            pick_brand_candidates[pid] = len(candidates)

    # 5. Library brand-image URLs for branded practices.
    images: dict[str, str] = {}
    if brand_by_practice:
        used_brand_ids = set(brand_by_practice.values())
        img_rows = (await db.execute(
            select(ClientBrandImage.brand_cosh_id, ClientBrandImage.image_url).where(
                ClientBrandImage.client_id == client_id,
                ClientBrandImage.brand_cosh_id.in_(used_brand_ids),
            )
        )).all()
        url_by_brand = {b: u for b, u in img_rows}
        for pid, brand_id in brand_by_practice.items():
            url = url_by_brand.get(brand_id)
            if url:
                images[pid] = url
    return {
        "chips": chips,
        "images": images,
        "pick_brand_candidates": pick_brand_candidates,
    }


@router.post("/client/{client_id}/brand-list/retro-attach")
async def cp_brand_retro_attach(
    client_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Phase 5 Chunk E — explicit retro-attach trigger.

    Walks the Client's DRAFT Input practices with empty BRAND_NAME
    slots and fills each one where a unique Own Brand matches.
    Idempotent; safe to re-run.

    Phase 1 has no CP button for this — the SA-side manufacturer
    PUT already fires retro-attach inline. Endpoint is wired for
    Phase 2 use by Recommended Brands (when a CA adds a Recommended
    brand to the list, retro-attach here).
    """
    from app.modules.advisory.router import _assert_can_edit_client_advisory
    from app.services.own_brand_retro_attach import retro_attach_for_client

    await _assert_can_edit_client_advisory(db, current_user.id, client_id)
    result = await retro_attach_for_client(db, client_id)
    await db.commit()
    return result


# ── Phase 5 Phase 2 Chunk F (2026-12-09) — Recommended Brands: list / lock / remove ──


@router.get("/client/{client_id}/brand-list/recommended-brands")
async def cp_list_recommended_brands(
    client_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List this client's CA-curated Recommended Brands. Same row
    shape as `/own-brands` (brand/mfr/L0·L1·L2/common_name/ai·
    formulation/image_url) + `added_at` + `added_by_name`.

    Eligibility gate is NOT re-applied here — a brand was eligible at
    Add time and the CA's choice stands even if Cosh later drops the
    L2 link. Audit trail trumps live-check.

    Read-gate = `_assert_can_view_client_advisory` so SE / CA /
    CM-EDIT can all see the list (same gate as Own Brands).
    """
    from app.modules.advisory.router import _assert_can_view_client_advisory
    from app.modules.clients.models import ClientBrandImage, ClientRecommendedBrand
    from app.modules.orders.models import BrandLookupCache
    from app.modules.platform.models import User as UserModel
    from app.services.own_brands import (
        _COSH_UUID_TO_PYTHON_L2, _en_name, _l1_for_l2, INPUT_L2_TYPES,
    )
    from app.modules.sync.models import CoshConnectRow, CoshCoreItem
    from app.services.cosh_constants import (
        COSH_COMMONNAMES_L2_CONNECT, COSH_COMMON_NAMES_CORE, COSH_L2_DATA_CORE,
    )
    from collections import defaultdict
    await _assert_can_view_client_advisory(db, current_user.id, client_id)

    rows = (await db.execute(
        select(ClientRecommendedBrand).where(
            ClientRecommendedBrand.client_id == client_id,
        ).order_by(ClientRecommendedBrand.added_at.desc())
    )).scalars().all()
    if not rows:
        return []

    brand_ids = {r.brand_cosh_id for r in rows}
    cache_rows = (await db.execute(
        select(BrandLookupCache).where(
            BrandLookupCache.trade_name_cosh_id.in_(brand_ids),
        )
    )).scalars().all()
    cache_by_brand: dict[str, BrandLookupCache] = {}
    for cr in cache_rows:
        # A brand can appear in cache multiple times (one per common_name
        # it maps to — combo brands). Keep the first — picker just needs
        # a representative row for display. If a brand is a combo with
        # multiple common_names, Phase 2 displays the first; Phase 3
        # could expand this.
        cache_by_brand.setdefault(cr.trade_name_cosh_id, cr)

    # L2 associations for the common_names involved.
    cn_ids = {cr.common_name_cosh_id for cr in cache_rows if cr.common_name_cosh_id}
    cnl2_rows = (await db.execute(
        select(CoshConnectRow).where(
            CoshConnectRow.connect_type == COSH_COMMONNAMES_L2_CONNECT,
            CoshConnectRow.status == "active",
        )
    )).scalars().all()
    cn_to_l2_uuids: dict[str, set[str]] = defaultdict(set)
    for r in cnl2_rows:
        ep = {e.get("role"): e.get("cosh_id") for e in (r.endpoints or [])}
        cn = ep.get(COSH_COMMON_NAMES_CORE)
        l2 = ep.get(COSH_L2_DATA_CORE)
        if cn in cn_ids and l2:
            cn_to_l2_uuids[cn].add(l2)

    # Resolve active common_names → English name.
    active_cn_rows = (await db.execute(
        select(CoshCoreItem.cosh_id, CoshCoreItem.translations).where(
            CoshCoreItem.core_type == COSH_COMMON_NAMES_CORE,
            CoshCoreItem.cosh_id.in_(cn_ids),
            CoshCoreItem.status == "active",
        )
    )).all()
    cn_name = {cid: _en_name(tr, cid) for cid, tr in active_cn_rows}

    # Images.
    img_rows = (await db.execute(
        select(ClientBrandImage.brand_cosh_id, ClientBrandImage.image_url).where(
            ClientBrandImage.client_id == client_id,
            ClientBrandImage.brand_cosh_id.in_(brand_ids),
        )
    )).all()
    image_by_brand = {b: u for b, u in img_rows}

    # Resolve added_by user names.
    added_by_ids = {r.added_by for r in rows if r.added_by}
    users_by_id: dict[str, str] = {}
    if added_by_ids:
        u_rows = (await db.execute(
            select(UserModel.id, UserModel.name, UserModel.phone).where(
                UserModel.id.in_(added_by_ids),
            )
        )).all()
        for uid, uname, uphone in u_rows:
            users_by_id[uid] = uname or uphone or uid[:8]

    out: list[dict] = []
    for r in rows:
        cache = cache_by_brand.get(r.brand_cosh_id)
        if cache is None:
            # Brand vanished from cache (unlikely but defensive). Show
            # the row with minimal info so the CA can still remove it.
            out.append({
                "brand_cosh_id": r.brand_cosh_id,
                "brand_name": "(brand not in cache)",
                "manufacturer_cosh_id": None,
                "manufacturer_name": None,
                "common_name_cosh_id": None,
                "common_name": None,
                "ai_concentration": None,
                "formulation_cosh_id": None,
                "formulation": None,
                "l0": "INPUT",
                "l1": None,
                "l2": None,
                "image_url": image_by_brand.get(r.brand_cosh_id),
                "added_at": r.added_at.isoformat() if r.added_at else None,
                "added_by_name": users_by_id.get(r.added_by) if r.added_by else None,
            })
            continue
        cn_id = cache.common_name_cosh_id
        # Pick the FIRST matching INPUT L2 the common_name links to.
        # Phase 1 Own Brands emits one row per L2; Recommended Brands
        # keeps one row per picker entry (CA added ONE brand = ONE row,
        # even if the common_name spans multiple L2s).
        l2_enum = None
        for l2_uuid in cn_to_l2_uuids.get(cn_id or "", ()):
            candidate = _COSH_UUID_TO_PYTHON_L2.get(l2_uuid)
            if candidate and candidate in INPUT_L2_TYPES:
                l2_enum = candidate
                break
        out.append({
            "brand_cosh_id": r.brand_cosh_id,
            "brand_name": _en_name(
                cache.trade_name_translations, cache.trade_name,
            ),
            "manufacturer_cosh_id": cache.manufacturer_cosh_id,
            "manufacturer_name": _en_name(
                cache.manufacturer_translations,
                cache.manufacturer_name or cache.manufacturer_cosh_id or "",
            ),
            "common_name_cosh_id": cn_id,
            "common_name": cn_name.get(cn_id) if cn_id else None,
            "ai_concentration": cache.ai_concentration_display,
            "formulation_cosh_id": cache.formulation_cosh_id,
            "formulation": _en_name(
                cache.formulation_translations,
                cache.formulation_name or cache.formulation_cosh_id or "",
            ),
            "l0": "INPUT",
            "l1": _l1_for_l2(l2_enum) if l2_enum else None,
            "l2": l2_enum,
            "image_url": image_by_brand.get(r.brand_cosh_id),
            "added_at": r.added_at.isoformat() if r.added_at else None,
            "added_by_name": users_by_id.get(r.added_by) if r.added_by else None,
        })
    return out


@router.delete("/client/{client_id}/brand-list/recommended-brands/{brand_cosh_id}")
async def cp_remove_recommended_brand(
    client_id: str,
    brand_cosh_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Hard-DELETE this client's Recommended Brand row. Does NOT detach
    the brand from any Practice that already carries its BRAND_NAME /
    MANUFACTURER Elements — those stay until the SE manually clears them
    per practice (same non-destructive rule Phase 1 established for Own
    Brand auto-removal). Idempotent (no-op if row doesn't exist).
    """
    from app.modules.advisory.router import _assert_can_edit_client_advisory
    from app.modules.clients.models import ClientRecommendedBrand
    from sqlalchemy import delete

    await _assert_can_edit_client_advisory(db, current_user.id, client_id)
    await db.execute(
        delete(ClientRecommendedBrand).where(
            ClientRecommendedBrand.client_id == client_id,
            ClientRecommendedBrand.brand_cosh_id == brand_cosh_id,
        )
    )
    await db.commit()
    return {"removed": True, "brand_cosh_id": brand_cosh_id}


@router.get("/client/{client_id}/brand-list/recommended-lock")
async def cp_get_recommended_lock(
    client_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return this client's `lock_recommended_brands` toggle state.

    Read-gated same as list endpoint (any portal member can see).
    """
    from app.modules.advisory.router import _assert_can_view_client_advisory
    from app.modules.clients.models import Client

    await _assert_can_view_client_advisory(db, current_user.id, client_id)
    client = (await db.execute(
        select(Client).where(Client.id == client_id)
    )).scalar_one_or_none()
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found")
    return {"lock_recommended_brands": bool(client.lock_recommended_brands)}


@router.put("/client/{client_id}/brand-list/recommended-lock")
async def cp_set_recommended_lock(
    client_id: str,
    payload: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Write this client's `lock_recommended_brands` toggle.

    Non-retroactive — does NOT re-lock or un-lock existing practices
    (settled 2026-12-09). Only affects future auto-attach / retro-attach
    writes.
    """
    from app.modules.advisory.router import _assert_can_edit_client_advisory
    from app.modules.clients.models import Client

    await _assert_can_edit_client_advisory(db, current_user.id, client_id)
    lock = payload.get("lock")
    if not isinstance(lock, bool):
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_lock", "message": "lock must be a boolean."},
        )
    client = (await db.execute(
        select(Client).where(Client.id == client_id)
    )).scalar_one_or_none()
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found")
    client.lock_recommended_brands = lock
    await db.commit()
    return {"lock_recommended_brands": lock}


# ── Phase 5 Phase 2 Chunk G (2026-12-09) — Recommended Brands Add cascade ──


@router.get("/client/{client_id}/brand-list/l2-tree")
async def cp_brand_list_l2_tree(
    client_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """L0=INPUT taxonomy tree, flattened for the Add-brand modal's
    first step. Derived from `TAXONOMY["INPUT"]` so there's no
    drift between picker + composer taxonomies.

    Response: `[{l1, l2, l1_display, l2_display}]` sorted by L1
    then L2 — same casing the Edit Practice modal uses.
    """
    from app.modules.advisory.router import _assert_can_view_client_advisory
    from app.services.practice_taxonomy import TAXONOMY
    from app.services.own_brands import INPUT_L2_TYPES

    await _assert_can_view_client_advisory(db, current_user.id, client_id)

    def humanise(s: str) -> str:
        return " ".join(w.capitalize() for w in s.lower().split("_"))

    rows: list[dict] = []
    for l1_name, l2_list in TAXONOMY.get("INPUT", {}).items():
        for l2_name in l2_list:
            if l2_name not in INPUT_L2_TYPES:
                continue
            rows.append({
                "l1": l1_name,
                "l2": l2_name,
                "l1_display": humanise(l1_name),
                "l2_display": humanise(l2_name),
            })
    rows.sort(key=lambda r: (r["l1_display"], r["l2_display"]))
    return rows


@router.get("/client/{client_id}/brand-list/common-names")
async def cp_brand_list_common_names(
    client_id: str,
    l2: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Common names eligible for this L2 in the Add-brand modal's
    second step. Delegates to `list_common_names_for_l2` which
    already applies the Phase 2-3 completeness filter.

    Response: `[{cosh_id, name}]` sorted by name.
    """
    from app.modules.advisory.router import _assert_can_view_client_advisory
    from app.services.cosh_options_view import list_common_names_for_l2

    await _assert_can_view_client_advisory(db, current_user.id, client_id)
    opts = await list_common_names_for_l2(db, l2_type=l2)
    # Strip concentration dict if present — picker just needs name + id.
    return [{"cosh_id": o["cosh_id"], "name": o.get("name") or o["cosh_id"]}
            for o in opts]


@router.get("/client/{client_id}/brand-list/brands-for-common-name")
async def cp_brand_list_brands_for_common_name(
    client_id: str,
    common_name_cosh_id: str,
    l2: str | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Brands eligible to add as Recommended Brands for this common
    name + L2. Eligibility per Cosh's `L2_COMPLETENESS_REQUIREMENTS`
    (Chunk J 2026-12-09): manufacturer always required; ai + formulation
    required only for L2s whose Cosh spec marks them so (Chemical
    Pesticides/Herbicides/etc). L2s without trade-name flow (NPK
    Dosages) return [].

    `l2` is optional for back-compat — if omitted, falls back to the
    strict all-4-non-null gate (legacy behaviour).

    Annotates each row:
      - `already_recommended` — brand already in client's Recommended list
      - `is_own_brand`        — brand's manufacturer in client's linked set

    Response: `[{brand_cosh_id, brand_name, manufacturer_cosh_id,
    manufacturer_name, ai_concentration, formulation_name,
    already_recommended, is_own_brand}]` sorted by brand name.
    """
    from app.modules.advisory.router import _assert_can_view_client_advisory
    from app.modules.clients.models import (
        ClientCoshManufacturer, ClientRecommendedBrand,
    )
    from app.modules.orders.models import BrandLookupCache
    from app.services.own_brands import (
        _en_name, l2_has_brand_flow, l2_requires,
    )

    await _assert_can_view_client_advisory(db, current_user.id, client_id)
    if l2 and not l2_has_brand_flow(l2):
        return []  # NPK Dosages — no brand flow

    # Per-L2 field requirements. Legacy path (no l2 passed) still enforces
    # the strict 4-field gate for back-compat.
    needs_ai = bool(l2) and l2_requires(l2, "ai")
    needs_form = bool(l2) and l2_requires(l2, "formulation")
    legacy = not l2

    where = [
        BrandLookupCache.common_name_cosh_id == common_name_cosh_id,
        BrandLookupCache.manufacturer_cosh_id.isnot(None),
    ]
    if needs_ai or legacy:
        where.append(BrandLookupCache.ai_concentration_cosh_id.isnot(None))
    if needs_form or legacy:
        where.append(BrandLookupCache.formulation_cosh_id.isnot(None))
    cache_rows = (await db.execute(
        select(BrandLookupCache).where(*where)
    )).scalars().all()
    if not cache_rows:
        return []

    # 2. Client's manufacturer set (for is_own_brand flag).
    linked_mfr_ids = {
        r[0] for r in (await db.execute(
            select(ClientCoshManufacturer.cosh_manufacturer_id).where(
                ClientCoshManufacturer.client_id == client_id,
            )
        )).all()
    }

    # 3. Client's already-recommended set (for already_recommended flag).
    already_ids = {
        r[0] for r in (await db.execute(
            select(ClientRecommendedBrand.brand_cosh_id).where(
                ClientRecommendedBrand.client_id == client_id,
            )
        )).all()
    }

    # 4. Dedupe brands — cache can have one row per (brand × cn), but
    # here cn is fixed so each brand appears at most once in practice.
    # Keep first-seen per brand_cosh_id defensively.
    seen: set[str] = set()
    out: list[dict] = []
    for cache in cache_rows:
        bid = cache.trade_name_cosh_id
        if bid in seen:
            continue
        seen.add(bid)
        out.append({
            "brand_cosh_id": bid,
            "brand_name": _en_name(
                cache.trade_name_translations, cache.trade_name,
            ),
            "manufacturer_cosh_id": cache.manufacturer_cosh_id,
            "manufacturer_name": _en_name(
                cache.manufacturer_translations,
                cache.manufacturer_name or cache.manufacturer_cosh_id or "",
            ),
            "ai_concentration": cache.ai_concentration_display,
            "formulation_name": _en_name(
                cache.formulation_translations,
                cache.formulation_name or cache.formulation_cosh_id or "",
            ),
            "already_recommended": bid in already_ids,
            "is_own_brand": cache.manufacturer_cosh_id in linked_mfr_ids,
        })
    out.sort(key=lambda r: (r["brand_name"] or "").casefold())
    return out


@router.post("/client/{client_id}/brand-list/recommended-brands")
async def cp_add_recommended_brand(
    client_id: str,
    payload: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Add a brand to this client's Recommended Brands.

    Payload: `{brand_cosh_id}`.

    Validates:
      - brand_cosh_id exists in brand_lookup_cache (404 otherwise)
      - not already recommended (409 — client UI should disable the
        row, but defensive on race)

    Response: `{added: true, brand_cosh_id, retro_attach: null}`.
    retro_attach stays null in Chunk G — Chunk I wires it to fire +
    returns `{practices_attached, by_sprec}`.

    No manufacturer-link guardrail: a CA may deliberately add a
    brand whose manufacturer is already in `client_cosh_manufacturers`
    (double-list). The Add-modal row dims it with a tooltip but
    doesn't block.
    """
    from app.modules.advisory.router import _assert_can_edit_client_advisory
    from app.modules.clients.models import ClientRecommendedBrand
    from app.modules.orders.models import BrandLookupCache

    await _assert_can_edit_client_advisory(db, current_user.id, client_id)

    brand_cosh_id = payload.get("brand_cosh_id")
    if not isinstance(brand_cosh_id, str) or not brand_cosh_id:
        raise HTTPException(
            status_code=422,
            detail={"code": "missing_brand_cosh_id",
                    "message": "brand_cosh_id is required."},
        )

    # Validate brand exists in cache.
    exists = (await db.execute(
        select(BrandLookupCache.trade_name_cosh_id).where(
            BrandLookupCache.trade_name_cosh_id == brand_cosh_id,
        ).limit(1)
    )).scalar_one_or_none()
    if exists is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "brand_not_in_cache",
                    "message": "Brand not found in the catalog."},
        )

    # Already recommended check — soft (409 with code so CP can show
    # a friendly 'already added' toast).
    already = (await db.execute(
        select(ClientRecommendedBrand).where(
            ClientRecommendedBrand.client_id == client_id,
            ClientRecommendedBrand.brand_cosh_id == brand_cosh_id,
        )
    )).scalar_one_or_none()
    if already is not None:
        raise HTTPException(
            status_code=409,
            detail={"code": "already_recommended",
                    "message": "This brand is already in your Recommended list."},
        )

    db.add(ClientRecommendedBrand(
        client_id=client_id,
        brand_cosh_id=brand_cosh_id,
        added_by=current_user.id,
    ))
    await db.flush()

    # Phase 5 Phase 2 Chunk I (2026-12-09) — immediately run retro-attach
    # so any DRAFT Input practices with matching (common_name, ai,
    # formulation) pick up the newly-recommended brand on the spot. The
    # matcher's priority chain keeps Own-matches winning over
    # Recommended, so this only fills slots the compose path couldn't
    # resolve earlier. Count returned for the CP toast.
    from app.services.own_brand_retro_attach import retro_attach_for_client
    retro = await retro_attach_for_client(db, client_id)
    await db.commit()
    return {
        "added": True,
        "brand_cosh_id": brand_cosh_id,
        "retro_attach": retro,
    }


@router.get("/client/{client_id}/sp-recommendations/{sp_id}/practices/{practice_id}/brand-candidates")
async def cp_sp_practice_brand_candidates(
    client_id: str,
    sp_id: str,
    practice_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Phase 2b inline-resolve — fetch brand candidates for one
    brand-less INPUT practice so the SpRec view can open a scoped
    BrandChoiceModal.

    Returns the same shape the compose response uses for
    `needs_brand_choice` items so the CP can reuse the existing
    BrandChoiceModal component without a special-case branch:

        {
          practice_id, sp_id, timeline, problem_name,
          common_name, ai_concentration, formulation_type,
          options: [{brand_cosh_id, brand_name, manufacturer_cosh_id,
                     manufacturer_name, source}]
        }

    404 when the practice doesn't exist in this SpRec, is not INPUT,
    or lacks a COMMON_NAME element (matcher can't fire).
    422 when the matcher returns zero candidates (shouldn't happen if
    the chip endpoint said there were candidates, but defensive).
    """
    from app.modules.advisory.router import _assert_can_view_client_advisory
    from app.modules.advisory.models import (
        Element, Practice, PracticeL0, SPRecommendation, Timeline,
    )
    from app.services.own_brand_matcher import match_brands_for_practice

    await _assert_can_view_client_advisory(db, current_user.id, client_id)

    # Validate practice belongs to this SpRec of this client + INPUT L0.
    pr = (await db.execute(
        select(Practice, Timeline).select_from(
            Practice.__table__.join(
                Timeline.__table__, Practice.timeline_id == Timeline.id,
            ).join(
                SPRecommendation.__table__,
                SPRecommendation.id == Timeline.sp_recommendation_id,
            )
        ).where(
            Practice.id == practice_id,
            SPRecommendation.id == sp_id,
            SPRecommendation.client_id == client_id,
            Practice.l0_type == PracticeL0.INPUT,
        )
    )).first()
    if pr is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "practice_not_found",
                    "message": "Practice not found in this SpRec or not INPUT."},
        )
    practice, timeline = pr

    # Load the practice's Elements once + collect cosh_refs.
    el_rows = (await db.execute(
        select(Element.element_type, Element.value, Element.cosh_ref).where(
            Element.practice_id == practice_id,
        )
    )).all()
    by_type: dict[str, tuple[str | None, str | None]] = {}
    for et, val, cref in el_rows:
        if et not in by_type:
            by_type[et] = (val, cref)

    cn_cosh = (by_type.get("COMMON_NAME") or (None, None))[1]
    ai_cosh = (by_type.get("AI_CONCENTRATION") or (None, None))[1]
    form_cosh = (by_type.get("FORMULATION") or (None, None))[1]
    if not cn_cosh:
        raise HTTPException(
            status_code=404,
            detail={"code": "no_common_name",
                    "message": "Practice has no COMMON_NAME cosh_ref — cannot match brands."},
        )

    candidates = await match_brands_for_practice(
        db, client_id=client_id, l2_type=practice.l2_type,
        common_name_cosh_id=cn_cosh, ai_cosh_id=ai_cosh,
        formulation_cosh_id=form_cosh,
    )
    if not candidates:
        raise HTTPException(
            status_code=422,
            detail={"code": "no_candidates",
                    "message": "No eligible brands for this molecule in your Own or Recommended lists."},
        )

    return {
        "practice_id": practice_id,
        "sp_id": sp_id,
        "timeline": timeline.name,
        "problem_name": None,  # resolver has SpRec context; name is on the page
        "common_name": (by_type.get("COMMON_NAME") or ("", None))[0],
        "ai_concentration": (by_type.get("AI_CONCENTRATION") or ("", None))[0],
        "formulation_type": (by_type.get("FORMULATION") or ("", None))[0],
        "options": [
            {
                "brand_cosh_id": m["brand_cosh_id"],
                "brand_name": m["brand_name"],
                "manufacturer_cosh_id": m["manufacturer_cosh_id"],
                "manufacturer_name": m["manufacturer_name"],
                "source": m.get("source", "OWN"),
            }
            for m in candidates
        ],
    }
