"""Issue #99: a rejected request must not count toward the window.

Every backend used to record rejected requests too. On a sliding window that
kept a client that retried while blocked locked out for good, and under load
the store grew with every rejected request. ``BaseBackend.hit()`` records a
request only when it fits under the limit; the decorator, middleware and DRF
throttles use it.
"""

import asyncio
import logging
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest import mock

import pytest

from django.http import HttpResponse
from django.test import override_settings

from django_smart_ratelimit import rate_limit
from django_smart_ratelimit.backends import get_backend
from django_smart_ratelimit.backends.base import BaseBackend, HitResult
from django_smart_ratelimit.backends.memory import MemoryBackend
from django_smart_ratelimit.middleware import RateLimitMiddleware

from .conftest import (
    make_request,
    skip_unless_postgres,
    skip_without_memcached,
    skip_without_mongo,
    skip_without_redis,
    use_backend,
)

# Backends for the backend-level tests.
_BACKENDS = [
    pytest.param("memory", id="memory"),
    pytest.param("database", id="database", marks=pytest.mark.django_db),
    pytest.param("redis", id="redis", marks=skip_without_redis),
    pytest.param("mongodb", id="mongodb", marks=skip_without_mongo),
    pytest.param("memcached", id="memcached", marks=skip_without_memcached),
]
# Backends whose window follows a clock the test can control.
_SLIDING = [
    pytest.param("memory", id="memory"),
    pytest.param("database", id="database", marks=pytest.mark.django_db),
    pytest.param("redis", id="redis", marks=skip_without_redis),
    pytest.param("mongodb", id="mongodb", marks=skip_without_mongo),
]


@contextmanager
def fake_clock():
    """Drive every backend's clock from ``clock.offset`` (seconds)."""

    class Clock:
        offset = 0.0
        base = time.time()

        def timestamp(self):
            return self.base + self.offset

        def datetime(self):
            return datetime.fromtimestamp(self.timestamp(), tz=timezone.utc)

    clock = Clock()
    targets = {
        "django_smart_ratelimit.backends.memory.get_current_timestamp": clock.timestamp,
        "django_smart_ratelimit.backends.redis_backend.get_current_timestamp": (
            clock.timestamp
        ),
        "django_smart_ratelimit.backends.mongodb.get_current_datetime": clock.datetime,
        "django.utils.timezone.now": clock.datetime,
    }
    patches = [mock.patch(name, side_effect=fn) for name, fn in targets.items()]
    for p in patches:
        p.start()
    try:
        yield clock
    finally:
        for p in reversed(patches):
            p.stop()


def _key():
    return f"e2e:99:{time.time_ns()}"


@pytest.mark.parametrize("name", _BACKENDS)
def test_rejected_hits_are_not_recorded(name):
    """Ten requests at limit 3: three admitted, the rest rejected and not
    stored, so the stored count stays at 3 (it used to reach 10).
    """
    with use_backend(name):
        backend = get_backend()
        key = _key()
        results = [backend.hit(key, 60, 3) for _ in range(10)]
        assert [r.allowed for r in results] == [True] * 3 + [False] * 7
        # A rejected result reports the admitted count plus its own cost.
        assert {r.count for r in results[3:]} == {4}
        assert all(r.remaining == 0 for r in results[3:])
        assert backend.get_count(key, 60) == 3


@pytest.mark.parametrize("name", _BACKENDS)
def test_cost_is_admitted_only_when_it_fits(name):
    """Limit 5 with costs 3, 3, 2: the second request does not fit."""
    with use_backend(name):
        backend = get_backend()
        key = _key()
        assert [backend.hit(key, 60, 5, cost).allowed for cost in (3, 3, 2)] == [
            True,
            False,
            True,
        ]
        assert backend.get_count(key, 60) == 5


