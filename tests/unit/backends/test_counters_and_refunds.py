"""sliding_window_counter, GCRA and refund(), alike on every backend."""

import os
import random
import threading
import time
import uuid
from datetime import datetime, timezone
from unittest import mock

import pytest

from django_smart_ratelimit.algorithms import (
    GCRAAlgorithm,
    LeakyBucketAlgorithm,
    TokenBucketAlgorithm,
)
from django_smart_ratelimit.backends.base import BaseBackend
from django_smart_ratelimit.backends.database import DatabaseBackend
from django_smart_ratelimit.backends.memory import MemoryBackend
from django_smart_ratelimit.backends.redis_backend import RedisBackend
from django_smart_ratelimit.backends.utils import (
    window_counter_count,
    window_counter_reset,
    window_counter_state,
)

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
MONGODB_URL = os.environ.get("MONGODB_URL", "mongodb://localhost:27017")

pytestmark = pytest.mark.django_db


class Clock:
    """A clock that every backend reads."""

    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now

    def datetime(self):
        return datetime.fromtimestamp(self.now, tz=timezone.utc)


@pytest.fixture
def clock():
    backends = "django_smart_ratelimit.backends"
    # The start of a 60-second window, near the real time (Redis TTLs are real).
    fake = Clock(float(time.time() // 60 * 60))
    with (
        mock.patch(f"{backends}.utils.time.time", fake.time),
        mock.patch("django.utils.timezone.now", fake.datetime),
        mock.patch(f"{backends}.mongodb.get_current_datetime", fake.datetime),
    ):
        yield fake


def make(name, algorithm, settings):
    settings.RATELIMIT_ALGORITHM = algorithm
    if name == "memory":
        return MemoryBackend(enable_background_cleanup=False)
    if name == "database":
        return DatabaseBackend(algorithm=algorithm)
    if name == "redis":
        redis = pytest.importorskip("redis")
        try:
            redis.from_url(REDIS_URL).ping()
        except redis.exceptions.RedisError:
            pytest.skip("Redis is not available")
        return RedisBackend(url=REDIS_URL)
    pytest.importorskip("pymongo")
    from django_smart_ratelimit.backends.mongodb import MongoDBBackend

    try:
        return MongoDBBackend(
            uri=MONGODB_URL,
            database="ratelimit_test_417",
            algorithm=algorithm,
            atomic_sliding_window=name == "mongodb-atomic",
            server_selection_timeout=500,
            fail_open=False,
        )
    except Exception:
        pytest.skip("MongoDB is not available")


@pytest.fixture
def key():
    return f"counter-{uuid.uuid4().hex}"


COUNTER_BACKENDS = ["memory", "redis", "database"]


@pytest.mark.parametrize("name", COUNTER_BACKENDS)
def test_window_counter_matches_the_formula(name, key, clock, settings):
    backend = make(name, "sliding_window_counter", settings)
    rng = random.Random(417)
    index, count, previous = int(clock.now // 60), 0, 0
    decisions = set()
    for _ in range(120):
        clock.now += rng.choice([0.25, 1, 3, 7, 31, 70, 130])
        cost = rng.choice([1, 1, 2, 5])
        index, count, previous, estimate = window_counter_state(
            index, count, previous, 60, clock.now
        )
        assert backend.get_count(key, 60) == window_counter_count(estimate)
        assert backend.get_reset_time(key) == window_counter_reset(
            index, count, previous, 60, clock.now
        )
        hit = backend.hit(key, 60, 10, cost)
        assert hit.allowed == (window_counter_count(estimate + cost) <= 10)
        assert hit.count == window_counter_count(estimate + cost)
        count += cost if hit.allowed else 0
        decisions.add(hit.allowed)
    assert decisions == {True, False}
    backend.reset(key)
    assert backend.get_count(key, 60) == 0


def test_window_counter_stops_the_double_burst(key, clock, settings):
    """A fixed window admits twice the limit around its boundary."""
    admitted = {}
    for algorithm in ("fixed_window", "sliding_window_counter"):
        clock.now = clock.now // 60 * 60 + 60
        backend = make("memory", algorithm, settings)
        admitted[algorithm] = int(backend.hit(key, 60, 10).allowed)
        clock.now += 59
        admitted[algorithm] += sum(backend.hit(key, 60, 10).allowed for _ in range(20))
        clock.now += 2
        admitted[algorithm] += sum(backend.hit(key, 60, 10).allowed for _ in range(20))
    assert admitted == {"fixed_window": 20, "sliding_window_counter": 10}


def test_window_counter_reset_time_lets_one_in():
    for index, count, previous, now in [
        (10, 5, 5, 601.0),
        (10, 10, 0, 630.0),
        (10, 2, 9, 655.0),
        (10, 0, 1, 610.0),
        (10, 1, 0, 659.5),
    ]:
        estimate = window_counter_state(index, count, previous, 60, now)[3]
        reset = window_counter_reset(index, count, previous, 60, now)
        later = window_counter_state(index, count, previous, 60, reset)[3]
        assert later <= max(0, estimate - 1) + 1e-9
        assert reset > now
    assert window_counter_reset(10, 0, 0, 60, 610.0) is None


@pytest.mark.parametrize("name", COUNTER_BACKENDS)
def test_gcra_decides_like_the_token_bucket(name, key, clock, settings):
    backend = make(name, "sliding_window", settings)
    reference = MemoryBackend(enable_background_cleanup=False)
    gcra, bucket = GCRAAlgorithm({"burst": 8}), TokenBucketAlgorithm({"bucket_size": 8})
    rng = random.Random(417)
    decisions = set()
    for _ in range(150):
        clock.now += rng.choice([0, 0.1, 1.3, 4.7, 11.9])
        cost = rng.choice([1, 1, 3])
        allowed, meta = gcra.is_allowed(backend, key, 12, 60, tokens_requested=cost)
        expected, wanted = bucket.is_allowed(
            reference, key, 12, 60, tokens_requested=cost
        )
        assert allowed == expected
        assert meta["tokens_remaining"] == pytest.approx(
            wanted["tokens_remaining"], abs=0.01
        )
        assert meta["time_to_refill"] == pytest.approx(
            wanted["time_to_refill"], abs=0.01
        )
        info = gcra.get_info(backend, key, 12, 60)
        assert info["tokens_remaining"] == pytest.approx(
            wanted["tokens_remaining"], abs=0.01
        )
        decisions.add(allowed)
    assert decisions == {True, False}
    backend.reset(key)
    assert gcra.get_info(backend, key, 12, 60)["tokens_remaining"] == 8


def test_gcra_on_redis_stores_one_value_and_nothing_when_refusing(key, clock, settings):
    backend = make("redis", "sliding_window", settings)
    gcra = GCRAAlgorithm()
    stored = f"{backend.key_prefix}{key}:gcra"
    for _ in range(3):
        assert gcra.is_allowed(backend, key, 3, 60)[0]
    before = backend.redis.get(stored)
    assert backend.redis.type(stored) in (b"string", "string")
    assert not gcra.is_allowed(backend, key, 3, 60)[0]
    assert backend.redis.get(stored) == before


ALL_WINDOWS = [
    (name, algorithm)
    for name in ("memory", "redis", "database", "mongodb", "mongodb-atomic")
    for algorithm in ("sliding_window", "fixed_window", "sliding_window_counter")
    if algorithm != "sliding_window_counter" or not name.startswith("mongodb")
]


@pytest.mark.parametrize("name, algorithm", ALL_WINDOWS)
def test_refund_gives_a_window_back(name, algorithm, key, clock, settings):
    backend = make(name, algorithm, settings)
    clock.now += 5
    for _ in range(3):
        assert backend.hit(key, 60, 3).allowed
    assert not backend.hit(key, 60, 3).allowed
    assert backend.refund(key, 60, 2)
    assert backend.get_count(key, 60) == 1
    assert backend.hit(key, 60, 3, 2).allowed
    # Never below zero.
    assert backend.refund(key, 60, 3)
    assert backend.get_count(key, 60) == 0
    assert not backend.refund(key, 60, 1)
    assert backend.get_count(key, 60) == 0


@pytest.mark.parametrize("name, algorithm", ALL_WINDOWS)
def test_refund_leaves_later_charges_alone(name, algorithm, key, clock, settings):
    if name == "redis" and algorithm == "fixed_window":
        pytest.skip("Redis dates a fixed window by its real TTL")
    backend = make(name, algorithm, settings)
    clock.now += 5
    charged = clock.now
    backend.hit(key, 60, 9)
    clock.now += 130  # its window is over
    backend.hit(key, 60, 9)
    assert not backend.refund(key, 60, 1, charged)
    assert backend.get_count(key, 60) == 1


@pytest.mark.parametrize("name", ["memory", "redis", "mongodb", "mongodb-atomic"])
def test_refund_takes_the_entry_of_the_charge(name, key, clock, settings):
    """Refunding an old request must not free the slot of a recent one."""
    backend = make(name, "sliding_window", settings)
    backend.hit(key, 60, 9)
    charged = clock.now
    clock.now += 40
    backend.hit(key, 60, 9)
    assert backend.refund(key, 60, 1, charged)
    clock.now += 30  # the first would have expired by now, the second has not
    assert backend.get_count(key, 60) == 1


@pytest.mark.parametrize("name", COUNTER_BACKENDS)
@pytest.mark.parametrize("algorithm_class", [TokenBucketAlgorithm, GCRAAlgorithm])
def test_refund_gives_tokens_back(name, algorithm_class, key, clock, settings):
    backend = make(name, "sliding_window", settings)
    algorithm = algorithm_class()
    assert algorithm.is_allowed(backend, key, 5, 3600, tokens_requested=5)[0]
    assert not algorithm.is_allowed(backend, key, 5, 3600)[0]
    assert algorithm.refund(backend, key, 5, 3600, 2)
    assert algorithm.is_allowed(backend, key, 5, 3600, tokens_requested=2)[0]
    assert not algorithm.is_allowed(backend, key, 5, 3600)[0]
    # Refunding more than was used does not grow the bucket.
    assert algorithm.refund(backend, key, 5, 3600, 50)
    assert algorithm.is_allowed(backend, key, 5, 3600, tokens_requested=5)[0]
    assert not algorithm.is_allowed(backend, key, 5, 3600)[0]


@pytest.mark.parametrize("name", ["redis", "database"])
def test_refund_empties_a_leaky_bucket(name, key, clock, settings):
    backend = make(name, "sliding_window", settings)
    algorithm = LeakyBucketAlgorithm()
    assert algorithm.is_allowed(backend, key, 5, 3600, request_cost=5)[0]
    assert algorithm.refund(backend, key, 5, 3600, 50)
    assert algorithm.is_allowed(backend, key, 5, 3600, request_cost=5)[0]
    assert not algorithm.is_allowed(backend, key, 5, 3600)[0]


def test_backend_without_refund_says_so_once(caplog):
    class Custom(BaseBackend):
        def incr(self, key, period):
            return 1

        def reset(self, key):
            pass

        def get_count(self, key, period=60):
            return 0

        def get_reset_time(self, key):
            return None

    assert not Custom().refund("k", 60)
    assert not Custom().refund("k", 60)
    assert caplog.text.count("does not implement refund()") == 1


@pytest.mark.parametrize("name", ["memory", "redis", "mongodb-atomic"])
def test_concurrent_requests_never_pass_the_limit(name, key, settings):
    algorithm = (
        "sliding_window" if name.startswith("mongo") else "sliding_window_counter"
    )
    backend = make(name, algorithm, settings)
    admitted = []
    barrier = threading.Barrier(12)

    def client():
        barrier.wait()
        for _ in range(10):
            if backend.hit(key, 3600, 25).allowed:
                admitted.append(1)

    threads = [threading.Thread(target=client) for _ in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(admitted) == 25


def test_atomic_mongodb_window_counts_and_resets(key, clock, settings):
    backend = make("mongodb-atomic", "sliding_window", settings)
    start = clock.now
    for step in range(3):
        clock.now = start + step * 10
        assert backend.hit(key, 60, 3).allowed
    assert not backend.hit(key, 60, 3).allowed
    assert backend.get_count(key, 60) == 3
    assert backend.get_reset_time(key) == int(start + 60)
    clock.now = start + 61
    assert backend.hit(key, 60, 3).allowed
    assert not backend.hit(key, 60, 3).allowed
    backend.reset(key)
    assert backend.get_count(key, 60) == 0
    assert backend.get_reset_time(key) is None
