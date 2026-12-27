"""SA Portal — Package Advisory Library taxonomy CRUD (chunk 2).

Role gating (per settled design 2026-12-10, revised 2026-12-11):
  * Taxonomy WRITE endpoints (POST/PATCH/DELETE) are SA-only. CM
    cannot touch the taxonomy itself.
  * Taxonomy READ (`GET /sa/package-categories/tree`) is SA-or-CM
    because CM needs the tree to pick a destination category when
    authoring a Practice. 2026-12-11 fix after CM report that the
    crops dropdown went empty on the Practices page — the page
    fetches crops + tree in Promise.all, so the tree 403 was
    cascading to empty crops.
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

import logging
from collections import defaultdict
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.dependencies import get_current_user
from app.modules.package_library.ai_draft import (
    AiDraftRequest, AiDraftResponse, draft_practice_from_paragraph,
)
from app.modules.package_library.ai_timeline_draft import (
    AiTimelineDraftRequest, AiTimelineDraftResponse,
    draft_timeline_from_paragraph,
)
from app.modules.platform.models import RoleType, StatusEnum, User

logger = logging.getLogger(__name__)

from app.modules.package_library.models import (
    PackageCategory, PackageCropPractice, PackagePracticeStatus,
)
from app.modules.package_library.schemas import (
    CategoryCreateIn, CategoryNodeOut, CategoryPatchIn,
    CategoryReorderIn, CategoryTreeOut,
    ElementIn, ElementOut, PracticeCreateIn, PracticeOut, PracticePatchIn,
    PracticeReorderIn,
)
# 2026-12-21 — Mandatory-field + cascade-rule enforcement. The CCA/SP/PG
# Practice routes in advisory/router.py already call this validator;
# Package Library create/update were shipped without it (chunk 3
# oversight). Hooking the same validator keeps the modal's red `*` UI
# marks honest — mandatory elements can no longer slip through on save.
from app.services.l2_element_validator import (
    L2ElementValidationError, assert_l2_elements_valid,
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


def _require_drafter_access(current_user: User) -> None:
    """2026-12-27 — relaxed auth for the paragraph-to-practice AI drafter
    endpoints. Pure-draft (zero DB writes). Accepted:
      - Super Admin
      - Global CONTENT_MANAGER role
      - ACTIVE ClientUser with SUBJECT_EXPERT or CA role on any client

    Lets CA-side SEs/CAs use the drafter on their own client's CCA /
    CHA-SP timelines (work YB authorised 2026-12-27 night to roll out
    to CA Portal for the agri team to pilot). Actual practice CREATE
    calls still gate per-client via `_assert_can_edit_client_advisory`,
    so draft generation here doesn't bypass any write-side authz."""
    from app.modules.clients.models import ClientUser, ClientUserRole
    from app.modules.platform.models import StatusEnum as PlatformStatus
    from sqlalchemy import select as _select
    # SA short-circuit (matches _require_sa_or_cm shape)
    if current_user.email == settings.sa_email:
        return
    active_roles = {
        r.role_type for r in current_user.roles
        if r.status == StatusEnum.ACTIVE
    }
    if RoleType.CONTENT_MANAGER in active_roles:
        return
    # Fall through: check ClientUser rows for SE/CA on any client.
    # Done inside the endpoint via the session; _require_drafter_access
    # is called with an async db there (see sa_ai_timeline_draft).
    raise HTTPException(
        status_code=403,
        detail="Drafter access requires SA, CM, SE, or CA role",
    )


async def _require_drafter_access_async(
    current_user: User, db: AsyncSession,
) -> None:
    """Async companion that also checks ClientUser-side roles. Call this
    from endpoints (not sync `_require_drafter_access`)."""
    from app.modules.clients.models import ClientUser, ClientUserRole
    from app.modules.platform.models import StatusEnum as PlatformStatus
    if current_user.email == settings.sa_email:
        return
    active_roles = {
        r.role_type for r in current_user.roles
        if r.status == StatusEnum.ACTIVE
    }
    if RoleType.CONTENT_MANAGER in active_roles:
        return
    cu = (await db.execute(
        select(ClientUser).where(
            ClientUser.user_id == current_user.id,
            ClientUser.status == PlatformStatus.ACTIVE,
            ClientUser.role.in_([
                ClientUserRole.SUBJECT_EXPERT, ClientUserRole.CA,
            ]),
        ).limit(1)
    )).scalar_one_or_none()
    if cu is not None:
        return
    raise HTTPException(
        status_code=403,
        detail="Drafter access requires SA, CM, SE, or CA role",
    )


