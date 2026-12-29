"""Dispatch background work directly, relay to Kafka, or run Kafka consumer groups."""

import argparse
import asyncio
import logging
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer  # type: ignore[import-untyped]
from aiokafka.errors import KafkaError  # type: ignore[import-untyped]
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import Settings
from app.core.encryption import RecordCipher
from app.db.engine import make_engine
from app.providers.notifications import configuration
from app.services.outbox import APPOINTMENTS, NOTICES, REPORTS, Envelope, Outbox, Publish
from app.services.queue import ReportQueue

log = logging.getLogger(__name__)


async def drain(outbox: Outbox, publish: Publish | None = None) -> None:
    while True:
        if not await outbox.dispatch(publish):
            await asyncio.sleep(1)


def transport(ca_file: str | None) -> dict[str, object]:
    if ca_file is None:
        return {}
    return {"security_protocol": "SSL", "ssl_context": ssl.create_default_context(cafile=ca_file)}


@asynccontextmanager
async def publisher(servers: str, *, ca_file: str | None = None) -> AsyncIterator[Publish]:
    producer = AIOKafkaProducer(
        bootstrap_servers=servers,
        enable_idempotence=True,
        request_timeout_ms=10000,
        **transport(ca_file),
    )

    async def publish(item: Envelope) -> None:
        try:
            await producer.send_and_wait(
                item.type, value=item.model_dump_json().encode(), key=item.work_ref.bytes
            )
        except KafkaError:
            raise OSError("Broker did not acknowledge publication.") from None

    try:
        await producer.start()
        yield publish
    finally:
        await producer.stop()


async def relay(outbox: Outbox, servers: str, *, ca_file: str | None = None) -> None:
    async with publisher(servers, ca_file=ca_file) as publish:
        await drain(outbox, publish)


async def subscribe(
    outbox: Outbox, servers: str, group: str, *topics: str, ca_file: str | None = None
) -> None:
    consumer = AIOKafkaConsumer(
        *topics,
        bootstrap_servers=servers,
        group_id=group,
        enable_auto_commit=False,
        auto_offset_reset="earliest",
        **transport(ca_file),
    )
    try:
        await consumer.start()
        async for message in consumer:
            # Discard malformed or misrouted records without logging their contents.
            if message.value and len(message.value) <= 512:
                try:
                    job = Envelope.model_validate_json(message.value)
                except ValidationError:
                    pass
                else:
                    if job.type == message.topic and job.work_ref.bytes == message.key:
                        await outbox.consume(job)
            # A handler failure exits this loop before the offset can be acknowledged.
            await consumer.commit()
    finally:
        await consumer.stop()


async def reconnect(operation: Callable[[], Awaitable[None]]) -> None:
    while True:
        try:
            await operation()
        except (KafkaError, OSError, SQLAlchemyError):
            log.warning("Background connection interrupted. Retrying in five seconds.")
            await asyncio.sleep(5)


async def run(role: str) -> None:
    settings = Settings()
    expected = "direct" if role == "direct" else "kafka"
    if settings.in_memory or settings.outbox_mode != expected:
        raise SystemExit(f"Use persistent PostgreSQL and OPD_OUTBOX_MODE={expected}.")
    engine = make_engine(settings)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        reports = ReportQueue(factory, RecordCipher(settings), outbox_mode=expected)
        outbox = Outbox(reports, configuration())
        servers = settings.kafka_bootstrap_servers
        ca_file = settings.kafka_ca_file
        if role == "direct":
            await reconnect(lambda: drain(outbox))
        elif role == "relay":
            await reconnect(lambda: relay(outbox, servers, ca_file=ca_file))
        else:
            async with asyncio.TaskGroup() as group:
                group.create_task(
                    reconnect(
                        lambda: subscribe(
                            outbox,
                            servers,
                            "opd-refresh-v1",
                            REPORTS,
                            APPOINTMENTS,
                            ca_file=ca_file,
                        )
                    )
                )
                group.create_task(
                    reconnect(
                        lambda: subscribe(
                            outbox, servers, "opd-notices-v1", NOTICES, ca_file=ca_file
                        )
                    )
                )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("direct", "relay", "consume"))
    asyncio.run(run(parser.parse_args().role))
