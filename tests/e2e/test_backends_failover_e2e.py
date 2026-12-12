"""Real-backend end-to-end tests for backend storage behavior and failover.

These scenarios exercise the public backend API against REAL storage (a live
Redis, a live MongoDB, the in-memory store, and the real Django test database) --
no mocking of the rate-limit store. Each scenario uses DISTINCT keys/IPs and the
``real_backend`` fixture flushes the store before and after, so tests are fully
self-contained.

Coverage:
    - Per-backend storage round-trip: ``incr`` / ``get_count`` /
      ``get_reset_time`` / ``reset`` behave correctly against the real store,
      independent buckets per distinct key, a limit is enforced and then resets.
    - MultiBackend failover: a primary + fallback configured via
      ``RATELIMIT_BACKENDS`` / ``RATELIMIT_MULTI_BACKENDS`` (e.g. redis primary +
      memory fallback) keeps serving and limiting while the primary is healthy,
      and transparently falls over to the secondary when the primary is dead.
    - Real outage scenario: a Redis backend pointed at a DEAD port fails open
      (``fail_open=True`` allows) or closed (``fail_open=False`` denies / refuses
      to construct), observable at both the backend layer and the HTTP layer.
    - Database backend (``@pytest.mark.django_db``) round-trip and enforcement.
"""

import asyncio
import time

import pytest

from django.test import override_settings

from django_smart_ratelimit.backends import (
    clear_backend_cache,
    get_async_backend,
    get_backend,
)
from django_smart_ratelimit.backends.multi import MultiBackend
from django_smart_ratelimit.decorator import rate_limit

from .conftest import (  # noqa: F401  (real_backend is a pytest fixture)
    MEMORY,
    MONGO_HOST,
    MONGO_PORT,
    MONGODB,
    REDIS,
    REDIS_CFG,
    REDIS_CFG_URL,
    exhaust,
    real_backend,
    skip_without_memcached,
    skip_without_mongo,
    skip_without_redis,
    use_backend,
)

# A port nothing listens on -- a "dead" Redis so we can exercise outage paths.
DEAD_REDIS_PORT = 6390


def _ok_view(_request):
    """Return a trivial 200 response; wrapped by the rate_limit decorator."""
    from django.http import HttpResponse

    return HttpResponse("ok")


# ---------------------------------------------------------------------------
# Per-backend storage round-trip on the REAL store (every available backend).
# ---------------------------------------------------------------------------


def test_incr_get_count_round_trip_on_real_store(real_backend):  # noqa: F811
    """Storage round-trip: each incr is durably recorded on the real store.

    A counter that is incremented N times reports a count of N via get_count on
    the very same real backend (memory dict / live Redis / live MongoDB) -- the
    write is observable by an independent read.
    """
    backend = get_backend()
    key = f"e2e:roundtrip:{real_backend}"

    assert backend.get_count(key, 60) == 0
    for expected in range(1, 6):
        assert backend.incr(key, 60) == expected
    assert backend.get_count(key, 60) == 5


def test_distinct_keys_are_independent_buckets(real_backend):  # noqa: F811
    """Two distinct keys never share a counter on the real store.

    Hammering bucket A leaves bucket B untouched -- the backend keys requests
    independently, which is what makes per-IP / per-user limiting work.
    """
    backend = get_backend()
    key_a = f"e2e:independent:A:{real_backend}"
    key_b = f"e2e:independent:B:{real_backend}"

    for _ in range(7):
        backend.incr(key_a, 60)

    assert backend.get_count(key_a, 60) == 7
    assert backend.get_count(key_b, 60) == 0
    assert backend.incr(key_b, 60) == 1
    # A is still untouched by B's activity.
    assert backend.get_count(key_a, 60) == 7


def test_get_reset_time_is_in_the_future(real_backend):  # noqa: F811
    """get_reset_time returns a future expiry once a key exists, None otherwise.

    Before any request the key has no reset time; after the first incr the real
    store reports a reset timestamp roughly one window into the future (used to
    populate the X-RateLimit-Reset header).
    """
    backend = get_backend()
    key = f"e2e:resettime:{real_backend}"

    assert backend.get_reset_time(key) is None

    before = int(time.time())
    backend.incr(key, 60)
    reset = backend.get_reset_time(key)

    assert reset is not None
    # Reset is in the future and within (roughly) one window of "now".
    assert reset >= before
    assert reset <= before + 60 + 5


