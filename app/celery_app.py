"""Celery application instance and beat schedule."""
from celery import Celery
from celery.schedules import crontab
from app.config import settings

# 2026-07-09 — Force-register every model module BEFORE the Celery
# app is created so SQLAlchemy's mapper cache resolves all cross-
# module relationships up front. Root cause of a silent worker bug
# on staging: `translate_field(PACKAGE_DESCRIPTION, ...)` reached the
# Package mapper, which has Timeline → ConditionalQuestion relations
# that reference StandardResponse. When StandardResponse's module
# wasn't loaded yet, `_configure_registries` raised
# `InvalidRequestError: expression 'StandardResponse' failed to
# locate a name`, the task caught it silently and returned
# {"error": ...}. Zero rows written; farmer sees English forever.
# Loading every models module here means the first task the worker
# picks up doesn't race on lazy imports.
import app.modules.platform.models  # noqa: F401
import app.modules.clients.models  # noqa: F401
import app.modules.advisory.models  # noqa: F401
import app.modules.subscriptions.models  # noqa: F401
import app.modules.orders.models  # noqa: F401
import app.modules.farmpundit.models  # noqa: F401
import app.modules.seed_mgmt.models  # noqa: F401
import app.modules.translations.models  # noqa: F401
import app.modules.qr.models  # noqa: F401
import app.modules.coaching.models  # noqa: F401
import app.modules.credit.models  # noqa: F401
import app.modules.crop_story.models  # noqa: F401

celery_app = Celery(
    "rootstalk",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
    include=[
        "app.tasks.alerts",
        "app.tasks.query_expiry",
        "app.tasks.order_expiry",
        "app.tasks.account_deletion",
        "app.tasks.snapshot_sweep",
        "app.tasks.payment_request_expiry",
        "app.tasks.share_link_reconciler",
        "app.tasks.assignment_expiry",
        "app.tasks.enterprise_license_lifecycle",
        "app.tasks.postpone_expiry",
        "app.tasks.timeline_archive",
        "app.tasks.translate_content",
        "app.tasks.translate_pv",
        "app.tasks.training_expiry",
        "app.tasks.internal_training_expiry",
        "app.tasks.promoter_stepdown_expiry",
        "app.tasks.coaching_expiry",
        "app.tasks.coaching_feedback_reminders",
        "app.tasks.credit_reminders",
        "app.tasks.pundit_exclusivity_expiry",
        "app.tasks.feature_access_expiry",
        "app.tasks.campaign_dispatch",
        "app.tasks.campaign_expiry",
        "app.tasks.campaign_schedule",
        "app.tasks.touchpoint_firing",
        "app.tasks.touchpoint_dispatch",
        "app.tasks.crop_story",
        "app.tasks.backup_health_monitor",
    ],
)


# asyncpg + asyncio.run() per-task pool race is handled at the engine
# level — `app.database.engine` uses `NullPool` so every task gets a
# fresh connection. No celery signal handlers needed; see
# `app/database.py` for the rationale.

