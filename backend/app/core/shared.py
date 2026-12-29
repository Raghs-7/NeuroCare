"""Optional Redis-backed, ephemeral access and visit state for multiple API workers."""

import asyncio
import hmac
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from hashlib import sha256
from time import monotonic
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

from fastapi import HTTPException
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from app.core.config import Settings
from app.core.encryption import RecordCipher, RecordIntegrityError

# All API workers share a dedicated, standalone, memory-only Redis database.
# Deadlines use Redis time, independent of individual hosts' monotonic clocks.
_ACTIVE = "opd:visits"
_LEASE_SECONDS = 15
_CREATE = """
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
if redis.call('ZCARD', KEYS[2]) >= tonumber(ARGV[3]) then return 0 end
redis.call('HSET', KEYS[1], 'version', 0, 'data', ARGV[1])
redis.call('EXPIRE', KEYS[1], ARGV[2])
redis.call('ZADD', KEYS[2], now + tonumber(ARGV[2]), KEYS[1])
redis.call('EXPIRE', KEYS[2], ARGV[2])
return 1
"""
# A writer that lost its lease, or whose visit was cleared mid-inference, must
# never recreate state. Recheck the bearer at commit as logout can race a turn.
_COMMIT = """
local version = redis.call('HGET', KEYS[1], 'version')
if not version or redis.call('EXISTS', KEYS[4]) == 0 then return -1 end
if version ~= ARGV[1] or redis.call('GET', KEYS[2]) ~= ARGV[2] then return 0 end
if #ARGV == 2 then return 1 end
redis.call('HSET', KEYS[1], 'version', tonumber(version) + 1, 'data', ARGV[3])
redis.call('EXPIRE', KEYS[1], ARGV[4])
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
redis.call('ZADD', KEYS[3], now + tonumber(ARGV[4]), KEYS[1])
redis.call('EXPIRE', KEYS[3], ARGV[4])
return 1
"""
# A zero expiry releases the lease. Never renew or delete another worker's lease.
_EXTEND = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('EXPIRE', KEYS[1], ARGV[2]) end
return 0
"""
_ATTEMPT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then redis.call('EXPIRE', KEYS[1], 60) end
if count > tonumber(ARGV[1]) then return math.max(1, redis.call('TTL', KEYS[1])) end
return 0
"""


def _access(token: str) -> str:
    return "opd:access:" + sha256(token.encode()).hexdigest()


def _visit(visit_id: UUID) -> str:
    return "opd:visit:" + sha256(visit_id.bytes).hexdigest()