def test_reset_clears_the_counter_on_real_store(real_backend):  # noqa: F811
    """reset() wipes the counter so a fresh budget starts on the real store.

    After exhausting some budget, reset() drops the count back to 0 and the next
    incr starts the window over from 1 -- the manual "unblock this key" path.
    """
    backend = get_backend()
    key = f"e2e:reset:{real_backend}"

    for _ in range(4):
        backend.incr(key, 60)
    assert backend.get_count(key, 60) == 4

    backend.reset(key)

    assert backend.get_count(key, 60) == 0
    assert backend.incr(key, 60) == 1


def test_limit_enforced_then_resets_on_real_store(real_backend):  # noqa: F811
    """A 3/window limit blocks the 4th request, then reset re-opens the budget.

    check_rate_limit (the primitive every algorithm builds on) returns allowed
    for the first 3 requests and denied for the 4th against the real store; after
    reset(), the key is allowed again.
    """
    backend = get_backend()
    key = f"e2e:enforced:{real_backend}"
    limit, period = 3, 60

    decisions = [backend.check_rate_limit(key, limit, period)[0] for _ in range(4)]
    assert decisions == [True, True, True, False]

    backend.reset(key)

    allowed, meta = backend.check_rate_limit(key, limit, period)
    assert allowed is True
    assert meta["count"] == 1


def test_increment_reports_remaining_budget(real_backend):  # noqa: F811
    """increment() returns (count, remaining) so callers can emit headers.

    Against the real store, the remaining budget counts down as requests arrive
    and never goes negative once the limit is blown.
    """
    backend = get_backend()
    key = f"e2e:remaining:{real_backend}"
    limit, period = 5, 60

    seen = [backend.increment(key, period, limit) for _ in range(7)]
    counts = [c for c, _ in seen]
    remaining = [r for _, r in seen]

    assert counts == [1, 2, 3, 4, 5, 6, 7]
    assert remaining == [4, 3, 2, 1, 0, 0, 0]


def test_short_window_expires_and_budget_refreshes(real_backend):  # noqa: F811
    """A 1-second window expires on the real store and the budget refreshes.

    After filling a 2/1s bucket and waiting out the window, the real backend's
    TTL/eviction has dropped the old entries and a fresh request is allowed --
    proving expiry is enforced by the live store, not just in memory bookkeeping.
    """
    backend = get_backend()
    key = f"e2e:expiry:{real_backend}"
    limit, period = 2, 1

    first = [backend.check_rate_limit(key, limit, period)[0] for _ in range(3)]
    assert first == [True, True, False]

    # Wait out the window (plus margin) so the live store expires the entries.
    time.sleep(1.6)

    allowed, _ = backend.check_rate_limit(key, limit, period)
    assert allowed is True


# ---------------------------------------------------------------------------
# Multi-backend failover against the REAL store.
# ---------------------------------------------------------------------------


@skip_without_redis
def test_multi_backend_serves_through_healthy_primary():
    """RATELIMIT_BACKENDS with redis primary + memory fallback limits normally.

    With a healthy redis primary the MultiBackend routes everything to redis and
    enforces a 3/window limit just like a single backend -- the fallback is dormant
    but configured. Verified end-to-end through the real redis store.
    """
    backends = [
        {
            "name": "primary-redis",
            "backend": REDIS,
            "config": {"url": REDIS_CFG_URL},
        },
        {"name": "fallback-memory", "backend": MEMORY, "config": {}},
    ]
    with override_settings(
        RATELIMIT_BACKEND="multi",
        RATELIMIT_BACKENDS=backends,
        RATELIMIT_MULTI_BACKEND_STRATEGY="first_healthy",
        RATELIMIT_HEALTH_CHECK_INTERVAL=0,
        RATELIMIT_REDIS=dict(REDIS_CFG),
    ):
        clear_backend_cache()
        try:
            import redis as _redis

            _redis.Redis(**REDIS_CFG).flushdb()

            backend = get_backend()
            assert isinstance(backend, MultiBackend)

            key = "e2e:multi:healthy:primary"
            decisions = [backend.check_rate_limit(key, 3, 60)[0] for _ in range(4)]
            assert decisions == [True, True, True, False]

            # The write landed on the real redis primary, not the memory fallback.
            _, redis_backend = backend.backends[0]
            # The rejected fourth check is not recorded (#99).
            assert redis_backend.get_count(key, 60) == 3
        finally:
            clear_backend_cache()
            _redis.Redis(**REDIS_CFG).flushdb()


