"""
Tests for the memory backend.

This module tests the in-memory rate limiting backend including thread safety,
memory management, and algorithm correctness.
"""

import threading
import time
import unittest
from unittest.mock import patch

from django.test import TestCase, override_settings

from django_smart_ratelimit import MemoryBackend
from tests.utils import (
    BaseBackendTestCase,
    generate_test_keys,
    run_concurrent_operations,
)


class MemoryBackendTest(BaseBackendTestCase):
    """Test cases for the MemoryBackend class."""

    def get_backend(self):
        """Return the backend to test."""
        return MemoryBackend()

    def test_incr_basic(self):
        """Test basic increment functionality."""
        # Test using utility methods
        self.assert_increment_behavior(self.test_key, self.test_period, 1)
        self.assert_increment_behavior(self.test_key, self.test_period, 2)
        self.assert_increment_behavior(self.test_key, self.test_period, 3)

    def test_incr_different_keys(self):
        """Test increment with different keys."""
        keys = generate_test_keys(2)

        # Test multiple keys
        self.assert_increment_behavior(keys[0], self.test_period, 1)
        self.assert_increment_behavior(keys[1], self.test_period, 1)
        self.assert_increment_behavior(keys[0], self.test_period, 2)

    def test_get_count(self):
        """Test get_count method."""
        # Non-existent key
        self.assert_get_count("nonexistent", 0)

        # After increment
        self.create_test_data(self.test_key, 2)
        self.assert_get_count(self.test_key, 2)

    @patch("django_smart_ratelimit.backends.memory.get_current_timestamp")
    def test_get_count_with_variable_period(self, mock_time):
        """Test get_count with variable period."""
        # Start at time 100
        mock_time.return_value = 100.0

        # Use sliding window for this test as it's more sensitive to period
        with override_settings(RATELIMIT_ALGORITHM="sliding_window"):
            backend = MemoryBackend()
            key = "variable_period_key"

            backend.incr(key, 60)  # Request at 100

            # Advance time to 130
            mock_time.return_value = 130.0

            # Period 60: Window is [70, 130]. Request at 100 is IN.
            self.assertEqual(backend.get_count(key, period=60), 1)

            # Period 20: Window is [110, 130]. Request at 100 is OUT.
            self.assertEqual(backend.get_count(key, period=20), 0)

    @patch("django_smart_ratelimit.backends.memory.get_current_timestamp")
    def test_get_reset_time_sliding_window(self, mock_time):
        """Test get_reset_time with sliding window."""
        # Start at time 100
        mock_time.return_value = 100.0

        with override_settings(RATELIMIT_ALGORITHM="sliding_window"):
            backend = MemoryBackend()
            key = "reset_time_key"

            backend.incr(key, 60)

            # Request 2 at time 120
            mock_time.return_value = 120.0
            backend.incr(key, 60)

            # Reset time should be when the OLDEST request expires.
            # Oldest request (100) expires at 100 + 60 = 160.
            # Current expiry stored in backend is 120 + 60 = 180.

            reset_time = backend.get_reset_time(key)
            self.assertEqual(reset_time, 160)

    def test_reset(self):
        """Test reset functionality."""
        self.assert_reset_behavior(self.test_key)

    def test_get_reset_time(self):
        """Test get_reset_time method."""
        # Non-existent key
        self.assert_get_reset_time("nonexistent", should_exist=False)

        # After increment
        time.time()
        self.backend.incr("test_key", 60)
        self.assert_get_reset_time("test_key", should_exist=True)

    @override_settings(RATELIMIT_ALGORITHM="sliding_window")
    def test_sliding_window_algorithm(self):
        """Test sliding window algorithm."""
        backend = MemoryBackend()

        # Add requests
        count1 = backend.incr("test_key", 2)  # 2 second window
        self.assertEqual(count1, 1)

        # Wait 1 second
        time.sleep(1)
        count2 = backend.incr("test_key", 2)
        self.assertEqual(count2, 2)

        # Wait another 1.5 seconds (first _request should expire)
        time.sleep(1.5)
        count3 = backend.incr("test_key", 2)
        self.assertEqual(count3, 2)  # Only second and third requests

    @override_settings(RATELIMIT_ALGORITHM="fixed_window")
    def test_fixed_window_algorithm(self):
        """Test fixed window algorithm."""
        backend = MemoryBackend()

        # Add requests
        count1 = backend.incr("test_key", 2)  # 2 second window
        self.assertEqual(count1, 1)

        count2 = backend.incr("test_key", 2)
        self.assertEqual(count2, 2)

        # Wait for window to expire
        time.sleep(2.1)
        count3 = backend.incr("test_key", 2)
        self.assertEqual(count3, 1)  # New window started

    def test_thread_safety(self):
        """Test thread safety of the backend."""

        def increment_operation():
            return self.backend.incr("thread_test", 60)

        results, errors = run_concurrent_operations(increment_operation, 5, 10)

        # Check for errors
        self.assertEqual(len(errors), 0, f"Errors occurred: {errors}")

        # Check that we got the expected number of results
        self.assertEqual(len(results), 50)  # 5 threads * 10 increments

        # Check that the final count is correct
        final_count = self.backend.get_count("thread_test")
        self.assertEqual(final_count, 50)

    def test_memory_limit_enforcement(self):
        """Test that memory limits are enforced."""
        with override_settings(RATELIMIT_MEMORY_MAX_KEYS=5):
            backend = MemoryBackend()

            # Add more keys than the limit
            for i in range(10):
                backend.incr(f"key_{i}", 60)

            # Force cleanup
            backend._cleanup_if_needed()

            # Should have at most max_keys
            stats = backend.get_stats()
            self.assertLessEqual(stats["total_keys"], 5)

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

    def test_cleanup_expired_keys(self):
        """Test cleanup of expired keys in fixed window mode."""
        with override_settings(RATELIMIT_ALGORITHM="fixed_window"):
            backend = MemoryBackend()

            # Add a key with short expiry
            backend.incr("short_key", 1)

            # Wait for expiry
            time.sleep(1.1)

            # Add another key to trigger cleanup
            backend.incr("new_key", 60)

            # Force cleanup
            backend._cleanup_if_needed()

            # Short key should be cleaned up
            count = backend.get_count("short_key")
            self.assertEqual(count, 0)

    def test_get_stats(self):
        """Test get_stats method."""
        # Initial stats
        stats = self.backend.get_stats()
        self.assertEqual(stats["total_keys"], 0)
        self.assertEqual(stats["active_keys"], 0)
        self.assertEqual(stats["total_requests"], 0)
        self.assertIn("max_keys", stats)
        self.assertIn("cleanup_interval", stats)
        self.assertIn("algorithm", stats)

        # Add some data
        self.backend.incr("key1", 60)
        self.backend.incr("key1", 60)
        self.backend.incr("key2", 60)

        stats = self.backend.get_stats()
        self.assertEqual(stats["total_keys"], 2)
        self.assertEqual(stats["active_keys"], 2)
        self.assertEqual(stats["total_requests"], 3)

    def test_clear_all(self):
        """Test clear_all method."""
        # Add some data
        self.backend.incr("key1", 60)
        self.backend.incr("key2", 60)

        # Verify data exists
        stats = self.backend.get_stats()
        self.assertEqual(stats["total_keys"], 2)

        # Clear all
        self.backend.clear_all()

        # Verify cleared
        stats = self.backend.get_stats()
        self.assertEqual(stats["total_keys"], 0)

    def test_configuration_settings(self):
        """Test configuration settings are properly loaded."""
        with override_settings(
            RATELIMIT_MEMORY_MAX_KEYS=1000,
            RATELIMIT_MEMORY_CLEANUP_INTERVAL=600,
            RATELIMIT_ALGORITHM="fixed_window",
        ):
            backend = MemoryBackend()
            stats = backend.get_stats()

            self.assertEqual(stats["max_keys"], 1000)
            self.assertEqual(stats["cleanup_interval"], 600)
            self.assertEqual(stats["algorithm"], "fixed_window")

    def test_concurrent_access_different_keys(self):
        """Test concurrent access to different keys."""
        results = {}
        errors = []

        def worker(key_suffix):
            """Worker function for concurrent access test."""
            try:
                key = f"concurrent_key_{key_suffix}"
                for i in range(20):
                    count = self.backend.incr(key, 60)
                    if key not in results:
                        results[key] = []
                    results[key].append(count)
            except Exception as e:
                errors.append(e)

        # Create threads for different keys
        threads = []
        for i in range(3):
            thread = threading.Thread(target=worker, args=(i,))
            threads.append(thread)
            thread.start()

        # Wait for completion
        for thread in threads:
            thread.join()

        # Check results
        self.assertEqual(len(errors), 0, f"Errors occurred: {errors}")
        self.assertEqual(len(results), 3)

        # Each key should have counts from 1 to 20
        for key, counts in results.items():
            self.assertEqual(len(counts), 20)
            self.assertEqual(counts, list(range(1, 21)))

    def test_reset_nonexistent_key(self):
        """Test resetting a non-existent key doesn't cause errors."""
        # This should not raise an exception
        self.backend.reset("nonexistent_key")

        # Verify no data was created
        count = self.backend.get_count("nonexistent_key")
        self.assertEqual(count, 0)

    def test_large_period_values(self):
        """Test with large period values."""
        large_period = 86400  # 24 hours

        count = self.backend.incr("large_period_key", large_period)
        self.assertEqual(count, 1)

        reset_time = self.backend.get_reset_time("large_period_key")
        self.assertIsNotNone(reset_time)
        self.assertGreater(reset_time, int(time.time() + large_period - 1))

    def test_token_bucket_check_allows_consumption(self):
        """Memory token_bucket_check should allow consumption and return metadata."""
        backend = self.backend
        allowed, meta = backend.token_bucket_check(
            key="tb_mem",
            bucket_size=10,
            refill_rate=1.0,
            initial_tokens=10,
            tokens_requested=3,
        )
        self.assertTrue(allowed)
        self.assertIn("tokens_remaining", meta)
        self.assertLessEqual(meta["tokens_remaining"], 7.0)
        self.assertEqual(meta.get("bucket_size"), 10)
        self.assertEqual(meta.get("refill_rate"), 1.0)
        self.assertEqual(meta.get("tokens_requested"), 3)

    def test_token_bucket_check_rejects_when_insufficient(self):
        """Memory token_bucket_check should reject when not enough tokens are available."""
        backend = self.backend
        allowed, meta = backend.token_bucket_check(
            key="tb_mem_reject",
            bucket_size=10,
            refill_rate=1.0,
            initial_tokens=1,
            tokens_requested=3,
        )
        self.assertFalse(allowed)
        self.assertGreaterEqual(meta.get("tokens_remaining", 0), 1.0)
        self.assertEqual(meta.get("bucket_size"), 10)
        self.assertEqual(meta.get("refill_rate"), 1.0)
        self.assertEqual(meta.get("tokens_requested"), 3)
        self.assertGreater(meta.get("time_to_refill", 0), 0)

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

    def test_token_bucket_info_before_and_after_consumption(self):
        """token_bucket_info reflects initial state and updates after consumption."""
        backend = self.backend
        # Before any consumption, bucket should appear full
        info_initial = backend.token_bucket_info("tb_info", 10, 1.0)
        self.assertEqual(info_initial.get("bucket_size"), 10)
        self.assertEqual(info_initial.get("refill_rate"), 1.0)
        self.assertEqual(info_initial.get("tokens_remaining"), 10)
        self.assertIn("last_refill", info_initial)

        # Consume 4 tokens
        allowed, meta = backend.token_bucket_check(
            key="tb_info",
            bucket_size=10,
            refill_rate=1.0,
            initial_tokens=10,
            tokens_requested=4,
        )
        self.assertTrue(allowed)
        # Immediately check info; should be <= 10 and around 6 (allowing tiny refill)
        info_after = backend.token_bucket_info("tb_info", 10, 1.0)
        self.assertEqual(info_after.get("bucket_size"), 10)
        self.assertLessEqual(info_after.get("tokens_remaining", 10), 10)
        self.assertGreaterEqual(info_after.get("tokens_remaining", 0), 6.0)
        self.assertIn("time_to_refill", info_after)

    def test_sliding_window_exact_boundary(self):
        """Test behavior at exact window boundary."""
        backend = MemoryBackend()
        key = "test:boundary"
        period = 2  # Short period for testing
        limit = 5

        # Fill to limit
        for _ in range(limit):
            backend.incr(key, period=period)

        # Should be at limit
        count = backend.incr(key, period=period)
        self.assertGreater(count, limit)

        # Wait for window to expire
        time.sleep(period + 0.1)

        # Should be allowed again (count resets to 1)
        count = backend.incr(key, period=period)
        self.assertEqual(count, 1)

    def test_sliding_window_partial_expiry_precise(self):
        """Test that old requests slide out of window with precision."""
        backend = MemoryBackend()
        key = "test:sliding:precise"
        period = 2

        # Add requests over time
        backend.incr(key, period=period)  # T=0, expires T=2
        time.sleep(0.5)
        backend.incr(key, period=period)  # T=0.5, expires T=2.5
        time.sleep(0.5)
        backend.incr(key, period=period)  # T=1.0, expires T=3.0

        # Current count is 3
        self.assertEqual(backend.get_count(key, period=period), 3)

        # Wait until T=2.1 (first request expires)
        time.sleep(1.1)

        # Count should be reduced to 2
        count = backend.get_count(key, period=period)
        self.assertEqual(count, 2)

    def test_sliding_window_precision(self):
        """Test sliding window with millisecond precision."""
        backend = MemoryBackend()
        key = "test:precision"
        period = 1

        # Add request at known time
        backend.incr(key, period=period)

        # Check just before window expires
        time.sleep(0.9)
        count = backend.get_count(key, period=period)
        self.assertEqual(count, 1)

        # Check just after window expires
        time.sleep(0.2)
        count = backend.get_count(key, period=period)
        self.assertEqual(count, 0)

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

    def test_memory_growth_bounds_validation(self):
        """Test that memory usage stays within expected bounds."""

        with override_settings(RATELIMIT_MEMORY_MAX_KEYS=10):
            backend = MemoryBackend()

            # Create baseline memory footprint
            initial_keys = 5
            for i in range(initial_keys):
                backend.incr(f"baseline_{i}", 3600)

            baseline_stats = backend.get_stats()
            self.assertEqual(baseline_stats["total_keys"], initial_keys)

            # Add keys beyond limit to test bounds enforcement
            for i in range(20):  # Add 20 more keys
                backend.incr(f"overflow_{i}", 3600)
                backend._cleanup_if_needed()  # Force cleanup checks

            # Memory should be bounded by max_keys setting
            final_stats = backend.get_stats()
            self.assertLessEqual(final_stats["total_keys"], 10)

            # Verify data structure doesn't grow unbounded
            # This is a proxy test for memory bounds
            self.assertLess(len(backend._data), 15)  # Some buffer allowed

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

    def test_gil_contention_scenarios_if_threading(self):
        """Test behavior under Python GIL contention scenarios."""
        import queue
        import threading

        backend = self.backend
        num_threads = 8
        operations_per_thread = 25
        results_queue = queue.Queue()
        errors_queue = queue.Queue()

        def gil_intensive_worker(worker_id):
            """Worker that performs GIL-intensive operations."""
            try:
                local_results = []
                for i in range(operations_per_thread):
                    # Mix of operations to create GIL contention
                    key = f"gil_test_{worker_id}_{i}"

                    # Increment
                    count = backend.incr(key, 30)
                    local_results.append(count)

                    # Get count (read operation)
                    read_count = backend.get_count(key)
                    self.assertEqual(read_count, count)

                    # Stats (aggregate operation)
                    if i % 5 == 0:
                        stats = backend.get_stats()
                        self.assertGreater(stats["total_keys"], 0)

                results_queue.put((worker_id, local_results))
            except Exception as e:
                errors_queue.put((worker_id, e))

        # Start threads
        threads = []
        for worker_id in range(num_threads):
            thread = threading.Thread(target=gil_intensive_worker, args=(worker_id,))
            threads.append(thread)
            thread.start()

        # Wait for completion
        for thread in threads:
            thread.join()

        # Validate results
        errors = []
        while not errors_queue.empty():
            worker_id, error = errors_queue.get()
            errors.append(f"Worker {worker_id}: {error}")

        self.assertEqual(len(errors), 0, f"GIL contention errors: {errors}")

        # Verify all workers completed successfully
        results = {}
        while not results_queue.empty():
            worker_id, worker_results = results_queue.get()
            results[worker_id] = worker_results

        self.assertEqual(len(results), num_threads)

        # Each worker should have sequential counts for their keys
        for worker_id, worker_results in results.items():
            self.assertEqual(len(worker_results), operations_per_thread)
            # Each increment on a unique key should return 1
            # (since each key is unique: f"gil_test_{worker_id}_{i}")
            expected_results = [1] * operations_per_thread
            self.assertEqual(worker_results, expected_results)

    def test_memory_backend_high_frequency_access_patterns(self):
        """Test performance under high-frequency access patterns."""
        backend = self.backend

        # Simulate high-frequency access to same key
        key = "high_freq_test"
        frequency_count = 100

        start_time = time.time()
        for i in range(frequency_count):
            count = backend.incr(key, 60)
            self.assertEqual(count, i + 1)

            # Occasionally read stats to exercise different code paths
            if i % 20 == 0:
                stats = backend.get_stats()
                self.assertGreater(stats["total_requests"], 0)

        end_time = time.time()
        duration = end_time - start_time

        # Sanity check: should complete reasonably quickly
        self.assertLess(duration, 1.0)  # Under 1 second for 100 operations

        # Verify final state
        final_count = backend.get_count(key)
        self.assertEqual(final_count, frequency_count)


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


