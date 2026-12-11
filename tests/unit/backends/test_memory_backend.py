"""
Tests for the memory backend.

This module tests the in-memory rate limiting backend including thread safety,
memory management, and algorithm correctness.
"""

import unittest
from unittest.mock import patch

from django.test import TestCase, override_settings

from django_smart_ratelimit import MemoryBackend
from django_smart_ratelimit.backends.utils import filter_sliding_window_requests
from tests.utils import (
    BaseBackendTestCase,
)


class MemoryBackendTest(BaseBackendTestCase):
    """Test cases for the MemoryBackend class."""

    def get_backend(self):
        """Return the backend to test."""
        return MemoryBackend()

    def test_max_keys_evicts_least_recently_used(self):
        """At capacity the least recently used key goes, not the oldest one."""
        backend = MemoryBackend(max_keys=3)

        backend.incr("k1", 60)
        backend.incr("k2", 60)
        backend.incr("k3", 60)

        # Touch k1 again so k2 becomes the least recently used key.
        backend.incr("k1", 60)

        # Adding k4 evicts k2 and keeps k1.
        backend.incr("k4", 60)

        assert backend.get_count("k2", 60) == 0
        assert backend.get_count("k1", 60) == 2
        assert backend.get_count("k4", 60) == 1

    def test_reset_nonexistent_key(self):
        """Test resetting a non-existent key doesn't cause errors."""
        # This should not raise an exception
        self.backend.reset("nonexistent_key")

        # Verify no data was created
        count = self.backend.get_count("nonexistent_key")
        self.assertEqual(count, 0)

    def test_token_bucket_check_zero_bucket_size_rejects(self):
        """Zero bucket size should be rejected with error-like metadata and inf time_to_refill."""
        backend = self.backend
        allowed, meta = backend.token_bucket_check(
            key="tb_zero",
            bucket_size=0,
            refill_rate=1.0,
            initial_tokens=0,
            tokens_requested=2,
        )
        self.assertFalse(allowed)
        self.assertEqual(meta.get("tokens_remaining"), 0)
        self.assertEqual(meta.get("bucket_size"), 0)
        self.assertEqual(meta.get("tokens_requested"), 2)
        # time_to_refill is set to infinity in memory backend for this path
        self.assertTrue(
            meta.get("time_to_refill") in (float("inf"),)
            or meta.get("time_to_refill") > 1e9
        )

    def test_eviction_under_many_keys_churn(self):
        """Test eviction behavior under high key churn scenarios."""
        with override_settings(RATELIMIT_MEMORY_MAX_KEYS=50):
            backend = MemoryBackend()

            # Generate many more keys than the limit to force eviction
            keys_created = []
            for i in range(200):
                key = f"churn_key_{i:04d}"
                backend.incr(key, 60)  # Long TTL
                keys_created.append(key)

                # Periodically force cleanup to trigger eviction
                if i % 25 == 0:
                    backend._cleanup_if_needed()

            # Force final cleanup
            backend._cleanup_if_needed()

            # Should maintain max_keys limit
            stats = backend.get_stats()
            self.assertLessEqual(stats["total_keys"], 50)

            # Verify some recent keys are preserved (LRU behavior)
            recent_keys_preserved = 0
            for key in keys_created[-25:]:  # Check last 25 keys
                if backend.get_count(key) > 0:
                    recent_keys_preserved += 1

            # Should preserve recent keys preferentially
            self.assertGreater(recent_keys_preserved, 10)

    def test_ttl_expiry_behavior_validation(self):
        """Test that TTL expiry behavior works as expected in memory backend."""
        import time

        from django.test import override_settings

        # Test with fixed window algorithm specifically
        with override_settings(RATELIMIT_ALGORITHM="fixed_window"):
            backend = MemoryBackend()

            # Create a short-lived key
            test_key = "expiry_test"
            backend.incr(test_key, 1)  # 1 second TTL

            # Should exist initially
            initial_count = backend.get_count(test_key)
            self.assertEqual(initial_count, 1)

            # Wait for expiry
            time.sleep(1.1)

            # Key should still be in data but is_expired should return True
            # The get_count method should return 0 for expired keys in fixed window
            expired_count = backend.get_count(test_key)

            # With fixed window, expired keys should return 0
            self.assertEqual(expired_count, 0)

            # After cleanup, the key should be removed from internal storage
            backend._last_cleanup = 0  # Force cleanup to run
            backend._cleanup_if_needed()

            # Verify cleanup worked by checking internal state
            normalized_key = f"memory:{test_key}"  # Assumes memory prefix
            # The key should either be gone or marked as expired
            if normalized_key in backend._data:
                expiry_time, _ = backend._data[normalized_key]
                # Expiry time should be in the past
                self.assertLess(expiry_time, time.time())

            # get_count should still return 0 after cleanup
            final_count = backend.get_count(test_key)
            self.assertEqual(final_count, 0)


