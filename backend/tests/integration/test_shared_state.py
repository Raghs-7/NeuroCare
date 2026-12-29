"""Exercise two independent API instances against a disposable loopback Redis."""

import asyncio
import secrets
import shutil
import socket
import subprocess
import time
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from pydantic import SecretStr
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import Settings
from app.core.security import LOGIN_LIMIT, Security
from app.main import create_app


def settings(url):
    return Settings(
        provider="rules",
        redis_url=SecretStr(url),
        jwt_secret=SecretStr(secrets.token_hex(32)),
        data_key=SecretStr(secrets.token_hex(32)),
        doctor_password=SecretStr(secrets.token_urlsafe(24)),
        max_sessions=1,
    )


@pytest.mark.parametrize(
    "url",
    [
        "redis://127.0.0.1",
        "redis://:pass@example.org",
        "rediss://:pass@example.org?ssl_check_hostname=false",
        "rediss://:pass@example.org?ssl_cert_reqs=none",
    ],
)
def test_shared_access_requires_auth_and_verified_remote_tls(url):
    with pytest.raises(ValueError):
        Security(settings(url))


@pytest.fixture
def server(tmp_path):
    executable = shutil.which("redis-server")
    if not executable:
        pytest.skip("Install redis-server for shared-state integration tests")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    password = secrets.token_urlsafe(24)
    with subprocess.Popen(
        [
            executable,
            "--bind",
            "127.0.0.1",
            "--port",
            str(port),
            "--requirepass",
            password,
            "--save",
            "",
            "--appendonly",
            "no",
            "--maxmemory-policy",
            "noeviction",
            "--dir",
            str(tmp_path),
        ],
        stdout=subprocess.DEVNULL,
    ) as process:
        try:
            for _ in range(100):
                with socket.socket() as probe:
                    if probe.connect_ex(("127.0.0.1", port)) == 0:
                        break
                time.sleep(0.02)
            else:
                pytest.fail("Local Redis did not start")
            yield settings(f"redis://:{password}@127.0.0.1:{port}/0")
        finally:
            process.terminate()


@pytest.fixture
async def workers(server):
    app, peer = create_app(server), create_app(server)
    async with (
        app.router.lifespan_context(app),
        peer.router.lifespan_context(peer),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1/"
        ) as first,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=peer), base_url="http://test/api/v1/"
        ) as second,
    ):
        # Share only the SQL database. Both apps own their auth, visit and Redis clients.
        peer.state.db = app.state.db
        peer.state.sessions.reports.db = app.state.db
        yield app.state, first, second


async def start(client):
    response = await client.post("sessions", json={"consent": True})
    assert response.status_code == 201, response.text
    assert response.json()["prompt"]["field"] == "name"
    return {"Authorization": "Bearer " + response.json()["token"]}


async def send(client, patient, text, turn_id=None):
    return await client.post(
        "turns",
        headers=patient,
        json={"turn_id": turn_id or str(uuid4()), "text": text},
    )


async def login(state, client):
    body = {"username": "doctor", "password": state.settings.doctor_password.get_secret_value()}
    response = await client.post("auth/login", json=body)
    assert response.status_code == 200, response.text
    return {"Authorization": "Bearer " + response.json()["access_token"]}


async def test_alternating_workers_and_recovery_after_sql_commit(workers, monkeypatch):
    state, first, second = workers
    doctor = await login(state, first)
    patient = await start(first)
    assert (await second.post("sessions", json={"consent": True})).status_code == 503
    turn_id = str(uuid4())
    replies = await asyncio.gather(
        *(send(client, patient, "Meera", turn_id) for client in (first, second))
    )
    assert replies[0].json() == replies[1].json()
    assert replies[0].json()["field"] == "age"
    assert (await send(second, patient, "Skip", turn_id)).status_code == 409
    assert (await send(first, patient, "36")).json()["field"] == "gender"
    assert (await send(second, patient, "Skip")).json()["field"] == "symptoms"
    assert (await send(first, patient, "headache")).json()["field"] == "duration"
    switched = await second.post("language", headers=patient, json={"language": "hi"})
    assert switched.json()["language"] == "hi" and switched.json()["field"] == "duration"
    review = (await send(first, patient, "समाप्त करें")).json()
    assert review["field"] == "review" and "Meera" in review["text"]
    assert (await second.get("reports", headers=doctor)).json() == []

    shared = state.security.shared
    keys = await shared.client.keys("opd:*")
    for key in keys:
        assert await shared.client.ttl(key) > 0
        data = key + await shared.client.dump(key)
        assert not any(
            value in data
            for value in (b"Meera", b"headache", patient["Authorization"][7:].encode())
        )
    original = shared.check

    async def lost_worker(token, visit, version, owner, payload=None):
        if payload is not None:
            raise RedisError("simulated failure after commit")
        return await original(token, visit, version, owner)

    final = str(uuid4())
    with monkeypatch.context() as patch:
        patch.setattr(shared, "check", lost_worker)
        assert (await send(first, patient, "पुष्टि करें", final)).status_code == 503
    assert (await send(second, patient, "Edit")).status_code == 409
    assert (await send(second, patient, "पुष्टि करें", final)).json()["complete"]
    assert (await send(first, patient, "पुष्टि करें", final)).json()["complete"]
    (entry,) = (await second.get("reports", headers=doctor)).json()
    assert entry["name"] == "Meera" and entry["age"] == 36
    path = f"reports/{entry['id']}/pdf"
    assert (await first.get(path, headers=doctor)).content.startswith(b"%PDF")

    async def withdraw_during_pdf(*args):
        assert (await first.delete("consent", headers=patient)).status_code == 204
        return b"stale PDF"

    monkeypatch.setattr("app.api.doctor.run_in_threadpool", withdraw_during_pdf)
    denied = await second.get(path, headers=doctor)
    assert denied.status_code == 404 and b"stale PDF" not in denied.content
    assert (await send(second, patient, "Skip")).status_code == 401
    assert (await second.post("auth/logout", headers=doctor)).status_code == 204
    assert (await first.get("reports", headers=doctor)).status_code == 401


