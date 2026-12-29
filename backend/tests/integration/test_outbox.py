"""Synthetic work only. Set OPD_TEST_KAFKA_BOOTSTRAP_SERVERS to exercise a lab broker."""

import asyncio
import os
import ssl
from contextlib import suppress
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import certifi
import pytest
from fastapi import HTTPException
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import Settings
from app.core.encryption import RecordCipher
from app.core.security import Actor
from app.db.engine import make_engine
from app.db.models import Base, OutboxEvent, now
from app.providers.notifications import NotificationSettings
from app.services.appointments import Calendar
from app.services.conversation import Intake
from app.services.outbox import APPOINTMENTS, MAX_ATTEMPTS, REPORTS, Envelope, Outbox
from app.services.queue import ReportQueue
from app.services.reports import build_report
from app.worker import publisher, subscribe, transport


@pytest.fixture
async def outbox():
    config = Settings(provider="rules", database_url=SecretStr("sqlite+aiosqlite:///:memory:"))
    engine = make_engine(config)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        reports = ReportQueue(
            async_sessionmaker(engine, expire_on_commit=False),
            RecordCipher(config),
            outbox_mode="direct",
        )
        yield Outbox(reports, NotificationSettings(enabled=False))
    finally:
        await engine.dispose()


async def jobs(outbox):
    async with outbox.reports.db() as db:
        return (await db.scalars(select(OutboxEvent).order_by(OutboxEvent.created_at))).all()


async def test_atomic_final_turn_retries_and_revocation(outbox):
    queue = outbox.reports
    visit = uuid4()
    await queue.accept(visit, now())
    assert await queue.visit_status(visit) is None
    report = build_report(Intake())
    await queue.add(visit, report, turn_key=b"same")
    assert await queue.visit_status(visit) == b"same"
    await queue.add(visit, build_report(Intake()), turn_key=b"same")
    with pytest.raises(HTTPException) as conflict:
        await queue.add(visit, report, turn_key=b"different")
    assert conflict.value.status_code == 409
    # A failed business transaction cannot leak an outbox event.
    with pytest.raises(IntegrityError):
        await queue.add(visit, report)
    assert [job.kind for job in await jobs(outbox)] == [REPORTS]
    await queue.end(visit, withdraw=True)
    with pytest.raises(HTTPException) as expired:
        await queue.visit_status(visit)
    assert expired.value.status_code == 401
    with pytest.raises(HTTPException):
        await queue.add(visit, report, turn_key=b"same")


async def test_appointment_changes_and_direct_processing(outbox):
    queue = outbox.reports
    actor = Actor(uuid4(), "patient")
    await queue.accept(actor.id, now())
    async with queue.db.begin() as db:
        calendar = Calendar(db, outbox_mode="direct")
        slot = (await calendar.patient(actor)).slots[1]
        await calendar.reserve(actor, slot)
        await calendar.update(actor, slot)
    assert [job.kind for job in await jobs(outbox)] == [APPOINTMENTS, APPOINTMENTS]
    assert await outbox.dispatch()
    assert await outbox.dispatch()
    assert not await outbox.dispatch()
    assert all(job.status == "done" and not job.report_id for job in await jobs(outbox))


async def test_relay_lease_backoff_dead_letter_and_expiry(outbox):
    async with outbox.reports.db.begin() as db:
        db.add(OutboxEvent(kind=REPORTS))
    unavailable = AsyncMock(side_effect=OSError("unavailable"))
    for attempt in range(1, MAX_ATTEMPTS + 1):
        assert await outbox.dispatch(unavailable)
        assert not await outbox.dispatch(unavailable)
        async with outbox.reports.db.begin() as db:
            row = (await db.scalars(select(OutboxEvent))).one()
            assert row.attempts == attempt
            assert row.status == ("dead" if attempt == MAX_ATTEMPTS else "pending")
            row.available_at = now()
            row.created_at = now() - timedelta(days=2)
    assert not await outbox.dispatch(unavailable)
    await outbox.reports.cleanup()
    assert not await jobs(outbox)


async def test_consumer_ack_before_relay_status_and_duplicate_delivery(outbox):
    async with outbox.reports.db.begin() as db:
        db.add(OutboxEvent(kind=REPORTS))

    async def fast_consumer(item):
        assert set(item.model_dump()) == {"event_id", "type", "work_ref"}
        await outbox.consume(item.model_copy(update={"work_ref": uuid4()}))
        assert (await jobs(outbox))[0].status == "pending"
        await outbox.consume(item)
        await outbox.consume(item)

    assert await outbox.dispatch(fast_consumer)
    assert (await jobs(outbox))[0].status == "done"


async def test_malformed_messages_discarded_and_failed_effect_unacknowledged(outbox, monkeypatch):
    job = Envelope(event_id=uuid4(), type=REPORTS, work_ref=uuid4())
    payload = job.model_dump_json().encode()
    broker = AsyncMock()
    broker.__aiter__.return_value = [
        SimpleNamespace(value=b"invalid"),
        SimpleNamespace(value=payload, topic=REPORTS, key=uuid4().bytes),
        SimpleNamespace(value=payload, topic=APPOINTMENTS, key=job.work_ref.bytes),
        SimpleNamespace(value=payload, topic=REPORTS, key=job.work_ref.bytes),
    ]
    monkeypatch.setattr("app.worker.AIOKafkaConsumer", MagicMock(return_value=broker))
    consume = AsyncMock(side_effect=OSError("database offline"))
    monkeypatch.setattr(outbox, "consume", consume)
    with pytest.raises(OSError):
        await subscribe(outbox, "unused", "test", REPORTS)
    consume.assert_awaited_once_with(job)
    assert broker.commit.await_count == 3
    broker.stop.assert_awaited_once()


def test_kafka_tls_verifies_hostname_and_never_falls_back(tmp_path):
    assert transport(None) == {}
    with pytest.raises(OSError):
        transport(str(tmp_path / "missing.crt"))
    options = transport(certifi.where())
    assert options["security_protocol"] == "SSL"
    assert options["ssl_context"].check_hostname
    assert options["ssl_context"].verify_mode == ssl.CERT_REQUIRED


async def test_kafka_round_trip(outbox, monkeypatch):
    servers = os.environ.get("OPD_TEST_KAFKA_BOOTSTRAP_SERVERS")
    if not servers:
        pytest.skip("Set OPD_TEST_KAFKA_BOOTSTRAP_SERVERS to an isolated Kafka lab.")
    ca_file = os.environ.get("OPD_KAFKA_CA_FILE")
    visit = uuid4()
    await outbox.reports.accept(visit, now())
    await outbox.reports.add(visit, build_report(Intake()))
    (job,) = await jobs(outbox)
    async with publisher(servers, ca_file=ca_file) as publish:
        assert await outbox.dispatch(publish)
    assert (await jobs(outbox))[0].status == "published"

    received = asyncio.Event()
    original = outbox.consume

    async def observe(item):
        await original(item)
        if item.event_id == job.id:
            received.set()

    monkeypatch.setattr(outbox, "consume", observe)
    consumer = asyncio.create_task(
        subscribe(outbox, servers, f"opd-test-{uuid4()}", REPORTS, ca_file=ca_file)
    )
    try:
        await asyncio.wait_for(received.wait(), timeout=25)
    finally:
        consumer.cancel()
        with suppress(asyncio.CancelledError):
            await consumer
    assert (await jobs(outbox))[0].status == "done"
