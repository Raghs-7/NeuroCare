"""One private WireGuard endpoint. Run a single worker on the laptop only."""

import asyncio
import os

import httpx
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.providers.topics import NextTopic, suggest_topic
from app.services.screening.en import SYMPTOMS


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    symptoms: list[str] = Field(min_length=1, max_length=len(SYMPTOMS))


def create_gateway(transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    engine = os.environ.get("OPD_LAPTOP_ENGINE", "ollama")
    if engine not in {"ollama", "llamacpp"}:
        raise ValueError("Choose ollama or llamacpp on the laptop.")
    model = os.environ.get("OPD_OLLAMA_MODEL", "llama3.2:3b")
    if not model.strip() or "cloud" in model.casefold():
        raise ValueError("Choose an installed local model.")
    app = FastAPI(openapi_url=None)
    slots = asyncio.Semaphore(2)

    @app.post("/v1/next-topic")
    async def next_topic(request: Request) -> NextTopic:
        if not request.client or request.client.host != "10.77.0.1":
            raise HTTPException(403)
        if slots.locked():
            raise HTTPException(429)
        async with slots:
            try:
                async with asyncio.timeout(2):
                    body = bytearray()
                    async for chunk in request.stream():
                        if len(body) + len(chunk) > 2048:
                            raise HTTPException(413)
                        body.extend(chunk)
                labels = Input.model_validate_json(body).symptoms
            except (TimeoutError, ValueError):
                raise HTTPException(422) from None
            if len(set(labels)) != len(labels) or any(label not in SYMPTOMS for label in labels):
                raise HTTPException(422)

            base_url = (
                "http://127.0.0.1:18084" if engine == "llamacpp" else "http://127.0.0.1:11434"
            )
            try:
                async with (
                    asyncio.timeout(10),
                    httpx.AsyncClient(transport=transport, trust_env=False, timeout=10) as client,
                ):
                    return await suggest_topic(client, base_url, engine, model, labels)
            except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, TimeoutError):
                raise HTTPException(503) from None

    return app


app = create_gateway()