async def test_lease_loss_and_consent_withdrawal_during_inference(workers, monkeypatch):
    state, first, second = workers
    patient = await start(first)
    for _ in range(3):
        await send(first, patient, "Skip")
    shared = state.sessions.shared
    token = patient["Authorization"][7:]
    visit = await state.sessions.get(token)
    monkeypatch.setattr("app.core.shared._LEASE_SECONDS", 1)
    async with shared.lease(visit.id, "turn") as old:
        await asyncio.sleep(1.2)
        await shared.check(token, visit.id, visit.version, old)
        (lease,) = await shared.client.keys("opd:visit:*:turn")
        await shared.client.delete(lease)
        async with shared.lease(visit.id, "turn") as new:
            with pytest.raises(HTTPException) as stale:
                await shared.check(token, visit.id, visit.version, old)
            assert stale.value.status_code == 409
            with pytest.raises(HTTPException) as wrong_version:
                await shared.check(token, visit.id, visit.version - 1, new)
            assert wrong_version.value.status_code == 409

    async def withdraw(*args):
        assert (await second.delete("consent", headers=patient)).status_code == 204
        return None

    monkeypatch.setattr(state.sessions.reader, "read", withdraw)
    assert (await send(first, patient, "My hands feel like bubbles.")).status_code == 401
    assert await shared.client.keys("opd:visit:*") == []
    assert (await send(first, await start(second), "My speech is slurred")).json()["urgent"]


async def test_shared_limits_expiry_and_state_loss(workers, monkeypatch):
    state, first, second = workers
    doctor = await login(state, first)
    patient = await start(second)
    shared = state.sessions.shared
    for _ in range(LOGIN_LIMIT - 1):
        assert not await shared.throttle("127.0.0.1", LOGIN_LIMIT)
    limited = await second.post("auth/login", json={"username": "doctor", "password": "test"})
    assert limited.status_code == 429 and int(limited.headers["Retry-After"]) > 0
    (key,) = await shared.client.keys("opd:visit:*")
    await shared.client.expire(key, 0)
    assert (await send(first, patient, "Skip")).status_code == 401

    async def unavailable(*args):
        raise RedisError("sensitive detail")

    with monkeypatch.context() as patch:
        patch.setattr(shared, "allowed", unavailable)
        closed = await first.get("reports", headers=doctor)
        assert closed.status_code == 503 and "sensitive detail" not in closed.text
    await shared.client.flushdb()
    active = await start(first)
    await shared.client.flushdb()
    assert (await second.get("reports", headers=doctor)).status_code == 401
    assert (await send(first, active, "Skip")).status_code == 401
    await start(first)


async def test_disallow_persistence(server):
    security = Security(server)
    try:
        await security.shared.client.config_set("save", "3600 1")
        with pytest.raises(RedisError):
            await security.ready()
        await security.shared.client.config_set("save", "")
        await security.shared.client.config_set("maxmemory-policy", "allkeys-lru")
        with pytest.raises(RedisError):
            await security.ready()
    finally:
        await security.aclose()


async def test_no_stale_voice_or_consent_after_a_lost_cache_delete(workers, monkeypatch):
    state, first, second = workers
    patient = await start(first)

    async def delayed_speech(*args):
        assert (await send(second, patient, "Skip")).status_code == 200
        return b"wrong prompt"

    monkeypatch.setattr(state.speech, "synthesize", delayed_speech)
    result = await first.post("speech/synthesize", headers=patient)
    assert result.status_code == 409 and b"wrong prompt" not in result.content

    async def forget_failed(*args):
        raise RedisError("interrupted after SQL withdrawal")

    monkeypatch.setattr(state.sessions.shared, "forget", forget_failed)
    assert (await first.delete("consent", headers=patient)).status_code == 503
    assert (await send(second, patient, "35")).status_code == 401
    assert (await second.delete("consent", headers=patient)).status_code == 204


async def test_emergency_does_not_depend_on_sql_status_or_report_save(workers, monkeypatch):
    state, first, _ = workers
    patient = await start(first)

    async def unavailable(*args, **kwargs):
        raise SQLAlchemyError("storage offline")

    monkeypatch.setattr(state.sessions.reports, "visit_status", unavailable)
    monkeypatch.setattr(state.sessions.reports, "add", unavailable)
    reply = await send(first, patient, "My speech is suddenly slurred")
    assert reply.json()["urgent"] and reply.json()["complete"]


async def test_encrypted_state_is_bound_to_the_visit_version(workers):
    state, first, second = workers
    patient = await start(first)
    shared = state.sessions.shared
    (key,) = await shared.client.keys("opd:visit:*")
    original = await shared.client.hget(key, "data")
    assert original.startswith(b"v1:")
    assert (await send(first, patient, "Meera")).status_code == 200
    await shared.client.hset(key, "data", original)
    unavailable = await send(second, patient, "35")
    assert unavailable.status_code == 503 and "Meera" not in unavailable.text
