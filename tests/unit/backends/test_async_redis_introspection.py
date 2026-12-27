"""aget_count(), aget_reset_time() and areset() on AsyncRedisBackend."""

import asyncio
import os
import time
import uuid

import pytest

from django_smart_ratelimit.backends.memory import MemoryBackend
from django_smart_ratelimit.backends.redis_backend import (
    AsyncRedisBackend,
    RedisBackend,
)
from django_smart_ratelimit.exceptions import BackendError

redis = pytest.importorskip("redis")
URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")


@pytest.fixture
def key():
    try:
        redis.from_url(URL).ping()
    except redis.exceptions.RedisError:
        pytest.skip("Redis is not available")
    return f"introspect-{uuid.uuid4().hex}"


@pytest.mark.parametrize("algorithm", ["sliding_window", "fixed_window"])
def test_agrees_with_the_sync_backend(key, algorithm, settings):
    settings.RATELIMIT_ALGORITHM = algorithm

    async def run():
        backend = AsyncRedisBackend(url=URL)
        assert await backend.aget_count(key, 3600) == 0
        assert await backend.aget_reset_time(key) is None
        for _ in range(3):
            await backend.aincr(key, 3600)
        count = await backend.aget_count(key, 3600)
        reset_time = await backend.aget_reset_time(key)
        return backend, count, reset_time

    async def reset():
        backend = AsyncRedisBackend(url=URL)
        await backend.areset(key)
        return await backend.aget_count(key, 3600)

    _, count, reset_time = asyncio.run(run())
    sync = RedisBackend(url=URL)
    assert count == 3
    assert sync.get_count(key, 3600) == 3
    expected = sync.get_reset_time(key)
    if algorithm == "sliding_window":
        assert abs(reset_time - expected) <= 1
        assert reset_time > time.time()
    else:
        # Clock-aligned counters live under a suffixed key: both answer None.
        assert reset_time == expected
    assert asyncio.run(reset()) == 0


def test_backend_down():
    async def run(fail_open):
        backend = AsyncRedisBackend(url="redis://localhost:6399/0", fail_open=fail_open)
        if fail_open:
            await backend.areset("k")
            return await backend.aget_count("k"), await backend.aget_reset_time("k")
        with pytest.raises(BackendError):
            await backend.aget_count("k")
        with pytest.raises(BackendError):
            await backend.areset("k")
        return None

    assert asyncio.run(run(True)) == (0, None)
    asyncio.run(run(False))


def test_other_backends_have_them_too():
    async def run():
        backend = MemoryBackend()
        await backend.aincr("k", 60)
        assert await backend.aget_reset_time("k") is not None
        await backend.areset("k")
        return await backend.aget_count("k", 60)

    assert asyncio.run(run()) == 0
