"""Operational monitoring tables.

These tables support INTERNAL operational concerns (alert debounce,
health-check history, etc) rather than domain features. Separated from
domain modules so a reader scanning `clients/` or `subscriptions/`
doesn't trip over infra plumbing.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _new_uuid() -> str:
    return str(uuid.uuid4())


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