@skip_without_redis
def test_multi_backend_fails_over_to_memory_when_primary_is_dead():
    """Dead redis primary -> MultiBackend transparently uses the memory fallback.

    The primary points at a dead port. A fail-closed redis backend cannot connect
    at startup, so the MultiBackend drops it during initialization and is left with
    only the live memory fallback, which then serves every request and still
    enforces the 2/window limit. This is the resilience promise: a redis outage
    degrades to local limiting instead of taking the limiter down.
    """
    backends = [
        {
            "name": "primary-dead-redis",
            "backend": REDIS,
            "config": {"url": f"redis://localhost:{DEAD_REDIS_PORT}/0"},
        },
        {"name": "fallback-memory", "backend": MEMORY, "config": {}},
    ]
    with override_settings(
        RATELIMIT_BACKEND="multi",
        RATELIMIT_MULTI_BACKENDS=backends,
        RATELIMIT_MULTI_BACKEND_STRATEGY="first_healthy",
        RATELIMIT_HEALTH_CHECK_INTERVAL=0,
        RATELIMIT_REDIS={"host": "localhost", "port": DEAD_REDIS_PORT},
    ):
        clear_backend_cache()
        try:
            backend = get_backend()
            assert isinstance(backend, MultiBackend)

            # The unreachable primary was dropped; only the memory fallback remains.
            surviving = [name for name, _ in backend.backends]
            assert surviving == ["fallback-memory"]

            key = "e2e:multi:failover:dead-primary"
            decisions = [backend.check_rate_limit(key, 2, 60)[0] for _ in range(3)]
            assert decisions == [True, True, False]

            # State materialized on the surviving memory fallback.
            _, mem_backend = backend.backends[-1]
            # The rejected third check is not recorded (#99).
            assert mem_backend.get_count(key, 60) == 2
        finally:
            clear_backend_cache()


def test_multi_backend_memory_pair_round_trip():
    """Two memory backends behind MultiBackend: primary serves, state round-trips.

    A backend-agnostic failover topology (memory primary + memory fallback) that
    runs without any external service: requests are counted on the primary and a
    3/window limit is enforced through the multi layer.
    """
    backends = [
        {"name": "primary-mem", "backend": MEMORY, "config": {}},
        {"name": "fallback-mem", "backend": MEMORY, "config": {}},
    ]
    with override_settings(
        RATELIMIT_BACKEND="multi",
        RATELIMIT_MULTI_BACKENDS=backends,
        RATELIMIT_MULTI_BACKEND_STRATEGY="first_healthy",
        RATELIMIT_HEALTH_CHECK_INTERVAL=0,
    ):
        clear_backend_cache()
        try:
            backend = get_backend()
            assert isinstance(backend, MultiBackend)

            key = "e2e:multi:memory-pair"
            decisions = [backend.check_rate_limit(key, 3, 60)[0] for _ in range(4)]
            assert decisions == [True, True, True, False]

            _, primary = backend.backends[0]
            # The rejected fourth check is not recorded (#99).
            assert primary.get_count(key, 60) == 3
        finally:
            clear_backend_cache()


# ---------------------------------------------------------------------------
# Real outage scenario: redis on a DEAD port + fail_open semantics.
# ---------------------------------------------------------------------------


@skip_without_redis
def test_dead_redis_fail_open_true_allows_requests():
    """Redis pointed at a dead port with fail_open=True keeps allowing traffic.

    A misconfigured/unreachable Redis must not take the site down: with
    fail_open=True the backend constructs (redis handle is None) and incr returns
    a safe "allowed" value, so the HTTP endpoint keeps returning 200 during the
    outage instead of 5xx-ing every visitor.
    """
    with override_settings(
        RATELIMIT_BACKEND=REDIS,
        RATELIMIT_REDIS={"host": "localhost", "port": DEAD_REDIS_PORT},
        RATELIMIT_FAIL_OPEN=True,
    ):
        clear_backend_cache()
        try:
            backend = get_backend()
            assert backend.fail_open is True
            # Backend came up despite the dead port and fails open on incr.
            assert backend.incr("e2e:dead:fail-open", 60) == 0

            view = rate_limit(key="ip", rate="2/m")(_ok_view)
            codes = exhaust(view, 5, ip="198.51.100.7")
            # Never blocked: the outage degrades to "allow everything".
            assert codes == [200, 200, 200, 200, 200]
        finally:
            clear_backend_cache()


