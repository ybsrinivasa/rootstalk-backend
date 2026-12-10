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
from app.modules.platform.models import User

from app.modules.package_library.models import (
    PackageCategory, PackageCropPractice,
)
from app.modules.package_library.schemas import (
    CategoryCreateIn, CategoryNodeOut, CategoryPatchIn, CategoryTreeOut,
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
