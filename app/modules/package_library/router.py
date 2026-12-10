"""SA Portal — Package Advisory Library taxonomy CRUD (chunk 2).

Role gating (per settled design 2026-12-10):
  * All endpoints in this file are SA-only. CM cannot touch taxonomy.
  * Practice CRUD (chunk 3, separate endpoint set) is SA-or-CM.

Depth cap: 3 levels (top / sub / sub-sub). Enforced on create.
Reparenting (changing parent_id on PATCH) is NOT supported in v1 —
would require re-validating depth across all descendants + cycle
detection. Rename + display_order change are fine.

Delete gate: hard-block when a category has child categories OR
any practices pointing at it. 422 with counts + a reassign hint.
Mirror of the Variable-delete pattern (2026-11-03).
"""
from __future__ import annotations

from collections import defaultdict
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.dependencies import get_current_user
from app.modules.platform.models import RoleType, StatusEnum, User

from app.modules.package_library.models import (
    PackageCategory, PackageCropPractice,
)
from app.modules.package_library.schemas import (
    CategoryCreateIn, CategoryNodeOut, CategoryPatchIn, CategoryTreeOut,
    PracticeCreateIn, PracticeOut, PracticePatchIn,
)


router = APIRouter(tags=["Package Library"])


# ── Auth helpers ──────────────────────────────────────────────────────

def _require_sa(current_user: User) -> None:
    """SA-only gate — email match against settings.sa_email. Same
    pattern as `soil_nutrient.router._require_sa`."""
    if current_user.email != settings.sa_email:
        raise HTTPException(
            status_code=403, detail="Super Admin access required",
        )


def _require_sa_or_cm(current_user: User) -> None:
    """SA or any CM. Mirror of `soil_nutrient.router._require_sa_or_cm`.
    Package Library practices are platform-wide (not Client-scoped),
    so CM does NOT need a specific CMClientAssignment."""
    if current_user.email == settings.sa_email:
        return
    active_roles = {
        r.role_type for r in current_user.roles
        if r.status == StatusEnum.ACTIVE
    }
    if RoleType.CONTENT_MANAGER not in active_roles:
        raise HTTPException(
            status_code=403,
            detail="Super Admin or Content Manager access required",
        )


# ── L0 / L1 / L2 whitelist (mirror of crop_health_normaliser) ────────

_ALLOWED_L0 = {"Input", "Non-Input", "General Information"}
_ALLOWED_L1_L2 = {
    "Pesticides": {
        "Chemical Pesticides", "Botanical Pesticides",
        "Microbial Pesticides", "Insect Traps", "Other Pesticides",
    },
    "Fertilizer": {
        "Chemical Fertilizers", "Manures", "PGR Tonics", "Biofertilizers",
    },
    "Information": {"Information"},
    "ITKs": {"ITKs"},
}


def _validate_taxonomy_fields(l0: str, l1: str, l2: str) -> None:
    if l0 not in _ALLOWED_L0:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_l0",
                "message": (
                    f"L0 must be one of {sorted(_ALLOWED_L0)}. "
                    f"Got {l0!r}."
                ),
            },
        )
    allowed_l2 = _ALLOWED_L1_L2.get(l1)
    if allowed_l2 is None:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_l1",
                "message": (
                    f"L1 must be one of {sorted(_ALLOWED_L1_L2.keys())}. "
                    f"Got {l1!r}."
                ),
            },
        )
    if l2 not in allowed_l2:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_l2",
                "message": (
                    f"L2 {l2!r} isn't valid under L1 {l1!r}. "
                    f"Allowed: {sorted(allowed_l2)}."
                ),
            },
        )


async def _assert_category_exists(
    db: AsyncSession, category_id: str,
) -> PackageCategory:
    cat = await db.get(PackageCategory, category_id)
    if cat is None:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "category_not_found",
                "message": f"Category {category_id!r} not found.",
            },
        )
    return cat


# ── Depth-cap helper ─────────────────────────────────────────────────

_MAX_DEPTH = 3  # top (depth=1), sub (depth=2), sub-sub (depth=3)


async def _depth_from_root(
    db: AsyncSession, node_id: Optional[str],
) -> int:
    """Walk parent chain. Returns:
      * 0 if node_id is None (root placement)
      * 1 if node_id is a top-level node (parent_id IS NULL)
      * 2 if a sub-category, 3 if sub-sub, etc.
    Depth 0 means "the child we're about to create would be depth 1".
    """
    if node_id is None:
        return 0
    depth = 0
    cur: Optional[str] = node_id
    seen: set[str] = set()
    while cur is not None:
        if cur in seen:
            # Defensive — shouldn't happen since we don't allow
            # reparent + the DB has no cycle, but protects against
            # a corrupt row slipping in.
            raise HTTPException(
                status_code=500,
                detail=f"Taxonomy cycle detected at {cur}.",
            )
        seen.add(cur)
        depth += 1
        row = await db.get(PackageCategory, cur)
        if row is None:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "parent_not_found",
                    "message": f"Parent category {cur} not found.",
                },
            )
        cur = row.parent_id
    return depth


