from __future__ import annotations

from typing import Any

import fakeredis
from redis.exceptions import ConnectionError as RedisConnectionError

from clearflow.core.redis import RateLimiter, RedisCache


def _cache(enabled: bool = True) -> RedisCache:
    fake = fakeredis.FakeRedis(decode_responses=True)
    return RedisCache("redis://unused:6379/0", enabled=enabled, client=fake)


def test_redis_cache_roundtrip_json_and_ping() -> None:
    cache = _cache()
    assert cache.ping() is True
    assert cache.get_json("missing") is None
    assert cache.set_json("key", {"a": 1, "b": [1, 2]}, ttl_seconds=30) is True
    assert cache.get_json("key") == {"a": 1, "b": [1, 2]}
    cache.close()


def test_redis_cache_ignores_corrupt_or_non_object_json() -> None:
    cache = _cache()
    fake: Any = cache._client
    fake.set("bad-json", "not-json")
    fake.set("list-json", "[1,2,3]")
    assert cache.get_json("bad-json") is None
    assert cache.get_json("list-json") is None


def test_redis_cache_disabled_is_fail_open() -> None:
    cache = _cache(enabled=False)
    assert cache.ping() is False
    assert cache.get_json("key") is None
    assert cache.set_json("key", {"a": 1}, ttl_seconds=10) is False
    assert cache.incr_with_ttl("counter", 10) is None
    assert cache.xadd_json("stream", {"a": "b"}) is None
    cache.close()


def test_redis_cache_increment_and_stream_delivery() -> None:
    cache = _cache()
    assert cache.incr_with_ttl("counter", 30) == 1
    assert cache.incr_with_ttl("counter", 30) == 2
    ttl = cache._client.ttl("counter")
    assert 0 < int(ttl) <= 30
    message_id = cache.xadd_json("clearflow:outbox", {"event_type": "test", "payload": "{}"})
    assert isinstance(message_id, str)
    assert cache._client.xlen("clearflow:outbox") == 1
    cache.close()


def test_redis_cache_swallows_connection_errors() -> None:
    class BrokenClient:
        def ping(self) -> bool:
            raise RedisConnectionError("redis down")

        def get(self, _key: str) -> str:
            raise RedisConnectionError("redis down")

        def set(self, _key: str, _value: str, ex: int | None = None) -> bool:
            raise RedisConnectionError("redis down")

        def pipeline(self, transaction: bool = True) -> Any:
            raise RedisConnectionError("redis down")

        def xadd(self, *_args: Any, **_kwargs: Any) -> str:
            raise RedisConnectionError("redis down")

        def close(self) -> None:
            raise RedisConnectionError("redis down")

    cache = RedisCache("redis://unused", client=BrokenClient())  # type: ignore[arg-type]
    assert cache.ping() is False
    assert cache.get_json("key") is None
    assert cache.set_json("key", {"a": 1}, 10) is False
    assert cache.incr_with_ttl("key", 10) is None
    assert cache.xadd_json("stream", {"a": "b"}) is None
    cache.close()


def test_rate_limiter_allows_then_blocks_and_reports_retry_after() -> None:
    cache = _cache()
    limiter = RateLimiter(cache, "unit-test", limit=2, window_seconds=60)
    first = limiter.check("user@example.com")
    second = limiter.check("user@example.com")
    third = limiter.check("user@example.com")
    other = limiter.check("other@example.com")
    assert first.allowed and first.remaining == 1 and first.retry_after is None and not first.degraded
    assert second.allowed and second.remaining == 0
    assert not third.allowed and third.remaining == 0 and third.retry_after == 60
    assert other.allowed
    assert "user@example.com" not in " ".join(cache._client.keys("*") or [])


def test_rate_limiter_respects_disabled_flag_and_degrades_open() -> None:
    disabled_cache = _cache(enabled=False)
    degraded = RateLimiter(disabled_cache, "degraded", limit=1, window_seconds=60).check("subject")
    assert degraded.allowed is True
    assert degraded.degraded is True
    assert degraded.remaining is None

    cache = _cache()
    disabled_limiter = RateLimiter(cache, "disabled", limit=1, window_seconds=60, enabled=False)
    result = disabled_limiter.check("subject")
    assert result.allowed is True
    assert result.degraded is False
    assert result.remaining is None
