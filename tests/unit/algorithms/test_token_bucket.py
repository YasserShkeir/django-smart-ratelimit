"""
Tests for Token Bucket Algorithm implementation.

This module contains comprehensive tests for the token bucket algorithm
including burst behavior, refill mechanics, edge cases, and performance tests.
"""

import unittest

from django.test import TestCase

from django_smart_ratelimit import MemoryBackend, TokenBucketAlgorithm

# Try to import Redis backend for testing
try:
    from django_smart_ratelimit import RedisBackend

    REDIS_AVAILABLE = True
except ImportError:
    REDIS_AVAILABLE = False


class TokenBucketEdgeCaseTest(TestCase):
    """Edge case tests for token bucket algorithm."""

    def setUp(self):
        """Set up edge case test fixtures."""
        self.backend = MemoryBackend()
        self.algorithm = TokenBucketAlgorithm()  # Add missing algorithm instance

    def test_zero_refill_rate_is_honored_and_never_divides_by_zero(self):
        """refill_rate=0 must be honored (never refill) without dividing by zero."""
        algorithm = TokenBucketAlgorithm({"refill_rate": 0})

        # The explicit 0 must be honored, not replaced by limit/period.
        is_allowed, metadata = algorithm.is_allowed(
            self.backend, "zero_refill_key", 10, 60
        )
        self.assertTrue(is_allowed)
        self.assertEqual(metadata["refill_rate"], 0)

        # Drain the remaining tokens; the denial path must not raise
        # ZeroDivisionError when refill_rate is 0.
        for _ in range(9):
            algorithm.is_allowed(self.backend, "zero_refill_key", 10, 60)

        is_allowed, metadata = algorithm.is_allowed(
            self.backend, "zero_refill_key", 10, 60
        )
        self.assertFalse(is_allowed)
        self.assertEqual(metadata["refill_rate"], 0)

        # get_info must also honor the explicit 0 without dividing by zero.
        info = algorithm.get_info(self.backend, "zero_refill_key", 10, 60)
        self.assertEqual(info["refill_rate"], 0)

    def test_zero_refill_rate_generic_backend_path(self):
        """The generic (non-native) backend path also honors refill_rate=0."""

        class MinimalBackend:
            def __init__(self):
                self.store = {}

            def get(self, k):
                return self.store.get(k)

            def set(self, k, v, *_args):
                self.store[k] = v

        algorithm = TokenBucketAlgorithm({"refill_rate": 0})
        backend = MinimalBackend()

        # Drain the bucket, then confirm the denial path does not raise.
        for _ in range(10):
            algorithm.is_allowed(backend, "generic_zero_refill", 10, 60)

        is_allowed, metadata = algorithm.is_allowed(
            backend, "generic_zero_refill", 10, 60
        )
        self.assertFalse(is_allowed)
        self.assertEqual(metadata["refill_rate"], 0)

    def test_backend_without_its_own_check_uses_the_generic_path(self):
        """A backend with get/set but no native check uses the generic path.

        BaseBackend declares token_bucket_check (raising NotImplementedError)
        for every backend, so ``hasattr`` was always true and that path was
        never reached.
        """
        from tests.utils import MockBackend

        class StorageOnlyBackend(MockBackend):
            def get(self, key):
                return self.storage.get(key)

            def set(self, key, value, expiration=None):
                self.storage[key] = value
                return True

        algorithm = TokenBucketAlgorithm({"bucket_size": 2, "refill_rate": 0})
        backend = StorageOnlyBackend()
        allowed = [algorithm.is_allowed(backend, "generic", 2, 60)[0] for _ in range(3)]
        self.assertEqual(allowed, [True, True, False])
        self.assertEqual(
            algorithm.get_info(backend, "generic", 2, 60)["tokens_remaining"], 0
        )

    def test_backend_without_storage_raises_and_takes_no_lock(self):
        """A backend with neither a native check nor get/set gets no lock.

        Such a backend (Memcached, a multi backend whose children have no
        bucket, a custom backend) went to the generic path, which added an
        entry to ``_bucket_locks`` that is never evicted before ``get()``
        raised: one per key (50,000 keys left 50,001 entries, about 15 MB).
        NotImplementedError now reaches the caller, which counts in windows.
        """
        from django_smart_ratelimit.algorithms import token_bucket
        from django_smart_ratelimit.backends.memcached import MemcachedBackend
        from tests.utils import MockBackend

        class DuckBackend:
            """Not a BaseBackend, and nothing to keep a bucket with."""

        algorithm = TokenBucketAlgorithm({"bucket_size": 5})
        # MemcachedBackend's class is enough: nothing here connects.
        backends = [
            MockBackend(),
            MemcachedBackend.__new__(MemcachedBackend),
            DuckBackend(),
        ]
        before = len(token_bucket._bucket_locks)
        for backend in backends:
            for i in range(200):
                with self.assertRaises(NotImplementedError):
                    algorithm.is_allowed(backend, f"no-store:{i}", 5, 60)
            with self.assertRaises(NotImplementedError):
                algorithm.get_info(backend, "no-store:0", 5, 60)
        self.assertEqual(len(token_bucket._bucket_locks), before)

    def test_multi_backend_without_a_bucket_child_takes_no_lock(self):
        """The multi backend's NotImplementedError is passed on, lock-free."""
        from unittest.mock import patch

        from django_smart_ratelimit.algorithms import token_bucket
        from django_smart_ratelimit.backends.factory import BackendFactory
        from django_smart_ratelimit.backends.multi import MultiBackend
        from tests.utils import MockBackend

        with patch.object(BackendFactory, "create_backend") as create:
            create.side_effect = [MockBackend(), MockBackend()]
            backend = MultiBackend(
                backends=[
                    {"name": "a", "backend": "mock.Backend"},
                    {"name": "b", "backend": "mock.Backend"},
                ],
                health_check_interval=3600,
            )
        try:
            algorithm = TokenBucketAlgorithm({"bucket_size": 5})
            before = len(token_bucket._bucket_locks)
            for i in range(200):
                with self.assertRaises(NotImplementedError):
                    algorithm.is_allowed(backend, f"multi-no-store:{i}", 5, 60)
            with self.assertRaises(NotImplementedError):
                algorithm.get_info(backend, "multi-no-store:0", 5, 60)
            self.assertEqual(len(token_bucket._bucket_locks), before)
        finally:
            backend.shutdown()