class MemoryBackendStorageTest(unittest.TestCase):
    """The generic get/set storage the bucket algorithms use."""

    def test_get_returns_the_stored_value_until_it_expires(self):
        """get() returned the internal {"value", "expires_at"} entry.

        The generic leaky bucket json-decoded it and raised TypeError on
        every call after the first.
        """
        backend = MemoryBackend(enable_background_cleanup=False)
        try:
            with patch("time.time", return_value=1000.0):
                backend.set("x", '{"a": 1}', 60)
                backend.set("forever", "v")
                self.assertEqual(backend.get("x"), '{"a": 1}')
                self.assertEqual(backend.get("forever"), "v")
                self.assertIsNone(backend.get("missing"))
            with patch("time.time", return_value=1061.0):
                self.assertIsNone(backend.get("x"))
                self.assertEqual(backend.get("forever"), "v")
        finally:
            backend.shutdown()


class MemoryBackendEvictionTest(unittest.TestCase):
    """At max_keys, expired counters go first; evicting live ones is logged."""

    def _make_backend(self):
        return MemoryBackend(
            max_keys=2, cleanup_interval=300, enable_background_cleanup=False
        )

    def test_expired_entry_goes_before_a_live_one(self):
        """An expired counter is dropped before a live one.

        The LRU eviction dropped a live counter while an expired one, not yet
        swept (its partition had not ended), stayed.
        """
        backend = self._make_backend()
        clock = "django_smart_ratelimit.backends.memory.get_current_timestamp"
        try:
            with patch(clock, return_value=1000.0):
                backend.incr("live", 600)
            with patch(clock, return_value=1005.0):
                backend.incr("short", 10)  # expires at 1015
            with patch(clock, return_value=1020.0):
                backend.incr("new", 600)
                self.assertEqual(backend.get_count("live", 600), 1)
                self.assertEqual(backend.get_count("new", 600), 1)
        finally:
            backend.shutdown()

    def test_evicting_live_entries_is_logged_once_per_interval(self):
        backend = self._make_backend()
        clock = "django_smart_ratelimit.backends.memory.get_current_timestamp"
        logger_name = "django_smart_ratelimit.backends.utils"
        try:
            with patch(clock, return_value=1000.0):
                backend.incr("a", 600)
                backend.incr("b", 600)
                with self.assertLogs(logger_name, "WARNING") as logs:
                    backend.incr("c", 600)
                    backend.incr("d", 600)
            warnings = [m for m in logs.output if "evicted" in m]
            self.assertEqual(len(warnings), 1)
            self.assertIn("evicted 1 live", warnings[0])
            with patch(clock, return_value=1301.0):
                with self.assertLogs(logger_name, "WARNING") as logs:
                    backend.incr("e", 600)
            # The eviction held back from the first interval is counted too.
            self.assertIn("evicted 2 live", logs.output[-1])
        finally:
            backend.shutdown()