# ── L0 / L1 / L2 whitelist (reuses the real Practice taxonomy) ───────
# Use the shared TAXONOMY dict (app/services/practice_taxonomy.py) as
# the single source of truth. Values are SCREAMING_SNAKE enum IDs
# (INPUT / PESTICIDE / CHEMICAL_PESTICIDES etc.) — same as what the
# PracticeFormModal emits and what the destination Practice/Element
# model stores. Previous attempt used human-readable Crop Health xlsx
# conventions ('Input' / 'Pesticides' / 'Chemical Pesticides') which
# the modal never produces — user-flagged 2026-12-10 PM.
from app.services.practice_taxonomy import TAXONOMY as _TAXONOMY


def _validate_taxonomy_fields(l0: str, l1: str, l2: str) -> None:
    allowed_l0 = set(_TAXONOMY.keys())
    if l0 not in allowed_l0:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_l0",
                "message": (
                    f"L0 must be one of {sorted(allowed_l0)}. Got {l0!r}."
                ),
            },
        )
    l1_map = _TAXONOMY[l0]
    if l1 not in l1_map:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_l1",
                "message": (
                    f"L1 must be one of {sorted(l1_map.keys())} for "
                    f"L0={l0!r}. Got {l1!r}."
                ),
            },
        )
    allowed_l2 = set(l1_map[l1])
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

    2026-12-11 — read is SA-or-CM. CM needs the tree to pick a
    destination category on the Practices page; without it, the
    Practices page's Promise.all failed and the crops dropdown
    rendered empty.
    """
    _require_sa_or_cm(current_user)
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


@router.put(
    "/sa/package-categories/reorder",
    response_model=list[CategoryNodeOut],
)
async def reorder_categories(
    body: CategoryReorderIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Drag-and-drop sibling reorder for Package Library categories
    (2026-12-23 YB). SA-only — taxonomy writes stay SA-scoped. Within-
    parent only; reparenting is still unsupported (see CategoryPatchIn
    docstring).

    Body supplies the full ordered list of category ids for ONE parent
    scope (`parent_id=None` for top-level). Persists `display_order =
    index + 1` for each. Ids not actually belonging to that parent
    (stale client / race with concurrent delete) are silently skipped.

    MUST be registered before PATCH `/sa/package-categories/{category_id}`
    — FastAPI matches declaration order, and the literal 'reorder' path
    would otherwise be captured as `category_id` by the param route."""
    _require_sa(current_user)
    rows = (await db.execute(
        select(PackageCategory).where(
            PackageCategory.parent_id == body.parent_id
        )
    )).scalars().all()
    by_id = {c.id: c for c in rows}
    for idx, cid in enumerate(body.category_ids):
        node = by_id.get(cid)
        if node is None:
            continue
        node.display_order = idx + 1
    await db.commit()
    for c in rows:
        await db.refresh(c)
    rows.sort(key=lambda c: c.display_order)
    # Direct-practice count for each (CategoryNodeOut needs it); keep
    # children empty — the caller re-fetches the tree afterward anyway.
    out: list[CategoryNodeOut] = []
    for c in rows:
        direct = (await db.execute(
            select(func.count()).select_from(PackageCropPractice)
            .where(PackageCropPractice.category_id == c.id)
        )).scalar_one()
        out.append(CategoryNodeOut(
            id=c.id,
            name=c.name,
            parent_id=c.parent_id,
            display_order=c.display_order,
            practice_count=int(direct or 0),
            children=[],
            created_at=c.created_at,
            updated_at=c.updated_at,
        ))
    return out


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