celery_app.conf.beat_schedule = {
    # BL-09: Daily advisory alerts at 06:00 UTC (11:30 IST)
    "daily-advisory-alerts": {
        "task": "app.tasks.alerts.send_daily_alerts",
        "schedule": crontab(hour=6, minute=0),
    },
    # BL-12b: Hourly query expiry check
    "query-expiry-check": {
        "task": "app.tasks.query_expiry.expire_queries",
        "schedule": crontab(minute=0),   # every hour on the hour
    },
    # BL-10: Daily order expiry — mark stale orders EXPIRED
    "order-expiry-check": {
        "task": "app.tasks.order_expiry.expire_stale_orders",
        "schedule": crontab(hour=1, minute=0),  # 01:00 UTC daily
    },
    # 30-day grace deletion — permanently anonymise expired soft-deletes
    "anonymise-deleted-users": {
        "task": "app.tasks.account_deletion.anonymise_deleted_users",
        "schedule": crontab(hour=3, minute=0),  # 03:00 UTC daily
    },
    # Per-subscription versioning — defensive snapshot sweep at 02:00 UTC.
    # Catches any synchronous PO/VIEWED trigger misses.
    "snapshot-sweep": {
        "task": "app.tasks.snapshot_sweep.take_missing_snapshots",
        "schedule": crontab(hour=2, minute=0),
    },
    # 2026-05-29: hourly auto-cancel of payment requests past their
    # 24-hour expires_at. Notifies the farmer via FCM.
    "payment-request-expiry-check": {
        "task": "app.tasks.payment_request_expiry.expire_payment_requests",
        "schedule": crontab(minute=0),   # every hour on the hour
    },
    # 2026-05-29: share-link reconciliation safety net. Razorpay's
    # webhook is the primary path; this catches misses. Scheduled at
    # :15 so it runs AFTER the expire sweep at :00 — that way the
    # reconciler can resurrect any SHARE_LINK row the expire sweep
    # just cancelled while Razorpay's payment_link.paid was still in
    # transit. See app/tasks/share_link_reconciler.py.
    "share-link-reconcile-check": {
        "task": "app.tasks.share_link_reconciler.reconcile_share_link_payments",
        "schedule": crontab(minute=15),
    },
    # F-P B3 (2026-05-29): auto-expire PromoterAssignments older than
    # 72h. Scheduled at :30 to keep the per-minute event log readable
    # (payment-request expiry at :00, share-link reconciler at :15).
    # See app/tasks/assignment_expiry.py.
    "assignment-expiry-check": {
        "task": "app.tasks.assignment_expiry.expire_assignments",
        "schedule": crontab(minute=30),
    },
    # EL module (2026-05-30): daily sweep that fires expiry reminders
    # (30/23/16/9/2 days out) and flips ACTIVE → EXPIRED + Client
    # status → INACTIVE on the closure day. Scheduled at 01:30 UTC
    # (07:00 IST) so the closure email lands at the start of the
    # working day. See app/tasks/enterprise_license_lifecycle.py.
    "enterprise-license-lifecycle": {
        "task": "app.tasks.enterprise_license_lifecycle.sweep",
        "schedule": crontab(hour=1, minute=30),
    },
    # Orders V2 Batch 7: hourly auto-flip of POSTPONED items past
    # their postponed_until → NOT_AVAILABLE, so the farmer sees them
    # as Returned-needs-rerouting promptly. :45 keeps the per-minute
    # event log readable alongside the other hourly sweeps.
    "postpone-expiry-check": {
        "task": "app.tasks.postpone_expiry.sweep_expired_postpones",
        "schedule": crontab(minute=45),
    },
    # 2026-08-13 — U-turn: H-24 dealer heads-up for postpones about
    # to auto-flip. Runs hourly at :35 (a few minutes ahead of the
    # expiry sweep at :45 so the warning window and expiry window
    # never contend on the same run). Each postpone hits exactly one
    # warning-sweep window (23h30min – 24h30min from now) → exactly
    # one FCM per postpone.
    "postpone-warning-check": {
        "task": "app.tasks.postpone_expiry.sweep_postpone_warnings",
        "schedule": crontab(minute=35),
    },
    # Orders V2 Batch 8: hourly tandem-archive of OrderItems whose
    # timeline window has closed. Mirrors the advisory's hidden-past
    # behaviour on the order side. :50 keeps it adjacent to the
    # postpone sweep without colliding.
    "timeline-archive-check": {
        "task": "app.tasks.timeline_archive.archive_expired_timeline_items",
        "schedule": crontab(minute=50),
    },
    # Training Sandbox (2026-11-16 rewrite): hourly per-training-crop
    # soft-remove sweep. Each training Subscription carries its own
    # `auto_remove_at` stamped at farmer acceptance (farmer_responded_at
    # + 12d). Session-level timer was removed — CA Start/Close is now
    # the only session lever. :55 keeps the sweep on the same hourly
    # rhythm as the other :45/:50 house-keeping tasks.
    "training-expiry-check": {
        "task": "app.tasks.training_expiry.sweep_training_expiry",
        "schedule": crontab(minute=55),
    },
    # Promoter stepdown auto-revoke (2026-08-10): stepdown requests
    # sitting >7d without CA action get finalised so a promoter who's
    # checked out doesn't linger indefinitely. Hourly at :40 to keep
    # off the training / share-link / assignment collision zones.
    "promoter-stepdown-expiry-check": {
        "task": "app.tasks.promoter_stepdown_expiry.sweep_stepdown_requests",
        "schedule": crontab(minute=40),
    },
    # Pundit Exclusivity (2026-11-17): hourly auto-approve of
    # Pundit end-requests past the 7-day window so a ghosted CA
    # can't lock the Pundit in indefinitely. Mirrors the promoter-
    # stepdown pattern. :35 lands between stepdown and training
    # sweeps to spread the minute load.
    "pundit-exclusivity-expiry-check": {
        "task": "app.tasks.pundit_exclusivity_expiry.auto_approve_end_requests",
        "schedule": crontab(minute=35),
    },
    # Coaching Sandbox (2026-09-01): hourly sweep that flips ACTIVE
    # coaching sessions past 30 days from started_at to CLOSED_AUTO.
    # No WINDING_DOWN grace — coaching is practice, no in-flight
    # commitments. :20 to keep off the other minute-hot slots.
    "coaching-expiry-check": {
        "task": "app.tasks.coaching_expiry.sweep_expired_coaching_sessions",
        "schedule": crontab(minute=20),
    },
    # Coaching student feedback (2026-10-16): hourly scan of pending
    # Moment2 feedback rows. +48h sends student a reminder email;
    # +96h stamps coach_nudge_sent_at (frontend reads to show the
    # "reach out personally" nudge on the student card).
    "coaching-feedback-reminders": {
        "task": "app.tasks.coaching_feedback_reminders.sweep_feedback_reminders",
        "schedule": crontab(minute=25),
    },
    # CMS v1.1 (2026-09-14): daily dealer digest at 14:30 UTC = 20:00
    # IST — end of the working day, when dealers are most likely to
    # review their credit book. Silent if the dealer has nothing to
    # act on (no push spam).
    "credit-dealer-daily-digest": {
        "task": "app.tasks.credit_reminders.dispatch_dealer_daily_digest",
        "schedule": crontab(hour=14, minute=30),
    },
    # CMS v1.1: weekly overdue nudge to dealers, Monday 02:30 UTC =
    # 08:00 IST. Only fires if the dealer has non-zero outstanding.
    "credit-dealer-weekly-overdue": {
        "task": "app.tasks.credit_reminders.dispatch_dealer_weekly_overdue",
        "schedule": crontab(hour=2, minute=30, day_of_week=1),
    },
    # CMS v1.1: weekly summary to farmers, Sunday 02:30 UTC = 08:00
    # IST. Only fires if the farmer has non-zero total owed (or an
    # upcoming/overdue credit worth surfacing).
    "credit-farmer-weekly-summary": {
        "task": "app.tasks.credit_reminders.dispatch_farmer_weekly_summary",
        "schedule": crontab(hour=2, minute=30, day_of_week=0),
    },
    # Messaging (2026-11-22): hourly ACTIVE→EXPIRED sweep of
    # campaigns past their expires_at. :10 to spread the hourly load
    # off minute-zero. Idempotent.
    "campaign-expiry-sweep": {
        "task": "app.tasks.campaign_expiry.sweep_campaign_expiry",
        "schedule": crontab(minute=10),
    },
    # Messaging (2026-11-22 Phase 2E): every-minute sweep that flips
    # SCHEDULED → ACTIVE at send_at. Audience is snapshotted at
    # activation (not at /send time), so a Friday-morning send
    # captures the Friday-morning recipient set. See
    # app/tasks/campaign_schedule.py.
    "campaign-schedule-activate": {
        "task": "app.tasks.campaign_schedule.activate_scheduled_campaigns",
        "schedule": crontab(minute="*"),
    },
    # Subscription Touchpoints (2026-11-24 Phase T-C): daily firing
    # sweep at 06:00 UTC (11:30 IST) — paired with the BL-09 alerts
    # tick so farmers get one "morning dose" of new content. Walks
    # active assignments × active subs, matches milestone crossings
    # since the last run (non-retroactive gate via assignment.
    # activated_at), writes touchpoint_recipients + enqueues
    # touchpoint_dispatch. See app/tasks/touchpoint_firing.py.
    "touchpoint-firing-daily": {
        "task": "app.tasks.touchpoint_firing.sweep_touchpoint_firings",
        "schedule": crontab(hour=6, minute=0),
    },
    # Feature Access (2026-11-22): daily audit log sweep at 00:15 UTC
    # (05:45 IST). Does NOT flip any status — expiry is a derived
    # computation (access_until < now on the latest row). Logs one
    # line per feature that silently expired in the last 24h so the
    # worker journal carries a breadcrumb even when the SA dashboard
    # isn't being watched. See app/tasks/feature_access_expiry.py.
    "feature-access-expiry-sweep": {
        "task": "app.tasks.feature_access_expiry.sweep_expiries",
        "schedule": crontab(hour=0, minute=15),
    },
    # 2026-12-14 — PWA OTP conversion-rate monitor. Fires every 15 min;
    # compares last-30-min OTP verify rate against 24h baseline. Pushes
    # FCM alerts to OTP_MONITOR_ALERT_PHONES (env override; default
    # three admin numbers hardcoded in the task) when conversion
    # collapses. Catches Draft4SMS outages the dashboard doesn't
    # explain (incident 2026-12-14 — "Success" on submit, silent drop
    # at operator, discovered by farmer complaints).
    "otp-conversion-monitor": {
        "task": "app.tasks.otp_conversion_monitor.check_otp_conversion",
        "schedule": crontab(minute="*/15"),
    },
    # 2026-12-17 — Internal Training (spec v0.3) nightly sweep at
    # 21:30 UTC = 03:00 IST (low-traffic window). Finds ACTIVE
    # sessions past ends_at (or 3-day cap), flips to ENDED, deletes
    # the workspace Client (CASCADE wipes subs/payments/orders/
    # advisories/feedback), deactivates +913xxx trainee accounts.
    # See app/tasks/internal_training_expiry.py.
    "internal-training-expiry-sweep": {
        "task": "app.tasks.internal_training_expiry.sweep_expired_training_sessions",
        "schedule": crontab(hour=21, minute=30),
    },
    # 2026-12-23 — Backup health monitor. Runs daily at 21:00 UTC
    # (02:30 IST) — 30 min AFTER the 20:00 UTC (01:30 IST) prod
    # pg_dump cron, giving the backup time to land + stamp its
    # SUCCESS row. Alerts on missing / stuck / failed / stale rows
    # via the same FCM + email fan-out used by the OTP monitor.
    # See app/tasks/backup_health_monitor.py.
    "backup-health-monitor": {
        "task": "app.tasks.backup_health_monitor.check_backup_health",
        "schedule": crontab(hour=21, minute=0),
    },
}

celery_app.conf.timezone = "UTC"