@skip_without_redis
def test_dead_redis_fail_open_false_denies():
    """Redis on a dead port with fail_open=False refuses rather than silently allow.

    Fail-closed deployments treat a backend outage as a hard error: constructing
    the Redis backend against a dead port raises ImproperlyConfigured (the limiter
    will not silently let everyone through). This is the security-first posture.
    """
    from django.core.exceptions import ImproperlyConfigured

    with override_settings(
        RATELIMIT_BACKEND=REDIS,
        RATELIMIT_REDIS={"host": "localhost", "port": DEAD_REDIS_PORT},
        RATELIMIT_FAIL_OPEN=False,
    ):
        clear_backend_cache()
        try:
            with pytest.raises(ImproperlyConfigured):
                get_backend()
        finally:
            clear_backend_cache()


# ---------------------------------------------------------------------------
# Database backend against the REAL test DB.
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_database_backend_round_trip_and_enforcement():
    """Database backend: incr/get_count/reset round-trip on the real test DB.

    The SQL-backed limiter durably records each increment as rows, reports the
    count back via an independent read, enforces a 3/window limit, and reset()
    deletes the rows so the budget re-opens -- all against the real Django DB.
    """
    with use_backend("database"):
        backend = get_backend()
        key = "e2e:db:round-trip"

        assert backend.get_count(key, 60) == 0
        for expected in range(1, 4):
            assert backend.incr(key, 60) == expected
        assert backend.get_count(key, 60) == 3

        # 4th request over a 3/window limit is denied.
        decisions = [backend.check_rate_limit(key, 3, 60)[0] for _ in range(2)]
        # Two more increments land us at counts 4 and 5 -> both over the limit.
        assert decisions == [False, False]

        backend.reset(key)
        assert backend.get_count(key, 60) == 0


@pytest.mark.django_db
def test_database_backend_distinct_keys_independent():
    """Database backend keys distinct buckets independently on the real DB.

    Two keys (e.g. two different client IPs) accumulate counts without bleeding
    into each other -- the per-key WHERE clause isolates their rows.
    """
    with use_backend("database"):
        backend = get_backend()
        key_a = "e2e:db:independent:A"
        key_b = "e2e:db:independent:B"

        for _ in range(5):
            backend.incr(key_a, 60)
        backend.incr(key_b, 60)

        assert backend.get_count(key_a, 60) == 5
        assert backend.get_count(key_b, 60) == 1

        backend.reset(key_a)
        assert backend.get_count(key_a, 60) == 0
        # Resetting A leaves B intact.
        assert backend.get_count(key_b, 60) == 1


@pytest.mark.django_db
def test_database_backend_get_reset_time_in_future():
    """Database backend reports a future reset time once a key has activity.

    get_reset_time is None for an untouched key and a future timestamp after the
    first incr, sourced from the window_end / expires_at columns on the real DB.
    """
    with use_backend("database"):
        backend = get_backend()
        key = "e2e:db:reset-time"

        assert backend.get_reset_time(key) is None

        before = int(time.time())
        backend.incr(key, 60)
        reset = backend.get_reset_time(key)

        assert reset is not None
        assert reset >= before


# ---------------------------------------------------------------------------
# Backend selection: short names, unknown names, and the out-of-the-box default.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, class_name",
    [
        ("memory", "MemoryBackend"),
        pytest.param("redis", "RedisBackend", marks=skip_without_redis),
        pytest.param("mongodb", "MongoDBBackend", marks=skip_without_mongo),
        pytest.param("memcached", "MemcachedBackend", marks=skip_without_memcached),
    ],
)
def test_short_backend_names_resolve(name, class_name):
    """``RATELIMIT_BACKEND = "<name>"`` and ``get_backend("<name>")`` both work."""
    with use_backend(name):  # supplies the live service's host/port settings
        with override_settings(RATELIMIT_BACKEND=name):
            clear_backend_cache()
            assert type(get_backend()).__name__ == class_name
            clear_backend_cache()
            assert type(get_backend(name)).__name__ == class_name


