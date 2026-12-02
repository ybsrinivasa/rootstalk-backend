"""Import published Crop Health Advisory xlsx into the
`sa_specific_problem_practice` library table.

Phase 2 Slice 2. Called by the Publish-to-CP and Unpublish-from-CP
endpoints. The invariant we maintain: for a given crop, the rows
in `sa_specific_problem_practice` always reflect the currently-
serving published document (or there are no rows for that crop if
nothing is published).

`_rebuild_library_for_crop(db, crop_cosh_id)`:
  1. Wipe all library rows for this crop.
  2. Find the current published doc for this crop (newest row where
     uploaded_documents.published_at IS NOT NULL).
  3. If one exists, fetch its normalised xlsx from S3, parse,
     insert one library row per data line.

Idempotent — call it any time; it re-derives from the source of truth.
"""
from __future__ import annotations

import io
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.request import urlopen

from openpyxl import load_workbook
from sqlalchemy import delete, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.upload_docs.models import (
    DOC_TYPE_CROP_HEALTH_ADVISORY,
    SpecificProblemPractice,
    UploadedDocument,
)
from app.services.upload_docs.crop_health_normaliser import (
    COL_AI_CONC, COL_AND_GROUP, COL_APPLICATION_METHOD, COL_COMMON_NAME,
    COL_CROP, COL_DOSAGE_QTY, COL_DOSAGE_UNIT, COL_FORMULATION,
    COL_GENERAL_INFO, COL_INSTRUCTIONS, COL_L0, COL_L1, COL_L2,
    COL_OR_GROUP, COL_PROBLEM, COL_STAGE, COL_TIMING, NOTES_COL,
)


def _s(v: Any) -> Optional[str]:
    """Coerce xlsx cell value to a stripped string, or None if empty."""
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _i(v: Any) -> int:
    """Coerce OR/AND group values to int; 0 for empty/invalid.
    SE convention: 0 = standalone, no group."""
    if v is None or v == "":
        return 0
    try:
        return int(float(v))
    except (ValueError, TypeError):
        return 0


def parse_normalised_xlsx(raw: bytes) -> list[dict]:
    """Parse the normalised xlsx into a list of {col: value} dicts,
    one per data row. Returns empty list if the file has no data
    rows. Preserves source Excel row numbers (1-indexed, header at
    row 1) as `_source_row`.
    """
    wb = load_workbook(io.BytesIO(raw), data_only=True)
    ws = wb.active
    if ws is None or ws.max_row < 2:
        return []
    headers = [c.value for c in ws[1]]
    out: list[dict] = []
    for row_idx, raw_row in enumerate(
        ws.iter_rows(min_row=2, values_only=True), start=2,
    ):
        row = {headers[i]: v for i, v in enumerate(raw_row) if i < len(headers)}
        # Skip entirely-blank rows (openpyxl sometimes returns
        # trailing empties).
        if not any(_s(v) for v in row.values()):
            continue
        row["_source_row"] = row_idx
        out.append(row)
    return out


async def _current_published_doc(
    db: AsyncSession, crop_cosh_id: str,
) -> Optional[UploadedDocument]:
    """The one row that should drive the library for this crop: the
    most recent CROP_HEALTH_ADVISORY document for this crop with
    published_at set. Returns None if nothing is currently published.
    """
    return (await db.execute(
        select(UploadedDocument).where(
            UploadedDocument.doc_type == DOC_TYPE_CROP_HEALTH_ADVISORY,
            UploadedDocument.crop_cosh_id == crop_cosh_id,
            UploadedDocument.published_at.isnot(None),
        ).order_by(desc(UploadedDocument.published_at)).limit(1)
    )).scalars().first()


async def _rebuild_library_for_crop(
    db: AsyncSession, crop_cosh_id: str,
) -> int:
    """Wipe + repopulate sa_specific_problem_practice for this crop.
    Returns the number of library rows inserted (0 if nothing is
    currently published, which is the valid "empty library" state).
    Caller is responsible for committing the transaction.
    """
    # 1. Wipe existing rows for this crop.
    await db.execute(
        delete(SpecificProblemPractice).where(
            SpecificProblemPractice.crop_cosh_id == crop_cosh_id,
        )
    )

    # 2. Find the current published doc (if any).
    doc = await _current_published_doc(db, crop_cosh_id)
    if doc is None:
        # Nothing published for this crop — library stays empty.
        # This is a valid state (e.g. SA unpublished the only version).
        return 0

    # 3. Fetch the normalised xlsx from S3 and parse.
    if not doc.normalised_s3_url:
        # Defensive: a doc was published but normalisation never
        # produced a file. Nothing to import — leave library empty.
        return 0
    raw = urlopen(doc.normalised_s3_url).read()
    parsed = parse_normalised_xlsx(raw)

    # 4. Insert library rows.
    now = datetime.now(timezone.utc)
    rows = []
    for d in parsed:
        problem = _s(d.get(COL_PROBLEM))
        if not problem:
            # Problem is the only field CP can't build the picker
            # without — skip rows that have lost it (shouldn't happen
            # with a clean normaliser output, but be defensive).
            continue
        rows.append(SpecificProblemPractice(
            source_doc_id=doc.id,
            source_row=d.get("_source_row") or 0,
            crop_cosh_id=crop_cosh_id,
            problem_name=problem[:255],
            stage=_s(d.get(COL_STAGE)),
            timing=_s(d.get(COL_TIMING)),
            or_group=_i(d.get(COL_OR_GROUP)),
            and_group=_i(d.get(COL_AND_GROUP)),
            l0=_s(d.get(COL_L0)),
            l1=_s(d.get(COL_L1)),
            l2=_s(d.get(COL_L2)),
            common_name_of_input=_s(d.get(COL_COMMON_NAME)),
            ai_concentration=_s(d.get(COL_AI_CONC)),
            formulation_type=_s(d.get(COL_FORMULATION)),
            dosage_qty=_s(d.get(COL_DOSAGE_QTY)),
            dosage_unit=_s(d.get(COL_DOSAGE_UNIT)),
            application_method=_s(d.get(COL_APPLICATION_METHOD)),
            general_information=_s(d.get(COL_GENERAL_INFO)),
            instructions=_s(d.get(COL_INSTRUCTIONS)),
            cosh_match_notes=_s(d.get(NOTES_COL)),
            created_at=now,
        ))
    db.add_all(rows)
    return len(rows)