# Element-key → flat-column mapping for the derived convenience fields.
# Keeps CP picker + list reads fast without parsing the JSON every time.
# The JSON stays canonical; these columns are write-time projections.
_DERIVED_COLUMN_BY_ELEMENT = {
    "COMMON_NAME":        "common_name_of_input",
    "AI_CONCENTRATION":   "ai_concentration",
    "FORMULATION":        "formulation_type",
    "DOSAGE":             "dosage_qty",
    "DOSAGE_UNIT":        "dosage_unit",
    "APPLICATION_METHOD": "application_method",
    "INSTRUCTIONS":       "instructions",
}


def _elements_to_json(elements: list[ElementIn]) -> dict:
    """Convert the modal's element list to the canonical dict shape
    stored in the `elements` JSONB column. Last-write-wins if the
    caller sends two entries with the same element_type (shouldn't
    happen; defensive)."""
    out: dict = {}
    for el in elements:
        out[el.element_type] = {
            "value": el.value,
            "cosh_ref": el.cosh_ref,
            "unit_cosh_id": el.unit_cosh_id,
        }
    return out


def _apply_derived_columns(
    row: PackageCropPractice, elements_json: dict, l0: Optional[str],
    cosh_name_map: Optional[dict[str, str]] = None,
) -> None:
    """Project well-known elements onto the flat columns. Used by
    both create + update so the two code paths stay symmetric.

    Prefers `value` on the element; falls back to resolving `cosh_ref`
    against `cosh_name_map` (which the caller pre-fetches in bulk via
    resolve_names_by_cosh_id). That handles Cosh-cascade dropdowns
    like COMMON_NAME which the PracticeFormModal emits as
    `{cosh_ref: "..."}` with no `value` — without this, the flat
    column stays NULL and the list view shows "(blank)" for every
    molecule-picked practice.

    INSTRUCTIONS has a special-case: for L0=INSTRUCTION the
    modal stores the prose in INSTRUCTIONS (TITLE is a derived
    60-char snippet), so we also populate the `general_information`
    column from it. For other L0s, the same INSTRUCTIONS value lives
    in `instructions` (non-GI practices have short per-step text).
    Mirror of the CHA sp_composer._make_elements_for_practice logic.
    """
    name_map = cosh_name_map or {}

    def _display(node: dict) -> Optional[str]:
        v = node.get("value")
        if v:
            return v
        ref = node.get("cosh_ref")
        if ref:
            return name_map.get(ref) or ref  # fallback to raw id
        return None

    # Reset all derived columns so re-saves with fewer elements clear
    # the stale values.
    for col in _DERIVED_COLUMN_BY_ELEMENT.values():
        setattr(row, col, None)
    row.general_information = None

    for el_type, col in _DERIVED_COLUMN_BY_ELEMENT.items():
        node = elements_json.get(el_type)
        if not node:
            continue
        setattr(row, col, _display(node))

    # L0=INSTRUCTION special-case: INSTRUCTIONS text also lands in
    # general_information. (The old 'General Information' label was
    # the Crop Health xlsx convention; the real L0 enum is
    # INSTRUCTION.)
    if (l0 or "").strip() == "INSTRUCTION":
        node = elements_json.get("INSTRUCTIONS")
        if node:
            text = _display(node)
            if text:
                row.general_information = text
                row.instructions = None  # avoid duplicating the prose


async def _resolve_cosh_names_for_elements(
    db: AsyncSession, elements_json: dict,
) -> dict[str, str]:
    """Bulk-resolve every cosh_ref referenced in the elements map to
    its English display name. Returns `{cosh_id: name}`. Used by
    _apply_derived_columns to populate flat columns from Cosh-cascade
    picks (COMMON_NAME / FORMULATION / APPLICATION_METHOD etc.).
    """
    from app.services.i18n_cosh import resolve_names_by_cosh_id
    cosh_ids: set[str] = set()
    for node in (elements_json or {}).values():
        if isinstance(node, dict):
            ref = node.get("cosh_ref")
            if ref:
                cosh_ids.add(ref)
    if not cosh_ids:
        return {}
    return await resolve_names_by_cosh_id(db, cosh_ids, "en")


