"""Tests for multi-backend support."""

import random
import time
from unittest.mock import patch

import pytest

from django.test import TestCase, override_settings

from django_smart_ratelimit import BackendFactory, BackendHealthChecker, MultiBackend
from tests.utils import MockBackend


class TestBackendFactory(TestCase):
    """Test backend factory functionality."""

    def test_backend_cache(self):
        """Test that backend classes are cached."""
        # Clear cache first
        BackendFactory.clear_cache()

        # First call should load and cache
        backend_class1 = BackendFactory.get_backend_class(
            "django_smart_ratelimit.backends.memory.MemoryBackend"
        )

        # Second call should use cache
        backend_class2 = BackendFactory.get_backend_class(
            "django_smart_ratelimit.backends.memory.MemoryBackend"
        )

        assert backend_class1 is backend_class2

    @pytest.mark.django_db
    @override_settings(RATELIMIT_BACKEND=None, RATELIMIT_BACKEND_CONFIG={})
    def test_create_from_settings_default(self):
        """Test creating backend from settings with default."""
        with patch.object(BackendFactory, "create_backend") as mock_create:
            BackendFactory.create_from_settings()
            mock_create.assert_called_once_with(
                "django_smart_ratelimit.backends.redis_backend.RedisBackend"
            )

    @pytest.mark.django_db
    @override_settings(
        RATELIMIT_BACKEND="custom.backend.Class",
        RATELIMIT_BACKEND_CONFIG={"key": "value"},
    )
    def test_create_from_settings_custom(self):
        """Test creating backend from settings with custom configuration."""
        with patch.object(BackendFactory, "create_backend") as mock_create:
            BackendFactory.create_from_settings()
            mock_create.assert_called_once_with("custom.backend.Class", key="value")


class TestBackendHealthChecker(TestCase):
    """Test backend health checker functionality."""

    def test_health_check_healthy_backend(self):
        """Test health check with healthy backend."""
        backend = MockBackend()
        checker = BackendHealthChecker(check_interval=1)

        assert checker.is_healthy("test_backend", backend)

    def test_health_check_unhealthy_backend(self):
        """Test health check with unhealthy backend."""
        backend = MockBackend(fail_operations=True)
        checker = BackendHealthChecker(check_interval=1)

        assert not checker.is_healthy("test_backend", backend)

    def test_health_check_caching(self):
        """Test that health check results are cached."""
        backend = MockBackend()
        checker = BackendHealthChecker(check_interval=10)

        # First check
        result1 = checker.is_healthy("test_backend", backend)
        call_count1 = len(backend.operation_calls)

        # Second check (should use cache)
        result2 = checker.is_healthy("test_backend", backend)
        call_count2 = len(backend.operation_calls)

        assert result1 == result2
        assert call_count1 == call_count2  # No additional calls

    def test_health_check_cache_expiry(self):
        """Test that health check cache expires."""
        backend = MockBackend()
        checker = BackendHealthChecker(check_interval=0.1)

        # First check
        checker.is_healthy("test_backend", backend)
        call_count1 = len(backend.operation_calls)

        # Wait for cache to expire
        time.sleep(0.2)

        # Second check (should not use cache)
        checker.is_healthy("test_backend", backend)
        call_count2 = len(backend.operation_calls)

        assert call_count2 > call_count1  # Additional calls made