class MemoryBackendTokenBucketExpiryTest(unittest.TestCase):
    """Tests for time-based expiry of idle token buckets."""

    def _make_backend(self):
        """Create a backend without the background cleanup thread."""
        return MemoryBackend(enable_background_cleanup=False, cleanup_interval=1)

    @staticmethod
    def _bucket_key(backend, key):
        """Build the internal token-bucket key the backend stores under."""
        from django_smart_ratelimit.backends.utils import normalize_key

        normalized = normalize_key(key, backend._key_prefix)
        return f"{normalized}:token_bucket"

    def test_idle_token_bucket_is_pruned_on_cleanup(self):
        """An idle bucket past its expiry should be removed by the sweep."""
        backend = self._make_backend()
        try:
            with patch(
                "django_smart_ratelimit.backends.memory.get_current_timestamp"
            ) as mock_time:
                # Create a bucket at t=1000.
                mock_time.return_value = 1000.0
                backend.token_bucket_check(
                    key="idle",
                    bucket_size=10,
                    refill_rate=1.0,
                    initial_tokens=0,
                    tokens_requested=1,
                )
                bucket_key = self._bucket_key(backend, "idle")
                self.assertIn(bucket_key, backend._token_buckets)

                # Bucket fully refills in 10s (bucket_size / refill_rate),
                # so expiry is t=1010. Advance well past it and force cleanup.
                mock_time.return_value = 2000.0
                backend._last_cleanup = 0.0  # ensure the sweep runs
                with backend._lock:
                    backend._cleanup_if_needed()

                self.assertNotIn(bucket_key, backend._token_buckets)
        finally:
            backend.shutdown()

    def test_active_token_bucket_survives_cleanup(self):
        """A bucket that has not yet expired must not be pruned."""
        backend = self._make_backend()
        try:
            with patch(
                "django_smart_ratelimit.backends.memory.get_current_timestamp"
            ) as mock_time:
                mock_time.return_value = 1000.0
                backend.token_bucket_check(
                    key="active",
                    bucket_size=10,
                    refill_rate=1.0,
                    initial_tokens=10,
                    tokens_requested=1,
                )
                bucket_key = self._bucket_key(backend, "active")

                # Only 2s elapse: expiry is t=1010, so the bucket is still live.
                mock_time.return_value = 1002.0
                backend._last_cleanup = 0.0
                with backend._lock:
                    backend._cleanup_if_needed()

                self.assertIn(bucket_key, backend._token_buckets)
        finally:
            backend.shutdown()

    def test_access_refreshes_token_bucket_expiry(self):
        """Re-checking a bucket should push its expiry forward (idle TTL)."""
        backend = self._make_backend()
        try:
            with patch(
                "django_smart_ratelimit.backends.memory.get_current_timestamp"
            ) as mock_time:
                mock_time.return_value = 1000.0
                backend.token_bucket_check(
                    key="refresh",
                    bucket_size=10,
                    refill_rate=1.0,
                    initial_tokens=10,
                    tokens_requested=1,
                )
                bucket_key = self._bucket_key(backend, "refresh")
                first_expiry = backend._token_buckets[bucket_key].expires_at

                # A later access updates expires_at relative to the new now.
                mock_time.return_value = 1005.0
                backend.token_bucket_check(
                    key="refresh",
                    bucket_size=10,
                    refill_rate=1.0,
                    initial_tokens=10,
                    tokens_requested=1,
                )
                second_expiry = backend._token_buckets[bucket_key].expires_at

                self.assertGreater(second_expiry, first_expiry)
        finally:
            backend.shutdown()

    def test_non_refilling_bucket_uses_cleanup_interval_ttl(self):
        """A zero refill_rate bucket falls back to the cleanup-interval TTL."""
        backend = self._make_backend()
        try:
            with patch(
                "django_smart_ratelimit.backends.memory.get_current_timestamp"
            ) as mock_time:
                mock_time.return_value = 1000.0
                backend.token_bucket_check(
                    key="norefill",
                    bucket_size=10,
                    refill_rate=0.0,
                    initial_tokens=5,
                    tokens_requested=1,
                )
                bucket_key = self._bucket_key(backend, "norefill")
                expires_at = backend._token_buckets[bucket_key].expires_at
                # TTL falls back to the cleanup interval (1s here).
                self.assertEqual(expires_at, 1000.0 + backend._cleanup_interval)
        finally:
            backend.shutdown()


