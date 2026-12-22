from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_db
from app.modules.auth.service import decode_token, get_user_by_id
from app.modules.platform.models import User, RoleType, StatusEnum

bearer = HTTPBearer()


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(bearer),
    db: AsyncSession = Depends(get_db),
) -> User:
    payload = decode_token(credentials.credentials)
    if not payload:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token")
    user = await get_user_by_id(db, payload["sub"])
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    # Single-device enforcement: if token has a jti and it doesn't match the user's
    # current_session_id, this token was issued for a previous device. Older tokens
    # without jti are still allowed (graceful migration — they expire naturally).
    token_jti = payload.get("jti")
    if token_jti and user.current_session_id and token_jti != user.current_session_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session ended — signed in on another device",
        )

    # Tenant isolation (2026-05-18): a portal-issued token carries a
    # `client_id` claim. Refuse if the path's {client_id} doesn't
    # match — this is the architectural gate that makes
    # `/client/{cid}/...` endpoints tenant-safe regardless of any
    # missing per-endpoint role checks. Tokens issued WITHOUT a
    # client_id claim (SA / CM / PWA logins) are allowed through here;
    # per-endpoint guards (_assert_cm_can_edit_client, etc.) still
    # apply downstream.
    token_client_id = payload.get("client_id")
    path_client_id = request.path_params.get("client_id")
    if token_client_id and path_client_id and token_client_id != path_client_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "cross_client_forbidden",
                "message": (
                    "This session is bound to a different company. "
                    "Sign out and sign back in to the company you need to access."
                ),
            },
        )
    # Stash for downstream introspection (e.g. /auth/me needs to
    # surface the bound client to the frontend).
    request.state.token_client_id = token_client_id
    request.state.token_client_short_name = payload.get("client_short_name")

    # 2026-09-12 — Coach-view tokens (minted by
    # POST /coaching/sessions/{sid}/students/{stid}/view-workspace)
    # let a coach read a student's workspace without logging the
    # student out. Two guarantees enforced here:
    #   (1) READ-ONLY: refuse any non-safe HTTP method. The token
    #       carries the student's identity + roles, so without this
    #       gate the coach could write via any endpoint the student
    #       could hit.
    #   (2) BYPASS the coaching-student session-status check below —
    #       the coach must be able to revisit CLOSED workspaces
    #       (certification review, grading, etc.); the normal
    #       "coaching_session_ended" force-logout applies only to
    #       the student's own OTP-issued token.
    is_coach_view = bool(payload.get("coach_view"))
    if is_coach_view:
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "coach_view_read_only",
                    "message": (
                        "This is a read-only coach view of the student's "
                        "workspace. Changes are not permitted."
                    ),
                },
            )
        request.state.coach_view = True
        request.state.coach_view_by = payload.get("coach_view_by")
        return user

    # 2026-10-16 — Hybrid access, student_readonly path. ARCHIVED
    # students log into the portal with a token carrying
    # `student_readonly=True`. Same enforcement as coach_view:
    # non-safe HTTP methods refused. Skips the coaching-session-ended
    # force-logout check below — the student IS allowed in, just
    # read-only.
    is_student_readonly = bool(payload.get("student_readonly"))
    if is_student_readonly:
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "student_readonly",
                    "message": (
                        "Your coaching workspace is in archive mode. "
                        "You can review your work but can't make changes."
                    ),
                },
            )
        request.state.student_readonly = True
        return user

    # 2026-09-12 — Coaching Sandbox: force-logout if the caller is a
    # coaching student whose session has moved beyond writeable states.
    # Login-time guards (`guard_coaching_student_login`) already refuse
    # fresh logins on bad states, but that leaves an already-authenticated
    # student able to keep making requests with an existing JWT until
    # it expires. This check applies to every authenticated request;
    # one extra DB round-trip only for users that actually have a
    # CoachingStudent row. Non-coaching users pass through unchanged.
    #
    # 2026-10-16 — Hybrid access: ACTIVE + GRACE are both writeable
    # states, so the force-logout fires only on NOT_YET_STARTED or
    # ARCHIVED. ARCHIVED students must re-login through the portal to
    # mint a read-only token (handled above); this ensures a writeable
    # JWT minted during GRACE stops working the moment grace ends.
    from app.modules.coaching.service import (
        get_coaching_student_for_user,
    )
    from app.modules.coaching.models import (
        CoachingSession, CoachingSessionAccessState,
    )
    coaching_student = await get_coaching_student_for_user(db, user.id)
    if coaching_student is not None:
        session = await db.get(CoachingSession, coaching_student.session_id)
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={
                    "code": "coaching_session_ended",
                    "message": (
                        "Your coaching session has ended. Sign in again "
                        "with your real phone if you'd like to keep using "
                        "RootsTalk."
                    ),
                },
            )
        access_state = session.access_state()
        if access_state not in (
            CoachingSessionAccessState.ACTIVE,
            CoachingSessionAccessState.GRACE,
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={
                    "code": "coaching_session_ended",
                    "message": (
                        "Your coaching session has ended. Sign in again "
                        "with your real phone if you'd like to keep using "
                        "RootsTalk."
                    ),
                },
            )

    # 2026-12-17 — Internal Training force-logout. If the caller is a
    # trainee whose session has ENDED and this JWT was minted BEFORE
    # the session's ends_at, 401 so the PWA redirects to login. The
    # training banner disappears + the trainee is kicked out.
    # - Synthetic +913xxx trainees can't re-OTP (no SMS gateway for
    #   that range once session is ENDED) → effectively locked out.
    # - Real-user trainees OTP-login again, mint a fresh token with
    #   iat > ends_at, and resume their normal production access.
    # Pass through if the trainee is currently in an ACTIVE session
    # (banner / context handle the live UX). Pre-deploy tokens without
    # `iat` are also force-logged-out — safer default given this is a
    # training-scoped gate that only touches users with a
    # TrainingStudent row.
    from app.modules.internal_training.models import (
        TrainingSession as _TS, TrainingSessionStatus as _TSS,
        TrainingStudent as _TStu,
    )
    _in_active = (await db.execute(
        select(_TS.id)
        .join(_TStu, _TStu.training_session_id == _TS.id)
        .where(
            _TStu.user_id == user.id,
            _TS.status == _TSS.ACTIVE.value,
        )
        .limit(1)
    )).scalar_one_or_none()
    if _in_active is None:
        # Fetch both the Session AND the TrainingStudent so we can
        # distinguish synthetic +913xxx trainees (is_existing_user=
        # false) from real-user trainees (is_existing_user=true).
        # Design per ship memo 2026-12-17: real users can re-OTP
        # after session end and resume production access; synthetic
        # trainees have NO production life and must stay locked out.
        _last_ended_row = (await db.execute(
            select(_TS, _TStu.is_existing_user)
            .join(_TStu, _TStu.training_session_id == _TS.id)
            .where(
                _TStu.user_id == user.id,
                _TS.status == _TSS.ENDED.value,
            )
            .order_by(_TS.ends_at.desc())
            .limit(1)
        )).first()
        if _last_ended_row is not None:
            _last_ended, _is_existing_user = _last_ended_row
            if _last_ended.ends_at is not None:
                from datetime import datetime as _dt, timezone as _tz
                # 2026-12-22 — synthetic trainee hard-gate (YB-reported
                # bug: Sriram +913999294241 re-OTP'd at 2026-12-18
                # 15:58 while session was stuck ACTIVE due to broken
                # sweep → new token.iat > session.ends_at → old iat-
                # based gate let him through forever. Synthetic
                # trainees get 401 regardless of iat).
                if not _is_existing_user:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail={
                            "code": "training_session_ended",
                            "message": (
                                "Your training session has ended. "
                                "Please sign in again."
                            ),
                        },
                    )
                _iat_raw = payload.get("iat")
                if _iat_raw is None:
                    _token_iat = None
                elif isinstance(_iat_raw, (int, float)):
                    _token_iat = _dt.fromtimestamp(_iat_raw, tz=_tz.utc)
                else:
                    _token_iat = _iat_raw
                ends_at = _last_ended.ends_at
                if ends_at.tzinfo is None:
                    ends_at = ends_at.replace(tzinfo=_tz.utc)
                if _token_iat is None or _token_iat < ends_at:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail={
                            "code": "training_session_ended",
                            "message": (
                                "Your training session has ended. "
                                "Please sign in again."
                            ),
                        },
                    )

    return user


def require_roles(*roles: RoleType):
    async def _check(current_user: User = Depends(get_current_user)) -> User:
        active_roles = {r.role_type for r in current_user.roles if r.status == StatusEnum.ACTIVE}
        if not active_roles.intersection(set(roles)):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient permissions")
        return current_user
    return _check


require_sa = require_roles(RoleType.CONTENT_MANAGER)  # placeholder — SA is checked by email in service
require_cm = require_roles(RoleType.CONTENT_MANAGER)