def _collect_cosh_ids_from_elements(elements: dict) -> set[str]:
    """Every cosh_ref + unit_cosh_id appearing anywhere in an elements
    JSONB. Used to batch-resolve names in one DB roundtrip before
    building a practice's values_summary."""
    ids: set[str] = set()
    for v in (elements or {}).values():
        if not isinstance(v, dict):
            continue
        for key in ("cosh_ref", "unit_cosh_id"):
            cid = v.get(key)
            if cid and isinstance(cid, str):
                ids.add(cid)
    return ids


def _is_unit_key(key: str) -> bool:
    """Element keys that carry a unit-of-measure (shown AFTER values).
    2026-12-20 — Matches the Cosh-authored element naming convention:
    `UNIT` (NPK dosages' shared unit), `DISTANCE_UNIT`, `DOSAGE_UNIT`,
    `WEIGHT_UNIT`, etc. Anything equal to "UNIT" or ending in "_UNIT"."""
    return key == "UNIT" or key.endswith("_UNIT")


# 2026-12-20 — Element keys whose content is ALREADY rendered elsewhere
# in the row UI (italic prose below for INSTRUCTIONS, "Method: X" chip
# for APPLICATION_METHOD). Exclude them from values_summary so the chip
# doesn't restate what the user is already seeing in the same row.
# INSTRUCTIONS is the duplication YB flagged 2026-12-20 for the
# CULTURAL_GAP_FILLING rows. APPLICATION_METHOD is the quieter version
# of the same issue visible in NPK rows ("Ring Application" showed in
# both the summary chip + the dedicated Method chip).
_SUMMARY_SKIP_ELEMENT_KEYS = {"INSTRUCTIONS", "APPLICATION_METHOD"}


def _summarise_elements(elements: dict, name_by_id: dict[str, str]) -> Optional[str]:
    """Build the humanised 'values_summary' string for a practice.

    Rules (2026-12-20):
    - Split elements into two passes: value-bearing elements first,
      unit elements last — regardless of authoring insertion order.
      Fixes the NPK case where the modal inserts `UNIT` first and
      the chip read "g/plant · 220 · 175 · 105 · …" instead of the
      expected "220 · 175 · 105 · g/plant · …".
    - Within each pass, preserve insertion order (matches author
      intent for value sequencing).
    - For each element, prefer `value` when set (free-text / number).
      Else resolve `cosh_ref` to its name via `name_by_id`. Else skip.
    - `unit_cosh_id` on a value element is appended as a second token
      after the value, separated by " · " (SPACING DISTANCE=60 case).
    - BLANK BOX sentinel entries (any cosh_ref/unit whose resolved
      name is the literal "BLANK BOX") are skipped — they represent
      "no value" in Cosh.
    - Returns None when no elements produce a non-empty token.
    """
    value_tokens: list[str] = []
    unit_tokens: list[str] = []
    for key, entry in (elements or {}).items():
        if not isinstance(entry, dict):
            continue
        if key in _SUMMARY_SKIP_ELEMENT_KEYS:
            continue
        raw_value = entry.get("value")
        value = raw_value.strip() if isinstance(raw_value, str) else None
        cosh_ref = entry.get("cosh_ref")
        unit_id = entry.get("unit_cosh_id")

        # Primary token: value if present, else resolved cosh_ref name.
        if value:
            primary: Optional[str] = value
        elif cosh_ref:
            resolved = name_by_id.get(cosh_ref)
            if resolved and resolved.strip().upper() != "BLANK BOX":
                primary = resolved.strip()
            else:
                primary = None
        else:
            primary = None

        # Per-element unit (e.g. SPACING DISTANCE's inline unit_cosh_id)
        # is appended to its own token — this isn't the same as a
        # standalone UNIT element, which goes to the unit bucket below.
        inline_unit: Optional[str] = None
        if unit_id:
            resolved_unit = name_by_id.get(unit_id)
            if resolved_unit and resolved_unit.strip().upper() != "BLANK BOX":
                inline_unit = resolved_unit.strip()

        if primary and inline_unit:
            token: Optional[str] = f"{primary} · {inline_unit}"
        elif primary:
            token = primary
        elif inline_unit:
            token = inline_unit
        else:
            token = None

        if token is None:
            continue
        if _is_unit_key(key):
            unit_tokens.append(token)
        else:
            value_tokens.append(token)

    # Values first, units last. De-dupe adjacent identical tokens
    # (paranoia — same unit appearing twice if authoring is sloppy).
    deduped: list[str] = []
    for t in value_tokens + unit_tokens:
        if not deduped or deduped[-1] != t:
            deduped.append(t)
    if not deduped:
        return None
    return " · ".join(deduped)