class MemoryBackendShutdownTest(unittest.TestCase):
    """Tests for the background cleanup thread lifecycle."""

    def test_shutdown_stops_cleanup_thread(self):
        """shutdown() should stop the background cleanup thread."""
        backend = MemoryBackend(cleanup_interval=1)

        # The background cleanup thread should be running after init.
        self.assertIsNotNone(backend._cleanup_thread)
        self.assertTrue(backend._cleanup_thread.is_alive())

        backend.shutdown()

        self.assertTrue(backend._shutdown_event.is_set())
        self.assertFalse(backend._cleanup_thread.is_alive())

    def test_shutdown_is_idempotent(self):
        """Calling shutdown() multiple times should be safe."""
        backend = MemoryBackend(cleanup_interval=1)

        backend.shutdown()
        # A second call must not raise and the thread must remain stopped.
        backend.shutdown()

        self.assertFalse(backend._cleanup_thread.is_alive())

    def test_clear_backend_cache_shuts_down_cached_backend(self):
        """clear_backend_cache() should shut down cached backends."""
        from django_smart_ratelimit.backends import (
            _backend_instances,
            clear_backend_cache,
        )

        backend = MemoryBackend(cleanup_interval=1)
        _backend_instances["__shutdown_test__"] = backend
        try:
            self.assertTrue(backend._cleanup_thread.is_alive())

            clear_backend_cache()

            self.assertFalse(backend._cleanup_thread.is_alive())
            self.assertNotIn("__shutdown_test__", _backend_instances)
        finally:
            _backend_instances.pop("__shutdown_test__", None)
            backend.shutdown()


if __name__ == "__main__":
    unittest.main()

# ---------------------------------------------------------------------------
# filter_sliding_window_requests boundary precision
# ---------------------------------------------------------------------------


class SlidingWindowEdgeCaseTests(TestCase):
    """Tests for sliding window edge cases."""

    def test_floating_point_precision(self):
        """Test that floating point precision doesn't affect window calculation."""
        now = 100.0
        period = 60

        # Request exactly at the boundary (should be excluded)
        # Boundary is now - period = 40.0
        # If request was at 40.0, it is 60s old.
        # Sliding window is usually > cutoff.
        # So 40.0 > 40.0 is False. Excluded.

        requests = [(40.0, "id1")]
        filtered = filter_sliding_window_requests(requests, period, now)
        self.assertEqual(len(filtered), 0)

        # Request slightly after boundary (should be included)
        requests = [(40.002, "id2")]  # 2ms after
        filtered = filter_sliding_window_requests(requests, period, now)
        self.assertEqual(len(filtered), 1)

        # Request slightly before boundary (should be excluded)
        requests = [(39.998, "id3")]  # 2ms before
        filtered = filter_sliding_window_requests(requests, period, now)
        self.assertEqual(len(filtered), 0)

    def test_precision_edge_case(self):
        """Test with values that might cause float precision issues."""
        # 0.1 + 0.2 != 0.3 in float

        now = 0.3
        period = 0.1
        # cutoff = 0.2

        # Request at 0.2
        requests = [(0.2, "id1")]
        filtered = filter_sliding_window_requests(requests, period, now)
        self.assertEqual(len(filtered), 0)

        # Request at 0.201 (1ms after)
        requests = [(0.201, "id2")]
        filtered = filter_sliding_window_requests(requests, period, now)
        self.assertEqual(len(filtered), 1)


class MemoryBackendTokenBucketResetTest(unittest.TestCase):
    """reset() and TokenBucketAlgorithm.reset() refill a drained bucket."""

    def _drain(self, backend, key):
        for _ in range(2):
            backend.token_bucket_check(key, 2, 0.0, 2, 1)
        allowed, _ = backend.token_bucket_check(key, 2, 0.0, 2, 1)
        assert allowed is False

    def test_backend_reset_refills_the_token_bucket(self):
        backend = MemoryBackend(enable_background_cleanup=False)
        try:
            self._drain(backend, "tb:reset")
            backend.reset("tb:reset")
            allowed, _ = backend.token_bucket_check("tb:reset", 2, 0.0, 2, 1)
            assert allowed is True
        finally:
            backend.shutdown()

    def test_algorithm_reset_refills_the_token_bucket(self):
        from django_smart_ratelimit.algorithms import TokenBucketAlgorithm

        backend = MemoryBackend(enable_background_cleanup=False)
        try:
            self._drain(backend, "tb:algo")
            assert TokenBucketAlgorithm().reset(backend, "tb:algo") is True
            allowed, _ = backend.token_bucket_check("tb:algo", 2, 0.0, 2, 1)
            assert allowed is True
        finally:
            backend.shutdown()
