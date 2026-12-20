"""CP-visible Package Library endpoints.

Three browse endpoints + one composer. All client-user-auth gated
via _assert_can_view_client_advisory / _assert_can_edit_client_advisory
from the advisory module.

Design per settled 2026-12-10 (see memory
project_package_library_design_parked_2026_12_10.md):
  * Browse by crop → categories (nested) → practices.
  * Batch-select practices.
  * On insert, caller supplies destination (package_id + timeline_id)
    — picker UI shows a modal to collect those once per batch.
  * Composer dedups per the same signature library-compose has used
    on the CHA side (common_name + dosage + L0 + general_information).
"""
from __future__ import annotations

from collections import defaultdict
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.modules.advisory.models import (
    Element, Package, Practice, Timeline,
)
from app.modules.platform.models import User

from app.modules.package_library.models import (
    PackageCategory, PackageCropPractice, PackagePracticeStatus,
)


router = APIRouter(tags=["Package Library (CP)"])


# ── Helpers (reuse advisory module's auth gates lazily) ──────────────

async def _assert_view(db: AsyncSession, user_id: str, client_id: str) -> None:
    from app.modules.advisory.router import _assert_can_view_client_advisory
    await _assert_can_view_client_advisory(db, user_id, client_id)


async def _assert_edit(db: AsyncSession, user_id: str, client_id: str) -> None:
    from app.modules.advisory.router import _assert_can_edit_client_advisory
    await _assert_can_edit_client_advisory(db, user_id, client_id)


# ── Browse endpoints ─────────────────────────────────────────────────

