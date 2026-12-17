"""Internal Training — CA Portal + SA Portal HTTP endpoints.

URL convention: `/client/{client_id}/internal-training/...` for CA
Portal (same shape as `/client/{client_id}/training/...` Farmer
Training Sandbox). SA cross-client oversight at `/admin/internal-
training/...`.

Coverage in this first pass:
- Session CRUD + lifecycle (list/create/detail/patch/delete/start/end)
- Trainee CRUD (list is rolled into session detail; add/patch/remove)
- SA cross-client oversight list

NOT in this pass (follow-up commits):
- Shadow-login read-only impersonation
- PWA trainee endpoints (banner payload, role switcher)
- Push-assign bypass + ₹1 Razorpay self-subscribe wiring
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.modules.clients.models import Client
from app.modules.internal_training import service as svc
from app.modules.internal_training.models import (
    TrainingSession, TrainingSessionStatus, TrainingStudent,
)
from app.modules.internal_training.schemas import (
    TrainingPushAssignIn, TrainingPushAssignOut,
    TrainingSessionCreate, TrainingSessionDetail, TrainingSessionOut,
    TrainingSessionPatch, TrainingSessionSAOut, TrainingStudentCreate,
    TrainingStudentOut, TrainingStudentPatch,
)
from app.modules.platform.models import User


router = APIRouter(tags=["internal-training"])


# ── CA Portal: session CRUD ────────────────────────────────────────────

@router.get(
    "/client/{client_id}/internal-training/sessions",
    response_model=list[TrainingSessionOut],
)
async def list_sessions(
    client_id: str,
    status: Annotated[str | None, Query()] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List all Internal Training sessions for this Client. CA-gated."""
    await svc.assert_internal_training_enabled(db, client_id)
    await svc.assert_ca_for_client(db, current_user, client_id)

    q = (
        select(TrainingSession, func.count(TrainingStudent.id).label("student_count"))
        .outerjoin(
            TrainingStudent,
            TrainingStudent.training_session_id == TrainingSession.id,
        )
        .where(TrainingSession.real_client_id == client_id)
        .group_by(TrainingSession.id)
        .order_by(TrainingSession.created_at.desc())
    )
    if status:
        q = q.where(TrainingSession.status == status.upper())

    rows = (await db.execute(q)).all()
    out: list[TrainingSessionOut] = []
    for sess, count in rows:
        item = TrainingSessionOut.model_validate(sess)
        item.student_count = int(count or 0)
        out.append(item)
    return out