class MemoryBackendIntegrationTest(TestCase):
    """Integration tests for the memory backend."""

    def test_backend_factory_integration(self):
        """Test that the backend factory returns MemoryBackend."""
        from django_smart_ratelimit import get_backend

        with override_settings(RATELIMIT_BACKEND="memory"):
            backend = get_backend()
            self.assertIsInstance(backend, MemoryBackend)

    def test_decorator_integration(self):
        """Test integration with the rate limit decorator."""
        from django.http import HttpResponse
        from django.test import RequestFactory

        from django_smart_ratelimit import rate_limit
        from django_smart_ratelimit.backends import clear_backend_cache

        with override_settings(RATELIMIT_BACKEND="memory"):
            # Clear backend cache to ensure fresh instance
            clear_backend_cache()

            @rate_limit(key="ip", rate="5/m", backend="memory")
            def test_view(_request):
                return HttpResponse("OK")

            factory = RequestFactory()
            _request = factory.get("/")
            _request.META["REMOTE_ADDR"] = "127.0.0.1"

            # First 5 requests should succeed
            for i in range(5):
                response = test_view(_request)
                self.assertEqual(response.status_code, 200)
                # Check rate limit headers
                self.assertIn("X-RateLimit-Limit", response.headers)
                self.assertEqual(response.headers["X-RateLimit-Limit"], "5")

            # 6th _request should be rate limited
            response = test_view(_request)
            self.assertEqual(response.status_code, 429)

    def test_middleware_integration(self):
        """Test integration with the rate limit middleware."""
        from django.http import HttpResponse
        from django.test import RequestFactory

        from django_smart_ratelimit.backends import clear_backend_cache
        from django_smart_ratelimit.middleware import RateLimitMiddleware

        with override_settings(
            RATELIMIT_BACKEND="memory",
            RATELIMIT_MIDDLEWARE={
                "DEFAULT_RATE": "3/m",
                "BACKEND": "memory",
            },
        ):
            # Clear backend cache to ensure fresh instance
            clear_backend_cache()

            middleware = RateLimitMiddleware(lambda _request: HttpResponse("OK"))

            factory = RequestFactory()
            _request = factory.get("/")
            _request.META["REMOTE_ADDR"] = "127.0.0.1"

            # First 3 requests should succeed
            for i in range(3):
                response = middleware(_request)
                self.assertEqual(response.status_code, 200)

            # 4th _request should be rate limited
            response = middleware(_request)
            self.assertEqual(response.status_code, 429)


if __name__ == "__main__":
    unittest.main()