def _practice_to_out(
    row: PackageCropPractice,
    name_by_id: Optional[dict[str, str]] = None,
) -> PracticeOut:
    elements_list = [
        ElementOut(
            element_type=k,
            value=(v or {}).get("value"),
            cosh_ref=(v or {}).get("cosh_ref"),
            unit_cosh_id=(v or {}).get("unit_cosh_id"),
        )
        for k, v in (row.elements or {}).items()
    ]
    # 2026-12-20 — values_summary is specifically a backup label for
    # practices where the flat columns (common_name_of_input /
    # general_information) are both empty — typically NON_INPUT /
    # SPACING / SOWING_METHOD. For INPUT practices the UI already
    # shows `AI:` / `Dose:` / `Method:` chips PLUS the common-name
    # headline; a summary re-concatenating those (plus the full
    # INSTRUCTIONS prose from the elements map) is noise, not signal.
    # For prose practices general_information IS the content. Skip
    # the summary in both cases.
    if row.common_name_of_input or row.general_information:
        values_summary = None
    else:
        values_summary = _summarise_elements(row.elements or {}, name_by_id or {})
    return PracticeOut(
        id=row.id,
        crop_cosh_id=row.crop_cosh_id,
        category_id=row.category_id,
        display_order=row.display_order,
        status=(row.status.value if hasattr(row.status, "value") else str(row.status)),
        l0_type=row.l0,
        l1_type=row.l1,
        l2_type=row.l2,
        is_special_input=row.is_special_input,
        is_brand_locked=row.is_brand_locked,
        frequency_days=row.frequency_days,
        common_name_of_input=row.common_name_of_input,
        ai_concentration=row.ai_concentration,
        formulation_type=row.formulation_type,
        dosage_qty=row.dosage_qty,
        dosage_unit=row.dosage_unit,
        application_method=row.application_method,
        general_information=row.general_information,
        instructions=row.instructions,
        curator_note=row.curator_note,
        elements=elements_list,
        values_summary=values_summary,
        created_by=row.created_by,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _resolve_cosh_names_for_practices(
    db: AsyncSession, rows: list[PackageCropPractice], lang: str = "en",
) -> dict[str, str]:
    """One batch lookup for every cosh_ref / unit_cosh_id referenced
    anywhere in the input practices' elements JSONBs. Returns
    `{cosh_id: resolved_name}` for callers to pass into
    `_practice_to_out`."""
    all_ids: set[str] = set()
    for r in rows:
        all_ids |= _collect_cosh_ids_from_elements(r.elements or {})
    if not all_ids:
        return {}
    from app.services.i18n_cosh import resolve_names_by_cosh_id
    return await resolve_names_by_cosh_id(db, all_ids, lang)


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
    one category node. Flat list; caller groups by category_id if it
    wants an accordion view. Ordered by display_order, then created_at.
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
    name_by_id = await _resolve_cosh_names_for_practices(db, rows)
    return [_practice_to_out(r, name_by_id=name_by_id) for r in rows]


@router.put(
    "/sa/package-practices/reorder",
    response_model=list[PracticeOut],
)
async def reorder_practices(
    body: PracticeReorderIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Drag-and-drop reorder for Package Library practices
    (2026-12-23 YB). Handles both in-place reorder AND cross-category
    drag: body supplies the destination category + full ordered id list
    for that category; server sets `display_order = idx + 1` on each
    AND rewrites `category_id` on any practice currently in a different
    category (that's the cross-category move case).

    Source-category practices that stay put are untouched — their
    display_order gets a gap where the moved practice sat, but the
    renderer sorts by display_order so gaps are invisible. No separate
    source-side re-index needed.

    SA + CM both allowed (same gate as practice CRUD). Unknown ids are
    silently skipped; validates target category exists.

    MUST be registered before GET/PATCH `/sa/package-practices/{id}`
    below — FastAPI matches declaration order."""
    _require_sa_or_cm(current_user)
    dest = await db.get(PackageCategory, body.category_id)
    if dest is None:
        raise HTTPException(
            status_code=404,
            detail="Destination category not found",
        )
    rows = (await db.execute(
        select(PackageCropPractice).where(
            PackageCropPractice.id.in_(body.practice_ids)
        )
    )).scalars().all()
    by_id = {p.id: p for p in rows}
    for idx, pid in enumerate(body.practice_ids):
        p = by_id.get(pid)
        if p is None:
            continue
        if p.category_id != body.category_id:
            p.category_id = body.category_id
        p.display_order = idx + 1
    await db.commit()
    for p in rows:
        await db.refresh(p)
    rows.sort(key=lambda p: p.display_order)
    name_by_id = await _resolve_cosh_names_for_practices(db, rows)
    return [_practice_to_out(r, name_by_id=name_by_id) for r in rows]


@router.get(
    "/sa/package-practices/{practice_id}", response_model=PracticeOut,
)
async def get_practice(
    practice_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Single-practice read — used by the modal when loading an
    existingPractice for edit."""
    _require_sa_or_cm(current_user)
    row = await db.get(PackageCropPractice, practice_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Practice not found")
    name_by_id = await _resolve_cosh_names_for_practices(db, [row])
    return _practice_to_out(row, name_by_id=name_by_id)


@router.get("/sa/package-practices-label-claim-chips")
async def sa_package_library_label_claim_chips(
    crop_cosh_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Per-practice Label Claim relevance chips for the SA Portal
    Package Library view, scoped to one crop.

    Response: ``{chips: {<practice_id>: "CROP" | "CROP_GROUP"}}``.
    Includes DRAFT practices too (SA/CM sees the full lifecycle
    unlike the CP view which filters to ACTIVE). Rows with no match
    are omitted.
    """
    _require_sa_or_cm(current_user)
    rows = (await db.execute(
        select(PackageCropPractice).where(
            PackageCropPractice.crop_cosh_id == crop_cosh_id,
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


# ── Paragraph-to-Practice AI drafter (SA Portal Global Package, v1) ──────────
#
# See `app/modules/package_library/ai_draft.py` for prompt, validation
# vocabulary, and label-claim cross-check logic. The two endpoints here
# are the thin HTTP seam; the frontend calls GET first (to decide
# whether to render the "Draft it" button) and POST on click.


@router.get("/sa/ai-practice-draft/config")
async def sa_ai_practice_draft_config(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Public-ish feature-flag probe for the drafter. Frontend fetches
    on mount; if `enabled=false` the ✨ textarea doesn't render. Pure
    read — no side effects. 2026-12-27: auth broadened via
    _require_drafter_access_async so CA Portal SEs/CAs can see the
    feature on their own clients' CCA / CHA-SP timelines."""
    await _require_drafter_access_async(current_user, db)
    return {
        "enabled": bool(
            settings.ai_practice_draft_enabled and settings.anthropic_api_key
        ),
    }


@router.post("/sa/ai-timeline-draft", response_model=AiTimelineDraftResponse)
async def sa_ai_timeline_draft(
    body: AiTimelineDraftRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AiTimelineDraftResponse:
    """v2 of the Paragraph-to-Practice drafter — timeline-level.

    CM types ONE paragraph describing all practices in the Timeline
    window. Claude segments it (Call 1) + resolves common_name /
    application_method / dosage_unit via semantic match against each
    L2's Cosh option lists (Call 2). Returns N draft practices for
    the CM to review + edit + save all at once. Zero DB writes —
    pure draft generation.

    Gated on the same `settings.ai_practice_draft_enabled` flag as v1
    so one kill-switch covers both v1 (single practice) and v2
    (timeline-level). Claude failure → 503 with friendly code so the
    frontend can fall back to the manual "+ Add practice" path."""
    await _require_drafter_access_async(current_user, db)
    if not settings.ai_practice_draft_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "ai_draft_disabled", "message": "AI drafter is off"},
        )
    try:
        return await draft_timeline_from_paragraph(db, body)
    except Exception as e:
        logger.error("ai_timeline_draft endpoint error: %s", e)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "ai_draft_upstream_failure",
                "message": "Draft unavailable right now. Please add practices manually.",
            },
        )


@router.post("/sa/ai-practice-draft", response_model=AiDraftResponse)
async def sa_ai_practice_draft(
    body: AiDraftRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AiDraftResponse:
    """Parse the CM's prose description into pre-fill candidates for
    the Practice form. Idempotent, zero DB writes. Returns an
    `AiDraftResponse` with five optional fields + an optional label-
    claim reconfirmation flag. Any Claude failure maps to 503 so the
    frontend can fall back to manual entry with a friendly toast."""
    _require_sa_or_cm(current_user)
    if not settings.ai_practice_draft_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "ai_draft_disabled", "message": "AI drafter is off"},
        )
    try:
        return await draft_practice_from_paragraph(db, body)
    except Exception as e:
        logger.error("ai_draft endpoint error: %s", e)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "ai_draft_upstream_failure",
                "message": "Draft unavailable right now. Please fill the form manually.",
            },
        )