@router.get(
    "/client/{client_id}/package-library/crops",
)
async def cp_list_package_library_crops(
    client_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Crops that have at least one ACTIVE (published) Package Library
    practice. Driven by distinct `crop_cosh_id`s on
    `sa_package_crop_practice` filtered by status=ACTIVE. Resolve
    each id to its Cosh English name for display. DRAFT-only crops
    are hidden so the picker stays clean (user call 2026-12-10 PM).
    """
    await _assert_view(db, current_user.id, client_id)
    rows = (await db.execute(
        select(PackageCropPractice.crop_cosh_id).distinct().where(
            PackageCropPractice.status == PackagePracticeStatus.ACTIVE,
        )
    )).scalars().all()
    if not rows:
        return []
    from app.services.i18n_cosh import resolve_names_by_cosh_id
    name_map = await resolve_names_by_cosh_id(db, rows, "en")
    out = [
        {"cosh_id": cid, "name_en": (name_map.get(cid) or cid)}
        for cid in rows
    ]
    out.sort(key=lambda r: r["name_en"].casefold())
    return out


@router.get(
    "/client/{client_id}/package-library/{crop_cosh_id}",
)
async def cp_get_package_library_for_crop(
    client_id: str, crop_cosh_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Full tree for this crop: categories nested + practices embedded
    under their parent category. Empty categories (no practices for
    THIS crop) are omitted from the response to keep the picker tight.

    Response shape::
      {
        crop: {cosh_id, name_en},
        categories: [
          {id, name, display_order, practices: [...],
           children: [...]}
        ]
      }
    """
    await _assert_view(db, current_user.id, client_id)

    cat_rows = (await db.execute(
        select(PackageCategory).order_by(
            PackageCategory.display_order, PackageCategory.name,
        )
    )).scalars().all()
    # ACTIVE-only — DRAFT rows stay invisible to clients. Combined
    # with the "omit categories with zero visible practices OR zero
    # non-empty children" rule in build() below, this naturally hides
    # categories that only contain DRAFT content (user call 2026-12-10
    # PM: "gate empty categories too").
    prac_rows = (await db.execute(
        select(PackageCropPractice).where(
            PackageCropPractice.crop_cosh_id == crop_cosh_id,
            PackageCropPractice.status == PackagePracticeStatus.ACTIVE,
        ).order_by(
            PackageCropPractice.display_order,
            PackageCropPractice.created_at,
        )
    )).scalars().all()

    pracs_by_cat: dict[str, list[PackageCropPractice]] = defaultdict(list)
    for p in prac_rows:
        pracs_by_cat[p.category_id].append(p)
    cats_by_parent: dict[Optional[str], list[PackageCategory]] = defaultdict(list)
    for c in cat_rows:
        cats_by_parent[c.parent_id].append(c)

    # 2026-12-20 — Pre-resolve every cosh_ref / unit_cosh_id across
    # the practices so the humanised values_summary ("60 · cm") can
    # be computed server-side in one DB roundtrip. See
    # router.py::_summarise_elements for the format spec.
    from app.modules.package_library.router import (
        _collect_cosh_ids_from_elements, _summarise_elements,
    )
    from app.services.i18n_cosh import resolve_names_by_cosh_id as _resolve
    _all_cosh_ids: set[str] = set()
    for p in prac_rows:
        _all_cosh_ids |= _collect_cosh_ids_from_elements(p.elements or {})
    _cosh_name_by_id = (
        await _resolve(db, _all_cosh_ids, "en") if _all_cosh_ids else {}
    )

    def pdict(p: PackageCropPractice) -> dict:
        return {
            "id": p.id,
            "display_order": p.display_order,
            "l0": p.l0, "l1": p.l1, "l2": p.l2,
            "common_name_of_input": p.common_name_of_input,
            "ai_concentration": p.ai_concentration,
            "formulation_type": p.formulation_type,
            "dosage_qty": p.dosage_qty, "dosage_unit": p.dosage_unit,
            "application_method": p.application_method,
            "general_information": p.general_information,
            "instructions": p.instructions,
            # 2026-12-11 — CM-authored SE-facing note; library-only,
            # doesn't travel to the composed Practice.
            "curator_note": p.curator_note,
            # 2026-12-20 — Skip summary when a flat column already
            # carries the headline content (see _practice_to_out in
            # router.py for rationale). Prevents the INPUT-practice
            # duplication YB flagged — "Carbendazim … 2 · g/L · WP ·
            # <full instructions> · 50 · Seedling Root Dip" chip on
            # top of the existing dedicated chips below.
            "values_summary": (
                None
                if (p.common_name_of_input or p.general_information)
                else _summarise_elements(p.elements or {}, _cosh_name_by_id)
            ),
        }

    def build(cat: PackageCategory) -> Optional[dict]:
        direct = [pdict(p) for p in pracs_by_cat.get(cat.id, [])]
        children = [
            x for x in (build(c) for c in cats_by_parent.get(cat.id, []))
            if x is not None
        ]
        if not direct and not children:
            return None
        return {
            "id": cat.id, "name": cat.name,
            "display_order": cat.display_order,
            "practices": direct,
            "children": children,
        }

    # Resolve crop name for the response header.
    from app.services.i18n_cosh import resolve_names_by_cosh_id
    name_map = await resolve_names_by_cosh_id(db, [crop_cosh_id], "en")
    crop_name = name_map.get(crop_cosh_id) or crop_cosh_id

    roots = [
        x for x in (build(c) for c in cats_by_parent.get(None, []))
        if x is not None
    ]
    return {
        "crop": {"cosh_id": crop_cosh_id, "name_en": crop_name},
        "categories": roots,
    }


@router.get(
    "/client/{client_id}/package-library/{crop_cosh_id}/label-claim-chips",
)
async def cp_package_library_label_claim_chips(
    client_id: str, crop_cosh_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Per-library-practice Label Claim relevance chips for one crop's
    Package Library.

    Response: ``{chips: {<library_practice_id>: "CROP" | "CROP_GROUP"}}``.
    Package Library has no pest axis so the PEST tier never fires —
    only CROP / CROP_GROUP tiers surface. Rows with no match omitted.
    """
    await _assert_view(db, current_user.id, client_id)
    rows = (await db.execute(
        select(PackageCropPractice).where(
            PackageCropPractice.crop_cosh_id == crop_cosh_id,
            PackageCropPractice.status == PackagePracticeStatus.ACTIVE,
        )
    )).scalars().all()
    molecules: list[dict] = []
    for r in rows:
        cn = (r.elements or {}).get("COMMON_NAME") or {}
        molecules.append({
            "key": r.id,
            "cosh_ref": cn.get("cosh_ref"),
            "value": cn.get("value") or r.common_name_of_input,
        })
    from app.services.upload_docs.label_claim_relevance import (
        label_claim_relevance_for_library_rows,
    )
    chips = await label_claim_relevance_for_library_rows(
        db, crop_cosh_id=crop_cosh_id, molecules=molecules,
    )
    return {"chips": chips}


# ── Composer ─────────────────────────────────────────────────────────

class ComposeIn(BaseModel):
    library_practice_ids: list[str] = Field(..., min_length=1)


class ComposeResultItem(BaseModel):
    library_id: str
    practice_id: str
    common_name: Optional[str]


class ComposeDuplicateItem(BaseModel):
    library_id: str
    common_name: Optional[str]
    existing_practice_id: str


class ComposeResult(BaseModel):
    composed: list[ComposeResultItem]
    duplicates: list[ComposeDuplicateItem]
    timeline_id: str


def _library_dedup_key(
    lib: PackageCropPractice,
) -> tuple:
    """Match the Package Library library-row to any existing Practice
    on the destination Timeline by the same signature the CHA composer
    uses — (L0, common_name_lower, dosage_qty, dosage_unit_lower,
    general_information_lower). Prevents accidental duplicate inserts
    when the SE composes the same practice twice.
    """
    return (
        (lib.l0 or "").strip().lower(),
        (lib.common_name_of_input or "").strip().lower(),
        (lib.dosage_qty or "").strip(),
        (lib.dosage_unit or "").strip().lower(),
        (lib.general_information or "").strip().lower(),
    )


async def _timeline_dedup_keys(
    db: AsyncSession, timeline_id: str,
) -> dict[tuple, str]:
    """Build the dedup-key map for every existing Practice on this
    Timeline. Values are practice_ids so we can report back to the
    caller which practice a duplicate collides with.
    """
    practices = (await db.execute(
        select(Practice).where(Practice.timeline_id == timeline_id)
    )).scalars().all()
    if not practices:
        return {}
    practice_ids = [p.id for p in practices]
    els = (await db.execute(
        select(Element).where(Element.practice_id.in_(practice_ids))
    )).scalars().all()
    by_prac: dict[str, dict[str, str]] = defaultdict(dict)
    for e in els:
        bucket = by_prac[e.practice_id]
        if e.element_type not in bucket:
            bucket[e.element_type] = e.value or ""
    out: dict[tuple, str] = {}
    for p in practices:
        pe = by_prac.get(p.id, {})
        key = (
            (p.l0_type or "").strip().lower(),
            (pe.get("COMMON_NAME") or "").strip().lower(),
            # Dosage qty/unit live in elements too — read from the
            # practice's DOSAGE / DOSAGE_UNIT if present.
            (pe.get("DOSAGE") or "").strip(),
            (pe.get("DOSAGE_UNIT") or "").strip().lower(),
            # For General Information practices, library's
            # general_information is stored as the INSTRUCTIONS Element
            # (per _make_elements_for_practice logic). Dedup on that.
            (pe.get("INSTRUCTIONS") or "").strip().lower()
                if (p.l0_type or "").strip().lower() == "general information"
                else "",
        )
        if key not in out:
            out[key] = p.id
    return out


def _elements_for_library_row(
    lib: PackageCropPractice,
) -> list[tuple[str, Optional[str], Optional[str], Optional[str]]]:
    """Return (element_type, value, cosh_ref, unit_cosh_id) tuples for
    the destination Elements. Reads directly from the library row's
    `elements` JSONB (authored via the Cosh-cascade modal), so cosh_refs
    are preserved end-to-end.

    Post-Option-A (2026-12-10 PM): no field-by-field projection here —
    the JSONB already holds whatever the modal emitted, including
    L2-specific fields like VOLUME_PER_PLANT, ITK_NAME, TITLE etc.
    """
    out: list[tuple[str, Optional[str], Optional[str], Optional[str]]] = []
    for el_type, node in (lib.elements or {}).items():
        if not isinstance(node, dict):
            continue
        value = node.get("value")
        cosh_ref = node.get("cosh_ref")
        unit_cosh_id = node.get("unit_cosh_id")
        # Skip genuinely empty entries so we don't bloat the
        # destination Practice with ghost elements.
        if value is None and cosh_ref is None and unit_cosh_id is None:
            continue
        out.append((el_type, value, cosh_ref, unit_cosh_id))
    return out


async def _compose_package_library_core(
    db: AsyncSession, *, timeline_id: str, library_practice_ids: list[str],
) -> ComposeResult:
    """Parent-agnostic Package Library composer. Caller validates
    timeline ownership (CCA Package / CHA SpRec / CHA PGRec / QA SR)
    before calling. 2026-12-11 extraction — originally inline in
    cp_compose_from_package_library.
    """
    lib_rows = (await db.execute(
        select(PackageCropPractice).where(
            PackageCropPractice.id.in_(library_practice_ids),
            PackageCropPractice.status == PackagePracticeStatus.ACTIVE,
        )
    )).scalars().all()
    lib_by_id = {r.id: r for r in lib_rows}

    existing_keys = await _timeline_dedup_keys(db, timeline_id)

    next_order = (await db.execute(
        select(func.coalesce(func.max(Practice.display_order), 0))
        .where(Practice.timeline_id == timeline_id)
    )).scalar() or 0

    composed: list[ComposeResultItem] = []
    duplicates: list[ComposeDuplicateItem] = []

    for lib_id in library_practice_ids:
        lib = lib_by_id.get(lib_id)
        if lib is None:
            continue
        key = _library_dedup_key(lib)
        if key in existing_keys:
            duplicates.append(ComposeDuplicateItem(
                library_id=lib_id,
                common_name=lib.common_name_of_input,
                existing_practice_id=existing_keys[key],
            ))
            continue
        next_order += 1
        practice = Practice(
            timeline_id=timeline_id,
            l0_type=lib.l0, l1_type=lib.l1, l2_type=lib.l2,
            display_order=next_order,
            source="PACKAGE_LIBRARY",
            is_special_input=lib.is_special_input,
            is_brand_locked=lib.is_brand_locked,
            frequency_days=lib.frequency_days,
        )
        db.add(practice)
        await db.flush()
        order = 0
        for el_type, value, cosh_ref, unit_cosh_id in _elements_for_library_row(lib):
            db.add(Element(
                practice_id=practice.id,
                element_type=el_type,
                value=value,
                cosh_ref=cosh_ref,
                unit_cosh_id=unit_cosh_id,
                display_order=order,
            ))
            order += 1
        composed.append(ComposeResultItem(
            library_id=lib_id,
            practice_id=practice.id,
            common_name=lib.common_name_of_input,
        ))
        existing_keys[key] = practice.id

    await db.commit()
    return ComposeResult(
        composed=composed, duplicates=duplicates,
        timeline_id=timeline_id,
    )


@router.post(
    "/client/{client_id}/packages/{package_id}/timelines/{timeline_id}/package-library/compose",
    response_model=ComposeResult,
    status_code=201,
)
async def cp_compose_from_package_library(
    client_id: str, package_id: str, timeline_id: str,
    body: ComposeIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """CCA Package Timeline variant. See _compose_package_library_core
    for the shared composer logic."""
    await _assert_edit(db, current_user.id, client_id)
    tl = (await db.execute(
        select(Timeline).join(Package, Package.id == Timeline.package_id).where(
            Timeline.id == timeline_id,
            Timeline.package_id == package_id,
            Package.client_id == client_id,
        )
    )).scalar_one_or_none()
    if tl is None:
        raise HTTPException(
            status_code=404,
            detail="Timeline not found or doesn't belong to this client's package.",
        )
    return await _compose_package_library_core(
        db, timeline_id=timeline_id,
        library_practice_ids=body.library_practice_ids,
    )


# ── 2026-12-11 — QA SR parent-surface variant ────────────────────────
# CHA SpRec + PGRec intentionally NOT wired: CHA is problem-scoped,
# Package Library is crop-scoped CCA content. User call 2026-12-11.

@router.post(
    "/client/{client_id}/standard-responses/{sr_id}/timelines/{timeline_id}/package-library/compose",
    response_model=ComposeResult, status_code=201,
)
async def cp_compose_from_package_library_sr(
    client_id: str, sr_id: str, timeline_id: str,
    body: ComposeIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """QA Standard Response Timeline variant."""
    await _assert_edit(db, current_user.id, client_id)
    from app.modules.farmpundit.models import StandardResponse
    tl = (await db.execute(
        select(Timeline).join(
            StandardResponse, StandardResponse.id == Timeline.standard_response_id,
        ).where(
            Timeline.id == timeline_id,
            Timeline.standard_response_id == sr_id,
            StandardResponse.client_id == client_id,
        )
    )).scalar_one_or_none()
    if tl is None:
        raise HTTPException(
            status_code=404,
            detail="Timeline not found or doesn't belong to this client's Standard Response.",
        )
    return await _compose_package_library_core(
        db, timeline_id=timeline_id,
        library_practice_ids=body.library_practice_ids,
    )