def test_unknown_backend_name_raises_improperly_configured():
    """A typo in the backend name fails loudly instead of limiting nothing."""
    from django.core.exceptions import ImproperlyConfigured

    clear_backend_cache()
    with pytest.raises(ImproperlyConfigured):
        get_backend("unknown_backend")


def test_memory_backend_is_the_default_when_setting_unset(settings):
    """A project that never sets RATELIMIT_BACKEND gets the in-memory backend."""
    from django_smart_ratelimit.config import reset_settings

    if hasattr(settings, "RATELIMIT_BACKEND"):
        del settings.RATELIMIT_BACKEND
    reset_settings()
    clear_backend_cache()
    try:
        assert type(get_backend()).__name__ == "MemoryBackend"
    finally:
        reset_settings()
        clear_backend_cache()


# ---------------------------------------------------------------------------
# MongoDB fixed window under either clock alignment
# ---------------------------------------------------------------------------


@skip_without_mongo
@pytest.mark.parametrize("align", [True, False])
def test_mongodb_fixed_window_enforces_with_any_alignment(align):
    """Fixed-window counting on MongoDB enforces under any clock alignment.

    Pre-fix, with ALIGN_WINDOW_TO_CLOCK=False the counter document was keyed on a
    per-request microsecond timestamp, so every request inserted a fresh count=1
    document and the limit was never enforced.
    """
    from pymongo import MongoClient

    MongoClient(host=MONGO_HOST, port=MONGO_PORT).drop_database("ratelimit")
    with override_settings(
        RATELIMIT_BACKEND=MONGODB,
        RATELIMIT_MONGODB={
            "host": MONGO_HOST,
            "port": MONGO_PORT,
            "database": "ratelimit",
            "algorithm": "fixed_window",
        },
        RATELIMIT_ALIGN_WINDOW_TO_CLOCK=align,
    ):
        from django_smart_ratelimit.backends import clear_backend_cache, get_backend

        clear_backend_cache()
        try:
            backend = get_backend()
            counts = [backend.incr("mongo-fw", 60) for _ in range(5)]
            assert counts == [1, 2, 3, 4, 5]
        finally:
            clear_backend_cache()
            MongoClient(host=MONGO_HOST, port=MONGO_PORT).drop_database("ratelimit")


# ---------------------------------------------------------------------------
# MongoDB: one view's algorithm= does not switch every other view
# ---------------------------------------------------------------------------


@skip_without_mongo
def test_mongodb_view_algorithm_does_not_leak_to_other_views():
    """A view's ``algorithm=`` used to be written into the shared backend.

    MongoDB reads its algorithm from that config on every call, so requests to
    a ``fixed_window`` view and a ``token_bucket`` view flipped a 3/m view
    between two collections, and it let 6 requests through.
    """
    login = rate_limit(key="mongo-login", rate="3/m")(_ok_view)
    export = rate_limit(key="mongo-export", rate="100/h", algorithm="fixed_window")(
        _ok_view
    )
    search = rate_limit(key="mongo-search", rate="100/h", algorithm="token_bucket")(
        _ok_view
    )
    with use_backend("mongodb"):
        codes = []
        for i in range(8):
            exhaust(export if i % 2 == 0 else search, 1)
            codes.extend(exhaust(login, 1))
        assert codes == [200, 200, 200, 429, 429, 429, 429, 429]
        assert get_backend().config["algorithm"] == "sliding_window"


# ---------------------------------------------------------------------------
# Async Redis backend: same settings and keyspace as the sync backend
# ---------------------------------------------------------------------------


def test_async_redis_backend_matches_sync_key_prefix():
    """Async backend shares the sync key prefix and honors RATELIMIT_KEY_PREFIX.

    (It previously hardcoded "rl:" and ignored the setting.)
    """
    clear_backend_cache()
    sync = get_backend("redis")
    asyncb = get_async_backend("redis")
    assert sync.key_prefix == asyncb.key_prefix

    clear_backend_cache()
    with override_settings(RATELIMIT_KEY_PREFIX="myapp:"):
        assert get_async_backend("redis").key_prefix == "myapp:"
    clear_backend_cache()