def _raise_pkg_l2_validation(e: L2ElementValidationError):
    """Map L2ElementValidationError → 422 with the full error list, so
    the modal can render every failed rule at once (not one-per-roundtrip).
    Shape mirrors advisory/router.py::_raise_l2_element_validation
    exactly — same `detail.errors[].{code,field_name,message,details}`
    envelope the PracticeFormModal already knows how to expand."""
    raise HTTPException(
        status_code=422,
        detail={
            "code": e.code,
            "message": str(e),
            "errors": [
                {
                    "code": err.code,
                    "field_name": err.field_name,
                    "message": err.message,
                    "details": err.details,
                }
                for err in e.errors
            ],
        },
    )


@router.post(
    "/sa/package-practices", response_model=PracticeOut, status_code=201,
)
async def create_practice(
    body: PracticeCreateIn,
    crop_cosh_id: str,
    category_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """crop_cosh_id + category_id come from the URL query so the
    existing PracticeFormModal (which doesn't know about them) can be
    reused as-is for Package Library authoring."""
    _require_sa_or_cm(current_user)
    await _assert_category_exists(db, category_id)
    _validate_taxonomy_fields(body.l0, body.l1, body.l2)
    # 2026-12-21 — Mandatory + cascade enforcement (chunk-3 miss, fixed
    # today). Same validator CCA/SP/PG already use. Runs BEFORE db.add so
    # a failed save never leaves a partial row behind.
    try:
        await assert_l2_elements_valid(
            db,
            l2_type=body.l2,
            elements=body.elements,
            is_special_input=body.is_special_input,
            frequency_days=body.frequency_days,
        )
    except L2ElementValidationError as e:
        _raise_pkg_l2_validation(e)
    elements_json = _elements_to_json(body.elements)
    cosh_names = await _resolve_cosh_names_for_elements(db, elements_json)
    row = PackageCropPractice(
        crop_cosh_id=crop_cosh_id,
        category_id=category_id,
        display_order=body.display_order,
        l0=body.l0, l1=body.l1, l2=body.l2,
        is_special_input=body.is_special_input,
        is_brand_locked=body.is_brand_locked,
        frequency_days=body.frequency_days,
        elements=elements_json,
        created_by=current_user.id,
    )
    _apply_derived_columns(row, elements_json, body.l0, cosh_names)
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _practice_to_out(row, name_by_id=await _resolve_cosh_names_for_practices(db, [row]))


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
    patch = body.model_dump(exclude_unset=True, by_alias=False)
    if any(k in patch for k in ("l0", "l1", "l2")):
        _validate_taxonomy_fields(
            patch.get("l0", row.l0) or "",
            patch.get("l1", row.l1) or "",
            patch.get("l2", row.l2) or "",
        )
    # Elements replace wholesale when provided — matches the modal's
    # save-overwrites-element-list semantics.
    elements_patch_present = "elements" in patch
    if elements_patch_present:
        new_elements = body.elements or []
        row.elements = _elements_to_json(new_elements)
    # Scalar patches.
    for k, v in patch.items():
        if k == "elements":
            continue
        setattr(row, k, v)
    # 2026-12-21 — Mandatory + cascade enforcement on edit (same chunk-3
    # miss as create). Validate against the POST-merge state so partial
    # patches (e.g. only `display_order` changed) don't drop through,
    # but a full-elements re-save that removed a mandatory field fails
    # BEFORE commit.
    try:
        await assert_l2_elements_valid(
            db,
            l2_type=row.l2,
            elements=[
                {
                    "element_type": k,
                    "value": (v or {}).get("value"),
                    "cosh_ref": (v or {}).get("cosh_ref"),
                }
                for k, v in (row.elements or {}).items()
            ],
            is_special_input=row.is_special_input,
            frequency_days=row.frequency_days,
        )
    except L2ElementValidationError as e:
        _raise_pkg_l2_validation(e)
    # Re-derive the flat columns if elements OR L0 moved. Cheap +
    # keeps convenience fields honest after any edit touching them.
    if elements_patch_present or "l0" in patch:
        cosh_names = await _resolve_cosh_names_for_elements(db, row.elements or {})
        _apply_derived_columns(row, row.elements or {}, row.l0, cosh_names)
    await db.commit()
    await db.refresh(row)
    return _practice_to_out(row, name_by_id=await _resolve_cosh_names_for_practices(db, [row]))


@router.delete(
    "/sa/package-practices/{practice_id}", status_code=204,
)
async def delete_practice(
    practice_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Hard delete, regardless of status. No downstream FK —
    destination Timeline Practices composed from a library row are
    independent copies, so deleting a published library row doesn't
    orphan anything farmer-facing."""
    _require_sa_or_cm(current_user)
    row = await db.get(PackageCropPractice, practice_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Practice not found")
    await db.delete(row)
    await db.commit()


@router.post(
    "/sa/package-practices/{practice_id}/publish",
    response_model=PracticeOut,
)
async def publish_practice(
    practice_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Flip DRAFT → ACTIVE. CP picker starts surfacing immediately on
    next refresh. No-op if already ACTIVE."""
    _require_sa_or_cm(current_user)
    row = await db.get(PackageCropPractice, practice_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Practice not found")
    if row.status != PackagePracticeStatus.ACTIVE:
        row.status = PackagePracticeStatus.ACTIVE
        await db.commit()
        await db.refresh(row)
    return _practice_to_out(row, name_by_id=await _resolve_cosh_names_for_practices(db, [row]))


@router.post(
    "/sa/package-practices/{practice_id}/unpublish",
    response_model=PracticeOut,
)
async def unpublish_practice(
    practice_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Flip ACTIVE → DRAFT. CP picker stops surfacing on next refresh.
    No-op if already DRAFT. Non-destructive: practice stays queryable
    + editable, just hidden from clients."""
    _require_sa_or_cm(current_user)
    row = await db.get(PackageCropPractice, practice_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Practice not found")
    if row.status != PackagePracticeStatus.DRAFT:
        row.status = PackagePracticeStatus.DRAFT
        await db.commit()
        await db.refresh(row)
    return _practice_to_out(row, name_by_id=await _resolve_cosh_names_for_practices(db, [row]))