class TestMultiBackend(TestCase):
    """Test multi-backend functionality."""

    def test_init_empty_backends(self):
        """Test initializing multi-backend with empty backend list."""
        with pytest.raises(ValueError):
            MultiBackend(backends=[])

    def test_recovery_after_failover(self):
        """Test return to primary after recovery."""
        primary = MockBackend(fail_operations=True)
        secondary = MockBackend()

        with patch.object(BackendFactory, "create_backend") as mock_create:
            mock_create.side_effect = [primary, secondary]

            config = {
                "backends": [
                    {"name": "primary", "backend": "mock.Primary"},
                    {"name": "secondary", "backend": "mock.Secondary"},
                ],
                "fallback_strategy": "first_healthy",
                "health_check_interval": 0,  # Check every time
            }

            multi = MultiBackend(**config)

            # Helper to count specific operations
            def count_ops(backend, op_name):
                return sum(1 for op in backend.operation_calls if op[0] == op_name)

            # Use secondary during failure
            multi.increment("test:key", window_seconds=60, limit=10)
            assert count_ops(secondary, "increment") == 1

            # Recover primary
            primary.fail_operations = False

            # Should use primary again
            multi.increment("test:key", window_seconds=60, limit=10)

            # Primary should have been called (health check + increment)
            # Note: MockBackend records all calls
            assert count_ops(primary, "increment") >= 1

    def test_backend_config_missing_backend_key(self):
        """Test handling of backend config without 'backend' key."""
        config = {"backends": [{"name": "invalid"}]}  # Missing 'backend' key

        # Should not raise exception during init, but should have no backends
        with pytest.raises(ValueError):
            MultiBackend(**config)

    def test_round_robin_with_failed_backends(self):
        """Test round-robin strategy with some failed backends."""
        backend1 = MockBackend(fail_operations=True)
        backend2 = MockBackend()
        backend3 = MockBackend(fail_operations=True)

        with patch.object(BackendFactory, "create_backend") as mock_create:
            mock_create.side_effect = [backend1, backend2, backend3]

            config = {
                "backends": [
                    {"name": "backend1", "backend": "mock.Backend1"},
                    {"name": "backend2", "backend": "mock.Backend2"},
                    {"name": "backend3", "backend": "mock.Backend3"},
                ],
                "fallback_strategy": "round_robin",
            }

            multi_backend = MultiBackend(**config)

            # Multiple calls should all use backend2 (the only healthy one)
            for _ in range(3):
                count = multi_backend.get_count("test_key")
                assert count == 1

            # Only backend2 should have successful operation calls
            assert len(backend2.operation_calls) >= 3

    def test_all_methods_with_single_backend(self):
        """Test all methods work with single backend configuration."""
        backend = MockBackend()

        with patch.object(BackendFactory, "create_backend") as mock_create:
            mock_create.return_value = backend

            config = {"backends": [{"name": "single", "backend": "mock.Backend"}]}

            multi_backend = MultiBackend(**config)

            # Test all methods
            assert multi_backend.incr("key", 60) == 1
            assert multi_backend.get_count("key") == 1
            assert multi_backend.get_reset_time("key") is not None
            multi_backend.reset("key")
            assert multi_backend.increment("key", 60, 10) == (1, 9)
            assert multi_backend.cleanup_expired() == 10

            # Verify all methods were called
            expected_calls = [
                ("incr", "key", 60),
                ("get_count", "key"),
                ("get_reset_time", "key"),
                ("reset", "key"),
                ("increment", "key", 60, 10),
                ("cleanup_expired",),
            ]

            for expected_call in expected_calls:
                assert expected_call in backend.operation_calls


import itertools
import threading
from unittest.mock import MagicMock

from django_smart_ratelimit import get_backend

# --- Merged real integration test ---