def test_async_redis_backend_honors_algorithm_setting():
    """The async backend honors RATELIMIT_ALGORITHM (was hardcoded sliding_window)."""
    clear_backend_cache()
    with override_settings(RATELIMIT_ALGORITHM="fixed_window"):
        assert get_async_backend("redis").algorithm == "fixed_window"
    clear_backend_cache()


@skip_without_redis
def test_sync_and_async_share_one_counter_fixed_window():
    """A sync incr and an async aincr for the same key hit ONE counter.

    Pre-fix the async backend used a different prefix ("rl:" vs "ratelimit:") and
    omitted the fixed-window clock-align suffix, so it wrote to a separate key —
    a client alternating sync/async endpoints got ~2x the limit.
    """
    import redis as redis_module

    redis_module.Redis(**REDIS_CFG).flushdb()
    clear_backend_cache()
    with override_settings(RATELIMIT_ALGORITHM="fixed_window"):
        sync = get_backend("redis")
        asyncb = get_async_backend("redis")
        first = sync.incr("e2e:sync-async:shared", 60)
        second = asyncio.run(asyncb.aincr("e2e:sync-async:shared", 60))
        assert first == 1
        assert second == 2  # shared counter -> 2, not a fresh 1
    clear_backend_cache()


# ---------------------------------------------------------------------------
# Backend shutdown and connection settings
# ---------------------------------------------------------------------------


def test_multi_backend_shutdown_stops_health_thread():
    """MultiBackend.shutdown() stops the daemon health-check thread.

    The thread previously had no stop hook, so it ran until interpreter exit and
    could write to stderr during teardown (an intermittent SIGABRT in CI). It is
    now stoppable and registered for atexit cleanup.
    """
    from django_smart_ratelimit.backends.multi import (
        _LIVE_MULTI_BACKENDS,
        MultiBackend,
    )

    with override_settings(
        RATELIMIT_BACKENDS=[
            {
                "name": "m1",
                "backend": "django_smart_ratelimit.backends.memory.MemoryBackend",
                "config": {},
            },
            {
                "name": "m2",
                "backend": "django_smart_ratelimit.backends.memory.MemoryBackend",
                "config": {},
            },
        ],
        RATELIMIT_HEALTH_CHECK_INTERVAL=1,
    ):
        backend = MultiBackend()
        assert backend in _LIVE_MULTI_BACKENDS
        assert backend._health_thread is not None
        assert backend._health_thread.is_alive()
        backend.shutdown()
        backend._health_thread.join(timeout=2)
        assert not backend._health_thread.is_alive()


def test_memory_backend_shutdown_stops_cleanup_thread():
    """MemoryBackend.shutdown() stops its daemon cleanup thread (atexit-registered)."""
    from django_smart_ratelimit.backends.memory import (
        _LIVE_MEMORY_BACKENDS,
        MemoryBackend,
    )

    backend = MemoryBackend(enable_background_cleanup=True)
    assert backend in _LIVE_MEMORY_BACKENDS
    assert backend._cleanup_thread is not None
    assert backend._cleanup_thread.is_alive()
    backend.shutdown()
    backend._cleanup_thread.join(timeout=2)
    assert not backend._cleanup_thread.is_alive()


@skip_without_mongo
def test_mongodb_backend_honors_uri():
    """A configured ``uri`` is used to connect (was silently ignored)."""
    clear_backend_cache()
    with override_settings(
        RATELIMIT_BACKEND="django_smart_ratelimit.backends.mongodb.MongoDBBackend",
        RATELIMIT_MONGODB={
            "uri": f"mongodb://{MONGO_HOST}:{MONGO_PORT}",
            "database": "ratelimit",
            "algorithm": "fixed_window",
        },
    ):
        backend = get_backend()
        # If the uri were ignored it would still hit localhost, so prove the
        # connection is live and functional rather than asserting on internals.
        assert backend.incr("e2e:mongo-uri", 60) == 1
    clear_backend_cache()


