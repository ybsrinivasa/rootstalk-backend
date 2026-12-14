"""OTP conversion-rate monitor — alerts admins when PWA farmer OTPs
stop arriving at user handsets.

Signal: ratio of `PhoneOTP.used=True` to total `PhoneOTP` rows in a
30-min rolling window. Under normal conditions this sits at ~0.80–0.90
(users request → receive SMS → enter code within ~2 min). When the
ratio collapses toward zero, something downstream of our backend
(Draft4SMS → operator → handset) has broken.

This is a PRODUCT-LEVEL signal. Catches every failure mode:
  - Draft4SMS operator-IP outages (incident 2026-12-14 — "Success"
    on submit, silent drop at operator)
  - DLT template revocation
  - Sender ID (`EYFARM`) suspension by TRAI
  - Draft4SMS account issues (credit exhausted, API key rotated)
  - Our own backend bugs (500s on verify, etc.)

Alert fan-out: FCM push to admin phones listed in
`OTP_MONITOR_ALERT_PHONES` env var (comma-separated, default set below).

Debounce: `operational_alert_log` table keyed on `otp_conversion_low`.
Don't re-alert within `DEBOUNCE_MINUTES` of the previous push.

Schedule: every 15 minutes via celery beat.
"""
import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.celery_app import celery_app
from app.database import AsyncSessionLocal
from app.modules.auth.models import PhoneOTP
from app.modules.monitoring.models import OperationalAlertLog
from app.modules.platform.models import User
from app.services.fcm_service import send_fcm


logger = logging.getLogger(__name__)


# Hardcoded defaults — operations can override via env without a code
# push. Three initial recipients per user call 2026-12-14.
_DEFAULT_ALERT_PHONES = ["9901399939", "9000889927", "8310550142"]
# Email fallback channel — does NOT depend on FCM registration state
# or device liveness. SMTP via the existing _send_email helper. Env
# override: OTP_MONITOR_ALERT_EMAILS (comma-separated).
_DEFAULT_ALERT_EMAILS = [
    "yb@eywa.farm",
    "muniraj@tene-ag.com",
    "khazakhan@tene-ag.com",
]
_ALERT_KEY = "otp_conversion_low"

# Tuning knobs. 15-min task cadence + 30-min window = overlap but each
# alert decision uses the full 30-min data. Minimum-requests gate
# avoids false positives at low-traffic hours (e.g. 3am IST).
WINDOW_MINUTES = 30
DEBOUNCE_MINUTES = 120
MIN_REQUESTS = 5          # don't alert on <5 OTP requests in window
BASELINE_LOOKBACK_HOURS = 24
HARD_FLOOR_CONVERSION = 0.30   # alert if below this regardless of baseline
RELATIVE_DROP_RATIO = 0.50     # or if below 50% of 24h baseline


def _normalise_phone_variants(phone: str) -> list[str]:
    """Phones get stored in multiple shapes depending on how the user
    was created. Match the three common variants."""
    p = phone.strip().lstrip("+")
    if p.startswith("91") and len(p) == 12:
        bare = p[2:]
    else:
        bare = p
    return [bare, f"+91{bare}", f"91{bare}"]


async def _lookup_fcm_tokens(db, phones: list[str]) -> list[tuple[str, str, str]]:
    """Return (phone, user_id, fcm_token) triples for users with a
    live FCM token. Each input phone may map to multiple users (PWA +
    portal split); we return all with tokens."""
    all_variants: list[str] = []
    for p in phones:
        all_variants.extend(_normalise_phone_variants(p))
    rows = (await db.execute(
        select(User).where(User.phone.in_(all_variants), User.fcm_token.isnot(None))
    )).scalars().all()
    return [(u.phone, u.id, u.fcm_token) for u in rows]


