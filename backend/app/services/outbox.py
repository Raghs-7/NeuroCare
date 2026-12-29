"""Transactional background work. Broker messages contain only opaque references."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import func, select, update

from app.core.encryption import RecordIntegrityError
from app.db.models import AuditEvent, ClinicalRecord, ConsentRecord, OutboxEvent, now
from app.providers.notifications import DeliveryError, NotificationSettings, deliver

if TYPE_CHECKING:
    from app.services.queue import ReportQueue

REPORTS = "reports.queue_changed.v1"
APPOINTMENTS = "appointments.changed.v1"
NOTICES = "notices.requested.v1"
MAX_ATTEMPTS = 6
log = logging.getLogger(__name__)


class Envelope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    event_id: UUID
    type: Literal["reports.queue_changed.v1", "appointments.changed.v1", "notices.requested.v1"]
    work_ref: UUID


type Publish = Callable[[Envelope], Awaitable[None]]


class Outbox:
    def __init__(self, reports: "ReportQueue", settings: NotificationSettings):
        self.reports = reports
        self.settings = settings

    async def _claim(self) -> tuple[Envelope, int] | None:
        """Release row locks before any broker or provider request.

        available_at doubles as the lease deadline after a claim. The attempt
        number fences a late relay acknowledgement after another worker took over.
        """
        async with self.reports.db.begin() as db:
            stamp = now()
            row = await db.scalar(
                select(OutboxEvent)
                .where(OutboxEvent.status == "pending", OutboxEvent.available_at <= stamp)
                .order_by(OutboxEvent.available_at, OutboxEvent.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if not row:
                return None
            row.attempts += 1
            row.available_at = stamp + timedelta(seconds=45)
            return (
                Envelope(event_id=row.id, type=row.kind, work_ref=row.work_ref),
                row.attempts,
            )

    async def dispatch(self, publish: Publish | None = None) -> bool:
        """Run one direct handler or publish one job with a bounded retry policy."""
        claim = await self._claim()
        if not claim:
            return False
        envelope, attempt = claim
        if publish is None:
            await self.consume(envelope)
            return True
        try:
            async with asyncio.timeout(25):
                await publish(envelope)
            status = "published"
        except (OSError, TimeoutError):
            status = "dead" if attempt >= MAX_ATTEMPTS else "pending"
            log.warning("Broker publication failed. Outbox state %s", status)
        async with self.reports.db.begin() as db:
            # A fast Kafka consumer may have already committed the effect.
            await db.execute(
                update(OutboxEvent)
                .where(
                    OutboxEvent.id == envelope.event_id,
                    OutboxEvent.status == "pending",
                    OutboxEvent.attempts == attempt,
                )
                .values(
                    status=status,
                    available_at=now() + timedelta(seconds=2 ** min(attempt, MAX_ATTEMPTS)),
                )
            )
        return True

    async def consume(self, envelope: Envelope) -> None:
        """Resolve the authoritative row and deduplicate by event ID.

        Each event type has one logical handler. Completion on this same row
        survives both broker redelivery and a switch to direct dispatch.
        """
        async with self.reports.db.begin() as db:
            row = await db.scalar(
                select(OutboxEvent)
                .where(
                    OutboxEvent.id == envelope.event_id,
                    OutboxEvent.kind == envelope.type,
                    OutboxEvent.work_ref == envelope.work_ref,
                    OutboxEvent.status.in_(("pending", "published")),
                    OutboxEvent.attempts > 0,
                )
                .with_for_update()
            )
            if row is None:
                return  # Duplicate, expired or withdrawn.
            if row.kind != NOTICES:
                # Postgres delivers this generic refresh hint only on commit.
                # Readers must still fetch the authorized view through the API.
                if db.get_bind().dialect.name == "postgresql":
                    await db.execute(select(func.pg_notify("opd_refresh", row.kind)))
                row.status = "done"
                return

            channel = row.channel
            if channel not in ("email", "whatsapp") or channel not in self.settings.channels():
                row.status = "cancelled"
                return
            report_id = row.report_id
            action = f"notify.{channel}"
            record = await db.scalar(
                select(ClinicalRecord)
                .join(ConsentRecord)
                .where(
                    ClinicalRecord.id == report_id,
                    ConsentRecord.expires_at > now(),
                    select(AuditEvent.id)
                    .where(
                        AuditEvent.record_id == report_id,
                        AuditEvent.actor_id == ConsentRecord.id,
                        AuditEvent.action == f"{action}.opt_in",
                        AuditEvent.outcome == "success",
                    )
                    .exists(),
                )
            )
            try:
                if not record or self.reports._read(record).urgent:
                    row.status = "cancelled"
                    return
            except (RecordIntegrityError, ValidationError):
                # Never put failure details or ciphertext into a dead-letter payload.
                row.status = "dead"
                return
            # Claim the unique (report_id, channel) before releasing the transaction.
            # Even a process crash during an external send must never trigger a repeat.
            row.status = "uncertain"

        try:
            await deliver(self.settings, channel)
            outcome = "accepted"
        except DeliveryError:
            outcome = "unconfirmed"
        async with self.reports.db.begin() as db:
            if outcome == "accepted":
                await db.execute(
                    update(OutboxEvent)
                    .where(OutboxEvent.id == envelope.event_id)
                    .values(status="done")
                )
            db.add(
                AuditEvent(
                    actor_id=None,
                    role="system",
                    action=action,
                    record_id=report_id,
                    outcome=outcome,
                )
            )