# ---------------------------------------------------------------------------
# Database token-bucket model stores bucket sizes above 2**31-1
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_token_bucket_model_accepts_large_bucket_size():
    """bucket_size above 2**31-1 is storable (fields widened to BigInteger)."""
    from django.utils import timezone

    from django_smart_ratelimit.models import RateLimitTokenBucket

    big = 3_000_000_000  # > 2**31 - 1
    bucket = RateLimitTokenBucket.objects.create(
        key="v410:big",
        tokens=float(big),
        bucket_size=big,
        refill_rate=1.0,
        last_update=timezone.now(),
    )
    bucket.refresh_from_db()
    assert bucket.bucket_size == big


# ---------------------------------------------------------------------------
# MultiBackend on live stores: round robin and failover
# ---------------------------------------------------------------------------


@skip_without_redis
def test_multi_backend_round_robin_distributes_writes():
    """round_robin strategy spreads increments across the configured backends."""
    from django_smart_ratelimit.backends.multi import MultiBackend

    with override_settings(
        RATELIMIT_BACKENDS=[
            {"name": "a", "backend": MEMORY, "config": {}},
            {"name": "b", "backend": MEMORY, "config": {}},
        ],
        RATELIMIT_MULTI_BACKEND_STRATEGY="round_robin",
        RATELIMIT_HEALTH_CHECK_INTERVAL=30,
    ):
        multi = MultiBackend()
        try:
            for _ in range(6):
                multi.incr("rr:key", 60)
            (_an, a), (_bn, b) = multi.backends
            # Both backends received at least one write (not all on one).
            assert a.get_count("rr:key", 60) > 0
            assert b.get_count("rr:key", 60) > 0
        finally:
            multi.shutdown()


@skip_without_mongo
def test_multi_backend_fails_over_to_a_second_live_store():
    """With a dead primary and a LIVE secondary (MongoDB), enforcement still
    works -- failover lands on the second real store, not just memory.
    """
    from django_smart_ratelimit.backends import clear_backend_cache, get_backend

    with override_settings(
        RATELIMIT_BACKEND="django_smart_ratelimit.backends.multi.MultiBackend",
        RATELIMIT_BACKENDS=[
            {
                "name": "dead",
                "backend": REDIS,
                # A url: until 5.0 the backend ignores a host and port here
                # and connected to the live RATELIMIT_REDIS instead.
                "config": {"url": "redis://127.0.0.1:6399/0"},
            },
            {
                "name": "mongo",
                "backend": MONGODB,
                "config": {
                    "host": MONGO_HOST,
                    "port": MONGO_PORT,
                    "database": "ratelimit",
                },
            },
        ],
        RATELIMIT_MULTI_BACKEND_STRATEGY="first_healthy",
        RATELIMIT_FAIL_OPEN=True,
        RATELIMIT_HEALTH_CHECK_INTERVAL=0,
    ):
        from pymongo import MongoClient

        MongoClient(host=MONGO_HOST, port=MONGO_PORT).drop_database("ratelimit")
        clear_backend_cache()
        try:
            backend = get_backend()
            counts = [backend.incr("failover:key", 60) for _ in range(3)]
            # MongoDB (the live secondary) served and counted the requests.
            assert counts == [1, 2, 3]
            _, mongo = backend.backends[-1]
            assert mongo.get_count("failover:key", 60) == 3
        finally:
            clear_backend_cache()
            MongoClient(host=MONGO_HOST, port=MONGO_PORT).drop_database("ratelimit")


# ---------------------------------------------------------------------------
# RATELIMIT_BACKEND_CONFIG reaches the configured backend's constructor.
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_backend_config_is_passed_to_the_configured_backend():
    """The documented setting reaches the backend's constructor.

    docs/database_backend.md describes it, but get_backend() built the backend
    without it.
    """
    from django_smart_ratelimit.backends.database import DatabaseBackend

    with override_settings(
        RATELIMIT_BACKEND="database",
        RATELIMIT_BACKEND_CONFIG={
            "algorithm": "sliding_window",
            "enable_background_cleanup": False,
        },
    ):
        clear_backend_cache()
        try:
            backend = get_backend()
            assert isinstance(backend, DatabaseBackend)
            assert backend._algorithm == "sliding_window"
            assert backend._cleanup_thread is None
        finally:
            clear_backend_cache()


