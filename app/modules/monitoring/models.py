"""Operational monitoring tables.

These tables support INTERNAL operational concerns (alert debounce,
health-check history, etc) rather than domain features. Separated from
domain modules so a reader scanning `clients/` or `subscriptions/`
doesn't trip over infra plumbing.
"""
import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import BigInteger, DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _new_uuid() -> str:
    return str(uuid.uuid4())


class BackupHealthRun(Base):
    """Append-only log of backup-cron attempts. Shell script on prod
    inserts a STARTED row at launch, UPDATEs it to SUCCESS / FAILED at
    completion. A Celery beat task (`app/tasks/backup_health_monitor`)
    runs 30 min after the backup window, reads the latest row per
    `source`, and alerts (FCM + email) if:
      - no row exists for > 25 h (backup didn't run), OR
      - latest row is status='STARTED' and > 30 min old (script died), OR
      - latest row is status='FAILED', OR
      - latest row is status='SUCCESS' but completed_at < now - 25 h
        (stale — cron misfired yesterday and today's run hasn't landed).

    Multiple independent backup pipelines can co-exist via distinct
    `source` values (e.g. `prod_pg_dump_daily`, `s3_assets_weekly`, …).
    """
    __tablename__ = "backup_health_runs"
    __table_args__ = (
        Index("ix_backup_health_source_started", "source", "started_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    source: Mapped[str] = mapped_column(String(50), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    # STARTED | SUCCESS | FAILED. Plain string (not PG enum) so we can
    # add states without an ALTER TYPE.
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    file_name: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    file_size_bytes: Mapped[Optional[int]] = mapped_column(
        BigInteger, nullable=True,
    )
    duration_seconds: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True,
    )
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False,
    )


class OperationalAlertLog(Base):
    """One row per operational alert type we track. Primary key is the
    `alert_key` string — a stable identifier like
    `"otp_conversion_low"`. The row's `last_fired_at` is the debounce
    timestamp; tasks check this before emitting a new push so admins
    don't get flooded during a sustained outage.

    Kept minimal — if we need alert history for audit later, add an
    append-only sibling table. Current design is "latest-only"
    (upsert in place) because the debounce check needs O(1) lookup
    and we don't need history today.
    """
    __tablename__ = "operational_alert_log"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    alert_key: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    last_fired_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow,
    )
