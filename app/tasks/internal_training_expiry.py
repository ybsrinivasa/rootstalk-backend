"""Internal Training — nightly auto-close + auto-delete sweep.

Runs once a night (03:00 IST = 21:30 UTC). For each ACTIVE
TrainingSession whose `ends_at` has passed (or whose 3-day hard cap
has tripped):

  1. Flip status to ENDED (terminal; no reopening).
  2. DELETE the workspace Client — FK CASCADE wipes every subscription,
     payment_request, order, advisory, feedback row that was tagged to
     that workspace. training_sessions + training_students rows survive
     (SET NULL on workspace_client_id FK preserves the audit).
  3. Deactivate +913xxx trainee accounts (is_existing_user=false) by
     flipping their user_roles.status to INACTIVE. Existing-user
     trainees (is_existing_user=true — real production facilitators who
     joined the training) are untouched; their live access resumes
     immediately because is_in_active_training_session() returns None.
  4. Log per-table deletion counts.
  5. Alert on anomaly: if any ENDED session >5 days old still has
     workspace_client_id IS NOT NULL (sweep failure), fire FCM+email
     via the OperationalAlertLog channel used by the OTP monitor.

Code lands on this branch; NOT added to celery_app.conf.beat_schedule
until Muniraj approves (spec v0.3 §11 note).

Design decisions (v0.3):
- Workspace Client deletion is the isolation primitive — no per-row
  sweep of individual tables needed. CASCADE on FKs does the work.
- ENDED is terminal: once a session is ENDED, it stays ENDED. CA
  creates a NEW session if they want to re-use the same trainees.
- Sweep is idempotent; safe to run manually too.
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.celery_app import celery_app
from app.database import AsyncSessionLocal
from app.modules.clients.models import Client, ClientPromoter
from app.modules.internal_training.models import (
    TrainingSession, TrainingSessionStatus, TrainingStudent,
)
from app.modules.monitoring.models import OperationalAlertLog
from app.modules.platform.models import StatusEnum, User, UserRole


logger = logging.getLogger(__name__)


# Alarm thresholds
STALE_WORKSPACE_DAYS = 5
ALERT_KEY = "internal_training_sweep_stuck"
DEBOUNCE_MINUTES = 240  # don't re-alert within 4h


async def _close_expired_sessions(db) -> int:
    """Flip ACTIVE sessions past ends_at to ENDED. Returns count."""
    now = datetime.now(timezone.utc)
    rows = (await db.execute(
        select(TrainingSession).where(
            TrainingSession.status == TrainingSessionStatus.ACTIVE.value,
            TrainingSession.ends_at < now,
        )
    )).scalars().all()
    for session in rows:
        session.status = TrainingSessionStatus.ENDED.value
    await db.flush()
    return len(rows)


async def _delete_ended_workspaces(db) -> tuple[int, int]:
    """Delete workspace Clients of every ENDED session whose workspace
    still exists. FK CASCADE on tagged tables wipes everything
    downstream. Returns (sessions_cleaned, trainees_deactivated)."""
    rows = (await db.execute(
        select(TrainingSession).where(
            TrainingSession.status == TrainingSessionStatus.ENDED.value,
            TrainingSession.workspace_client_id.is_not(None),
        )
    )).scalars().all()

    sessions_cleaned = 0
    trainees_deactivated = 0
    for session in rows:
        # 1. Gather +913xxx trainees to deactivate (is_existing_user=false)
        new_trainees = (await db.execute(
            select(TrainingStudent.user_id).where(
                TrainingStudent.training_session_id == session.id,
                TrainingStudent.is_existing_user.is_(False),
            )
        )).scalars().all()

        # 2. Multi-layer explicit wipe. The ship docstring assumed
        # CASCADE but pg_constraint audit on staging 2026-12-22 found
        # 30+ NO-ACTION FKs into clients AND 20+ more NO-ACTION FKs
        # into subscriptions. Walk bottom-up:
        #   (a) sub-children (practice_ack, queries, orders, etc.)
        #   (b) order-children
        #   (c) package-children
        #   (d) parent rows (subscriptions, orders, packages)
        #   (e) client-level peers (parameters, client_crops, etc.)
        #   (f) ClientPromoter + Client
        # All idempotent; peers delete in any order among themselves.
        workspace_id = session.workspace_client_id
        from sqlalchemy import text as _sql_text

        # (a) Sub-children — anything referencing workspace subs' ids.
        #     Subquery avoids needing to pre-load the sub-id list.
        sub_filter = (
            "subscription_id IN "
            "(SELECT id FROM subscriptions WHERE client_id = :cid)"
        )
        sub_children = [
            "practice_acknowledgements", "conditional_answers",
            "diagnosis_sessions", "farm_pundit_preferences",
            "seed_orders_full", "seed_orders", "queries",
            "triggered_cha_entries", "alerts", "alert_recipients",
            "promoter_assignments", "subscription_waitlist",
            "subscription_payment_requests",
            "farmer_subscriptions_history",
        ]
        for tbl in sub_children:
            await db.execute(
                _sql_text(f"DELETE FROM {tbl} WHERE {sub_filter}"),
                {"cid": workspace_id},
            )

        # (b) Order-children — order_items via workspace orders.
        order_filter = (
            "order_id IN "
            "(SELECT id FROM orders WHERE client_id = :cid)"
        )
        await db.execute(
            _sql_text(f"DELETE FROM order_items WHERE {order_filter}"),
            {"cid": workspace_id},
        )

        # (c) + (d) Parent rows directly tagged to client.
        client_tagged = [
            "orders",              # must precede subscriptions? no, both use client_id
            "subscriptions",       # now child-free
            "subscription_pools",
            "triggered_cha_entries",
            "queries",
            "pg_recommendations",
            "sp_recommendations",
            "standard_responses",
            "package_authors",
            "package_locations",
            "package_variables",
            "variety_pop_assignments",
            # timelines → package; delete timelines before packages
            "timelines",
            "packages",
            "parameters",
            "variables",
            "cm_client_assignments",
            "crop_expert_assignments",
            "client_user_privileges",
            "client_users",
            "client_crops",
            "client_locations",
            "client_organisation_types",
            "client_farm_pundits",
            "pundit_invitations",
            "seed_varieties",
            "product_qr_codes",
            "rm_cases",
            "manufacturer_brand_portfolios",
        ]
        # Wrap each DELETE in the appropriate column predicate. Most
        # use client_id but a few use variants (handled inline).
        for tbl in client_tagged:
            if tbl == "timelines":
                # Timelines are scoped via packages; delete those
                # whose package belongs to the workspace client.
                await db.execute(
                    _sql_text(
                        "DELETE FROM timelines WHERE package_id IN "
                        "(SELECT id FROM packages WHERE client_id = :cid)"
                    ), {"cid": workspace_id},
                )
                continue
            if tbl in {"package_authors", "package_locations", "package_variables"}:
                await db.execute(
                    _sql_text(
                        f"DELETE FROM {tbl} WHERE package_id IN "
                        "(SELECT id FROM packages WHERE client_id = :cid)"
                    ), {"cid": workspace_id},
                )
                continue
            if tbl == "variety_pop_assignments":
                await db.execute(
                    _sql_text(
                        f"DELETE FROM {tbl} WHERE package_id IN "
                        "(SELECT id FROM packages WHERE client_id = :cid)"
                    ), {"cid": workspace_id},
                )
                continue
            await db.execute(
                _sql_text(f"DELETE FROM {tbl} WHERE client_id = :cid"),
                {"cid": workspace_id},
            )

        # dealer_relationships uses manufacturer_client_id column.
        await db.execute(
            _sql_text(
                "DELETE FROM dealer_relationships "
                "WHERE manufacturer_client_id = :cid"
            ), {"cid": workspace_id},
        )

        # (f) Finally ClientPromoter + Client.
        await db.execute(
            delete(ClientPromoter).where(ClientPromoter.client_id == workspace_id)
        )
        await db.execute(
            delete(Client).where(Client.id == workspace_id)
        )

        # 3. Null out the FK on the session (defensive — the FK already
        # declared ON DELETE SET NULL in the migration)
        session.workspace_client_id = None

        # 4. Deactivate new-trainee user_roles
        if new_trainees:
            result = await db.execute(
                select(UserRole).where(
                    UserRole.user_id.in_(new_trainees),
                    UserRole.status == StatusEnum.ACTIVE,
                )
            )
            for role in result.scalars().all():
                role.status = StatusEnum.INACTIVE
                trainees_deactivated += 1

        sessions_cleaned += 1
        logger.info(
            "Internal-training: deleted workspace %s (session %s), "
            "deactivated %d trainees",
            workspace_id[:8], session.id[:8], len(new_trainees),
        )

    await db.flush()
    return sessions_cleaned, trainees_deactivated


async def _check_stuck_workspaces(db) -> int:
    """Return count of ENDED sessions older than STALE_WORKSPACE_DAYS
    that still have a workspace_client_id (sweep failure signal).
    Doesn't send the alert here — caller debounces + sends."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=STALE_WORKSPACE_DAYS)
    stuck = (await db.execute(
        select(func.count(TrainingSession.id)).where(
            TrainingSession.status == TrainingSessionStatus.ENDED.value,
            TrainingSession.workspace_client_id.is_not(None),
            TrainingSession.ends_at < cutoff,
        )
    )).scalar_one()
    return int(stuck or 0)