@router.post(
    "/client/{client_id}/internal-training/sessions",
    response_model=TrainingSessionOut,
    status_code=201,
)
async def create_session(
    client_id: str,
    payload: TrainingSessionCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    real_client = await svc.assert_internal_training_enabled(db, client_id)
    await svc.assert_ca_for_client(db, current_user, client_id)

    session = await svc.create_session(
        db,
        real_client=real_client,
        name=payload.name,
        starts_at=payload.starts_at,
        ends_at=payload.ends_at,
        created_by_user=current_user,
        crop_cosh_id=payload.crop_cosh_id,
        notes=payload.notes,
    )
    await db.commit()
    return TrainingSessionOut.model_validate(session)


@router.get(
    "/client/{client_id}/internal-training/sessions/{session_id}",
    response_model=TrainingSessionDetail,
)
async def get_session(
    client_id: str,
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await svc.assert_internal_training_enabled(db, client_id)
    await svc.assert_ca_for_client(db, current_user, client_id)

    session = (await db.execute(
        select(TrainingSession).where(
            TrainingSession.id == session_id,
            TrainingSession.real_client_id == client_id,
        )
    )).scalar_one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")

    students = (await db.execute(
        select(TrainingStudent, User.phone, User.state_cosh_id, User.district_cosh_id)
        .join(User, User.id == TrainingStudent.user_id)
        .where(TrainingStudent.training_session_id == session.id)
        .order_by(TrainingStudent.joined_at.asc())
    )).all()

    # 2026-12-17 — Resolve state + district names in a single batched
    # call so the CA Portal shows readable labels instead of cosh_ids.
    from app.services.i18n_cosh import resolve_names_by_cosh_id
    location_ids: set[str] = set()
    for _student, _phone, s_id, d_id in students:
        if s_id:
            location_ids.add(s_id)
        if d_id:
            location_ids.add(d_id)
    name_by_cosh_id = await resolve_names_by_cosh_id(
        db, location_ids, current_user.language_code or "en",
    ) if location_ids else {}

    # 2026-12-16 — DON'T use model_validate(session) here. The
    # TrainingSessionDetail schema has a `students` field, and Pydantic's
    # from_attributes walker would try to access session.students (the
    # ORM relationship) which triggers a lazy-load inside async context
    # → MissingGreenlet → 500. Build the DTO by hand instead.
    students_out: list[TrainingStudentOut] = []
    for student, phone, s_id, d_id in students:
        s = TrainingStudentOut.model_validate(student)
        s.phone = phone
        s.state_cosh_id = s_id
        s.district_cosh_id = d_id
        s.state_name = name_by_cosh_id.get(s_id) if s_id else None
        s.district_name = name_by_cosh_id.get(d_id) if d_id else None
        students_out.append(s)

    return TrainingSessionDetail(
        id=session.id,
        real_client_id=session.real_client_id,
        workspace_client_id=session.workspace_client_id,
        name=session.name,
        crop_cosh_id=session.crop_cosh_id,
        starts_at=session.starts_at,
        ends_at=session.ends_at,
        status=session.status,
        created_by_user_id=session.created_by_user_id,
        created_at=session.created_at,
        notes=session.notes,
        student_count=len(students_out),
        students=students_out,
    )


@router.patch(
    "/client/{client_id}/internal-training/sessions/{session_id}",
    response_model=TrainingSessionOut,
)
async def patch_session(
    client_id: str,
    session_id: str,
    payload: TrainingSessionPatch,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await svc.assert_internal_training_enabled(db, client_id)
    await svc.assert_ca_for_client(db, current_user, client_id)

    session = await _get_session_or_404(db, client_id, session_id)
    patch = payload.model_dump(exclude_unset=True, exclude_none=True)
    session = await svc.patch_session(db, session, patch)
    await db.commit()
    return TrainingSessionOut.model_validate(session)


@router.delete(
    "/client/{client_id}/internal-training/sessions/{session_id}",
    status_code=204,
)
async def delete_session(
    client_id: str,
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await svc.assert_internal_training_enabled(db, client_id)
    await svc.assert_ca_for_client(db, current_user, client_id)

    session = await _get_session_or_404(db, client_id, session_id)
    await svc.delete_session(db, session)
    await db.commit()


@router.post(
    "/client/{client_id}/internal-training/sessions/{session_id}/start",
    response_model=TrainingSessionOut,
)
async def start_session(
    client_id: str,
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await svc.assert_internal_training_enabled(db, client_id)
    await svc.assert_ca_for_client(db, current_user, client_id)

    session = await _get_session_or_404(db, client_id, session_id)
    session = await svc.start_session(db, session, actor=current_user)
    await db.commit()
    return TrainingSessionOut.model_validate(session)


@router.post(
    "/client/{client_id}/internal-training/sessions/{session_id}/end",
    response_model=TrainingSessionOut,
)
async def end_session(
    client_id: str,
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await svc.assert_internal_training_enabled(db, client_id)
    await svc.assert_ca_for_client(db, current_user, client_id)

    session = await _get_session_or_404(db, client_id, session_id)
    session = await svc.end_session(db, session, actor=current_user)
    await db.commit()
    return TrainingSessionOut.model_validate(session)


# ── CA Portal: trainee CRUD ────────────────────────────────────────────

@router.post(
    "/client/{client_id}/internal-training/sessions/{session_id}/students",
    response_model=TrainingStudentOut,
    status_code=201,
)
async def add_student(
    client_id: str,
    session_id: str,
    payload: TrainingStudentCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await svc.assert_internal_training_enabled(db, client_id)
    await svc.assert_ca_for_client(db, current_user, client_id)

    session = await _get_session_or_404(db, client_id, session_id)
    student = await svc.add_student(
        db,
        session=session,
        name=payload.name,
        phone=payload.phone,
        assigned_roles=payload.assigned_roles,
        state_cosh_id=payload.state_cosh_id,
        district_cosh_id=payload.district_cosh_id,
    )
    await db.commit()
    user_row = (await db.execute(
        select(User.phone, User.state_cosh_id, User.district_cosh_id)
        .where(User.id == student.user_id)
    )).one()
    out = TrainingStudentOut.model_validate(student)
    out.phone = user_row.phone
    out.state_cosh_id = user_row.state_cosh_id
    out.district_cosh_id = user_row.district_cosh_id
    from app.services.i18n_cosh import resolve_names_by_cosh_id
    ids = {i for i in (user_row.state_cosh_id, user_row.district_cosh_id) if i}
    names = await resolve_names_by_cosh_id(
        db, ids, current_user.language_code or "en",
    ) if ids else {}
    out.state_name = names.get(user_row.state_cosh_id) if user_row.state_cosh_id else None
    out.district_name = names.get(user_row.district_cosh_id) if user_row.district_cosh_id else None
    return out


@router.patch(
    "/client/{client_id}/internal-training/sessions/{session_id}/students/{student_id}",
    response_model=TrainingStudentOut,
)
async def patch_student(
    client_id: str,
    session_id: str,
    student_id: str,
    payload: TrainingStudentPatch,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await svc.assert_internal_training_enabled(db, client_id)
    await svc.assert_ca_for_client(db, current_user, client_id)

    session = await _get_session_or_404(db, client_id, session_id)
    student = (await db.execute(
        select(TrainingStudent).where(
            TrainingStudent.id == student_id,
            TrainingStudent.training_session_id == session_id,
        )
    )).scalar_one_or_none()
    if student is None:
        raise HTTPException(status_code=404, detail="Trainee not found")

    patch = payload.model_dump(exclude_unset=True, exclude_none=True)
    student = await svc.patch_student(db, student, session, patch)
    await db.commit()
    user_row = (await db.execute(
        select(User.phone, User.state_cosh_id, User.district_cosh_id)
        .where(User.id == student.user_id)
    )).one()
    out = TrainingStudentOut.model_validate(student)
    out.phone = user_row.phone
    out.state_cosh_id = user_row.state_cosh_id
    out.district_cosh_id = user_row.district_cosh_id
    from app.services.i18n_cosh import resolve_names_by_cosh_id
    ids = {i for i in (user_row.state_cosh_id, user_row.district_cosh_id) if i}
    names = await resolve_names_by_cosh_id(
        db, ids, current_user.language_code or "en",
    ) if ids else {}
    out.state_name = names.get(user_row.state_cosh_id) if user_row.state_cosh_id else None
    out.district_name = names.get(user_row.district_cosh_id) if user_row.district_cosh_id else None
    return out


@router.delete(
    "/client/{client_id}/internal-training/sessions/{session_id}/students/{student_id}",
    status_code=204,
)
async def remove_student(
    client_id: str,
    session_id: str,
    student_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await svc.assert_internal_training_enabled(db, client_id)
    await svc.assert_ca_for_client(db, current_user, client_id)

    session = await _get_session_or_404(db, client_id, session_id)
    student = (await db.execute(
        select(TrainingStudent).where(
            TrainingStudent.id == student_id,
            TrainingStudent.training_session_id == session_id,
        )
    )).scalar_one_or_none()
    if student is None:
        raise HTTPException(status_code=404, detail="Trainee not found")

    await svc.remove_student(db, student, session)
    await db.commit()


# ── PWA: trainee's own-session context ─────────────────────────────────

@router.get("/pwa/internal-training/my-session/roster")
async def pwa_my_session_roster(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Called by the PWA facilitator push-assign page. Returns:
    - Session basics (id, name, workspace_client_id)
    - Other trainees in this session (excluding caller)
    - All ACTIVE packages in the real Client's catalogue

    Only trainee-facilitators realistically need this; backend doesn't
    gate on role (that's the push-assign endpoint's job). 404 if the
    user isn't currently in an ACTIVE training session.
    """
    from app.modules.advisory.models import Package, PackageStatus
    session = await svc.is_in_active_training_session(db, current_user.id)
    if session is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "not_in_active_training",
                "message": "You are not in an active training session.",
            },
        )

    # Trainees in this session (excluding self)
    rows = (await db.execute(
        select(TrainingStudent, User.phone, User.name)
        .join(User, User.id == TrainingStudent.user_id)
        .where(
            TrainingStudent.training_session_id == session.id,
            TrainingStudent.user_id != current_user.id,
        )
        .order_by(TrainingStudent.name.asc())
    )).all()
    other_trainees = [
        {
            "user_id": s.user_id,
            "name": s.name or uname or "(unnamed)",
            "phone": uphone or "",
            "assigned_roles": list(s.assigned_roles or []),
        }
        for s, uphone, uname in rows
    ]

    # Published (ACTIVE) packages in the real Client's catalogue
    pkg_rows = (await db.execute(
        select(Package).where(
            Package.client_id == session.real_client_id,
            Package.status == PackageStatus.ACTIVE,
        ).order_by(Package.name.asc())
    )).scalars().all()
    packages = [
        {
            "id": p.id,
            "name": p.name,
            "crop_cosh_id": p.crop_cosh_id,
        }
        for p in pkg_rows
    ]

    return {
        "session_id": session.id,
        "session_name": session.name,
        "workspace_client_id": session.workspace_client_id,
        "other_trainees": other_trainees,
        "packages": packages,
    }


# ── PWA: trainee-facilitator push-assign ───────────────────────────────

@router.post(
    "/pwa/internal-training/sessions/{session_id}/push-assign",
    response_model=TrainingPushAssignOut,
    status_code=201,
)
async def push_assign(
    session_id: str,
    payload: TrainingPushAssignIn,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Trainee-facilitator push-assigns a published package to a
    trainee-farmer in the same session. Free subscription (no Razorpay).
    All guards (actor is trainee+facilitator, target is trainee, package
    belongs to real Client, no duplicate) in svc.push_assign_package.
    """
    session = (await db.execute(
        select(TrainingSession).where(TrainingSession.id == session_id)
    )).scalar_one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")

    sub = await svc.push_assign_package(
        db,
        session=session,
        actor=current_user,
        trainee_user_id=payload.trainee_user_id,
        package_id=payload.package_id,
    )
    await db.commit()
    return TrainingPushAssignOut(
        subscription_id=sub.id,
        farmer_user_id=sub.farmer_user_id,
        package_id=sub.package_id,
        status=sub.status,
        client_id=sub.client_id,
    )


# ── SA Portal: cross-client oversight ──────────────────────────────────

@router.get(
    "/admin/internal-training/sessions",
    response_model=list[TrainingSessionSAOut],
)
async def sa_list_sessions(
    status: Annotated[str | None, Query()] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """SA-only: list Internal Training sessions across all Clients.
    Visibility unrestricted by CA scope — SA sees everything."""
    _require_sa(current_user)

    q = (
        select(
            TrainingSession,
            Client.full_name.label("real_client_name"),
            func.count(TrainingStudent.id).label("student_count"),
        )
        .join(Client, Client.id == TrainingSession.real_client_id)
        .outerjoin(
            TrainingStudent,
            TrainingStudent.training_session_id == TrainingSession.id,
        )
        .group_by(TrainingSession.id, Client.full_name)
        .order_by(TrainingSession.created_at.desc())
    )
    if status:
        q = q.where(TrainingSession.status == status.upper())

    out: list[TrainingSessionSAOut] = []
    for sess, cname, count in (await db.execute(q)).all():
        out.append(TrainingSessionSAOut(
            id=sess.id,
            real_client_id=sess.real_client_id,
            real_client_name=cname or "",
            name=sess.name,
            status=sess.status,
            starts_at=sess.starts_at,
            ends_at=sess.ends_at,
            student_count=int(count or 0),
            created_by_user_id=sess.created_by_user_id,
        ))
    return out


# ── Helpers ────────────────────────────────────────────────────────────

async def _get_session_or_404(
    db: AsyncSession, client_id: str, session_id: str,
) -> TrainingSession:
    session = (await db.execute(
        select(TrainingSession).where(
            TrainingSession.id == session_id,
            TrainingSession.real_client_id == client_id,
        )
    )).scalar_one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return session


def _require_sa(user: User) -> None:
    from app.config import settings
    if not (bool(settings.sa_email) and user.email == settings.sa_email):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "sa_required",
                "message": "This endpoint is SA-only.",
            },
        )