class MultiBackendIntegrationTest(TestCase):
    """Real integration using settings-driven MultiBackend with Memory backends."""

    @override_settings(
        RATELIMIT_BACKENDS=[
            {
                "name": "memory1",
                "backend": "django_smart_ratelimit.backends.memory.MemoryBackend",
                "config": {},
            },
            {
                "name": "memory2",
                "backend": "django_smart_ratelimit.backends.memory.MemoryBackend",
                "config": {},
            },
        ],
        RATELIMIT_MULTI_BACKEND_STRATEGY="first_healthy",
        RATELIMIT_HEALTH_CHECK_INTERVAL=30,
    )
    def test_multi_backend_integration(self):
        backend = get_backend()
        self.assertIsInstance(backend, MultiBackend)

        key = "test_integration_key"

        count = backend.incr(key, 60)
        self.assertEqual(count, 1)

        count = backend.get_count(key)
        self.assertEqual(count, 1)

        reset_time = backend.get_reset_time(key)
        self.assertIsNotNone(reset_time)

        status = backend.get_backend_status()
        self.assertIn("memory1", status)
        self.assertIn("memory2", status)
        self.assertTrue(status["memory1"]["healthy"])
        self.assertTrue(status["memory2"]["healthy"])

        stats = backend.get_stats()
        self.assertEqual(stats["total_backends"], 2)
        self.assertEqual(stats["healthy_backends"], 2)
        self.assertEqual(stats["fallback_strategy"], "first_healthy")

        backend.reset(key)
        self.assertEqual(backend.get_count(key), 0)

    def test_chaos_style_steady_state_routing_validation(self):
        """Test that routing reaches steady state despite chaotic conditions."""
        backend1 = MockBackend()
        backend2 = MockBackend()
        backend3 = MockBackend()

        # Simulate chaotic conditions - backends going up and down
        def make_chaotic_backend(base_backend, failure_probability=0.3):
            """Make a backend that fails randomly with given probability."""
            original_health = base_backend.health
            original_get_count = base_backend.get_count

            def chaotic_health():
                if random.random() < failure_probability:
                    raise Exception("Chaotic failure")
                return original_health()

            def chaotic_get_count(key, period=60):
                if random.random() < failure_probability:
                    raise Exception("Chaotic operation failure")
                return original_get_count(key, period)

            base_backend.health = chaotic_health
            base_backend.get_count = chaotic_get_count
            return base_backend

        # Create chaotic backends with different failure rates
        chaotic_backend1 = make_chaotic_backend(backend1, 0.4)  # 40% failure rate
        chaotic_backend2 = make_chaotic_backend(backend2, 0.2)  # 20% failure rate
        chaotic_backend3 = make_chaotic_backend(backend3, 0.1)  # 10% failure rate

        with patch.object(BackendFactory, "create_backend") as mock_create:
            mock_create.side_effect = [
                chaotic_backend1,
                chaotic_backend2,
                chaotic_backend3,
            ]

            config = {
                "backends": [
                    {"name": "chaotic1", "backend": "mock.ChaoticBackend1"},
                    {"name": "chaotic2", "backend": "mock.ChaoticBackend2"},
                    {"name": "chaotic3", "backend": "mock.ChaoticBackend3"},
                ],
                "fallback_strategy": "first_healthy",
                "health_check_interval": 0.05,  # Very frequent health checks
            }

            random.seed(123)  # Fixed seed for reproducible results
            multi_backend = MultiBackend(**config)

            # Run operations over time to allow steady state to emerge
            operations_over_time = []
            successful_ops = 0

            for iteration in range(200):
                try:
                    # Allow health state to update periodically
                    if iteration % 10 == 0:
                        time.sleep(0.06)  # Let health checks run

                    multi_backend.get_count(f"chaos_test_{iteration}")
                    successful_ops += 1
                    operations_over_time.append(True)
                except Exception:
                    operations_over_time.append(False)

            # System should achieve reasonable success rate despite chaos
            success_rate = successful_ops / 200
            assert success_rate >= 0.4  # At least 40% success rate

            # Verify steady state: success rate should improve over time
            # Check last 20 operations vs first 20 operations
            early_success = sum(operations_over_time[:20])
            late_success = sum(operations_over_time[-20:])

            # Later operations should be at least as successful (steady state)
            assert late_success >= early_success * 0.8  # Allow some variation

            # Backend3 (most reliable) should have the most successful operations
            backend3_calls = len(chaotic_backend3.operation_calls)
            backend1_calls = len(chaotic_backend1.operation_calls)

            # Most reliable backend should be used more (eventually)
            assert backend3_calls >= backend1_calls * 0.5  # Some tolerance for chaos


# ---------------------------------------------------------------------------
# Round-robin thread safety
# ---------------------------------------------------------------------------


class MultiBackendConcurrencyTests(TestCase):
    """Tests for multi-backend concurrency."""

    def test_round_robin_thread_safety(self):
        """Test round-robin is thread-safe under concurrent access."""
        # Create 3 memory backends
        backends = [
            {
                "backend": "django_smart_ratelimit.backends.memory.MemoryBackend",
                "name": "b1",
            },
            {
                "backend": "django_smart_ratelimit.backends.memory.MemoryBackend",
                "name": "b2",
            },
            {
                "backend": "django_smart_ratelimit.backends.memory.MemoryBackend",
                "name": "b3",
            },
        ]

        multi = MultiBackend(
            backends=backends,
            fallback_strategy="round_robin",
            enable_circuit_breaker=False,
        )

        # We want to verify that backends are selected in round-robin fashion
        # even with concurrent access.
        # Since we can't easily check which backend was used internally without mocking,
        # we'll mock the backends in the multi instance.

        # Replace initialized backends with mocks
        mock_backends = []
        for i in range(3):
            mock = MagicMock()
            mock.get_count.return_value = 0
            mock_backends.append((f"b{i+1}", mock))

        multi.backends = mock_backends

        # Update thread-safe cycle with new backends
        multi._backend_cycle = itertools.cycle(multi.backends)
        multi._backend_health = {id(b): True for _, b in multi.backends}

        # Pre-warm health checks to avoid counting them in the test
        for name, mock in mock_backends:
            multi.health_checker.is_healthy(name, mock)
            mock.reset_mock()

        # Function to be run in threads
        def make_request():
            multi.get_count("key")

        threads = []
        for _ in range(30):
            t = threading.Thread(target=make_request)
            threads.append(t)
            t.start()

        for t in threads:
            t.join()

        # Verify distribution
        # Each backend should have been called roughly 10 times
        counts = [mock.get_count.call_count for _, mock in mock_backends]
        print(f"Backend counts: {counts}")

        # In a perfect round-robin with 30 requests and 3 backends, each gets 10.
        # Since we advance index atomically, it should be exactly 10.
        for count in counts:
            self.assertEqual(count, 10)


