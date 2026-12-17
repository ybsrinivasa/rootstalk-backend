from datetime import datetime
from pydantic import BaseModel, EmailStr
from typing import Optional, List
from app.modules.platform.models import RoleType, StatusEnum


# ── PWA (Phone OTP) ────────────────────────────────────────────────────────────

class PhoneOtpRequest(BaseModel):
    phone: str


class PhoneOtpVerify(BaseModel):
    phone: str
    otp_code: str


# ── Admin Portal (Email + Password) ────────────────────────────────────────────

class AdminLoginRequest(BaseModel):
    email: EmailStr
    password: str
    client_short_name: str | None = None


# ── Shared ─────────────────────────────────────────────────────────────────────

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class RoleOut(BaseModel):
    role_type: RoleType
    status: StatusEnum

    class Config:
        from_attributes = True


class UserOut(BaseModel):
    id: str
    phone: Optional[str] = None
    email: Optional[str] = None
    name: Optional[str] = None
    language_code: str
    roles: List[RoleOut] = []
    portal_role: Optional[str] = None  # deprecated; use portal_roles
    portal_roles: List[str] = []  # all ACTIVE ClientUser roles at the bound client
    pwa_roles: List[str] = []
    is_sa: bool = False  # True iff email matches settings.sa_email
    # Tenant binding (2026-05-18). Surfaced from the JWT claim set at
    # portal-login time. Frontend MUST seed its local rt_cp_client
    # from these — pre-login branding fetches drift; the token can't.
    client_id: Optional[str] = None
    client_short_name: Optional[str] = None
    # CM impersonation flag (2026-05-18). True when the bound user
    # has an ACTIVE CM-EDIT assignment for the bound client. Frontend
    # uses this to grant full CA-equivalent sidebar visibility.
    is_cm_for_this_client: bool = False
    # Farmer profile fields (2026-05-20). Surfaced so the PWA Profile
    # page can render name + location + GPS in one `/auth/me` call
    # instead of stitching together /auth/me + /auth/me/location.
    # All optional — fresh farmer accounts won't have them set yet.
    state_cosh_id: Optional[str] = None
    district_cosh_id: Optional[str] = None
    sub_district_cosh_id: Optional[str] = None
    gps_lat: Optional[float] = None
    gps_lng: Optional[float] = None
    photo_url: Optional[str] = None
    # Role-setup gates (2026-05-21). The PWA drawer reads these to
    # decide "Switch to my Shop" vs "Open my Shop / Set up →" and
    # to gate /dealer/home and /facilitator/home. WITHOUT these
    # being declared on the schema Pydantic silently strips them
    # from the response — easy trap.
    facilitator_declared_at: Optional[datetime] = None
    dealer_profile_complete: bool = False
    # 2026-06-24 — Server-driven price so PWA stops hardcoding "₹199" /
    # "₹20" in i18n strings. Defaults match production values.
    subscription_amount_inr: int = 199
    query_amount_inr: int = 20
    # Coaching Sandbox context (2026-09-01). None for non-students;
    # for coaching students in an OPEN session, holds session status
    # + coach name + reference client name + workspace_client_id +
    # assigned_pwa_roles. Drives the persistent purple banner across
    # every PWA/portal screen. WITHOUT this being declared on the
    # schema Pydantic strips it from the response.
    coaching_context: Optional[dict] = None
    # 2026-12-17 — Internal Training (spec v0.3) context. Non-null when
    # the user is a trainee in an ACTIVE session. Drives the amber
    # banner + role-switcher lock. Previously the loader populated this
    # in /auth/me but UserOut didn't declare it, so FastAPI silently
    # stripped it — PWA never got it, banner never showed, Expert role
    # was never locked. Burned for ~3 debug cycles 2026-12-17.
    training_context: Optional[dict] = None
    # 2026-09-09 — Farmer privacy: when True, dealers viewing this
    # farmer's ledger see anonymised "Purchased From Another Dealer"
    # rows. Default False. Farmer toggles it on their PWA profile.
    share_cross_dealer_purchases: bool = False

    class Config:
        from_attributes = True