class SharedState:
    def __init__(self, settings: Settings) -> None:
        assert settings.redis_url
        url = settings.redis_url.get_secret_value()
        endpoint = urlsplit(url)
        if not endpoint.password or not endpoint.hostname:
            raise ValueError("Shared state requires authenticated Redis.")
        tls = endpoint.scheme == "rediss"
        if not tls and endpoint.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("Use rediss:// for shared state outside loopback.")
        if endpoint.fragment or set(parse_qs(endpoint.query)) - (
            {"ssl_ca_certs"} if tls else set()
        ):
            raise ValueError("Unsupported shared state connection options.")
        tls_options: dict[str, Any] = (
            {"ssl_check_hostname": True, "ssl_cert_reqs": "required"} if tls else {}
        )
        self.client = Redis.from_url(
            url,
            socket_connect_timeout=1,
            socket_timeout=1,
            retry=Retry(NoBackoff(), 0),
            **tls_options,
        )
        self.cipher = RecordCipher(settings)
        self.ttl = settings.session_ttl_seconds
        self.capacity = settings.max_sessions
        self.key = bytes.fromhex(settings.jwt_secret.get_secret_value())

    async def ready(self) -> None:
        # Do not silently persist visits or evict the allowlist and locks.
        for option, expected in (
            ("save", ""),
            ("appendonly", "no"),
            ("maxmemory-policy", "noeviction"),
        ):
            config = await self.client.config_get(option)
            if config.get(option) != expected:
                raise RedisError("Use a dedicated memory-only shared state store without eviction.")

    async def allow(self, token: str, ttl: int) -> None:
        await self.client.set(_access(token), "1", ex=ttl)

    async def allowed(self, token: str) -> bool:
        return bool(await self.client.exists(_access(token)))

    async def revoke(self, token: str) -> None:
        await self.client.delete(_access(token))

    async def throttle(self, client: str, limit: int) -> int:
        key = hmac.digest(self.key, b"login:" + client.encode(), "sha256").hex()
        return int(
            await self.client.execute_command("EVAL", _ATTEMPT, 1, "opd:login:" + key, limit)
        )

    def final_key(self, visit: UUID, turn: UUID, text: str) -> bytes:
        # Bind the durable retry marker to this consent and answer without
        # storing raw user text or a dictionary-searchable answer hash.
        return hmac.digest(self.key, b"final:" + visit.bytes + turn.bytes + text.encode(), "sha256")

    async def create(self, visit: UUID, payload: str) -> None:
        data = self.cipher.seal(visit, "visit:0", payload)
        created = await self.client.execute_command(
            "EVAL", _CREATE, 2, _visit(visit), _ACTIVE, data, self.ttl, self.capacity
        )
        if not created:
            raise HTTPException(503, "No screening slots available. Please ask staff for help.")

    async def load(self, visit: UUID) -> str:
        version, data = await self.client.execute_command("HMGET", _visit(visit), "version", "data")
        if data is None or version is None:
            raise HTTPException(401, "Session ended. Please start again.")
        if not version.isdigit() or len(version) > 10:
            raise RecordIntegrityError("Invalid visit version.")
        return self.cipher.open(visit, f"visit:{int(version)}", data)

    async def forget(self, visit: UUID) -> None:
        key = _visit(visit)
        async with self.client.pipeline(transaction=True) as pipeline:
            pipeline.delete(key)
            pipeline.zrem(_ACTIVE, key)
            await pipeline.execute()

    async def _renew(self, key: str, owner: str) -> None:
        # A slow model can take longer than the lease. Stop on ownership loss.
        while True:
            await asyncio.sleep(_LEASE_SECONDS / 3)
            if not await self.client.execute_command(
                "EVAL", _EXTEND, 1, key, owner, _LEASE_SECONDS
            ):
                return

    @asynccontextmanager
    async def lease(self, visit: UUID, scope: str) -> AsyncIterator[str]:
        # Separate the turn lease from the short write lock. Withdrawal must
        # remain available while a model is reading a previous answer.
        key = f"{_visit(visit)}:{scope}"
        owner = uuid4().hex
        deadline = monotonic() + 2
        while not await self.client.set(key, owner, nx=True, ex=_LEASE_SECONDS):
            if monotonic() >= deadline:
                raise HTTPException(409, "Visit busy. Please retry.")
            await asyncio.sleep(0.025)
        renewal = asyncio.create_task(self._renew(key, owner))
        try:
            yield owner
        finally:
            renewal.cancel()
            with suppress(asyncio.CancelledError, RedisError):
                await renewal
            # A crashed worker automatically releases the lease within 15s.
            with suppress(RedisError):
                await self.client.execute_command("EVAL", _EXTEND, 1, key, owner, 0)

    async def check(
        self, token: str, visit: UUID, version: int, owner: str, payload: str | None = None
    ) -> None:
        """Fence durable writes and atomically replace a snapshot if provided."""
        key = _visit(visit)
        extra: tuple[bytes, int] | tuple[()] = ()
        if payload is not None:
            extra = (self.cipher.seal(visit, f"visit:{version + 1}", payload), self.ttl)
        code = await self.client.execute_command(
            "EVAL", _COMMIT, 4, key, f"{key}:turn", _ACTIVE, _access(token), version, owner, *extra
        )
        if code == -1:
            raise HTTPException(401, "Session ended. Please start again.")
        if code != 1:
            raise HTTPException(409, "Visit changed. Please retry.")