_TWO_MEMORY = {
    "backends": [
        {
            "name": "a",
            "backend": "django_smart_ratelimit.backends.memory.MemoryBackend",
        },
        {
            "name": "b",
            "backend": "django_smart_ratelimit.backends.memory.MemoryBackend",
        },
    ],
    "health_check_interval": 3600,  # no health thread pass during the test
}


def test_backends_all_marked_unhealthy_are_still_tried():
    """One transient error per child marked every child unhealthy; until the
    next health check every call raised RuntimeError("All backends failed").
    """
    backend = MultiBackend(**_TWO_MEMORY)
    try:
        for _, child in backend.backends:
            backend._mark_unhealthy(child)
        assert backend.incr("multi:unhealthy", 60) == 1
    finally:
        backend.shutdown()


def test_fail_open_follows_the_global_setting_and_counts_zero():
    """The multi backend honours RATELIMIT_FAIL_OPEN and fails open with 0.

    It ignored RATELIMIT_FAIL_OPEN, and its fail-open incr
    returned 1 where every other backend returns 0.
    """
    from django_smart_ratelimit.backends.factory import BackendFactory

    with override_settings(RATELIMIT_FAIL_OPEN=True):
        with patch.object(BackendFactory, "create_backend") as create:
            create.side_effect = [MockBackend(fail_operations=True)]
            backend = MultiBackend(
                backends=[{"name": "down", "backend": "mock.Backend"}],
                health_check_interval=3600,
            )
    try:
        assert backend.fail_open is True
        assert backend.incr("multi:down", 60) == 0
    finally:
        backend.shutdown()


def test_explicit_fail_open_false_beats_the_global_setting():
    """An explicit fail_open=False is kept when RATELIMIT_FAIL_OPEN is True."""
    with override_settings(RATELIMIT_FAIL_OPEN=True):
        backend = MultiBackend(fail_open=False, **_TWO_MEMORY)
    try:
        assert backend.fail_open is False
    finally:
        backend.shutdown()


def test_fail_open_children_still_fail_over():
    """With RATELIMIT_FAIL_OPEN, a dead child no longer answers "allowed".

    Children were built failing open, so a Redis child that was down returned
    allowed (count 0) instead of raising: the multi backend never reached the
    next child, the dead one stayed "healthy", and nothing was limited.
    """
    pytest.importorskip("redis")
    with override_settings(
        RATELIMIT_FAIL_OPEN=True,
        RATELIMIT_REDIS={"host": "127.0.0.1", "port": 1, "socket_connect_timeout": 1},
    ):
        backend = MultiBackend(
            backends=[
                {"name": "dead", "type": "redis"},
                {"name": "memory", "type": "memory"},
            ],
            health_check_interval=3600,
        )
        try:
            (_, dead), (_, memory) = backend.backends
            assert backend.fail_open is True
            assert [backend.hit("multi:failover", 60, 2).allowed for _ in range(3)] == [
                True,
                True,
                False,
            ]
            assert memory.get_count("multi:failover", 60) == 2
            assert backend._backend_health[id(dead)] is False
        finally:
            backend.shutdown()


def test_fail_open_applies_once_every_child_failed():
    """The multi backend itself still fails open when every child is down."""
    from django_smart_ratelimit.backends.factory import BackendFactory

    with override_settings(RATELIMIT_FAIL_OPEN=True):
        with patch.object(BackendFactory, "create_backend") as create:
            create.side_effect = [
                MockBackend(fail_operations=True),
                MockBackend(fail_operations=True),
            ]
            backend = MultiBackend(
                backends=[
                    {"name": "a", "backend": "mock.Backend"},
                    {"name": "b", "backend": "mock.Backend"},
                ],
                health_check_interval=3600,
            )
    try:
        assert [child.fail_open for _, child in backend.backends] == [False, False]
        assert backend.hit("multi:all-down", 60, 1).allowed is True
    finally:
        backend.shutdown()


def test_token_bucket_runs_on_the_children():
    """algorithm="token_bucket" on the multi backend uses a child's bucket.

    The multi backend had no token_bucket_check, so the decorator fell back to
    window counting (a 1/m view with bucket_size=5 let one request through)
    and logged an error on every request.
    """
    backend = MultiBackend(**_TWO_MEMORY)
    try:
        checks = [
            backend.token_bucket_check("multi:tb", 5, 0, 5, 1)[0] for _ in range(6)
        ]
        assert checks == [True] * 5 + [False]
        assert backend.token_bucket_info("multi:tb", 5, 0)["tokens_remaining"] == 0
        # The first child supports it, so the second is never used.
        (_, first), (_, second) = backend.backends
        assert len(first._token_buckets) == 1
        assert len(second._token_buckets) == 0
    finally:
        backend.shutdown()