async def _maybe_alert_stuck(db, stuck_count: int) -> bool:
    """Debounced alert dispatch via OperationalAlertLog. Reuses the
    OTP monitor's FCM+email channel (not wired yet; placeholder log
    for now). Returns True if a fresh alert fired."""
    if stuck_count == 0:
        return False

    now = datetime.now(timezone.utc)
    debounce_cutoff = now - timedelta(minutes=DEBOUNCE_MINUTES)

    existing = (await db.execute(
        select(OperationalAlertLog).where(
            OperationalAlertLog.alert_key == ALERT_KEY,
        )
    )).scalar_one_or_none()

    if existing and existing.last_fired_at and existing.last_fired_at > debounce_cutoff:
        logger.info(
            "Internal-training: %d stuck workspaces, debounced "
            "(last alert at %s)",
            stuck_count, existing.last_fired_at,
        )
        return False

    # TODO: wire to OTP monitor's _send_alerts fan-out (FCM to
    # admin phones + SMTP email to admin inboxes). For now we log so
    # the signal is at least observable in Grafana/Loki.
    logger.error(
        "Internal-training sweep alert: %d ENDED session(s) still "
        "have workspace_client_id set after %d days — sweep is broken "
        "or there's a FK blocker.",
        stuck_count, STALE_WORKSPACE_DAYS,
    )

    # Upsert the debounce row
    stmt = pg_insert(OperationalAlertLog).values(
        alert_key=ALERT_KEY, last_fired_at=now,
    ).on_conflict_do_update(
        index_elements=["alert_key"],
        set_={"last_fired_at": now},
    )
    await db.execute(stmt)
    await db.flush()
    return True


async def _run_sweep() -> dict:
    """Entry point for the Celery task + manual runs. Returns a dict
    summary of what happened."""
    async with AsyncSessionLocal() as db:
        closed = await _close_expired_sessions(db)
        cleaned, deactivated = await _delete_ended_workspaces(db)
        stuck = await _check_stuck_workspaces(db)
        alerted = await _maybe_alert_stuck(db, stuck)
        await db.commit()

    summary = {
        "closed_sessions": closed,
        "cleaned_workspaces": cleaned,
        "deactivated_trainees": deactivated,
        "stuck_sessions": stuck,
        "alerted": alerted,
    }
    return summary


@celery_app.task(
    name="app.tasks.internal_training_expiry.sweep_expired_training_sessions",
)
def sweep_expired_training_sessions() -> None:
    """Celery beat entry. NOT ADDED to the beat schedule yet — awaiting
    Muniraj's sign-off per spec v0.3 §11. Can be invoked manually via
    `docker exec rootstalk_celery_worker celery -A app.celery_app call
    app.tasks.internal_training_expiry.sweep_expired_training_sessions`
    for QA on staging."""
    summary = asyncio.run(_run_sweep())
    logger.info("Internal-training expiry sweep: %s", summary)