def test_backend_config_is_not_applied_to_other_backends():
    """The config belongs to RATELIMIT_BACKEND only.

    A backend a view names explicitly is built without it.
    """
    with override_settings(
        RATELIMIT_BACKEND="database",
        RATELIMIT_BACKEND_CONFIG={"max_keys": 7},
    ):
        clear_backend_cache()
        try:
            assert get_backend("memory")._max_keys != 7
        finally:
            clear_backend_cache()


# A database outage follows RATELIMIT_FAIL_OPEN, whatever the driver raises.
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("fail_open, expected", [(True, 200), (False, 429)])
def test_database_outage_follows_fail_open(fail_open, expected):
    """A closed connection raises InterfaceError, which is not a
    DatabaseError, and get_reset_time had no error handling at all: the view
    returned a 500 even with fail_open.
    """
    from unittest import mock

    from django.db import InterfaceError, connections

    with override_settings(RATELIMIT_BACKEND="database", RATELIMIT_FAIL_OPEN=fail_open):
        clear_backend_cache()
        try:
            view = rate_limit(key="ip", rate="5/m")(_ok_view)
            get_backend()  # built while the database is still up
            database = connections["default"]
            with mock.patch.object(
                database,
                "ensure_connection",
                side_effect=InterfaceError("connection already closed"),
            ):
                database.close()
                status = exhaust(view, 1, ip="203.0.113.180")[0]
        finally:
            clear_backend_cache()
    assert status == expected


# ---------------------------------------------------------------------------
# A backend that was down at startup connects once its store is back.
# ---------------------------------------------------------------------------


@skip_without_redis
def test_redis_backend_down_at_startup_reconnects():
    """With fail_open, a failed startup ping left the backend disabled until
    the process restarted (every call failed open).
    """
    from unittest import mock

    import redis as redis_module

    from django_smart_ratelimit.backends.redis_backend import RedisBackend

    with override_settings(RATELIMIT_REDIS=dict(REDIS_CFG), RATELIMIT_FAIL_OPEN=True):
        with mock.patch.object(
            RedisBackend,
            "_check_connection",
            side_effect=redis_module.ConnectionError("down at startup"),
        ):
            backend = RedisBackend()
        assert backend.redis is None
        backend._next_connect_attempt = 0.0  # skip the wait between attempts
        key = f"e2e:redis:reconnect:{time.time_ns()}"
        assert [backend.incr(key, 60) for _ in range(2)] == [1, 2]


@skip_without_mongo
def test_mongodb_backend_down_at_startup_reconnects():
    """Same for MongoDB: a failed startup connection disabled the backend."""
    from unittest import mock

    from django_smart_ratelimit.backends import mongodb as mongodb_module

    cfg = {"host": MONGO_HOST, "port": MONGO_PORT, "database": "ratelimit"}
    with override_settings(RATELIMIT_MONGODB=cfg, RATELIMIT_FAIL_OPEN=True):
        with mock.patch.object(
            mongodb_module, "MongoClient", side_effect=Exception("down")
        ):
            backend = mongodb_module.MongoDBBackend()
        assert backend._collection is None  # startup really failed
        backend._next_connect_attempt = 0.0
        key = f"e2e:mongo:reconnect:{time.time_ns()}"
        assert [backend.incr(key, 60) for _ in range(2)] == [1, 2]


# ---------------------------------------------------------------------------
# Redis token bucket: fractional rates and waits survive the Lua reply.
# ---------------------------------------------------------------------------


@skip_without_redis
def test_redis_token_bucket_keeps_fractional_values():
    """Redis truncates Lua numbers to integers: a 0.3/s refill came back as 0,
    and a 3.33 s wait as 3.
    """
    from django_smart_ratelimit.backends.redis_backend import RedisBackend

    with override_settings(RATELIMIT_REDIS=dict(REDIS_CFG)):
        backend = RedisBackend()
        key = f"e2e:redis:tb:{time.time_ns()}"
        assert backend.token_bucket_check(key, 1, 0.3, 1, 1)[0] is True
        allowed, meta = backend.token_bucket_check(key, 1, 0.3, 1, 1)
    assert allowed is False
    assert meta["refill_rate"] == pytest.approx(0.3)
    assert meta["time_to_refill"] == pytest.approx(1 / 0.3, abs=0.05)