def test_token_bucket_skips_a_child_without_one():
    """A child that has no token bucket is skipped, not marked unhealthy."""
    from django_smart_ratelimit.backends.factory import BackendFactory
    from django_smart_ratelimit.backends.memory import MemoryBackend

    no_bucket = MockBackend()
    with patch.object(BackendFactory, "create_backend") as create:
        create.side_effect = [no_bucket, MemoryBackend()]
        backend = MultiBackend(
            backends=[
                {"name": "no-bucket", "backend": "mock.Backend"},
                {"name": "memory", "backend": "mock.Backend"},
            ],
            health_check_interval=3600,
        )
    try:
        assert backend.token_bucket_check("multi:tb2", 2, 0, 2, 1)[0] is True
        assert backend._backend_health[id(no_bucket)] is True
    finally:
        backend.shutdown()


def test_token_bucket_unsupported_by_every_child_says_so():
    """With no child able to do it, NotImplementedError reaches the caller.

    The algorithm then uses its generic path; the call does not fail open.
    """
    from django_smart_ratelimit.backends.factory import BackendFactory

    with override_settings(RATELIMIT_FAIL_OPEN=True):
        with patch.object(BackendFactory, "create_backend") as create:
            create.side_effect = [MockBackend()]
            backend = MultiBackend(
                backends=[{"name": "no-bucket", "backend": "mock.Backend"}],
                health_check_interval=3600,
            )
    try:
        with pytest.raises(NotImplementedError):
            backend.token_bucket_check("multi:tb3", 2, 0, 2, 1)
    finally:
        backend.shutdown()


@pytest.mark.parametrize("fail_open", [True, False])
def test_bucket_child_down_counts_in_windows_on_the_healthy_child(fail_open):
    """The only child with a bucket is down and another child is healthy.

    The bucket call says it cannot run (NotImplementedError), so the caller
    counts in windows on the healthy child, as 4.14 did, instead of failing
    open (no limit) or closed (every request refused) here. The down child is
    not retried on every call.
    """
    from django_smart_ratelimit.backends.factory import BackendFactory
    from django_smart_ratelimit.backends.memory import MemoryBackend

    class DownBucket(MemoryBackend):
        calls = 0

        def token_bucket_check(self, *args, **kwargs):
            type(self).calls += 1
            raise ConnectionError("bucket server down")

    down = DownBucket()
    no_bucket = MockBackend()
    with override_settings(RATELIMIT_FAIL_OPEN=fail_open):
        with patch.object(BackendFactory, "create_backend") as create:
            create.side_effect = [down, no_bucket]
            backend = MultiBackend(
                backends=[
                    {"name": "bucket", "backend": "mock.Backend"},
                    {"name": "no-bucket", "backend": "mock.Backend"},
                ],
                health_check_interval=3600,
            )
    try:
        for _ in range(3):
            with pytest.raises(NotImplementedError):
                backend.token_bucket_check("multi:tb-down", 2, 0, 2, 1)
        # Tried once, then marked unhealthy and left alone.
        assert DownBucket.calls == 1
        # The healthy child still counts the window.
        assert [backend.hit("multi:tb-down", 60, 2).allowed for _ in range(3)] == [
            True,
            True,
            False,
        ]
    finally:
        backend.shutdown()


def test_not_implemented_outside_the_token_bucket_is_still_a_failure():
    """Only the token bucket calls skip a child that lacks them.

    For any other call a child's NotImplementedError (the async Redis
    backend's sync methods raise it) is a failure, as it always was: the child
    is marked unhealthy, and fail-open applies once every child failed, rather
    than the error reaching @rate_limit as a 500.
    """
    from django_smart_ratelimit.backends.factory import BackendFactory

    class AsyncOnly(MockBackend):
        def hit(self, key, period, limit, cost=1):
            raise NotImplementedError("Use ahit")

    child = AsyncOnly()
    with override_settings(RATELIMIT_FAIL_OPEN=True):
        with patch.object(BackendFactory, "create_backend", side_effect=[child]):
            backend = MultiBackend(
                backends=[{"name": "async-only", "backend": "mock.Backend"}],
                health_check_interval=3600,
            )
    try:
        assert backend.hit("multi:not-implemented", 60, 1).allowed is True
        assert backend._backend_health[id(child)] is False
    finally:
        backend.shutdown()
