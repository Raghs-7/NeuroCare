from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool

from app.core.config import Settings


def make_engine(settings: Settings) -> AsyncEngine:
    url = settings.database_url.get_secret_value()
    if not settings.in_memory:
        return create_async_engine(url, pool_pre_ping=True, hide_parameters=True)

    # A SQLite memory database lives on one connection. Queue checkouts so
    # concurrent requests cannot commit or roll back each other's transactions.
    engine = create_async_engine(
        url, poolclass=AsyncAdaptedQueuePool, pool_size=1, max_overflow=0, hide_parameters=True
    )

    @event.listens_for(engine.sync_engine, "connect")
    def foreign_keys(connection: object, _: object) -> None:
        connection.execute("PRAGMA foreign_keys=ON")  # type: ignore[attr-defined]

    return engine
