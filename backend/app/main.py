import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from time import monotonic

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.appointments import router as appointments_router
from app.api.auth import router as auth_router
from app.api.doctor import router as doctor_router
from app.api.notifications import router as notifications_router
from app.api.reception import router as reception_router
from app.api.routes import router
from app.api.speech import router as speech_router
from app.core.config import Settings
from app.core.encryption import RecordCipher, RecordIntegrityError
from app.core.metrics import registry, requests
from app.core.security import Security
from app.db.engine import make_engine
from app.db.models import Base, ConsentRecord
from app.providers.extraction import Extractor, HostedExtractor, OllamaExtractor, RulesOnly
from app.providers.history import HistoryReader, Reader
from app.providers.speech import LocalSpeech, SpeechUnavailable
from app.services.queue import ReportQueue
from app.services.sessions import SessionError, Sessions


async def expire_visits(sessions: Sessions, *, external_maintenance: bool = False) -> None:
    while True:
        await asyncio.sleep(30)
        sessions.cleanup()
        sessions.security.cleanup()
        if not external_maintenance:
            with suppress(SQLAlchemyError):
                await sessions.reports.cleanup()


def create_app(
    settings: Settings | None = None,
    extractor: Extractor | None = None,
    *,
    reader: Reader | None = None,
) -> FastAPI:
    config = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with (
            httpx.AsyncClient(
                base_url=str(config.ollama_url),
                timeout=httpx.Timeout(config.inference_timeout, connect=2),
                trust_env=False,
            ) as client,
            httpx.AsyncClient(
                base_url=str(config.speech_url), timeout=20, trust_env=False
            ) as voice_client,
        ):
            app.state.speech = LocalSpeech(voice_client)
            provider: Extractor
            if extractor is not None:
                provider = extractor
            elif config.structured_inference:
                # The legacy form only sends unrecognized free text to its extractor.
                provider = RulesOnly()
            elif config.provider == "ollama":
                provider = OllamaExtractor(client, config.ollama_model, config.inference_timeout)
            elif config.provider == "hosted":
                assert config.hosted_endpoint and config.hosted_token and config.hosted_model
                provider = HostedExtractor(
                    client,
                    str(config.hosted_endpoint),
                    config.hosted_model,
                    config.hosted_token,
                    config.inference_timeout,
                )
            else:
                provider = RulesOnly()
            security = Security(config)
            engine = make_engine(config)
            try:
                await security.ready()
                if config.in_memory:
                    async with engine.begin() as connection:
                        await connection.run_sync(Base.metadata.create_all)
                factory = async_sessionmaker(engine, expire_on_commit=False)
                if not config.external_maintenance:
                    async with factory.begin() as db:
                        await security.seed(db)
                queue = ReportQueue(factory, RecordCipher(config), outbox_mode=config.outbox_mode)
                store = Sessions(
                    provider,
                    config.session_ttl_seconds,
                    config.max_sessions,
                    security,
                    queue,
                    hosted=config.provider == "hosted",
                    reader=reader or HistoryReader(client, config),
                )
                app.state.sessions = store
                app.state.db = factory
                app.state.security = security
                app.state.pdf_limit = asyncio.Semaphore(2)
                app.state.settings = config
                cleaner = asyncio.create_task(
                    expire_visits(store, external_maintenance=config.external_maintenance)
                )
                try:
                    yield
                finally:
                    cleaner.cancel()
                    with suppress(asyncio.CancelledError):
                        await cleaner
            finally:
                await security.aclose()
                await engine.dispose()

    app = FastAPI(title="Neurology OPD", version="0.1.0", lifespan=lifespan)

    @app.middleware("http")
    async def protect(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        started = monotonic()
        response = await call_next(request)
        endpoint = getattr(request.scope.get("endpoint"), "__name__", "unknown")
        requests.labels(endpoint, str(response.status_code)).observe(monotonic() - started)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(SQLAlchemyError)
    @app.exception_handler(RecordIntegrityError)
    @app.exception_handler(RedisError)
    async def storage_error(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(
            {"detail": "Record unavailable. Please contact staff."}, status_code=503
        )

    @app.exception_handler(SpeechUnavailable)
    async def speech_error(request: Request, exc: SpeechUnavailable) -> JSONResponse:
        return JSONResponse(
            {"detail": "Voice unavailable. Please type your answer."}, status_code=503
        )

    @app.exception_handler(SessionError)
    async def session_error(request: Request, exc: SessionError) -> JSONResponse:
        return JSONResponse({"detail": exc.detail}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Default validation errors echo the submitted field, potentially including PII.
        return JSONResponse(
            {"detail": "Invalid request. Please check your input."}, status_code=422
        )

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        return {
            "status": "ok",
            "provider": config.provider,
            "storage": "memory" if config.in_memory else "postgresql",
        }

    @app.get("/internal/ready", include_in_schema=False)
    async def ready() -> Response:
        try:
            async with asyncio.timeout(2), app.state.db() as db:
                await db.execute(select(ConsentRecord.id).limit(1))
                await app.state.security.ready()
        except (TimeoutError, SQLAlchemyError, RedisError, RuntimeError):
            return Response(status_code=503)
        return Response(status_code=204)

    @app.get("/internal/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    app.include_router(router)
    app.include_router(reception_router)
    app.include_router(appointments_router)
    app.include_router(notifications_router)
    app.include_router(speech_router)
    app.include_router(auth_router)
    app.include_router(doctor_router)
    return app


app = create_app()