@pytest.mark.parametrize("name", _SLIDING)
def test_issue_timeline_lets_a_retrying_client_back_in(name):
    """The issue's timeline at 1/m: requests at 0, 15, 65, 100 and 130 s.

    The window clears 60 s after the last admitted request, so the client is
    let back in at 65 s and 130 s. Before, each rejected request was recorded
    and pushed the window on: 200, 429, 429, 429, 429.
    """

    @rate_limit(key="ip", rate="1/m", algorithm="sliding_window")
    def view(_request):
        return HttpResponse("ok")

    # The database backend defaults to fixed_window whatever
    # RATELIMIT_ALGORITHM says, so choose the sliding window explicitly.
    config = {"algorithm": "sliding_window"} if name == "database" else {}
    with override_settings(RATELIMIT_BACKEND_CONFIG=config):
        with use_backend(name), fake_clock() as clock:
            codes = []
            for at in (0, 15, 65, 100, 130):
                clock.offset = at
                codes.append(view(make_request(ip="198.51.100.99")).status_code)
    assert codes == [200, 429, 200, 429, 200]


def test_middleware_lets_a_retrying_client_back_in():
    """The same timeline through RateLimitMiddleware."""
    rate = {"DEFAULT_RATE": "1/m"}
    with use_backend("memory"), override_settings(RATELIMIT_MIDDLEWARE=rate):
        middleware = RateLimitMiddleware(lambda request: HttpResponse("ok"))
        with fake_clock() as clock:
            codes = []
            for at in (0, 15, 65, 100, 130):
                clock.offset = at
                codes.append(middleware(make_request(ip="198.51.100.98")).status_code)
    assert codes == [200, 429, 200, 429, 200]


@skip_without_redis
def test_async_redis_rejected_hits_are_not_recorded():
    """The async Redis backend's ahit() behaves the same."""
    with use_backend("async_redis"):
        backend = get_backend()
        key = _key()

        async def run():
            return [await backend.ahit(key, 60, 3) for _ in range(6)]

        results = asyncio.run(run())
        # Same key and prefix; the async backend has no sync get_count.
        from django_smart_ratelimit.backends.redis_backend import RedisBackend

        stored = RedisBackend().get_count(key, 60)
    assert [r.allowed for r in results] == [True] * 3 + [False] * 3
    assert stored == 3


def test_multi_backend_rejected_hits_are_not_recorded():
    """The multi backend passes hit() to its child."""
    backends = [
        {
            "name": "a",
            "backend": "django_smart_ratelimit.backends.memory.MemoryBackend",
        }
    ]
    with override_settings(
        RATELIMIT_BACKEND="multi",
        RATELIMIT_BACKENDS=backends,
        RATELIMIT_HEALTH_CHECK_INTERVAL=3600,
    ):
        from django_smart_ratelimit.backends import clear_backend_cache

        clear_backend_cache()
        try:
            backend = get_backend()
            key = _key()
            assert [backend.hit(key, 60, 2).allowed for _ in range(5)] == [
                True,
                True,
                False,
                False,
                False,
            ]
            _, child = backend.backends[0]
            assert child.get_count(key, 60) == 2
        finally:
            clear_backend_cache()


def _concurrent_admissions(backend, key, limit=10, threads=50, on_exit=None):
    admitted = []
    barrier = threading.Barrier(threads)

    def worker():
        barrier.wait()
        try:
            if backend.hit(key, 60, limit).allowed:
                admitted.append(1)
        finally:
            if on_exit:
                on_exit()

    pool = [threading.Thread(target=worker) for _ in range(threads)]
    for t in pool:
        t.start()
    for t in pool:
        t.join(30)
    return len(admitted)


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("memory", id="memory"),
        pytest.param("redis", id="redis", marks=skip_without_redis),
    ],
)
def test_exactly_the_limit_is_admitted_under_concurrency(name):
    """50 simultaneous requests at limit 10 admit exactly 10."""
    with use_backend(name):
        assert _concurrent_admissions(get_backend(), _key()) == 10


