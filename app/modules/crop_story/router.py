"""Crop Story — SA Portal endpoints.

Entry point in SA Portal: Package Library → Practices → Crop page.
Both SA and CM roles can trigger generation (per user call 2026-12-21).

Routes:
  CCA-critical problems CRUD:
    GET    /sa/crop-story/{crop_cosh_id}/critical-problems
    POST   /sa/crop-story/{crop_cosh_id}/critical-problems
    PUT    /sa/crop-story/{crop_cosh_id}/critical-problems/{id}
    DELETE /sa/crop-story/{crop_cosh_id}/critical-problems/{id}

  Crop story generation + download:
    POST /sa/crop-story/{crop_cosh_id}/generate
    GET  /sa/crop-story/{crop_cosh_id}/versions
    GET  /sa/crop-story/{crop_cosh_id}/active
    GET  /sa/crop-story/{crop_cosh_id}/versions/{version_id}/download
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.modules.crop_story.models import (
    CcaCriticalProblem, CropStoryStatus, CropStoryVersion,
)
from app.modules.crop_story.schemas import (
    CcaCriticalProblemIn, CcaCriticalProblemOut,
    CropStoryActiveOut, CropStoryGenerateIn, CropStoryGenerateOut,
    CropStoryVersionOut,
)
from app.modules.package_library.router import _require_sa_or_cm
from app.modules.platform.models import User
from app.services.crop_story_service import compute_current_input_hash


router = APIRouter(tags=["Crop Story"])


# ── CCA-Critical Problems CRUD ────────────────────────────────────────

@router.get(
    "/sa/crop-story/{crop_cosh_id}/critical-problems",
    response_model=list[CcaCriticalProblemOut],
)
async def list_critical_problems(
    crop_cosh_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sa_or_cm(current_user)
    rows = (await db.execute(
        select(CcaCriticalProblem)
        .where(CcaCriticalProblem.crop_cosh_id == crop_cosh_id)
        .order_by(CcaCriticalProblem.display_order)
    )).scalars().all()
    return rows


@router.post(
    "/sa/crop-story/{crop_cosh_id}/critical-problems",
    response_model=CcaCriticalProblemOut,
    status_code=201,
)
async def create_critical_problem(
    crop_cosh_id: str,
    body: CcaCriticalProblemIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sa_or_cm(current_user)
    max_order = (await db.execute(
        select(func.coalesce(func.max(CcaCriticalProblem.display_order), 0))
        .where(CcaCriticalProblem.crop_cosh_id == crop_cosh_id)
    )).scalar_one()
    row = CcaCriticalProblem(
        crop_cosh_id=crop_cosh_id,
        problem_name=body.problem_name.strip(),
        stage_hint=(body.stage_hint or "").strip() or None,
        severity_note=(body.severity_note or "").strip() or None,
        display_order=int(max_order) + 1,
        created_by=current_user.id,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


@router.put(
    "/sa/crop-story/{crop_cosh_id}/critical-problems/{row_id}",
    response_model=CcaCriticalProblemOut,
)
async def update_critical_problem(
    crop_cosh_id: str, row_id: str,
    body: CcaCriticalProblemIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sa_or_cm(current_user)
    row = (await db.execute(
        select(CcaCriticalProblem).where(
            CcaCriticalProblem.id == row_id,
            CcaCriticalProblem.crop_cosh_id == crop_cosh_id,
        )
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, detail="not_found")
    row.problem_name = body.problem_name.strip()
    row.stage_hint = (body.stage_hint or "").strip() or None
    row.severity_note = (body.severity_note or "").strip() or None
    await db.commit()
    await db.refresh(row)
    return row


@router.delete(
    "/sa/crop-story/{crop_cosh_id}/critical-problems/{row_id}",
    status_code=204,
)
async def delete_critical_problem(
    crop_cosh_id: str, row_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sa_or_cm(current_user)
    row = (await db.execute(
        select(CcaCriticalProblem).where(
            CcaCriticalProblem.id == row_id,
            CcaCriticalProblem.crop_cosh_id == crop_cosh_id,
        )
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, detail="not_found")
    await db.delete(row)
    await db.commit()


# ── Crop Story generation + listing ───────────────────────────────────

@router.post(
    "/sa/crop-story/{crop_cosh_id}/generate",
    response_model=CropStoryGenerateOut,
    status_code=202,
)
async def generate_crop_story(
    crop_cosh_id: str,
    body: CropStoryGenerateIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Enqueue a new generation. 409 if one is already in-flight for
    this crop — the UI should block the button until /active flips
    back to inactive."""
    _require_sa_or_cm(current_user)

    # Concurrency gate.
    in_flight = (await db.execute(
        select(CropStoryVersion).where(
            CropStoryVersion.crop_cosh_id == crop_cosh_id,
            CropStoryVersion.status.in_([
                CropStoryStatus.PENDING.value,
                CropStoryStatus.GENERATING.value,
            ]),
        ).limit(1)
    )).scalar_one_or_none()
    if in_flight is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "generation_in_progress",
                "version_id": in_flight.id,
                "status": in_flight.status,
            },
        )

    next_version = (await db.execute(
        select(func.coalesce(func.max(CropStoryVersion.version), 0))
        .where(CropStoryVersion.crop_cosh_id == crop_cosh_id)
    )).scalar_one() + 1

    row = CropStoryVersion(
        crop_cosh_id=crop_cosh_id,
        version=int(next_version),
        status=CropStoryStatus.PENDING.value,
        generated_by_user_id=current_user.id,
        model_version=body.model,
        prompt_version="v1",
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)

    # Enqueue after the row is committed — avoids the race where the
    # Celery worker picks up the task before the row is visible.
    from app.tasks.crop_story import generate_crop_story_task
    task = generate_crop_story_task.delay(row.id)
    row.celery_task_id = task.id
    await db.commit()

    return CropStoryGenerateOut(
        version_id=row.id, version=row.version, celery_task_id=task.id,
    )


