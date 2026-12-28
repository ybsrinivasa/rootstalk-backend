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
    CHEMISTRY_CLASS_FUNGICIDE,
    KNOWN_DOC_TYPES,
    DOC_TYPE_CROP_HEALTH_ADVISORY,
    DOC_TYPE_LABEL_CLAIM_INSECTICIDE,
    DOC_TYPE_LABEL_CLAIM_FUNGICIDE,
    STATUS_UPLOADED,
    STATUS_SUPERSEDED,
)
from app.services.upload_docs.crop_health_normaliser import (
    normalise_crop_health_xlsx,
)
from app.services.upload_docs.library_importer import (
    _rebuild_library_for_crop,
)
from app.services.upload_docs.cibrc_label_claim_normaliser import (
    normalise_cibrc_label_claim_xlsx,
)
from app.services.upload_docs.label_claim_importer import (
    _rebuild_library_for_label_claim,
)
from app.services.upload_docs.label_claim_composer import (
    _format_decimal,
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
    expand_slash_alternates: bool = False,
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

    `expand_slash_alternates` (2026-12-12): for catalogs where Cosh
    curators pack multiple aliases into one entry separated by "/",
    e.g. "Potassium sulphate / Sulphate of potash / N:P:K(00:00:50)",
    also add each side as an accepted alias so the SE file can carry
    any single form. Pass 5.5's `_slash_alternates` already does this
    at match time; this flag pre-expands at catalog-build time so
    Pass 5 (flat set membership) gets the same treatment.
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
            if expand_slash_alternates and "/" in name:
                for alt in name.split("/"):
                    alt = alt.strip()
                    if alt:
                        out.add(alt)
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
            db, "common_names_of_inputs",
            expand_npk_aliases=True, expand_slash_alternates=True,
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


async def _upload_label_claim_doc(
    *,
    file: UploadFile,
    db: AsyncSession,
    current_user: User,
    doc_type: str,
    s3_folder_slug: str,
    default_filename: str,
):
    """Chemistry-agnostic CIBRC Label Claim xlsx uploader. Shared by
    the insecticide + fungicide (+ future herbicide/acaricide) endpoints.

    Single-shot:
      1. Supersedes current UPLOADED row for (doc_type, crop=NULL).
      2. Stores original to S3.
      3. Runs the (chemistry-agnostic) normaliser → report + norm xlsx.
      4. Stores normalised to S3.
      5. Writes UploadedDocument row.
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
            db, "common_names_of_inputs",
            expand_npk_aliases=True, expand_slash_alternates=True,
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
        normalised_bytes, report = normalise_cibrc_label_claim_xlsx(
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
        file.filename or default_filename,
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    orig_res = await upload_to_s3(
        orig_wrapper, folder=f"upload-docs/{s3_folder_slug}/original",
        allowed_types={"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
        max_size_bytes=MAX_XLSX_SIZE,
    )
    base = (file.filename or default_filename).rsplit(".", 1)[0]
    norm_wrapper = _BytesUpload(
        normalised_bytes,
        f"{base}_normalised.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    norm_res = await upload_to_s3(
        norm_wrapper, folder=f"upload-docs/{s3_folder_slug}/normalised",
        allowed_types={"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
        max_size_bytes=MAX_XLSX_SIZE,
    )

    # Supersede the current UPLOADED row (crop_cosh_id IS NULL).
    current = (await db.execute(
        select(UploadedDocument).where(
            UploadedDocument.doc_type == doc_type,
            UploadedDocument.crop_cosh_id.is_(None),
            UploadedDocument.status == STATUS_UPLOADED,
        )
    )).scalars().first()
    if current is not None:
        current.status = STATUS_SUPERSEDED
    latest_version = (await db.execute(
        select(UploadedDocument.version).where(
            UploadedDocument.doc_type == doc_type,
            UploadedDocument.crop_cosh_id.is_(None),
        ).order_by(desc(UploadedDocument.version)).limit(1)
    )).scalar_one_or_none()
    next_version = (latest_version or 0) + 1

    row = UploadedDocument(
        doc_type=doc_type,
        crop_cosh_id=None,
        version=next_version,
        status=STATUS_UPLOADED,
        uploaded_by_user_id=current_user.id,
        uploaded_at=datetime.now(timezone.utc),
        original_filename=file.filename or default_filename,
        original_s3_url=orig_res["url"],
        normalised_s3_url=norm_res["url"],
        report_json=report,
        summary_json=report.get("summary", {}),
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _doc_out(row)


@router.post("/admin/upload-docs/label-claim-insecticide", status_code=201)
async def upload_label_claim_insecticide(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Upload a new CIBRC Insecticides Label Claim xlsx."""
    return await _upload_label_claim_doc(
        file=file, db=db, current_user=current_user,
        doc_type=DOC_TYPE_LABEL_CLAIM_INSECTICIDE,
        s3_folder_slug="label-claim-insecticide",
        default_filename="cibrc_insecticides.xlsx",
    )


@router.get("/admin/upload-docs/label-claim-fungicide")
async def list_label_claim_fungicide_docs(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sa(current_user)
    rows = (await db.execute(
        select(UploadedDocument).where(
            UploadedDocument.doc_type == DOC_TYPE_LABEL_CLAIM_FUNGICIDE,
            UploadedDocument.status == STATUS_UPLOADED,
        ).order_by(UploadedDocument.uploaded_at.desc())
    )).scalars().all()
    return [_doc_out(d) for d in rows]


@router.get("/admin/upload-docs/label-claim-fungicide/history")
async def list_label_claim_fungicide_history(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sa(current_user)
    rows = (await db.execute(
        select(UploadedDocument).where(
            UploadedDocument.doc_type == DOC_TYPE_LABEL_CLAIM_FUNGICIDE,
        ).order_by(desc(UploadedDocument.version))
    )).scalars().all()
    return [_doc_out(d) for d in rows]


@router.post("/admin/upload-docs/label-claim-fungicide", status_code=201)
async def upload_label_claim_fungicide(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Upload a new CIBRC Fungicides Label Claim xlsx.

    Same shape as the Insecticides upload — parallel doc_type, parallel
    S3 folder. The normaliser is chemistry-agnostic.
    """
    return await _upload_label_claim_doc(
        file=file, db=db, current_user=current_user,
        doc_type=DOC_TYPE_LABEL_CLAIM_FUNGICIDE,
        s3_folder_slug="label-claim-fungicide",
        default_filename="cibrc_fungicides.xlsx",
    )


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

@router.post("/admin/cibrc-label-claim/re-resolve-unmatched-pests")
async def re_resolve_unmatched_pests(
    chemistry_class: str | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """2026-12-11 — Re-run the pest-name resolver on CIBRC Label Claim
    rows that currently have pest_cosh_id=NULL. Lets the SE iterate on
    the pest alias / token / normaliser rules without re-uploading the
    CIBRC xlsx each time.

    Optional `chemistry_class` query param scopes the re-resolve to
    one chemistry (INSECTICIDE / FUNGICIDE / …). Default = all.

    Response: `{before, after, newly_resolved, remaining, sample}`.
    `sample` lists up to 20 (raw, cosh_id) pairs we just fixed so the
    SE can eyeball before/after without trawling the full list.
    """
    _require_sa(current_user)

    from app.services.upload_docs.label_claim_importer import (
        _build_biological_name_lookup, _resolve_by_tokens,
    )
    bio_name_lookup = await _build_biological_name_lookup(db)

    q = select(CibrcLabelClaimPractice).where(
        CibrcLabelClaimPractice.pest_cosh_id.is_(None),
    )
    if chemistry_class:
        q = q.where(
            CibrcLabelClaimPractice.chemistry_class == chemistry_class.upper(),
        )
    rows = (await db.execute(q)).scalars().all()
    before = len(rows)

    newly_resolved: list[tuple[str, str]] = []
    for row in rows:
        new_id = _resolve_by_tokens(row.pest_name_raw, bio_name_lookup)
        if new_id:
            row.pest_cosh_id = new_id
            newly_resolved.append((row.pest_name_raw or "", new_id))

    await db.commit()
    remaining = before - len(newly_resolved)
    return {
        "before_unmatched": before,
        "after_unmatched": remaining,
        "newly_resolved": len(newly_resolved),
        "sample": newly_resolved[:20],
    }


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
    elif doc.doc_type in (
        DOC_TYPE_LABEL_CLAIM_INSECTICIDE, DOC_TYPE_LABEL_CLAIM_FUNGICIDE,
    ):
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
            practices: [{...the row...}]
          }]
        }

    2026-12-11 — Timing axis dropped. Library is now a read-only
    reference (compose path removed, moved into the advisory
    surfaces' in-Timeline "+ Add Practice" menu). With no compose
    action, the (problem, timing) grouping was noise; practices are
    now deduped across BOTH stage AND timing within each problem.

    2026-12-04: stage axis dropped per user call ("the moment the SE
    sees multiple stages, he might panic"). First-seen wins on
    dedup — SQL sorts rows by stage life-cycle order (SEEDLING →
    VEGETATIVE → REPRODUCTIVE), then by timing (ascending by first
    numeric), so the earliest-stage + earliest-timing representative
    is kept. Returns empty `problems` list if the crop isn't
    published.
    """
    await _assert_can_view_client_advisory(db, current_user.id, client_id)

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

    from app.services.i18n_cosh import resolve_names_by_cosh_id
    name_by_id = await resolve_names_by_cosh_id(db, [crop_cosh_id], "en")

    def _sig(r: SpecificProblemPractice) -> tuple:
        # Dedup signature — no timing component, so the same molecule
        # recommended across multiple timings collapses to one row.
        return (
            (r.l2 or "").strip().lower(),
            (r.common_name_of_input or "").strip().lower(),
            (r.dosage_qty or "").strip(),
            (r.dosage_unit or "").strip().lower(),
            (r.l0 or "").strip(),
            (r.general_information or "").strip().lower(),
        )

    problems: dict = {}
    for r in rows:
        p = problems.setdefault(r.problem_name, {
            "name": r.problem_name, "practices": [], "_seen_sigs": set(),
        })
        sig = _sig(r)
        if sig in p["_seen_sigs"]:
            continue
        p["_seen_sigs"].add(sig)
        p["practices"].append(_practice_out(r))

    return {
        "crop": {
            "cosh_id": crop_cosh_id,
            "name_en": name_by_id.get(crop_cosh_id) or crop_cosh_id,
        },
        "problems": [
            {"name": p["name"], "practices": p["practices"]}
            for p in problems.values()
        ],
    }


@router.get("/client/{client_id}/advisory-library/{crop_cosh_id}/label-claim-chips")
async def cp_library_label_claim_chips(
    client_id: str,
    crop_cosh_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Per-library-row Label Claim relevance chips for one crop's
    advisory library.

    Response: ``{chips: {<library_row_id>: "CROP" | "CROP_GROUP"}}``.
    Library browse views don't carry a pest context — the chip answers
    the regulatory-scope question only (approved for THIS crop vs a
    related crop in the same family). Rows with no match are omitted.
    """
    await _assert_can_view_client_advisory(db, current_user.id, client_id)
    rows = (await db.execute(
        select(SpecificProblemPractice).where(
            SpecificProblemPractice.crop_cosh_id == crop_cosh_id,
        )
    )).scalars().all()
    # Resolve each row's problem_name → pest_cosh_id via text match
    # against LC pest_name_raw for the same crop. Library rows store
    # the problem as free text ("Tomato - Fruit Borer"); LC stores the
    # same shape (with case variants) and carries pest_cosh_id. Case-
    # insensitive + whitespace-collapsed match is enough — both sides
    # already share the "{crop} - {pest}" convention.
    lc_pest_rows = (await db.execute(
        select(
            CibrcLabelClaimPractice.pest_name_raw,
            CibrcLabelClaimPractice.pest_cosh_id,
        ).where(
            CibrcLabelClaimPractice.crop_cosh_id == crop_cosh_id,
            CibrcLabelClaimPractice.pest_cosh_id.isnot(None),
        ).distinct()
    )).all()

    def _norm_problem(s):
        return " ".join((s or "").lower().split())

    pest_cosh_by_problem: dict[str, str] = {}
    for pest_name, pest_cosh in lc_pest_rows:
        key = _norm_problem(pest_name)
        if key and key not in pest_cosh_by_problem:
            pest_cosh_by_problem[key] = pest_cosh

    # SpecificProblemPractice has no common_name_cosh_id — the agri-
    # team xlsx ingest only stores the text form. Match via name only.
    molecules = [
        {
            "key": r.id,
            "cosh_ref": None,
            "value": r.common_name_of_input,
            "pest_cosh_id": pest_cosh_by_problem.get(_norm_problem(r.problem_name)),
        }
        for r in rows
    ]
    from app.services.upload_docs.label_claim_relevance import (
        label_claim_relevance_for_library_rows,
    )
    chips = await label_claim_relevance_for_library_rows(
        db, crop_cosh_id=crop_cosh_id, molecules=molecules,
    )
    return {"chips": chips}


from pydantic import BaseModel



class _LabelClaimToTimelineComposePayload(BaseModel):
    """LC → CCA Timeline (2026-12-11). Destination Timeline is given
    via the URL path; payload just carries the picked LC library ids.
    No group_type — CCA Timeline practices are always composed as
    standalone; SE builds Relations after via the Timeline's own
    `+ Add Relation` modal (which supports chained/complex expressions
    beyond OR/AND)."""
    library_ids: list[str]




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
    db: AsyncSession, *,
    client_id: str, timeline_id: str, library_ids: list[str],
) -> dict:
    """Parent-agnostic LC → Timeline composer. Caller validates
    parent ownership + Timeline-belongs-to-parent before calling.

    2026-12-11 — Brand auto-attach ported from the old browse-flow
    composer (`label_claim_composer.compose_from_label_claim`) so the
    in-Timeline flow preserves the same brand resolution UX:
      - exactly one brand matches → auto-attached (is_brand_locked
        respects client.lock_recommended_brands for RECOMMENDED source)
      - multiple brands → row surfaces in `needs_brand_choice` so the
        frontend can prompt the SE to pick one
      - zero matches → left unbranded, SE resolves later via the
        practice's brand-chip UI
    """
    from app.modules.advisory.models import (
        Element as _Element,
        Practice as _Practice,
    )
    from app.modules.clients.models import Client as _Client
    from app.services.own_brand_matcher import (
        attach_brand_to_practice, match_brands_for_practice,
    )
    from app.services.upload_docs.sp_composer import (
        _build_ai_lookup_for_common_names, _build_cosh_lookups,
        _normalize_ai_text,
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

    # Brand resolution prelude (ported from the old browse-flow
    # composer). Built once per batch — ai_lookup is keyed on the
    # distinct common_name_cosh_ids present in the picked LC rows,
    # cosh_lookups carries formulation name → cosh_id. lock_recommended
    # mirrors the client's toggle that decides whether RECOMMENDED-
    # source brand attaches lock the practice.
    cn_cosh_ids_for_ai: set[str] = set()
    for lib in lib_rows:
        if lib.common_name_cosh_id:
            cn_cosh_ids_for_ai.add(lib.common_name_cosh_id)
    chemistry_class = lib_rows[0].chemistry_class if lib_rows else "INSECTICIDE"
    l2_type_for_batch = _CHEMISTRY_TO_L2.get(
        chemistry_class, "CHEMICAL_PESTICIDES",
    )
    ai_lookup = await _build_ai_lookup_for_common_names(
        db, cn_cosh_ids_for_ai, l2_type=l2_type_for_batch,
    )
    cosh_lookups = await _build_cosh_lookups(db)
    lock_recommended = bool((await db.execute(
        select(_Client.lock_recommended_brands).where(_Client.id == client_id)
    )).scalar_one_or_none())

    composed: list[dict] = []
    duplicates: list[dict] = []
    needs_brand_choice: list[dict] = []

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

        # Brand auto-attach — mirror of the old browse-flow composer.
        cn_cosh_id = lib.common_name_cosh_id
        ai_text = _normalize_ai_text(lib.ai_concentration)
        form_text = (lib.formulation_type or "").strip().lower()
        ai_cosh_id = (
            ai_lookup.get((cn_cosh_id or "", ai_text))
            if (cn_cosh_id and ai_text) else None
        )
        form_cosh_id = (
            cosh_lookups.get("formulation", {}).get(form_text)
            if form_text else None
        )
        brand_matches = await match_brands_for_practice(
            db,
            client_id=client_id,
            l2_type=l2_type,
            common_name_cosh_id=cn_cosh_id,
            ai_cosh_id=ai_cosh_id,
            formulation_cosh_id=form_cosh_id,
        )
        if len(brand_matches) == 1:
            await attach_brand_to_practice(
                db, practice=practice, brand=brand_matches[0],
                lock_recommended=lock_recommended,
            )
        elif len(brand_matches) > 1:
            needs_brand_choice.append({
                "practice_id": practice.id,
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
                    for m in brand_matches
                ],
            })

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
        "needs_brand_choice": needs_brand_choice,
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
        db, client_id=client_id, timeline_id=timeline_id,
        library_ids=payload.library_ids,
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
        db, client_id=client_id, timeline_id=timeline_id,
        library_ids=payload.library_ids,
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
        db, client_id=client_id, timeline_id=timeline_id,
        library_ids=payload.library_ids,
    )


# ── CHA Advisory Library → SpRec Timeline composer (2026-12-11 PM) ───
#
# Restoring an in-Timeline route to the SA Advisory Library (CHA
# content) now that the Timeline-band brittleness is gone. The old
# browse-flow compose at `/advisory-library/compose` resolved
# destinations via (crop, pest, timeline_band) — unreliable once SEs
# renamed Timelines. The new route operates on real Timeline IDs:
# the SE stands in a SpRec Timeline, picks library practices via the
# "+ Add Practice → Add from Library" menu item, and the modal
# already knows which (crop, pest, Timeline) to compose into.
#
# Payload: {library_practice_ids: [...]} — the SpecificProblemPractice
# ids the SE picked. Caller validates these are for the SpRec's crop
# before offering them; server re-validates belt-and-suspenders.
# Response mirrors the Package Library composer shape:
#   {composed, duplicates, needs_brand_choice, timeline_id}


class _AdvisoryLibraryToTimelineComposePayload(BaseModel):
    """CHA Advisory Library → SpRec Timeline (2026-12-11). Destination
    Timeline is given via the URL path; payload carries the picked
    SpecificProblemPractice ids. No group_type — SpRec Timeline
    practices are composed as standalone; SE wires Relations after via
    the Timeline's own `+ Add Relation` modal (unified grouping model
    with CCA/QA, per 2026-12-11 retirement of OR/AND quick-compose).
    """
    library_practice_ids: list[str]


@router.post(
    "/client/{client_id}/sp-recommendations/{sp_id}/timelines/{timeline_id}/advisory-library/compose",
    status_code=201,
)
async def cp_compose_advisory_library_to_sp_timeline(
    client_id: str, sp_id: str, timeline_id: str,
    payload: _AdvisoryLibraryToTimelineComposePayload,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Compose picked SA Advisory Library practices as standalone
    Practices on the chosen SpRec Timeline.

    Caller (CA Portal in-Timeline picker) already filtered by crop +
    problem; server re-validates each library row belongs to the
    SpRec's crop. Rows for a different crop are silently dropped
    (reported as a count in the response later if we need it; for
    now the row just doesn't compose — mirror of how LC-row-not-
    found is handled).

    Brand auto-attach + needs_brand_choice applied to Input practices
    whose common_name_cosh_id resolves — same shape the LC composer
    uses. Non-Input / GI practices just compose without brand step.

    Dedup against the destination Timeline's existing Practices via
    the same (l0_lower, common_name_lower, dosage, dosage_unit_lower)
    signature the Package Library + LC composers use.
    """
    from app.modules.advisory.router import _assert_can_edit_client_advisory
    from app.modules.advisory.models import (
        Element as _Element, Practice as _Practice, PracticeL0,
        SPRecommendation as _SPRec, Timeline as _Timeline,
    )
    from app.modules.clients.models import Client as _Client
    from app.services.own_brand_matcher import (
        attach_brand_to_practice, match_brands_for_practice,
    )
    from app.services.upload_docs.sp_composer import (
        _build_ai_lookup_for_common_names, _build_cosh_lookups,
        _build_l2_common_name_lookup, _make_elements_for_practice,
        _normalize_ai_text, _resolve_l1_l2,
    )
    from collections import defaultdict
    from sqlalchemy import func as _func

    # library-row L0 text ("Input", "Non-Input", "General Information")
    # → PracticeL0 enum so _resolve_l1_l2 can scope L1/L2 candidates.
    _L0_TEXT_MAP = {
        "input": PracticeL0.INPUT,
        "non-input": PracticeL0.NON_INPUT,
        "general information": PracticeL0.INSTRUCTION,
        "media": PracticeL0.MEDIA,
    }

    await _assert_can_edit_client_advisory(db, current_user.id, client_id)
    if not payload.library_practice_ids:
        raise HTTPException(
            status_code=422,
            detail={"code": "no_picks", "message": "At least one library_practice_id is required."},
        )

    # Validate SpRec ownership + fetch crop for row-level filtering.
    sp = (await db.execute(
        select(_SPRec).where(
            _SPRec.id == sp_id,
            _SPRec.client_id == client_id,
        )
    )).scalar_one_or_none()
    if sp is None:
        raise HTTPException(
            status_code=404,
            detail="SpRec not found or doesn't belong to this client.",
        )
    # Validate Timeline belongs to the SpRec.
    tl = (await db.execute(
        select(_Timeline).where(
            _Timeline.id == timeline_id,
            _Timeline.sp_recommendation_id == sp_id,
        )
    )).scalar_one_or_none()
    if tl is None:
        raise HTTPException(
            status_code=404,
            detail="Timeline not found on this SpRec.",
        )

    # Pull library rows — scope to the SpRec's crop so a stray id from
    # another tab/crop can't sneak in.
    lib_rows = (await db.execute(
        select(SpecificProblemPractice).where(
            SpecificProblemPractice.id.in_(payload.library_practice_ids),
            SpecificProblemPractice.crop_cosh_id == sp.crop_cosh_id,
        )
    )).scalars().all()
    lib_by_id = {r.id: r for r in lib_rows}

    # Build the dedup map for the destination Timeline.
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
            (pe.get("COMMON_NAME") or pe.get("ITK_NAME") or "").strip().lower(),
            (pe.get("DOSAGE") or "").strip(),
            (pe.get("DOSAGE_UNIT") or "").strip().lower(),
            (pe.get("INSTRUCTIONS") or "").strip().lower(),
        )

    existing_keys: dict[tuple, str] = {}
    for p in existing_prs:
        k = _dedup_key_from_existing(p)
        if k not in existing_keys:
            existing_keys[k] = p.id

    def _dedup_key_from_lib(lib: SpecificProblemPractice) -> tuple:
        return (
            (lib.l0 or "").strip().lower(),
            (lib.common_name_of_input or "").strip().lower(),
            (lib.dosage_qty or "").strip(),
            (lib.dosage_unit or "").strip().lower(),
            (lib.general_information or lib.instructions or "").strip().lower(),
        )

    # Build name→cosh lookups once per compose for element resolution.
    cn_cosh_ids_for_ai: set[str] = set()
    # SpecificProblemPractice doesn't carry common_name_cosh_id as a
    # column — it stores the TEXT name, and Element resolution happens
    # in _make_elements_for_practice via cosh_lookups. For brand attach
    # we need the cosh_id upfront: look it up per-row below.
    cosh_lookups = await _build_cosh_lookups(db)

    # Resolve L0/L1/L2 ids per distinct triple via sp_composer's
    # TAXONOMY-backed resolver (sync). Cache so we don't repeat work
    # for library rows sharing the same taxonomy triple.
    triples: set[tuple[str, str, str]] = set()
    for lib in lib_rows:
        triples.add((
            (lib.l0 or "").strip(),
            (lib.l1 or "").strip(),
            (lib.l2 or "").strip(),
        ))

    resolved_triple: dict[tuple[str, str, str], tuple[Optional[str], Optional[str], Optional[str]]] = {}
    for l0_text, l1_label, l2_label in triples:
        l0_enum = _L0_TEXT_MAP.get(l0_text.lower())
        if l0_enum is None:
            resolved_triple[(l0_text, l1_label, l2_label)] = (None, None, None)
            continue
        try:
            l1_id, l2_id = _resolve_l1_l2(l0_enum, l1_label, l2_label)
        except Exception:
            l1_id, l2_id = None, None
        resolved_triple[(l0_text, l1_label, l2_label)] = (
            l0_enum.value, l1_id, l2_id,
        )

    # Pre-build the L2 → common-name options map. The builder takes a
    # SET of l2_ids (NOT a single id — iterating a str yields chars
    # and the output map ends up keyed on individual characters,
    # which blows up in _resolve_common_name_for_l2 later).
    distinct_l2_ids: set[str] = {
        l2_id for _, _, l2_id in resolved_triple.values() if l2_id
    }
    l2_common_name_options_by_l2 = await _build_l2_common_name_lookup(
        db, distinct_l2_ids,
    )

    # Resolve common_name text → cosh_id for every row's common_name
    # (via cosh_lookups). Collect for ai_lookup build too.
    cn_text_to_cosh: dict[str, str] = {}
    for lib in lib_rows:
        text = (lib.common_name_of_input or "").strip().lower()
        if not text:
            continue
        cn_id = cosh_lookups.get("common_name", {}).get(text)
        if cn_id:
            cn_text_to_cosh[text] = cn_id
            cn_cosh_ids_for_ai.add(cn_id)

    # Per-L2 ai_lookup — union across all l2s in the batch.
    ai_lookup: dict[tuple[str, str], str] = {}
    for _, _, l2_id in resolved_triple.values():
        if not l2_id:
            continue
        ai_lookup.update(await _build_ai_lookup_for_common_names(
            db, cn_cosh_ids_for_ai, l2_type=l2_id,
        ))

    lock_recommended = bool((await db.execute(
        select(_Client.lock_recommended_brands).where(_Client.id == client_id)
    )).scalar_one_or_none())

    # Materialise destination Practices.
    next_order = (await db.execute(
        select(_func.coalesce(_func.max(_Practice.display_order), 0))
        .where(_Practice.timeline_id == timeline_id)
    )).scalar() or 0

    composed: list[dict] = []
    duplicates: list[dict] = []
    needs_brand_choice: list[dict] = []

    for lib_id in payload.library_practice_ids:
        lib = lib_by_id.get(lib_id)
        if lib is None:
            continue
        key = _dedup_key_from_lib(lib)
        if key in existing_keys:
            duplicates.append({
                "library_id": lib_id,
                "common_name": lib.common_name_of_input
                    or lib.general_information
                    or "(blank)",
                "existing_practice_id": existing_keys[key],
            })
            continue
        next_order += 1
        triple_key = (
            (lib.l0 or "").strip(),
            (lib.l1 or "").strip(),
            (lib.l2 or "").strip(),
        )
        l0_id, l1_id, l2_id = resolved_triple.get(
            triple_key, (None, None, None),
        )

        practice = _Practice(
            timeline_id=timeline_id,
            l0_type=l0_id or lib.l0,
            l1_type=l1_id or lib.l1,
            l2_type=l2_id or lib.l2,
            display_order=next_order,
            source="ADVISORY_LIBRARY",
        )
        db.add(practice)
        await db.flush()

        # Elements via the existing library-row → Element builder.
        l2_cn_opts = l2_common_name_options_by_l2.get(l2_id or "", [])
        new_els = _make_elements_for_practice(
            lib, l2_id, cosh_lookups, ai_lookup, l2_cn_opts,
        )
        for el in new_els:
            el.practice_id = practice.id
            db.add(el)

        # Brand auto-attach for Input rows with a resolvable common_name.
        cn_text = (lib.common_name_of_input or "").strip().lower()
        cn_cosh_id = cn_text_to_cosh.get(cn_text) if cn_text else None
        if cn_cosh_id and l2_id:
            ai_text = _normalize_ai_text(lib.ai_concentration)
            form_text = (lib.formulation_type or "").strip().lower()
            ai_cosh_id = (
                ai_lookup.get((cn_cosh_id, ai_text))
                if ai_text else None
            )
            form_cosh_id = (
                cosh_lookups.get("formulation", {}).get(form_text)
                if form_text else None
            )
            brand_matches = await match_brands_for_practice(
                db,
                client_id=client_id,
                l2_type=l2_id,
                common_name_cosh_id=cn_cosh_id,
                ai_cosh_id=ai_cosh_id,
                formulation_cosh_id=form_cosh_id,
            )
            if len(brand_matches) == 1:
                await attach_brand_to_practice(
                    db, practice=practice, brand=brand_matches[0],
                    lock_recommended=lock_recommended,
                )
            elif len(brand_matches) > 1:
                needs_brand_choice.append({
                    "practice_id": practice.id,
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
                        for m in brand_matches
                    ],
                })

        composed.append({
            "library_id": lib_id,
            "practice_id": practice.id,
            "common_name": lib.common_name_of_input
                or lib.general_information
                or "(blank)",
        })
        existing_keys[key] = practice.id

    await db.commit()
    return {
        "timeline_id": timeline_id,
        "composed": composed,
        "duplicates": duplicates,
        "needs_brand_choice": needs_brand_choice,
    }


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
    # 2026-12-13 — prepend an "All" sentinel when 2+ chemistries are
    # live. Drives the Option-A chemistry filter UX on the CP LC tab.
    if len(out) > 1:
        out.insert(0, {"value": _CHEMISTRY_CLASS_ALL, "label": "All"})
    return out


# 2026-12-13 — Chemistry filter sentinel. "ALL" means "union across
# every chemistry class present in the library" — the LC browse +
# compose modal use this for the Option-A UX (single Label Claim tab
# with a chemistry filter chip set including All).
_CHEMISTRY_CLASS_ALL = "ALL"


def _chemistry_filter(column, chemistry_class: str):
    """Returns a SQLAlchemy clause for the chemistry_class filter.
    When chemistry_class == ALL, returns TRUE so no filter applies."""
    if chemistry_class == _CHEMISTRY_CLASS_ALL:
        return True
    return column == chemistry_class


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
            _chemistry_filter(CibrcLabelClaimPractice.chemistry_class, chemistry_class),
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
            _chemistry_filter(CibrcLabelClaimPractice.chemistry_class, chemistry_class),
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
            _chemistry_filter(CibrcLabelClaimPractice.chemistry_class, chemistry_class),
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
            _chemistry_filter(CibrcLabelClaimPractice.chemistry_class, chemistry_class),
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


# ── LC crop-family map (2026-12-12) ──────────────────────────────────
#
# Addresses the Chilli-vs-Capsicum (34× asymmetry) kind of situation —
# pesticide manufacturers register CIBRC Label Claims per crop
# common-name, so biologically-related crops end up with wildly
# different coverage. SE should be able to see the whole family's
# LC rows when authoring for any single member, with a "approved for
# <source crop>" chip so provenance stays honest.
#
# Lists are hand-curated per user call 2026-12-12 — SE explicitly
# rejected the Solanaceous grouping (tomato/chilli/potato etc.) as
# controversial. If an authority ever objects to a specific pairing,
# drop that crop from the family in one dict edit.
#
# Keys are family names; values are {cosh_id: display_name} (display
# only for readability + debugging; the lookup uses cosh_id).
_LC_CROP_FAMILIES: dict[str, dict[str, str]] = {
    "cucurbits": {
        "578bf0bf-6379-429e-b6eb-dd9e6792a13e": "Ash Gourd",
        "84f3cbe8-4e10-4051-a9a0-21e05c0098fc": "Bitter Gourd",
        "1a2133af-d003-418a-814b-94603a5337ec": "Bottle Gourd",
        "e8cae126-4f50-47ab-bb15-96eaa702fc55": "Ridge Gourd",
        "8dfc7ec8-7e8a-4564-8dfa-71fd874fbacc": "Snake Gourd",
        "300b8897-9d5c-4425-a83b-5d994c11b6da": "Ivy Gourd",
        "95d70c63-f984-4a84-8d35-3c6603fa23e5": "Pointed gourd",
        "bf5ef6c8-1f42-43a6-b501-cac956524c48": "Pumpkin",
        "0f3fec90-d0a4-4c6d-8117-234cf8a9099d": "Cucumber",
        "7098ec28-ac10-4766-907f-62d934a54ded": "Gherkin",
        "5fe12037-67df-4781-964d-62d163f4970a": "Watermelon",
        "39ca3d42-42c4-4903-b151-81f185e692e7": "Muskmelon",
    },
    "crucifers": {
        "f40a31b5-d733-4d37-9384-3b8b5ea5b100": "Mustard",
        "61930dda-78ad-4a82-ba01-3165e46c9860": "Cabbage",
        "2aae4bb6-46d0-40b6-8dbb-ce1ffe99d6f8": "Cauliflower",
        "5cab6011-94a9-4fbc-8aee-782a2285e414": "Radish",
        "68e33826-3d6e-40b5-a239-272e58296d7b": "Turnip",
        "3e5f9bd2-e27b-4b74-9c9f-46e75a87c27d": "Knol Khol",
    },
    "citrus": {
        "f66c1866-4eb5-472b-83ec-9c75c0fc453d": "Mandarin",
        "775d0d01-f77b-40e0-8ba1-f5b9650f8d7e": "Lemon",
        "ad8bdd55-a6f2-4ecd-95be-6fb288ae266d": "Orange",
        "44de300f-2afd-4e1a-ba46-ccd4f8f06f3d": "Acid Lime",
    },
    "capsicum": {
        "460cbefe-d49d-4cf7-ae9a-9bf224f1510b": "Chilli",
        "f50d4064-6e3e-4736-90cf-1deb4781b6c1": "Capsicum",
    },
}

# Inverse lookup — populated once at import time.
_FAMILY_BY_CROP_ID: dict[str, str] = {
    cosh_id: family
    for family, members in _LC_CROP_FAMILIES.items()
    for cosh_id in members
}


@router.get("/client/{client_id}/advisory-library/label-claim/by-crop-group")
async def cp_label_claim_by_crop_group(
    client_id: str,
    crop_cosh_id: str,
    chemistry_class: str = CHEMISTRY_CLASS_INSECTICIDE,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """CropGroup-level view (2026-12-12) — rows for every crop in
    the picked crop's family. Addresses regulatory asymmetry where
    pesticide manufacturers register label claims per crop-common-name
    (e.g., Chilli has 269 LC rows, Capsicum has 8, both same species).

    Returns an empty list if the picked crop isn't in any family —
    SE sees the "no related-crop coverage" empty state. Each row
    carries `crop_cosh_id`, `crop_name_raw`, AND `pest_name_raw` so
    the picker can render both chips per row.

    Response shape is the same `_label_claim_row_out` as the other
    two views, plus a header dict naming the family + the member
    list so the SE can see the scope they're browsing.
    """
    await _assert_can_view_client_advisory(db, current_user.id, client_id)
    family = _FAMILY_BY_CROP_ID.get(crop_cosh_id)
    if family is None:
        return {"family": None, "members": [], "rows": []}
    family_ids = list(_LC_CROP_FAMILIES[family].keys())
    rows = (await db.execute(
        select(CibrcLabelClaimPractice)
        .where(
            _chemistry_filter(CibrcLabelClaimPractice.chemistry_class, chemistry_class),
            CibrcLabelClaimPractice.crop_cosh_id.in_(family_ids),
        )
        .order_by(
            CibrcLabelClaimPractice.common_name_of_input,
            CibrcLabelClaimPractice.crop_name_raw,
            CibrcLabelClaimPractice.pest_name_raw,
            CibrcLabelClaimPractice.source_row,
            CibrcLabelClaimPractice.expansion_index,
        )
    )).scalars().all()
    return {
        "family": family,
        "members": [
            {"cosh_id": cid, "name": name}
            for cid, name in _LC_CROP_FAMILIES[family].items()
        ],
        "rows": [_label_claim_row_out(r) for r in rows],
    }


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
    """Phase 5 Chunk C — upload / replace the image for a brand in
    this Client's library (Own Brand OR Recommended Brand, 2026-12-11).
    One image per (client, brand_cosh_id): re-upload overwrites, S3
    object of the previous image is NOT removed (snapshot references
    may still need it).

    URL path says `own-brands` for historical reasons — widened
    2026-12-11 to also accept Recommended Brands so SE can upload an
    image for brands the client advocates but doesn't manufacture.
    Images live in a single `client_brand_images` table keyed only on
    `(client, brand_cosh_id)`; brand-type is enforced at write time.

    Caps + MIME match the Nov-26 Practice-level pattern: 5 MB, JPEG /
    PNG / WebP / GIF. Gated by `_assert_can_edit_client_advisory`.

    Validation: the brand must be on this Client's list — EITHER
    its manufacturer is linked (Own Brand) OR it has an explicit
    `client_recommended_brands` row. Blocks stray cosh_ids.
    """
    from app.modules.advisory.router import _assert_can_edit_client_advisory
    from app.modules.clients.models import (
        ClientBrandImage, ClientCoshManufacturer, ClientRecommendedBrand,
    )
    from app.modules.media.router import IMAGE_CONTENT_TYPES, upload_to_s3
    from app.modules.orders.models import BrandLookupCache

    await _assert_can_edit_client_advisory(db, current_user.id, client_id)

    # Validate brand is on this Client's list — Own OR Recommended.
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
    is_own = mfr_id in linked_mfr_ids
    is_recommended = False
    if not is_own:
        is_recommended = (await db.execute(
            select(ClientRecommendedBrand.id).where(
                ClientRecommendedBrand.client_id == client_id,
                ClientRecommendedBrand.brand_cosh_id == brand_cosh_id,
            ).limit(1)
        )).scalar_one_or_none() is not None
    if not (is_own or is_recommended):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "brand_not_on_client_list",
                "message": (
                    "This brand is neither on the Client's Own Brands "
                    "(manufacturer not linked) nor on the Recommended "
                    "Brands list. Link the manufacturer or add the "
                    "brand to Recommended Brands first."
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


@router.post("/client/{client_id}/brand-list/match-triplet")
async def cp_brand_list_match_triplet(
    client_id: str,
    payload: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """2026-12-28 — client-portal pre-save brand lookup for the Edit
    Practice modal (Option B, YB spec). Fires when CN+Form+AI are all
    cosh-resolved and BRAND_NAME is still empty; the modal uses the
    response to pre-fill BRAND_NAME + MANUFACTURER so the CM sees what
    will attach at Save-time BEFORE committing.

    Mirrors the exactly-1-match rule enforced server-side at save: the
    triplet `(common_name_cosh_id, ai_concentration_cosh_id,
    formulation_cosh_id)` is the brand match key; Own Brands first,
    Recommended fallback, Global Cosh last. Returns the matched brand
    row only when the chosen tier yields exactly one row. 0 or N →
    empty response (modal leaves dropdowns blank as before).

    Payload:
      {
        l2_type: str (optional — gates NPK-Dosages L2s off),
        common_name_cosh_id: str,
        ai_concentration_cosh_id: Optional[str],
        formulation_cosh_id: Optional[str],
        typed_brand: Optional[str],         # unused in Option B; reserved
        typed_manufacturer: Optional[str],  # unused in Option B; reserved
      }

    Response:
      {match_count: 0|1|N, brand_cosh_id?, brand_name?, manufacturer_cosh_id?,
       manufacturer_name?, source?: 'OWN'|'RECOMMENDED'|'COSH',
       lock_recommendation?: bool}
    """
    from app.modules.advisory.router import _assert_can_view_client_advisory
    from app.services.own_brand_matcher import match_brands_for_practice
    from app.modules.clients.models import Client as _Client

    await _assert_can_view_client_advisory(db, current_user.id, client_id)

    l2 = payload.get("l2_type")
    cn = payload.get("common_name_cosh_id")
    ai = payload.get("ai_concentration_cosh_id") or None
    form = payload.get("formulation_cosh_id") or None
    if not cn:
        return {"match_count": 0}

    matches = await match_brands_for_practice(
        db, client_id=client_id, l2_type=l2,
        common_name_cosh_id=cn, ai_cosh_id=ai,
        formulation_cosh_id=form,
    )
    if len(matches) != 1:
        return {"match_count": len(matches)}

    m = matches[0]
    source = m.get("source", "OWN")
    # Lock recommendation: OWN always locks; RECOMMENDED per client flag;
    # COSH unlocked (not curated by client). Frontend uses this to decide
    # whether to mark the brand as locked in the save body — but Practice.
    # is_brand_locked is ultimately set server-side in `_maybe_auto_attach
    # _brand_on_manual`, so this is advisory for UI display only.
    lock_rec = False
    if source == "OWN":
        lock_rec = True
    elif source == "RECOMMENDED":
        flag = (await db.execute(
            select(_Client.lock_recommended_brands).where(_Client.id == client_id)
        )).scalar_one_or_none()
        lock_rec = bool(flag)
    return {
        "match_count": 1,
        "brand_cosh_id": m.get("brand_cosh_id"),
        "brand_name": m.get("brand_name"),
        "manufacturer_cosh_id": m.get("manufacturer_cosh_id"),
        "manufacturer_name": m.get("manufacturer_name"),
        "source": source,
        "lock_recommendation": lock_rec,
    }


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