async def _compute_conversion(db, window_minutes: int, ended_minutes_ago: int = 0):
    """Count PhoneOTP rows + how many were used, over the window
    [now - window_minutes - ended_minutes_ago, now - ended_minutes_ago].
    Returns (total, used, conversion)."""
    now = datetime.now(timezone.utc)
    end = now - timedelta(minutes=ended_minutes_ago)
    start = end - timedelta(minutes=window_minutes)
    total = (await db.execute(
        select(func.count()).select_from(PhoneOTP).where(
            PhoneOTP.created_at >= start, PhoneOTP.created_at < end,
        )
    )).scalar() or 0
    used = (await db.execute(
        select(func.count()).select_from(PhoneOTP).where(
            PhoneOTP.created_at >= start, PhoneOTP.created_at < end,
            PhoneOTP.used.is_(True),
        )
    )).scalar() or 0
    conversion = (used / total) if total > 0 else None
    return total, used, conversion


async def _recently_alerted(db) -> bool:
    """True if we already emitted this alert in the last
    DEBOUNCE_MINUTES. Checked before firing a new push so admins
    don't get spammed during a sustained outage."""
    row = (await db.execute(
        select(OperationalAlertLog).where(
            OperationalAlertLog.alert_key == _ALERT_KEY,
        )
    )).scalar_one_or_none()
    if row is None:
        return False
    age = datetime.now(timezone.utc) - row.last_fired_at
    return age < timedelta(minutes=DEBOUNCE_MINUTES)


async def _mark_alerted(db) -> None:
    """Upsert the debounce anchor. Postgres `ON CONFLICT` keeps this
    to one row per alert_key regardless of how many tasks race."""
    now = datetime.now(timezone.utc)
    stmt = pg_insert(OperationalAlertLog).values(
        alert_key=_ALERT_KEY, last_fired_at=now,
    ).on_conflict_do_update(
        index_elements=["alert_key"],
        set_={"last_fired_at": now},
    )
    await db.execute(stmt)
    await db.commit()


def _send_email_alerts(title: str, body: str) -> int:
    """Fan out an SMTP email to the admin email list. Separate from the
    FCM fan-out so the two channels are independent — a broken FCM
    token on one admin doesn't deprive others of the email, and vice
    versa. Reuses the existing `_send_email` helper to inherit the
    same SMTP creds + logging surface as onboarding emails."""
    raw = os.environ.get("OTP_MONITOR_ALERT_EMAILS", "")
    emails = [e.strip() for e in raw.split(",") if e.strip()] or _DEFAULT_ALERT_EMAILS
    if not emails:
        return 0
    # Local import — avoids a module-level dependency from tasks on a
    # clients submodule (and the clients module's own import graph).
    from app.modules.clients.service import _send_email
    plain = f"{body}\n\n— RootsTalk OTP monitor"
    html = (
        '<body style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;'
        'padding:24px;max-width:600px;margin:0 auto">'
        f'<h3 style="color:#b91c1c;margin:0 0 12px 0">{title}</h3>'
        f'<p style="font-size:14px;line-height:1.6;color:#334155">{body}</p>'
        '<p style="font-size:12px;color:#94a3b8;margin-top:24px">'
        '— RootsTalk OTP monitor. This alert fires when PWA OTP '
        'verify-rate drops; see app/tasks/otp_conversion_monitor.py '
        'for the thresholds.</p>'
        '</body>'
    )
    sent = 0
    for email in emails:
        ok = _send_email(email, title, html, plain)
        if ok:
            sent += 1
            logger.info("OTP-monitor email sent to %s", email)
        else:
            logger.warning("OTP-monitor email failed for %s", email)
    return sent