@skip_unless_postgres
@pytest.mark.django_db(transaction=True)
def test_database_admits_exactly_the_limit_under_concurrency():
    """The same on PostgreSQL, where the per-key advisory lock serialises."""
    from django.db import connection

    with use_backend("database"):
        # Each thread opens its own connection; close it when done.
        admitted = _concurrent_admissions(
            get_backend(), _key(), on_exit=connection.close
        )
    assert admitted == 10


# ---------------------------------------------------------------------------
# Backends without hit() keep working, and are told about it once.
# ---------------------------------------------------------------------------


class _IncrOnlyBackend(BaseBackend):
    """A third-party backend written before hit() existed."""

    def __init__(self):
        super().__init__(enable_circuit_breaker=False)
        self.counts = {}

    def incr(self, key, period):
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    def reset(self, key):
        self.counts.pop(key, None)

    def get_count(self, key, period=60):
        return self.counts.get(key, 0)

    def get_reset_time(self, key):
        return None


def _legacy_notices(caplog):
    return [r for r in caplog.records if "does not implement hit()" in r.message]


def test_backend_with_only_incr_keeps_its_behaviour_and_is_told_once(caplog):
    """The default hit() counts every request, as before, and logs once."""
    from django_smart_ratelimit.backends import base

    base._LEGACY_HIT_NOTIFIED.discard(_IncrOnlyBackend)
    backend = _IncrOnlyBackend()
    with caplog.at_level(logging.WARNING, logger="django_smart_ratelimit"):
        results = [backend.hit("k", 60, 2) for _ in range(4)]
    assert [r.allowed for r in results] == [True, True, False, False]
    assert backend.get_count("k") == 4  # unchanged semantics: every request
    notices = _legacy_notices(caplog)
    assert len(notices) == 1
    assert notices[0].name == "django_smart_ratelimit"
    assert "_IncrOnlyBackend" in notices[0].getMessage()


def test_subclass_overriding_incr_still_has_its_incr_used(caplog):
    """A MemoryBackend subclass that customises incr() keeps getting called."""
    from django_smart_ratelimit.backends import base

    calls = []

    class AuditedMemory(MemoryBackend):
        def incr(self, key, period):
            calls.append(key)
            return super().incr(key, period)

    base._LEGACY_HIT_NOTIFIED.discard(AuditedMemory)
    backend = AuditedMemory()
    try:
        with caplog.at_level(logging.WARNING, logger="django_smart_ratelimit"):
            assert backend.hit("k", 60, 5).allowed is True
        assert calls == ["k"]
        assert len(_legacy_notices(caplog)) == 1
    finally:
        backend.shutdown()


def test_cost_reaches_a_cost_aware_incr_in_one_call():
    """A legacy incr(key, period, cost) gets the cost in one call."""
    calls = []

    class CostAware(_IncrOnlyBackend):
        def incr(self, key, period, cost=1):
            calls.append(cost)
            return super().incr(key, period) + cost - 1

    assert CostAware().hit("k", 60, 10, cost=3) == HitResult(True, 3, 7)
    assert calls == [3]


def test_decorator_works_with_a_duck_typed_backend():
    """An object that is not a BaseBackend but has incr() still works."""

    class Duck:
        fail_open = True

        def __init__(self):
            self.n = 0

        def incr(self, key, period):
            self.n += 1
            return self.n

        def get_reset_time(self, key):
            return None

    duck = Duck()

    @rate_limit(key="ip", rate="2/m")
    def view(_request):
        return HttpResponse("ok")

    with mock.patch("django_smart_ratelimit.decorator.get_backend", return_value=duck):
        codes = [view(make_request(ip="198.51.100.97")).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_reset_window_is_now_measured_from_admitted_requests():
    """With nothing rejected stored, the window clears 60 s after the last
    admitted request even when the client kept retrying.
    """
    with use_backend("memory"), fake_clock() as clock:
        backend = get_backend()
        key = _key()
        assert backend.hit(key, 60, 1).allowed
        for at in range(5, 60, 5):  # retries every 5 s while blocked
            clock.offset = at
            assert not backend.hit(key, 60, 1).allowed
        clock.offset = 60.5
        assert backend.hit(key, 60, 1).allowed
