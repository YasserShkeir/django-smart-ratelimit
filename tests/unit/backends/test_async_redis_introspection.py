"""Introspection, token bucket and refund on AsyncRedisBackend."""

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


@pytest.mark.parametrize("algorithm", ["token_bucket", "gcra"])
def test_token_bucket_is_shared_with_the_sync_backend(key, algorithm):
    from django_smart_ratelimit.algorithms import TokenBucketAlgorithm

    bucket = TokenBucketAlgorithm({"bucket_size": 4})
    if algorithm == "gcra":
        from django_smart_ratelimit.algorithms import GCRAAlgorithm

        bucket = GCRAAlgorithm({"burst": 4})
    backend, sync = AsyncRedisBackend(url=URL), RedisBackend(url=URL)
    allowed = [bucket.is_allowed(backend, key, 2, 3600)[0] for _ in range(5)]
    assert allowed == [True] * 4 + [False]
    assert bucket.get_info(backend, key, 2, 3600)["tokens_remaining"] < 1
    assert bucket.refund(backend, key, 2, 3600, 1)
    shared = TokenBucketAlgorithm({"bucket_size": 4})
    assert shared.is_allowed(sync, key, 2, 3600)[0]
    assert not bucket.is_allowed(backend, key, 2, 3600)[0]


def test_token_bucket_when_redis_is_down():
    down = "redis://localhost:6399/0"
    backend = AsyncRedisBackend(url=down, fail_open=True)
    assert backend.token_bucket_check("k", 4, 1.0, 4, 1)[0]
    assert backend.token_bucket_info("k", 4, 1.0)["tokens_remaining"] == 4
    assert not backend.refund("k", 60)
    backend = AsyncRedisBackend(url=down, fail_open=False)
    with pytest.raises(BackendError):
        backend.token_bucket_check("k", 4, 1.0, 4, 1)
    with pytest.raises(BackendError):
        backend.refund("k", 60)


@pytest.mark.parametrize(
    "algorithm", ["sliding_window", "fixed_window", "sliding_window_counter"]
)
def test_windows_refund_and_count(key, algorithm, settings):
    settings.RATELIMIT_ALGORITHM = algorithm

    async def run():
        backend = AsyncRedisBackend(url=URL)
        for _ in range(3):
            assert (await backend.ahit(key, 3600, 3)).allowed
        assert not (await backend.ahit(key, 3600, 3)).allowed
        assert await backend.arefund(key, 3600, 2)
        assert await backend.aget_count(key, 3600) == 1
        assert (await backend.ahit(key, 3600, 3, 2)).allowed
        if algorithm == "sliding_window_counter":
            assert await backend.aget_reset_time(key) > time.time()
        await backend.areset(key)
        return await backend.aget_count(key, 3600)

    assert asyncio.run(run()) == 0


def test_aratelimit_with_a_url_in_the_settings(key, settings):
    from django.http import HttpResponse
    from django.test import RequestFactory

    from django_smart_ratelimit import aratelimit
    from django_smart_ratelimit.backends import clear_backend_cache

    settings.RATELIMIT_BACKEND = "redis"
    settings.RATELIMIT_REDIS = {"url": URL}
    clear_backend_cache()

    @aratelimit(key=lambda *args, **kwargs: key, rate="2/h")
    async def view(request):
        return HttpResponse("ok")

    async def run():
        request = RequestFactory().get("/")
        return [(await view(request)).status_code for _ in range(3)]

    try:
        assert asyncio.run(run()) == [200, 200, 429]
    finally:
        clear_backend_cache()


def test_async_backend_is_the_configured_multi_backend(settings):
    from django_smart_ratelimit.backends import (
        clear_backend_cache,
        get_async_backend,
        get_backend,
    )
    from django_smart_ratelimit.backends.multi import MultiBackend

    settings.RATELIMIT_BACKENDS = [
        {
            "name": "one",
            "backend": "django_smart_ratelimit.backends.memory.MemoryBackend",
        }
    ]
    clear_backend_cache()
    try:
        assert isinstance(get_async_backend(), MultiBackend)
        assert get_async_backend() is get_backend()
    finally:
        clear_backend_cache()