# ── Case-insensitive sibling-name check ──────────────────────────────

async def _assert_name_available(
    db: AsyncSession, *,
    parent_id: Optional[str], name: str,
    exclude_id: Optional[str] = None,
) -> None:
    """Pre-flight uniqueness check so we return a clean 422 rather
    than catching IntegrityError on the DB's partial unique indexes.
    """
    q = select(PackageCategory.id).where(
        func.lower(PackageCategory.name) == name.strip().lower(),
    )
    if parent_id is None:
        q = q.where(PackageCategory.parent_id.is_(None))
    else:
        q = q.where(PackageCategory.parent_id == parent_id)
    if exclude_id is not None:
        q = q.where(PackageCategory.id != exclude_id)
    existing = (await db.execute(q)).scalar_one_or_none()
    if existing is not None:
        scope = "under this parent" if parent_id else "at the root level"
        raise HTTPException(
            status_code=422,
            detail={
                "code": "duplicate_name",
                "message": (
                    f"A category named {name!r} already exists {scope}. "
                    "Names are case-insensitive — pick a different one "
                    "or rename the existing."
                ),
            },
        )


# ── Endpoints ────────────────────────────────────────────────────────

@router.get(
    "/sa/package-categories/tree", response_model=CategoryTreeOut,
)
async def get_category_tree(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Full taxonomy tree. Roots first, children nested recursively.
    `practice_count` is DIRECT (not cumulative).

    Used by the SA Portal taxonomy management UI AND the eventual CP
    picker (same endpoint — the CP consumer can ignore the counts +
    just render the tree).
    """
    _require_sa(current_user)
    rows = (await db.execute(
        select(PackageCategory).order_by(
            PackageCategory.display_order, PackageCategory.name,
        )
    )).scalars().all()
    # Direct-count per category id.
    counts_raw = (await db.execute(
        select(
            PackageCropPractice.category_id, func.count(),
        ).group_by(PackageCropPractice.category_id)
    )).all()
    counts: dict[str, int] = {cat_id: n for cat_id, n in counts_raw}

    by_parent: dict[Optional[str], list[PackageCategory]] = defaultdict(list)
    for r in rows:
        by_parent[r.parent_id].append(r)

    def build(node: PackageCategory) -> CategoryNodeOut:
        return CategoryNodeOut(
            id=node.id,
            name=node.name,
            parent_id=node.parent_id,
            display_order=node.display_order,
            practice_count=counts.get(node.id, 0),
            children=[build(c) for c in by_parent.get(node.id, [])],
            created_at=node.created_at,
            updated_at=node.updated_at,
        )

    return CategoryTreeOut(
        categories=[build(r) for r in by_parent.get(None, [])],
    )


@router.post(
    "/sa/package-categories", response_model=CategoryNodeOut,
    status_code=201,
)
async def create_category(
    body: CategoryCreateIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sa(current_user)
    parent_depth = await _depth_from_root(db, body.parent_id)
    new_depth = parent_depth + 1
    if new_depth > _MAX_DEPTH:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "depth_cap_exceeded",
                "message": (
                    f"Package Library taxonomy is capped at "
                    f"{_MAX_DEPTH} levels. The chosen parent is "
                    f"already at depth {parent_depth}; adding under "
                    f"it would make the new node depth {new_depth}."
                ),
            },
        )
    await _assert_name_available(
        db, parent_id=body.parent_id, name=body.name,
    )
    node = PackageCategory(
        parent_id=body.parent_id,
        name=body.name.strip(),
        display_order=body.display_order,
        created_by=current_user.id,
    )
    db.add(node)
    await db.commit()
    await db.refresh(node)
    return CategoryNodeOut(
        id=node.id,
        name=node.name,
        parent_id=node.parent_id,
        display_order=node.display_order,
        practice_count=0,
        children=[],
        created_at=node.created_at,
        updated_at=node.updated_at,
    )


@router.patch(
    "/sa/package-categories/{category_id}",
    response_model=CategoryNodeOut,
)
async def update_category(
    category_id: str,
    body: CategoryPatchIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """v1: rename + reorder only. Reparenting NOT supported."""
    _require_sa(current_user)
    node = await db.get(PackageCategory, category_id)
    if node is None:
        raise HTTPException(status_code=404, detail="Category not found")
    changed = False
    if body.name is not None and body.name.strip() != node.name:
        await _assert_name_available(
            db, parent_id=node.parent_id, name=body.name,
            exclude_id=node.id,
        )
        node.name = body.name.strip()
        changed = True
    if body.display_order is not None and body.display_order != node.display_order:
        node.display_order = body.display_order
        changed = True
    if changed:
        await db.commit()
        await db.refresh(node)
    # Count direct practices for the response (consistent with /tree).
    direct = (await db.execute(
        select(func.count()).select_from(PackageCropPractice).where(
            PackageCropPractice.category_id == node.id,
        )
    )).scalar() or 0
    return CategoryNodeOut(
        id=node.id,
        name=node.name,
        parent_id=node.parent_id,
        display_order=node.display_order,
        practice_count=direct,
        children=[],
        created_at=node.created_at,
        updated_at=node.updated_at,
    )


@router.delete(
    "/sa/package-categories/{category_id}", status_code=204,
)
async def delete_category(
    category_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Hard-block when the category has child categories OR any
    practices under it. SA must reassign first.

    Mirror of the Variable-delete gate pattern
    (`project_subscriptions_dont_snapshot_signature_2026_11_03.md`).
    """
    _require_sa(current_user)
    node = await db.get(PackageCategory, category_id)
    if node is None:
        raise HTTPException(status_code=404, detail="Category not found")
    child_count = (await db.execute(
        select(func.count()).select_from(PackageCategory).where(
            PackageCategory.parent_id == category_id,
        )
    )).scalar() or 0
    practice_count = (await db.execute(
        select(func.count()).select_from(PackageCropPractice).where(
            PackageCropPractice.category_id == category_id,
        )
    )).scalar() or 0
    if child_count or practice_count:
        bits = []
        if child_count:
            bits.append(
                f"{child_count} child "
                f"categor{'y' if child_count == 1 else 'ies'}",
            )
        if practice_count:
            bits.append(
                f"{practice_count} "
                f"practice{'' if practice_count == 1 else 's'}",
            )
        raise HTTPException(
            status_code=422,
            detail={
                "code": "category_in_use",
                "message": (
                    f"Cannot delete {node.name!r} — it has "
                    f"{' and '.join(bits)} under it. Reassign them "
                    f"first, then retry."
                ),
                "child_count": child_count,
                "practice_count": practice_count,
            },
        )
    await db.delete(node)
    await db.commit()


# ── Practice CRUD (SA or CM) ─────────────────────────────────────────

@router.get(
    "/sa/package-practices", response_model=list[PracticeOut],
)
async def list_practices(
    crop_cosh_id: str,
    category_id: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List practices for a crop. Optional category filter narrows to
    one category node (no descendant-recursion — the UI can request
    each node separately if needed). Flat list; caller groups by
    category_id if it wants an accordion view.

    Ordered by display_order then created_at.
    """
    _require_sa_or_cm(current_user)
    q = select(PackageCropPractice).where(
        PackageCropPractice.crop_cosh_id == crop_cosh_id,
    )
    if category_id is not None:
        q = q.where(PackageCropPractice.category_id == category_id)
    q = q.order_by(
        PackageCropPractice.display_order,
        PackageCropPractice.created_at,
    )
    rows = (await db.execute(q)).scalars().all()
    return rows


@router.post(
    "/sa/package-practices", response_model=PracticeOut, status_code=201,
)
async def create_practice(
    body: PracticeCreateIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sa_or_cm(current_user)
    await _assert_category_exists(db, body.category_id)
    _validate_taxonomy_fields(body.l0, body.l1, body.l2)
    row = PackageCropPractice(
        crop_cosh_id=body.crop_cosh_id,
        category_id=body.category_id,
        display_order=body.display_order,
        l0=body.l0,
        l1=body.l1,
        l2=body.l2,
        common_name_of_input=body.common_name_of_input,
        ai_concentration=body.ai_concentration,
        formulation_type=body.formulation_type,
        dosage_qty=body.dosage_qty,
        dosage_unit=body.dosage_unit,
        application_method=body.application_method,
        general_information=body.general_information,
        instructions=body.instructions,
        created_by=current_user.id,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


@router.patch(
    "/sa/package-practices/{practice_id}", response_model=PracticeOut,
)
async def update_practice(
    practice_id: str,
    body: PracticePatchIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sa_or_cm(current_user)
    row = await db.get(PackageCropPractice, practice_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Practice not found")
    patch = body.model_dump(exclude_unset=True)
    if "category_id" in patch:
        await _assert_category_exists(db, patch["category_id"])
    # Validate L0/L1/L2 if ANY of them is being changed — must evaluate
    # as a tuple using the effective (post-patch) values.
    if any(k in patch for k in ("l0", "l1", "l2")):
        _validate_taxonomy_fields(
            patch.get("l0", row.l0) or "",
            patch.get("l1", row.l1) or "",
            patch.get("l2", row.l2) or "",
        )
    for k, v in patch.items():
        setattr(row, k, v)
    await db.commit()
    await db.refresh(row)
    return row


@router.delete(
    "/sa/package-practices/{practice_id}", status_code=204,
)
async def delete_practice(
    practice_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Hard delete. Practice rows have no downstream FK — destination
    Timeline Practices composed from this library are independent
    copies (same pattern as sp_composer for CHA Advisory Library).
    So deletion doesn't cascade into any Client data."""
    _require_sa_or_cm(current_user)
    row = await db.get(PackageCropPractice, practice_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Practice not found")
    await db.delete(row)
    await db.commit()
