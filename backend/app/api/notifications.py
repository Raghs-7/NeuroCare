"""A patient can authorize one generic notice per channel after confirmation."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, StrictBool
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.routes import Store, Token
from app.core.security import Actor
from app.db.models import AuditEvent, ClinicalRecord, ConsentRecord, OutboxEvent, now
from app.providers.notifications import (
    Channel,
    DeliveryError,
    NotificationSettings,
    configuration,
    deliver,
)
from app.schemas import Input
from app.services.outbox import NOTICES
from app.services.queue import event
from app.services.sessions import Visit

router = APIRouter(prefix="/api/v1/notifications")
type Config = Annotated[NotificationSettings, Depends(configuration)]


class OptIn(Input):
    channel: Channel
    consent: StrictBool


class NotificationResponse(BaseModel):
    status: Literal["accepted", "queued"]


def confirmed(visit: Visit) -> bool:
    return bool(
        visit.last
        and visit.last.complete
        and not visit.last.urgent
        and visit.intake.field == "complete"
    )


async def available(
    store: Store, visit: Visit, config: NotificationSettings
) -> tuple[UUID | None, list[Channel]]:
    channels = config.channels()
    if not channels or not confirmed(visit):
        return None, []
    async with store.reports.db() as db:
        record = await db.scalar(
            select(ClinicalRecord.id)
            .join(ConsentRecord)
            .where(ConsentRecord.id == visit.id, ConsentRecord.expires_at > now())
        )
        if record is None:
            return None, []
        previous = set(
            await db.scalars(select(AuditEvent.action).where(AuditEvent.record_id == record))
        )
    return record, [channel for channel in channels if f"notify.{channel}.opt_in" not in previous]


@router.get("")
async def channels(store: Store, token: Token, config: Config) -> dict[str, list[Channel]]:
    visit = await store.get(token)
    _, remaining = await available(store, visit, config)
    return {"channels": remaining}


@router.post("", status_code=202)
async def notify(store: Store, token: Token, body: OptIn, config: Config) -> NotificationResponse:
    visit = await store.get(token)
    if not body.consent:
        raise HTTPException(422, "Explicit consent is required.")
    if body.channel not in config.channels():
        raise HTTPException(503, "This notification channel is unavailable.")
    async with visit.write_lock:
        visit = await store.get(token)
        record, remaining = await available(store, visit, config)
        if record is None or body.channel not in remaining:
            raise HTTPException(409, "No eligible report or a notice was already requested.")
        actor = Actor(visit.id, "patient")
        action = f"notify.{body.channel}"
        # Commit the opt-in before the network request, even when delivery is uncertain.
        try:
            async with store.reports.db.begin() as db:
                db.add(event(actor, f"{action}.opt_in", record))
                if store.reports.background:
                    db.add(OutboxEvent(kind=NOTICES, report_id=record, channel=body.channel))
        except IntegrityError:
            # A concurrent opt-in or withdrawal won the database race.
            raise HTTPException(409, "Notice no longer available.") from None
        if store.reports.background:
            return NotificationResponse(status="queued")
        await store.get(token)
        try:
            await deliver(config, body.channel)
            outcome = "accepted"
        except DeliveryError:
            outcome = "unconfirmed"
        async with store.reports.db.begin() as db:
            db.add(event(actor, action, record, outcome))
        if outcome != "accepted":
            raise HTTPException(502, "Delivery could not be confirmed. Your report is still saved.")
    return NotificationResponse(status="accepted")
