"""Backup health monitor — alerts admins when the daily pg_dump cron
on prod stops producing fresh backups.

Signal: latest `BackupHealthRun` row for source='prod_pg_dump_daily'.
The shell script on prod inserts a STARTED row at launch and UPDATEs
to SUCCESS / FAILED at completion. This task fires every day at 21:00
UTC (02:30 IST, 30 min AFTER the 20:00 UTC backup window) and flags
any of:

  - No row at all (empty table on first ship, OR extended monitoring
    gap) — NOT alerted if the table is empty on day 1.
  - Latest row > 25 h stale — cron didn't run OR wrote a success
    yesterday and hasn't run today.
  - Latest row stuck at STARTED for > 30 min — script died mid-dump.
  - Latest row FAILED — script errored.

Alert fan-out mirrors `otp_conversion_monitor`: FCM push to admin
phones + SMTP email. Debounced via OperationalAlertLog
('backup_health_stale') so sustained failures don't spam admins.

Env overrides:
  BACKUP_MONITOR_ALERT_PHONES — comma-separated phone list (default:
    same three admin phones as OTP monitor).
  BACKUP_MONITOR_ALERT_EMAILS — comma-separated email list (default:
    same three admin emails as OTP monitor).
"""
import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.celery_app import celery_app
from app.database import AsyncSessionLocal
from app.modules.monitoring.models import BackupHealthRun, OperationalAlertLog
from app.modules.platform.models import User
from app.services.fcm_service import send_fcm


logger = logging.getLogger(__name__)


_SOURCE = "prod_pg_dump_daily"
_ALERT_KEY = "backup_health_stale"
# Same defaults as OTP monitor — operations can override per-channel.
_DEFAULT_ALERT_PHONES = ["9901399939", "9000889927", "8310550142"]
_DEFAULT_ALERT_EMAILS = [
    "yb@eywa.farm",
    "muniraj@tene-ag.com",
    "khazakhan@tene-ag.com",
]

# Thresholds
STALE_HOURS = 25             # alert if latest completed row older than this
STUCK_MINUTES = 30           # alert if STARTED row older than this
DEBOUNCE_MINUTES = 240       # don't re-alert within 4 h


# ── Phone → FCM-token lookup (same shape as otp_conversion_monitor) ──

def _normalise_phone_variants(phone: str) -> list[str]:
    p = phone.strip()
    if not p:
        return []
    if p.startswith("+"):
        bare = p.lstrip("+").lstrip("91") if p.startswith("+91") else p.lstrip("+")
    elif p.startswith("91") and len(p) == 12:
        bare = p[2:]
    else:
        bare = p
    out = {p, bare, f"+91{bare}", f"91{bare}"}
    return [x for x in out if x]


async def _lookup_fcm_tokens(db, phones: list[str]) -> list[tuple[str, str, str]]:
    variants: list[str] = []
    for ph in phones:
        variants.extend(_normalise_phone_variants(ph))
    if not variants:
        return []
    rows = (await db.execute(
        select(User).where(
            or_(*(User.phone == v for v in set(variants))),
            User.fcm_token.isnot(None),
        )
    )).scalars().all()
    return [(u.phone or "", u.id, u.fcm_token) for u in rows if u.fcm_token]


# ── Debounce ─────────────────────────────────────────────────────────

async def _recently_alerted(db) -> bool:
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
    now = datetime.now(timezone.utc)
    stmt = pg_insert(OperationalAlertLog).values(
        alert_key=_ALERT_KEY, last_fired_at=now,
    ).on_conflict_do_update(
        index_elements=["alert_key"],
        set_={"last_fired_at": now},
    )
    await db.execute(stmt)
    await db.commit()


# ── Email + FCM fan-out (mirror of otp_conversion_monitor) ───────────

def _send_email_alerts(title: str, body: str) -> int:
    raw = os.environ.get("BACKUP_MONITOR_ALERT_EMAILS", "")
    emails = [e.strip() for e in raw.split(",") if e.strip()] or _DEFAULT_ALERT_EMAILS
    if not emails:
        return 0
    from app.modules.clients.service import _send_email
    plain = f"{body}\n\n— RootsTalk backup monitor"
    html = (
        '<body style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;'
        'padding:24px;max-width:600px;margin:0 auto">'
        f'<h3 style="color:#b91c1c;margin:0 0 12px 0">{title}</h3>'
        f'<p style="font-size:14px;line-height:1.6;color:#334155">{body}</p>'
        '<p style="font-size:12px;color:#94a3b8;margin-top:24px">'
        '— RootsTalk backup monitor. This alert fires when the daily '
        'prod pg_dump cron stops producing fresh backups. See '
        'app/tasks/backup_health_monitor.py for the thresholds.</p>'
        '</body>'
    )
    sent = 0
    for email in emails:
        ok = _send_email(email, title, html, plain)
        if ok:
            sent += 1
            logger.info("Backup-monitor email sent to %s", email)
        else:
            logger.warning("Backup-monitor email failed for %s", email)
    return sent


