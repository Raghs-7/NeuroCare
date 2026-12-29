"""Synthetic data only, with an in-process laptop and recording Ollama stub."""

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from redis.exceptions import RedisError

from app.core.config import Settings
from app.laptop_gateway import create_gateway
from app.main import create_app
from app.providers.history import HistoryReader

GATEWAY = "http://10.77.0.2:11435"
VISIT = {"local_only": True, "structured_inference": True, "ollama_url": GATEWAY}


@pytest.mark.parametrize(
    "invalid",
    [
        {"provider": "hosted"},
        {"ollama_url": "https://external.invalid"},
        {"ollama_model": "model-CLOUD:latest"},
        {"provider": "llamacpp", "llamacpp_url": "https://external.invalid"},
        {"ollama_url": GATEWAY},
        {"require_db_tls": True},
    ],
)
def test_deployment_rejects_untrusted_destinations(invalid):
    with pytest.raises(ValidationError):
        Settings(local_only=True, **invalid)


@pytest.mark.parametrize(
    "text",
    [
        "Riya (1234567890). I have a headache",
        "मेरा नाम रीना है। मुझे सिर दर्द है।",
        "Mera naam Riya hai aur mere sir mein dard hai",
    ],
)
async def test_only_vocabulary_crosses_the_laptop_boundary(text):
    calls = []

    def ollama(request):
        assert str(request.url) == "http://127.0.0.1:11434/api/chat"
        body = json.loads(request.content)
        assert body["messages"][-1] == {"role": "user", "content": "headache"}
        assert "secret" not in str(body)
        calls.append(body)
        return httpx.Response(200, json={"message": {"content": '{"ask":"impact"}'}})

    app = create_gateway(httpx.MockTransport(ollama))
    transport = httpx.ASGITransport(app=app, client=("10.77.0.1", 1234))
    async with httpx.AsyncClient(transport=transport, base_url=GATEWAY) as client:
        reader = HistoryReader(client, Settings(**VISIT))
        result = await reader.read(text, "secret topic", "secret previous visit")
        assert result and result.ask == "impact" and not result.facts
        assert not await reader.read("Riya", "secret", "secret")
        for body in [{"symptoms": ["Riya"]}, {"symptoms": ["headache"], "name": "Riya"}]:
            response = await client.post("/v1/next-topic", json=body)
            assert response.status_code == 422
            assert "Riya" not in response.text
        assert (await client.post("/api/chat")).status_code == 404
        assert (await client.post("/v1/next-topic", content=b"x" * 2049)).status_code == 413
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=GATEWAY) as other:
        refused = await other.post("/v1/next-topic", headers={"X-Forwarded-For": "10.77.0.1"})
        assert refused.status_code == 403
    assert len(calls) == 1


async def test_gateway_limits_all_clients_and_rejects_freeform_output():
    release = asyncio.Event()
    busy = asyncio.Event()
    count = 0

    async def slow(request):
        nonlocal count
        count += 1
        if count == 2:
            busy.set()
        await release.wait()
        return httpx.Response(200, json={"message": {"content": '{"ask":"test","advice":"x"}'}})

    gateway = create_gateway(httpx.MockTransport(slow))
    transport = httpx.ASGITransport(app=gateway, client=("10.77.0.1", 1234))
    async with httpx.AsyncClient(base_url=GATEWAY, transport=transport) as client:

        def submit():
            return client.post("/v1/next-topic", json={"symptoms": ["dizziness"]})

        first = asyncio.gather(submit(), submit())
        await asyncio.wait_for(busy.wait(), 2)
        assert (await submit()).status_code == 429
        release.set()
        assert [response.status_code for response in await first] == [503, 503]
        assert count == 2


async def test_gateway_disconnect_opens_breaker_then_recovers(monkeypatch):
    tick = 100
    monkeypatch.setattr("app.providers.history.monotonic", lambda: tick)
    calls = []

    def respond(request):
        assert json.loads(request.content) == {"symptoms": ["headache"]}
        calls.append(request)
        if len(calls) <= 3:
            raise httpx.ConnectError("offline")
        return httpx.Response(200, json={"ask": "course"})

    async with httpx.AsyncClient(
        base_url=GATEWAY, transport=httpx.MockTransport(respond)
    ) as client:
        reader = HistoryReader(client, Settings(**VISIT))
        for _ in range(6):
            assert await reader.read("headache", "", "") is None
        assert len(calls) == 3
        tick += 31
        assert (await reader.read("headache", "", "")).ask == "course"


def test_readiness_and_metrics_do_not_require_the_laptop_or_expose_urls(monkeypatch):
    async def offline():
        raise RedisError("private error")

    app = create_app(Settings(**VISIT))
    with TestClient(app) as client:
        assert client.get("/internal/ready").status_code == 204
        assert client.get("/api/sentinel-patient-id").status_code == 404
        client.get("/api/health?name=sentinel")
        monkeypatch.setattr(app.state.security, "ready", offline)
        assert client.get("/internal/ready").status_code == 503
        assert client.get("/api/health").status_code == 200
        metrics = client.get("/internal/metrics")
        assert 'endpoint="health"' in metrics.text
        assert "sentinel" not in metrics.text and "private error" not in metrics.text
        assert "/internal/" not in client.get("/openapi.json").text


async def test_memory_demo_keeps_simultaneous_visit_transactions_separate():
    from uuid import uuid4

    from sqlalchemy import select

    from app.db.models import ConsentRecord

    app = create_app(Settings(provider="rules"))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1/"
        ) as client,
    ):

        async def visit():
            start = await client.post("sessions", json={"consent": True})
            assert start.status_code == 201
            auth = {"Authorization": "Bearer " + start.json()["token"]}
            for answer in ("Skip", "Skip", "Skip", "headache", "finish", "Confirm"):
                result = await client.post(
                    "turns", json={"text": answer, "turn_id": str(uuid4())}, headers=auth
                )
                assert result.status_code == 200
            assert result.json()["complete"]
            assert (
                await client.post("feedback", json={"rating": 4}, headers=auth)
            ).status_code == 204
            assert (await client.delete("consent", headers=auth)).status_code == 204

        await asyncio.gather(*(visit() for _ in range(6)))
        async with app.state.db() as db:
            assert await db.scalar(select(ConsentRecord.id)) is None


@pytest.mark.parametrize("engine", ["ollama", "llamacpp"])
async def test_local_structured_reader_followup_after_symptom_questions(engine):
    from app.services.interview.engine import respond, start_interview

    def model(request):
        data = json.loads(request.content)
        assert data["messages"][-1]["content"] == "headache"
        assert "secret" not in str(data)
        message = {"content": '{"ask":"impact"}'}
        if engine == "llamacpp":
            assert request.url.path == "/v1/chat/completions"
            return httpx.Response(200, json={"choices": [{"message": message}]})
        assert request.url.path == "/api/chat"
        return httpx.Response(200, json={"message": message})

    async with httpx.AsyncClient(transport=httpx.MockTransport(model)) as client:
        reader = HistoryReader(
            client, Settings(provider=engine, structured_inference=True, local_only=True)
        )
        state = start_interview()
        for text in ["secret", "37", "Male", "headache", "3 days", "5", "Occasionally"]:
            await respond(state, text, "en", reader)
        assert state.interview.topic == "impact"