async def _send_alerts(db, title: str, body: str, data: dict) -> dict:
    """Fan out BOTH an FCM push and an SMTP email to the admin alert
    lists. Returns a dict `{fcm: N, email: M}` with per-channel success
    counts. Each channel runs independently — one failing doesn't
    affect the other.

    Returning a dict (not an int) makes it easy to tell at a glance
    which channel landed during triage; both channels are expected to
    be live for a real alert to reach admins reliably (FCM tokens
    decay, SMTP is persistent — they're complements).
    """
    # FCM channel
    raw = os.environ.get("OTP_MONITOR_ALERT_PHONES", "")
    phones = [p.strip() for p in raw.split(",") if p.strip()] or _DEFAULT_ALERT_PHONES
    triples = await _lookup_fcm_tokens(db, phones)
    fcm_sent = 0
    for phone, user_id, token in triples:
        ok = await send_fcm(token, title, body, data)
        if ok:
            fcm_sent += 1
            logger.info("OTP-monitor FCM sent to %s (user %s)", phone, user_id[:8])
        else:
            logger.warning("OTP-monitor FCM failed for %s (user %s)", phone, user_id[:8])
    if not triples:
        logger.warning(
            "OTP-monitor had NO FCM-registered recipients from %s.",
            phones,
        )
    # Email channel — runs even if FCM landed zero so admins still get
    # the alert when every FCM token happens to be stale.
    email_sent = _send_email_alerts(title, body)
    return {"fcm": fcm_sent, "email": email_sent}


async def _run_check() -> dict:
    """Core logic: compute current + baseline conversion, decide if
    alert should fire, fan out. Returns a dict summary for the task
    log — useful when tailing Celery output during triage."""
    async with AsyncSessionLocal() as db:
        cur_total, cur_used, cur_conv = await _compute_conversion(
            db, WINDOW_MINUTES,
        )
        # Baseline uses the 24h window up to WINDOW_MINUTES ago (so the
        # current window isn't part of its own baseline).
        base_total, base_used, base_conv = await _compute_conversion(
            db, BASELINE_LOOKBACK_HOURS * 60,
            ended_minutes_ago=WINDOW_MINUTES,
        )

        summary = {
            "cur_total": cur_total, "cur_used": cur_used, "cur_conv": cur_conv,
            "base_total": base_total, "base_used": base_used, "base_conv": base_conv,
        }

        # Guard 1: not enough traffic to be confident
        if cur_total < MIN_REQUESTS:
            summary["decision"] = "skipped_low_traffic"
            return summary
        # Guard 2: no baseline yet (fresh DB or long outage)
        if base_conv is None or base_total < MIN_REQUESTS:
            # Fall back to hard-floor check only
            if cur_conv is not None and cur_conv < HARD_FLOOR_CONVERSION:
                summary["decision"] = "alert_hard_floor"
            else:
                summary["decision"] = "skipped_no_baseline"
                return summary
        else:
            # Alert if current is below hard floor OR a big drop from baseline
            if cur_conv is None or cur_conv < HARD_FLOOR_CONVERSION:
                summary["decision"] = "alert_hard_floor"
            elif cur_conv < RELATIVE_DROP_RATIO * base_conv:
                summary["decision"] = "alert_relative_drop"
            else:
                summary["decision"] = "healthy"
                return summary

        # Debounce
        if await _recently_alerted(db):
            summary["decision"] += "_debounced"
            return summary

        # Compose + send
        title = "⚠️ RootsTalk PWA — OTP delivery issue"
        pct_cur = f"{cur_conv * 100:.0f}%" if cur_conv is not None else "0%"
        pct_base = f"{base_conv * 100:.0f}%" if base_conv is not None else "n/a"
        body = (
            f"OTP conversion dropped to {pct_cur} in the last "
            f"{WINDOW_MINUTES} min ({cur_used}/{cur_total}). "
            f"Baseline: {pct_base}. Check Draft4SMS."
        )
        channels = await _send_alerts(db, title, body, data={
            "type": "OTP_CONVERSION_LOW",
            "cur_total": cur_total,
            "cur_used": cur_used,
            "cur_conv": pct_cur,
            "base_conv": pct_base,
        })
        summary["channels_sent"] = channels
        await _mark_alerted(db)
        return summary


@celery_app.task(name="app.tasks.otp_conversion_monitor.check_otp_conversion")
def check_otp_conversion() -> dict:
    """Celery entry point — runs every 15 min via beat schedule.
    Returns the decision summary (visible in Celery task logs)."""
    result = asyncio.run(_run_check())
    logger.info("OTP-monitor: %s", result)
    return result