class TokenBucketAlgorithmSimpleExtendedTests(TestCase):
    """Simplified extended tests for TokenBucketAlgorithm implementation."""

    def setUp(self):
        """Set up test fixtures."""
        self.backend = MemoryBackend()
        self.algorithm = TokenBucketAlgorithm()

    def test_get_info_and_reset_flow(self):
        """Ensure get_info exposes expected fields and reset is callable."""
        # Before any consumption
        info = self.algorithm.get_info(self.backend, "info_key", 10, 60)
        self.assertIn("tokens_remaining", info)
        self.assertIn("bucket_size", info)
        self.assertIn("refill_rate", info)
        self.assertLessEqual(info["tokens_remaining"], info["bucket_size"])

        # Consume once
        allowed, meta = self.algorithm.is_allowed(self.backend, "info_key", 10, 60)
        self.assertTrue(allowed)
        self.assertIn("tokens_remaining", meta)

        # Reset should not raise and ideally returns bool
        result = self.algorithm.reset(self.backend, "info_key")
        self.assertIsInstance(result, bool)

    @unittest.skipIf(not REDIS_AVAILABLE, "Redis not available")
    def test_redis_backend_parity_if_available(self):
        """Test Redis backend with same extended API where available."""
        try:
            from django_smart_ratelimit import RedisBackend

            redis_backend = RedisBackend()

            # Skip if Redis not available
            try:
                redis_backend.set("test_connection", "value", 60)
            except Exception:
                self.skipTest("Redis backend not available")

            # Test get_info parity
            info = self.algorithm.get_info(redis_backend, "redis_info_test", 10, 60)
            expected_fields = {"tokens_remaining", "bucket_size", "refill_rate"}
            self.assertTrue(
                expected_fields.issubset(info.keys()),
                f"get_info missing fields: {expected_fields - info.keys()}",
            )

            # Test reset parity
            result = self.algorithm.reset(redis_backend, "redis_reset_test")
            self.assertIsInstance(result, bool)

        except ImportError:
            self.skipTest("Redis backend not available")

    @unittest.skipIf(not REDIS_AVAILABLE, "Redis not available")
    def test_redis_backend_behavior(self):
        """Test behavior with RedisBackend."""
        try:
            redis_backend = RedisBackend()
            # Check connectivity
            redis_backend.set("param_test", "value", 60)
        except Exception:
            self.skipTest("Redis connection failed")

        self._test_backend_behavior("Redis", redis_backend)

    def _test_backend_behavior(self, backend_name, backend):
        """Helper to test backend behavior."""
        test_key = f"param_test_{backend_name.lower()}"

        # Test zero token request behavior
        is_allowed, metadata = self.algorithm.is_allowed(
            backend, test_key, 10, 60, tokens_requested=0
        )
        self.assertTrue(is_allowed)
        self.assertEqual(metadata["tokens_consumed"], 0)

        # Test error metadata on rejection
        config = {"bucket_size": 0}
        algorithm = TokenBucketAlgorithm(config)
        is_allowed, metadata = algorithm.is_allowed(
            backend, f"{test_key}_error", 10, 60
        )
        self.assertFalse(is_allowed)
        self.assertIn("error", metadata)
