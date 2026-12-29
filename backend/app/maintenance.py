"""Run once per Kubernetes release or on the retention schedule."""

import argparse
import asyncio

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import Settings
from app.core.encryption import RecordCipher
from app.core.security import Security
from app.db.engine import make_engine
from app.services.queue import ReportQueue


async def run(operation: str) -> None:
    settings = Settings()
    if settings.in_memory:
        raise SystemExit("Maintenance requires persistent PostgreSQL.")
    engine = make_engine(settings)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        if operation == "seed":
            security = Security(settings)
            try:
                async with factory.begin() as db:
                    await security.seed(db)
            finally:
                await security.aclose()
        else:
            await ReportQueue(
                factory, RecordCipher(settings), outbox_mode=settings.outbox_mode
            ).cleanup()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("seed", "cleanup"))
    asyncio.run(run(parser.parse_args().operation))