async def _send_alerts(db, title: str, body: str, data: dict) -> dict:
    raw = os.environ.get("BACKUP_MONITOR_ALERT_PHONES", "")
    phones = [p.strip() for p in raw.split(",") if p.strip()] or _DEFAULT_ALERT_PHONES
    triples = await _lookup_fcm_tokens(db, phones)
    fcm_sent = 0
    for phone, user_id, token in triples:
        ok = await send_fcm(token, title, body, data)
        if ok:
            fcm_sent += 1
            logger.info("Backup-monitor FCM sent to %s (user %s)", phone, user_id[:8])
        else:
            logger.warning("Backup-monitor FCM failed for %s (user %s)", phone, user_id[:8])
    if not triples:
        logger.warning(
            "Backup-monitor had NO FCM-registered recipients from %s.",
            phones,
        )
    email_sent = _send_email_alerts(title, body)
    return {"fcm": fcm_sent, "email": email_sent}


# ── Core check ───────────────────────────────────────────────────────

async def _check_latest() -> dict:
    """Pull the latest BackupHealthRun for _SOURCE, classify its state,
    and alert if unhealthy. Returns a summary dict for the Celery result
    backend + test visibility."""
    async with AsyncSessionLocal() as db:
        latest = (await db.execute(
            select(BackupHealthRun)
            .where(BackupHealthRun.source == _SOURCE)
            .order_by(BackupHealthRun.started_at.desc())
            .limit(1)
        )).scalar_one_or_none()

        now = datetime.now(timezone.utc)
        stale_cutoff = now - timedelta(hours=STALE_HOURS)
        stuck_cutoff = now - timedelta(minutes=STUCK_MINUTES)

        problem: str | None = None
        detail: str = ""

        if latest is None:
            # No history AT ALL. On day 1 this is expected (table was just
            # created, cron hasn't fired yet). We don't want to alert on the
            # empty state. Only alert if the DB has been around long enough
            # that a backup SHOULD have landed — rough proxy: if there's a
            # row in operational_alert_log (any key), the monitor has been
            # alive for a day; otherwise we're still in bootstrap.
            any_alert_history = (await db.execute(
                select(OperationalAlertLog).limit(1)
            )).scalar_one_or_none()
            if any_alert_history is None:
                logger.info(
                    "Backup monitor: no BackupHealthRun rows yet "
                    "(bootstrap state). Skipping alert."
                )
                return {"status": "bootstrap", "alerted": False}
            # Table has alert history, so system has been running — a
            # missing backup is a real problem.
            problem = "no_backup_history"
            detail = (
                "No backup-cron runs have ever been recorded for source "
                f"'{_SOURCE}'. Cron on prod may not be installed."
            )
        elif latest.status == "STARTED" and latest.started_at < stuck_cutoff:
            problem = "stuck"
            age_min = int((now - latest.started_at).total_seconds() / 60)
            detail = (
                f"Latest backup run has been STARTED for {age_min} min "
                f"without completing. Script likely died mid-dump. "
                f"Row id: {latest.id[:8]}, file: {latest.file_name or '(none)'}."
            )
        elif latest.status == "FAILED":
            age_min = int((now - (latest.completed_at or latest.started_at)).total_seconds() / 60)
            problem = "failed"
            detail = (
                f"Latest backup run FAILED {age_min} min ago. "
                f"Error: {latest.error_message or '(not captured)'}. "
                f"Row id: {latest.id[:8]}."
            )
        elif latest.status == "SUCCESS" and (latest.completed_at or latest.started_at) < stale_cutoff:
            age_h = int((now - (latest.completed_at or latest.started_at)).total_seconds() / 3600)
            problem = "stale"
            detail = (
                f"Latest successful backup is {age_h} h old (cutoff: "
                f"{STALE_HOURS} h). Today's cron did not produce a "
                f"fresh backup. Last file: {latest.file_name or '(unknown)'}."
            )

        if problem is None:
            logger.info(
                "Backup monitor: latest run %s is healthy (status=%s, "
                "started_at=%s, file=%s).",
                latest.id[:8] if latest else "(none)",
                latest.status if latest else "n/a",
                latest.started_at if latest else "n/a",
                latest.file_name if latest else "n/a",
            )
            return {"status": "healthy", "alerted": False}

        logger.error("Backup monitor ALERT [%s]: %s", problem, detail)
        if await _recently_alerted(db):
            logger.info(
                "Backup monitor: alert debounced (last fired within "
                f"{DEBOUNCE_MINUTES} min)."
            )
            return {"status": problem, "alerted": False, "debounced": True}

        title = f"⚠️ Prod backup problem: {problem}"
        channels = await _send_alerts(
            db, title, detail,
            data={
                "kind": "backup_health_stale",
                "problem": problem,
            },
        )
        await _mark_alerted(db)
        return {
            "status": problem,
            "alerted": True,
            "detail": detail,
            "channels": channels,
        }


# ── Celery task entrypoint ───────────────────────────────────────────

@celery_app.task(
    name="app.tasks.backup_health_monitor.check_backup_health",
)
def check_backup_health() -> dict:
    """Celery beat entry. Scheduled daily at 21:00 UTC (02:30 IST) —
    30 min after the 20:00 UTC backup window, so a healthy backup has
    had time to finish + stamp its SUCCESS row."""
    return asyncio.run(_check_latest())