@router.get(
    "/sa/crop-story/{crop_cosh_id}/active",
    response_model=CropStoryActiveOut,
)
async def get_active_generation(
    crop_cosh_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sa_or_cm(current_user)
    row = (await db.execute(
        select(CropStoryVersion).where(
            CropStoryVersion.crop_cosh_id == crop_cosh_id,
            CropStoryVersion.status.in_([
                CropStoryStatus.PENDING.value,
                CropStoryStatus.GENERATING.value,
            ]),
        ).order_by(CropStoryVersion.created_at.desc()).limit(1)
    )).scalar_one_or_none()
    if row is None:
        return CropStoryActiveOut(active=False)
    return CropStoryActiveOut(
        active=True,
        version_id=row.id,
        status=row.status,
        started_at=row.started_at,
    )


@router.get(
    "/sa/crop-story/{crop_cosh_id}/versions",
    response_model=list[CropStoryVersionOut],
)
async def list_versions(
    crop_cosh_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Latest first. Computes `is_library_current` server-side by
    hashing the live inputs once per request and comparing to each
    version's baked `library_snapshot_hash`."""
    _require_sa_or_cm(current_user)
    rows = (await db.execute(
        select(CropStoryVersion)
        .where(CropStoryVersion.crop_cosh_id == crop_cosh_id)
        .order_by(CropStoryVersion.version.desc())
    )).scalars().all()
    if not rows:
        return []

    # Batch-resolve generator names.
    user_ids = {r.generated_by_user_id for r in rows if r.generated_by_user_id}
    name_by_id: dict[str, str] = {}
    if user_ids:
        users = (await db.execute(
            select(User).where(User.id.in_(user_ids))
        )).scalars().all()
        for u in users:
            name_by_id[u.id] = u.name or u.email or ""

    current_hash = await compute_current_input_hash(db, crop_cosh_id)

    out: list[CropStoryVersionOut] = []
    for r in rows:
        out.append(CropStoryVersionOut(
            id=r.id, crop_cosh_id=r.crop_cosh_id, version=r.version,
            status=r.status,
            generated_by_user_id=r.generated_by_user_id,
            generated_by_name=(
                name_by_id.get(r.generated_by_user_id or "", None)
            ),
            model_version=r.model_version,
            prompt_version=r.prompt_version,
            library_snapshot_hash=r.library_snapshot_hash,
            is_library_current=(
                r.library_snapshot_hash == current_hash
                if r.library_snapshot_hash else None
            ),
            s3_url=r.s3_url,
            error_message=r.error_message,
            input_token_count=r.input_token_count,
            output_token_count=r.output_token_count,
            created_at=r.created_at,
            started_at=r.started_at,
            completed_at=r.completed_at,
        ))
    return out


@router.get(
    "/sa/crop-story/{crop_cosh_id}/versions/{version_id}/download",
)
async def download_version(
    crop_cosh_id: str, version_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Redirect to the public S3 URL. The bucket uses public-read ACL
    with unguessable UUID keys — same pattern as brand-images. If you
    need signed URLs later, swap the redirect for a presign call."""
    _require_sa_or_cm(current_user)
    row = (await db.execute(
        select(CropStoryVersion).where(
            CropStoryVersion.id == version_id,
            CropStoryVersion.crop_cosh_id == crop_cosh_id,
        )
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, detail="not_found")
    if row.status != CropStoryStatus.READY.value or not row.s3_url:
        raise HTTPException(
            409, detail={"code": "not_ready", "status": row.status},
        )
    return RedirectResponse(url=row.s3_url, status_code=302)
