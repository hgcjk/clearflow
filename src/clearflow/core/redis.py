from __future__ import annotations

import contextlib
import hashlib
import json
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from redis import Redis
from redis.exceptions import RedisError


class RedisCache:
    """Fail-open Redis wrapper.

    Redis is deliberately an optimisation, never a source of financial truth.
    Any connection, timeout, or protocol error degrades to a cache miss so the
    PostgreSQL-backed ledger and idempotency table keep working during a Redis
    outage (DORA-style third-party dependency degradation).
    """

    def __init__(
        self,
        url: str,
        timeout_seconds: float = 0.25,
        enabled: bool = True,
        client: Redis | None = None,
    ) -> None:
        self.enabled = enabled
        self._client: Redis = client or Redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=timeout_seconds,
            socket_timeout=timeout_seconds,
        )

    def ping(self) -> bool:
        if not self.enabled:
            return False
        try:
            return bool(self._client.ping())
        except (RedisError, OSError, ValueError):
            return False

    def get_json(self, key: str) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        try:
            raw: Any = self._client.get(key)
            if raw is None:
                return None
            parsed: Any = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except (RedisError, OSError, ValueError, TypeError):
            return None

    def set_json(self, key: str, value: dict[str, Any], ttl_seconds: int) -> bool:
        if not self.enabled:
            return False
        try:
            encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
            return bool(self._client.set(key, encoded, ex=ttl_seconds))
        except (RedisError, OSError, TypeError, ValueError):
            return False

    def incr_with_ttl(self, key: str, ttl_seconds: int) -> int | None:
        if not self.enabled:
            return None
        try:
            pipeline: Any = self._client.pipeline(transaction=True)
            pipeline.incr(key)
            pipeline.expire(key, ttl_seconds, nx=True)
            results: Any = pipeline.execute()
            return int(results[0])
        except (RedisError, OSError, TypeError, ValueError):
            return None

    def xadd_json(self, stream: str, fields: dict[str, str], maxlen: int = 10_000) -> str | None:
        if not self.enabled:
            return None
        try:
            fields_arg: dict[Any, Any] = dict(fields)
            result: Any = self._client.xadd(stream, fields_arg, maxlen=maxlen, approximate=True)
            return str(result) if result is not None else None
        except (RedisError, OSError, TypeError, ValueError):
            return None

    def close(self) -> None:
        with contextlib.suppress(RedisError, OSError):
            self._client.close()


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int | None
    retry_after: int | None
    degraded: bool


class RateLimiter:
    """Fixed-window rate limiter backed by Redis, failing open when unavailable."""

    def __init__(
        self,
        cache: RedisCache,
        scope: str,
        limit: int,
        window_seconds: int,
        enabled: bool = True,
    ) -> None:
        self.cache = cache
        self.scope = scope
        self.limit = limit
        self.window_seconds = window_seconds
        self.enabled = enabled

    def check(self, subject: str) -> RateLimitResult:
        if not self.enabled:
            return RateLimitResult(True, self.limit, None, None, False)
        digest = hashlib.sha256(subject.encode("utf-8")).hexdigest()
        key = f"clearflow:ratelimit:{self.scope}:{digest}"
        count = self.cache.incr_with_ttl(key, self.window_seconds)
        if count is None:
            return RateLimitResult(True, self.limit, None, None, True)
        allowed = count <= self.limit
        remaining = max(self.limit - count, 0)
        retry_after = None if allowed else self.window_seconds
        return RateLimitResult(allowed, self.limit, remaining, retry_after, False)


def get_redis_cache(request: Request) -> RedisCache:
    cache: RedisCache = request.app.state.redis_cache
    return cache


def get_transfer_rate_limiter(request: Request) -> RateLimiter:
    limiter: RateLimiter = request.app.state.transfer_rate_limiter
    return limiter


def get_login_rate_limiter(request: Request) -> RateLimiter:
    limiter: RateLimiter = request.app.state.login_rate_limiter
    return limiter
